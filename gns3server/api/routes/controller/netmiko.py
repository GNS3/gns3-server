#!/usr/bin/env python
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
API routes for Netmiko metadata.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status

from gns3server import schemas
from gns3server.agent.gns3_copilot.utils.netmiko_device_types import NETMIKO_DEVICE_TYPE_ALLOWLIST

from .dependencies.authentication import get_current_active_user

log = logging.getLogger(__name__)


router = APIRouter()

# Computed once per process: the list only changes if the installed
# Netmiko library changes, which requires a server restart anyway.
_device_types_cache: Optional[schemas.NetmikoDeviceTypeList] = None


def _load_netmiko_device_types() -> schemas.NetmikoDeviceTypeList:
    """
    Build the list of device types usable over GNS3 console paths, from the
    curated allowlist (see gns3server.agent.gns3_copilot.utils.netmiko_device_types).

    The raw Netmiko CLASS_MAPPER is not exposed: most of its platform types
    connect over SSH and can never work against the Telnet serial console
    that GNS3 device command runners target.

    Imports Netmiko and the GNS3-copilot custom drivers (which register
    additional 'gns3_*' device types into Netmiko's CLASS_MAPPER on import),
    then intersects the allowlist with the installed CLASS_MAPPER: entries
    dropped by a Netmiko upgrade disappear until the allowlist is updated.

    Raises:
        ImportError: If Netmiko is not installed (ai-features extra).
    """

    import importlib

    import netmiko

    # "from netmiko import ssh_dispatcher" is shadowed by a function of the same
    # name in netmiko's __init__, so import the module through importlib
    sd = importlib.import_module("netmiko.ssh_dispatcher")

    # Importing the package auto-registers all custom drivers (in case nothing
    # imported them yet); failures are logged by the package itself, do not
    # fail the whole endpoint.
    try:
        importlib.import_module("gns3server.agent.gns3_copilot.utils.custom_netmiko")
    except Exception as e:
        log.warning(f"Could not register GNS3-copilot custom Netmiko drivers: {e}")

    device_types = []
    for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST:
        if entry.name not in sd.CLASS_MAPPER:
            log.warning(
                f"Allowlisted Netmiko device type '{entry.name}' is not provided by the installed "
                f"Netmiko version; skipping it"
            )
            continue
        device_types.append(
            schemas.NetmikoDeviceType(
                name=entry.name, telnet="_telnet" in entry.name, custom=entry.custom, note=entry.note
            )
        )
    device_types.sort(key=lambda device_type: device_type.name)
    return schemas.NetmikoDeviceTypeList(netmiko_version=netmiko.__version__, device_types=device_types)


@router.get(
    "/device_types", response_model=schemas.NetmikoDeviceTypeList, dependencies=[Depends(get_current_active_user)]
)
def get_netmiko_device_types() -> schemas.NetmikoDeviceTypeList:
    """
    Return the Netmiko device types that are usable over GNS3 console paths.

    Required privilege: None (authenticated users only)
    """

    global _device_types_cache
    if _device_types_cache is None:
        try:
            _device_types_cache = _load_netmiko_device_types()
        except ImportError:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Netmiko is not available. Install AI dependencies with: pip install gns3-server[ai-features]",
            )
    return _device_types_cache
