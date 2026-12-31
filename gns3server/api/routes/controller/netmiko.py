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
from gns3server.agent.gns3_copilot.executors.registry import get_default_registry

from .dependencies.authentication import get_current_active_user

log = logging.getLogger(__name__)


router = APIRouter()

# Computed once per process: the list only changes if the installed
# Netmiko library changes, which requires a server restart anyway.
_device_types_cache: Optional[schemas.NetmikoDeviceTypeList] = None


def _load_netmiko_device_types() -> schemas.NetmikoDeviceTypeList:
    """
    Build the list of device types usable over GNS3 console paths, from the
    executor-module registry — the single admission source for execution:
    a device type is listed only when a module backs it.

    Imports Netmiko transitively (the builtin executor modules import the
    executors base, which pulls Netmiko in); raises ImportError when
    Netmiko is not installed (ai-features extra).
    """

    import netmiko

    registry = get_default_registry()
    device_types = []
    for name in registry.supported_device_types():
        module = registry.module_for(name)
        device_types.append(
            schemas.NetmikoDeviceType(
                name=name,
                telnet=name.endswith("_telnet"),
                custom=name.startswith("gns3_"),
                note=module.DESCRIPTION,
            )
        )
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
