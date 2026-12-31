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
Legible connection-death errors for the GNS3 console state machines.

A closed docker_exec console bridge keeps answering reads with EOF or
empty data, but the first write raises a raw OSError (BrokenPipeError /
ConnectionResetError). Left unguarded, the login state machines either
die with '[Errno 32]' saying nothing, or (worse) swallow the failure and
pretend the login succeeded. The guards here convert the definitive
death signals into a NetmikoTimeoutException naming the vendor and the
likely cause, so per-device entries say what actually happened.
"""

import logging
from typing import Any

from netmiko.exceptions import NetmikoTimeoutException

logger = logging.getLogger(__name__)


def _closed_message(vendor: str, device: str) -> str:
    return f"GNS3 {vendor} console closed during login: {device} (is the node running and fully booted?)"


def console_closed_error(vendor: str, device: str) -> NetmikoTimeoutException:
    """Build the console-closed exception for a vendor's login state machine."""

    return NetmikoTimeoutException(_closed_message(vendor, device))


def guarded_write(conn: Any, data: str, vendor: str, device: str) -> None:
    """
    ``conn.write_channel(data)`` with a legible failure when the console
    is gone. Use inside login state machines for every credential/poke
    write; raw OSErrors otherwise escape as bare errnos.
    """

    try:
        conn.write_channel(data)
    except OSError as e:
        raise console_closed_error(vendor, device) from e
