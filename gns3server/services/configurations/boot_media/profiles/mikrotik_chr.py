"""MikroTik CHR: the entry text written as the first-boot script of the node's own disk.

RouterOS runs ``/rw/autorun.scr`` once, at its first boot, and reads no config drive. The script is written offline
into a private overlay of the base image. A disk that already booted has no such file and is refused: it would
ignore the script.
"""

import os

from gns3server.services.configurations.shared.errors import ConfigurationError
from gns3server.services.configurations.shared.safe_io import run_file_io

from ...console.recipes.config_mikrotik import EXPORT_HEADER
from ..disk_editor import check_linked_disk, debugfs, disk_format, find_partition, sparse_copy, tool, write_overlay
from ..media_profile import BootMediaProfile, cli_text

SCRIPT = "autorun.scr"
TARGET = f"rw/{SCRIPT}"


def render(content, context):
    text = cli_text(content)
    if EXPORT_HEADER.match(text):
        # An export repeats the factory DHCP client, and the first error stops the script.
        text = "/ip dhcp-client remove [find]\n" + text
    # Setting the empty factory password again stops RouterOS from asking for a new one at every login.
    text = '/user set admin password=""\n' + text
    return {SCRIPT: (text if text.endswith("\n") else text + "\n").encode("utf-8")}


async def script_disk(node, files, workdir):
    """The node's disk with the entry as its first-boot script, as a private qcow2 overlay."""
    base = check_linked_disk(node).absolute()
    base_format = disk_format(base)
    qemu_img = node._get_qemu_img()
    original, system, overlay = workdir / "base.raw", workdir / "system.img", workdir / "prepared.qcow2"
    try:
        await tool([qemu_img, "convert", "-f", base_format, "-O", "raw", str(base), str(original)], workdir)
        _, offset, length = await find_partition(workdir, original, TARGET)
        await run_file_io(sparse_copy, original, system, offset, length)
        # No e2fsck: a disk that never booted has no journal to replay, and stock images do not all pass it.
        disk = str(system)
        (workdir / SCRIPT).write_bytes(files[SCRIPT])
        await debugfs(workdir, disk, f"rm /{TARGET}", write=True)
        await debugfs(workdir, disk, f"write {SCRIPT} /{TARGET}", write=True)
        await debugfs(workdir, disk, f"dump /{TARGET} readback.scr")
        if (workdir / "readback.scr").read_bytes() != files[SCRIPT]:
            raise ConfigurationError("boot_media_build_failed")
        await write_overlay(qemu_img, base, original, system, offset, overlay, workdir, base_format)
    except OSError:
        raise ConfigurationError("boot_media_build_failed") from None
    os.chmod(overlay, 0o600)
    return overlay


PROFILE = BootMediaProfile(
    id="mikrotik-chr",
    title="MikroTik CHR",
    description="Writes the startup entry as the first-boot script into the node's disk before its first boot.",
    device_types=("mikrotik_chr",),
    volume_label="CHR",
    render=render,
    media="none",
    prepare_disk=script_disk,
    check_disk=check_linked_disk,
    stage_seconds=180,
)
