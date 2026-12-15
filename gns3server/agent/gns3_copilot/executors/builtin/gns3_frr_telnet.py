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
Builtin executor module: FRR (FRRouting) vtysh telnet consoles.

Faithful port of the IOS-shaped execution semantics: enable, then send
the commands with netmiko's stock handling. FRR vtysh applies config
lines immediately as they are entered (no commit model), so unlike XR
there is no commit step; persistence stays the consumer's business
('write memory').

The console is the appliance shell with vtysh on top: the driver's
login anchor guarantees the session lands in vtysh (a shell-shaped
prompt is healed by re-entering vtysh), and its cleanup() leaves
config mode with 'end' instead of logging out — an 'exit' would quit
vtysh back to the shell and strand every later invocation.
"""

from gns3server.agent.gns3_copilot.executors import base

DEVICE_TYPES = ["gns3_frr_telnet"]
DESCRIPTION = "FRR (FRRouting): configuration and read-only commands over the vtysh telnet console."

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
