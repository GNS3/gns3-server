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
import os
import shutil
import socket
import stat
import struct
import uuid
from unittest.mock import MagicMock, call

import pytest
import pytest_asyncio

from gns3server.compute.error import NodeError
from gns3server.compute.iou import IOU
from gns3server.compute.iou.iou_error import IOUError
from gns3server.compute.iou.iou_vm import IOUVM, IOUL1KeepaliveProtocol
from gns3server.compute.ubridge.ubridge_error import UbridgeError
from tests.utils import AsyncioMagicMock, asyncio_patch


@pytest_asyncio.fixture
async def manager(port_manager):

    m = IOU.instance()
    m.port_manager = port_manager
    return m


@pytest_asyncio.fixture(scope="function")
async def vm(compute_project, manager, config, tmpdir, fake_iou_bin, iourc_file):

    vm = IOUVM("test", str(uuid.uuid4()), compute_project, manager, application_id=1)
    config.settings.IOU.iourc_path = iourc_file
    vm.path = "iou.bin"
    vm._loader = []
    return vm


@pytest.fixture
def iourc_file(tmpdir):

    path = str(tmpdir / "iourc")
    with open(path, "w+") as f:
        hostname = socket.gethostname()
        f.write(f"[license]\n{hostname} = aaaaaaaaaaaaaaaa;")
    return path


@pytest.fixture
def fake_iou_bin(images_dir):
    """Create a fake IOU image on disk"""

    path = os.path.join(images_dir, "iou.bin")
    with open(path, "w+") as f:
        f.write("\x7fELF\x01\x01\x01")
    os.chmod(path, stat.S_IREAD | stat.S_IEXEC)
    return path


def test_vm(compute_project, manager):

    vm = IOUVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    assert vm.name == "test"
    assert vm.id == "00010203-0405-0607-0809-0a0b0c0d0e0f"
    assert vm.l1_keepalives is False


def test_vm_startup_config_content(compute_project, manager):

    vm = IOUVM("test", "00010203-0405-0607-0808-0a0b0c0d0e0f", compute_project, manager, application_id=1)
    vm.startup_config_content = "hostname %h"
    assert vm.name == "test"
    assert vm.startup_config_content == "hostname test"
    assert vm.id == "00010203-0405-0607-0808-0a0b0c0d0e0f"


@pytest.mark.asyncio
async def test_start(vm):

    mock_process = MagicMock()
    vm._check_requirements = AsyncioMagicMock(return_value=True)
    vm._check_iou_license = AsyncioMagicMock(return_value=True)
    vm._start_ubridge = AsyncioMagicMock(return_value=True)
    vm._ubridge_send = AsyncioMagicMock()

    with asyncio_patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        mock_process.returncode = None
        mock_process.communicate = AsyncioMagicMock(return_value=(None, None))
        await vm.start()
        assert vm.is_running()
        assert vm.command_line == " ".join(mock_exec.call_args[0])

    assert vm._check_requirements.called
    assert vm._check_iou_license.called
    assert vm._start_ubridge.called
    vm._ubridge_send.assert_any_call("iol_bridge delete IOL-BRIDGE-513")
    vm._ubridge_send.assert_any_call("iol_bridge create IOL-BRIDGE-513 513")
    vm._ubridge_send.assert_any_call("iol_bridge start IOL-BRIDGE-513")


@pytest.mark.asyncio
@pytest.mark.parametrize("state,imports", [("prepared", True), ("clean", False), ("initialized", False)])
async def test_only_a_prepared_set_is_imported_into_an_enrolled_nvram(vm, state, imports):
    from gns3server.services.configurations.shared.safe_io import write_json
    from gns3server.services.configurations.shared.startup_journal import journal_path, runtime

    write_json(journal_path(vm), {"version": 1, "generation": 1, "state": state})
    vm._push_configs_to_nvram = MagicMock()
    vm._check_requirements = AsyncioMagicMock(return_value=True)
    vm._check_iou_license = AsyncioMagicMock(return_value=True)
    vm._start_ubridge = AsyncioMagicMock(return_value=True)
    vm._ubridge_send = AsyncioMagicMock()
    process = MagicMock()
    process.returncode = None
    process.communicate = AsyncioMagicMock(return_value=(None, None))
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=process):
        await vm.start()
    assert vm._push_configs_to_nvram.called is imports
    assert runtime(vm)["state"] == "initialized"
    vm._nvram_watcher.close()


