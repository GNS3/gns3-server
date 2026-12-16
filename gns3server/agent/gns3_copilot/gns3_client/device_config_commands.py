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
from typing import Any

from gns3server.agent.gns3_copilot.executors.common import (
    build_configs_map,
    expand_multiline_commands,
    filter_forbidden_from_entries,
    run_devices,
    validate_project_id,
    validate_tool_input,
)
from gns3server.agent.gns3_copilot.executors.registry import get_default_registry
from gns3server.agent.gns3_copilot.gns3_client import get_gns3_server_host
from gns3server.agent.gns3_copilot.utils import get_device_ports_from_topology
from gns3server.agent.gns3_copilot.utils.device_configs import (
    merge_duplicate_device_configs,
)

# config log
logger = logging.getLogger(__name__)


# Local Nornir configuration functions for network devices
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

        # Execute: dispatch every device to its executor module (one
        # invocation per device, serially) and assemble the per-device
        # result entries. There is deliberately no default executor: an
        # unregistered device type fails its own entry with a clean error
        # pointing contributors at the plugin directory.
        results = run_devices(
            registry=get_default_registry(),
            device_configs_list=device_configs_list,
            device_configs_map=device_configs_map,
            hosts_data=hosts_data,
            blocked_commands_map=blocked_commands_map,
            capability="execute_config",
            echo_field="config_commands",
            console_host_default=get_gns3_server_host(),
        )

        logger.info(
            "Multiple device configuration execution completed. Results: %s",
            json.dumps(results, indent=2, ensure_ascii=False),
        )

        return results

    def _validate_tool_input(
        self, tool_input: str | bytes | list[Any] | dict[str, Any]
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Validate device config command input (delegates to executors.common)."""
        return validate_tool_input(tool_input)

    def _validate_project_id(self, project_id: str) -> bool:
        """Validate project_id format (UUID)."""
        return validate_project_id(project_id)

    def _filter_forbidden_commands_from_device_configs(
        self, device_configs_list: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
        """Filter forbidden commands (delegates to executors.common)."""
        return filter_forbidden_from_entries(device_configs_list, commands_field="config_commands")

    def _expand_multiline_commands(self, device_configs_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Expand embedded-newline commands (delegates to executors.common)."""
        return expand_multiline_commands(device_configs_list, commands_field="config_commands")

    def _configs_map(self, device_config_list: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Map device names to their command lists (delegates to executors.common)."""
        return build_configs_map(device_config_list, commands_field="config_commands")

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
