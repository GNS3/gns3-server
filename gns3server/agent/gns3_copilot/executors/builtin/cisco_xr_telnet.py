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
Builtin executor module: Cisco IOS XR / XRd telnet consoles.

Faithful port of the execution semantics the config/show runners had for
this device type — and XR is the first module where the runner's commit
flow is the whole point:

* IOS XR config is a candidate: pushed lines do not take effect until an
  explicit ``commit`` (uncommitted changes are lost on exit). The module
  pushes with ``exit_config_mode=False`` (the stock exit paths would
  discard the pending changes) and then applies the driver's
  ``commit()`` — it handles the Confirm prompt on large configs, the
  other-session race, and raises ValueError on the ``% Failed to``
  marker, which becomes this device's failed entry. After the commit the
  console goes back to the exec prompt, where the next invocation
  expects to find it.
* XR has no enable mode — the driver carries netmiko's NoEnable mixin
  and its ``enable()`` is a harmless no-op, so the module never calls it.
"""

from gns3server.agent.gns3_copilot.executors import base

DEVICE_TYPES = ["cisco_xr_telnet"]
DESCRIPTION = (
    "Cisco IOS XR / XRd: configuration and read-only commands over the telnet "
    "console. Config pushes land in the XR candidate and are applied with an "
    "explicit commit."
)

_SHOW_READ_TIMEOUT = 60


def _escape_leftover_config(conn) -> None:
    """
    docker_exec consoles are shared persistent sessions: a session that
    died mid-configuration (most realistically a failed commit) leaves
    the console sitting in XR config mode, and the driver's
    session_preparation does not escape it — the next invocation would
    silently run inside the dead session's candidate. Exit first;
    ``exit_config_mode`` answers 'no' to the Uncommitted-changes confirm,
    discarding the dead candidate.
    """

    if conn.check_config_mode():
        conn.exit_config_mode()


def _config(conn, commands):
    _escape_leftover_config(conn)
    out = conn.send_config_set(config_commands=commands, exit_config_mode=False)
    # Re-anchor netmiko's base_prompt before committing: a batch that renames
    # the host ('hostname <new>') changes the prompt mid-batch, and commit()'s
    # config_mode() re-entry path reads until base_prompt — still the name
    # captured at connect — which then never appears and times out as a
    # false-negative failure (config landed, status failed). set_base_prompt
    # re-captures the current prompt (the config suffix is stripped), so the
    # commit reads anchor on the new name.
    conn.set_base_prompt()
    # No kwargs: the driver's commit() already defaults to the wide
    # read_timeout commit needs over console paths.
    out += conn.commit()
    conn.exit_config_mode()
    return out


def _show(conn, commands):
    _escape_leftover_config(conn)
    return conn.send_multiline(commands, read_timeout=_SHOW_READ_TIMEOUT)


def execute_config(device, commands):
    return base.run(device, lambda conn: _config(conn, commands))


def execute_show(device, commands):
    return base.run(device, lambda conn: _show(conn, commands))
