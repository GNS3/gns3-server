#!/usr/bin/env python
#
# Copyright (C) 2026 GNS3 Technologies Inc.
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
import struct
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gns3server.compute.builtin.nodes import ethernet_switch
from gns3server.compute.builtin.nodes.ethernet_switch import EthernetSwitch, EthernetSwitchConsole
from gns3server.compute.error import NodeError


def _fdb_entry(mac, kernel_port, is_local=0, ageing=0):
    """One entry of the bridge's brforward file."""

    return bytes.fromhex(mac.replace(":", "")) + struct.pack("=BBIBBH", kernel_port & 0xFF, is_local, ageing, 0, 0, 0)


@pytest.fixture
def switch(compute_project, tmp_path, monkeypatch):
    """A started switch whose bridge is a fake sysfs directory."""

    ports = [
        {"port_number": 0, "name": "Ethernet0", "type": "access", "vlan": 10},
        {"port_number": 1, "name": "Ethernet1", "type": "dot1q", "vlan": 1},
        {"port_number": 2, "name": "Ethernet2", "type": "qinq", "vlan": 20},
    ]
    node = EthernetSwitch("sw1", str(uuid.uuid4()), compute_project, MagicMock(), ports=ports)
    node._bridge_name = "gns3test"
    node._bridge_created = True
    node._tap_by_port = {0: "gns3test-0", 1: "gns3test-1"}
    node._nios = {0: MagicMock(), 1: MagicMock()}

    bridge = tmp_path / "gns3test"
    for kernel_port, interface in ((1, "gns3test-0"), (2, "gns3test-1")):
        (bridge / "brif" / interface).mkdir(parents=True)
        (bridge / "brif" / interface / "port_no").write_text(f"0x{kernel_port:x}\n")
    (bridge / "brforward").write_bytes(
        _fdb_entry("aa:bb:cc:00:00:02", 2, ageing=1250)
        + _fdb_entry("aa:bb:cc:00:00:01", 1, ageing=300)
        + _fdb_entry("02:00:00:00:00:99", 1, is_local=1)
    )
    monkeypatch.setattr(ethernet_switch, "_SYSFS_NET", str(tmp_path))
    return node


def test_mac_table(switch, compute_project):
    assert switch.mac_table() == [
        {"mac": "aa:bb:cc:00:00:01", "port_number": 0, "port_name": "Ethernet0", "vlan": 10, "age": 3},
        {"mac": "aa:bb:cc:00:00:02", "port_number": 1, "port_name": "Ethernet1", "vlan": None, "age": 12},
    ]

    node = EthernetSwitch("sw1", str(uuid.uuid4()), compute_project, MagicMock())
    with pytest.raises(NodeError, match="not started"):
        node.mac_table()


@pytest.mark.asyncio
async def test_console_commands(switch):
    console = EthernetSwitchConsole(switch)

    assert await console.show_mac_address_table() == (
        "Port       Mac                VLAN  Age\n"
        "Ethernet0  aa:bb:cc:00:00:01  10    3\n"
        "Ethernet1  aa:bb:cc:00:00:02  -     12\n"
    )
    assert await console.show_interface_status() == (
        "Port       Mode    VLAN  Link\n"
        "Ethernet0  access  10    connected\n"
        "Ethernet1  dot1q   1     connected\n"
        "Ethernet2  qinq    20    not connected\n"
    )
    assert await console.show_vlan() == (
        "VLAN  Ports\n"
        "1     Ethernet1 (native)\n"
        "10    Ethernet0\n"
        "20    Ethernet2 (qinq)\n"
        "\n"
        "Trunk ports carry all the VLANs: Ethernet1\n"
    )
    assert "show mac address-table" in await console.execute("help")
    assert "show interface status" in await console.execute("help")
    assert "Unknown command 'show'" in await console.execute("show interfaces")
    assert await console.execute("show mac address-table") == await console.show_mac_address_table()

    # the prompt is the name of the switch, also after it is renamed
    assert console.prompt() == "sw1> "
    switch.name = "Core Switch"
    assert console.prompt() == "Core-Switch> "
    assert await console.execute("show vlan") == await console.show_vlan()

    # The switch status stays "stopped" internally, but its console must work once it is started.
    assert not switch.is_running_for_console()
    switch._started = True
    assert switch.is_running_for_console()


