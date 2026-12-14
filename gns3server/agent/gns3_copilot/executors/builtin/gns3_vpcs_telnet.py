#
# Copyright (C) 2026 GNS3 Technologies Inc.
# Author: Yue Guobin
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
# along with GNS3. If not, see <https://www.gnu.org/licenses/>.
#

"""
Builtin executor module: VPCS (Virtual PC Simulator) telnet consoles.

Faithful port of the standalone vpcs_config_set runner's execution
semantics (the tool itself was retired — VPCS devices are driven through
the same device_config_send / device_show_run tools as every other
device type, dispatched here by 'gns3_vpcs_telnet').

VPCS has one execution semantics for both capabilities: send the command
lines over the console and return the output (VPCS knows no config
mode).
"""

from typing import Any

from netmiko.exceptions import ReadTimeout

from gns3server.agent.gns3_copilot.executors import base

DEVICE_TYPES = ["gns3_vpcs_telnet"]
DESCRIPTION = "VPCS (Virtual PC Simulator): command execution over the telnet console."

_READ_TIMEOUT = 30


def _connect_kwargs(device_name: str) -> dict[str, Any]:
    """
    Driver-specific session options. ``pcname`` wires the
    gns3_vpcs_telnet driver's prompt pattern to the node name: the
    template's startup script runs ``set pcname <name>``, so a node
    renamed away from PC<n> prompts "<name>>" and never matches the
    default pattern.
    """
    return {"pcname": device_name, "fast_cli": False, "global_delay_factor": 2.0}


def _send(conn: Any, commands: list[str]) -> str:
    """
    Send the command list over one VPCS console session.

    ReadTimeout fails immediately; any other transient error retries
    once on the same session (the semantics the standalone runner had).
    """

    try:
        return conn.send_multiline(commands, read_timeout=_READ_TIMEOUT)
    except ReadTimeout:
        raise
    except Exception:
        return conn.send_multiline(commands, read_timeout=_READ_TIMEOUT)


def execute_config(device, commands):
    return base.run(device, lambda conn: _send(conn, commands), connect_kwargs=_connect_kwargs(device.device_name))


def execute_show(device, commands):
    return base.run(device, lambda conn: _send(conn, commands), connect_kwargs=_connect_kwargs(device.device_name))
