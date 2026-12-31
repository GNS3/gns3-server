#
# Copyright (C) 2016 GNS3 Technologies Inc.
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

"""
Ethernet switch backed by a Linux kernel bridge driven through uBridge's
``brctl`` module.

The historical GNS3 Ethernet switch was an emulated L2 device inside Dynamips
(``ethsw``). This implementation replaces it with a *real* Linux kernel bridge:
one bridge per switch node, managed over uBridge's hypervisor socket. Each
switch port is a persistent TAP that plays two roles at once -- uBridge holds
its file descriptor as a ``nio_tap`` relay endpoint, and the same TAP is
enslaved to the kernel bridge as a port. This dual-role TAP is exactly the
pattern the Cloud node already uses for host bridges (see
``cloud.py::_add_linux_ethernet``).

Data path (UDP link mode)::

    peer --UDP-- ubridge[nio_udp <-> nio_tap(tap)] --tap-- kernel bridge --tap-- ... (other ports)

The kernel bridge performs MAC learning/forwarding and VLAN filtering; uBridge
is only the per-port UDP transport (uBridge is strictly a 2-NIO pipe, it cannot
be the switch). ESW ``access``/``dot1q``/``qinq`` port modes are composed from
the ``brctl`` VLAN primitives here -- see ``_apply_port_vlan``.
"""

import asyncio
import contextlib
import logging
import os
import struct

from gns3server.compute.ubridge.ubridge_error import UbridgeError
from gns3server.utils import switch_port_mac
from gns3server.utils.asyncio.embed_shell import EmbedShell, EmbedShellServer, shell_command

from ...base_node import BaseNode
from ...error import NodeError
from ...kernel_datapath import KernelDatapathMixin
from ...nios.nio_anchor import NIOAnchor
from ...nios.nio_udp import NIOUDP

log = logging.getLogger(__name__)

# VLAN ethertypes the Linux kernel bridge can realise. ``brctl setvlanproto``
# accepts only 0x8100 (802.1Q) and 0x88a8 (802.1ad). The GNS3 schema also allows
# the legacy 0x9100/0x9200 QinQ ethertypes; the kernel bridge cannot do those, so
# configuring them on a qinq port is rejected.
_SUPPORTED_VLAN_ETHERTYPE = {"0x8100", "0x88a8"}
_QINQ_ETHERTYPE = "0x88a8"


# Where the kernel publishes its network interfaces
_SYSFS_NET = "/sys/class/net"

# One entry of a bridge's ``brforward`` file (struct __fdb_entry in <linux/if_bridge.h>)
_FDB_ENTRY_SIZE = 16

# Link-local multicast addresses (01:80:C2:00:00:xx) a bridge port forwards instead of consuming. uBridge gives
# its ports 0xfffd: all of them but the pause frames, so the switch is transparent to LLDP or LACP. Bit 0 is the
# spanning tree address, a port forwarding it never takes part in the protocol, so STP needs that bit cleared.
_GROUP_FWD_MASK_TRANSPARENT = 0xFFFD
_GROUP_FWD_MASK_STP = 0xFFFC

# the ageing time of the learned MAC addresses of a kernel bridge, in seconds, when it cannot be read
_DEFAULT_AGEING_TIME = 300

# state of a bridge port in the spanning tree, as the kernel numbers them
_STP_PORT_STATES = {0: "disabled", 1: "listening", 2: "learning", 3: "forwarding", 4: "blocking"}


# the port modes as a Cisco switch names them, and as the ports mapping does
_SWITCHPORT_MODES = {"access": "access", "trunk": "dot1q", "dot1q-tunnel": "qinq"}

# modes of the console of a switch, as on a Cisco switch
_MODE_USER = "user"  # Switch>
_MODE_PRIVILEGED = "privileged"  # Switch#
_MODE_CONFIG = "config"  # Switch(config)#
_MODE_CONFIG_INTERFACE = "config-if"  # Switch(config-if)#
_CONFIG_MODES = (_MODE_CONFIG, _MODE_CONFIG_INTERFACE)