def _fake_stp(node, tmp_path, root_port):
    bridge = tmp_path / "gns3test"
    (bridge / "bridge").mkdir(exist_ok=True)
    (bridge / "bridge" / "bridge_id").write_text("8000.aabbccddee01\n")
    (bridge / "bridge" / "root_id").write_text("8000.aabbccddee00\n" if root_port else "8000.aabbccddee01\n")
    (bridge / "bridge" / "root_port").write_text(f"{root_port}\n")
    (bridge / "bridge" / "root_path_cost").write_text("100\n" if root_port else "0\n")
    for interface, state in (("gns3test-0", 3), ("gns3test-1", 4)):
        (bridge / "brif" / interface / "state").write_text(f"{state}\n")
        (bridge / "brif" / interface / "path_cost").write_text("100\n")


@pytest.mark.asyncio
async def test_stp(switch, tmp_path):
    node = switch
    node._ubridge_send = AsyncMock()
    assert node.stp is False and node.asdict()["stp"] is False
    assert node.stp_info() is None
    assert "disabled" in await EthernetSwitchConsole(node).execute("show spanning-tree")

    await node.set_stp(True)
    # the ports stop forwarding the BPDUs (bit 0 of the group forward mask) so they take part in the protocol
    assert [c.args[0] for c in node._ubridge_send.await_args_list] == [
        'brctl stp "gns3test" on',
        'brctl setportgroupfwd "gns3test" "gns3test-0" 65532',
        'brctl setportgroupfwd "gns3test" "gns3test-1" 65532',
    ]
    assert node.asdict()["stp"] is True

    _fake_stp(node, tmp_path, root_port=2)  # the port of Ethernet1 leads to the root bridge
    info = node.stp_info()
    assert not info["is_root"] and info["root_id"] == "8000.aabbccddee00"
    assert [(p["name"], p["role"], p["state"]) for p in info["ports"]] == [
        ("Ethernet0", "designated", "forwarding"),
        ("Ethernet1", "root", "blocking"),
    ]

    output = await EthernetSwitchConsole(node).execute("show spanning-tree")
    assert "Bridge 8000.aabbccddee01, root bridge 8000.aabbccddee00, cost 100" in output
    assert "Ethernet1  root        blocking" in output

    node._ubridge_send.reset_mock()
    await node.set_stp(False)
    assert node._ubridge_send.await_args_list[0].args[0] == 'brctl stp "gns3test" off'
    assert node._ubridge_send.await_args_list[-1].args[0] == 'brctl setportgroupfwd "gns3test" "gns3test-1" 65533'


@pytest.mark.asyncio
async def test_concurrent_starts(compute_project):
    # A second start must wait for the first, it would stop the uBridge of the first and lose its bridge.
    node = EthernetSwitch("sw1", str(uuid.uuid4()), compute_project, MagicMock())
    running = False

    async def start_ubridge(*args):
        nonlocal running
        await asyncio.sleep(0.05)
        running = True

    async def stop_ubridge():
        nonlocal running
        running = False

    node._start_ubridge = start_ubridge
    node._stop_ubridge = stop_ubridge
    node._ensure_bridge = AsyncMock()
    node.apply_console = AsyncMock()
    node._ubridge_hypervisor = MagicMock()
    node._ubridge_hypervisor.is_running = lambda: running

    await asyncio.gather(node.start(), node.start(), node.start())

    assert running
    node._ensure_bridge.assert_awaited_once()


def test_link_state(switch, tmp_path):
    # Ethernet0 is a relay port (a UDP link): the other end cannot be seen
    assert switch.link_state(0) == "connected"
    assert switch.link_state(2) == "not connected"  # no link

    # Ethernet1 is wired to a kernel interface, which has the carrier of the node at the other end
    switch._kernel_ports = {1: "peer-anchor"}
    del switch._tap_by_port[1]
    assert switch.link_state(1) == "down"  # the interface does not exist: the peer is not started
    (tmp_path / "peer-anchor").mkdir()
    (tmp_path / "peer-anchor" / "carrier").write_text("1\n")
    assert switch.link_state(1) == "connected"
    (tmp_path / "peer-anchor" / "carrier").write_text("0\n")
    assert switch.link_state(1) == "down"
    (tmp_path / "peer-anchor" / "carrier").write_text("1\n")
    switch._ports_mapping[1]["shutdown"] = True
    assert switch.link_state(1) == "administratively down"
    switch._ports_mapping[2]["shutdown"] = True
    assert switch.link_state(2) == "administratively down"  # also without a link


