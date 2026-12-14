"""
Device config tool tests with mocked topology and executor-module layers.

Covers the VPCS node-type guard, the error contract shared by
device_config_send / device_show_run / vpcs_config_set, and the
same-device entry merging that keeps duplicate entries from
overwriting each other's commands and outputs.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from netmiko.exceptions import ReadTimeout

from gns3server.agent.gns3_copilot.utils.device_configs import (
    merge_duplicate_device_configs,
)

VPCS_MOD = "gns3server.agent.gns3_copilot.gns3_client.vpcs_commands"
DISPLAY_MOD = "gns3server.agent.gns3_copilot.gns3_client.device_show_commands"
CONFIG_MOD = "gns3server.agent.gns3_copilot.gns3_client.device_config_commands"

PROJECT_ID = "0c0fde25-6ead-4413-a283-ea8fd2324291"


def _topology_ports(node_type):
    """Mocked get_device_ports_from_topology return value for one device."""
    return {"PC1": {"port": 5000, "node_type": node_type}}


def _wrapped_topology(names=("R1", "R2"), device_type="cisco_ios_telnet", port_base=5000):
    """Console-reachable topology in the funnel's per-device shape, carrying
    the netmiko device type the dispatch loop reads."""
    return {
        name: {
            "port": port_base + offset,
            "connection_options": {"netmiko": {"extras": {"device_type": device_type}}},
        }
        for offset, name in enumerate(names)
    }


class FakeRegistry:
    """Registry stand-in: hands out one recording executor, output is 'ok'."""

    def __init__(self):
        self.calls = []

    def executor_for(self, device_type, capability):
        def executor(target, commands):
            self.calls.append((target.device_name, commands))
            return {"device_name": target.device_name, "status": "success", "result": "ok"}

        return executor


class TestVPCSNodeTypeGuard:
    def test_non_vpcs_node_is_rejected(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        with patch(f"{VPCS_MOD}.get_device_ports_from_topology", return_value=_topology_ports("iou")) as topo:
            result = VpcsCommandRunner().run(
                json.dumps(
                    {
                        "project_id": "0c0fde25-6ead-4413-a283-ea8fd2324291",
                        "device_configs": [{"device_name": "PC1", "commands": ["ip 10.0.0.1/24"]}],
                    }
                )
            )
            assert topo.called
        assert len(result) == 1
        assert result[0]["device_name"] == "PC1"
        assert result[0]["status"] == "failed"
        assert "not a VPCS node" in result[0]["error"]

    def test_missing_node_type_is_rejected(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        with patch(f"{VPCS_MOD}.get_device_ports_from_topology", return_value={"PC1": {"port": 5000}}):
            result = VpcsCommandRunner().run(
                json.dumps(
                    {
                        "project_id": "0c0fde25-6ead-4413-a283-ea8fd2324291",
                        "device_configs": [{"device_name": "PC1", "commands": ["ip 10.0.0.1/24"]}],
                    }
                )
            )
        assert result[0]["status"] == "failed"
        assert "unknown-type" in result[0]["error"]

    def test_vpcs_node_passes_the_guard(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        tool = VpcsCommandRunner()
        conn = MagicMock()
        conn.send_multiline.return_value = "OK"
        with (
            patch(f"{VPCS_MOD}.get_device_ports_from_topology", return_value=_topology_ports("vpcs")),
            patch("gns3server.agent.gns3_copilot.executors.base.connect", return_value=conn),
        ):
            result = tool.run(
                json.dumps(
                    {
                        "project_id": "0c0fde25-6ead-4413-a283-ea8fd2324291",
                        "device_configs": [{"device_name": "PC1", "commands": ["ip 10.0.0.1/24"]}],
                    }
                )
            )
        assert result[0]["status"] == "success"
        assert result[0]["output"] == "OK"

    def test_execution_failure_reports_failed_with_error(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        tool = VpcsCommandRunner()
        conn = MagicMock()
        conn.send_multiline.side_effect = ReadTimeout("Command failed (ReadTimeout)")
        with (
            patch(f"{VPCS_MOD}.get_device_ports_from_topology", return_value=_topology_ports("vpcs")),
            patch("gns3server.agent.gns3_copilot.executors.base.connect", return_value=conn),
        ):
            result = tool.run(
                json.dumps(
                    {
                        "project_id": "0c0fde25-6ead-4413-a283-ea8fd2324291",
                        "device_configs": [{"device_name": "PC1", "commands": ["ip 10.0.0.1/24"]}],
                    }
                )
            )
        assert result[0]["status"] == "failed"
        assert "Command failed (ReadTimeout)" in result[0]["error"]
        assert "output" not in result[0]


class TestVPCSConsoleHostPropagation:
    """
    The per-node console hostname resolved by get_device_ports_from_topology
    must be carried into the DeviceTarget instead of silently falling back
    to the controller host.
    """

    def test_remote_compute_hostname_reaches_the_device_target(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        with (
            patch(
                f"{VPCS_MOD}.get_device_ports_from_topology",
                return_value={
                    "PC1": {"port": 5000, "node_type": "vpcs", "hostname": "192.168.122.10"},
                    "PC2": {"port": 5001, "node_type": "vpcs"},
                },
            ),
            patch(f"{VPCS_MOD}.get_gns3_server_host", return_value="192.168.1.3"),
        ):
            targets = VpcsCommandRunner()._prepare_device_targets(
                [
                    {"device_name": "PC1", "commands": ["ip 10.0.0.1/24"]},
                    {"device_name": "PC2", "commands": ["ip 10.0.0.2/24"]},
                ],
                PROJECT_ID,
            )
        # remote-compute console hostname lands on the device target
        assert targets["PC1"].console_host == "192.168.122.10"
        # local-compute entries fall back to the controller host
        assert targets["PC2"].console_host == "192.168.1.3"


class TestDeviceToolErrorContract:
    """
    Every in-band error entry carries status "failed" plus an "error"
    message, whether it is topology-level (no device) or per-device.
    """

    def test_topology_level_error_has_status(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        with patch(f"{VPCS_MOD}.get_device_ports_from_topology", side_effect=ValueError("topology unreachable")):
            result = VpcsCommandRunner().run(
                json.dumps(
                    {
                        "project_id": "0c0fde25-6ead-4413-a283-ea8fd2324291",
                        "device_configs": [{"device_name": "PC1", "commands": ["ip 10.0.0.1/24"]}],
                    }
                )
            )
        assert result == [{"status": "failed", "error": "topology unreachable"}]

    def test_config_tool_topology_level_error_has_status(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_config_commands import (
            DeviceConfigCommandRunner,
        )

        with patch(
            "gns3server.agent.gns3_copilot.gns3_client.device_config_commands.get_device_ports_from_topology",
            side_effect=ValueError("no valid devices"),
        ):
            result = DeviceConfigCommandRunner().run(
                json.dumps(
                    {
                        "project_id": "0c0fde25-6ead-4413-a283-ea8fd2324291",
                        "device_configs": [{"device_name": "R1", "config_commands": ["int lo0"]}],
                    }
                )
            )
        assert result == [{"status": "failed", "error": "no valid devices"}]

    def test_mcp_handler_param_error_has_status(self, ctx=None):
        from gns3server.agent.mcp.device_config import (
            device_config_send_handler,
            device_show_run_handler,
            vpcs_config_set_handler,
        )

        for handler in (device_config_send_handler, device_show_run_handler, vpcs_config_set_handler):
            result = handler({}, {"server_url": "http://x", "jwt_token": "t"})
            assert result == [
                {
                    "status": "failed",
                    "error": result[0]["error"],  # message text may differ per handler
                }
            ]
            assert "required" in result[0]["error"]

    def test_template_render_error_has_status(self):
        from gns3server.agent.gns3_copilot.utils.device_configs import render_device_template

        result = render_device_template("{{ unclosed", [{"device_name": "R1", "vars": {"n": 1}}])
        assert len(result) == 1
        assert result[0]["status"] == "failed"
        assert "Template rendering failed" in result[0]["error"]

    def test_template_accepts_plain_device_name_strings(self):
        """Models sometimes pass ["R1", "R2"] instead of objects; the names
        become name-only entries instead of an AttributeError."""
        from gns3server.agent.gns3_copilot.utils.device_configs import render_device_template

        result = render_device_template(
            "show ip route {{ protocol }}",
            [{"device_name": "R1", "vars": {"protocol": "ospf"}}, "R2"],
            commands_field="commands",
        )
        by_name = {entry["device_name"]: entry for entry in result}
        assert by_name["R1"]["commands"] == ["show ip route ospf"]
        assert by_name["R2"]["commands"] == []

    def test_template_missing_variable_fails_instead_of_rendering_empty(self):
        """Jinja2's default Undefined renders a missing variable as an empty
        string — a typo'd or forgotten variable would silently push garbage
        commands to every device in the batch (seen live: 'router ospf '
        pushed and IOS rejected all lines while the tool said success).
        StrictUndefined turns it into a render failure instead; deliberately
        optional variables keep working via the | default() filter."""
        from gns3server.agent.gns3_copilot.utils.device_configs import render_device_template

        result = render_device_template("router ospf {{ proc }}", [{"device_name": "R1", "vars": {"x": "1"}}])
        assert len(result) == 1
        assert result[0]["status"] == "failed"
        assert "'proc' is undefined" in result[0]["error"]

        # deliberately optional variables still render
        result = render_device_template(
            "description {{ note | default('') }}",
            [{"device_name": "R1", "vars": {"x": "1"}}],
        )
        assert result[0]["config_commands"] == ["description "]

        # fully provided variables render unchanged
        result = render_device_template("router ospf {{ proc }}", [{"device_name": "R1", "vars": {"proc": "100"}}])
        assert result[0]["config_commands"] == ["router ospf 100"]

    def test_template_flows_through_the_config_runner(self):
        """The optional Jinja2 template reaches the execution layer rendered."""
        from gns3server.agent.gns3_copilot.gns3_client.device_config_commands import (
            DeviceConfigCommandRunner,
        )

        fake_registry = FakeRegistry()
        with (
            patch(f"{CONFIG_MOD}.get_device_ports_from_topology", return_value=_wrapped_topology()),
            patch(f"{CONFIG_MOD}.get_default_registry", return_value=fake_registry),
        ):
            result = DeviceConfigCommandRunner().run(
                {
                    "project_id": PROJECT_ID,
                    "template": "interface lo{{ n }}\nip address {{ ip }} 255.255.255.255",
                    "device_configs": [
                        {"device_name": "R1", "vars": {"n": 0, "ip": "1.1.1.1"}},
                        {"device_name": "R2", "vars": {"n": 1, "ip": "2.2.2.2"}},
                    ],
                }
            )

        # every command reached the execution layer, rendered per device
        assert [commands for _, commands in fake_registry.calls] == [
            ["interface lo0", "ip address 1.1.1.1 255.255.255.255"],
            ["interface lo1", "ip address 2.2.2.2 255.255.255.255"],
        ]
        # one truthful row per device
        assert [row["device_name"] for row in result] == ["R1", "R2"]
        assert all(row["status"] == "success" for row in result)


class TestDuplicateDeviceMerging:
    """
    Same-device entries in one batch must merge before execution.

    Regression: the per-device command map kept only the last entry's
    commands while result processing iterated every original entry, so all
    rows reported the last entry's output (first reproduced with the MCP
    direct-commands path, no template).
    """

    def test_show_run_merges_same_device_entries(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_show_commands import (
            DeviceShowCommandRunner,
        )

        fake_registry = FakeRegistry()
        with (
            patch(f"{DISPLAY_MOD}.get_device_ports_from_topology", return_value=_wrapped_topology()),
            patch(f"{DISPLAY_MOD}.get_default_registry", return_value=fake_registry),
        ):
            result = DeviceShowCommandRunner().run(
                json.dumps(
                    {
                        "project_id": PROJECT_ID,
                        "device_configs": [
                            {"device_name": "R1", "commands": ["show ip route"]},
                            {"device_name": "R2", "commands": ["show version"]},
                            {"device_name": "R1", "commands": ["show ip interface brief"]},
                        ],
                    }
                )
            )

        # every command reached the execution layer, in order
        assert dict(fake_registry.calls) == {
            "R1": ["show ip route", "show ip interface brief"],
            "R2": ["show version"],
        }
        # one truthful row per device
        assert [row["device_name"] for row in result] == ["R1", "R2"]
        assert result[0]["status"] == "success"
        assert result[0]["diagnostic_commands"] == ["show ip route", "show ip interface brief"]

    def test_config_send_merges_same_device_entries(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_config_commands import (
            DeviceConfigCommandRunner,
        )

        fake_registry = FakeRegistry()
        with (
            patch(f"{CONFIG_MOD}.get_device_ports_from_topology", return_value=_wrapped_topology(names=("R1",))),
            patch(f"{CONFIG_MOD}.get_default_registry", return_value=fake_registry),
        ):
            result = DeviceConfigCommandRunner().run(
                json.dumps(
                    {
                        "project_id": PROJECT_ID,
                        "device_configs": [
                            {"device_name": "R1", "config_commands": ["int lo0"]},
                            {"device_name": "R1", "config_commands": ["ip address 1.1.1.1 255.255.255.255", "exit"]},
                        ],
                    }
                )
            )

        assert dict(fake_registry.calls) == {
            "R1": ["int lo0", "ip address 1.1.1.1 255.255.255.255", "exit"],
        }
        assert len(result) == 1
        assert result[0]["status"] == "success"
        assert result[0]["config_commands"] == ["int lo0", "ip address 1.1.1.1 255.255.255.255", "exit"]

    def test_vpcs_merges_same_device_entries(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        conn = MagicMock()
        conn.send_multiline.return_value = "OK"
        calls = []

        def fake_connect(device, **kwargs):
            calls.append((device, kwargs))
            return conn

        with (
            patch(f"{VPCS_MOD}.get_device_ports_from_topology", return_value=_topology_ports("vpcs")),
            patch("gns3server.agent.gns3_copilot.executors.base.connect", side_effect=fake_connect),
        ):
            result = VpcsCommandRunner().run(
                json.dumps(
                    {
                        "project_id": PROJECT_ID,
                        "device_configs": [
                            {"device_name": "PC1", "commands": ["ip 10.0.0.1/24"]},
                            {"device_name": "PC1", "commands": ["save"]},
                        ],
                    }
                )
            )

        assert len(result) == 1
        assert result[0]["status"] == "success"
        # every command reached the execution layer, in order
        assert result[0]["commands"] == ["ip 10.0.0.1/24", "save"]
        # the VPCS driver session options ride on the ConnectHandler call
        assert calls[0][1] == {"pcname": "PC1", "fast_cli": False, "global_delay_factor": 2.0}

    def test_blocked_commands_accumulate_across_duplicate_entries(self):
        """Blocked-command info must not last-win between same-device entries."""
        from gns3server.agent.gns3_copilot.gns3_client.device_show_commands import (
            DeviceShowCommandRunner,
        )

        def fake_filter(commands):
            blocked = {c: "matched forbidden pattern" for c in commands if c.startswith("debug")}
            allowed = [c for c in commands if not c.startswith("debug")]
            return allowed, blocked

        fake_registry = FakeRegistry()
        with (
            patch(f"{DISPLAY_MOD}.get_device_ports_from_topology", return_value=_wrapped_topology(names=("R1",))),
            patch(f"{DISPLAY_MOD}.get_default_registry", return_value=fake_registry),
            patch("gns3server.agent.gns3_copilot.executors.common.filter_forbidden_commands", side_effect=fake_filter),
        ):
            result = DeviceShowCommandRunner().run(
                json.dumps(
                    {
                        "project_id": PROJECT_ID,
                        "device_configs": [
                            {"device_name": "R1", "commands": ["show version", "debug ip routing"]},
                            {"device_name": "R1", "commands": ["debug ospf events", "show clock"]},
                        ],
                    }
                )
            )

        assert dict(fake_registry.calls) == {"R1": ["show version", "show clock"]}
        assert result[0]["status"] == "partial_success"
        assert set(result[0]["blocked_commands"]) == {"debug ip routing", "debug ospf events"}

    def test_entry_without_device_name_fails_the_whole_batch(self):
        """An unaddressable entry must abort with an error, not vanish."""
        from gns3server.agent.gns3_copilot.gns3_client.device_show_commands import (
            DeviceShowCommandRunner,
        )

        result = DeviceShowCommandRunner().run(
            json.dumps(
                {
                    "project_id": PROJECT_ID,
                    "device_configs": [
                        {"device_name": "R1", "commands": ["show version"]},
                        {"commands": ["show clock"]},
                    ],
                }
            )
        )

        assert result[0]["status"] == "failed"
        assert "device_configs[1]" in result[0]["error"]


class TestMergeDuplicateDeviceConfigs:
    """Unit tests for the shared normalization helper."""

    def test_merges_in_first_appearance_order(self):
        merged = merge_duplicate_device_configs(
            [
                {"device_name": "R1", "commands": ["a"]},
                {"device_name": "R2", "commands": ["b"]},
                {"device_name": "R1", "commands": ["c", "d"]},
            ],
            commands_field="commands",
        )
        assert merged == [
            {"device_name": "R1", "commands": ["a", "c", "d"]},
            {"device_name": "R2", "commands": ["b"]},
        ]

    def test_preserves_first_entry_fields_without_mutating_input(self):
        original = [
            {"device_name": "R1", "commands": ["a"], "extra": 1},
            {"device_name": "R1", "commands": ["b"]},
        ]
        merged = merge_duplicate_device_configs(original, commands_field="commands")
        assert merged == [{"device_name": "R1", "commands": ["a", "b"], "extra": 1}]
        assert original[0]["commands"] == ["a"]

    def test_entry_without_device_name_is_rejected(self):
        # Silently dropping it would let the batch execute partially while
        # every returned row reports success.
        with pytest.raises(ValueError, match=r"device_configs\[0\]"):
            merge_duplicate_device_configs(
                [{"commands": ["a"]}, {"device_name": "R1", "commands": ["b"]}],
                commands_field="commands",
            )

    def test_entry_that_is_not_an_object_is_rejected(self):
        with pytest.raises(ValueError, match=r"device_configs\[1\]"):
            merge_duplicate_device_configs(
                [{"device_name": "R1", "commands": ["a"]}, "R2"],
                commands_field="commands",
            )

    def test_missing_commands_field_defaults_to_empty(self):
        merged = merge_duplicate_device_configs(
            [{"device_name": "R1"}, {"device_name": "R1", "commands": ["b"]}],
            commands_field="commands",
        )
        assert merged == [{"device_name": "R1", "commands": ["b"]}]