@pytest.mark.asyncio
async def test_start_does_not_start_l1_responder_without_l_option(vm):

    process = MagicMock(returncode=None)
    process.communicate = AsyncioMagicMock(return_value=(None, None))
    vm.l1_keepalives = True
    vm._check_requirements = AsyncioMagicMock(return_value=True)
    vm._check_iou_license = AsyncioMagicMock(return_value=True)
    vm._start_ubridge = AsyncioMagicMock(return_value=True)
    vm._ubridge_send = AsyncioMagicMock()
    vm._build_command = AsyncioMagicMock(return_value=[vm.path, str(vm.application_id)])
    vm._start_l1_keepalive_responder = AsyncioMagicMock()

    with asyncio_patch("asyncio.create_subprocess_exec", return_value=process):
        await vm.start()

    vm._start_l1_keepalive_responder.assert_not_called()


@pytest.mark.asyncio
async def test_start_failure_stops_l1_responder(vm):

    vm.l1_keepalives = True
    vm._check_requirements = AsyncioMagicMock(return_value=True)
    vm._check_iou_license = AsyncioMagicMock(return_value=True)
    vm._start_ubridge = AsyncioMagicMock(return_value=True)
    vm._ubridge_send = AsyncioMagicMock()
    vm._build_command = AsyncioMagicMock(return_value=[vm.path, "-l", str(vm.application_id)])
    vm._start_l1_keepalive_responder = AsyncioMagicMock()
    vm._stop_l1_keepalive_responder = MagicMock()

    with asyncio_patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("missing image")):
        with pytest.raises(IOUError):
            await vm.start()

    vm._start_l1_keepalive_responder.assert_called_once_with()
    vm._stop_l1_keepalive_responder.assert_called_once_with()


@pytest.mark.asyncio
async def test_start_failure_in_the_tap_setup_stops_ubridge(vm):
    """
    A raise before the IOU launch (the tap datapath setup here) must take
    the uBridge datapath down again: a node reporting a failed start must
    not keep a uBridge process and its anchor TAPs alive.
    """

    vm._check_requirements = AsyncioMagicMock(return_value=True)
    vm._check_iou_license = AsyncioMagicMock(return_value=True)
    vm._start_ubridge = AsyncioMagicMock()
    vm._prepare_tap_datapath = AsyncioMagicMock(side_effect=IOUError("tap create refused"))
    vm._stop_ubridge = AsyncioMagicMock()

    with pytest.raises(IOUError, match="tap create refused"):
        await vm.start()

    assert vm._stop_ubridge.call_count == 1


@pytest.mark.asyncio
async def test_start_with_iourc(vm, tmpdir, config):

    fake_file = str(tmpdir / "iourc")
    with open(fake_file, "w+") as f:
        f.write("1")
    mock_process = MagicMock()

    vm._check_requirements = AsyncioMagicMock(return_value=True)
    vm._is_iou_license_check_enabled = AsyncioMagicMock(return_value=True)
    vm._check_iou_license = AsyncioMagicMock(return_value=True)
    vm._start_ioucon = AsyncioMagicMock(return_value=True)
    vm._start_ubridge = AsyncioMagicMock(return_value=True)
    vm._ubridge_send = AsyncioMagicMock()

    config.settings.IOU.iourc_path = fake_file
    with asyncio_patch("asyncio.create_subprocess_exec", return_value=mock_process) as exec_mock:
        mock_process.returncode = None
        mock_process.communicate = AsyncioMagicMock(return_value=(None, None))
        await vm.start()
        assert vm.is_running()
        arsgs, kwargs = exec_mock.call_args
        assert kwargs["env"]["IOURC"] == fake_file