def _table(headers, rows):
    """Lays out rows of text in columns."""

    widths = [max(len(str(row[i])) for row in [headers, *rows]) for i in range(len(headers))]
    lines = ["  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in [headers, *rows]]
    return "\n".join(lines) + "\n"


class EthernetSwitchConsole(EmbedShell):
    """
    Console of an Ethernet switch.

    :param node: the Ethernet switch
    """

    error_types = (NodeError,)

    group_help = {
        "show": "Show information",
        "clear": "Reset functions",
        "configure": "Enter the configuration mode",
        "switchport": "Set the switching characteristics of the port",
        "no": "Negate a command",
        "mac": "MAC address table",
    }

    def __init__(self, node):
        super().__init__(
            welcome_message="Welcome to GNS3 builtin Ethernet switch.\n\nType help for available commands\n"
        )
        self._node = node
        self.mode = _MODE_USER
        self._interface = None  # the port being configured in the interface mode

    def prompt(self):
        """The name of the switch, like the host name in front of the commands of a Cisco switch."""

        suffix = {
            _MODE_USER: ">",
            _MODE_PRIVILEGED: "#",
            _MODE_CONFIG: "(config)#",
            _MODE_CONFIG_INTERFACE: "(config-if)#",
        }[self.mode]
        return f"{'-'.join(self._node.name.split())}{suffix} "

    def exit_mode(self):
        if self.mode == _MODE_CONFIG_INTERFACE:
            self.mode, self._interface = _MODE_CONFIG, None
            return False
        if self.mode in (_MODE_CONFIG, _MODE_PRIVILEGED):
            self.mode = _MODE_PRIVILEGED if self.mode == _MODE_CONFIG else _MODE_USER
            return False
        return True

    def exit_help(self):
        return "Close the console" if self.mode == _MODE_USER else "Go back one level"

    @shell_command(modes=(_MODE_USER,))
    async def enable(self):
        """
        Turn on the privileged commands
        """

        self.mode = _MODE_PRIVILEGED
        return ""

    @shell_command(modes=(_MODE_PRIVILEGED,))
    async def disable(self):
        """
        Turn off the privileged commands
        """

        self.mode = _MODE_USER
        return ""

    @shell_command("configure terminal", modes=(_MODE_PRIVILEGED,))
    async def configure_terminal(self):
        """
        Enter the configuration mode
        """

        self.mode = _MODE_CONFIG
        return "Enter configuration commands, one per line. End with the end command.\n"

    @shell_command(modes=_CONFIG_MODES)
    async def interface(self, name):
        """
        Configure a port
        """

        self._interface = self._node.port_by_name(name)["name"]
        self.mode = _MODE_CONFIG_INTERFACE
        return ""

    @shell_command(modes=_CONFIG_MODES)
    async def end(self):
        """
        Leave the configuration mode
        """

        self.mode, self._interface = _MODE_PRIVILEGED, None
        return ""

    @shell_command("switchport mode", modes=(_MODE_CONFIG_INTERFACE,))
    async def switchport_mode(self, mode):
        """
        Set the mode of the port: access, trunk or dot1q-tunnel
        """

        if mode not in _SWITCHPORT_MODES:
            raise NodeError("Invalid mode, use access, trunk or dot1q-tunnel")
        await self._node.set_port_mode(self._interface, _SWITCHPORT_MODES[mode])
        return ""

    @shell_command("switchport access vlan", modes=(_MODE_CONFIG_INTERFACE,))
    async def switchport_access_vlan(self, vlan):
        """
        Set the VLAN of an access port, or of a dot1q-tunnel port
        """

        await self._set_vlan(vlan, ("access", "qinq"), "an access or dot1q-tunnel")
        return ""

    @shell_command("switchport trunk native vlan", modes=(_MODE_CONFIG_INTERFACE,))
    async def switchport_trunk_native_vlan(self, vlan):
        """
        Set the native VLAN of a trunk port
        """

        await self._set_vlan(vlan, ("dot1q",), "a trunk")
        return ""

    async def _set_vlan(self, vlan, port_types, kind):
        try:
            number = int(vlan)
        except ValueError:
            number = 0
        if not 1 <= number <= 4094:
            raise NodeError("Invalid VLAN, use a number from 1 to 4094")
        port = self._node.port_by_name(self._interface)
        if port["type"] not in port_types:
            raise NodeError(f"{port['name']} is not {kind} port, set its mode with switchport mode first")
        await self._node.set_port_vlan(self._interface, number)

    @shell_command(modes=(_MODE_CONFIG_INTERFACE,))
    async def description(self, *text):
        """
        Set the description of the port
        """

        if not text:
            raise NodeError("Usage: description <text>")
        self._node.set_port_description(self._interface, " ".join(text))
        return ""

    @shell_command("no description", modes=(_MODE_CONFIG_INTERFACE,))
    async def no_description(self):
        """
        Remove the description of the port
        """

        self._node.set_port_description(self._interface, None)
        return ""

    @shell_command(modes=(_MODE_CONFIG_INTERFACE,))
    async def shutdown(self):
        """
        Turn the port off
        """

        await self._node.set_port_shutdown(self._interface, True)
        return ""

    @shell_command("no shutdown", modes=(_MODE_CONFIG_INTERFACE,))
    async def no_shutdown(self):
        """
        Turn the port on
        """

        await self._node.set_port_shutdown(self._interface, False)
        return ""

    @shell_command("show mac address-table")
    async def show_mac_address_table(self):
        """
        Show the MAC address table
        """

        entries = self._node.mac_table()
        if not entries:
            return "The MAC address table is empty\n"
        rows = [
            (entry["port_name"], entry["mac"], entry["vlan"] if entry["vlan"] is not None else "-", entry["age"])
            for entry in entries
        ]
        return _table(("Port", "Mac", "VLAN", "Age"), rows)

    @shell_command("clear mac address-table", modes=(_MODE_PRIVILEGED,))
    async def clear_mac_address_table(self):
        """
        Remove the learned MAC addresses
        """

        await self._node.clear_mac_table()
        return "The MAC address table was cleared\n"

    @shell_command("show running-config")
    async def show_running_config(self):
        """
        Show the configuration of the switch
        """

        node = self._node
        lines = ["!", f"hostname {'-'.join(node.name.split())}", "!"]
        if node.stp:
            lines += ["spanning-tree", "!"]
        for port in node.ports_mapping:
            lines.append(f"interface {port['name']}")
            if port.get("description"):
                lines.append(f" description {port['description']}")
            if port["type"] == "access":
                lines += [" switchport mode access", f" switchport access vlan {port['vlan']}"]
            elif port["type"] == "dot1q":
                lines += [" switchport mode trunk", f" switchport trunk native vlan {port['vlan']}"]
            else:
                lines += [" switchport mode dot1q-tunnel", f" switchport access vlan {port['vlan']}"]
                if port.get("ethertype", "0x8100").lower() != "0x8100":
                    lines.append(f" switchport dot1q ethertype {port['ethertype'].lower()}")
            if port.get("shutdown"):
                lines.append(" shutdown")
            lines.append("!")
        lines.append("end")
        return "\n".join(lines) + "\n"

    @shell_command("show interface trunk")
    async def show_interface_trunk(self):
        """
        Show the trunk ports
        """

        trunks = [port for port in self._node.ports_mapping if port["type"] == "dot1q"]
        if not trunks:
            return "There is no trunk port\n"
        status = {}
        for port in trunks:
            state = self._node.link_state(port["port_number"])
            status[port["name"]] = "trunking" if state == "connected" else state
        modes = _table(
            ("Port", "Mode", "Encapsulation", "Status", "Native vlan"),
            [(port["name"], "on", "802.1q", status[port["name"]], port["vlan"]) for port in trunks],
        )
        # a trunk of the Linux bridge carries every VLAN
        allowed = _table(("Port", "Vlans allowed on trunk"), [(port["name"], "1-4094") for port in trunks])
        return f"{modes}\n{allowed}"

    def completions(self):
        names = [port["name"] for port in self._node.ports_mapping]
        words = [*super().completions(), *(f"show interface {name}" for name in names)]
        if self.mode in _CONFIG_MODES:
            words += [f"interface {name}" for name in names]
        if self.mode == _MODE_CONFIG_INTERFACE:
            words += [f"switchport mode {mode}" for mode in _SWITCHPORT_MODES]
        return sorted(words)

    async def show_interface(self, name):
        """
        Show the details of one port
        """

        info = self._node.interface_info(name)
        lines = [f"{info['name']} is {info['state']}", f"  Hardware address is {info['mac']} (bia {info['mac']})"]
        if info["mtu"]:
            lines.append(f"  MTU {info['mtu']} bytes")
        if info["description"]:
            lines.append(f"  Description: {info['description']}")
        if info["type"] == "access":
            lines.append(f"  Mode: access, VLAN {info['vlan']}")
        elif info["type"] == "dot1q":
            lines.append(f"  Mode: dot1q trunk, native VLAN {info['vlan']}")
        else:
            lines.append(f"  Mode: qinq, VLAN {info['vlan']}, ethertype {info['ethertype']}")
        if info["stp"]:
            lines.append(f"  Spanning tree: {info['stp']['state']}, {info['stp']['role']}, cost {info['stp']['cost']}")
        if info["macs"] is not None:
            lines.append(f"  MAC addresses learned: {info['macs']}")
        if info["statistics"]:
            stats = info["statistics"]
            for label, prefix in (("Received", "rx"), ("Sent", "tx")):
                lines.append(
                    f"  {label}: {stats[prefix + '_packets']} packets, {stats[prefix + '_bytes']} bytes, "
                    f"{stats[prefix + '_errors']} errors, {stats[prefix + '_dropped']} dropped"
                )
        return "\n".join(lines) + "\n"

    @shell_command("show interface status")
    async def show_interface_status(self):
        """
        Show the ports, their mode and the state of their link
        """

        rows = []
        for port in self._node.ports_mapping:
            rows.append(
                (
                    port["name"],
                    port["type"],
                    port["vlan"],
                    self._node.link_state(port["port_number"]),
                )
            )
        return _table(("Port", "Mode", "VLAN", "Link"), rows)

    @shell_command("show spanning-tree")
    async def show_spanning_tree(self):
        """
        Show the spanning tree state of the switch and of its ports
        """

        info = self._node.stp_info()
        if info is None:
            return "Spanning tree is disabled on this switch\n"
        if info["is_root"]:
            root = "this switch is the root bridge"
        else:
            root = f"root bridge {info['root_id']}, cost {info['root_path_cost']}"
        rows = [(port["name"], port["role"], port["state"], port["cost"]) for port in info["ports"]]
        return f"Bridge {info['bridge_id']}, {root}\n\n" + _table(("Port", "Role", "State", "Cost"), rows)

    async def show_vlan(self):
        """
        Show the ports of each VLAN
        """

        vlans = {}
        trunks = []
        for port in self._node.ports_mapping:
            label = port["name"]
            if port["type"] == "dot1q":
                label += " (native)"
                trunks.append(port["name"])
            elif port["type"] == "qinq":
                label += " (qinq)"
            vlans.setdefault(int(port["vlan"]), []).append(label)
        rows = [(vlan, ", ".join(ports)) for vlan, ports in sorted(vlans.items())]
        result = _table(("VLAN", "Ports"), rows)
        if trunks:
            result += f"\nTrunk ports carry all the VLANs: {', '.join(trunks)}\n"
        return result


class EthernetSwitch(KernelDatapathMixin, BaseNode):
    """
    Ethernet switch.

    :param name: name for this switch
    :param node_id: Node identifier
    :param project: Project instance
    :param manager: Parent VM Manager
    :param ports: initial switch ports
    """

    def __init__(self, name, node_id, project, manager, console=None, console_type=None, ports=None, stp=False):

        super().__init__(name, node_id, project, manager, console=console, console_type=console_type or "none")
        # spanning tree protocol: blocks the ports that would make a loop, off like on the historical ESW
        self._stp = bool(stp)
        # With ``console_type="none"`` (the default) BaseNode reserves no console port;
        # with ``telnet`` the port serves the switch's command shell.
        self._console_server = None
        self._ubridge_require_privileged_access = True

        self._nios = {}
        self._tap_by_port = {}  # port_number -> kernel TAP enslaved to the bridge
        self._kernel_ports = {}  # port_number -> foreign anchor absorbed into the bridge
        # port_number -> the other end's name, for the ports that are one end
        # of a switch-to-switch cascade veth pair (created when missing,
        # destroyed on teardown — symmetrically, from either side). Absent
        # for absorbed anchors and relay ports.
        self._cascade_peers = {}
        self._bridge_name = None  # kernel bridge interface name (allocated on start)
        self._bridge_created = False
        self._bridge_proto_set = False  # whether ``brctl setvlanproto`` has been applied
        self._ubridge_tc_caps = None  # probed once per uBridge process (mixin)
        # Idempotency flag for start(). Decoupled from ``status`` so the node can
        # report "started" (always-on, like the ESW) while ``duplicate_node`` still
        # sees status "stopped" and refuses only genuinely running stateful nodes.
        self._started = False
        # Every link added to the switch starts it, and a project opening adds several at once: two starts
        # must not overlap, the second would stop the uBridge of the first and take its bridge with it.
        self._start_lock = asyncio.Lock()
        self._clear_lock = asyncio.Lock()

        if ports is None:
            # 8 access ports in VLAN 1 by default, matching the historical ESW.
            self._ports_mapping = []
            for port_number in range(0, 8):
                self._ports_mapping.append(
                    {"port_number": port_number, "name": f"Ethernet{port_number}", "type": "access", "vlan": 1}
                )
        else:
            self._ports_mapping = self._normalize_ports(ports)

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _normalize_ports(ports):
        """Assign sequential port numbers/names like the Dynamips ESW did."""
        port_number = 0
        normalized = []
        for port in ports:
            port = dict(port)
            port["name"] = f"Ethernet{port_number}"
            port["port_number"] = port_number
            normalized.append(port)
            port_number += 1
        return normalized

    def _ubridge_bridge_name(self, port_number):
        """Name of the per-port uBridge relay bridge (not a kernel interface)."""
        return f"{self._id}-{port_number}"

    def _tap_name(self, port_number):
        """Kernel TAP name for a port: ``<bridge>-<port>`` (host-unique via the bridge)."""
        return f"{self._bridge_name}-{port_number}"

    def _port_settings(self, port_number):
        for port in self._ports_mapping:
            if port["port_number"] == port_number:
                return port
        return None

    # ------------------------------------------------------------------ #
    # properties / serialisation
    # ------------------------------------------------------------------ #

    @property
    def nios(self):
        return self._nios

    @property
    def ports_mapping(self):
        return self._ports_mapping

    @ports_mapping.setter
    def ports_mapping(self, ports):
        if ports != self._ports_mapping:
            if len(self._nios) > 0 and len(ports) != len(self._ports_mapping):
                raise NodeError("Cannot change the port count of a switch that is already connected.")
            self._ports_mapping = self._normalize_ports(ports)

    def asdict(self):

        return {
            "name": self.name,
            "usage": self.usage,
            "node_id": self.id,
            "project_id": self.project.id,
            "ports_mapping": self._ports_mapping,
            "console": self.console,
            "console_type": self.console_type,
            "stp": self._stp,
            # The switch is always-on once created (a kernel bridge), like the ESW.
            "status": "started",
        }

    @property
    def stp(self):
        """
        :returns: True if the spanning tree protocol is enabled
        """

        return self._stp

    async def set_stp(self, enabled):
        """
        Enables or disables the spanning tree protocol, also on a running switch.

        :param enabled: True to enable it
        """

        self._stp = bool(enabled)
        if self._bridge_created:
            await self._ubridge_send(f'brctl stp "{self._bridge_name}" {"on" if self._stp else "off"}')
            mask = _GROUP_FWD_MASK_STP if self._stp else _GROUP_FWD_MASK_TRANSPARENT
            for interface in [*self._tap_by_port.values(), *self._kernel_ports.values()]:
                # a port that is not joined yet (deferred link) gets its mask when it joins
                with contextlib.suppress(UbridgeError):
                    await self._ubridge_send(f'brctl setportgroupfwd "{self._bridge_name}" "{interface}" {mask}')

    async def _apply_port_stp(self, interface):
        """
        Lets a port that has just joined the bridge take part in the spanning tree.
        """

        if self._stp:
            await self._ubridge_send(f'brctl setportgroupfwd "{self._bridge_name}" "{interface}" {_GROUP_FWD_MASK_STP}')

    async def clear_mac_table(self):
        """
        Removes the learned MAC addresses.

        uBridge cannot flush the table of a kernel bridge, but the kernel purges the entries that are older than the
        ageing time as soon as it changes: the time is cut to one second, until the entries have expired.
        """

        self._check_bridge()
        async with self._clear_lock:
            try:
                with open(f"{_SYSFS_NET}/{self._bridge_name}/bridge/ageing_time") as f:
                    ageing = max(1, round(int(f.read().strip()) / 100))  # the kernel counts in 1/100 s
            except (OSError, ValueError):
                ageing = _DEFAULT_AGEING_TIME
            await self._ubridge_send(f'brctl setageing "{self._bridge_name}" 1')
            try:
                await asyncio.sleep(2)
            finally:
                await self._ubridge_send(f'brctl setageing "{self._bridge_name}" {ageing}')

    def link_state(self, port_number):
        """
        The state of the link of a port, as a switch tells it.

        A port wired to a kernel interface (the TAP or veth of a VPCS, a Docker container, a QEMU VM or another switch)
        has the carrier of that interface, which follows the node at the other end: it is lost when that node is
        stopped. The other end of a UDP relay port cannot be seen, such a port is connected as long as it has a link.

        :param port_number: port number
        :returns: administratively down (shut down), not connected (no link), down (no carrier) or connected
        """

        settings = self._port_settings(port_number)
        if settings and settings.get("shutdown"):
            return "administratively down"  # whether a link is drawn or not, as on a Cisco switch
        if not self._nios.get(port_number):
            return "not connected"
        anchor = self._kernel_ports.get(port_number)
        if anchor is None:
            return "connected"
        try:
            with open(f"{_SYSFS_NET}/{anchor}/carrier") as f:
                # reading the carrier of an interface that is down is an error, which is also "down"
                return "connected" if f.read().strip() == "1" else "down"
        except OSError:
            return "down"

    def port_by_name(self, name):
        """
        :param name: name of the port, the case does not matter
        :returns: the settings of the port
        :raises NodeError: if there is no such port
        """

        port = next((p for p in self._ports_mapping if p["name"].lower() == name.lower()), None)
        if port is None:
            raise NodeError(f"Unknown interface '{name}'")
        return port

    async def set_port_shutdown(self, name, shutdown):
        """
        Turns a port off or on. The setting belongs to the ports mapping, so it is saved with the project.

        :param name: name of the port
        :param shutdown: True to turn it off
        """

        port = self.port_by_name(name)
        port["shutdown"] = bool(shutdown)
        await self._apply_port_state(port["port_number"])
        self.updated()

    async def set_port_mode(self, name, port_type):
        """
        Changes the mode of a port, in place on a running switch. The VLAN number stays: it is the VLAN of an access
        port, the native VLAN of a trunk, and the outer VLAN of a QinQ port.

        :param name: name of the port
        :param port_type: access, dot1q or qinq
        """

        port = self.port_by_name(name)
        if port["type"] == port_type:
            return
        previous_mapping = [dict(p) for p in self._ports_mapping]
        port["type"] = port_type
        port["ethertype"] = "0x8100"  # another ethertype is only for a QinQ port
        try:
            await self.update_port_settings(previous_mapping)
        except Exception:
            self._ports_mapping[:] = previous_mapping
            raise
        self.updated()

    async def set_port_vlan(self, name, vlan):
        """
        Changes the VLAN of a port, in place on a running switch: the VLAN of an access port, the native VLAN of a
        trunk, and the outer VLAN of a QinQ port.

        :param name: name of the port
        :param vlan: VLAN number
        """

        port = self.port_by_name(name)
        if port["vlan"] == vlan:
            return
        previous_mapping = [dict(p) for p in self._ports_mapping]
        port["vlan"] = vlan
        try:
            await self.update_port_settings(previous_mapping)
        except Exception:
            self._ports_mapping[:] = previous_mapping
            raise
        self.updated()

    def set_port_description(self, name, description):
        """
        Sets the description of a port, which is saved with the project.

        :param name: name of the port
        :param description: the text, or None to remove it
        """

        port = self.port_by_name(name)
        if description and len(description) > 200:
            raise NodeError("The description is limited to 200 characters")
        if description:
            port["description"] = description
        else:
            port.pop("description", None)
        self.updated()

    async def _apply_port_state(self, port_number, nio=None, wiring=False):
        """
        Applies whether a port is up: the link is not suspended and the port is not shut down.

        :param nio: the NIO of the port, when it is not registered yet
        :param wiring: the port is being wired, nothing has to be done for a port that stays up
        """

        nio = nio or self._nios.get(port_number)
        if nio is None:
            return
        settings = self._port_settings(port_number)
        shutdown = bool(settings and settings.get("shutdown"))
        up = not nio.suspend and not shutdown
        if port_number in self._kernel_ports:
            await self._set_adapter_carrier(0, up, port_number)
        elif port_number in self._tap_by_port and not (wiring and up):
            # a relay port: its TAP is what the bridge sees
            await self._ubridge_send(f'link set "{self._tap_by_port[port_number]}" {"up" if up else "down"}')
        # the web UI colours the port label of the link with this
        self.project.emit(
            "node.interface_status",
            {
                "project_id": self.project.id,
                "node_id": self.id,
                "adapter_number": 0,
                "port_number": port_number,
                "status": "stopped" if shutdown else "started",
            },
        )

    def port_mac(self, port_number):
        """
        The burned-in address of a port. The kernel gives the interfaces behind the ports random
        addresses that change on every start, so the switch has its own: stable, locally
        administered and consecutive, like the addresses of a real switch.

        :param port_number: number of the port
        :returns: the address as aa:bb:cc:dd:ee:ff
        """

        return switch_port_mac(self.id, port_number)

    def interface_info(self, name):
        """
        Gathers what is known about one port of the switch.

        :param name: name of the port, the case does not matter
        :returns: dictionary with the keys name, type, vlan, ethertype, state, shutdown, description, stp, macs (None if the table
                  cannot be read) and statistics (None if the link is down)
        :raises NodeError: if there is no such port
        """

        port = self.port_by_name(name)
        number = port["port_number"]
        interface = self._tap_by_port.get(number) or self._kernel_ports.get(number)
        info = {
            "name": port["name"],
            "mac": self.port_mac(number),
            "type": port["type"],
            "vlan": port["vlan"],
            "ethertype": port.get("ethertype", "0x8100"),
            "state": self.link_state(number),
            "shutdown": bool(port.get("shutdown")),
            "description": port.get("description"),
            "mtu": None,
            "stp": None,
            "macs": None,
            "statistics": None,
        }
        if interface:
            # the MTU of the interface behind the port, the switch has no setting of its own
            try:
                with open(f"{_SYSFS_NET}/{interface}/mtu") as f:
                    info["mtu"] = int(f.read().strip())
            except (OSError, ValueError):
                pass
        try:
            info["macs"] = sum(1 for entry in self.mac_table() if entry["port_number"] == number)
            stp = self.stp_info()
            if stp:
                info["stp"] = next((p for p in stp["ports"] if p["port_number"] == number), None)
        except NodeError:
            pass  # the switch is not started, or its bridge is gone: the other details are still shown
        if self._nios.get(number) and interface:
            try:
                info["statistics"] = {}
                for direction in ("rx", "tx"):
                    for counter in ("packets", "bytes", "errors", "dropped"):
                        key = f"{direction}_{counter}"
                        with open(f"{_SYSFS_NET}/{interface}/statistics/{key}") as f:
                            info["statistics"][key] = int(f.read().strip())
            except (OSError, ValueError):
                info["statistics"] = None
        return info

    def stp_info(self):
        """
        Reads the spanning tree state of the kernel bridge.

        :returns: None if the protocol is disabled, otherwise a dictionary with the keys bridge_id, root_id,
                  root_path_cost, is_root and ports (name, role, state and cost of each port)
        """

        self._check_bridge()
        if not self._stp:
            return None
        bridge = f"{_SYSFS_NET}/{self._bridge_name}"

        def read(path):
            with open(path) as f:
                return f.read().strip()

        ports = {tap: number for number, tap in self._tap_by_port.items()}
        ports.update({anchor: number for number, anchor in self._kernel_ports.items()})
        try:
            bridge_id = read(f"{bridge}/bridge/bridge_id")
            root_id = read(f"{bridge}/bridge/root_id")
            root_port = int(read(f"{bridge}/bridge/root_port"))
            root_path_cost = int(read(f"{bridge}/bridge/root_path_cost"))
            infos = []
            for interface in os.listdir(f"{bridge}/brif"):
                number = ports.get(interface)
                if number is None:
                    continue  # not a port of this switch, such as a cascade link
                kernel_port = int(read(f"{bridge}/brif/{interface}/port_no"), 16)
                state = _STP_PORT_STATES.get(int(read(f"{bridge}/brif/{interface}/state")), "unknown")
                if kernel_port == root_port:
                    role = "root"
                elif state == "blocking":
                    role = "alternate"
                else:
                    role = "designated"
                infos.append(
                    {
                        "port_number": number,
                        "name": self._port_settings(number)["name"],
                        "role": role,
                        "state": state,
                        "cost": int(read(f"{bridge}/brif/{interface}/path_cost")),
                    }
                )
        except (OSError, ValueError) as e:
            raise NodeError(f"Cannot read the spanning tree state: {e}")
        infos.sort(key=lambda port: port["port_number"])
        return {
            "bridge_id": bridge_id,
            "root_id": root_id,
            "root_path_cost": root_path_cost,
            "is_root": bridge_id == root_id,
            "ports": infos,
        }

    def is_running_for_console(self):
        """
        The switch reports a "stopped" status internally (see ``_started``), so use its own flag.
        """

        return self._started

    def _check_bridge(self):
        """
        :raises NodeError: if the switch has no kernel bridge, or it was removed from the host behind our back
        """

        if not self._bridge_name or not self._bridge_created:
            raise NodeError("The switch is not started")
        if not os.path.isdir(f"{_SYSFS_NET}/{self._bridge_name}"):
            raise NodeError(f"The kernel bridge {self._bridge_name} of the switch does not exist, restart the switch")

    def mac_table(self):
        """
        Reads the MAC address table the kernel bridge has learned.

        The kernel keeps at most 256 entries in the file it exposes for this. The table does not say which VLAN
        an address was learned in, so the VLAN is only given for access ports, which carry a single VLAN.

        :returns: list of dictionaries with the keys mac, port_number, port_name, vlan and age (in seconds),
                  sorted by port
        """

        self._check_bridge()
        bridge = f"{_SYSFS_NET}/{self._bridge_name}"

        # kernel port number -> interface name
        interfaces = {}
        try:
            for interface in os.listdir(f"{bridge}/brif"):
                with open(f"{bridge}/brif/{interface}/port_no") as f:
                    interfaces[int(f.read().strip(), 16)] = interface
            with open(f"{bridge}/brforward", "rb") as f:
                data = f.read()
        except OSError as e:
            raise NodeError(f"Cannot read the MAC address table: {e}")

        # interface name -> port number of the switch
        ports = {tap: number for number, tap in self._tap_by_port.items()}
        ports.update({anchor: number for number, anchor in self._kernel_ports.items()})

        entries = []
        for offset in range(0, len(data) - _FDB_ENTRY_SIZE + 1, _FDB_ENTRY_SIZE):
            entry = data[offset : offset + _FDB_ENTRY_SIZE]
            mac = ":".join(f"{byte:02x}" for byte in entry[0:6])
            is_local = entry[7]
            if is_local:
                # the address of one of the bridge's own interfaces, not a device behind the switch
                continue
            kernel_port = entry[6] | (entry[12] << 8)
            (ageing,) = struct.unpack_from("=I", entry, 8)
            interface = interfaces.get(kernel_port)
            port_number = ports.get(interface)
            settings = self._port_settings(port_number) if port_number is not None else None
            entries.append(
                {
                    "mac": mac,
                    "port_number": port_number,
                    "port_name": settings["name"] if settings else (interface or str(kernel_port)),
                    "vlan": int(settings["vlan"]) if settings and settings["type"] == "access" else None,
                    "age": ageing // 100,  # the kernel counts in 1/100 s
                }
            )
        entries.sort(key=lambda e: (e["port_number"] is None, e["port_number"] or 0, e["mac"]))
        return entries

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #

    async def create(self):
        """
        Creates this switch.
        """

        await self.start()
        log.debug(f'Ethernet switch "{self._name}" [{self._id}] has been created')

    async def start(self):
        """
        Starts this switch: bring up uBridge, create the kernel bridge, and
        re-wire any ports already bound before a restart.
        """

        async with self._start_lock:
            if not self._started:
                if self._ubridge_hypervisor and self._ubridge_hypervisor.is_running():
                    await self._stop_ubridge()
                await self._start_ubridge(self._ubridge_require_privileged_access)
                # A fresh uBridge process: the tc capabilities must be probed again.
                self._ubridge_tc_caps = None
                await self._ensure_bridge()
                for port_number in self._nios:
                    if self._nios[port_number]:
                        try:
                            if isinstance(self._nios[port_number], NIOAnchor):
                                await self._add_kernel_port(self._nios[port_number], port_number)
                            else:
                                await self._add_ubridge_connection(self._nios[port_number], port_number)
                        except (UbridgeError, NodeError) as e:
                            self._started = False
                            raise e
                self._started = True
                await self.apply_console()

    async def apply_console(self):
        """
        Starts, restarts or stops the console shell so it matches ``console_type`` and ``console``.
        """

        await self._stop_console()
        if self._console_type != "telnet" or not self._console:
            return
        server = EmbedShellServer(EthernetSwitchConsole(self))
        try:
            await server.start(self._manager.port_manager.console_host, self._console)
        except OSError as e:
            raise NodeError(f'Cannot start the console of Ethernet switch "{self._name}" on port {self._console}: {e}')
        self._console_server = server
        log.info(f'Ethernet switch "{self._name}" [{self._id}] console started on port {self._console}')

    async def _stop_console(self):

        server, self._console_server = self._console_server, None
        if server:
            await server.stop()

    async def _ensure_bridge(self):
        """
        Creates the per-node kernel bridge once and enables VLAN filtering.
        Applies the bridge-level QinQ ethertype if any port needs it.

        The bridge name is deterministic: ``gns3`` + the first 6 hex chars of
        this switch's UUID (kernel interface names are ≤ 15 chars).  A stale
        bridge from a previous crash is deleted first so ``brctl create`` never
        hits EEXIST.

        A server killed before ``close()`` leaves that bridge with its ports
        still enslaved: a peer's persistent anchor TAP or a cascade veth end
        outlives uBridge, and uBridge's ``brctl delete`` refuses a bridge that
        still has ports (EBUSY). Every leftover member is released first
        (same-host sysfs listing); no port of this switch is wired yet, and
        the re-wiring re-enslaves the ones that are still linked.
        """

        if self._bridge_created:
            return
        # deterministic short name — 10 chars, always fits the 15-char kernel cap
        self._bridge_name = "gns3" + self._id.replace("-", "")[:6]
        # crash recovery: release any leftover bridge's ports, then delete it
        try:
            leftover_members = os.listdir(f"/sys/class/net/{self._bridge_name}/brif")
        except OSError:
            leftover_members = []  # no leftover bridge
        for member in leftover_members:
            with contextlib.suppress(UbridgeError):
                await self._ubridge_send(f'brctl delif "{self._bridge_name}" "{member}"')
        try:
            await self._ubridge_send(f'brctl delete "{self._bridge_name}"')
        except UbridgeError:
            pass  # not found = nothing to clean
        await self._ubridge_send(f'brctl create "{self._bridge_name}"')
        # ``brctl create`` leaves the bridge DOWN; bring it UP so it forwards.
        await self._ubridge_send(f'link set "{self._bridge_name}" up')
        await self._ubridge_send(f'brctl vlanfiltering "{self._bridge_name}" on')
        if self._stp:
            await self._ubridge_send(f'brctl stp "{self._bridge_name}" on')
        self._bridge_created = True
        await self._apply_bridge_proto_if_needed()

    async def _apply_bridge_proto_if_needed(self):
        """
        If any port is a QinQ port using the 802.1ad ethertype (0x88a8), switch
        the whole bridge to that protocol. A Linux bridge has a single VLAN
        protocol, so mixed QinQ ethertypes within one switch are not supported.
        """

        proto = None
        for port in self._ports_mapping:
            if port.get("type") == "qinq":
                # normalise case: the schema carries uppercase (e.g. "0x88A8") but
                # brctl setvlanproto wants lowercase hex
                ethertype = port.get("ethertype", "0x8100").lower()
                if ethertype not in _SUPPORTED_VLAN_ETHERTYPE:
                    raise NodeError(
                        f"VLAN ethertype {ethertype} is not supported by the Linux bridge "
                        f"(only 0x8100/0x88a8) for QinQ port {port['name']}"
                    )
                if ethertype == _QINQ_ETHERTYPE:
                    proto = _QINQ_ETHERTYPE
        if proto and not self._bridge_proto_set:
            await self._ubridge_send(f'brctl setvlanproto "{self._bridge_name}" {proto}')
            self._bridge_proto_set = True

    async def delete(self):
        """
        Deletes this switch.
        """

        return await self.close()

    async def close(self):
        """
        Closes this switch: release UDP ports, tear down the kernel bridge, stop uBridge.
        """

        await self._stop_console()
        if not (await super().close()):
            return False

        for nio in self._nios.values():
            if nio and isinstance(nio, NIOUDP):
                self.manager.port_manager.release_udp_port(nio.lport, self._project)
        self._nios.clear()

        if self._ubridge_hypervisor and self._ubridge_hypervisor.is_running() and self._bridge_created:
            # Project close runs every node's close concurrently: a peer's
            # anchor may still be enslaved at this instant (its node's close
            # is in flight), which would make the bridge delete fail EBUSY
            # and leak an empty bridge. Detach every member we know first —
            # a peer anchor that is already gone answers ENOENT (suppressed;
            # the kernel removed it with the interface), and our own TAPs go
            # with the relay teardown — so the delete always sees an empty
            # bridge. The foreign anchors themselves are not ours to delete.
            for anchor in self._kernel_ports.values():
                with contextlib.suppress(UbridgeError):
                    await self._ubridge_send(f'brctl delif "{self._bridge_name}" "{anchor}"')
            # Cascade pairs die with the switch: the delif above released
            # this end, and deleting it takes the peer end (still enslaved
            # on the other side, if that close is still in flight) out of
            # its bridge as well — which is where the pair is headed anyway,
            # the link is going away with the project. The other switch's
            # own delete answers ENOENT, suppressed.
            for port_number in self._cascade_peers:
                anchor = self._kernel_ports.get(port_number)
                if anchor is not None:
                    with contextlib.suppress(UbridgeError):
                        await self._ubridge_send(f'docker delete_veth "{anchor}"')
            for tap in self._tap_by_port.values():
                with contextlib.suppress(UbridgeError):
                    await self._ubridge_send(f'brctl delif "{self._bridge_name}" "{tap}"')
            try:
                # Deleting the bridge releases any enslaved TAPs; uBridge destroys
                # them when it stops below.
                await self._ubridge_send(f'brctl delete "{self._bridge_name}"')
            except UbridgeError as e:
                log.warning(f'Could not delete kernel bridge "{self._bridge_name}": {e}')
            self._bridge_created = False
            self._bridge_proto_set = False
            self._bridge_name = None
        self._tap_by_port.clear()
        self._kernel_ports.clear()
        self._cascade_peers.clear()
        self._started = False

        await self._stop_ubridge()
        log.debug(f'Ethernet switch "{self._name}" [{self._id}] has been closed')
        return True

    # ------------------------------------------------------------------ #
    # per-port wiring
    # ------------------------------------------------------------------ #

    async def add_nio(self, nio, port_number):
        """
        Adds a NIO as a new port on this switch.

        Two kinds are accepted: a UDP NIO (relay datapath — the per-port
        uBridge relay ends in a bridge TAP) and the kernel datapath's
        NIOAnchor (the peer's anchor is absorbed straight into this switch's
        kernel bridge).

        :param nio: NIO instance to add
        :param port_number: port to allocate for the NIO
        """

        if port_number in self._nios:
            raise NodeError(f"Port {port_number} isn't free")
        if not isinstance(nio, (NIOUDP, NIOAnchor)):
            raise NodeError("Ethernet switch ports only support UDP NIOs and anchor NIOs")

        log.debug(f'Ethernet switch "{self._name}" [{self._id}]: NIO {nio} bound to port {port_number}')
        try:
            await self.start()
            if isinstance(nio, NIOAnchor):
                await self._add_kernel_port(nio, port_number)
            else:
                await self._add_ubridge_connection(nio, port_number)
            self._nios[port_number] = nio
        except (NodeError, UbridgeError) as e:
            log.error(f'Cannot add NIO on Ethernet switch "{self._name}": {e}')
            await self._stop_ubridge()
            self.status = "stopped"
            self._nios[port_number] = nio
            self.project.emit("log.error", {"message": str(e)})

    async def _add_ubridge_connection(self, nio, port_number):
        """
        Wires one port: a per-port uBridge relay (nio_tap <-> nio_udp) whose TAP
        is enslaved to the kernel bridge, with the port's VLAN mode applied.
        """

        port_settings = self._port_settings(port_number)
        if port_settings is None:
            raise NodeError(f"Port {port_number} doesn't exist on Ethernet switch '{self.name}'")

        ubridge_bridge = self._ubridge_bridge_name(port_number)
        tap = self._tap_name(port_number)

        # per-port uBridge relay -- uBridge holds the TAP fd. Nothing created
        # this TAP before: add_nio_tap mints it (transient, a free name) and
        # hardens it L2-only at creation (ubridge-l2-anchor-spec §B, the fifth
        # creator — the server issues no link l2only of its own).
        await self._ubridge_send(f"bridge create {ubridge_bridge}")
        await self._ubridge_send(f'bridge add_nio_tap {ubridge_bridge} "{tap}"')
        # enslave the same TAP to the kernel bridge (the cloud.py::_add_linux_ethernet move)
        await self._ubridge_send(f'brctl addif "{self._bridge_name}" "{tap}"')
        await self._apply_port_stp(tap)
        # VLAN membership for this port's access/trunk/qinq mode
        await self._apply_port_vlan(port_settings, tap)
        # GNS3 link endpoint
        await self._ubridge_send(f"bridge add_nio_udp {ubridge_bridge} {nio.lport} {nio.rhost} {nio.rport}")
        await self._ubridge_apply_filters(ubridge_bridge, nio.filters)
        await self._ubridge_apply_markers(ubridge_bridge, nio)
        if nio.capturing:
            await self._ubridge_send(f'bridge start_capture {ubridge_bridge} "{nio.pcap_output_file}"')
        await self._ubridge_send(f"bridge start {ubridge_bridge}")
        self._tap_by_port[port_number] = tap
        await self._apply_port_state(port_number, nio, wiring=True)

    # ------------------------------------------------------------------ #
    # kernel datapath: absorb the peer's anchor (fast path)
    # ------------------------------------------------------------------ #

    def _kernel_host_ifc(self, adapter_number, port_number=0):
        """
        The foreign anchor absorbed on a port, or None for a relay port. The
        switch has no adapters, so *adapter_number* is always 0.
        """

        return self._kernel_ports.get(port_number)

    def _kernel_anchors(self):
        """
        Every absorbed anchor — the interfaces this switch bridges and on
        which kernel markers may attach (the mixin's marker polymorphism).
        """

        return set(self._kernel_ports.values())

    def _kernel_error(self, message):
        return NodeError(message)

    async def _add_kernel_port(self, nio, port_number):
        """
        Absorbs the peer's anchor for one port: joins the anchor straight to
        this switch's kernel bridge and applies the port's VLAN mode — no
        relay, no per-port TAP, the peer anchor *is* the port.

        The anchor only exists on the host while the peer is running (its
        compute creates it at node start), so a link created against a
        stopped peer defers the join: the port remembers the anchor and
        ``update_nio`` completes the wiring when the controller re-pushes
        the NIO after the peer starts (UdpLink.node_started). A peer
        restart can also replace the interface under the same name, so the
        membership is re-checked rather than assumed.

        The link state the anchored end carries (capture, markers, tc
        impairments) is applied by the shared mixin flow: NIOAnchor reports
        no per-link bridge, so only the link state is applied here, while
        the bridge membership above is this switch's own.
        """

        port_settings = self._port_settings(port_number)
        if port_settings is None:
            raise NodeError(f"Port {port_number} doesn't exist on Ethernet switch '{self.name}'")

        anchor = nio.anchor
        if nio.peer is not None:
            # Cascade: this port is one end of a link-owned veth pair. Both
            # sides create the pair when their end is missing — the two
            # uBridge processes may race (the project-open batch even wires
            # different nodes concurrently), one create wins and the other's
            # failure is re-checked against the kernel: an existing pair
            # means the race was lost, anything else is a real failure the
            # link must not paper over. A pre-existing end (this switch
            # restarted, or a leftover from a previous life of this link id
            # — the names are a function of it) is reused as-is: the other
            # end may still be a live port of the peer switch, and a stale
            # tc qdisc is all a reused end can carry (VLAN entries die with
            # the bridge that held them).
            self._cascade_peers[port_number] = nio.peer
            if not os.path.exists(f"/sys/class/net/{anchor}"):
                try:
                    await self._ubridge_send(f'docker create_veth "{anchor}" "{nio.peer}"')
                except UbridgeError:
                    if not os.path.exists(f"/sys/class/net/{anchor}"):
                        raise
            else:
                with contextlib.suppress(UbridgeError):
                    await self._ubridge_send(f'tc reset "{anchor}"')
            # ``docker create_veth`` hardens only its FIRST end (the Docker
            # shape: host anchor plus a container leg that keeps its L3
            # life). Here BOTH ends are anchors, and whichever switch loses
            # the create race owns the second, unhardened end — its kernel
            # IPv6 link-local would give the switch fabric a silent L3
            # identity (ubridge-l2-anchor-spec §E). Each switch hardens its
            # OWN end once the pair exists; idempotent, and it covers a
            # reused pre-existing end as well.
            try:
                await self._ubridge_send(f'link l2only "{anchor}" on')
            except UbridgeError as e:
                log.warning(
                    f'Ethernet switch "{self._name}" [{self._id}]: could not harden cascade end "{anchor}" L2-only: {e}'
                )
        # Register before _kernel_attach: the marker reconcile recognises
        # kernel anchors through _kernel_anchors().
        self._kernel_ports[port_number] = anchor
        if not os.path.exists(f"/sys/class/net/{anchor}"):
            log.info(
                f'Ethernet switch "{self._name}" [{self._id}]: anchor {anchor} for port {port_number} does not exist yet '
                "(peer not started); join deferred"
            )
            return
        try:
            await self._ubridge_send(f'brctl addif "{self._bridge_name}" "{anchor}"')
            await self._apply_port_stp(anchor)
            await self._apply_port_vlan(port_settings, anchor)
            await self._kernel_attach(anchor, nio)
            await self._apply_port_state(port_number, nio)
        except (NodeError, UbridgeError):
            self._kernel_ports.pop(port_number, None)
            with contextlib.suppress(UbridgeError):
                await self._ubridge_send(f'brctl delif "{self._bridge_name}" "{anchor}"')
            raise

    async def _remove_kernel_port(self, port_number):
        """
        Releases an absorbed anchor: detaches the link state (markers,
        impairments, carrier) and takes the anchor out of the switch bridge.
        The anchor itself belongs to the peer and survives. A cascade end
        dies with the link instead: deleting one veth end destroys the pair
        (and the peer end with it), so either side's teardown converges on
        the same gone pair — the other side's delif then answers ENOENT,
        suppressed.
        """

        anchor = self._kernel_ports.pop(port_number, None)
        peer = self._cascade_peers.pop(port_number, None)
        if anchor is None:
            return
        await self._remove_kernel_markers(anchor)
        with contextlib.suppress(UbridgeError):
            await self._ubridge_send(f'tc reset "{anchor}"')
        if self._bridge_created:
            with contextlib.suppress(UbridgeError):
                await self._ubridge_send(f'brctl delif "{self._bridge_name}" "{anchor}"')
        with contextlib.suppress(UbridgeError):
            await self._ubridge_send(f'link set "{anchor}" down')
        if peer is not None:
            with contextlib.suppress(UbridgeError):
                await self._ubridge_send(f'docker delete_veth "{anchor}"')

    async def _delete_ubridge_connection(self, port_number):
        """
        Tears down one port's wiring: release the TAP from the bridge and delete
        the per-port uBridge relay.
        """

        tap = self._tap_by_port.pop(port_number, None)
        ubridge_bridge = self._ubridge_bridge_name(port_number)
        if tap is not None and self._bridge_created:
            try:
                await self._ubridge_send(f'brctl delif "{self._bridge_name}" "{tap}"')
            except UbridgeError as e:
                log.warning(f'Could not remove TAP "{tap}" from bridge "{self._bridge_name}": {e}')
        try:
            await self._ubridge_send(f"bridge delete {ubridge_bridge}")
        except UbridgeError as e:
            log.warning(f"Could not delete uBridge bridge {ubridge_bridge}: {e}")

    async def remove_nio(self, port_number):
        """
        Removes the specified NIO from this switch.

        :param port_number: allocated port number
        :returns: the NIO that was bound to the allocated port
        """

        if port_number not in self._nios:
            raise NodeError(f"Port {port_number} is not allocated")

        await self.stop_capture(port_number)
        nio = self._nios[port_number]
        if isinstance(nio, NIOUDP):
            self.manager.port_manager.release_udp_port(nio.lport, self._project)

        log.debug(f'Ethernet switch "{self._name}" [{self._id}]: NIO {nio} removed from port {port_number}')
        del self._nios[port_number]
        if self._ubridge_hypervisor and self._ubridge_hypervisor.is_running():
            if isinstance(nio, NIOAnchor):
                await self._remove_kernel_port(port_number)
            else:
                await self._delete_ubridge_connection(port_number)
        return nio

    def get_nio(self, port_number):
        """
        Gets a port NIO binding.

        :param port_number: port number
        :returns: NIO instance
        """

        if port_number not in self._nios:
            raise NodeError(f"Port {port_number} is not connected")
        return self._nios[port_number]

    async def update_nio(self, port_number, nio):
        """
        Re-applies filters/markers (and carrier) for a port when a link is
        updated: on the per-port uBridge relay for a relay port, on the
        absorbed anchor (tc + kernel markers) for a kernel port.
        """

        if not (self._ubridge_hypervisor and self._ubridge_hypervisor.is_running()):
            return
        if port_number in self._kernel_ports:
            anchor = self._kernel_ports[port_number]
            if not os.path.exists(f"/sys/class/net/{self._bridge_name}/brif/{anchor}"):
                # Not joined (a deferred link whose peer has just started, or
                # a peer restart that replaced its anchor under the same
                # name): complete the whole wiring now.
                await self._add_kernel_port(nio, port_number)
                return
            # Kernel port: reconcile on the anchor — markers, tc impairments
            # and the carrier the suspend flag drives. No re-joining, no
            # VLAN re-programming (the port mode did not change).
            await self._kernel_update(anchor, nio)
            await self._apply_port_state(port_number, nio)
            return
        ubridge_bridge = self._ubridge_bridge_name(port_number)
        await self._ubridge_apply_filters(ubridge_bridge, nio.filters)
        await self._ubridge_apply_markers(ubridge_bridge, nio)

    # ------------------------------------------------------------------ #
    # VLAN mode translation
    # ------------------------------------------------------------------ #

    async def _reconfigure_port_vlan(self, iface, old_settings, new_settings):
        """
        Moves one port's VLAN membership from its previous mode to the new one
        **in place**: the port never leaves the bridge, so there is no traffic
        gap, no FDB flush, and nothing that detaches an interface this switch
        does not own (an absorbed kernel anchor belongs to the peer's node —
        re-enslaving it from here is not this switch's business).

        Each mode's membership, as installed on a clean port by
        ``_apply_port_vlan``: access(N) = {N, PVID untagged}; dot1q(V) =
        {1..4094, tagged} plus V as PVID untagged (the all-VIDs entry is a
        single range entry); qinq(O) = {O, PVID untagged}. The transition
        deletes exactly the previous mode's entries the new mode does not
        want, then adds the new mode's entries — the dot1q range is added and
        deleted as one range operation.
        """

        old_type, old_vlan = old_settings["type"], int(old_settings["vlan"])
        new_type, new_vlan = new_settings["type"], int(new_settings["vlan"])
        if old_type == new_type and old_vlan == new_vlan:
            return

        br = self._bridge_name
        commands = []

        if old_type == "dot1q" and new_type != "dot1q":
            # the admits-all-VIDs range, the old native VLAN included in it
            commands.append(f'brctl vlan_del "{br}" "{iface}" 1 vid 4094')
        elif old_type == "dot1q":
            if old_vlan != new_vlan:
                commands.append(f'brctl vlan_del "{br}" "{iface}" {old_vlan}')
        elif new_type == "dot1q" or old_vlan != new_vlan:
            # access/qinq single-VID entry, replaced by the new mode's
            commands.append(f'brctl vlan_del "{br}" "{iface}" {old_vlan}')

        if new_type == "dot1q":
            if old_type != "dot1q":
                commands.append(f'brctl vlan_add "{br}" "{iface}" 1 vid 4094')
            commands.append(f'brctl vlan_add "{br}" "{iface}" {new_vlan} pvid untagged')
        else:
            commands.append(f'brctl vlan_add "{br}" "{iface}" {new_vlan} pvid untagged')

        for command in commands:
            await self._ubridge_send(command)

    async def _apply_port_vlan(self, port_settings, tap):
        """
        Translates an ESW port mode into ``brctl`` VLAN primitives, for a
        **newly wired** port. The port must already be enslaved to the bridge
        and carry the default PVID 1.

        - access VLAN N: drop default 1, add N as PVID + egress untagged.
        - dot1q trunk (native N): drop default 1, admit all VIDs tagged, then mark
          the native VLAN PVID + untagged. (The ESW model declares only the native
          VLAN per trunk port, so the trunk admits all VIDs, like the emulated ESW.)
        - qinq (outer N): the bridge-level protocol is set separately; the port
          gets the service VLAN as PVID + untagged so customer frames are S-tagged.

        Mode *changes* on an already-wired port go through
        ``_reconfigure_port_vlan`` (in place, no re-enslaving) instead.
        """

        br = self._bridge_name
        port_type = port_settings["type"]
        vlan = int(port_settings["vlan"])

        if port_type == "access":
            await self._ubridge_send(f'brctl vlan_del "{br}" "{tap}" 1')
            await self._ubridge_send(f'brctl vlan_add "{br}" "{tap}" {vlan} pvid untagged')
        elif port_type == "dot1q":
            await self._ubridge_send(f'brctl vlan_del "{br}" "{tap}" 1')
            await self._ubridge_send(f'brctl vlan_add "{br}" "{tap}" 1 vid 4094')
            await self._ubridge_send(f'brctl vlan_add "{br}" "{tap}" {vlan} pvid untagged')
        elif port_type == "qinq":
            # setvlanproto is applied at the bridge level by _apply_bridge_proto_if_needed
            await self._ubridge_send(f'brctl vlan_del "{br}" "{tap}" 1')
            await self._ubridge_send(f'brctl vlan_add "{br}" "{tap}" {vlan} pvid untagged')
        else:
            raise NodeError(f"Unknown port type '{port_type}' on Ethernet switch '{self.name}'")

    async def update_port_settings(self, previous_mapping=None):
        """
        Reconciles port settings after a ``ports_mapping`` update. Only the
        wired ports whose mode/VLAN actually changed are touched, and each
        change is applied in place (``_reconfigure_port_vlan``) — no port is
        ever detached from the bridge just to change its VLANs, on the
        switch's own relay TAPs and on absorbed kernel anchors alike.

        :param previous_mapping: the ports_mapping as it was before this
            update (the caller's duty — the setter has already stored the new
            one); without it nothing can be diffed and no port is touched.
        """

        await self._apply_bridge_proto_if_needed()
        if not (self._ubridge_hypervisor and self._ubridge_hypervisor.is_running() and self._bridge_created):
            return

        previous = {port["port_number"]: port for port in (previous_mapping or [])}
        wired = dict(self._tap_by_port)
        for port_number, anchor in self._kernel_ports.items():
            if not os.path.exists(f"/sys/class/net/{anchor}"):
                # A kernel port whose peer is stopped keeps its registration
                # but has no interface yet (the join is deferred by design):
                # vlan commands would fail with ENODEV and abort the whole
                # reconcile. Its new settings apply when the peer starts —
                # the deferred join runs _apply_port_vlan then.
                continue
            wired[port_number] = anchor
        for port_number, iface in wired.items():
            new_settings = self._port_settings(port_number)
            if new_settings is None:
                continue
            old_settings = previous.get(port_number)
            if old_settings is None:
                # a wired port always has previous settings; without them a
                # diff is impossible and re-enslaving would be guessing
                log.warning(
                    f'Ethernet switch "{self._name}" [{self._id}]: no previous settings for wired port {port_number}; '
                    "VLAN reconfiguration skipped"
                )
                continue
            if bool(old_settings.get("shutdown")) != bool(new_settings.get("shutdown")):
                await self._apply_port_state(port_number)
            await self._reconfigure_port_vlan(iface, old_settings, new_settings)

    # ------------------------------------------------------------------ #
    # capture
    # ------------------------------------------------------------------ #

    async def start_capture(self, port_number, output_file, data_link_type="DLT_EN10MB"):
        """
        Starts a packet capture on a port — on the per-port relay bridge for
        a relay port, on the absorbed anchor (AF_PACKET, capture start_kernel)
        for a kernel port.

        :param port_number: allocated port number
        :param output_file: PCAP destination file for the capture
        :param data_link_type: PCAP data link type (DLT_*), default is DLT_EN10MB
        """

        nio = self.get_nio(port_number)
        if nio.capturing:
            raise NodeError(f"Packet capture is already activated on port {port_number}")
        nio.start_packet_capture(output_file)
        if self._ubridge_hypervisor and self._ubridge_hypervisor.is_running():
            anchor = self._kernel_ports.get(port_number)
            if anchor is not None:
                # One capture per interface; a failed start rolls the port's
                # flag back.
                try:
                    await self._ubridge_send(f'capture start_kernel {anchor} "{output_file}"')
                except Exception:
                    nio.stop_packet_capture()
                    raise
            else:
                ubridge_bridge = self._ubridge_bridge_name(port_number)
                await self._ubridge_send(f'bridge start_capture {ubridge_bridge} "{output_file}"')
        log.debug(f'Ethernet switch "{self.name}" [{self.id}]: starting packet capture on port {port_number}')

    async def stop_capture(self, port_number):
        """
        Stops a packet capture on a port.

        :param port_number: allocated port number
        """

        nio = self.get_nio(port_number)
        if not nio.capturing:
            return
        nio.stop_packet_capture()
        if self._ubridge_hypervisor and self._ubridge_hypervisor.is_running():
            anchor = self._kernel_ports.get(port_number)
            if anchor is not None:
                # Per-interface stop: only this port's capture is stopped.
                await self._ubridge_send(f"capture stop_kernel {anchor}")
            else:
                ubridge_bridge = self._ubridge_bridge_name(port_number)
                await self._ubridge_send(f"bridge stop_capture {ubridge_bridge}")
        log.debug(f'Ethernet switch "{self.name}" [{self.id}]: stopping packet capture on port {port_number}')
