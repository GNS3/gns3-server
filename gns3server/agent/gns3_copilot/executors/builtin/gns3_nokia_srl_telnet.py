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
Builtin executor module: Nokia SR Linux telnet consoles.

Faithful port of the execution semantics the config/show runners had
for this device type (the old commit-tuple path). All SR Linux wisdom
lives in the gns3_nokia_srl_telnet driver layer, which this module
simply drives:

* candidate config with 'commit stay' — pushed lines are edits to a
  private candidate and only take effect at the commit; the driver's
  commit() adds drain reads so late-arriving commit output on the
  shared console still lands in the returned transcript,
* stale-candidate hygiene in the driver's config_mode() (a session
  that died mid-edit leaves the shared console in a candidate; the
  next entry discards it and starts fresh),
* transcript slices for output fidelity on the shared docker_exec
  console (netmiko's assembled windows drop bytes at seams),
* NoEnable — SR Linux has no enable mode, the module never calls it.

The module's own contribution is the runner's three-step flow and
returning the console to running mode after the commit, where the next
invocation expects to find it.
"""

from gns3server.agent.gns3_copilot.executors import base

DEVICE_TYPES = ["gns3_nokia_srl_telnet"]
DESCRIPTION = (
    "Nokia SR Linux: configuration and read-only commands over the telnet "
    "console. Config pushes edit a private candidate and are applied with "
    "an explicit 'commit stay'."
)

_SHOW_READ_TIMEOUT = 60


def _config(conn, commands):
    # exit_config_mode=False: the driver forces it anyway; the candidate
    # must survive until the commit. Output is the driver's transcript
    # slice of the push.
    out = conn.send_config_set(config_commands=commands, exit_config_mode=False)
    # 'commit stay' — applies the candidate and keeps the console in it.
    out += conn.commit()
    # Leave the candidate: committed changes are kept, the console goes
    # back to running mode for the next invocation.
    conn.exit_config_mode()
    return out


def _show(conn, commands):
    return conn.send_multiline(commands, read_timeout=_SHOW_READ_TIMEOUT)


def execute_config(device, commands):
    return base.run(device, lambda conn: _config(conn, commands))


def execute_show(device, commands):
    return base.run(device, lambda conn: _show(conn, commands))
