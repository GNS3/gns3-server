#
# Copyright (C) 2020 GNS3 Technologies Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import asyncio
import json
import os
import stat
import struct
import uuid
from pathlib import Path
from unittest import mock
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from gns3server.compute.notification_manager import NotificationManager
from gns3server.compute.qemu import Qemu
from gns3server.compute.qemu.qemu_error import QemuError
from gns3server.compute.qemu.qemu_vm import QemuVM, host_clocksource
from gns3server.services.configurations.boot_media.profiles import PROFILES
from gns3server.services.configurations.boot_media.qemu_attachment import (
    DISK_MEDIA_FILENAME,
    ISO_MEDIA_FILENAME,
    media_filename,
)
from gns3server.utils import force_unix_path, int_to_macaddress, macaddress_to_int
from tests.utils import AsyncioMagicMock, asyncio_patch


@pytest_asyncio.fixture
async def manager(port_manager):

    m = Qemu.instance()
    m.port_manager = port_manager
    return m


@pytest.fixture
def fake_qemu_img_binary(monkeypatch, tmpdir):

    monkeypatch.setenv("PATH", str(tmpdir))
    bin_path = os.path.join(os.environ["PATH"], "qemu-img")
    with open(bin_path, "w+") as f:
        f.write("1")
    os.chmod(bin_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return bin_path


@pytest.fixture
def fake_qemu_binary(monkeypatch, tmpdir):

    monkeypatch.setenv("PATH", str(tmpdir))
    bin_path = os.path.join(os.environ["PATH"], "qemu-system-x86_64")
    with open(bin_path, "w+") as f:
        f.write("1")
    os.chmod(bin_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return bin_path


@pytest_asyncio.fixture(scope="function")
async def vm(compute_project, manager, fake_qemu_binary, fake_qemu_img_binary):

    manager.port_manager.console_host = "127.0.0.1"
    vm = QemuVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, qemu_path=fake_qemu_binary)
    vm._process_priority = "normal"
    vm._replicate_network_connection_state = False  # to avoid delay when starting/stopping the VM
    vm._start_ubridge = AsyncioMagicMock()
    vm._ubridge_hypervisor = MagicMock()
    vm._ubridge_hypervisor.is_running.return_value = True
    vm.manager.config.settings.Qemu.enable_hardware_acceleration = False
    vm.manager.get_qemu_version = AsyncioMagicMock(return_value="6.2.0")
    return vm


@pytest.fixture(scope="function")
def uefi_vm(vm, tmp_path, monkeypatch):

    working_dir = tmp_path / "node"
    working_dir.mkdir()
    monkeypatch.setattr(vm.project, "node_working_directory", lambda node: str(working_dir))
    return vm


@pytest.fixture(scope="function")
def running_subprocess_mock():

    mm = MagicMock()
    mm.returncode = None
    return mm


@pytest.mark.asyncio
async def test_vm(compute_project, manager, fake_qemu_binary):

    vm = QemuVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, qemu_path=fake_qemu_binary)
    assert vm.name == "test"
    assert vm.id == "00010203-0405-0607-0809-0a0b0c0d0e0f"


@pytest.mark.asyncio
async def test_vm_create(compute_project, manager, fake_qemu_binary):

    vm = QemuVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, qemu_path=fake_qemu_binary)
    fake_img = os.path.join(vm.working_dir, "hello")
    with open(fake_img, "w+") as f:
        f.write("hello")
    vm._hda_disk_image = fake_img

    await vm.create()

    # tests if `create` created md5sums
    assert os.path.exists(os.path.join(vm.working_dir, "hello.md5sum"))


@pytest.mark.asyncio
async def test_vm_invalid_qemu_with_platform(compute_project, manager, fake_qemu_binary):

    vm = QemuVM(
        "test",
        "00010203-0405-0607-0809-0a0b0c0d0e0f",
        compute_project,
        manager,
        qemu_path="/usr/fake/bin/qemu-system-64",
        platform="x86_64",
    )

    assert vm.qemu_path == fake_qemu_binary
    assert vm.platform == "x86_64"


@pytest.mark.asyncio
async def test_vm_invalid_qemu_without_platform(compute_project, manager, fake_qemu_binary):

    vm = QemuVM(
        "test",
        "00010203-0405-0607-0809-0a0b0c0d0e0f",
        compute_project,
        manager,
        qemu_path="/usr/fake/bin/qemu-system-x86_64",
    )

    assert vm.qemu_path == fake_qemu_binary
    assert vm.platform == "x86_64"


@pytest.mark.asyncio
async def test_is_running(vm, running_subprocess_mock):

    vm._process = None
    assert vm.is_running() is False
    vm._process = running_subprocess_mock
    assert vm.is_running()
    vm._process.returncode = -1
    assert vm.is_running() is False


@pytest.mark.asyncio
async def test_start(vm, running_subprocess_mock):

    with asyncio_patch("gns3server.compute.qemu.QemuVM.start_wrap_console"):
        with asyncio_patch("asyncio.create_subprocess_exec", return_value=running_subprocess_mock) as mock:
            await vm.start()
            assert vm.is_running()
            assert vm.command_line == " ".join(mock.call_args[0])


