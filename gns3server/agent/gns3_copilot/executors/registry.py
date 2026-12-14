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
Registry of executor modules — the single admission source for execution.

A device type is executable if and only if a registered module handles it.
There is deliberately no default/fallback executor: a dispatch miss is a
clean, per-device error pointing contributors at the plugin directory.

Loading is startup-scan only: builtin modules (this package's
``builtin/`` subpackage, same contract as community modules) are imported
and registered; the plugin directory scan joins in a later phase.
Fail-soft per module: a module that violates the contract or fails to
import is skipped with a warning, its types simply stay unregistered.
"""

import importlib
import logging
import pkgutil
import re
from types import ModuleType
from typing import Any

logger = logging.getLogger(__name__)

_NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")
_CAPABILITIES = ("execute_config", "execute_show")


class ExecutorNotFoundError(LookupError):
    """No module registered for the requested device type."""

    def __init__(self, device_type: str):
        super().__init__(
            f"no executor module registered for device type '{device_type}' (see the device_executors plugin directory)"
        )


class CapabilityNotSupportedError(LookupError):
    """The registered module does not provide the requested capability."""

    def __init__(self, device_type: str, capability: str):
        super().__init__(f"the executor module for '{device_type}' does not support '{capability}'")


def _class_mapper() -> dict:
    """
    The installed netmiko CLASS_MAPPER, with the gns3_* custom drivers
    registered (importing the package auto-registers them).
    """

    importlib.import_module("gns3server.agent.gns3_copilot.utils.custom_netmiko")
    sd = importlib.import_module("netmiko.ssh_dispatcher")
    return sd.CLASS_MAPPER


def installed_device_types() -> set[str]:
    """
    Device types the installed Netmiko can connect to over a telnet-style
    GNS3 console: every ``*_telnet`` CLASS_MAPPER key plus the gns3_*
    custom drivers (importing the package registers them). CAN-CONNECT —
    contrast with :meth:`ExecutorRegistry.supported_device_types`,
    which is CAN-EXECUTE.
    """

    return {t for t in _class_mapper() if t.endswith("_telnet") or t.startswith("gns3_")}


def validate_module(module: ModuleType) -> None:
    """
    Enforce the executor-module contract.

    Raises ValueError with the contract violation when the module is
    unusable; returns silently when it is well-formed.
    """

    device_types = getattr(module, "DEVICE_TYPES", None)
    if not device_types or not isinstance(device_types, (list, tuple)):
        raise ValueError("DEVICE_TYPES must be a non-empty list of device type names")
    description = getattr(module, "DESCRIPTION", None)
    if not description or not isinstance(description, str):
        raise ValueError("DESCRIPTION must be a non-empty string")
    capabilities = {cap for cap in _CAPABILITIES if hasattr(module, cap)}
    if not capabilities:
        raise ValueError("at least one of execute_config / execute_show must be defined")
    for cap in capabilities:
        if not callable(getattr(module, cap)):
            raise ValueError(f"{cap} must be callable")

    class_mapper = _class_mapper()
    for device_type in device_types:
        if not isinstance(device_type, str) or not _NAME_PATTERN.match(device_type):
            raise ValueError(f"invalid device type name: {device_type!r}")
        if device_type not in class_mapper:
            raise ValueError(f"device type '{device_type}' is not provided by the installed Netmiko")


class ExecutorRegistry:
    """device_type → executor module. First registration wins."""

    def __init__(self) -> None:
        self._modules: dict[str, ModuleType] = {}

    def register(self, module: ModuleType) -> None:
        """Validate and register a module; a re-registered type is ignored with a warning."""

        validate_module(module)
        for device_type in module.DEVICE_TYPES:
            if device_type in self._modules:
                logger.warning(
                    "device type '%s' is already handled by %s; ignoring registration from %s",
                    device_type,
                    self._modules[device_type].__name__,
                    module.__name__,
                )
                continue
            self._modules[device_type] = module
            logger.debug("Registered executor module %s for %s", module.__name__, device_type)

    def module_for(self, device_type: str) -> ModuleType:
        """Return the module handling the device type, raising ExecutorNotFoundError on a miss."""

        module = self._modules.get(device_type)
        if module is None:
            raise ExecutorNotFoundError(device_type)
        return module

    def executor_for(self, device_type: str, capability: str) -> Any:
        """Return the callable for (device type, capability), with clean errors on both misses."""

        module = self.module_for(device_type)
        fn = getattr(module, capability, None)
        if fn is None:
            raise CapabilityNotSupportedError(device_type, capability)
        return fn

    def supported_device_types(self) -> list[str]:
        """Sorted device types that have a module (CAN-EXECUTE)."""

        return sorted(self._modules)


_default_registry: ExecutorRegistry | None = None


def get_default_registry() -> ExecutorRegistry:
    """
    Process-wide registry. Startup-scan semantics: the builtin scan runs on
    first use; new modules are picked up by restarting the server.
    """

    global _default_registry
    if _default_registry is None:
        _default_registry = load_builtins()
    return _default_registry


def supported_device_types_help(registry: ExecutorRegistry | None = None) -> str:
    """Comma-separated list of module-backed device types, for error messages."""

    r = registry if registry is not None else get_default_registry()
    device_types = r.supported_device_types()
    return ", ".join(device_types) if device_types else "(no executor modules loaded)"


def load_builtins() -> ExecutorRegistry:
    """
    Scan the builtin subpackage and register every well-formed module.

    Fail-soft: a module that fails to import or violates the contract is
    skipped with a warning — its types simply stay unregistered.
    """

    registry = ExecutorRegistry()
    builtin_pkg = importlib.import_module("gns3server.agent.gns3_copilot.executors.builtin")
    for info in pkgutil.iter_modules(builtin_pkg.__path__):
        module_name = f"{builtin_pkg.__name__}.{info.name}"
        try:
            module = importlib.import_module(module_name)
            registry.register(module)
        except Exception as e:
            logger.warning("Skipping executor module %s: %s", module_name, e)
    return registry
