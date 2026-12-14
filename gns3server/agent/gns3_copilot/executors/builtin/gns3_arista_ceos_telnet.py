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
Builtin executor module: Arista cEOS / EOS telnet consoles.

Faithful port of the execution semantics the config/show runners had
for this device type (the default netmiko_send_config / netmiko_multiline
task paths): enable, then send the commands with netmiko's stock
handling.

EOS has no commit model — config lines apply immediately as they are
entered — so unlike XR there is no commit step and nothing to lose on
exit; persistence stays the consumer's business ('write memory').

The cEOS console is the shared docker_exec Cli: the gns3_arista_ceos_
telnet driver's cleanup() guarantees the session is back at the exec
prompt (config mode exited) before disconnecting without logging out,
so the module needs no leftover-config handling of its own.
"""

from gns3server.agent.gns3_copilot.executors import base

DEVICE_TYPES = ["gns3_arista_ceos_telnet"]
DESCRIPTION = "Arista cEOS / EOS: configuration and read-only commands over the telnet console."

_SHOW_READ_TIMEOUT = 60


def _config(conn, commands):
    conn.enable()
    return conn.send_config_set(config_commands=commands)


def _show(conn, commands):
    conn.enable()
    return conn.send_multiline(commands, read_timeout=_SHOW_READ_TIMEOUT)


def execute_config(device, commands):
    return base.run(device, lambda conn: _config(conn, commands))


def execute_show(device, commands):
    return base.run(device, lambda conn: _show(conn, commands))