@pytest.fixture
def media_journal(vm):
    """Put a boot media node's runtime journal in a state; the node folder is shared, so remove it afterwards."""
    from gns3server.services.configurations.shared.startup_journal import journal_path, set_runtime_state

    def prepare(state, profile="cisco-c8000v-autonomous"):
        vm.startup_media_profile = profile
        media = Path(vm.working_dir) / media_filename(PROFILES[profile])
        media.write_bytes(b"staged startup media")
        set_runtime_state(vm, state)

    yield prepare
    journal_path(vm).unlink(missing_ok=True)
    for filename in (ISO_MEDIA_FILENAME, DISK_MEDIA_FILENAME):
        (Path(vm.working_dir) / filename).unlink(missing_ok=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("launch,expected", [("runs", "initialized"), ("fails", "prepared"), ("dies", "prepared")])
async def test_the_boot_media_is_consumed_only_once_the_guest_runs(
    vm, running_subprocess_mock, media_journal, launch, expected
):
    """A failed launch, or one that dies at once, keeps the media for the retry."""
    from gns3server.services.configurations.shared.startup_journal import runtime

    media_journal("prepared")
    process = running_subprocess_mock if launch == "runs" else MagicMock(returncode=1)
    spawn = {"side_effect": OSError("exec failed")} if launch == "fails" else {"return_value": process}
    with asyncio_patch("gns3server.compute.qemu.QemuVM.start_wrap_console"):
        with asyncio_patch("asyncio.create_subprocess_exec", **spawn):
            if launch == "fails":
                with pytest.raises(QemuError):
                    await vm.start()
            elif launch == "dies":
                with patch.object(vm, "is_running", return_value=False):
                    await vm.start()
            else:
                await vm.start()
                assert vm.is_running()
    assert runtime(vm)["state"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [None, "cisco-c8000v-autonomous"])
async def test_start_refuses_an_interrupted_preparation_before_starting_helpers(vm, media_journal, profile):
    from gns3server.services.configurations.shared.errors import ConfigurationError

    media_journal("preparing")
    vm.startup_media_profile = profile
    vm.tpm = True
    with (
        patch.object(vm, "_start_swtpm", new_callable=AsyncMock) as swtpm,
        patch.object(vm, "_start_ubridge", new_callable=AsyncMock) as ubridge,
        asyncio_patch("asyncio.create_subprocess_exec") as spawn,
    ):
        with pytest.raises(ConfigurationError, match="configuration_outcome_unknown"):
            await vm.start()
    swtpm.assert_not_awaited()
    ubridge.assert_not_awaited()
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_stop(vm, running_subprocess_mock):

    process = running_subprocess_mock
    # Wait process kill success
    future = asyncio.Future()
    future.set_result(True)
    process.wait.return_value = future

    with asyncio_patch("gns3server.compute.qemu.QemuVM.start_wrap_console"):
        with asyncio_patch("asyncio.create_subprocess_exec", return_value=process):
            nio = Qemu.instance().create_nio({"type": "nio_udp", "lport": 4242, "rport": 4243, "rhost": "127.0.0.1"})
            await vm.adapter_add_nio_binding(0, nio)
            await vm.start()
            assert vm.is_running()
            await vm.stop()
            assert vm.is_running() is False
            process.terminate.assert_called_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("on_close,graceful", [("power_off", False), ("shutdown_signal", True)])
async def test_stop_kills_process_when_it_does_not_exit_in_time(vm, running_subprocess_mock, on_close, graceful):
    vm._process = running_subprocess_mock
    vm.on_close = on_close
    # The first wait times out, the wait after kill() sees the exit.
    wait = AsyncMock(side_effect=[TimeoutError, None])
    with (
        patch.object(vm, "_control_vm", new=AsyncMock()),
        patch("gns3server.utils.asyncio.wait_for_process_termination", new=wait),
    ):
        await vm.stop()
    assert running_subprocess_mock.terminate.called is not graceful
    running_subprocess_mock.kill.assert_called_once_with()
    assert wait.await_count == 2
    assert vm._process is None


@pytest.mark.asyncio
async def test_stop_fails_and_keeps_the_process_when_its_exit_cannot_be_confirmed(vm, running_subprocess_mock):
    vm._process = running_subprocess_mock
    vm.status = "started"
    with (
        patch("gns3server.utils.asyncio.wait_for_process_termination", new=AsyncMock(side_effect=TimeoutError)),
        patch.object(vm, "_stop_ubridge", new=AsyncMock()) as stop_ubridge,
    ):
        with pytest.raises(QemuError, match="did not exit"):
            await vm.stop()
    running_subprocess_mock.kill.assert_called_once_with()
    # Wipe checks this handle before it erases a disk.
    assert vm._process is running_subprocess_mock
    assert vm.status == "started"
    # The live guest keeps its datapath.
    stop_ubridge.assert_not_awaited()


@pytest.mark.asyncio
async def test_termination_callback(vm):

    vm.status = "started"
    with NotificationManager.instance().queue() as queue:
        await vm._termination_callback(0)
        assert vm.status == "stopped"

        await queue.get(1)  # Ping

        (action, event, kwargs) = await queue.get(1)
        assert action == "node.updated"
        assert event == vm


@pytest.mark.asyncio
async def test_termination_callback_error(vm, tmpdir):

    with open(str(tmpdir / "qemu.log"), "w+") as f:
        f.write("BOOMM")

    vm.status = "started"
    vm._stdout_file = str(tmpdir / "qemu.log")

    with NotificationManager.instance().queue() as queue:
        await vm._termination_callback(1)
        assert vm.status == "stopped"

        await queue.get(1)  # Ping

        (action, event, kwargs) = await queue.get(1)
        assert action == "node.updated"
        assert event == vm

        (action, event, kwargs) = await queue.get(1)
        assert action == "log.error"
        assert event["message"] == "QEMU process has stopped, return code: 1\nBOOMM"


@pytest.mark.asyncio
async def test_reload(vm):

    with asyncio_patch("gns3server.compute.qemu.QemuVM._control_vm") as m:
        await vm.reload()
        m.assert_called_with("system_reset")


@pytest.mark.asyncio
async def test_suspend(vm, running_subprocess_mock):

    vm._process = running_subprocess_mock
    with asyncio_patch("gns3server.compute.qemu.QemuVM._get_vm_status", return_value="running"):
        with asyncio_patch("gns3server.compute.qemu.QemuVM._control_vm") as m:
            await vm.suspend()
            m.assert_called_with("stop")


@pytest.mark.asyncio
async def test_add_nio_binding_udp(vm):

    nio = Qemu.instance().create_nio(
        {"type": "nio_udp", "lport": 4242, "rport": 4243, "rhost": "127.0.0.1", "filters": {}}
    )
    assert nio.lport == 4242
    await vm.adapter_add_nio_binding(0, nio)
    assert nio.lport == 4242


@pytest.mark.asyncio
async def test_port_remove_nio_binding(vm):

    nio = Qemu.instance().create_nio(
        {"type": "nio_udp", "lport": 4242, "rport": 4243, "rhost": "127.0.0.1", "filters": {}}
    )
    await vm.adapter_add_nio_binding(0, nio)
    await vm.adapter_remove_nio_binding(0)
    assert vm._ethernet_adapters[0].ports[0] is None


@pytest.mark.asyncio
async def test_close(vm, port_manager):

    with asyncio_patch("gns3server.compute.qemu.QemuVM.start_wrap_console"):
        with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
            await vm.start()

            console_port = vm.console

            await vm.close()

            # Raise an exception if the port is not free
            port_manager.reserve_tcp_port(console_port, vm.project)

            assert vm.is_running() is False


def test_set_qemu_path(vm, tmpdir, fake_qemu_binary):

    # Raise because none
    with pytest.raises(QemuError):
        vm.qemu_path = None

    # Should not crash with unicode characters
    path = str(tmpdir / "\u62ff" / "qemu-system-mips")

    os.makedirs(str(tmpdir / "\u62ff"))

    # Raise because file doesn't exists
    with pytest.raises(QemuError):
        vm.qemu_path = path

    with open(path, "w+") as f:
        f.write("1")

    # Raise because file is not executable
    with pytest.raises(QemuError):
        vm.qemu_path = path
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

    vm.qemu_path = path
    assert vm.qemu_path == path
    assert vm.platform == "mips"


def test_set_qemu_path_environ(vm, tmpdir, fake_qemu_binary):

    # It should find the binary in the path
    vm.qemu_path = "qemu-system-x86_64"

    assert vm.qemu_path == fake_qemu_binary
    assert vm.platform == "x86_64"


def test_set_qemu_path_windows(vm):

    bin_path = os.path.join(os.environ["PATH"], "qemu-system-x86_64w.EXE")
    open(bin_path, "w+").close()
    os.chmod(bin_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

    vm.qemu_path = bin_path

    assert vm.qemu_path == bin_path
    assert vm.platform == "x86_64"


def test_set_qemu_path_old_windows(vm):

    bin_path = os.path.join(os.environ["PATH"], "qemu.exe")
    open(bin_path, "w+").close()
    os.chmod(bin_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

    vm.qemu_path = bin_path

    assert vm.qemu_path == bin_path
    assert vm.platform == "i386"


def test_set_qemu_path_kvm_binary(vm, fake_qemu_binary):

    bin_path = os.path.join(os.environ["PATH"], "qemu-kvm")
    with open(bin_path, "w+") as f:
        f.write("1")
    os.chmod(bin_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

    # It should find the binary in the path
    vm.qemu_path = "qemu-kvm"

    assert vm.qemu_path.endswith("qemu-kvm")
    assert vm.platform == "x86_64"


@pytest.mark.asyncio
async def test_set_platform(compute_project, manager):

    manager.config_disk = None  # avoids conflict with config.img support
    with patch("shutil.which", return_value="/bin/qemu-system-x86_64") as which_mock:
        with patch("gns3server.compute.qemu.QemuVM._check_qemu_path"):
            vm = QemuVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, platform="x86_64")
            which_mock.assert_called_with("qemu-system-x86_64", path=mock.ANY)
    assert vm.platform == "x86_64"
    assert vm.qemu_path == "/bin/qemu-system-x86_64"


@pytest.mark.asyncio
async def test_disk_options(vm, tmpdir, fake_qemu_img_binary):

    vm._hda_disk_image = str(tmpdir / "test.qcow2")
    vm._hda_disk_interface = "ide"
    vm._hdb_disk_image = str(tmpdir / "test2.qcow2")
    open(vm._hda_disk_image, "w+").close()
    open(vm._hdb_disk_image, "w+").close()

    with asyncio_patch("gns3server.compute.qemu.qemu_vm.QemuVM._find_disk_file_format", return_value="qcow2"):
        with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()) as process:
            options = await vm._disk_options()
            assert process.called
            args, kwargs = process.call_args
            assert args == (
                fake_qemu_img_binary,
                "create",
                "-o",
                f"backing_file={vm._hda_disk_image}",
                "-F",
                "qcow2",
                "-f",
                "qcow2",
                os.path.join(vm.working_dir, "hda_disk.qcow2"),
            ) or args == (
                fake_qemu_img_binary,
                "create",
                "-o",
                f"backing_file={vm._hdb_disk_image}",
                "-F",
                "qcow2",
                "-f",
                "qcow2",
                os.path.join(vm.working_dir, "hdb_disk.qcow2"),
            )

    assert options == [
        "-drive",
        "file=" + os.path.join(vm.working_dir, "hda_disk.qcow2") + ",if=ide,index=0,media=disk,id=drive0",
        "-drive",
        "file=" + os.path.join(vm.working_dir, "hdb_disk.qcow2") + ",if=none,index=1,media=disk,id=drive1",
    ]


@pytest.mark.asyncio
async def test_cdrom_option(vm, tmpdir, fake_qemu_img_binary):

    vm._cdrom_image = str(tmpdir / "test.iso")
    open(vm._cdrom_image, "w+").close()

    options = await vm._build_command()

    assert " ".join(["-cdrom", str(tmpdir / "test.iso")]) in " ".join(options)


@pytest.mark.asyncio
async def test_bios_option(vm, tmpdir, fake_qemu_img_binary):

    vm._bios_image = str(tmpdir / "test.img")
    open(vm._bios_image, "w+").close()
    options = await vm._build_command()
    assert " ".join(["-bios", str(tmpdir / "test.img")]) in " ".join(options)


@pytest.mark.asyncio
async def test_uefi_boot_mode_option(vm, tmpdir, images_dir, fake_qemu_img_binary):

    vm._uefi = True

    # create fake OVMF files
    system_ovmf_firmware_path = "/usr/share/OVMF/OVMF_CODE_4M.fd"
    if os.path.exists(system_ovmf_firmware_path):
        ovmf_code_path = system_ovmf_firmware_path
    else:
        ovmf_code_path = os.path.join(images_dir, "OVMF_CODE_4M.fd")
        with open(ovmf_code_path, "w+") as f:
            f.write("1")
    ovmf_vars_path = os.path.join(images_dir, "OVMF_VARS_4M.fd")
    with open(ovmf_vars_path, "w+") as f:
        f.write("1")

    options = await vm._build_command()
    assert " ".join(["-drive", f"file={ovmf_code_path},if=pflash,unit=0,format=raw,readonly=on"]) in " ".join(options)
    assert " ".join(
        ["-drive", f"file={os.path.join(vm.working_dir, 'OVMF_VARS_4M.fd')},if=pflash,unit=1,format=raw"]
    ) in " ".join(options)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "guest_platform,dir_setting,code_name,vars_name",
    [
        ("x86_64", "ovmf_firmware_dir", "OVMF_CODE_4M.fd", "OVMF_VARS_4M.fd"),
        ("aarch64", "aavmf_firmware_dir", "AAVMF_CODE.fd", "AAVMF_VARS.fd"),
    ],
)
@pytest.mark.parametrize("system_code,system_vars", [(False, False), (True, True), (True, False), (False, True)])
async def test_uefi_firmware_selection(
    uefi_vm, tmp_path, images_dir, guest_platform, dir_setting, code_name, vars_name, system_code, system_vars
):

    vm = uefi_vm
    vm._uefi = True
    vm._platform = guest_platform
    firmware_dir = tmp_path / "firmware"
    firmware_dir.mkdir()
    setattr(vm.manager.config.settings.Qemu, dir_setting, str(firmware_dir))
    code_path = firmware_dir / code_name.lower() if system_code else Path(images_dir) / code_name
    vars_path = firmware_dir / vars_name.lower() if system_vars else Path(images_dir) / vars_name
    code_path.write_bytes(b"firmware")
    vars_path.write_bytes(b"initial variables")
    if guest_platform == "aarch64":
        # An old x86 variables store must not select x86 firmware for an ARM guest.
        (Path(vm.working_dir) / "OVMF_VARS.fd").write_bytes(b"x86 variables")

    options = vm._bios_option()
    vars_node_path = Path(vm.working_dir) / vars_name
    assert options == [
        "-drive",
        f"file={code_path},if=pflash,unit=0,format=raw,readonly=on",
        "-drive",
        f"file={vars_node_path},if=pflash,unit=1,format=raw",
        "-object",
        "rng-random,filename=/dev/urandom,id=rng0",
        "-device",
        "virtio-rng-pci,rng=rng0",
    ]
    assert vars_node_path.read_bytes() == b"initial variables"
    command = await vm._build_command()
    assert " ".join(options) in " ".join(command)
    vars_node_path.write_bytes(b"updated variables")
    assert vm._bios_option() == options
    assert vars_node_path.read_bytes() == b"updated variables"
    assert vars_path.read_bytes() == b"initial variables"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "guest_platform,dir_setting,code_name,vars_name",
    [
        ("x86_64", "ovmf_firmware_dir", "OVMF_CODE.fd", "OVMF_VARS.fd"),
        ("x86_64", "ovmf_firmware_dir", "OVMF_CODE_4M.fd", "OVMF_VARS_4M.fd"),
        ("aarch64", "aavmf_firmware_dir", "AAVMF_CODE.fd", "AAVMF_VARS.fd"),
    ],
)
async def test_uefi_existing_variables_store(
    uefi_vm, tmp_path, images_dir, guest_platform, dir_setting, code_name, vars_name
):

    vm = uefi_vm
    vm._uefi = True
    vm._platform = guest_platform
    setattr(vm.manager.config.settings.Qemu, dir_setting, str(tmp_path / "missing"))
    code_path = Path(images_dir) / code_name
    code_path.write_bytes(b"firmware")
    vars_node_path = Path(vm.working_dir) / vars_name
    vars_node_path.write_bytes(b"existing variables")

    options = vm._bios_option()
    assert options[:4] == [
        "-drive",
        f"file={code_path},if=pflash,unit=0,format=raw,readonly=on",
        "-drive",
        f"file={vars_node_path},if=pflash,unit=1,format=raw",
    ]
    assert vars_node_path.read_bytes() == b"existing variables"


