"""Device types that can be stored on templates for export or console automation."""

from gns3server.agent.gns3_copilot.executors.registry import get_default_registry, installed_device_types
from gns3server.schemas.configurations import CONSOLE_DEVICE_TYPES, normalize_device_type


def unsupported_template_device_type_error(device_type: str | None) -> str:
    """
    Admission for the template's netmiko_device_type field.

    A type is valid when an executor module backs it (CAN-EXECUTE), when
    the installed Netmiko provides it as a telnet-style console type —
    ``*_telnet`` or a gns3_* custom driver (CAN-CONNECT: the console can
    be driven; until a module exists, execution fails cleanly at the
    dispatch miss) — or when it belongs to the configuration-export
    console types.

    Deliberately dependency-tolerant: on deployments without Netmiko (the
    ai-features extra) the registry cannot load, so validation stays
    permissive — a device type without execution support fails cleanly
    at run time instead.
    """

    if not device_type:
        return ""
    if normalize_device_type(device_type) in CONSOLE_DEVICE_TYPES:
        return ""
    try:
        registry = get_default_registry()
        installed = installed_device_types()
    except ImportError:
        return ""
    if device_type in registry.supported_device_types() or device_type in installed:
        return ""
    supported = ", ".join(sorted(set(registry.supported_device_types()) | CONSOLE_DEVICE_TYPES))
    return (
        f"Device type '{device_type}' is unsupported for configuration export and GNS3 console automation. "
        f"Supported device types: {supported}; any '*_telnet' or 'gns3_*' device type provided by the "
        "installed Netmiko is also accepted."
    )
