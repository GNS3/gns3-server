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

"""
Curated allowlist of Netmiko device types usable over GNS3 console paths.

The device command runners (device show / device config / VPCS) always
target the node's console endpoint, which is a Telnet serial console
relayed by uBridge. Netmiko device types that connect over SSH (all the
non '_telnet' platform types) can therefore never succeed there: paramiko
waits for an SSH banner and gets Telnet negotiation bytes instead. This
module is the single source of truth used to:

* expose only usable device types to the Web UI (controller Netmiko API),
* reject unsupported device types before opening console connections.

Templates may also use device types backed by GNS3 configuration export recipes.

Keep this module dependency-free (standard library only) so it can be
imported from the controller, the API layer and the agent without pulling
in Netmiko.

SSH-only device types would require management-plane addressing (a
host/port override distinct from the console endpoint) before they can be
supported at all; they are intentionally not listed here.

See https://github.com/GNS3/gns3-server/issues/3135
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class NetmikoConsoleDeviceType:
    """
    An allowlisted Netmiko device type, with a note about what was
    validated against GNS3 console paths.
    """

    name: str
    note: str
    custom: bool = False  # GNS3-copilot custom driver ('gns3_' prefix)


# The allowlist is intentionally minimal: only device types validated in
# GNS3 labs are listed. Add a new entry (name + note, custom=True for the
# 'gns3_' prefixed drivers) once it has been validated against a GNS3
# console path; the Netmiko API, the template validation and the device
# runners all pick it up from this single source.
NETMIKO_DEVICE_TYPE_ALLOWLIST: tuple[NetmikoConsoleDeviceType, ...] = (
    NetmikoConsoleDeviceType(
        name="cisco_ios_telnet",
        note="Validated in GNS3 labs: Cisco IOS / IOS L2 (IOL, IOSv) telnet consoles.",
    ),
    NetmikoConsoleDeviceType(
        name="cisco_xr_telnet",
        note=(
            "Validated in GNS3 labs: Cisco IOS-XR (XRd) telnet / docker_exec console. "
            "Use a wide console geometry (e.g. 511x10000) to avoid pager prompts."
        ),
    ),
    NetmikoConsoleDeviceType(
        name="arista_eos_telnet",
        note=(
            "Validated in GNS3 labs: Arista cEOS telnet console (docker_exec). "
            "The template-native arista_eos type is SSH-only and is correctly rejected "
            "for console automation; use this telnet variant."
        ),
    ),
    NetmikoConsoleDeviceType(
        name="gns3_huawei_telnet_ce",
        note="GNS3 custom driver. Validated in GNS3 labs: Huawei CE series telnet console.",
        custom=True,
    ),
    NetmikoConsoleDeviceType(
        name="gns3_ruijie_telnet",
        note="GNS3 custom driver. Validated in GNS3 labs: Ruijie telnet console.",
        custom=True,
    ),
    NetmikoConsoleDeviceType(
        name="gns3_vpcs_telnet",
        note="GNS3 custom driver. Validated in GNS3 labs: VPCS telnet console.",
        custom=True,
    ),
    NetmikoConsoleDeviceType(
        name="gns3_junos_telnet",
        note=(
            "GNS3 custom driver. Validated in GNS3 labs: Juniper Junos (cJunosEvolved) "
            "docker_exec serial console; state-machine login handles the bootstrap CLI, "
            "the getty login prompt and the mgd cold-start silence."
        ),
        custom=True,
    ),
    NetmikoConsoleDeviceType(
        name="gns3_srl_telnet",
        note=(
            "GNS3 custom driver. Validated in GNS3 labs: Nokia SR Linux docker_exec "
            "telnet console; prompt terminator tolerates the ANSI escape sequence "
            "that always trails sr_cli prompts."
        ),
        custom=True,
    ),
)

SUPPORTED_NETMIKO_DEVICE_TYPES: frozenset[str] = frozenset(entry.name for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST)

# Console device types with no enable/privileged mode. Netmiko's
# enable() raises on them (no 'secret' argument, wrong prompt
# semantics), so the device runners must pass enable=False for these.
NETMIKO_NO_ENABLE_DEVICE_TYPES: frozenset[str] = frozenset(
    {
        "gns3_junos_telnet",  # Junos CLI: '>' operational prompt, no enable concept
        "gns3_srl_telnet",  # SR Linux sr_cli: no enable concept
    }
)


def is_supported_netmiko_device_type(device_type: str | None) -> bool:
    """
    Return True if the device type is allowlisted for GNS3 console paths.
    """

    return bool(device_type) and device_type in SUPPORTED_NETMIKO_DEVICE_TYPES


def supported_netmiko_device_types_help() -> str:
    """
    Comma-separated list of supported device types, for error messages.
    """

    return ", ".join(entry.name for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST)


def unsupported_netmiko_device_type_error(device_type: str | None, device_name: str | None = None) -> str:
    """
    Return the error message when the device type is not allowlisted, or an
    empty string when it is supported.

    The empty string and None are accepted values (they mean "no device
    type configured") and return an empty message.
    """

    if not device_type or device_type in SUPPORTED_NETMIKO_DEVICE_TYPES:
        return ""

    prefix = f"Device '{device_name}': " if device_name else ""
    return (
        f"{prefix}Netmiko device type '{device_type}' is not supported for GNS3 console automation. "
        f"The device command runners connect to the node console endpoint, which is a Telnet serial "
        f"console; SSH-only Netmiko device types cannot connect to it. "
        f"Supported device types: {supported_netmiko_device_types_help()}. "
        f"See GET /v3/netmiko/device_types for the full list with notes."
    )