@pytest.mark.asyncio
async def test_aarch64_uefi_variables_copy_error(uefi_vm, tmp_path):

    vm = uefi_vm
    vm._uefi = True
    vm._platform = "aarch64"
    (tmp_path / "AAVMF_CODE.fd").write_bytes(b"firmware")
    (tmp_path / "AAVMF_VARS.fd").write_bytes(b"variables")
    vm.manager.config.settings.Qemu.aavmf_firmware_dir = str(tmp_path)

    with patch("gns3server.compute.qemu.qemu_vm.shutil.copyfile", side_effect=OSError("Permission denied")):
        with pytest.raises(QemuError, match=r"Cannot copy AAVMF_VARS\.fd file"):
            vm._bios_option()


@pytest.mark.asyncio
async def test_uefi_with_bios_image_already_configured(vm, tmpdir, fake_qemu_img_binary):

    vm._bios_image = str(tmpdir / "test.img")
    vm._uefi = True
    with pytest.raises(QemuError):
        await vm._build_command()


@pytest.mark.asyncio
async def test_vnc_option(vm, fake_qemu_img_binary):

    vm._console_type = "vnc"
    vm._console = 5905
    options = await vm._build_command()
    assert "-vnc 127.0.0.1:5" in " ".join(options)


@pytest.mark.asyncio
async def test_spice_option(vm, fake_qemu_img_binary):

    vm._console_type = "spice"
    vm._console = 5905
    options = await vm._build_command()
    assert "-spice addr=127.0.0.1,port=5905,disable-ticketing=on" in " ".join(options)
    assert "-device virtio-gpu-pci" in " ".join(options)


@pytest.mark.asyncio
async def test_tpm_option(vm, tmpdir, fake_qemu_img_binary):

    vm._tpm = True
    tpm_sock = os.path.join(vm.temporary_directory, "swtpm.sock")
    with patch("os.path.exists", return_value=True) as os_path:
        options = await vm._build_command()
    assert f"-chardev socket,id=chrtpm,path={tpm_sock}" in " ".join(options)
    assert "-tpmdev emulator,id=tpm0,chardev=chrtpm" in " ".join(options)
    assert "-device tpm-tis,tpmdev=tpm0" in " ".join(options)


@pytest.mark.asyncio
async def test_disk_options_multiple_disk(vm, tmpdir, fake_qemu_img_binary):

    vm._hda_disk_image = str(tmpdir / "test0.qcow2")
    vm._hda_disk_interface = "ide"
    vm._hdb_disk_image = str(tmpdir / "test1.qcow2")
    vm._hdb_disk_interface = "ide"
    vm._hdc_disk_image = str(tmpdir / "test2.qcow2")
    vm._hdc_disk_interface = "ide"
    vm._hdd_disk_image = str(tmpdir / "test3.qcow2")
    vm._hdd_disk_interface = "ide"
    open(vm._hda_disk_image, "w+").close()
    open(vm._hdb_disk_image, "w+").close()
    open(vm._hdc_disk_image, "w+").close()
    open(vm._hdd_disk_image, "w+").close()

    with asyncio_patch("gns3server.compute.qemu.qemu_vm.QemuVM._find_disk_file_format", return_value="qcow2"):
        with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
            options = await vm._disk_options()

    assert options == [
        "-drive",
        "file=" + os.path.join(vm.working_dir, "hda_disk.qcow2") + ",if=ide,index=0,media=disk,id=drive0",
        "-drive",
        "file=" + os.path.join(vm.working_dir, "hdb_disk.qcow2") + ",if=ide,index=1,media=disk,id=drive1",
        "-drive",
        "file=" + os.path.join(vm.working_dir, "hdc_disk.qcow2") + ",if=ide,index=2,media=disk,id=drive2",
        "-drive",
        "file=" + os.path.join(vm.working_dir, "hdd_disk.qcow2") + ",if=ide,index=3,media=disk,id=drive3",
    ]


@pytest.mark.asyncio
async def test_set_process_priority(vm, fake_qemu_img_binary):

    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()) as process:
        vm._process = MagicMock()
        vm._process.pid = 42
        vm._process_priority = "low"
        await vm._set_process_priority()
        assert process.called
        args, kwargs = process.call_args
        assert args == ("renice", "-n", "5", "-p", "42")


@pytest.mark.asyncio
async def test_set_process_priority_normal(vm, fake_qemu_img_binary):

    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()) as process:
        vm._process = MagicMock()
        vm._process.pid = 42
        await vm._set_process_priority()
        assert not process.called


@pytest.mark.parametrize(
    ("host_machine", "expected"),
    [
        ("x86_64", ["-machine", "virt,gic-version=3", "-cpu", "neoverse-n1"]),
        ("aarch64", ["-machine", "virt,gic-version=host", "-cpu", "max"]),
        ("arm64", ["-machine", "virt,gic-version=host", "-cpu", "max"]),
    ],
)
def test_arm64_options(vm, host_machine, expected):
    vm._platform = "aarch64"
    with patch("gns3server.compute.qemu.qemu_vm.platform.machine", return_value=host_machine):
        assert vm._arm64_options("") == expected


def test_arm64_options_with_custom_cpu(vm):
    vm._platform = "aarch64"
    with patch("gns3server.compute.qemu.qemu_vm.platform.machine", return_value="x86_64"):
        assert vm._arm64_options("-cpu cortex-a72") == ["-machine", "virt,gic-version=3"]


