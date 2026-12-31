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
Shared, nornir-free primitives for the device command runners.

Extracted from the runner classes (device config / device show); the
runners delegate here so the executor-module refactor has a single
behavioural source. The `commands_field` parameter selects the entry key
holding the command list ("config_commands" for configuration pushes,
"commands" for show/diagnostic runs). `run_devices` dispatches serially
but executes concurrently: one module invocation per device, submitted
without waiting for the previous device, the aggregate result assembled
in dispatch order once all of them complete.
"""

import concurrent.futures
import json
import logging
import re
from typing import Any

from gns3server.agent.gns3_copilot.executors.base import DeviceTarget
from gns3server.agent.gns3_copilot.executors.registry import (
    CapabilityNotSupportedError,
    ExecutorNotFoundError,
    ExecutorRegistry,
)
from gns3server.agent.gns3_copilot.utils.command_filter import filter_forbidden_commands

logger = logging.getLogger(__name__)

_UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def validate_project_id(project_id: str) -> bool:
    """
    Return True if the project id is a valid UUID (any case).
    """

    return bool(_UUID_PATTERN.match(project_id))


def validate_tool_input(
    tool_input: str | bytes | list[Any] | dict[str, Any],
) -> tuple[list[dict[str, Any]], str | None]:
    """
    Validate runner tool input, handling new and legacy formats.

    Accepts the new format ``{"project_id": ..., "device_configs": [...]}``
    (as dict, or as a raw JSON string/bytes for models that return unparsed
    JSON), and the legacy bare-array format without a project id.

    Returns:
        Tuple of (device_configs_list, project_id) or (error_list, None)
    """

    # Check if the input is a string (or bytes) which needs to be parsed.
    if isinstance(tool_input, (str, bytes, bytearray)):
        # Handle models (like DeepSeek) that return a raw JSON string.
        try:
            parsed_input = json.loads(tool_input)
            logger.debug("Successfully parsed tool input from JSON string.")
        except json.JSONDecodeError as e:
            logger.error("Invalid JSON string received as tool input: %s", e)
            return ([{"status": "failed", "error": f"Invalid JSON string input from model: {e}"}], None)
    else:
        # Handle standard models (like GPT/OpenAI) where the framework
        # has already parsed the JSON into a Python object (dict or list).
        parsed_input = tool_input
        logger.info("Using tool input directly as type: %s", type(parsed_input).__name__)

    # Handle new format: {"project_id": "...", "device_configs": [...]}
    if isinstance(parsed_input, dict):
        project_id = parsed_input.get("project_id")
        device_configs = parsed_input.get("device_configs")

        # Validate project_id
        if not project_id:
            error_msg = "Missing required 'project_id' field in input"
            logger.error(error_msg)
            return ([{"status": "failed", "error": error_msg}], None)

        if not validate_project_id(project_id):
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
    if isinstance(parsed_input, list):
        logger.warning("Using legacy format without project_id. Please use new format with project_id.")
        return parsed_input, None

    error_msg = (
        "Tool input must be a JSON object with 'project_id' and "
        f"'device_configs' fields, or a legacy JSON array, but got {type(parsed_input).__name__}"
    )
    logger.error(error_msg)
    return ([{"status": "failed", "error": error_msg}], None)


def filter_forbidden_from_entries(
    device_configs_list: list[dict[str, Any]],
    commands_field: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """
    Filter out forbidden commands from the device entries.

    Args:
        device_configs_list: List of device entries carrying `commands_field`.
        commands_field: Entry key holding the command list.

    Returns:
        Tuple of (filtered_configs, blocked_map):
        - filtered_configs: Device entries with forbidden commands removed.
        - blocked_map: Dict mapping device names to blocked info.
    """

    filtered_list = []
    blocked_commands_map: dict[str, dict[str, str]] = {}

    for device_config in device_configs_list:
        device_name = device_config["device_name"]
        commands = device_config[commands_field]

        # Filter commands
        allowed_commands, blocked_info = filter_forbidden_commands(commands)

        # Update device entry with allowed commands only
        filtered_config = device_config.copy()
        filtered_config[commands_field] = allowed_commands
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


def expand_multiline_commands(
    device_configs_list: list[dict[str, Any]],
    commands_field: str,
) -> list[dict[str, Any]]:
    """
    Expand entries' commands that contain embedded newline characters.

    Some commands (like banner) are passed as single strings with embedded
    newlines. This splits them into separate commands for proper execution.

    Example:
        Input:  ["banner motd #\\nline1\\nline2\\n#", "exit"]
        Output: ["banner motd #", "line1", "line2", "#", "exit"]

    Args:
        device_configs_list: List of device entries carrying `commands_field`.
        commands_field: Entry key holding the command list.

    Returns:
        List of device entries with multiline commands expanded.
    """

    expanded_list = []

    for device_config in device_configs_list:
        device_name = device_config["device_name"]
        commands = device_config[commands_field]

        expanded_commands = []
        for cmd in commands:
            # Check if command contains embedded newlines
            if "\n" in cmd:
                # Split by newline and expand
                lines = cmd.split("\n")
                # Filter out empty lines but keep all content lines
                expanded_commands.extend([line for line in lines if line.strip()])
                logger.info("Device %s: Expanded multiline command (%d lines)", device_name, len(lines))
            else:
                # Keep single-line commands as-is
                expanded_commands.append(cmd)

        # Create updated device entry
        expanded_config = device_config.copy()
        expanded_config[commands_field] = expanded_commands
        expanded_list.append(expanded_config)

    return expanded_list


def build_configs_map(
    device_config_list: list[dict[str, Any]],
    commands_field: str,
) -> dict[str, list[str]]:
    """
    Map device names to their command lists.
    """

    return {entry["device_name"]: entry[commands_field] for entry in device_config_list}


def _failed_entry(device_name: str, blocked_info: dict[str, str], error: str) -> dict[str, Any]:
    """Build a per-device failed entry, carrying blocked-command info if any."""

    entry: dict[str, Any] = {"device_name": device_name, "status": "failed", "error": error}
    if blocked_info:
        entry["blocked_commands"] = list(blocked_info.keys())
        entry["blocked_info"] = blocked_info
    return entry


# A device whose commands all resolved away (filtered out, or none given)
# is a no-op: the old runners short-circuited here WITHOUT opening a
# console session — an empty candidate must not reach a commit-model
# device just to be committed empty.
_NO_COMMANDS_OUTPUT = {
    "execute_config": "No configuration commands to execute",
    "execute_show": "No diagnostic commands to execute",
}


def _assemble_device_entry(
    device_name: str,
    blocked_info: dict[str, str],
    echo_field: str,
    commands: list[str],
    module_entry: dict[str, Any],
) -> dict[str, Any]:
    """Shape one module entry into the MCP tools' per-device result entry."""

    device_result: dict[str, Any] = {"device_name": device_name}
    if module_entry.get("status") == "success":
        device_result["status"] = "success"
        device_result["output"] = module_entry.get("result")
        device_result[echo_field] = commands
    else:
        device_result["status"] = "failed"
        device_result["error"] = module_entry.get("error", "execution failed")

    if blocked_info:
        device_result["blocked_commands"] = list(blocked_info.keys())
        device_result["blocked_info"] = blocked_info
        # Some commands were blocked but the rest succeeded
        if device_result["status"] == "success":
            device_result["status"] = "partial_success"

    return device_result


