"""API route for the platforms configuration management supports."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from gns3server.schemas.configurations import CONFIG_PLATFORMS, DOCKER_FILE_DEVICE_TYPES
from gns3server.services.configurations.console.platforms import get_platform

from .dependencies.authentication import get_current_active_user

# What users see; the names are what templates, nodes and saved configurations store.
TITLES = {
    "arista_eos": "Arista EOS",
    "cisco_asa": "Cisco ASA",
    "cisco_ios": "Cisco IOS / IOS XE",
    "cisco_nxos": "Cisco NX-OS",
    "cisco_viptela": "Cisco Viptela (SD-WAN)",
    "cisco_xr": "Cisco IOS XR",
    "frr": "FRRouting (Docker)",
    "juniper_junos": "Juniper Junos",
    "linux_interfaces": "Linux network file (Docker)",
    "mikrotik_routeros": "MikroTik RouterOS",
    "paloalto_panos": "Palo Alto PAN-OS",
}

router = APIRouter(dependencies=[Depends(get_current_active_user)])


class ConfigurationPlatform(BaseModel):
    name: str
    title: str
    node_types: list[str]
    restorable: bool


@router.get("/platforms", response_model=list[ConfigurationPlatform])
async def get_configuration_platforms():
    """Values of the ``config_platform`` field. ``restorable`` is False when only boot media can restore it."""
    return [
        {
            "name": name,
            "title": TITLES[name],
            "node_types": [node_type for node_type, names in CONFIG_PLATFORMS.items() if name in names],
            "restorable": name in DOCKER_FILE_DEVICE_TYPES or get_platform(name).restorable,
        }
        for name in sorted(set().union(*CONFIG_PLATFORMS.values()), key=TITLES.get)
    ]
