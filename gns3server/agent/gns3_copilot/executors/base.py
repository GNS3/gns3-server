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
Base contract pieces shared by every executor module.

An executor module is one .py file declaring:

* ``DEVICE_TYPES``  — list of netmiko device types it executes for,
* ``DESCRIPTION``   — human-readable text (exposed by the Netmiko API),
* ``execute_config(device, commands)``  — optional, configuration pushes,
* ``execute_show(device, commands)``    — optional, read-only commands.

Both functions receive a :class:`DeviceTarget` (connection parameters for
ONE device invocation) plus the command list, and return the per-device
result entry (``{device_name, status, result | error}``). They connect
themselves — via :func:`connect` — and own their session parameters.
Modules must be stateless and re-entrant: one invocation per device,
self-contained, no shared connections or mutable state.
"""

import logging
from dataclasses import dataclass
from typing import Any, Callable

from netmiko import ConnectHandler
from netmiko.base_connection import BaseConnection
from netmiko.exceptions import ReadTimeout

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeviceTarget:
    """
    Connection parameters for one device invocation.

    Resolved by the common layer from the topology (console host/port),
    the node fields (credentials) and the template (device type).
    """

    device_name: str
    console_host: str
    console_port: int
    device_type: str
    username: str | None = None
    password: str | None = None


def connect(device: DeviceTarget, **extra: Any) -> BaseConnection:
    """
    Open the netmiko connection for one device invocation.

    Dispatches through netmiko's CLASS_MAPPER, so the L1 drivers
    (stock or gns3_* customs) provide the login/prompt semantics.
    ``extra`` carries driver-specific session options (e.g. the VPCS
    driver's pcname) — this is how modules own their session parameters.
    """

    return ConnectHandler(
        device_type=device.device_type,
        host=device.console_host,
        port=device.console_port,
        username=device.username,
        password=device.password,
        **extra,
    )


def _operation_with_single_retry(
    conn: BaseConnection,
    operation: Callable[[BaseConnection], Any],
) -> Any:
    """
    Run one operation, retrying it once on the same session when it raises.

    Carried over from the nornir runners, which retried every failed task
    once: Cisco IOSv L2 consoles may delay the '#' prompt character, which
    surfaces as a netmiko prompt-detection failure that a second attempt
    recovers transparently. ReadTimeout is exempt: it means the session is
    stuck, and retrying would double the wait before the failure report.
    """

    try:
        return operation(conn)
    except ReadTimeout:
        raise
    except Exception:
        return operation(conn)


def run(
    device: DeviceTarget,
    operation: Callable[[BaseConnection], Any],
    connect_kwargs: dict[str, Any] | None = None,
    retry_once: bool = True,
) -> dict[str, Any]:
    """
    Connect, run one operation, and shape the per-device result entry.

    The entry contract mirrors the MCP tools' error contract: failures are
    reported in-band (status "failed" + error message), never as escaping
    exceptions. The connection is always closed afterwards.

    ``connect_kwargs`` forwards driver-specific session options to the
    ConnectHandler call. ``retry_once`` re-runs a failed operation once on
    the same session (the nornir runners' universal retry); a module whose
    flow must fail without a second attempt passes False.
    """

    conn: BaseConnection | None = None
    try:
        conn = connect(device, **(connect_kwargs or {}))
        if retry_once:
            output = _operation_with_single_retry(conn, operation)
        else:
            output = operation(conn)
        return {"device_name": device.device_name, "status": "success", "result": output}
    except Exception as e:
        logger.error("Device %s: execution failed (%s): %s", device.device_name, type(e).__name__, e)
        return {"device_name": device.device_name, "status": "failed", "error": f"{e}"}
    finally:
        if conn is not None:
            try:
                conn.disconnect()
            except Exception as e:
                logger.warning("Device %s: disconnect raised: %s", device.device_name, e)