def test_json(vm, compute_project):

    json = vm.asdict()
    assert json["name"] == vm.name
    assert json["project_id"] == compute_project.id
    assert json["startup_media_profile"] is None
    vm.startup_media_profile = "cisco-c8000v-autonomous"
    assert vm.asdict()["startup_media_profile"] == "cisco-c8000v-autonomous"


@pytest.mark.asyncio
async def test_control_vm(vm, running_subprocess_mock):

    vm._process = running_subprocess_mock
    vm._monitor = 4242
    reader = MagicMock()
    writer = MagicMock()
    with asyncio_patch("asyncio.open_connection", return_value=(reader, writer)):
        res = await vm._control_vm("test")
        writer.write.assert_called_with(b"test\n")
    assert res is None


@pytest.mark.asyncio
async def test_control_vm_expect_text(vm, running_subprocess_mock):

    vm._process = running_subprocess_mock
    reader = MagicMock()
    writer = MagicMock()
    with asyncio_patch("asyncio.open_connection", return_value=(reader, writer)):
        future = asyncio.Future()
        future.set_result(b"epic product")
        reader.readline.return_value = future

        vm._monitor = 4242
        res = await vm._control_vm("test", [b"epic"])
        writer.write.assert_called_with(b"test\n")

    assert res == "epic product"


@pytest.mark.asyncio
async def test_build_command(vm, fake_qemu_binary):

    os.environ["DISPLAY"] = "0:0"
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
        nio = vm._local_udp_tunnels[0][0]
        assert cmd == [
            fake_qemu_binary,
            "-name",
            "test",
            "-m",
            "256M",
            "-smp",
            "cpus=1,maxcpus=1,sockets=1",
            "-machine",
            "q35",
            "-boot",
            "order=c",
            "-net",
            "none",
            "-device",
            "i82801b11-bridge,id=dmi_pci_bridge1",
            "-device",
            "pci-bridge,id=pci-bridge1,bus=dmi_pci_bridge1,chassis_nr=0x1,addr=0x1,shpc=off",
            "-device",
            f"e1000,mac={vm._mac_address},bus=pci-bridge1,addr=0x00,netdev=gns3-0",
            "-netdev",
            f"socket,id=gns3-0,udp=127.0.0.1:{nio.rport},localaddr=127.0.0.1:{nio.lport}",
            "-uuid",
            vm.id,
            "-serial",
            f"telnet:127.0.0.1:{vm._internal_console_port},server,nowait",
            "-display",
            "none",
        ]


@pytest.mark.asyncio
async def test_build_command_console_none(vm):
    """
    A headless QEMU node (console_type none) builds a command line without a
    serial device: the console options for "none" used to fall through and
    return None, which made node start fail with a TypeError.
    """

    vm.console_type = "none"
    os.environ["DISPLAY"] = "0:0"
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
    assert "-serial" not in cmd
    assert "-netdev" in cmd


@pytest.mark.asyncio
async def test_build_command_manual_uuid(vm):
    """
    If user has set a UUID we keep it
    """

    vm.options = "-uuid e1c307a4-896f-11e6-81a5-3c07547807cc"
    os.environ["DISPLAY"] = "0:0"
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
        assert "e1c307a4-896f-11e6-81a5-3c07547807cc" in cmd
        assert vm.id not in cmd


@pytest.mark.asyncio
async def test_build_command_kvm_below_6_2(vm, fake_qemu_binary):
    """
    Qemu 2.4 introduce an issue with KVM
    """

    vm.manager.get_qemu_version = AsyncioMagicMock(return_value="6.1.0")
    with asyncio_patch("gns3server.compute.qemu.qemu_vm.QemuVM._run_with_hardware_acceleration", return_value=True):
        with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
            with pytest.raises(QemuError):
                await vm._build_command()


@pytest.mark.asyncio
async def test_build_command_without_display(vm):

    vm.manager.get_qemu_version = AsyncioMagicMock(return_value="6.2.0")
    os.environ["DISPLAY"] = ""
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
        print(cmd)
        assert "-display" in cmd
        assert "none" in cmd


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ("", ["-display", "none"]),
        ("-display gtk", []),
        ("-nographic", []),
        ("-curses", []),
        ("-sdl", []),
        ("-spice port=5900", []),
        ("-vnc 0.0.0.0:0", []),
    ],
)
async def test_disable_graphics(vm, options, expected):

    vm.options = options
    assert await vm._disable_graphics() == expected


@pytest.mark.asyncio
async def test_build_command_two_adapters(vm, fake_qemu_binary):

    vm.manager.get_qemu_version = AsyncioMagicMock(return_value="6.2.0")
    os.environ["DISPLAY"] = "0:0"
    vm.adapters = 2
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
        nio1 = vm._local_udp_tunnels[0][0]
        nio2 = vm._local_udp_tunnels[1][0]
        assert cmd == [
            fake_qemu_binary,
            "-name",
            "test",
            "-m",
            "256M",
            "-smp",
            "cpus=1,maxcpus=1,sockets=1",
            "-machine",
            "q35",
            "-boot",
            "order=c",
            "-net",
            "none",
            "-device",
            "i82801b11-bridge,id=dmi_pci_bridge1",
            "-device",
            "pci-bridge,id=pci-bridge1,bus=dmi_pci_bridge1,chassis_nr=0x1,addr=0x1,shpc=off",
            "-device",
            f"e1000,mac={vm._mac_address},bus=pci-bridge1,addr=0x00,netdev=gns3-0",
            "-netdev",
            f"socket,id=gns3-0,udp=127.0.0.1:{nio1.rport},localaddr=127.0.0.1:{nio1.lport}",
            "-device",
            f"e1000,mac={int_to_macaddress(macaddress_to_int(vm._mac_address) + 1)},bus=pci-bridge1,addr=0x01,netdev=gns3-1",
            "-netdev",
            f"socket,id=gns3-1,udp=127.0.0.1:{nio2.rport},localaddr=127.0.0.1:{nio2.lport}",
            "-uuid",
            vm.id,
            "-serial",
            f"telnet:127.0.0.1:{vm._internal_console_port},server,nowait",
            "-display",
            "none",
        ]


@pytest.mark.asyncio
async def test_build_command_two_adapters_mac_address(vm):
    """
    Should support multiple base vmac address
    """

    vm.adapters = 2
    vm.mac_address = "00:00:ab:0e:0f:09"
    mac_0 = vm._mac_address
    mac_1 = int_to_macaddress(macaddress_to_int(vm._mac_address) + 1)
    assert mac_0[:8] == "00:00:ab"
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
        assert f"e1000,mac={mac_0},bus=pci-bridge1,addr=0x00,netdev=gns3-0" in cmd
        assert f"e1000,mac={mac_1},bus=pci-bridge1,addr=0x01,netdev=gns3-1" in cmd

    vm.mac_address = "00:42:ab:0e:0f:0a"
    mac_0 = vm._mac_address
    mac_1 = int_to_macaddress(macaddress_to_int(vm._mac_address) + 1)
    assert mac_0[:8] == "00:42:ab"
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
        assert f"e1000,mac={mac_0},bus=pci-bridge1,addr=0x00,netdev=gns3-0" in cmd
        assert f"e1000,mac={mac_1},bus=pci-bridge1,addr=0x01,netdev=gns3-1" in cmd


@pytest.mark.asyncio
async def test_build_command_large_number_of_adapters(vm):
    """
    When we have more than 28 interface we need to add a pci bridge for
    additional interfaces (supported only with Qemu 2.4 and later)
    """

    vm.adapters = 100
    vm.mac_address = "00:00:ab:0e:0f:09"
    mac_0 = vm._mac_address
    mac_1 = int_to_macaddress(macaddress_to_int(vm._mac_address) + 1)
    assert mac_0[:8] == "00:00:ab"
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()

    # Count if we have 100 e1000 adapters in the command
    assert len([l for l in cmd if "e1000" in l]) == 100
    assert len(vm._ethernet_adapters) == 100

    assert f"e1000,mac={mac_0},bus=pci-bridge1,addr=0x00,netdev=gns3-0" in cmd
    assert f"e1000,mac={mac_1},bus=pci-bridge1,addr=0x01,netdev=gns3-1" in cmd
    assert "pci-bridge,id=pci-bridge0,bus=dmi_pci_bridge0,chassis_nr=0x1,addr=0x0,shpc=off" not in cmd
    assert "pci-bridge,id=pci-bridge1,bus=dmi_pci_bridge1,chassis_nr=0x1,addr=0x1,shpc=off" in cmd
    assert "pci-bridge,id=pci-bridge2,bus=dmi_pci_bridge2,chassis_nr=0x1,addr=0x2,shpc=off" in cmd
    assert "i82801b11-bridge,id=dmi_pci_bridge1" in cmd

    mac_29 = int_to_macaddress(macaddress_to_int(vm._mac_address) + 29)
    assert f"e1000,mac={mac_29},bus=pci-bridge1,addr=0x1d,netdev=gns3-29" in cmd
    mac_30 = int_to_macaddress(macaddress_to_int(vm._mac_address) + 30)
    assert f"e1000,mac={mac_30},bus=pci-bridge1,addr=0x1e,netdev=gns3-30" in cmd
    mac_74 = int_to_macaddress(macaddress_to_int(vm._mac_address) + 74)
    assert f"e1000,mac={mac_74},bus=pci-bridge3,addr=0x0a,netdev=gns3-74" in cmd


