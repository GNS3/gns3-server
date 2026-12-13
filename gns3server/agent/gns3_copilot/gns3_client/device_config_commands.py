# SPDX-License-Identifier: GPL-3.0-or-later
#
# GNS3-Copilot - AI-powered Network Lab Assistant for GNS3
#
# This file is part of GNS3-Copilot project.
#
# GNS3-Copilot is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.
#
# GNS3-Copilot is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
# or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License
# for more details.
#
# You should have received a copy of the GNU General Public License
# along with GNS3-Copilot. If not, see <https://www.gnu.org/licenses/>.
#
# Copyright (C) 2025 Yue Guobin (岳国宾)
# Author: Yue Guobin (岳国宾)
#
# Project Home: https://github.com/yueguobin/gns3-copilot
#
"""

This module provides a tool to execute configuration commands on multiple
 devices in a GNS3 topology using Nornir.

⚠️ WARNING: This module is shared with the MCP (Model Context Protocol) service.
DeviceConfigCommandRunner.run() is called by the MCP device_config_send handler
and by the copilot through the MCP tool bridge.
Modifications must be tested with BOTH gns3-copilot AND MCP.
"""

import json
import logging
import re
from typing import Any

from netmiko.exceptions import ReadTimeout
from nornir import InitNornir
from nornir.core import Nornir
from nornir.core.task import AggregatedResult, Result, Task
from nornir_netmiko.tasks import netmiko_commit, netmiko_send_config

from gns3server.agent.gns3_copilot.gns3_client import get_gns3_server_host

# Import custom Netmiko device types for GNS3 emulation
# This registers gns3_huawei_telnet_ce and other custom device types
# NOTE: Must be imported BEFORE any Nornir operations to ensure device types are registered
from gns3server.agent.gns3_copilot.utils import get_device_ports_from_topology
from gns3server.agent.gns3_copilot.utils.command_filter import (
    filter_forbidden_commands,
)
from gns3server.agent.gns3_copilot.utils.device_configs import (
    merge_duplicate_device_configs,
)

# Explicitly register custom device types to ensure they are available
# This is a safety measure in case the auto-registration on import doesn't work
try:
    from gns3server.agent.gns3_copilot.utils.custom_netmiko import huawei_ce
    from gns3server.agent.gns3_copilot.utils.custom_netmiko.ruijie_telnet import (
        register_custom_device_type as register_ruijie_device_type,
    )

    # Re-register to ensure device types are available
    huawei_ce.register_custom_device_type()
    register_ruijie_device_type()

    # CRITICAL: Update netmiko.ssh_dispatcher platforms lists
    # The platforms variable is calculated at module import time in ssh_dispatcher
    # We need to update it after registering custom device types.
    # NOTE: netmiko.ssh_dispatcher is aliased to ConnectHandler function,
    # so we use importlib to get the actual module
    import importlib

    sd: Any = importlib.import_module("netmiko.ssh_dispatcher")

    # Recalculate platforms lists to include custom device types
    sd.platforms = list(sd.CLASS_MAPPER.keys())
    sd.platforms.sort()

    sd.platforms_base = list(sd.CLASS_MAPPER_BASE.keys())
    sd.platforms_base.sort()

    sd.telnet_platforms = [x for x in sd.platforms if "telnet" in x]

    # Update platform strings used in error messages
    sd.platforms_str = "\n" + "\n".join(sd.platforms_base)
    sd.telnet_platforms_str = "\n" + "\n".join(sd.telnet_platforms)
except Exception:
    # Fail silently - the import-time registration should have worked
    pass

# config log
logger = logging.getLogger(__name__)

# Suppress nornir INFO logs in console (reduce verbosity)
# The logging={"enabled": False} in InitNornir only disables plugin
# internal logs, but nornir.core still logs task execution at INFO level.
# Set to WARNING to suppress these.
logging.getLogger("nornir.core").setLevel(logging.WARNING)
logging.getLogger("nornir").setLevel(logging.WARNING)


# Local Nornir configuration functions for network devices
def _get_nornir_defaults() -> dict[str, Any]:
    """Get Nornir default configuration."""
    return {"data": {"location": "gns3"}}


