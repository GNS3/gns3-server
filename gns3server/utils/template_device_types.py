"""Device types that can be stored on templates for export or console automation."""

from gns3server.agent.gns3_copilot.utils.netmiko_device_types import SUPPORTED_NETMIKO_DEVICE_TYPES
from gns3server.schemas.configurations import CONSOLE_DEVICE_TYPES, normalize_device_type


def unsupported_template_device_type_error(device_type: str | None) -> str:
    if not device_type or device_type in SUPPORTED_NETMIKO_DEVICE_TYPES:
        return ""
    if normalize_device_type(device_type) in CONSOLE_DEVICE_TYPES:
        return ""
    supported = ", ".join(sorted(SUPPORTED_NETMIKO_DEVICE_TYPES | CONSOLE_DEVICE_TYPES))
    return (
        f"Device type '{device_type}' is unsupported for configuration export and GNS3 console automation. "
        f"Supported device types: {supported}."
    )