@pytest.mark.asyncio
async def test_build_command_with_virtio_net_pci_adapter(vm):
    """
    Test virtio-net-pci adapter which has parameters speed=1000 & duplex=full hard-coded
    """

    vm.adapters = 1
    vm.mac_address = "00:00:ab:0e:0f:09"
    vm._adapter_type = "virtio-net-pci"
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
    assert "virtio-net-pci,mac=00:00:ab:0e:0f:09,speed=10000,duplex=full,bus=gns3-pcie-0,addr=0x00,netdev=gns3-0" in cmd


@pytest.mark.asyncio
@pytest.mark.parametrize("guest_platform", ["aarch64", "i386", "x86_64"])
@pytest.mark.parametrize("adapter_type", ["e1000e", "igb", "virtio-net-pci", "vmxnet3"])
async def test_network_options_pcie_root_ports(vm, guest_platform, adapter_type):

    vm._platform = guest_platform
    vm.adapter_type = adapter_type
    vm.adapters = 9
    options = await vm._network_options()
    assert not any("pci-bridge" in option for option in options)
    for n in range(9):
        assert (
            f"pcie-root-port,id=gns3-pcie-{n},bus=pcie.0,addr=0x{2 + n // 8:x}.{n % 8},"
            f"multifunction=on,chassis={n + 1},hotplug=off"
        ) in options
        assert any(f",bus=gns3-pcie-{n},addr=0x00,netdev=gns3-{n}" in option for option in options)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 100, 232])
async def test_network_options_pcie_adapter_count(vm, count):

    vm.adapter_type = "virtio-net-pci"
    vm.adapters = count
    options = await vm._network_options()
    assert sum(option.startswith("pcie-root-port,") for option in options) == count
    assert sum(option.startswith("virtio-net-pci,") for option in options) == count
    if count:
        assert f",bus=gns3-pcie-{count - 1},addr=0x00,netdev=gns3-{count - 1}" in options[-3]


@pytest.mark.asyncio
async def test_network_options_too_many_pcie_adapters(vm):

    vm.adapter_type = "virtio-net-pci"
    vm.adapters = 233
    with pytest.raises(QemuError, match="At most 232 PCIe network adapters"):
        await vm._network_options()
    assert vm._local_udp_tunnels == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type", ["e1000e", "igb"])
async def test_network_options_pcie_io_space_limit(vm, adapter_type):

    vm.adapter_type = adapter_type
    vm.adapters = 10
    with pytest.raises(QemuError, match="exceeds PCI I/O space"):
        await vm._network_options()


@pytest.mark.asyncio
async def test_network_options_mixed_io_space_limit(vm):

    vm.adapters = 41
    vm.custom_adapters = [{"adapter_number": n, "adapter_type": "e1000e"} for n in range(8)]
    with pytest.raises(QemuError, match="exceeds PCI I/O space"):
        await vm._network_options()


@pytest.mark.asyncio
async def test_network_options_mixed_pci_and_pcie(vm):

    vm.adapters = 3
    vm.custom_adapters = [{"adapter_number": 1, "adapter_type": "virtio-net-pci", "mac_address": "00:00:ab:0e:0f:09"}]
    options = await vm._network_options()
    assert sum(option.startswith("pcie-root-port,") for option in options) == 1
    assert "pcie-root-port,id=gns3-pcie-1,bus=pcie.0,addr=0x2.0,multifunction=on,chassis=1,hotplug=off" in options
    assert (
        "virtio-net-pci,mac=00:00:ab:0e:0f:09,speed=10000,duplex=full,bus=gns3-pcie-1,addr=0x00,netdev=gns3-1"
        in options
    )
    assert any(",bus=pci-bridge1,addr=0x00,netdev=gns3-0" in option for option in options)
    assert any(",bus=pci-bridge1,addr=0x01,netdev=gns3-2" in option for option in options)


@pytest.mark.asyncio
async def test_network_options_other_platform_preserves_pci(vm):

    vm._platform = "ppc"
    vm.adapter_type = "virtio-net-pci"
    options = await vm._network_options()
    assert not any(option.startswith("pcie-root-port,") for option in options)
    assert any(",bus=pci-bridge1,addr=0x00,netdev=gns3-0" in option for option in options)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [32, 33, 275])
async def test_network_options_legacy_bridge_capacity(vm, count):

    vm.adapters = count
    options = await vm._network_options()
    assert sum(option.startswith("pci-bridge,") for option in options) == (count + 31) // 32
    assert sum(option.startswith("e1000,") for option in options) == count
    assert not any(option.startswith("pcie-root-port,") for option in options)


@pytest.mark.parametrize("guest_platform", ["i386", "x86_64"])
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], ["-machine", "q35"]),
        (["-machine", "q35"], []),
        (["-M", "pc-q35-6.2"], []),
        (["-machine", "type=q35,accel=tcg"], []),
    ],
)
def test_machine_options_q35(vm, guest_platform, options, expected):

    vm._platform = guest_platform
    assert vm._machine_options(options) == expected
    assert vm._uses_pcie_network_layout(options)


@pytest.mark.parametrize(
    ("guest_platform", "machine"),
    [("x86_64", "pc"), ("i386", "type=pc-i440fx-6.2"), ("aarch64", "virtually-not-virt")],
)
def test_machine_options_custom_machine_uses_legacy_layout(vm, guest_platform, machine):

    vm._platform = guest_platform
    with patch("gns3server.compute.qemu.qemu_vm.platform.machine", return_value="x86_64"):
        expected = ["-cpu", "neoverse-n1"] if guest_platform == "aarch64" else []
        assert vm._machine_options(["-machine", machine]) == expected
    assert not vm._uses_pcie_network_layout(["-machine", machine])


def test_a_boot_media_profile_can_require_the_pc_machine(vm):
    """The ASAv boot script only sees its CD-ROM on the pc machine, never on q35."""

    vm._platform = "x86_64"
    vm.startup_media_profile = "cisco-asav"
    assert vm._machine_options([]) == ["-machine", "pc"]
    assert not vm._uses_pcie_network_layout()
    # A machine the user set explicitly always wins.
    assert vm._machine_options(["-machine", "q35"]) == []
    assert vm._uses_pcie_network_layout(["-machine", "q35"])


@pytest.mark.parametrize("profile", [None, "", "cisco-viptela", "cisco-c8000v-autonomous"])
def test_profiles_without_a_machine_requirement_keep_the_default(vm, profile):

    vm._platform = "x86_64"
    vm.startup_media_profile = profile
    assert vm._machine_options([]) == ["-machine", "q35"]
    assert vm._uses_pcie_network_layout()


def test_machine_options_arm64(vm):

    vm._platform = "aarch64"
    with patch("gns3server.compute.qemu.qemu_vm.platform.machine", return_value="x86_64"):
        assert vm._machine_options(["-machine", "type=virt-6.2", "-cpu", "cortex-a72"]) == []
        assert vm._uses_pcie_network_layout(["-machine", "type=virt-6.2", "-cpu", "cortex-a72"])


def test_machine_options_other_platform(vm):

    vm._platform = "ppc"
    assert vm._machine_options(["-machine", "mac99"]) == []


@pytest.mark.asyncio
async def test_build_command_pcie_ports_precede_other_devices(vm):

    vm.adapter_type = "virtio-net-pci"
    disk_device = "virtio-blk-pci,id=test-disk"
    with (
        asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()),
        patch.object(vm, "_disk_options", new=AsyncioMagicMock(return_value=["-device", disk_device])),
    ):
        cmd = await vm._build_command()
    root_port = next(option for option in cmd if option.startswith("pcie-root-port,"))
    assert cmd.index(root_port) < cmd.index(disk_device)
    assert cmd.index(root_port) < cmd.index("-serial")


