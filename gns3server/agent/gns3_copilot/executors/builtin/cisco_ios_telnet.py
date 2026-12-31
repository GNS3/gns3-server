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
Builtin executor module: Cisco IOS / IOS L2 telnet consoles (IOL, IOSv).

Faithful port of the execution semantics the config/show runners had for
this device type (the netmiko_send_config / netmiko_multiline task paths):
enable, then send the commands with netmiko's stock handling.
"""

from gns3server.agent.gns3_copilot.executors import base

DEVICE_TYPES = ["cisco_ios_telnet"]
DESCRIPTION = (
    "Cisco IOS / IOS L2 (IOL, IOSv): configuration and read-only commands over "
    "the telnet console. Validated in GNS3 labs."
)


def _config(conn, commands):
    # netmiko_send_config task defaults: enable=True, then send_config_set.
    conn.enable()
    return conn.send_config_set(config_commands=commands)


def _show(conn, commands):
    # netmiko_multiline task usage in the show runner: enable=True,
    # read_timeout=60 passed through to send_multiline.
    conn.enable()
    return conn.send_multiline(commands, read_timeout=60)


def execute_config(device, commands):
    return base.run(device, lambda conn: _config(conn, commands))


def execute_show(device, commands):
    return base.run(device, lambda conn: _show(conn, commands))
