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
This module provides a tool to execute commands on VPCS devices in a
GNS3 topology, over direct Netmiko console connections.

The vpcs_config_set tool stays deliberately OUTSIDE the executor-module
registry: VPCS is a single fixed device type with a dedicated tool, so
there is nothing to dispatch — this runner talks to netmiko directly.
The shared primitives (input validation, duplicate merging) still come
from the executors common layer.

⚠️ WARNING: This module is shared with the MCP (Model Context Protocol) service.
VpcsCommandRunner.run() is called by the MCP vpcs_config_set handler
and by the copilot through the MCP tool bridge.
Modifications must be tested with BOTH gns3-copilot AND MCP.
"""

import json
import logging
from typing import Any, Callable

from netmiko.exceptions import ReadTimeout

from gns3server.agent.gns3_copilot.executors import base
from gns3server.agent.gns3_copilot.executors.base import DeviceTarget
from gns3server.agent.gns3_copilot.executors.common import (
    build_configs_map,
    validate_project_id,
    validate_tool_input,
)
from gns3server.agent.gns3_copilot.gns3_client import get_gns3_server_host
from gns3server.agent.gns3_copilot.utils import get_device_ports_from_topology
from gns3server.agent.gns3_copilot.utils.custom_netmiko.vpcs_telnet import (
    register_custom_device_type as register_vpcs_device_type,
)
from gns3server.agent.gns3_copilot.utils.device_configs import merge_duplicate_device_configs

logger = logging.getLogger(__name__)

# VPCS console automation needs the gns3_vpcs_telnet driver registered in
# netmiko's CLASS_MAPPER before ConnectHandler can dispatch to it.
try:
    register_vpcs_device_type()
except Exception as e:
    logger.error("Could not register the gns3_vpcs_telnet driver: %s", e)


class VpcsCommandRunner:
    """
    Runs commands on VPCS (Virtual PC Simulator) devices in a GNS3 topology.

    **VPCS-SPECIFIC RUNNER** - This runner ONLY works with VPCS virtual PC
    devices.

    Shared implementation behind the MCP ``vpcs_config_set`` tool; the
    copilot reaches it through the MCP tool bridge. Not a LangChain tool —
    the tool name/description contract lives in the MCP registration
    (agent/mcp/__init__.py).

    **Allowed VPCS Commands:**
    - IP configuration: ip <address>/<mask> <gateway>
    - View configuration: ip, show ip
    - Connectivity testing: ping <destination>
    - Display ARP: arp
    - Display version: version
    - Save/Load: save, load
    """

    def run(
        self,
        params: dict[str, Any] | str,
        gns3_ctx: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Execute commands on VPCS devices in GNS3 topology.

        Args:
            params: ``{"project_id", "device_configs"}``. A JSON string is
                accepted for backward compatibility.
            gns3_ctx: handler context with ``jwt_token`` / ``server_url``.

        Returns:
            List of dicts with device names and command outputs.
        """
        jwt_token = (gns3_ctx or {}).get("jwt_token")
        url = (gns3_ctx or {}).get("server_url")

        logger.debug("Received input: %s", params)

        # Validate input
        device_configs_list, project_id = self._validate_tool_input(params)
        if len(device_configs_list) > 0 and "error" in device_configs_list[0]:
            return device_configs_list

        # Merge same-device entries before anything keys by device_name
        try:
            device_configs_list = merge_duplicate_device_configs(device_configs_list, commands_field="commands")
        except ValueError as e:
            logger.error("Invalid device_configs input: %s", e)
            return [{"status": "failed", "error": str(e)}]

        # Create a mapping of device names to their commands
        device_configs_map = self._configs_map(device_configs_list)

        # Resolve per-device connection targets (with the VPCS node guard)
        targets = self._prepare_device_targets(device_configs_list, project_id, jwt_token=jwt_token, url=url)

        # Execute: one netmiko session per device, serially
        results = []
        for device_config in device_configs_list:
            device_name = device_config["device_name"]
            commands = device_configs_map.get(device_name, [])
            target = targets.get(device_name)

            if not isinstance(target, DeviceTarget):
                error = (
                    target["error"] if isinstance(target, dict) else (f"Device '{device_name}' not found in topology")
                )
                results.append(
                    {
                        "device_name": device_name,
                        "status": "failed",
                        "error": error,
                        "commands": commands,
                    }
                )
                continue

            entry = base.run(
                target, self._operation_for(target, commands), connect_kwargs=self._connect_kwargs(device_name)
            )

            device_result: dict[str, Any] = {
                "device_name": device_name,
                "status": entry["status"],
                "commands": commands,
            }
            if entry["status"] == "success":
                device_result["output"] = entry["result"]
            else:
                device_result["error"] = entry["error"]
            results.append(device_result)

        logger.debug(
            "VPCS command execution completed. Results: %s",
            json.dumps(results, indent=2, ensure_ascii=False),
        )

        return results

    def _operation_for(self, device: DeviceTarget, commands: list[str]) -> Callable[[Any], str]:
        """Bind one device invocation to its connection (loop-variable-safe)."""

        def _operation(conn: Any) -> str:
            return self._execute(conn, device.device_name, commands)

        return _operation

    def _execute(self, conn, device_name: str, commands: list[str]) -> str:
        """
        Send the command list over one VPCS console session.

        ReadTimeout fails immediately; any other transient error retries
        once on the same session (the semantics the nornir path had).
        """

        try:
            return conn.send_multiline(commands, read_timeout=30)
        except ReadTimeout as e:
            logger.error("ReadTimeout occurred for VPCS device %s: %s", device_name, e)
            raise
        except Exception as e:
            logger.warning("First attempt failed for VPCS device %s, retrying: %s", device_name, e)
            return conn.send_multiline(commands, read_timeout=30)

    @staticmethod
    def _connect_kwargs(device_name: str) -> dict[str, Any]:
        """
        Driver-specific session options. ``pcname`` wires the
        gns3_vpcs_telnet driver's prompt pattern to the node name: the
        template's startup script runs ``set pcname <name>``, so a node
        renamed away from PC<n> prompts "<name>>" and never matches the
        default pattern.
        """
        return {"pcname": device_name, "fast_cli": False, "global_delay_factor": 2.0}

    def _validate_tool_input(
        self, tool_input: str | bytes | list[Any] | dict[str, Any]
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Validate VPCS command input (delegates to executors.common)."""
        return validate_tool_input(tool_input)

    def _validate_project_id(self, project_id: str) -> bool:
        """Validate project_id format (UUID)."""
        return validate_project_id(project_id)

    def _configs_map(self, device_config_list: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Map device names to their commands (delegates to executors.common)."""
        return build_configs_map(device_config_list, commands_field="commands")

    def _prepare_device_targets(
        self,
        device_configs_list: list[dict[str, Any]],
        project_id: str | None,
        jwt_token: str | None = None,
        url: str | None = None,
    ) -> dict[str, Any]:
        """
        Resolve VPCS device entries into DeviceTargets (or {"error": ...}).

        Only VPCS nodes are accepted: VPCS syntax typed into another
        node's CLI is silently discarded (e.g. IOS answers "% Invalid
        input"), so mismatched devices are rejected before a console
        session is opened.
        """
        device_names = [config["device_name"] for config in device_configs_list]
        device_ports = get_device_ports_from_topology(device_names, project_id=project_id, jwt_token=jwt_token, url=url)

        targets: dict[str, Any] = {}
        for device_name in device_names:
            if device_name not in device_ports:
                logger.error("Device '%s' not found in topology", device_name)
                targets[device_name] = {"error": f"Device '{device_name}' not found in topology"}
                continue

            info = device_ports[device_name]
            node_type = info.get("node_type")
            if node_type != "vpcs":
                logger.error(
                    "Device '%s' is a %s node, not a VPCS node",
                    device_name,
                    node_type or "unknown-type",
                )
                targets[device_name] = {
                    "error": (
                        f"Device '{device_name}' is a {node_type or 'unknown-type'} node, "
                        "not a VPCS node; use device_config_send / device_show_run "
                        "for network devices"
                    )
                }
                continue

            # Remote computes bind console ports on their own host; carry the
            # per-node hostname from the topology, falling back to the
            # controller host for local computes.
            targets[device_name] = DeviceTarget(
                device_name=device_name,
                console_host=info.get("hostname") or get_gns3_server_host(),
                console_port=info["port"],
                device_type="gns3_vpcs_telnet",
            )

        return targets


if __name__ == "__main__":
    # Example usage

    command_groups = json.dumps(
        {
            "project_id": "<PROJECT_UUID>",
            "device_configs": [
                {
                    "device_name": "PC1",
                    "commands": [
                        "ip 10.10.0.12/24 10.10.0.254",
                        "ping 10.10.0.254",
                    ],
                },
                {
                    "device_name": "PC2",
                    "commands": ["ip 10.10.0.13/24 10.10.0.254"],
                },
            ],
        }
    )

    exe_cmd = VpcsCommandRunner()
    result = exe_cmd.run(params=command_groups)
    print("Execution results:")
    print(json.dumps(result, indent=2, ensure_ascii=False))