@pytest.mark.asyncio
async def test_build_command_custom_machine_uses_legacy_network_layout(vm):

    vm._platform = "x86_64"
    vm._options = "-machine pc"
    vm.adapters = 1
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
    assert cmd[-2:] == ["-machine", "pc"]
    assert not any(option.startswith("pcie-root-port,") for option in cmd)
    assert any(option.startswith("pci-bridge,") for option in cmd)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guest_platform", "options", "count"),
    [
        ("mipsel", "-M malta", 0),
        ("mipsel", "-M malta", 1),
        ("mipsel", "-M malta -machine accel=tcg", 5),
        ("mips", "-machine type=malta,accel=tcg", 1),
        ("mips64el", "-machine malta", 33),
        ("mips64", "-machine malta", 1),
    ],
)
async def test_build_command_malta_pci_bridges(vm, guest_platform, options, count):

    vm._platform = guest_platform
    vm._options = options
    vm.adapters = count
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()

    assert not any("dmi_pci_bridge" in arg or arg.startswith("i82801b11-bridge,") for arg in cmd)
    assert [arg for arg in cmd if arg.startswith("pci-bridge,")] == [
        f"pci-bridge,id=pci-bridge{i},chassis_nr={i},shpc=off" for i in range(1, (count + 31) // 32 + 1)
    ]
    nics = [arg for arg in cmd if arg.startswith("e1000,")]
    assert len(nics) == count
    for i, nic in enumerate(nics):
        assert f",bus=pci-bridge{i // 32 + 1},addr=0x{i % 32:02x},netdev=gns3-{i}" in nic


@pytest.mark.asyncio
async def test_build_command_other_mips_machine_keeps_legacy_layout(vm):

    vm._platform = "mipsel"
    vm._options = "-M mipssim"
    vm.adapters = 1
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
    assert "i82801b11-bridge,id=dmi_pci_bridge1" in cmd


@pytest.mark.asyncio
async def test_build_command_custom_adapter_without_type(vm):
    """
    A custom adapter that only renames a port is saved with "adapter_type": null:
    the node's adapter type applies instead of "-device None", which QEMU rejects.
    """

    vm.adapters = 1
    vm.mac_address = "00:00:ab:0e:0f:09"
    vm.custom_adapters = [{"adapter_number": 0, "port_name": "sfp1", "adapter_type": None, "mac_address": None}]
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
        cmd = await vm._build_command()
    assert "e1000,mac=00:00:ab:0e:0f:09,bus=pci-bridge1,addr=0x00,netdev=gns3-0" in cmd


@pytest.mark.asyncio
async def test_build_command_with_invalid_options(vm):

    vm.options = "'test"
    with pytest.raises(QemuError):
        await vm._build_command()


@pytest.mark.asyncio
async def test_build_command_with_forbidden_options(vm):

    vm.options = "-blockdev"
    with pytest.raises(QemuError):
        await vm._build_command()


async def _build_command_with_kvm(vm, clocksource):
    """
    Builds the command line as on a KVM host whose kernel uses the given clocksource.
    """

    with asyncio_patch("gns3server.compute.qemu.qemu_vm.QemuVM._run_with_hardware_acceleration", return_value=True):
        with patch("gns3server.compute.qemu.qemu_vm.host_clocksource", return_value=clocksource):
            with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
                return await vm._build_command()


@pytest.mark.asyncio
@pytest.mark.parametrize("clocksource", ["hyperv_clocksource_tsc_page", "hyperv_clocksource_msr"])
async def test_build_command_kvmclock_off_on_hyperv_host(vm, clocksource):
    """
    A host running on Hyper-V without a usable TSC falls back to a Hyper-V clocksource:
    kvmclock runs away in KVM guests there (Linux guests panic with soft lockups) and
    TSC deadline timers fire far too late (guests hang), so both are turned off on
    QEMU's default CPU model.
    """

    cmd = await _build_command_with_kvm(vm, clocksource)
    assert "accel=kvm" in cmd
    assert cmd[cmd.index("-cpu") + 1] == "qemu64,kvmclock=off,tsc-deadline=off"


@pytest.mark.asyncio
@pytest.mark.parametrize("clocksource", ["tsc", None])
async def test_build_command_kvmclock_kept_on_other_hosts(vm, clocksource):

    cmd = await _build_command_with_kvm(vm, clocksource)
    assert "accel=kvm" in cmd
    assert "-cpu" not in cmd


@pytest.mark.asyncio
async def test_build_command_kvmclock_kept_without_kvm(vm):

    with patch("gns3server.compute.qemu.qemu_vm.host_clocksource", return_value="hyperv_clocksource_tsc_page"):
        with asyncio_patch("asyncio.create_subprocess_exec", return_value=MagicMock()):
            cmd = await vm._build_command()
    assert "-cpu" not in cmd


@pytest.mark.asyncio
async def test_build_command_kvmclock_off_on_user_cpu(vm):
    """
    A -cpu given in the additional options keeps its model and gets the features turned off.
    """

    vm.options = "-nographic -cpu host"
    cmd = await _build_command_with_kvm(vm, "hyperv_clocksource_tsc_page")
    assert cmd.count("-cpu") == 1
    assert cmd[cmd.index("-cpu") + 1] == "host,kvmclock=off,tsc-deadline=off"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cpu,expected",
    [
        ("host,kvmclock=on", "host,kvmclock=on,tsc-deadline=off"),
        ("max,-kvmclock,+tsc-deadline", "max,-kvmclock,+tsc-deadline"),
    ],
)
async def test_build_command_kvmclock_user_choice_kept(vm, cpu, expected):

    vm.options = f"-cpu {cpu}"
    cmd = await _build_command_with_kvm(vm, "hyperv_clocksource_tsc_page")
    assert cmd.count("-cpu") == 1
    assert cmd[cmd.index("-cpu") + 1] == expected


@pytest.mark.asyncio
async def test_build_command_kvmclock_off_i386(vm):

    vm._platform = "i386"
    cmd = await _build_command_with_kvm(vm, "hyperv_clocksource_tsc_page")
    assert cmd[cmd.index("-cpu") + 1] == "qemu32,kvmclock=off,tsc-deadline=off"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting,clocksource,kvmclock_off",
    [
        ("disabled", "tsc", True),
        ("enabled", "hyperv_clocksource_tsc_page", False),
    ],
)
async def test_build_command_kvmclock_setting(vm, setting, clocksource, kvmclock_off):

    vm.manager.config.settings.Qemu.kvmclock = setting
    cmd = await _build_command_with_kvm(vm, clocksource)
    assert ("qemu64,kvmclock=off,tsc-deadline=off" in cmd) is kvmclock_off


def test_host_clocksource(monkeypatch, tmpdir):

    path = tmpdir / "current_clocksource"
    monkeypatch.setattr("gns3server.compute.qemu.qemu_vm.CLOCKSOURCE_PATH", str(path))
    assert host_clocksource() is None
    path.write_text("hyperv_clocksource_tsc_page\n", encoding="utf-8")
    assert host_clocksource() == "hyperv_clocksource_tsc_page"


def test_hda_disk_image(vm, images_dir):

    open(os.path.join(images_dir, "test1"), "w+").close()
    vm.hda_disk_image = os.path.join(images_dir, "test1")
    assert vm.hda_disk_image == force_unix_path(os.path.join(images_dir, "test1"))
    open(os.path.join(images_dir, "QEMU", "test2"), "w+").close()
    vm.hda_disk_image = "test2"
    assert vm.hda_disk_image == force_unix_path(os.path.join(images_dir, "QEMU", "test2"))


def test_delete_disk_image_removes_cached_checksum(vm):

    disk_path = os.path.join(vm.working_dir, "hda_disk.qcow2")
    checksum_path = disk_path + ".md5sum"
    open(disk_path, "w+").close()
    open(checksum_path, "w+").close()

    vm.delete_disk_image("hda_disk.qcow2")

    assert not os.path.exists(disk_path)
    assert not os.path.exists(checksum_path)


@pytest.mark.asyncio
async def test_hda_disk_image_non_linked_clone(vm, images_dir, compute_project, manager, fake_qemu_binary):
    """
    Two non linked can't use the same image at the same time
    """

    open(os.path.join(images_dir, "test1"), "w+").close()
    vm.linked_clone = False
    vm.hda_disk_image = os.path.join(images_dir, "test1")
    vm.manager._nodes[vm.id] = vm

    vm2 = QemuVM("test", "00010203-0405-0607-0809-0a0b0c0d0eaa", compute_project, manager, qemu_path=fake_qemu_binary)
    vm2.linked_clone = False
    with pytest.raises(QemuError):
        vm2.hda_disk_image = os.path.join(images_dir, "test1")


def test_hda_disk_image_ova(vm, images_dir):

    os.makedirs(os.path.join(images_dir, "QEMU", "test.ovf"))
    open(os.path.join(images_dir, "QEMU", "test.ovf", "test.vmdk"), "w+").close()
    vm.hda_disk_image = "test.ovf/test.vmdk"
    assert vm.hda_disk_image == force_unix_path(os.path.join(images_dir, "QEMU", "test.ovf", "test.vmdk"))


def test_hdb_disk_image(vm, images_dir):

    open(os.path.join(images_dir, "test1"), "w+").close()
    vm.hdb_disk_image = os.path.join(images_dir, "test1")
    assert vm.hdb_disk_image == force_unix_path(os.path.join(images_dir, "test1"))
    open(os.path.join(images_dir, "QEMU", "test2"), "w+").close()
    vm.hdb_disk_image = "test2"
    assert vm.hdb_disk_image == force_unix_path(os.path.join(images_dir, "QEMU", "test2"))


def test_hdc_disk_image(vm, images_dir):

    open(os.path.join(images_dir, "test1"), "w+").close()
    vm.hdc_disk_image = os.path.join(images_dir, "test1")
    assert vm.hdc_disk_image == force_unix_path(os.path.join(images_dir, "test1"))
    open(os.path.join(images_dir, "QEMU", "test2"), "w+").close()
    vm.hdc_disk_image = "test2"
    assert vm.hdc_disk_image == force_unix_path(os.path.join(images_dir, "QEMU", "test2"))


def test_hdd_disk_image(vm, images_dir):

    open(os.path.join(images_dir, "test1"), "w+").close()
    vm.hdd_disk_image = os.path.join(images_dir, "test1")
    assert vm.hdd_disk_image == force_unix_path(os.path.join(images_dir, "test1"))
    open(os.path.join(images_dir, "QEMU", "test2"), "w+").close()
    vm.hdd_disk_image = "test2"
    assert vm.hdd_disk_image == force_unix_path(os.path.join(images_dir, "QEMU", "test2"))