class DeviceConfigCommandRunner:
    """
    Executes configuration commands on multiple devices in a GNS3 topology
    using Nornir (one session per device, devices in parallel).

    Shared implementation behind the MCP ``device_config_send`` tool; the
    copilot reaches it through the MCP tool bridge. Not a LangChain tool —
    the tool name/description contract lives in the MCP registration
    (agent/mcp/__init__.py).

    IMPORTANT SAFETY NOTE:
    This runner is intended for configuration changes only. Use extreme
    caution when executing configuration commands. Forbidden commands
    (reload/erase/format/...) are filtered by
    ``utils.command_filter.filter_forbidden_commands``.
    """

    def run(
        self,
        params: dict[str, Any] | str,
        gns3_ctx: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Executes configuration commands on multiple devices in GNS3 topology.

        Args:
            params: ``{"project_id", "device_configs", "template"?}``.
                A JSON string is accepted for backward compatibility.
                ``template`` is an optional Jinja2 template rendered with
                each device's ``vars`` into ``config_commands``.
            gns3_ctx: handler context with ``jwt_token`` / ``server_url``.

        Returns:
            List[Dict[str, Any]]: A list of dicts containing device names and
             configuration results.
        """
        jwt_token = (gns3_ctx or {}).get("jwt_token")
        url = (gns3_ctx or {}).get("server_url")

        # Optional Jinja2 template: render per-device vars into config_commands
        if isinstance(params, dict) and params.get("template"):
            from gns3server.agent.gns3_copilot.utils.device_configs import render_device_template

            rendered = render_device_template(
                params["template"], params.get("device_configs", []), commands_field="config_commands"
            )
            if len(rendered) == 1 and "error" in rendered[0]:
                return rendered
            params = {**params, "device_configs": rendered}

        tool_input = params
        # Log received input
        logger.debug("Received input: %s", tool_input)

        # Validate input
        device_configs_list, project_id = self._validate_tool_input(tool_input)
        if len(device_configs_list) > 0 and "error" in device_configs_list[0]:
            return device_configs_list

        # Merge same-device entries before anything keys by device_name
        try:
            device_configs_list = merge_duplicate_device_configs(device_configs_list, commands_field="config_commands")
        except ValueError as e:
            logger.error("Invalid device_configs input: %s", e)
            return [{"status": "failed", "error": str(e)}]

        # Filter forbidden commands and store blocked commands info
        device_configs_list, blocked_commands_map = self._filter_forbidden_commands_from_device_configs(
            device_configs_list
        )

        # Expand multiline commands (e.g., banner commands with embedded newlines)
        # This converts commands like "banner motd #\nline1\nline2\n#" into
        # separate commands: ["banner motd #", "line1", "line2", "#"]
        device_configs_list = self._expand_multiline_commands(device_configs_list)

        # Create a mapping of device names to their configuration commands
        device_configs_map = self._configs_map(device_configs_list)

        # Prepare device hosts data
        try:
            hosts_data = self._prepare_device_hosts_data(device_configs_list, project_id, jwt_token=jwt_token, url=url)
        except ValueError as e:
            logger.error("Failed to prepare device hosts data: %s", e)
            return [{"status": "failed", "error": str(e)}]

        # Devices with preparation errors (e.g., missing netmiko_device_type)
        # fail their OWN entry; the rest of the batch still runs — the tool
        # contract is one result entry per device, not a whole-batch abort
        # (a single unconfigured FRR node used to swallow the results of
        # every healthy device in the same batch). Error hosts are excluded
        # from the Nornir run: they carry no connection_options, and
        # inventory construction reads device_type from every host.
        healthy_hosts_data = {name: data for name, data in hosts_data.items() if "error" not in data}
        error_devices = {name: data for name, data in hosts_data.items() if "error" in data}
        if error_devices:
            logger.error("Devices with configuration errors: %s", list(error_devices.keys()))
            if not healthy_hosts_data:
                return [
                    {"device_name": name, "status": "failed", "error": data["error"]}
                    for name, data in error_devices.items()
                ]

        # Initialize Nornir
        try:
            dynamic_nr = self._initialize_nornir(healthy_hosts_data)
        except ValueError as e:
            logger.error("Failed to initialize Nornir: %s", e)
            return [{"status": "failed", "error": str(e)}]

        results = []

        # Execute all devices concurrently in a single run
        try:
            task_result = dynamic_nr.run(
                task=self._run_all_device_configs_with_single_retry,
                device_configs_map=device_configs_map,
            )

            # Process results for all devices
            results = self._process_task_results(
                device_configs_list,
                hosts_data,
                task_result,
                blocked_commands_map,
            )

        except Exception as e:
            # Overall execution failed
            logger.error("Error executing configurations on all devices: %s", e)
            return [{"status": "failed", "error": f"Execution error: {e!s}"}]

        logger.info(
            "Multiple device configuration execution completed. Results: %s",
            json.dumps(results, indent=2, ensure_ascii=False),
        )

        return results

    def _send_config_for_device(self, task: Task, config_commands: list[str], device_type: str) -> str:
        """
        Push configuration commands for one device and return the output.

        Commit-required consoles need the explicit commit flow: pushed
        lines only land in a candidate — cisco_xr_telnet (XR candidate),
        gns3_junos_telnet (Junos [edit]) and gns3_nokia_srl_telnet (SR
        Linux private candidate). The session is kept in config mode
        (exit_config_mode=False — stock exit paths would discard the
        pending changes or refuse to exit), and nornir_netmiko's native
        netmiko_commit task applies the config: it dispatches to each
        driver's own commit() — the XR vendor commit (waits for the real
        prompt, handles Confirm/other-session/errors), the Junos driver's
        echo-race-proof timing commit, SR Linux's 'commit stay' — and
        exits config mode back to the exec prompt afterwards.
        read_timeout is wide: commit is slow over console paths.

        Enable handling needs no gating here: drivers without enable mode
        neutralize it via netmiko's NoEnable mixin (Junos, XR, Huawei,
        SR Linux through its native driver), so the enable=True
        defaults are harmless on every console type.
        """
        if device_type in ("cisco_xr_telnet", "gns3_junos_telnet", "gns3_nokia_srl_telnet"):
            _result = task.run(
                task=netmiko_send_config,
                config_commands=config_commands,
                exit_config_mode=False,
            )
            # No kwargs: every driver's commit() already defaults to a
            # wide read_timeout (120 s on XR and Junos), and NokiaSrlSSH
            # commit() takes no arguments at all (measured: passing
            # read_timeout raised TypeError on SR Linux).
            commit_result = task.run(task=netmiko_commit)
            return f"{_result.result}{commit_result.result}"

        _result = task.run(task=netmiko_send_config, config_commands=config_commands)
        return _result.result

    def _run_all_device_configs_with_single_retry(self, task: Task, device_configs_map: dict[str, list[str]]) -> Result:
        """Execute configuration commands with single retry mechanism."""
        device_name = task.host.name
        config_commands = device_configs_map.get(device_name, [])

        if not config_commands:
            return Result(host=task.host, result="No configuration commands to execute")

        # cisco_xr_telnet needs the explicit commit flow below. Attribute
        # access is deliberate: after inventory construction the
        # connection options live on the Host as ConnectionOptions
        # objects (no dict .get() chain), and extras may be None.
        netmiko_opts = task.host.connection_options.get("netmiko")
        device_type = netmiko_opts.extras.get("device_type", "") if netmiko_opts and netmiko_opts.extras else ""

        try:
            output = self._send_config_for_device(task, config_commands, device_type=device_type)
            return Result(host=task.host, result=output)

        except ReadTimeout as e:
            # Log ReadTimeout exception with full details
            logger.error(
                "ReadTimeout occurred for device %s: %s",
                device_name,
                str(e),
            )
            return Result(
                host=task.host,
                result=f"Configuration failed (ReadTimeout): {e!s}",
                failed=True,
            )

        except Exception as e:
            # Handle Cisco IOSv L2 where '#' prompt char may be delayed,
            # causing Netmiko failures. Implements retry logic.
            if "netmiko_send_config (failed)" in str(e):
                output = self._send_config_for_device(task, config_commands, device_type=device_type)
                return Result(host=task.host, result=output)

            # Log any other exceptions with full details
            logger.error(
                "Configuration failed for device %s: %s (Exception type: %s)",
                device_name,
                str(e),
                type(e).__name__,
            )
            return Result(
                host=task.host,
                result=f"Configuration failed (Unhandled Exception): {e!s}",
                failed=True,
            )

    def _validate_tool_input(
        self, tool_input: str | bytes | list[Any] | dict[str, Any]
    ) -> tuple[list[dict[str, Any]], str | None]:
        """
        Validate device config command input, handling new and legacy formats.
        Supports new format with project_id and device_configs.

        Args:
            tool_input: Input from the LangChain/LangGraph tool call.

        Returns:
            Tuple of (device_configs_list, project_id) or (error_list, None)
        """

        parsed_input = None

        # Compatibility Check and Parsing ---
        # Check if the input is a string (or bytes) which needs to be parsed.
        if isinstance(tool_input, (str, bytes, bytearray)):
            # Handle models (like DeepSeek) that return a raw JSON string.
            try:
                parsed_input = json.loads(tool_input)
                logger.debug("Successfully parsed tool input from JSON string.")
            except json.JSONDecodeError as e:
                logger.error("Invalid JSON string received as tool input: %s", e)
                return (
                    [{"status": "failed", "error": f"Invalid JSON string input from model: {e}"}],
                    None,
                )
        else:
            # Handle standard models (like GPT/OpenAI) where the framework
            # has already parsed the JSON into a Python object (dict or list).
            parsed_input = tool_input
            logger.info(
                "Using tool input directly as type: %s",
                type(parsed_input).__name__,
            )

        # Handle new format: {"project_id": "...", "device_configs": [...]}
        if isinstance(parsed_input, dict):
            project_id = parsed_input.get("project_id")
            device_configs = parsed_input.get("device_configs")

            # Validate project_id
            if not project_id:
                error_msg = "Missing required 'project_id' field in input"
                logger.error(error_msg)
                return ([{"status": "failed", "error": error_msg}], None)

            if not self._validate_project_id(project_id):
                error_msg = f"Invalid project_id format: {project_id}. Expected UUID format."
                logger.error(error_msg)
                return ([{"status": "failed", "error": error_msg}], None)

            # Validate device_configs
            if not isinstance(device_configs, list):
                error_msg = "'device_configs' must be an array"
                logger.error(error_msg)
                return ([{"status": "failed", "error": error_msg}], None)

            if not device_configs:
                logger.warning("Device configs list is empty.")
                return [], project_id

            return device_configs, project_id

        # Handle legacy format: [...]
        elif isinstance(parsed_input, list):
            logger.warning("Using legacy format without project_id. Please use new format with project_id.")
            return parsed_input, None

        else:
            error_msg = (
                "Tool input must be a JSON object with 'project_id' and "
                f"'device_configs' fields, or a legacy JSON array, but got "
                f"{type(parsed_input).__name__}"
            )
            logger.error(error_msg)
            return ([{"status": "failed", "error": error_msg}], None)

    def _validate_project_id(self, project_id: str) -> bool:
        """
        Validate project_id format (UUID).

        Args:
            project_id: The project ID to validate

        Returns:
            True if valid UUID format, False otherwise
        """
        uuid_pattern = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
        return bool(re.match(uuid_pattern, project_id, re.IGNORECASE))

    def _filter_forbidden_commands_from_device_configs(
        self, device_configs_list: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
        """
        Filter out forbidden commands from device configurations.

        Args:
            device_configs_list: List of device configs with config_commands.

        Returns:
            Tuple of (filtered_configs, blocked_map):
            - filtered_configs: Device configs with forbidden removed.
            - blocked_map: Dict mapping device names to blocked info.
        """
        filtered_list = []
        blocked_commands_map: dict[str, dict[str, str]] = {}

        for device_config in device_configs_list:
            device_name = device_config["device_name"]
            commands = device_config["config_commands"]

            # Filter commands
            allowed_commands, blocked_info = filter_forbidden_commands(commands)

            # Update device config with allowed commands only
            filtered_config = device_config.copy()
            filtered_config["config_commands"] = allowed_commands
            filtered_list.append(filtered_config)

            # Store blocked commands info if any
            if blocked_info:
                blocked_commands_map[device_name] = blocked_info
                logger.info(
                    "Device %s: %d command(s) blocked: %s",
                    device_name,
                    len(blocked_info),
                    list(blocked_info.keys()),
                )

        return filtered_list, blocked_commands_map

    def _expand_multiline_commands(self, device_configs_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Expand commands that contain embedded newline characters.

        Some commands (like banner) are passed as single strings with embedded
        newlines. This method splits them into separate commands for proper
        execution by netmiko_send_config.

        Note: netmiko_send_config automatically handles entering config mode,
        so any config mode entry commands (configure terminal, system-view, etc.)
        are left as-is and will be safely ignored by the device.

        Example:
            Input:  ["banner motd #\nline1\nline2\n#", "exit"]
            Output: ["banner motd #", "line1", "line2", "#", "exit"]

        Args:
            device_configs_list: List of device configs with config_commands.

        Returns:
            List of device configs with multiline commands expanded.
        """
        expanded_list = []

        for device_config in device_configs_list:
            device_name = device_config["device_name"]
            config_commands = device_config["config_commands"]

            expanded_commands = []
            for cmd in config_commands:
                # Check if command contains embedded newlines
                if "\n" in cmd:
                    # Split by newline and expand
                    lines = cmd.split("\n")
                    # Filter out empty lines but keep all content lines
                    expanded_commands.extend([line for line in lines if line.strip()])
                    logger.info(
                        "Device %s: Expanded multiline command (%d lines)",
                        device_name,
                        len(lines),
                    )
                else:
                    # Keep single-line commands as-is
                    expanded_commands.append(cmd)

            # Create updated device config
            expanded_config = device_config.copy()
            expanded_config["config_commands"] = expanded_commands
            expanded_list.append(expanded_config)

        return expanded_list

    def _configs_map(self, device_config_list: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Create a mapping of device names to their configuration commands."""
        device_configs_map = {}
        for device_config in device_config_list:
            device_name = device_config["device_name"]
            config_commands = device_config["config_commands"]
            device_configs_map[device_name] = config_commands

        return device_configs_map

    def _prepare_device_hosts_data(
        self,
        device_config_list: list[dict[str, Any]],
        project_id: str | None = None,
        jwt_token: str | None = None,
        url: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Prepare device hosts data from topology information."""
        # Extract device names list
        device_names = [device_config["device_name"] for device_config in device_config_list]

        # Get device port information with project_id
        hosts_data = get_device_ports_from_topology(device_names, project_id, jwt_token=jwt_token, url=url)

        if not hosts_data:
            error_msg = (
                "Failed to get device info from topology or no valid devices. "
                f"Project ID: {project_id}, Devices: {device_names}"
            )
            raise ValueError(error_msg)

        # Check for missing devices
        missing_devices = set(device_names) - set(hosts_data.keys())
        if missing_devices:
            logger.warning(
                "Some devices not found in topology (Project ID: %s): %s",
                project_id or "default",
                missing_devices,
            )

        return hosts_data

    def _initialize_nornir(self, hosts_data: dict[str, dict[str, Any]]) -> Nornir:
        """
        Initialize Nornir with the provided hosts data.

        Each host now has its own connection_options (device_type), so we only
        need a single generic group for shared configuration (hostname, timeout, etc.).
        This is the Nornir best practice for multi-vendor environments.
        """
        try:
            defaults = _get_nornir_defaults()
            gns3_host = get_gns3_server_host()

            # Create a single generic group for shared configuration
            # Individual device types are handled at host level via connection_options
            groups_data = {
                "network_devices": {
                    "hostname": gns3_host,
                    "timeout": 120,
                    "username": "",
                    "password": "",
                }
            }

            # Log device types being configured
            device_types = [
                host["connection_options"]["netmiko"]["extras"]["device_type"] for host in hosts_data.values()
            ]
            logger.info(
                "Initializing Nornir: host=%s, device_types=%s, hosts=%d",
                gns3_host,
                list(set(device_types)),
                len(hosts_data),
            )

            return InitNornir(
                inventory={
                    "plugin": "DictInventory",
                    "options": {
                        "hosts": hosts_data,
                        "groups": groups_data,
                        "defaults": defaults,
                    },
                },
                runner={
                    "plugin": "threaded",
                    "options": {"num_workers": 10},
                },
                logging={"enabled": False},
            )
        except Exception as e:
            logger.error("Failed to initialize Nornir: %s", e)
            raise ValueError(f"Failed to initialize Nornir: {e}") from e

    def _process_task_results(
        self,
        device_configs_list: list[dict[str, Any]],
        hosts_data: dict[str, dict[str, Any]],
        task_result: AggregatedResult,
        blocked_commands_map: dict[str, dict[str, str]],
    ) -> list[dict[str, Any]]:
        """Process the task results and format them for return."""
        results = []

        for device_config in device_configs_list:
            device_name = device_config["device_name"]
            config_commands = device_config["config_commands"]
            blocked_commands_info = blocked_commands_map.get(device_name, {})

            # Preparation errors (e.g., missing netmiko_device_type): this
            # device never ran — the rest of the batch did. Emit its own
            # failed entry with the real error.
            host_data = hosts_data.get(device_name)
            if isinstance(host_data, dict) and "error" in host_data:
                device_result = {
                    "device_name": device_name,
                    "status": "failed",
                    "error": host_data["error"],
                }
                if blocked_commands_info:
                    device_result["blocked_commands"] = list(blocked_commands_info.keys())
                    device_result["blocked_info"] = blocked_commands_info
                results.append(device_result)
                continue

            # Check if device is in topology
            if device_name not in hosts_data:
                device_result = {
                    "device_name": device_name,
                    "status": "failed",
                    "error": (f"Device '{device_name}' not found in topology or missing console_port"),
                }
                # Add blocked commands info if any
                if blocked_commands_info:
                    device_result["blocked_commands"] = list(blocked_commands_info.keys())
                    device_result["blocked_info"] = blocked_commands_info
                results.append(device_result)
                continue

            # Check if device has execution results
            if device_name not in task_result:
                device_result = {
                    "device_name": device_name,
                    "status": "failed",
                    "error": (f"Device '{device_name}' not found in task results"),
                }
                # Add blocked commands info if any
                if blocked_commands_info:
                    device_result["blocked_commands"] = list(blocked_commands_info.keys())
                    device_result["blocked_info"] = blocked_commands_info
                results.append(device_result)
                continue

            # Process execution results
            multi_result = task_result[device_name]
            device_result = {"device_name": device_name}

            if multi_result[0].failed:
                # Execution failed
                device_result["status"] = "failed"
                device_result["error"] = f"Configuration execution failed: {multi_result[0].result}"
                device_result["output"] = multi_result[0].result
            else:
                # Execution successful
                device_result["status"] = "success"
                device_result["output"] = multi_result[0].result
                device_result["config_commands"] = config_commands

            # Add blocked commands info if any
            if blocked_commands_info:
                device_result["blocked_commands"] = list(blocked_commands_info.keys())
                device_result["blocked_info"] = blocked_commands_info
                # Update status if some commands were blocked but succeeded
                if device_result["status"] == "success":
                    device_result["status"] = "partial_success"

            results.append(device_result)

        return results


if __name__ == "__main__":
    # Example usage with new format
    # example tool_input with project_id
    input_paras = json.dumps(
        {
            "project_id": "<PROJECT_UUID>",
            "device_configs": [
                {
                    "device_name": "R-1",
                    "config_commands": [
                        "interface Loopback1110",
                        "ip address 201.201.201.201 255.255.255.255",
                        "description CONFIG_BY_TOOL",
                    ],
                },
                {
                    "device_name": "R-2",
                    "config_commands": [
                        "interface Loopback1110",
                        "ip address 202.202.202.202 255.255.255.255",
                        "description CONFIG_BY_TOOL",
                    ],
                },
                {
                    "device_name": "SW-2",
                    "config_commands": [
                        "interface Loopback1110",
                        "ip address 202.202.202.202 255.255.255.255",
                        "description CONFIG_BY_TOOL",
                    ],
                },
                {
                    "device_name": "SW-1",
                    "config_commands": [
                        "interface Loopback1110",
                        "ip address 202.202.202.202 255.255.255.255",
                        "description CONFIG_BY_TOOL",
                    ],
                },
            ],
        }
    )

    exe_config = DeviceConfigCommandRunner()

    failed_count = 0

    for _i in range(0, 5):
        exe_results = exe_config.run(params=input_paras)
        for result in exe_results:
            for result in exe_results:
                if result.get("status") == "failed":
                    failed_count += 1

    print(f"Failed Count: {failed_count}")

    # print("Execution results:")
    # print(json.dumps(result, indent=2, ensure_ascii=False))
