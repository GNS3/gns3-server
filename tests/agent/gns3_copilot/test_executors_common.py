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

"""Tests for the shared nornir-free runner primitives (executors.common)."""

import json

from gns3server.agent.gns3_copilot.executors.common import (
    build_configs_map,
    expand_multiline_commands,
    filter_forbidden_from_entries,
    validate_project_id,
    validate_tool_input,
)

UUID = "123e4567-e89b-12d3-a456-426614174000"


class TestValidateProjectId:
    def test_accepts_uuid_any_case(self):
        assert validate_project_id(UUID)
        assert validate_project_id(UUID.upper())

    def test_rejects_non_uuid(self):
        assert not validate_project_id("my-project")
        assert not validate_project_id("")


class TestValidateToolInput:
    def test_new_format_dict(self):
        entries = [{"device_name": "R1", "config_commands": ["int lo0"]}]
        configs, project_id = validate_tool_input({"project_id": UUID, "device_configs": entries})
        assert configs == entries
        assert project_id == UUID

    def test_json_string_input_is_parsed(self):
        raw = json.dumps({"project_id": UUID, "device_configs": [{"device_name": "R1", "config_commands": ["x"]}]})
        configs, project_id = validate_tool_input(raw)
        assert project_id == UUID
        assert configs[0]["device_name"] == "R1"

    def test_invalid_json_string_fails_in_band(self):
        configs, project_id = validate_tool_input("{not json")
        assert project_id is None
        assert configs[0]["status"] == "failed"
        assert "Invalid JSON string" in configs[0]["error"]

    def test_missing_project_id_fails_in_band(self):
        configs, project_id = validate_tool_input({"device_configs": [{"device_name": "R1"}]})
        assert project_id is None
        assert configs[0]["status"] == "failed"
        assert "project_id" in configs[0]["error"]

    def test_non_uuid_project_id_fails_in_band(self):
        configs, project_id = validate_tool_input({"project_id": "nope", "device_configs": []})
        assert configs[0]["status"] == "failed"
        assert "Expected UUID" in configs[0]["error"]

    def test_device_configs_must_be_an_array(self):
        configs, project_id = validate_tool_input({"project_id": UUID, "device_configs": {"device_name": "R1"}})
        assert configs[0]["status"] == "failed"
        assert "must be an array" in configs[0]["error"]

    def test_empty_device_configs_returns_empty_list(self):
        configs, project_id = validate_tool_input({"project_id": UUID, "device_configs": []})
        assert configs == []
        assert project_id == UUID

    def test_legacy_bare_list_format(self):
        entries = [{"device_name": "R1", "config_commands": ["x"]}]
        configs, project_id = validate_tool_input(entries)
        assert configs == entries
        assert project_id is None

    def test_unsupported_input_type_fails_in_band(self):
        configs, project_id = validate_tool_input(42)
        assert project_id is None
        assert configs[0]["status"] == "failed"


class TestFilterForbiddenFromEntries:
    def test_blocked_commands_removed_and_recorded(self):
        entries = [
            {"device_name": "R1", "config_commands": ["int lo0", "traceroute 1.1.1.1"]},
            {"device_name": "R2", "config_commands": ["hostname R2"]},
        ]
        filtered, blocked = filter_forbidden_from_entries(entries, commands_field="config_commands")
        assert filtered[0]["config_commands"] == ["int lo0"]
        assert filtered[1]["config_commands"] == ["hostname R2"]
        assert "traceroute 1.1.1.1" in blocked["R1"]
        assert "R2" not in blocked

    def test_commands_field_parameterization(self):
        entries = [{"device_name": "SW1", "commands": ["show version", "debug all"]}]
        filtered, blocked = filter_forbidden_from_entries(entries, commands_field="commands")
        assert filtered[0]["commands"] == ["show version"]
        assert "debug all" in blocked["SW1"]


class TestExpandMultilineCommands:
    def test_multiline_split_and_empty_lines_dropped(self):
        entries = [{"device_name": "R1", "config_commands": ["banner motd #\nline1\nline2\n#", "exit"]}]
        out = expand_multiline_commands(entries, commands_field="config_commands")
        assert out[0]["config_commands"] == ["banner motd #", "line1", "line2", "#", "exit"]

    def test_single_line_commands_kept_as_is(self):
        entries = [{"device_name": "R1", "config_commands": ["int lo0"]}]
        out = expand_multiline_commands(entries, commands_field="config_commands")
        assert out[0]["config_commands"] == ["int lo0"]


class TestBuildConfigsMap:
    def test_maps_device_names_to_commands(self):
        entries = [
            {"device_name": "R1", "config_commands": ["a"]},
            {"device_name": "R2", "config_commands": ["b"]},
        ]
        assert build_configs_map(entries, commands_field="config_commands") == {"R1": ["a"], "R2": ["b"]}
