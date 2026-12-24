"""Arista vEOS: ``startup-config`` written into the flash partition of the node's own disk.

A stock vEOS image (Aboot and one ext4 flash partition on a single disk) has no startup-config on its flash, so it
starts ZeroTouch Provisioning; it reads no config drive. The node's startup entry is therefore written into the
flash partition of a private copy of its disk, offline: the base image is converted to raw, its flash partition
is copied into a file of its own, ``/startup-config`` is written there with ``debugfs`` (no mount, no root), and only
the blocks that changed go into a small qcow2 overlay of the base image. EOS finds its startup-config at the first
boot and keeps the node's own saves across restarts.

The flash is the Linux partition that holds ``boot-config``: the first one, or the second behind the Aboot
partition, as in the stock images. When it is the second, ``zerotouch-config`` is written too (``DISABLE=True``).
"""

import os
import shutil
from pathlib import Path

from gns3server.services.configurations.shared.errors import ConfigurationError
from gns3server.services.configurations.shared.safe_io import run_file_io

from ..disk_editor import check_linked_disk, debugfs, disk_format, find_partition, sparse_copy, tool, write_overlay
from ..media_profile import BootMediaProfile, cli_text

TARGET = "startup-config"
ZEROTOUCH = "zerotouch-config"
ZEROTOUCH_OFF = b"DISABLE=True\n"


def render(content, context):
    text = cli_text(content)
    return {TARGET: (text if text.endswith("\n") else text + "\n").encode("utf-8")}


def check_flash_disk(node):
    """What the node needs before its disk can be prepared; raises a stable error code otherwise."""
    # One self-booting qcow2 disk with the flash partition on it, as the stock vEOS-lab images are (the Aboot ISO
    # with the EOS disk on a second drive keeps its flash elsewhere).
    if disk_format(check_linked_disk(node)) != "qcow2":
        raise ConfigurationError("configuration_topology_unsupported")


async def flash_disk(node, files, workdir):
    """The node's disk with the entry written as ``/startup-config`` on its flash, as a private qcow2 overlay."""
    check_flash_disk(node)
    base = Path(node._hda_disk_image).absolute()
    qemu_img = node._get_qemu_img()
    original, flash, overlay = workdir / "base.raw", workdir / "flash.img", workdir / "prepared.qcow2"
    try:
        await tool([qemu_img, "convert", "-f", "qcow2", "-O", "raw", str(base), str(original)], workdir)
        index, offset, length = await find_partition(workdir, original, "boot-config")
        # The partition alone, as its own file: e2fsck and debugfs work on it directly, without an offset.
        await run_file_io(sparse_copy, original, flash, offset, length)
        disk = str(flash)
        # Replay a pending journal of the private copy first, so the guest cannot replay stale metadata over the edit.
        await tool([shutil.which("e2fsck"), "-p", "-f", disk], workdir, success_codes=(0, 1))
        content = files[TARGET]
        (workdir / "startup.cfg").write_bytes(content)
        await debugfs(workdir, disk, f"rm /{TARGET}", write=True)
        await debugfs(workdir, disk, f"write startup.cfg /{TARGET}", write=True)
        await debugfs(workdir, disk, f"dump /{TARGET} readback.cfg")
        if (workdir / "readback.cfg").read_bytes() != content:
            raise ConfigurationError("boot_media_build_failed")
        if index > 0:
            # The flash behind the Aboot partition: ZeroTouch is switched off by its own file as well.
            (workdir / ZEROTOUCH).write_bytes(ZEROTOUCH_OFF)
            await debugfs(workdir, disk, f"rm /{ZEROTOUCH}", write=True)
            await debugfs(workdir, disk, f"write {ZEROTOUCH} /{ZEROTOUCH}", write=True)
            await debugfs(workdir, disk, f"dump /{ZEROTOUCH} zerotouch.readback")
            if (workdir / "zerotouch.readback").read_bytes() != ZEROTOUCH_OFF:
                raise ConfigurationError("boot_media_build_failed")
        await write_overlay(qemu_img, base, original, flash, offset, overlay, workdir)
    except OSError:
        raise ConfigurationError("boot_media_build_failed") from None
    os.chmod(overlay, 0o600)
    return overlay


PROFILE = BootMediaProfile(
    id="arista-veos",
    title="Arista vEOS",
    description="Writes the startup entry as startup-config into the flash of the node's disk before its first boot.",
    device_types=("arista_eos",),
    volume_label="VEOS",
    render=render,
    media="none",
    prepare_disk=flash_disk,
    check_disk=check_flash_disk,
    stage_seconds=180,
)