@pytest.mark.asyncio
async def test_console_modes(switch):
    console = EthernetSwitchConsole(switch).session()
    other_client = EthernetSwitchConsole(switch).session()

    # user mode: no privileged and no configuration command
    assert console.prompt() == "sw1> "
    assert "Unknown command 'configure'" in await console.execute("configure terminal")
    assert "shutdown" not in await console.execute("help")
    assert "Unknown command 'clear'" in await console.execute("clear mac address-table")
    assert console.context_help("") == (
        "  enable  Turn on the privileged commands\n"
        "  exit    Close the console\n"
        "  help    Show the available commands\n"
        "  show    Show information\n"
    )
    assert "show" in console.context_help("sh") and "enable" not in console.context_help("sh")
    show_help = console.context_help("show ")
    assert "  running-config  Show the configuration of the switch\n" in show_help
    assert all(word in show_help for word in ("interface", "mac", "spanning-tree", "vlan"))
    assert "clear" not in show_help
    assert "  mac             MAC address table\n" in show_help  # a word that only leads to others has a description
    assert console.context_help("show mac ") == "  address-table  Show the MAC address table\n"
    interface_help = console.context_help("show interface ")
    assert "  Ethernet0\n" in interface_help and "  status" in interface_help and "  trunk" in interface_help
    assert console.context_help("nope ") == "% Unrecognized command\n"

    await console.execute("enable")
    assert console.prompt() == "sw1# "
    assert "  clear      Reset functions\n" in console.context_help("")
    assert "configure" in console.context_help("") and "enable" not in console.context_help("")
    assert console.context_help("clear mac address-table ") == "  <cr>\n"

    await console.execute("configure terminal")
    assert console.prompt() == "sw1(config)# "
    config_help = console.context_help("")
    assert "interface" in config_help and "end" in config_help and "configure" not in config_help
    assert "clear" not in config_help and "enable" not in config_help
    assert "  Ethernet0\n" in console.context_help("interface ")
    assert "Unknown interface 'nope'" in await console.execute("interface nope")
    await console.execute("interface ethernet0")
    assert console.prompt() == "sw1(config-if)# "
    assert "no shutdown" in await console.execute("help")
    interface_help = console.context_help("")
    assert all(word in interface_help for word in ("shutdown", "no", "switchport", "description"))
    assert "interface" in interface_help  # another port can be configured from here
    assert console.context_help("switchport mode ") == "  access\n  dot1q-tunnel\n  trunk\n"
    assert console.context_help("switchport access vlan ") == "  <vlan>\n"
    assert "shutdown" in console.context_help("no ")
    # a ? in the text of a description is a character
    assert console.question_mark_is_text("description what") is True
    assert console.question_mark_is_text("description ") is False
    assert console.question_mark_is_text("switchport mode ") is False

    # each client has its own mode
    assert other_client.prompt() == "sw1> "

    # exit goes back one level (also from the privileged mode), end goes back to the privileged mode, and the user
    # mode closes the console
    assert console.exit_mode() is False and console.prompt() == "sw1(config)# "
    await console.execute("interface Ethernet1")
    await console.execute("end")
    assert console.prompt() == "sw1# "
    assert console.exit_mode() is False and console.prompt() == "sw1> "  # as asked, not as a Cisco switch
    assert console.exit_mode() is True