@pytest.mark.asyncio
async def test_rename_nvram_file(vm):
    """
    It should rename the nvram file to the correct name before launching the VM
    """

    with open(os.path.join(vm.working_dir, f"nvram_0000{vm.application_id + 1}"), "w+") as f:
        f.write("1")

    with open(os.path.join(vm.working_dir, f"vlan.dat-0000{vm.application_id + 1}"), "w+") as f:
        f.write("1")

    vm._rename_nvram_file()
    assert os.path.exists(os.path.join(vm.working_dir, f"nvram_0000{vm.application_id}"))
    assert os.path.exists(os.path.join(vm.working_dir, f"vlan.dat-0000{vm.application_id}"))


@pytest.mark.asyncio
async def test_stop(vm):

    process = MagicMock()
    vm._check_requirements = AsyncioMagicMock(return_value=True)
    vm._check_iou_license = AsyncioMagicMock(return_value=True)
    vm._start_ioucon = AsyncioMagicMock(return_value=True)
    vm._start_ubridge = AsyncioMagicMock(return_value=True)
    vm._ubridge_send = AsyncioMagicMock()

    # Wait process kill success
    future = asyncio.Future()
    future.set_result(True)
    process.wait.return_value = future
    process.returncode = None
    process.communicate = AsyncioMagicMock(return_value=(None, None))

    with asyncio_patch("asyncio.create_subprocess_exec", return_value=process):
        with asyncio_patch("gns3server.utils.asyncio.wait_for_process_termination"):
            await vm.start()
            assert vm.is_running()
            await vm.stop()
            assert vm.is_running() is False
            process.terminate.assert_called_with()


@pytest.mark.asyncio
async def test_reload(vm, fake_iou_bin):

    process = MagicMock()
    vm._check_requirements = AsyncioMagicMock(return_value=True)
    vm._check_iou_license = AsyncioMagicMock(return_value=True)
    vm._start_ioucon = AsyncioMagicMock(return_value=True)
    vm._start_ubridge = AsyncioMagicMock(return_value=True)
    vm._ubridge_send = AsyncioMagicMock()

    # Wait process kill success
    future = asyncio.Future()
    future.set_result(True)
    process.wait.return_value = future
    process.returncode = None
    process.communicate = AsyncioMagicMock(return_value=(None, None))

    with asyncio_patch("asyncio.create_subprocess_exec", return_value=process):
        with asyncio_patch("gns3server.utils.asyncio.wait_for_process_termination"):
            await vm.start()
            assert vm.is_running()
            await vm.reload()
            assert vm.is_running() is True
            process.terminate.assert_called_with()


@pytest.mark.asyncio
async def test_close(vm, port_manager):

    process = MagicMock()
    process.returncode = None
    process.communicate = AsyncioMagicMock(return_value=(None, None))
    vm._start_ubridge = AsyncioMagicMock(return_value=True)
    vm._ubridge_send = AsyncioMagicMock()
    with asyncio_patch("gns3server.compute.iou.iou_vm.IOUVM._check_requirements", return_value=True):
        with asyncio_patch("asyncio.create_subprocess_exec", return_value=process):
            await vm.start()
            port = vm.console
            await vm.close()
            # Raise an exception if the port is not free
            port_manager.reserve_tcp_port(port, vm.project)
            assert vm.is_running() is False


def test_path(vm, fake_iou_bin, config):

    vm.path = fake_iou_bin
    assert vm.path == fake_iou_bin


def test_path_relative(vm, fake_iou_bin):

    vm.path = "iou.bin"
    assert vm.path == fake_iou_bin


@pytest.mark.asyncio
async def test_path_invalid_bin(vm, tmpdir, config):

    config.settings.Server.images_path = str(tmpdir)
    path = str(tmpdir / "test.bin")

    with open(path, "w+") as f:
        f.write("BUG")

    with pytest.raises(IOUError):
        vm.path = path
        await vm._check_requirements()


