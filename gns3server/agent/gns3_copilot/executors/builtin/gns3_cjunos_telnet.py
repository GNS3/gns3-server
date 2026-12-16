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
Builtin executor module: Juniper Junos telnet consoles (cJunosEvolved
docker_exec).

Faithful port of the old commit-tuple path for this device type. The
SR Linux-style wisdom split applies here too: the gns3_cjunos_telnet
driver layer carries the GNS3 console specifics — the two-state
getty/bootstrap login, the config-mode escape in session_preparation
(shared console inherits [edit]), and the echo-race-proof timing
commit — and the module drives it with the runner's three-step flow:

* push into the candidate with exit_config_mode=False (a stock exit
  would trip the uncommitted-changes confirm),
* apply with commit() — the driver reads back timing-based until a
  terminal text (the 'commit complete' marker or the device's error
  text) and returns the transcript; the commit outcome is data in the
  output for the caller to judge, never a tool-level verdict,
* leave [edit] via 'exit configuration-mode' (auto-answers the
  uncommitted-changes confirm should one ever appear).

No enable mode (JuniperBase carries netmiko's NoEnable mixin). Every
read in the flow anchors on mode banners or generic prompt terminators
— none on the hostname — so a mid-batch 'set system host-name' cannot
reproduce the XR prompt-anchor false negative.
"""

from gns3server.agent.gns3_copilot.executors import base

DEVICE_TYPES = ["gns3_cjunos_telnet"]
DESCRIPTION = (
    "Juniper Junos (cJunosEvolved): configuration and read-only commands over "
    "the telnet console. Config pushes edit the candidate and are applied with "
    "an explicit commit."
)

_SHOW_READ_TIMEOUT = 60


def _config(conn, commands):
    # exit_config_mode=False: the candidate must survive until the commit.
    out = conn.send_config_set(config_commands=commands, exit_config_mode=False)
    # No kwargs: the driver's commit() defaults to the wide read_timeout
    # commits need over console paths and validates the commit marker.
    out += conn.commit()
    # Back to the operational prompt for the next invocation.
    conn.exit_config_mode()
    return out


def _show(conn, commands):
    return conn.send_multiline(commands, read_timeout=_SHOW_READ_TIMEOUT)


def execute_config(device, commands):
    return base.run(device, lambda conn: _config(conn, commands))


def execute_show(device, commands):
    return base.run(device, lambda conn: _show(conn, commands))