# The execution carrier. Modules are stateless and re-entrant, so each
# invocation owns its netmiko connection in its own thread; the cap is
# the nornir runner pool's, kept as a sanity ceiling — batches are tens
# of devices at most.
_MAX_CONCURRENT_DEVICES = 10


def run_devices(
    registry: ExecutorRegistry,
    device_configs_list: list[dict[str, Any]],
    device_configs_map: dict[str, list[str]],
    hosts_data: dict[str, dict[str, Any]],
    blocked_commands_map: dict[str, dict[str, str]],
    capability: str,
    echo_field: str,
    console_host_default: str,
) -> list[dict[str, Any]]:
    """
    Dispatch every device entry to its executor module and assemble the
    MCP tools' per-device result entries.

    Dispatch is serial, execution is not: each module invocation (one per
    device — modules are stateless and re-entrant) is submitted without
    waiting for the previous device, and the aggregate result is assembled
    in dispatch order once all of them complete. Wall-clock is that of the
    slowest device, not the sum. There is deliberately no default
    executor: a device type without a registered module fails its own
    entry with a clean error pointing contributors at the plugin
    directory.

    Args:
        registry: the executor module registry (single admission source).
        device_configs_list: the validated, merged, filtered entries.
        device_configs_map: device name → command list (per-device invocation payload).
        hosts_data: the topology funnel's per-device map. Still in the
            nornir-inventory shape (connection_options wrapper) produced by
            get_device_ports_from_topology; only the wrapper keys are read
            here — flattening the shape is a possible follow-up.
        blocked_commands_map: per-device blocked command info from the filter.
        capability: "execute_config" or "execute_show".
        echo_field: result key echoing the command list
            ("config_commands" / "diagnostic_commands").
        console_host_default: console host used when the topology does not
            pin one per node (remote computes pin their own host).
    """

    if not device_configs_list:
        return []

    # Per-device dispatch outcome, slot i corresponding to
    # device_configs_list[i] so the assembly below stays in dispatch order
    # regardless of completion order: ("done", entry) for devices that
    # never run (no-op short-circuit, preparation errors), ("future", ...)
    # for submitted module invocations.
    slots: list[tuple] = []

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(len(device_configs_list), _MAX_CONCURRENT_DEVICES)
    ) as pool:
        for device_config in device_configs_list:
            device_name = device_config["device_name"]
            commands = device_configs_map.get(device_name, [])
            blocked_info = blocked_commands_map.get(device_name, {})

            # The no-op short-circuit predates the module registry: an
            # empty command list never opens a console session.
            if not commands:
                module_entry = {
                    "device_name": device_name,
                    "status": "success",
                    "result": _NO_COMMANDS_OUTPUT.get(capability, _NO_COMMANDS_OUTPUT["execute_config"]),
                }
                slots.append(
                    ("done", _assemble_device_entry(device_name, blocked_info, echo_field, commands, module_entry))
                )
                continue

            # Preparation errors (unsupported console type, missing device type, ...):
            # this device never runs — the rest of the batch still does.
            host_data = hosts_data.get(device_name)
            if isinstance(host_data, dict) and "error" in host_data:
                slots.append(("done", _failed_entry(device_name, blocked_info, host_data["error"])))
                continue
            if not isinstance(host_data, dict):
                slots.append(
                    (
                        "done",
                        _failed_entry(
                            device_name,
                            blocked_info,
                            f"Device '{device_name}' not found in topology or missing console_port",
                        ),
                    )
                )
                continue

            device_type = (
                host_data.get("connection_options", {}).get("netmiko", {}).get("extras", {}).get("device_type")
            )
            if not device_type:
                slots.append(
                    (
                        "done",
                        _failed_entry(
                            device_name,
                            blocked_info,
                            f"Device '{device_name}': no device type found. Set the template/node 'netmiko_device_type' field.",
                        ),
                    )
                )
                continue

            target = DeviceTarget(
                device_name=device_name,
                console_host=host_data.get("hostname") or console_host_default,
                console_port=host_data["port"],
                device_type=device_type,
                username=host_data.get("username"),
                password=host_data.get("password"),
            )

            try:
                executor = registry.executor_for(device_type, capability)
            except (ExecutorNotFoundError, CapabilityNotSupportedError) as e:
                slots.append(("done", _failed_entry(device_name, blocked_info, f"{e}")))
                continue

            # Serial dispatch: submit and move on to the next device; the
            # module paces its own console session in its worker thread.
            slots.append(("future", pool.submit(executor, target, commands), device_name, blocked_info, commands))

    results: list[dict[str, Any]] = []
    for slot in slots:
        if slot[0] == "done":
            results.append(slot[1])
            continue
        _, future, device_name, blocked_info, commands = slot
        try:
            module_entry = future.result()
        except Exception as e:
            # Modules report failures in-band; an escaping exception is a
            # module contract breach — contain it to this device's entry.
            results.append(_failed_entry(device_name, blocked_info, f"{type(e).__name__}: {e}"))
            continue
        results.append(_assemble_device_entry(device_name, blocked_info, echo_field, commands, module_entry))

    return results