def test_create_netmap_config(vm):

    vm._create_netmap_config()
    netmap_path = os.path.join(vm.working_dir, "NETMAP")

    with open(netmap_path) as f:
        content = f.read()

    assert "513:0/0    1:0/0" in content
    assert "513:15/3    1:15/3" in content


@pytest.mark.parametrize(
    "adapter_number,port_number,interface",
    [
        (0, 0, 0x00),
        (0, 1, 0x10),
        (0, 2, 0x20),
        (0, 3, 0x30),
        (1, 0, 0x01),
        (1, 3, 0x31),
        (15, 3, 0x3F),
    ],
)
def test_l1_keepalive_interface_encoding(adapter_number, port_number, interface):

    assert IOUL1KeepaliveProtocol.encode_interface(adapter_number, port_number) == interface
    assert IOUL1KeepaliveProtocol.decode_interface(interface) == (adapter_number, port_number)


def test_l1_keepalive_response_for_connected_interface(vm):

    vm._adapters[0].add_nio(1, MagicMock())
    transport = MagicMock()
    protocol = IOUL1KeepaliveProtocol(vm)
    protocol.connection_made(transport)

    keepalive = struct.pack("!HHBBBB", 513, 1, 0x10, 0x10, 3, 0)
    protocol.datagram_received(keepalive, None)

    transport.sendto.assert_called_once_with(
        struct.pack("!HHBBBB", 1, 513, 0x10, 0x10, 3, 0),
        vm.l1_iou_socket_path,
    )


def test_l1_keepalive_sent_for_connected_interface(vm):

    vm._adapters[0].add_nio(2, MagicMock())
    vm._adapters[0].add_nio(3, MagicMock())
    vm._adapters[1].add_nio(2, MagicMock())
    transport = MagicMock()
    protocol = IOUL1KeepaliveProtocol(vm)
    protocol.connection_made(transport)

    protocol.send_keepalives()

    assert transport.sendto.call_args_list == [
        call(struct.pack("!HHBBBB", 1, 513, 0x20, 0x20, 3, 0), vm.l1_iou_socket_path),
        call(struct.pack("!HHBBBB", 1, 513, 0x30, 0x30, 3, 0), vm.l1_iou_socket_path),
        call(struct.pack("!HHBBBB", 1, 513, 0x21, 0x21, 3, 0), vm.l1_iou_socket_path),
    ]


def test_l1_keepalives_preserve_mixed_iou_interface_numbers(vm):

    vm.ethernet_adapters = 4
    vm.serial_adapters = 2
    vm._adapters[0].add_nio(0, MagicMock())  # Ethernet0/0
    vm._adapters[1].add_nio(1, MagicMock())  # Ethernet1/1
    vm._adapters[2].add_nio(2, MagicMock())  # Ethernet2/2
    vm._adapters[4].add_nio(0, MagicMock())  # Serial4/0
    transport = MagicMock()
    protocol = IOUL1KeepaliveProtocol(vm)
    protocol.connection_made(transport)

    protocol.send_keepalives()

    assert transport.sendto.call_args_list == [
        call(struct.pack("!HHBBBB", 1, 513, 0x00, 0x00, 3, 0), vm.l1_iou_socket_path),
        call(struct.pack("!HHBBBB", 1, 513, 0x11, 0x11, 3, 0), vm.l1_iou_socket_path),
        call(struct.pack("!HHBBBB", 1, 513, 0x22, 0x22, 3, 0), vm.l1_iou_socket_path),
        call(struct.pack("!HHBBBB", 1, 513, 0x04, 0x04, 3, 0), vm.l1_iou_socket_path),
    ]


def test_l1_keepalive_response_for_serial4_0(vm):

    vm.ethernet_adapters = 4
    vm.serial_adapters = 2
    vm._adapters[4].add_nio(0, MagicMock())
    transport = MagicMock()
    protocol = IOUL1KeepaliveProtocol(vm)
    protocol.connection_made(transport)

    protocol.datagram_received(struct.pack("!HHBBBB", 513, 1, 0x04, 0x04, 3, 0), None)

    transport.sendto.assert_called_once_with(
        struct.pack("!HHBBBB", 1, 513, 0x04, 0x04, 3, 0),
        vm.l1_iou_socket_path,
    )