@pytest.mark.asyncio
async def test_show_interface(switch, tmp_path):
    console = EthernetSwitchConsole(switch)
    stats = tmp_path / "gns3test" / "brif" / "gns3test-0" / "statistics"
    stats.mkdir(parents=True)
    (stats.parent / "mtu").write_text("65521\n")
    for name, value in (("packets", 10), ("bytes", 2000), ("errors", 0), ("dropped", 1)):
        (stats / f"rx_{name}").write_text(f"{value}\n")
        (stats / f"tx_{name}").write_text(f"{value * 2}\n")
    # the counters are those of the interface, which sysfs also exposes under its own name
    switch._tap_by_port[0] = "gns3test-0"
    (tmp_path / "gns3test-0").symlink_to(tmp_path / "gns3test" / "brif" / "gns3test-0")

    mac = switch.port_mac(0)
    assert await console.execute("show interface ethernet0") == (
        "Ethernet0 is connected\n"
        f"  Hardware address is {mac} (bia {mac})\n"
        "  MTU 65521 bytes\n"
        "  Mode: access, VLAN 10\n"
        "  MAC addresses learned: 1\n"
        "  Received: 10 packets, 2000 bytes, 0 errors, 1 dropped\n"
        "  Sent: 20 packets, 4000 bytes, 0 errors, 2 dropped\n"
    )
    assert await console.execute("show interface Ethernet2") == (
        f"Ethernet2 is not connected\n  Hardware address is {switch.port_mac(2)} (bia {switch.port_mac(2)})\n"
        "  Mode: qinq, VLAN 20, ethertype 0x8100\n  MAC addresses learned: 0\n"
    )
    assert await console.execute("show interface nope") == "Unknown interface 'nope'\n"
    assert await console.execute("show interface") == "Usage: show interface <name>\n"
    assert "show interface Ethernet1" in console.completions()

    # the configuration and the trunks of the switch
    switch._stp = True
    switch._ports_mapping[2]["ethertype"] = "0x88A8"
    assert await console.execute("show running-config") == (
        "!\nhostname sw1\n!\nspanning-tree\n!\n"
        "interface Ethernet0\n switchport mode access\n switchport access vlan 10\n!\n"
        "interface Ethernet1\n switchport mode trunk\n switchport trunk native vlan 1\n!\n"
        "interface Ethernet2\n switchport mode dot1q-tunnel\n switchport access vlan 20\n"
        " switchport dot1q ethertype 0x88a8\n!\nend\n"
    )
    assert await console.execute("show interface trunk") == (
        "Port       Mode  Encapsulation  Status    Native vlan\n"
        "Ethernet1  on    802.1q         trunking  1\n"
        "\n"
        "Port       Vlans allowed on trunk\n"
        "Ethernet1  1-4094\n"
    )
    switch._ports_mapping[1]["type"] = "access"
    assert await console.execute("show interface trunk") == "There is no trunk port\n"


@pytest.mark.asyncio
async def test_clear_mac_address_table(switch, tmp_path):
    (tmp_path / "gns3test" / "bridge").mkdir()
    (tmp_path / "gns3test" / "bridge" / "ageing_time").write_text("30000\n")  # 300 s, in 1/100 s
    switch._ubridge_send = AsyncMock()
    console = EthernetSwitchConsole(switch)
    console.mode = "privileged"  # the command needs the privileged mode

    with patch.object(ethernet_switch.asyncio, "sleep", new=AsyncMock()):
        assert await console.execute("clear mac address-table") == "The MAC address table was cleared\n"

    # the entries are aged out with a short time, which is then put back
    assert [c.args[0] for c in switch._ubridge_send.await_args_list] == [
        'brctl setageing "gns3test" 1',
        'brctl setageing "gns3test" 300',
    ]


