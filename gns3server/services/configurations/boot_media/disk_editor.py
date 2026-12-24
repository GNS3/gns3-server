"""Edit one partition of a node's own disk before its first boot, offline (no mount, no root).

For guests that keep their startup files on the system disk. The base image is converted
to a private raw copy, the partition is copied into a file of its own that ``debugfs`` can change, and only the blocks
that changed go into a small qcow2 overlay. The base image is never written.
"""

import os
import shutil
import struct
from pathlib import Path

from gns3server.services.configurations.shared.errors import ConfigurationError
from gns3server.services.configurations.shared.safe_io import run_file_io

from .iso_builder import run_tool

BLOCK = 64 * 1024
MAX_RANGES = 512  # More changed ranges than this: copy the whole edited disk instead.
MIN_PARTITION_BYTES = 1024 * 1024
# Each external tool (converting a multi-GB image, e2fsck) may take longer than the 60 s of a media build; stay below
# the profile's ``stage_seconds``.
TOOL_SECONDS = 150
QCOW2_MAGIC = b"QFI\xfb"


async def tool(arguments, workdir, **options):
    await run_tool(arguments, workdir, seconds=TOOL_SECONDS, **options)


def check_linked_disk(node):
    """The base image of a node whose disk can be edited offline; raises a stable error code otherwise."""
    if shutil.which("debugfs") is None or shutil.which("e2fsck") is None or not hasattr(os, "SEEK_DATA"):
        raise ConfigurationError("boot_media_tool_missing")
    base = Path(node._hda_disk_image)
    if not node.linked_clone or node._hdb_disk_image or not base.is_file() or base.suffix.lower() == ".iso":
        raise ConfigurationError("configuration_topology_unsupported")
    return base


def disk_format(base):
    with base.open("rb") as stream:
        return "qcow2" if stream.read(4) == QCOW2_MAGIC else "raw"


def linux_partitions(raw):
    """The (index, offset, length) of every ext partition of the raw disk's MBR, in table order."""
    size = raw.stat().st_size
    found = []
    with raw.open("rb") as stream:
        header = stream.read(512)
        if len(header) < 512 or header[510:512] != b"\x55\xaa":
            raise ConfigurationError("configuration_topology_unsupported")
        for index in range(4):
            entry = header[446 + 16 * index : 462 + 16 * index]
            start, sectors = struct.unpack_from("<II", entry, 8)
            offset, length = start * 512, sectors * 512
            if entry[4] != 0x83 or offset < 512 or length < MIN_PARTITION_BYTES or offset + length > size:
                continue
            stream.seek(offset + 1024 + 56)
            if stream.read(2) == b"\x53\xef":
                found.append((index, offset, length))
    return found


async def find_partition(workdir, raw, marker):
    """(index, offset, length) of the partition that holds the file ``marker``; refuse a disk that has none."""
    if "?" in str(raw):
        raise ConfigurationError("boot_media_build_failed")  # debugfs reads "?" as the start of its options.
    for index, offset, length in await run_file_io(linux_partitions, raw):
        probe = workdir / "partition-probe"
        probe.unlink(missing_ok=True)
        await debugfs(workdir, f"{raw}?offset={offset}", f"dump /{marker} {probe.name}")
        if probe.is_file():
            return index, offset, length
    raise ConfigurationError("configuration_topology_unsupported")


def data_extents(descriptor, start, end):
    """The (position, end) extents holding data between two offsets of a sparse file."""
    position = start
    while position < end:
        try:
            position = os.lseek(descriptor, position, os.SEEK_DATA)
            extent_end = min(os.lseek(descriptor, position, os.SEEK_HOLE), end)
        except OSError:
            return  # No data left.
        if position >= end:
            return
        yield position, extent_end
        position = extent_end


def sparse_copy(source, destination, offset, length):
    """Copy a byte range of a raw disk into a new private file of that size, keeping its holes."""
    with source.open("rb", buffering=0) as origin, destination.open("xb") as target:
        target.truncate(length)
        for position, end in data_extents(origin.fileno(), offset, offset + length):
            origin.seek(position)
            target.seek(position - offset)
            while position < end:
                block = origin.read(min(end - position, 8 * 1024 * 1024))
                if not block:
                    raise ConfigurationError("configuration_image_changed")
                target.write(block)
                position += len(block)


def changed_ranges(original, partition, offset):
    """The (offset, length) ranges of the full disk, merged, where the partition file differs from the original."""
    ranges = []
    with original.open("rb") as before, partition.open("rb") as after:
        for position, end in data_extents(after.fileno(), 0, os.fstat(after.fileno()).st_size):
            while position < end:
                length = min(BLOCK, end - position)
                if os.pread(before.fileno(), length, position + offset) != os.pread(after.fileno(), length, position):
                    if ranges and ranges[-1][0] + ranges[-1][1] == position + offset:
                        ranges[-1][1] += length
                    else:
                        ranges.append([position + offset, length])
                position += length
    return ranges


async def debugfs(workdir, disk, request, *, write=False):
    await tool([shutil.which("debugfs"), *(["-w"] if write else []), "-R", request, disk], workdir)


def merge_partition(original, partition, offset):
    """Write the partition file back into the raw disk, for a whole-disk conversion."""
    with original.open("r+b") as target, partition.open("rb", buffering=0) as source:
        for position, end in data_extents(source.fileno(), 0, os.fstat(source.fileno()).st_size):
            source.seek(position)
            target.seek(position + offset)
            while position < end:
                block = source.read(min(end - position, 8 * 1024 * 1024))
                target.write(block)
                position += len(block)


async def write_overlay(qemu_img, base, original, partition, offset, destination, workdir, base_format="qcow2"):
    """A qcow2 overlay of the base image that holds the edited partition, writing only the blocks that changed."""
    ranges = await run_file_io(changed_ranges, original, partition, offset)
    # From here ``original`` is the edited disk: the whole-disk conversion and the final comparison need it.
    await run_file_io(merge_partition, original, partition, offset)
    # qemu-io sits next to qemu-img; without it the whole edited disk is converted instead.
    qemu_io = shutil.which("qemu-io", path=str(Path(qemu_img).parent)) or shutil.which("qemu-io")
    if not ranges or len(ranges) > MAX_RANGES or qemu_io is None:
        arguments = [
            "convert",
            "-f",
            "raw",
            "-O",
            "qcow2",
            "-B",
            str(base),
            "-F",
            base_format,
            str(original),
            str(destination),
        ]
        await tool([qemu_img, *arguments], workdir)
    else:
        await tool(
            [qemu_img, "create", "-q", "-f", "qcow2", "-b", str(base), "-F", base_format, str(destination)], workdir
        )
        commands = []
        with partition.open("rb") as stream:
            for index, (position, length) in enumerate(ranges):
                chunk = workdir / f"range-{index}.bin"
                chunk.write_bytes(os.pread(stream.fileno(), length, position - offset))
                commands += ["-c", f"write -s {chunk} {position} {length}"]
        await tool([qemu_io, "-f", "qcow2", *commands, str(destination)], workdir)
    # Not every qemu-io build exits non-zero for a write that failed: compare the result with the edited disk.
    await tool([qemu_img, "compare", "-f", "raw", "-F", "qcow2", str(original), str(destination)], workdir)