def test_stop_l1_keepalive_responder_cleans_up(vm):

    task = MagicMock()
    transport = MagicMock()
    vm._l1_keepalive_task = task
    vm._l1_keepalive_transport = transport

    with asyncio_patch("os.path.lexists", return_value=False):
        vm._stop_l1_keepalive_responder()
        vm._stop_l1_keepalive_responder()

    task.cancel.assert_called_once_with()
    transport.close.assert_called_once_with()
    assert vm._l1_keepalive_task is None
    assert vm._l1_keepalive_transport is None


def test_l1_keepalive_ignored_for_disconnected_interface(vm):

    transport = MagicMock()
    protocol = IOUL1KeepaliveProtocol(vm)
    protocol.connection_made(transport)

    protocol.datagram_received(struct.pack("!HHBBBB", 513, 1, 0x00, 0x00, 3, 0), None)

    transport.sendto.assert_not_called()


@pytest.mark.parametrize(
    "keepalive",
    [
        b"invalid",
        struct.pack("!HHBBBB", 514, 1, 0x00, 0x00, 3, 0),
        struct.pack("!HHBBBB", 513, 2, 0x00, 0x00, 3, 0),
        struct.pack("!HHBBBB", 513, 1, 0x00, 0x00, 2, 0),
        struct.pack("!HHBBBB", 513, 1, 0x04, 0x04, 3, 0),
        struct.pack("!HHBBBB", 513, 1, 0x40, 0x40, 3, 0),
    ],
)
def test_invalid_l1_keepalive_is_ignored(vm, keepalive):

    vm._adapters[0].add_nio(0, MagicMock())
    transport = MagicMock()
    protocol = IOUL1KeepaliveProtocol(vm)
    protocol.connection_made(transport)

    protocol.datagram_received(keepalive, None)

    transport.sendto.assert_not_called()


@pytest.mark.asyncio
async def test_build_command(vm):

    vm.l1_keepalives = True
    help_output = "-l\t\tEnable Layer 1 keepalive messages\n"
    with asyncio_patch("gns3server.utils.asyncio.subprocess_check_output", return_value=help_output):
        assert await vm._build_command() == [vm.path, "-n", "256", "-m", "1024", "-l", str(vm.application_id)]


def test_get_startup_config(vm):

    content = (
        "service timestamps debug datetime msec\nservice timestamps log datetime msec\nno service password-encryption"
    )
    vm.startup_config = content
    assert vm.startup_config == content


def test_update_startup_config(vm):

    content = (
        "service timestamps debug datetime msec\nservice timestamps log datetime msec\nno service password-encryption"
    )
    vm.startup_config_content = content
    filepath = os.path.join(vm.working_dir, "startup-config.cfg")
    assert os.path.exists(filepath)
    with open(filepath) as f:
        assert f.read() == content


def test_update_startup_config_empty(vm):

    content = (
        "service timestamps debug datetime msec\nservice timestamps log datetime msec\nno service password-encryption"
    )
    vm.startup_config_content = content
    filepath = os.path.join(vm.working_dir, "startup-config.cfg")
    assert os.path.exists(filepath)
    with open(filepath) as f:
        assert f.read() == content
    vm.startup_config_content = ""
    with open(filepath) as f:
        assert f.read() == content


def test_update_startup_config_content_hostname(vm):

    content = "hostname %h\n"
    vm.name = "pc1"
    vm.startup_config_content = content
    with open(vm.startup_config_file) as f:
        assert f.read() == "hostname pc1\n"


def test_change_name(vm):

    path = os.path.join(vm.working_dir, "startup-config.cfg")
    vm.name = "world"
    with open(path, "w+") as f:
        f.write("hostname world")
    vm.name = "hello"
    assert vm.name == "hello"
    with open(path) as f:
        assert f.read() == "hostname hello"
    # support hostname not sync
    vm.name = "alpha"
    with open(path, "w+") as f:
        f.write("no service password-encryption\nhostname beta\nno ip icmp rate-limit unreachable")
    vm.name = "charlie"
    assert vm.name == "charlie"
    with open(path) as f:
        assert f.read() == "no service password-encryption\nhostname charlie\nno ip icmp rate-limit unreachable"


