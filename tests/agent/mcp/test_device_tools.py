"""
Device config tool tests with mocked topology and Nornir layers.

Covers the VPCS node-type guard, the error contract shared by
device_config_send / device_show_run / vpcs_config_set, and the
same-device entry merging that keeps duplicate entries from
overwriting each other's commands and outputs.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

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


def _topology_two_devices():
    """Mocked topology with two console-reachable devices."""
    return {
        "R1": {"port": 5000, "node_type": "iou"},
        "R2": {"port": 5001, "node_type": "iou"},
    }


def _aggregated_result(output_by_device):
    """Real AggregatedResult: device -> MultiResult with one successful Result."""
    from nornir.core.task import AggregatedResult, MultiResult, Result

    aggregated = AggregatedResult("task")
    for name, output in output_by_device.items():
        multi = MultiResult("task")
        multi.append(Result(host=None, result=output, failed=False))
        aggregated[name] = multi
    return aggregated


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
        nornir = MagicMock()
        host_result = MagicMock(failed=False)
        host_result.result = "OK"
        nornir.run.return_value = {"PC1": host_result}
        with (
            patch(f"{VPCS_MOD}.get_device_ports_from_topology", return_value=_topology_ports("vpcs")),
            patch.object(VpcsCommandRunner, "_initialize_nornir", return_value=nornir),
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
        nornir = MagicMock()
        host_result = MagicMock(failed=True)
        host_result.result = "Command failed (ReadTimeout)"
        nornir.run.return_value = {"PC1": host_result}
        with (
            patch(f"{VPCS_MOD}.get_device_ports_from_topology", return_value=_topology_ports("vpcs")),
            patch.object(VpcsCommandRunner, "_initialize_nornir", return_value=nornir),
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
        assert result[0]["error"] == "Command failed (ReadTimeout)"
        assert "output" not in result[0]


class TestVPCSConsoleHostPropagation:
    """
    VPCS builds its own nornir host entries, so the per-node console
    hostname resolved by get_device_ports_from_topology must be carried
    over instead of silently falling back to the controller host.
    """

    def test_remote_compute_hostname_reaches_nornir_inventory(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        with patch(
            f"{VPCS_MOD}.get_device_ports_from_topology",
            return_value={
                "PC1": {"port": 5000, "node_type": "vpcs", "hostname": "192.168.122.10"},
                "PC2": {"port": 5001, "node_type": "vpcs"},
            },
        ):
            hosts_data = VpcsCommandRunner()._prepare_device_hosts_data(
                [
                    {"device_name": "PC1", "commands": ["ip 10.0.0.1/24"]},
                    {"device_name": "PC2", "commands": ["ip 10.0.0.2/24"]},
                ],
                PROJECT_ID,
            )
        # remote-compute console hostname lands at host level
        assert hosts_data["PC1"]["hostname"] == "192.168.122.10"
        # local-compute entries keep inheriting the group hostname
        assert "hostname" not in hosts_data["PC2"]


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

    def test_template_flows_through_the_config_runner(self):
        """The optional Jinja2 template reaches the execution layer rendered."""
        from gns3server.agent.gns3_copilot.gns3_client.device_config_commands import (
            DeviceConfigCommandRunner,
        )

        nornir = MagicMock()
        nornir.run.return_value = _aggregated_result({"R1": "ok", "R2": "ok"})
        with (
            patch(
                f"{CONFIG_MOD}.get_device_ports_from_topology",
                return_value={"R1": {"port": 5000, "node_type": "iou"}, "R2": {"port": 5001, "node_type": "iou"}},
            ),
            patch.object(DeviceConfigCommandRunner, "_initialize_nornir", return_value=nornir),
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

        assert nornir.run.call_args.kwargs["device_configs_map"] == {
            "R1": ["interface lo0", "ip address 1.1.1.1 255.255.255.255"],
            "R2": ["interface lo1", "ip address 2.2.2.2 255.255.255.255"],
        }
        assert [row["device_name"] for row in result] == ["R1", "R2"]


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

        nornir = MagicMock()
        nornir.run.return_value = _aggregated_result({"R1": "merged output", "R2": "r2 output"})
        with (
            patch(f"{DISPLAY_MOD}.get_device_ports_from_topology", return_value=_topology_two_devices()),
            patch.object(DeviceShowCommandRunner, "_initialize_nornir", return_value=nornir),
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
        assert nornir.run.call_args.kwargs["device_configs_map"] == {
            "R1": ["show ip route", "show ip interface brief"],
            "R2": ["show version"],
        }
        # one truthful row per device
        assert [row["device_name"] for row in result] == ["R1", "R2"]
        assert result[0]["status"] == "success"
        assert result[0]["output"] == "merged output"
        assert result[0]["diagnostic_commands"] == ["show ip route", "show ip interface brief"]

    def test_config_send_merges_same_device_entries(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_config_commands import (
            DeviceConfigCommandRunner,
        )

        nornir = MagicMock()
        nornir.run.return_value = _aggregated_result({"R1": "merged output"})
        with (
            patch(
                f"{CONFIG_MOD}.get_device_ports_from_topology", return_value={"R1": {"port": 5000, "node_type": "iou"}}
            ),
            patch.object(DeviceConfigCommandRunner, "_initialize_nornir", return_value=nornir),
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

        assert nornir.run.call_args.kwargs["device_configs_map"] == {
            "R1": ["int lo0", "ip address 1.1.1.1 255.255.255.255", "exit"],
        }
        assert len(result) == 1
        assert result[0]["status"] == "success"
        assert result[0]["config_commands"] == ["int lo0", "ip address 1.1.1.1 255.255.255.255", "exit"]

    def test_vpcs_merges_same_device_entries(self):
        from gns3server.agent.gns3_copilot.gns3_client.vpcs_commands import VpcsCommandRunner

        nornir = MagicMock()
        host_result = MagicMock(failed=False)
        host_result.result = "OK"
        nornir.run.return_value = {"PC1": host_result}
        with (
            patch(f"{VPCS_MOD}.get_device_ports_from_topology", return_value=_topology_ports("vpcs")),
            patch.object(VpcsCommandRunner, "_initialize_nornir", return_value=nornir),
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

        assert nornir.run.call_args.kwargs["device_configs_map"] == {"PC1": ["ip 10.0.0.1/24", "save"]}
        assert len(result) == 1
        assert result[0]["status"] == "success"
        assert result[0]["commands"] == ["ip 10.0.0.1/24", "save"]

    def test_blocked_commands_accumulate_across_duplicate_entries(self):
        """Blocked-command info must not last-win between same-device entries."""
        from gns3server.agent.gns3_copilot.gns3_client.device_show_commands import (
            DeviceShowCommandRunner,
        )

        def fake_filter(commands):
            blocked = {c: "matched forbidden pattern" for c in commands if c.startswith("debug")}
            allowed = [c for c in commands if not c.startswith("debug")]
            return allowed, blocked

        nornir = MagicMock()
        nornir.run.return_value = _aggregated_result({"R1": "ok"})
        with (
            patch(
                f"{DISPLAY_MOD}.get_device_ports_from_topology", return_value={"R1": {"port": 5000, "node_type": "iou"}}
            ),
            patch.object(DeviceShowCommandRunner, "_initialize_nornir", return_value=nornir),
            patch(f"{DISPLAY_MOD}.filter_forbidden_commands", side_effect=fake_filter),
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

        assert nornir.run.call_args.kwargs["device_configs_map"] == {"R1": ["show version", "show clock"]}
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


class TestEnableFlagPerDeviceType:
    """
    netmiko's enable() raises on consoles without enable/privileged mode
    (SRL "pass the 'secret' argument"; Junos '>' prompt has no enable
    concept), so the runners must gate the flag per console device type.
    """

    @staticmethod
    def _fake_task(device_type):
        """Mocked nornir task whose host carries one console device type."""
        host = MagicMock()
        host.name = "D1"
        host.get = lambda key, default=None: (
            {"netmiko": {"extras": {"device_type": device_type}}} if key == "connection_options" else default
        )
        task = MagicMock()
        task.host = host
        inner = MagicMock(failed=False)
        inner.result = "out"
        task.run.return_value = inner
        return task

    def test_show_runner_disables_enable_for_no_enable_consoles(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_show_commands import (
            DeviceShowCommandRunner,
        )

        runner = DeviceShowCommandRunner()
        for device_type in ("gns3_srl_telnet", "gns3_junos_telnet"):
            task = self._fake_task(device_type)
            runner._run_all_device_configs_with_single_retry(task, {"D1": ["show version"]})
            assert task.run.call_args.kwargs["enable"] is False

    def test_show_runner_keeps_enable_for_other_consoles(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_show_commands import (
            DeviceShowCommandRunner,
        )

        runner = DeviceShowCommandRunner()
        for device_type in (
            "cisco_ios_telnet",
            "cisco_xr_telnet",
            "arista_eos_telnet",
            "gns3_huawei_telnet_ce",
            "gns3_ruijie_telnet",
            "gns3_vpcs_telnet",
        ):
            task = self._fake_task(device_type)
            runner._run_all_device_configs_with_single_retry(task, {"D1": ["show version"]})
            assert task.run.call_args.kwargs["enable"] is True

    def test_config_runner_disables_enable_for_no_enable_consoles(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_config_commands import (
            DeviceConfigCommandRunner,
        )

        runner = DeviceConfigCommandRunner()
        for device_type in ("gns3_srl_telnet", "gns3_junos_telnet"):
            task = self._fake_task(device_type)
            runner._run_all_device_configs_with_single_retry(task, {"D1": ["hostname x"]})
            # netmiko_send_config defaults to enable=True — explicit False
            assert task.run.call_args.kwargs["enable"] is False
            assert task.run.call_count == 1


class TestXRConfigCommit:
    """
    XR config pushes only land in the candidate config: the runner must
    commit and leave config mode explicitly (measured on XRd — the tool
    reported success while the running config did not have the lines and
    the console was left at (config-if)#).
    """

    def test_xr_push_gets_commit_and_end(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_config_commands import (
            DeviceConfigCommandRunner,
        )

        task = TestEnableFlagPerDeviceType._fake_task("cisco_xr_telnet")
        runner = DeviceConfigCommandRunner()
        runner._run_all_device_configs_with_single_retry(task, {"D1": ["interface lo0", "description x"]})

        assert task.run.call_count == 2
        first, second = task.run.call_args_list
        # keep the session in config mode (stock exit answers "no" to the
        # Uncommitted confirm and stays in config)
        assert first.kwargs["exit_config_mode"] is False
        assert first.kwargs["enable"] is True
        # commit + end via wait-for-quiet timing (commit is slow on consoles)
        assert second.kwargs["commands"] == ["commit", "end"]
        assert second.kwargs["use_timing"] is True
        assert second.kwargs["read_timeout"] >= 60

    def test_non_xr_push_stays_single_call(self):
        from gns3server.agent.gns3_copilot.gns3_client.device_config_commands import (
            DeviceConfigCommandRunner,
        )

        task = TestEnableFlagPerDeviceType._fake_task("cisco_ios_telnet")
        runner = DeviceConfigCommandRunner()
        runner._run_all_device_configs_with_single_retry(task, {"D1": ["int lo0"]})

        assert task.run.call_count == 1
        assert "exit_config_mode" not in task.run.call_args.kwargs
