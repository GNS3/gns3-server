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

Public module for getting device port information from GNS3 topology

⚠️ WARNING: This module is shared with the MCP (Model Context Protocol) service.
get_device_ports_from_topology() is called by MCP device config handlers.
The jwt_token/url parameters were added for MCP compatibility.
Modifications must be tested with BOTH gns3-copilot AND MCP.
"""

import logging
from typing import Any

from gns3server.agent.gns3_copilot.utils.netmiko_device_types import (
    supported_netmiko_device_types_help,
    unsupported_netmiko_device_type_error,
)

logger = logging.getLogger(__name__)


def get_device_ports_from_topology(
    device_names: list[str],
    project_id: str | None = None,
    jwt_token: str | None = None,
    url: str | None = None,
) -> dict[str, dict[str, Any]]:
    """
    Get device connection information from GNS3 topology

    Args:
        device_names: List of device names to look up
        project_id: UUID of the specific GNS3 project to retrieve topology from
        jwt_token: JWT token for authentication (used by MCP handlers).
        url: GNS3 server URL (used by MCP handlers).

    Returns:
        Dictionary mapping device names to their connection data:
        {
            "device_name": {
                "port": console_port,
                "platform": "huawei",  # Extracted from tags
                "node_type": "vpcs",  # GNS3 node type from the topology
                "groups": ["network_devices"],  # For inheriting shared settings
                "connection_options": {
                    "netmiko": {
                        "extras": {"device_type": "huawei_telnet"}  # from the netmiko_device_type field
                    }
                }
            }
        }
        Devices that don't exist or missing console_port will not be included.
        Devices whose console_type is neither 'telnet' nor 'docker_exec' produce a per-device error:
        the device tools need a CLI serial console (the 'ssh' console type is
        a client-side presentation, not an SSH endpoint).
        Nodes whose console is bound on a remote compute also carry a
        host-level "hostname" (copied from the topology's console_host) so
        netmiko dials the compute hosting the console port instead of the
        controller; for everything else the field is omitted and the shared
        group hostname (the controller host) applies.
    """
    # Log received parameters
    logger.info("Called with device_names=%s, project_id=%s", device_names, project_id)

    try:
        # Lazy import to avoid circular dependency
        from gns3server.agent.gns3_copilot.gns3_client import GNS3TopologyTool

        # Get topology information
        topo = GNS3TopologyTool()
        topology = topo._run(project_id=project_id, jwt_token=jwt_token, url=url)

        # Dynamically build hosts_data from topology
        hosts_data: dict[str, dict[str, Any]] = {}

        if not topology:
            logger.warning("Unable to get topology information")
            return hosts_data

        for device_name in device_names:
            # Check if device exists in topology
            if device_name not in topology.get("nodes", {}):
                logger.warning("Device '%s' not found in topology", device_name)
                continue

            node_info = topology["nodes"][device_name]
            if "console_port" not in node_info:
                logger.warning("Device '%s' missing console_port", device_name)
                continue

            # The device tools dial the console endpoint with Telnet semantics
            # and need a CLI serial console: only console_type 'telnet' or
            # 'docker_exec' is supported. GNS3's 'ssh' console type is a
            # client-side presentation over the same Telnet serial socket, not
            # an SSH endpoint; console types without a CLI (vnc, spice, http)
            # cannot be automated at all. A 'docker_exec' console (vendor NOS
            # Docker nodes) IS a real telnet endpoint on the wire: an
            # AsyncioTelnetServer bridges the docker exec pty, so Netmiko
            # dials it like any other telnet console.
            console_type = node_info.get("console_type")
            if console_type is not None and console_type not in ("telnet", "docker_exec"):
                error_msg = (
                    f"Device '{device_name}': the Netmiko device tools require console_type 'telnet' "
                    f"or 'docker_exec' (this node uses '{console_type}'). "
                    f"The GNS3 'ssh' console type is not a real SSH endpoint, and console types "
                    f"without a CLI (vnc, spice, http) cannot be automated."
                )
                logger.error(error_msg)
                hosts_data[device_name] = {"error": error_msg}
                continue

            # The Netmiko device type comes exclusively from the
            # netmiko_device_type field (node/template/appliance level).
            device_type = node_info.get("netmiko_device_type")
            platform = None
            tags = node_info.get("tags", [])

            for tag in tags:
                if tag.startswith("platform:"):
                    platform = tag.split(":", 1)[1].strip()

            # Return an error if no device type is configured
            # Using a default would cause command execution errors
            if device_type is None:
                error_msg = (
                    f"Device '{device_name}': no device type found. "
                    f"Set the template/node 'netmiko_device_type' field (e.g. 'cisco_ios_telnet'). "
                    f"Supported types: {supported_netmiko_device_types_help()}."
                )
                logger.error(error_msg)
                hosts_data[device_name] = {"error": error_msg}
                continue

            # Reject device types that cannot work over GNS3 console paths
            # (e.g. SSH-only types connecting to a Telnet serial console)
            # with a per-device error instead of an opaque Netmiko timeout.
            error_msg = unsupported_netmiko_device_type_error(device_type, device_name=device_name)
            if error_msg:
                logger.error(error_msg)
                hosts_data[device_name] = {"error": error_msg}
                continue

            logger.debug(
                "Device '%s': device_type=%s",
                device_name,
                device_type,
            )

            if platform is None:
                platform = "cisco_ios"
                logger.debug(
                    "Device '%s': platform not found in tags, using default: cisco_ios",
                    device_name,
                )
            else:
                logger.debug(
                    "Device '%s': extracted platform=%s from tags",
                    device_name,
                    platform,
                )

            # Add device to hosts_data with connection_options at host level
            # This is the Nornir best practice - each host has its own
            # connection configuration (device_type), while sharing common
            # settings (hostname, timeout) via group inheritance.
            # node_type (the GNS3 node type, e.g. vpcs/iou/docker) lets callers
            # reject mismatched devices before opening a console connection;
            # DictInventory ignores keys it does not know, so carrying it here
            # is safe for entries fed straight into Nornir.
            host_entry = {
                "port": node_info["console_port"],
                "platform": platform,
                "node_type": node_info.get("type"),
                "groups": ["network_devices"],  # For inheriting hostname, timeout, etc.
                "connection_options": {"netmiko": {"extras": {"device_type": device_type}}},
            }

            # Per-node console hostname. Remote computes bind console ports
            # on their own host, not on the controller running this code, so
            # the group's controller-wide hostname cannot reach them. A
            # host-level hostname (which wins over the group in nornir) fixes
            # that; unset or wildcard values keep the group inheritance.
            console_host = node_info.get("console_host")
            if console_host and console_host not in ("0.0.0.0", "::"):
                host_entry["hostname"] = console_host

            # Per-node default credentials (seeded from the template appliance
            # metadata) override the group's empty fallback. Only inject when
            # set, so credential-less devices keep inheriting the group values.
            if node_info.get("default_username"):
                host_entry["username"] = node_info["default_username"]
            if node_info.get("default_password"):
                host_entry["password"] = node_info["default_password"]

            hosts_data[device_name] = host_entry

        logger.info("Returning %d device port mappings", len(hosts_data))

        return hosts_data

    except Exception as e:
        logger.error("Error getting device port information: %s", e)
        return {}