@pytest.mark.asyncio
async def test_library_check(vm):

    with asyncio_patch("gns3server.utils.asyncio.subprocess_check_output", return_value=""):
        await vm._library_check()

    with asyncio_patch("gns3server.utils.asyncio.subprocess_check_output", return_value="libssl => not found"):
        with pytest.raises(IOUError):
            await vm._library_check()


@pytest.mark.asyncio
async def test_enable_l1_keepalives(vm):

    with asyncio_patch(
        "gns3server.utils.asyncio.subprocess_check_output",
        return_value="***************************************************************\n\n-l		Enable Layer 1 keepalive messages\n-u <n>		UDP port base for distributed networks\n",
    ):
        command = ["test"]
        await vm._enable_l1_keepalives(command)
        assert command == ["test", "-l"]

    with asyncio_patch(
        "gns3server.utils.asyncio.subprocess_check_output",
        return_value="***************************************************************\n\n-u <n>		UDP port base for distributed networks\n",
    ):
        command = ["test"]
        with pytest.raises(IOUError):
            await vm._enable_l1_keepalives(command)
        assert command == ["test"]


@pytest.mark.asyncio
async def test_start_capture(vm, tmpdir, manager, free_console_port):

    output_file = str(tmpdir / "test.pcap")
    nio = manager.create_nio(
        {"type": "nio_udp", "lport": free_console_port, "rport": free_console_port, "rhost": "127.0.0.1"}
    )
    await vm.adapter_add_nio_binding(0, 0, nio)
    await vm.start_capture(0, 0, output_file)
    assert vm._adapters[0].get_nio(0).capturing


@pytest.mark.asyncio
async def test_stop_capture(vm, tmpdir, manager, free_console_port):

    output_file = str(tmpdir / "test.pcap")
    nio = manager.create_nio(
        {"type": "nio_udp", "lport": free_console_port, "rport": free_console_port, "rhost": "127.0.0.1"}
    )
    await vm.adapter_add_nio_binding(0, 0, nio)
    await vm.start_capture(0, 0, output_file)
    assert vm._adapters[0].get_nio(0).capturing
    await vm.stop_capture(0, 0)
    assert vm._adapters[0].get_nio(0).capturing is False


def test_get_legacy_vm_workdir():

    assert IOU.get_legacy_vm_workdir(42, "bla") == "iou/device-42"


@pytest.mark.asyncio
async def test_ubridge_apply_filters_rejects_kernel_only(vm):
    """
    The IOL relay path carries the base guard: a kernel-only filter reaching
    a relay port is a clear NodeError, not a late uBridge failure.
    """

    vm._ubridge_send = AsyncioMagicMock()
    with pytest.raises(NodeError, match="kernel-datapath"):
        await vm._ubridge_apply_filters("bridge0 0 0", {"rate": ["512kbit"]})
    vm._ubridge_send.assert_not_called()


@pytest.mark.asyncio
async def test_ubridge_apply_filters_degrades_a_bad_bpf_line(vm):
    """
    A BPF line that no longer compiles on this uBridge's libpcap is a
    warning, not a hard failure — the same degradation as the base relay
    path (the controller validated the syntax with tcpdump at update time).
    """

    async def refuse(command):
        if "add_packet_filter" in command:
            raise UbridgeError("Cannot compile filter 'icmp': syntax error")
        return ["OK"]

    vm._ubridge_send = refuse
    await vm._ubridge_apply_filters("bridge0 0 0", {"bpf": ["icmp"]})