@pytest.mark.asyncio
async def test_shutdown_interface(switch, monkeypatch):
    switch._kernel_ports = {1: "gns3test-1"}
    del switch._tap_by_port[1]
    switch._set_adapter_carrier = AsyncMock()
    switch._ubridge_send = AsyncMock()
    switch.updated = MagicMock()
    switch._nios[0].suspend = False
    switch._nios[1].suspend = False
    # on the class: the project is shared with the other tests, and an attribute set on it would stay
    emit = MagicMock()
    monkeypatch.setattr(type(switch.project), "emit", emit)
    console = EthernetSwitchConsole(switch).session()
    console.mode = "config"

    await console.execute("interface Ethernet0")  # a relay port: its TAP goes down
    assert await console.execute("shutdown") == ""
    switch._ubridge_send.assert_awaited_with('link set "gns3test-0" down')
    assert switch.ports_mapping[0]["shutdown"] is True
    switch.updated.assert_called_once()  # the controller learns it, so it is saved with the project
    # the web UI turns the label of the port red, and green again when the port is turned on
    status = {"project_id": switch.project.id, "node_id": switch.id, "adapter_number": 0, "port_number": 0}
    emit.assert_called_with("node.interface_status", {**status, "status": "stopped"})

    await console.execute("interface Ethernet1")  # an absorbed anchor: its carrier goes down
    await console.execute("shutdown")
    switch._set_adapter_carrier.assert_awaited_with(0, False, 1)

    assert await console.execute("show interface status") == (
        "Port       Mode    VLAN  Link\n"
        "Ethernet0  access  10    administratively down\n"
        "Ethernet1  dot1q   1     administratively down\n"
        "Ethernet2  qinq    20    not connected\n"
    )
    assert "Ethernet0 is administratively down" in await console.execute("show interface Ethernet0")
    assert " shutdown\n" in await console.execute("show running-config")

    await console.execute("interface Ethernet0")
    await console.execute("no shutdown")
    emit.assert_called_with("node.interface_status", {**status, "status": "started"})
    await console.execute("interface Ethernet1")
    await console.execute("no shutdown")
    switch._set_adapter_carrier.assert_awaited_with(0, True, 1)
    assert switch.ports_mapping[1]["shutdown"] is False

    # a suspended link stays down when the port is turned on
    switch._nios[1].suspend = True
    await console.execute("no shutdown")
    switch._set_adapter_carrier.assert_awaited_with(0, False, 1)


@pytest.mark.asyncio
async def test_switchport_commands(switch):
    switch.update_port_settings = AsyncMock()
    switch.updated = MagicMock()
    console = EthernetSwitchConsole(switch).session()
    console.mode = "config-if"
    console._interface = "Ethernet0"

    # the mode changes in place on the running bridge, the VLAN number stays
    assert await console.execute("switchport mode trunk") == ""
    assert switch.ports_mapping[0]["type"] == "dot1q" and switch.ports_mapping[0]["vlan"] == 10
    previous = switch.update_port_settings.await_args.args[0]
    assert previous[0]["type"] == "access"
    switch.updated.assert_called_once()

    await console.execute("switchport mode dot1q-tunnel")
    assert switch.ports_mapping[0]["type"] == "qinq"
    assert "Invalid mode" in await console.execute("switchport mode hybrid")
    assert switch.ports_mapping[0]["type"] == "qinq"

    # a failure leaves the port as it was
    switch.update_port_settings.side_effect = NodeError("no")
    assert await console.execute("switchport mode access") == "no\n"
    assert switch.ports_mapping[0]["type"] == "qinq"
    assert await console.execute("switchport access vlan 22") == "no\n"
    assert switch.ports_mapping[0]["vlan"] == 10
    switch.update_port_settings.side_effect = None

    assert await console.execute("description uplink to Switch2") == ""
    assert switch.ports_mapping[0]["description"] == "uplink to Switch2"
    assert "  Description: uplink to Switch2\n" in await console.execute("show interface Ethernet0")
    assert " description uplink to Switch2\n" in await console.execute("show running-config")
    assert await console.execute("description") == "Usage: description <text>\n"
    assert "limited to 200" in await console.execute("description " + "x" * 201)
    assert await console.execute("no description") == ""
    assert "description" not in switch.ports_mapping[0]

    # the VLAN: a QinQ port takes the access command too
    switch.updated.reset_mock()
    assert await console.execute("switchport access vlan 30") == ""
    assert switch.ports_mapping[0]["vlan"] == 30
    assert switch.update_port_settings.await_args.args[0][0]["vlan"] == 10  # the reconcile diffs old and new
    switch.updated.assert_called_once()
    assert "is not a trunk port" in await console.execute("switchport trunk native vlan 5")

    console._interface = "Ethernet1"  # a trunk
    assert await console.execute("switchport trunk native vlan 99") == ""
    assert switch.ports_mapping[1]["vlan"] == 99
    assert "is not an access or dot1q-tunnel port" in await console.execute("switchport access vlan 5")

    for bad in ("0", "4095", "abc"):
        assert await console.execute(f"switchport access vlan {bad}") == "Invalid VLAN, use a number from 1 to 4094\n"
    assert await console.execute("switchport access vlan") == "Usage: switchport access vlan <vlan>\n"