def test_initrd(vm, images_dir):

    open(os.path.join(images_dir, "test1"), "w+").close()
    vm.initrd = os.path.join(images_dir, "test1")
    assert vm.initrd == force_unix_path(os.path.join(images_dir, "test1"))
    open(os.path.join(images_dir, "QEMU", "test2"), "w+").close()
    vm.initrd = "test2"
    assert vm.initrd == force_unix_path(os.path.join(images_dir, "QEMU", "test2"))


def test_initrd_asa(vm, images_dir):

    with patch("gns3server.compute.project.Project.emit") as mock:
        open(os.path.join(images_dir, "asa842-initrd.gz"), "w+").close()
        vm.initrd = os.path.join(images_dir, "asa842-initrd.gz")
        assert vm.initrd == force_unix_path(os.path.join(images_dir, "asa842-initrd.gz"))
        assert mock.called


def test_options(vm):
    vm.kvm = False
    vm.options = "-usb"
    assert vm.options == "-usb"
    assert vm.kvm is False

    vm.options = "-no-kvm"
    assert vm.options == "-machine accel=tcg"

    vm.options = "-enable-kvm"
    assert vm.options == "-machine accel=kvm"


def test_get_qemu_img(vm, tmpdir):

    open(str(tmpdir / "qemu-system-x86_64"), "w+").close()
    open(str(tmpdir / "qemu-img"), "w+").close()
    vm._qemu_path = str(tmpdir / "qemu-system-x86_64")
    assert vm._get_qemu_img() == str(tmpdir / "qemu-img")


# def test_get_qemu_img_not_exist(vm, tmpdir):
#
#     open(str(tmpdir / "qemu-system-x86_64"), "w+").close()
#     vm._qemu_path = str(tmpdir / "qemu-system-x86_64")
#     with pytest.raises(QemuError):
#         vm._get_qemu_img()


@pytest.mark.asyncio
async def test_run_with_kvm(vm):

    with (
        patch("gns3server.compute.qemu.qemu_vm.platform.machine", return_value="x86_64"),
        patch("os.path.exists", return_value=True) as os_path,
    ):
        vm.manager.config.settings.Qemu.enable_hardware_acceleration = True
        assert await vm._run_with_hardware_acceleration("qemu-system-x86_64", "") is True
        os_path.assert_called_with("/dev/kvm")


@pytest.mark.asyncio
async def test_run_with_kvm_arm64(vm):

    with (
        patch("gns3server.compute.qemu.qemu_vm.platform.machine", return_value="aarch64"),
        patch("os.path.exists", return_value=True) as os_path,
    ):
        vm.manager.config.settings.Qemu.enable_hardware_acceleration = True
        assert await vm._run_with_hardware_acceleration("qemu-system-aarch64", "") is True
        os_path.assert_called_with("/dev/kvm")


@pytest.mark.asyncio
async def test_run_with_kvm_options_no_kvm(vm):

    with patch("os.path.exists", return_value=True) as os_path:
        vm.manager.config.settings.Qemu.enable_hardware_acceleration = True
        assert await vm._run_with_hardware_acceleration("qemu-system-x86_64", "-machine accel=tcg") is False


@pytest.mark.asyncio
async def test_run_with_kvm_not_x86(vm):

    with (
        patch("gns3server.compute.qemu.qemu_vm.platform.machine", return_value="x86_64"),
        patch("os.path.exists", return_value=True),
    ):
        vm.manager.config.settings.Qemu.enable_hardware_acceleration = True
        vm.manager.config.settings.Qemu.require_hardware_acceleration = True
        with pytest.raises(QemuError):
            await vm._run_with_hardware_acceleration("qemu-system-arm", "")


@pytest.mark.asyncio
async def test_run_with_kvm_dev_kvm_missing(vm):

    with (
        patch("gns3server.compute.qemu.qemu_vm.platform.machine", return_value="x86_64"),
        patch("os.path.exists", return_value=False),
    ):
        vm.manager.config.settings.Qemu.enable_hardware_acceleration = True
        vm.manager.config.settings.Qemu.require_hardware_acceleration = True
        with pytest.raises(QemuError):
            await vm._run_with_hardware_acceleration("qemu-system-x86_64", "")


@pytest.mark.asyncio
async def test_two_cdrom_images(vm, images_dir):
    installer = Path(images_dir) / "installer.iso"
    drivers = Path(images_dir) / "virtio,drivers.iso"
    installer.touch()
    drivers.touch()
    vm.cdrom_image = str(installer)
    vm.cdrom2_image = str(drivers)
    assert vm._cdrom_option() == [
        "-cdrom",
        str(installer),
        "-drive",
        f"file={str(drivers).replace(',', ',,')},if=ide,index=3,media=cdrom,readonly=on",
    ]
    assert vm.asdict()["cdrom2_image"].endswith("virtio,drivers.iso")
    vm.cdrom2_image = ""
    assert vm._cdrom_option() == ["-cdrom", str(installer)]


@pytest.mark.asyncio
@pytest.mark.parametrize("config_disk", [False, True])
async def test_second_cdrom_ide_conflict(vm, images_dir, config_disk):
    iso = Path(images_dir) / "drivers.iso"
    iso.touch()
    vm.cdrom2_image = str(iso)
    vm._hdd_disk_interface = "ide"
    vm._create_config_disk = config_disk
    if not config_disk:
        vm._hdd_disk_image = str(iso)
    with pytest.raises(QemuError, match="second CDROM"):
        vm._cdrom_option()


@pytest.mark.asyncio
async def test_first_cdrom_ide_conflict(vm, images_dir):
    iso = Path(images_dir) / "installer.iso"
    iso.touch()
    vm.cdrom_image = str(iso)
    vm._hdc_disk_image = str(iso)
    vm._hdc_disk_interface = "ide"
    with pytest.raises(QemuError, match="IDE hdc disk"):
        vm._cdrom_option()


@pytest.mark.asyncio
@pytest.mark.parametrize("interface", ["virtio", "scsi", "sata", "nvme"])
@pytest.mark.parametrize("cdrom_count", [1, 2])
async def test_four_non_ide_disks_with_cdroms(vm, images_dir, interface, cdrom_count):
    iso = Path(images_dir) / "installer.iso"
    iso.touch()
    vm.cdrom_image = str(iso)
    for drive in "abcd":
        disk = Path(images_dir) / f"hd{drive}.qcow2"
        disk.touch()
        setattr(vm, f"_hd{drive}_disk_image", str(disk))
        setattr(vm, f"_hd{drive}_disk_interface", interface)
    expected = ["-cdrom", str(iso)]
    if cdrom_count == 2:
        vm.cdrom2_image = str(iso)
        expected.extend(["-drive", f"file={iso},if=ide,index=3,media=cdrom,readonly=on"])
    assert vm._cdrom_option() == expected
    vm.linked_clone = False
    with patch.object(vm, "_qemu_img_exec", new_callable=AsyncioMagicMock, return_value=0):
        disk_options = await vm._disk_options()
    assert sum(option.startswith("file=") for option in disk_options) == 4


@pytest.fixture
def cdrom_monitor(vm):
    reader = asyncio.StreamReader()
    reader.feed_data(b"QEMU monitor\r\n(qemu) ")
    writer = MagicMock()
    writer.drain = AsyncioMagicMock()
    state = {"blocks": "ide1-cd0: installer.iso\r\nide1-cd1: drivers.iso\r\n", "error": ""}

    def respond(data):
        command = data.decode("utf-8").strip()
        output = state["blocks"] if command == "info block" else state["error"]
        reader.feed_data(data.rstrip(b"\n") + b"\r\n" + output.encode("utf-8") + b"(qemu) ")

    writer.write.side_effect = respond
    with (
        patch.object(vm, "is_running", return_value=True),
        patch.object(
            vm, "_open_qemu_monitor_connection_vm", new_callable=AsyncioMagicMock, return_value=(reader, writer)
        ),
    ):
        yield state, writer


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["drivers with spaces.iso", "drivers-雪.iso", "drivers (qemu) .iso"])
async def test_second_cdrom_update(vm, images_dir, cdrom_monitor, filename):
    iso = Path(images_dir) / filename
    iso.touch()
    state, writer = cdrom_monitor
    await vm.update_property("cdrom2_image", str(iso))
    assert writer.write.call_args_list[0] == mock.call(b"info block\n")
    command = writer.write.call_args_list[1].args[0].decode("ascii")
    encoded_filename = json.loads(command.removeprefix("change ide1-cd1 -f ").strip())
    if encoded_filename.startswith("json:"):
        assert json.loads(encoded_filename[5:])["file"]["filename"] == str(iso)
    else:
        assert encoded_filename == str(iso)
    assert vm.cdrom2_image == str(iso)
    writer.close.assert_called_once()


@pytest.mark.asyncio
async def test_second_cdrom_eject(vm, cdrom_monitor):
    state, writer = cdrom_monitor
    await vm.update_property("cdrom2_image", "")
    writer.write.assert_called_with(b"eject -f ide1-cd1\n")