@pytest.mark.asyncio
async def test_invalid_iou_file(vm, iourc_file):

    hostname = socket.gethostname()
    await vm._check_iou_license()

    # Missing ;
    with pytest.raises(IOUError):
        with open(iourc_file, "w+") as f:
            f.write(f"[license]\n{hostname} = aaaaaaaaaaaaaaaa")
        await vm._check_iou_license()

    # Key too short
    with pytest.raises(IOUError):
        with open(iourc_file, "w+") as f:
            f.write(f"[license]\n{hostname} = aaaaaaaaaaaaaa;")
        await vm._check_iou_license()

    # Invalid hostname
    with pytest.raises(IOUError):
        with open(iourc_file, "w+") as f:
            f.write("[license]\nbla = aaaaaaaaaaaaaa;")
        await vm._check_iou_license()

    # Missing licence section
    with pytest.raises(IOUError):
        with open(iourc_file, "w+") as f:
            f.write("[licensetest]\n{} = aaaaaaaaaaaaaaaa;")
        await vm._check_iou_license()

    # Broken config file
    with pytest.raises(IOUError):
        with open(iourc_file, "w+") as f:
            f.write("[")
        await vm._check_iou_license()

    # Missing file
    with pytest.raises(IOUError):
        os.remove(iourc_file)
        await vm._check_iou_license()


def test_iourc_content(vm, tmp_path, monkeypatch):

    home = tmp_path / "home"
    home.mkdir()
    home_iourc = home / ".iourc"
    home_iourc.write_text("existing license", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    vm.iourc_content = "first license"
    vm.iourc_content = "updated license \nhost=424242"
    with open(os.path.join(vm.temporary_directory, "iourc"), "rb") as f:
        assert f.read() == b"updated license \nhost=424242"
    assert vm.iourc_content == "updated license \nhost=424242"
    assert home_iourc.read_text(encoding="utf-8") == "existing license"


@pytest.mark.parametrize("empty_content", ["", None])
@pytest.mark.parametrize("existing", [False, True])
def test_iourc_content_clear(vm, tmp_path, monkeypatch, empty_content, existing):

    home = tmp_path / "home"
    home.mkdir()
    home_iourc = home / ".iourc"
    home_iourc.write_text("existing license", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    if existing:
        vm.iourc_content = "temporary license"

    vm.iourc_content = empty_content
    assert not os.path.exists(os.path.join(vm.temporary_directory, "iourc"))
    assert vm.iourc_content is None
    assert home_iourc.read_text(encoding="utf-8") == "existing license"


def test_iourc_content_write_error(vm):
    os.mkdir(os.path.join(vm.temporary_directory, "iourc"))

    with pytest.raises(IOUError, match="Could not write the iourc file"):
        vm.iourc_content = "license"


def test_iourc_content_remove_error(vm, monkeypatch):
    vm.iourc_content = "license"

    def fail_remove(path):
        raise PermissionError("access denied")

    with monkeypatch.context() as patch:
        patch.setattr(os, "remove", fail_remove)
        with pytest.raises(IOUError, match=r"Could not remove the iourc file.*access denied"):
            vm.iourc_content = ""
    assert vm.iourc_content == "license"


def test_iourc_content_fix_carriage_return(vm):

    vm.iourc_content = "test\r\n12"

    with open(os.path.join(vm.temporary_directory, "iourc")) as f:
        assert f.read() == "test\n12"


def test_extract_configs(vm):
    assert vm.extract_configs() == (None, None)

    with open(os.path.join(vm.working_dir, "nvram_00001"), "w+") as f:
        f.write("CORRUPTED")
        assert vm.extract_configs() == (None, None)

    with open(os.path.join(vm.working_dir, "nvram_00001"), "w+") as f:
        f.write("CORRUPTED")
        assert vm.extract_configs() == (None, None)

    shutil.copy("tests/resources/nvram_iou", os.path.join(vm.working_dir, "nvram_00001"))

    startup_config, private_config = vm.extract_configs()
    assert len(startup_config) == 1392
    assert len(private_config) == 0


def test_application_id(compute_project, manager):
    """
    Checks if uses local manager to get application_id when not set
    """
    vm = IOUVM("test", str(uuid.uuid4()), compute_project, manager, application_id=1)
    assert vm.application_id == 1

    vm.application_id = 3
    assert vm.application_id == 3
