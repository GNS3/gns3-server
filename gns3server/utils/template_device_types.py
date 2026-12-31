"""Netmiko device types that can be stored on templates for console automation."""

from gns3server.agent.gns3_copilot.executors.registry import get_default_registry, installed_device_types


def unsupported_template_device_type_error(device_type: str | None) -> str:
    """
    Admission for the template's netmiko_device_type field.

    A type is valid when an executor module backs it (CAN-EXECUTE) or when
    the installed Netmiko provides it as a telnet-style console type —
    ``*_telnet`` or a gns3_* custom driver (CAN-CONNECT: the console can
    be driven; until a module exists, execution fails cleanly at the
    dispatch miss). Configuration management has its own field and check,
    see ``config_platform_error``.

    Deliberately dependency-tolerant: on deployments without Netmiko (the
    ai-features extra) the registry cannot load, so validation stays
    permissive — a device type without execution support fails cleanly
    at run time instead.
    """

    if not device_type:
        return ""
    try:
        registry = get_default_registry()
        installed = installed_device_types()
    except ImportError:
        return ""
    if device_type in registry.supported_device_types() or device_type in installed:
        return ""
    supported = ", ".join(sorted(registry.supported_device_types()))
    return (
        f"Device type '{device_type}' is unsupported for GNS3 console automation. "
        f"Supported device types: {supported}; any '*_telnet' or 'gns3_*' device type provided by the "
        "installed Netmiko is also accepted."
    )