@pytest.mark.asyncio
async def test_second_cdrom_hot_add_requires_restart(vm, images_dir, cdrom_monitor):
    iso = Path(images_dir) / "drivers.iso"
    iso.touch()
    state, writer = cdrom_monitor
    state["blocks"] = "ide1-cd0: installer.iso\r\n"
    vm._command_line_changed = False
    with pytest.raises(QemuError, match="Stop the VM"):
        await vm.update_property("cdrom2_image", str(iso))
    assert vm.cdrom2_image == ""
    assert not vm._command_line_changed
    assert writer.write.call_count == 1


@pytest.mark.asyncio
async def test_missing_other_iso_does_not_block_media_swap(vm, images_dir, cdrom_monitor):
    iso = Path(images_dir) / "installer.iso"
    iso.touch()
    vm._cdrom2_image = str(Path(images_dir) / "deleted.iso")
    await vm.update_property("cdrom_image", str(iso))
    assert vm.cdrom_image == str(iso)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["Error: media change failed", "change: filename expected"])
@pytest.mark.parametrize("original_deleted", [False, True])
async def test_cdrom_monitor_error_preserves_previous_image(vm, images_dir, cdrom_monitor, error, original_deleted):
    original = Path(images_dir) / "original.iso"
    original.touch()
    replacement = Path(images_dir) / "replacement.iso"
    replacement.touch()
    vm.cdrom2_image = str(original)
    if original_deleted:
        original.unlink()
    state, writer = cdrom_monitor
    state["error"] = error + "\r\n"
    with pytest.raises(QemuError, match=error):
        await vm.update_property("cdrom2_image", str(replacement))
    assert vm.cdrom2_image == str(original)
    writer.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [0, 1])
async def test_sata_cdrom_with_ide_disks(vm, images_dir, slot):
    iso = Path(images_dir) / "installer,drivers.iso"
    iso.touch()
    image_name = "cdrom_image" if slot == 0 else "cdrom2_image"
    interface_name = "cdrom_interface" if slot == 0 else "cdrom2_interface"
    setattr(vm, image_name, str(iso))
    setattr(vm, interface_name, "sata")
    vm._hdc_disk_image = vm._hdd_disk_image = str(iso)
    vm._hdc_disk_interface = vm._hdd_disk_interface = "ide"
    assert vm._cdrom_option() == [
        "-device",
        f"ich9-ahci,id=cdrom-ahci{slot}",
        "-drive",
        f"file={str(iso).replace(',', ',,')},if=none,id=sata-cdrom{slot},media=cdrom,readonly=on",
        "-device",
        f"ide-cd,drive=sata-cdrom{slot},bus=cdrom-ahci{slot}.0",
    ]
    assert vm.asdict()[interface_name] == "sata"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["cdrom_interface", "cdrom2_interface"])
async def test_cdrom_interface_change_requires_stopped_vm(vm, name):
    with patch.object(vm, "is_running", return_value=True):
        with pytest.raises(QemuError, match="Stop the VM"):
            await vm.update_property(name, "sata")
    assert getattr(vm, name) == "ide"


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [0, 1])
async def test_sata_cdrom_media_update(vm, images_dir, cdrom_monitor, slot):
    state, writer = cdrom_monitor
    setattr(vm, "_cdrom_interface" if slot == 0 else "_cdrom2_interface", "sata")
    state["blocks"] = f"sata-cdrom{slot} (#block123): old.iso\r\n"
    iso = Path(images_dir) / "new.iso"
    iso.touch()
    await vm.update_property("cdrom_image" if slot == 0 else "cdrom2_image", str(iso))
    writer.write.assert_called_with(f'change sata-cdrom{slot} -f "{iso}"\n'.encode())


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["cdrom_image", "cdrom2_image"])
async def test_cdrom_broken_symlink_error_includes_target(vm, images_dir, name):
    target = Path(images_dir) / "missing.iso"
    link = Path(images_dir) / "linked.iso"
    link.symlink_to(target)
    setattr(vm, f"_{name}", str(link))
    with pytest.raises(QemuError, match="linked to") as error:
        vm._cdrom_option()
    assert str(target) in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [0, 1])
async def test_sata_cdrom_eject(vm, cdrom_monitor, slot):
    state, writer = cdrom_monitor
    setattr(vm, "_cdrom_interface" if slot == 0 else "_cdrom2_interface", "sata")
    state["blocks"] = f"sata-cdrom{slot}: empty\r\n"
    await vm.update_property("cdrom_image" if slot == 0 else "cdrom2_image", "")
    writer.write.assert_called_with(f"eject -f sata-cdrom{slot}\n".encode())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile,filename,drive_options",
    [
        pytest.param(
            "cisco-c8000v-autonomous",
            ISO_MEDIA_FILENAME,
            "if=ide,index=2,media=cdrom,format=raw,readonly=on",
            id="iso",
        ),
        pytest.param(
            "cisco-iosv",
            DISK_MEDIA_FILENAME,
            "if=virtio,index=1,media=disk,format=raw,id=startup-media",
            id="fat",
        ),
    ],
)
async def test_startup_media_follows_the_boot_disk_without_changing_boot_order(
    vm, media_journal, monkeypatch, profile, filename, drive_options
):
    from gns3server.services.configurations.shared.startup_journal import mark_started

    # Virtio disks take their PCI slots in command-line order, so the boot disk must come first.
    boot_disk = "file=/disks/hda_disk.qcow2,if=virtio,index=0,media=disk,id=drive0"
    monkeypatch.setattr(vm, "_disk_options", AsyncMock(return_value=["-drive", boot_disk]))
    drive = f"file={Path(vm.working_dir) / filename},{drive_options}"
    media_journal("clean", profile)
    assert not any(filename in argument for argument in await vm._build_command())
    media_journal("prepared", profile)
    command = await vm._build_command()
    index = command.index(drive)
    assert command[index - 1] == "-drive"
    assert command.index(boot_disk) < index
    assert command[command.index("-boot") + 1] == "order=c"
    if filename == DISK_MEDIA_FILENAME:
        assert not any("media=cdrom" in argument for argument in command)
    mark_started(vm)
    assert not any(filename in argument for argument in await vm._build_command())


@pytest.mark.asyncio
async def test_a_boot_media_start_failing_after_the_launch_still_consumes_the_preparation(vm, media_journal):
    from gns3server.services.configurations.shared.startup_journal import runtime

    media_journal("prepared")
    process = MagicMock(returncode=None, pid=1234)
    with (
        patch.object(vm, "_start_ubridge", new=AsyncMock()),
        patch.object(vm, "_prepare_tap_datapath", new=AsyncMock()),
        patch.object(vm, "_build_command", new=AsyncMock(return_value=["qemu"])),
        patch.object(vm, "_check_requirements", new=AsyncMock(), create=True),
        patch.object(vm, "_set_process_priority", new=AsyncMock(side_effect=OSError("no cpulimit"))),
        asyncio_patch("asyncio.create_subprocess_exec", return_value=process),
    ):
        with pytest.raises(OSError):
            await vm.start()
    assert vm.is_running()
    assert runtime(vm)["state"] == "initialized"


def _gpt_head(type_guid, active_mbr_type=None):
    """
    First 34 sectors of a disk with a GPT holding one partition of the given type,
    and optionally an active MBR partition.
    """

    data = bytearray(34 * 512)
    data[512:520] = b"EFI PART"
    struct.pack_into("<QII", data, 512 + 72, 2, 128, 128)
    data[1024:1040] = uuid.UUID(type_guid).bytes_le
    if active_mbr_type is not None:
        data[446], data[450] = 0x80, active_mbr_type
    return bytes(data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head, expect_warning",
    [
        (_gpt_head("C12A7328-F81F-11D2-BA4B-00A0C93EC93B"), True),  # EFI System Partition
        (_gpt_head("C12A7328-F81F-11D2-BA4B-00A0C93EC93B", 0x83), False),  # also boots in BIOS mode (MikroTik CHR)
        (_gpt_head("C12A7328-F81F-11D2-BA4B-00A0C93EC93B", 0xEE), True),  # active protective MBR entry
        (_gpt_head("0FC63DAF-8483-4772-8E79-3D69D8477DE4"), False),  # Linux filesystem only
        (bytes(34 * 512), False),  # MBR / no GPT
        (None, False),  # qemu-img dd failed, no output file
    ],
)
async def test_warn_if_uefi_disk_in_bios_mode(vm, tmpdir, fake_qemu_img_binary, head, expect_warning):

    async def fake_dd(*args, **kwargs):
        if head is not None:  # emulate "qemu-img dd ... of=<file>"
            Path(args[-1].removeprefix("of=")).write_bytes(head)
        return ""

    with patch.object(vm.project, "emit") as mock_emit:
        with asyncio_patch("gns3server.compute.qemu.qemu_vm.QemuVM._find_disk_file_format", return_value="qcow2"):
            with patch("gns3server.compute.qemu.qemu_vm.subprocess_check_output", side_effect=fake_dd):
                await vm._warn_if_uefi_disk_in_bios_mode(str(tmpdir / "test.qcow2"))

        assert mock_emit.called == expect_warning
