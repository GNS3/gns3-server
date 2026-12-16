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

"""Tests for the executor module registry and the builtin modules."""

import threading
import types
from unittest.mock import MagicMock

import pytest

from gns3server.agent.gns3_copilot.executors import base
from gns3server.agent.gns3_copilot.executors.builtin import (
    cisco_ios_telnet,
    cisco_xr_telnet,
    gns3_arista_ceos_telnet,
    gns3_cjunos_telnet,
    gns3_frr_telnet,
    gns3_nokia_srl_telnet,
    gns3_vpcs_telnet,
)
from gns3server.agent.gns3_copilot.executors.common import run_devices
from gns3server.agent.gns3_copilot.executors.registry import (
    CapabilityNotSupportedError,
    ExecutorNotFoundError,
    ExecutorRegistry,
    installed_device_types,
    load_builtins,
    validate_module,
)

UUID = "123e4567-e89b-12d3-a456-426614174000"


def _module(name: str = "fake_module", device_type: str = "cisco_ios_telnet", **attrs) -> types.ModuleType:
    """Build a contract-conforming fake module (overridable per test)."""
    m = types.ModuleType(name)
    m.DEVICE_TYPES = [device_type]
    m.DESCRIPTION = "test module"
    m.execute_config = lambda device, commands: {}
    m.execute_show = lambda device, commands: {}
    for key, value in attrs.items():
        if value is None:
            delattr(m, key)
        else:
            setattr(m, key, value)
    return m


def _device() -> base.DeviceTarget:
    return base.DeviceTarget(
        device_name="R1",
        console_host="127.0.0.1",
        console_port=5000,
        device_type="cisco_ios_telnet",
        username="admin",
        password="cisco",
    )


class TestValidateModule:
    def test_accepts_well_formed_module(self):
        validate_module(_module())  # no raise

    def test_accepts_single_capability_module(self):
        m = _module()
        del m.execute_config
        validate_module(m)  # no raise

    def test_rejects_empty_device_types(self):
        with pytest.raises(ValueError, match="non-empty"):
            validate_module(_module(device_type=None, DEVICE_TYPES=[]))

    def test_rejects_missing_device_types(self):
        m = _module()
        del m.DEVICE_TYPES
        with pytest.raises(ValueError, match="DEVICE_TYPES"):
            validate_module(m)

    def test_rejects_invalid_device_type_name(self):
        with pytest.raises(ValueError, match="invalid device type name"):
            validate_module(_module(device_type="Bad-Type"))

    def test_rejects_type_missing_from_class_mapper(self):
        with pytest.raises(ValueError, match="not provided by the installed Netmiko"):
            validate_module(_module(device_type="no_such_vendor_telnet"))

    def test_rejects_missing_description(self):
        with pytest.raises(ValueError, match="DESCRIPTION"):
            validate_module(_module(DESCRIPTION=None))

    def test_rejects_module_without_capabilities(self):
        m = _module()
        del m.execute_config
        del m.execute_show
        with pytest.raises(ValueError, match="at least one"):
            validate_module(m)

    def test_rejects_non_callable_capability(self):
        with pytest.raises(ValueError, match="must be callable"):
            validate_module(_module(execute_show="not callable"))


class TestExecutorRegistry:
    def test_register_and_lookup(self):
        registry = ExecutorRegistry()
        m = _module()
        registry.register(m)
        assert registry.supported_device_types() == ["cisco_ios_telnet"]
        assert registry.module_for("cisco_ios_telnet") is m

    def test_duplicate_registration_first_wins(self):
        registry = ExecutorRegistry()
        first = _module(name="first")
        second = _module(name="second")
        registry.register(first)
        registry.register(second)  # same device type: ignored with a warning
        assert registry.module_for("cisco_ios_telnet") is first

    def test_dispatch_miss_raises_clean_error(self):
        registry = ExecutorRegistry()
        with pytest.raises(ExecutorNotFoundError, match="no executor module registered"):
            registry.executor_for("gns3_nokia_srl_telnet", "execute_config")

    def test_missing_capability_raises_clean_error(self):
        registry = ExecutorRegistry()
        m = _module()
        del m.execute_config
        registry.register(m)
        with pytest.raises(CapabilityNotSupportedError, match="does not support"):
            registry.executor_for("cisco_ios_telnet", "execute_config")

    def test_load_builtins_registers_builtins(self):
        registry = load_builtins()
        assert "cisco_ios_telnet" in registry.supported_device_types()
        assert "gns3_vpcs_telnet" in registry.supported_device_types()


class TestInstalledDeviceTypes:
    """CAN-CONNECT set: telnet-style types the installed Netmiko provides."""

    def test_includes_stock_telnet_and_gns3_customs(self):
        installed = installed_device_types()
        assert "cisco_ios_telnet" in installed  # stock telnet type
        assert "gns3_ruijie_telnet" in installed  # custom, _telnet suffix
        assert "gns3_huawei_telnet_ce" in installed  # custom, non-suffix name

    def test_excludes_ssh_only_types(self):
        """SSH-only types cannot drive a telnet console — not admissible."""
        installed = installed_device_types()
        assert "vyos_ssh" not in installed
        assert "cisco_ios" not in installed


class TestCiscoXrTelnetModule:
    def _device(self) -> base.DeviceTarget:
        return base.DeviceTarget(
            device_name="XR1",
            console_host="127.0.0.1",
            console_port=5000,
            device_type="cisco_xr_telnet",
        )

    def test_execute_config_pushes_commits_and_exits(self, monkeypatch):
        conn = MagicMock()
        conn.check_config_mode.return_value = False
        conn.send_config_set.return_value = "config out"
        conn.commit.return_value = "commit out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = cisco_xr_telnet.execute_config(self._device(), ["router ospf 1"])

        # the candidate output and the commit output are one block, exactly
        # like the old runner's send_config_set + commit concatenation
        assert entry == {"device_name": "XR1", "status": "success", "result": "config outcommit out"}
        conn.send_config_set.assert_called_once_with(config_commands=["router ospf 1"], exit_config_mode=False)
        conn.set_base_prompt.assert_called_once_with()  # re-anchor after the push
        conn.commit.assert_called_once_with()
        conn.exit_config_mode.assert_called_once()  # exec prompt for the next invocation
        conn.disconnect.assert_called_once()

    def test_prompt_reanchored_after_push_before_commit(self, monkeypatch):
        """A batch that renames the host changes the prompt mid-batch; the
        commit's config_mode() re-entry reads until base_prompt, so the
        module must re-anchor it after the push. Regression: the stale name
        never matched and the batch reported failed even though the config
        had landed (XRd live-validation false negative)."""
        conn = MagicMock()
        conn.check_config_mode.return_value = False
        conn.send_config_set.return_value = ""
        conn.commit.return_value = ""
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        cisco_xr_telnet.execute_config(self._device(), ["hostname XR-T1"])

        order = [call[0] for call in conn.mock_calls]
        assert order.index("send_config_set") < order.index("set_base_prompt") < order.index("commit")

    def test_commit_failure_becomes_failed_entry(self, monkeypatch):
        conn = MagicMock()
        conn.check_config_mode.return_value = False
        conn.commit.side_effect = ValueError("Commit failed with the following errors:\n\n% Failed to commit")
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = cisco_xr_telnet.execute_config(self._device(), ["router ospf 1"])

        assert entry["status"] == "failed"
        assert "Commit failed" in entry["error"]
        conn.exit_config_mode.assert_not_called()  # base.run bailed out at the raise
        conn.disconnect.assert_called_once()

    def test_leftover_config_mode_is_escaped_first(self, monkeypatch):
        """A previous session that died mid-configuration leaves the shared
        console in XR config mode; the module must discard that candidate
        before pushing its own commands."""
        conn = MagicMock()
        conn.check_config_mode.return_value = True
        conn.send_config_set.return_value = ""
        conn.commit.return_value = ""
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        cisco_xr_telnet.execute_config(self._device(), ["router ospf 1"])

        order = [call[0] for call in conn.mock_calls]
        assert order.index("exit_config_mode") < order.index("send_config_set")

    def test_execute_show_success_without_enable(self, monkeypatch):
        """XR has no enable mode (NoEnable mixin) — the module must not call it."""
        conn = MagicMock()
        conn.check_config_mode.return_value = False
        conn.send_multiline.return_value = "show out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = cisco_xr_telnet.execute_show(self._device(), ["show version"])

        assert entry == {"device_name": "XR1", "status": "success", "result": "show out"}
        conn.send_multiline.assert_called_once_with(["show version"], read_timeout=60)
        conn.enable.assert_not_called()
        conn.disconnect.assert_called_once()


class TestAristaCeosTelnetModule:
    """EOS has no commit model: the IOS-shaped flow, minus nothing."""

    def _device(self) -> base.DeviceTarget:
        return base.DeviceTarget(
            device_name="cEOS1",
            console_host="127.0.0.1",
            console_port=5000,
            device_type="gns3_arista_ceos_telnet",
        )

    def test_execute_config_success(self, monkeypatch):
        conn = MagicMock()
        conn.send_config_set.return_value = "config out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_arista_ceos_telnet.execute_config(self._device(), ["interface lo0"])

        assert entry == {"device_name": "cEOS1", "status": "success", "result": "config out"}
        conn.enable.assert_called_once()
        conn.send_config_set.assert_called_once_with(config_commands=["interface lo0"])
        conn.commit.assert_not_called()  # EOS config applies as entered
        conn.disconnect.assert_called_once()

    def test_execute_show_success(self, monkeypatch):
        conn = MagicMock()
        conn.send_multiline.return_value = "show out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_arista_ceos_telnet.execute_show(self._device(), ["show version"])

        assert entry == {"device_name": "cEOS1", "status": "success", "result": "show out"}
        conn.enable.assert_called_once()
        conn.send_multiline.assert_called_once_with(["show version"], read_timeout=60)
        conn.disconnect.assert_called_once()


class TestFrrTelnetModule:
    """vtysh over the shell console: the IOS-shaped flow, no commit."""

    def _device(self) -> base.DeviceTarget:
        return base.DeviceTarget(
            device_name="R1",
            console_host="127.0.0.1",
            console_port=5000,
            device_type="gns3_frr_telnet",
        )

    def test_execute_config_success(self, monkeypatch):
        conn = MagicMock()
        conn.send_config_set.return_value = "config out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_frr_telnet.execute_config(self._device(), ["interface lo0"])

        assert entry == {"device_name": "R1", "status": "success", "result": "config out"}
        conn.enable.assert_called_once()
        conn.send_config_set.assert_called_once_with(config_commands=["interface lo0"])
        conn.commit.assert_not_called()  # vtysh config applies as entered
        conn.disconnect.assert_called_once()

    def test_execute_show_success(self, monkeypatch):
        conn = MagicMock()
        conn.send_multiline.return_value = "show out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_frr_telnet.execute_show(self._device(), ["show version"])

        assert entry == {"device_name": "R1", "status": "success", "result": "show out"}
        conn.enable.assert_called_once()
        conn.send_multiline.assert_called_once_with(["show version"], read_timeout=60)
        conn.disconnect.assert_called_once()


class TestNokiaSrlTelnetModule:
    """The runner's three-step commit flow on top of the driver's
    candidate/commit-stay/transcript machinery."""

    def _device(self) -> base.DeviceTarget:
        return base.DeviceTarget(
            device_name="SRL1",
            console_host="127.0.0.1",
            console_port=5000,
            device_type="gns3_nokia_srl_telnet",
        )

    def test_execute_config_pushes_commits_and_returns_to_running(self, monkeypatch):
        conn = MagicMock()
        conn.send_config_set.return_value = "push out"
        conn.commit.return_value = "commit stay out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_nokia_srl_telnet.execute_config(self._device(), ["interface ethernet-1/1"])

        # candidate push + commit stay concatenated, then running mode
        assert entry == {"device_name": "SRL1", "status": "success", "result": "push outcommit stay out"}
        conn.send_config_set.assert_called_once_with(config_commands=["interface ethernet-1/1"], exit_config_mode=False)
        conn.commit.assert_called_once_with()
        conn.exit_config_mode.assert_called_once()  # running mode for the next invocation
        conn.enable.assert_not_called()  # NoEnable: SR Linux has no enable mode
        conn.disconnect.assert_called_once()

    def test_execute_show_success_without_enable(self, monkeypatch):
        conn = MagicMock()
        conn.send_multiline.return_value = "show out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_nokia_srl_telnet.execute_show(self._device(), ["show version"])

        assert entry == {"device_name": "SRL1", "status": "success", "result": "show out"}
        conn.send_multiline.assert_called_once_with(["show version"], read_timeout=60)
        conn.enable.assert_not_called()
        conn.disconnect.assert_called_once()

    def test_push_failure_becomes_failed_entry(self, monkeypatch):
        conn = MagicMock()
        conn.send_config_set.side_effect = OSError("console gone")
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_nokia_srl_telnet.execute_config(self._device(), ["interface ethernet-1/1"])

        assert entry["status"] == "failed"
        assert "console gone" in entry["error"]
        conn.disconnect.assert_called_once()


class TestJunosTelnetModule:
    """The runner's three-step candidate flow on top of the gns3 Junos
    driver (timing commit with marker validation, config-mode escape in
    session_preparation — both live in the driver layer)."""

    def _device(self) -> base.DeviceTarget:
        return base.DeviceTarget(
            device_name="JUNOS1",
            console_host="127.0.0.1",
            console_port=5000,
            device_type="gns3_cjunos_telnet",
        )

    def test_execute_config_pushes_commits_and_exits(self, monkeypatch):
        conn = MagicMock()
        conn.send_config_set.return_value = "push out"
        conn.commit.return_value = "commit complete"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_cjunos_telnet.execute_config(self._device(), ["set system host-name JUNOS-T1"])

        assert entry == {"device_name": "JUNOS1", "status": "success", "result": "push outcommit complete"}
        conn.send_config_set.assert_called_once_with(
            config_commands=["set system host-name JUNOS-T1"], exit_config_mode=False
        )
        conn.commit.assert_called_once_with()
        conn.exit_config_mode.assert_called_once()  # operational prompt for the next invocation
        conn.enable.assert_not_called()  # NoEnable: Junos has no enable mode
        conn.disconnect.assert_called_once()

    def test_commit_failure_becomes_failed_entry(self, monkeypatch):
        conn = MagicMock()
        conn.commit.side_effect = ValueError("Commit failed with the following errors:\n\nerror: check-out failed")
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_cjunos_telnet.execute_config(self._device(), ["set interfaces lo0 unit 0"])

        assert entry["status"] == "failed"
        assert "check-out failed" in entry["error"]
        conn.disconnect.assert_called_once()

    def test_execute_show_success_without_enable(self, monkeypatch):
        conn = MagicMock()
        conn.send_multiline.return_value = "show out"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_cjunos_telnet.execute_show(self._device(), ["show version"])

        assert entry == {"device_name": "JUNOS1", "status": "success", "result": "show out"}
        conn.send_multiline.assert_called_once_with(["show version"], read_timeout=60)
        conn.enable.assert_not_called()
        conn.disconnect.assert_called_once()


class TestVpcsTelnetModule:
    def _device(self) -> base.DeviceTarget:
        return base.DeviceTarget(
            device_name="PC1",
            console_host="127.0.0.1",
            console_port=5000,
            device_type="gns3_vpcs_telnet",
        )

    def test_execute_config_success_forwards_session_options(self, monkeypatch):
        conn = MagicMock()
        conn.send_multiline.return_value = "PC1> ip 10.0.0.1/24"
        seen = {}

        def fake_connect(device, **extra):
            seen["kw"] = extra
            return conn

        monkeypatch.setattr(base, "connect", fake_connect)

        entry = gns3_vpcs_telnet.execute_config(self._device(), ["ip 10.0.0.1/24 10.0.0.254"])

        assert entry == {"device_name": "PC1", "status": "success", "result": "PC1> ip 10.0.0.1/24"}
        assert seen["kw"] == {"pcname": "PC1", "fast_cli": False, "global_delay_factor": 2.0}
        conn.send_multiline.assert_called_once_with(["ip 10.0.0.1/24 10.0.0.254"], read_timeout=30)
        conn.disconnect.assert_called_once()

    def test_execute_show_shares_the_same_semantics(self, monkeypatch):
        conn = MagicMock()
        conn.send_multiline.return_value = "PC1> show ip"
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_vpcs_telnet.execute_show(self._device(), ["show ip"])

        assert entry["status"] == "success"
        conn.send_multiline.assert_called_once_with(["show ip"], read_timeout=30)

    def test_read_timeout_fails_without_retry(self, monkeypatch):
        from netmiko.exceptions import ReadTimeout

        conn = MagicMock()
        conn.send_multiline.side_effect = ReadTimeout()
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_vpcs_telnet.execute_config(self._device(), ["ip 10.0.0.1/24"])

        assert entry["status"] == "failed"
        assert conn.send_multiline.call_count == 1

    def test_transient_error_retries_once(self, monkeypatch):
        conn = MagicMock()
        conn.send_multiline.side_effect = [OSError("transient"), "PC1> ok"]
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)

        entry = gns3_vpcs_telnet.execute_config(self._device(), ["show ip"])

        assert entry == {"device_name": "PC1", "status": "success", "result": "PC1> ok"}
        assert conn.send_multiline.call_count == 2


class TestCiscoIosTelnetModule:
    def test_execute_config_success(self, monkeypatch):
        conn = MagicMock()
        conn.send_config_set.return_value = "config out"
        seen = {}

        def fake_connect(device, **extra):
            seen["device"] = device
            return conn

        monkeypatch.setattr(base, "connect", fake_connect)

        entry = cisco_ios_telnet.execute_config(_device(), ["int lo0"])

        assert entry == {"device_name": "R1", "status": "success", "result": "config out"}
        conn.enable.assert_called_once()
        conn.send_config_set.assert_called_once_with(config_commands=["int lo0"])
        assert seen["device"] == _device()
        conn.disconnect.assert_called_once()

    def test_execute_show_success(self, monkeypatch):
        conn = MagicMock()
        conn.send_multiline.return_value = "show out"
        monkeypatch.setattr(base, "connect", lambda device: conn)

        entry = cisco_ios_telnet.execute_show(_device(), ["show version"])

        assert entry == {"device_name": "R1", "status": "success", "result": "show out"}
        conn.enable.assert_called_once()
        conn.send_multiline.assert_called_once_with(["show version"], read_timeout=60)
        conn.disconnect.assert_called_once()

    def test_failure_becomes_failed_entry(self, monkeypatch):
        conn = MagicMock()
        conn.send_config_set.side_effect = TimeoutError("device did not respond")
        monkeypatch.setattr(base, "connect", lambda device: conn)

        entry = cisco_ios_telnet.execute_config(_device(), ["int lo0"])

        assert entry["status"] == "failed"
        assert "device did not respond" in entry["error"]
        conn.disconnect.assert_called_once()  # connection released even on failure


class TestRunDevices:
    """Serial dispatch, concurrent execution: one module invocation per
    device, submitted without waiting for the previous one, entries
    assembled in dispatch order in the MCP tools' per-device error
    contract."""

    def _registry_with_stub(self):
        registry = ExecutorRegistry()
        calls = []

        m = types.ModuleType("stub")
        m.DEVICE_TYPES = ["cisco_ios_telnet"]
        m.DESCRIPTION = "stub"

        def execute_config(device, commands):
            calls.append((device, commands))
            return {"device_name": device.device_name, "status": "success", "result": "out"}

        m.execute_config = execute_config
        registry.register(m)
        return registry, calls

    @staticmethod
    def _hosts(names, device_type="cisco_ios_telnet"):
        return {
            name: {
                "port": 5000,
                "hostname": f"10.0.0.{index + 1}",
                "connection_options": {"netmiko": {"extras": {"device_type": device_type}}},
            }
            for index, name in enumerate(names)
        }

    def _entries(self, *names):
        return [{"device_name": name, "config_commands": [f"cmd {name}"]} for name in names]

    def _run(self, registry, entries, hosts, blocked=None):
        device_configs_map = {entry["device_name"]: entry["config_commands"] for entry in entries}
        return run_devices(
            registry=registry,
            device_configs_list=entries,
            device_configs_map=device_configs_map,
            hosts_data=hosts,
            blocked_commands_map=blocked or {},
            capability="execute_config",
            echo_field="config_commands",
            console_host_default="192.168.1.3",
        )

    def test_success_entry_shape_and_target(self):
        registry, calls = self._registry_with_stub()
        hosts = self._hosts(["R1"])
        hosts["R1"]["username"] = "admin"
        hosts["R1"]["password"] = "pw"

        results = self._run(registry, self._entries("R1"), hosts)

        assert results == [{"device_name": "R1", "status": "success", "output": "out", "config_commands": ["cmd R1"]}]
        target, commands = calls[0]
        assert (target.device_name, target.console_host, target.console_port) == ("R1", "10.0.0.1", 5000)
        assert (target.device_type, target.username, target.password) == ("cisco_ios_telnet", "admin", "pw")
        assert commands == ["cmd R1"]

    def test_console_host_falls_back_to_default(self):
        registry, calls = self._registry_with_stub()
        hosts = self._hosts(["R1"])
        del hosts["R1"]["hostname"]  # unpinned node: group default applies

        self._run(registry, self._entries("R1"), hosts)

        assert calls[0][0].console_host == "192.168.1.3"

    def test_dispatch_miss_is_clean_per_device_error(self):
        registry, calls = self._registry_with_stub()
        hosts = self._hosts(["R1"], device_type="gns3_nokia_srl_telnet")  # no module registered

        results = self._run(registry, self._entries("R1"), hosts)

        assert results[0]["status"] == "failed"
        assert "no executor module registered for device type 'gns3_nokia_srl_telnet'" in results[0]["error"]
        assert calls == []

    def test_preparation_error_entry(self):
        registry, calls = self._registry_with_stub()
        hosts = {"R1": {"error": "no device type found"}}

        results = self._run(registry, self._entries("R1"), hosts)

        assert results == [{"device_name": "R1", "status": "failed", "error": "no device type found"}]
        assert calls == []

    def test_missing_in_topology_entry(self):
        registry, calls = self._registry_with_stub()

        results = self._run(registry, self._entries("R9"), {})

        assert results[0]["status"] == "failed"
        assert "not found in topology or missing console_port" in results[0]["error"]
        assert calls == []

    def test_missing_device_type_entry(self):
        registry, calls = self._registry_with_stub()
        hosts = {"R1": {"port": 5000}}  # funnel can no longer resolve a type

        results = self._run(registry, self._entries("R1"), hosts)

        assert results[0]["status"] == "failed"
        assert "no device type found" in results[0]["error"]
        assert calls == []

    def test_partial_success_when_commands_were_blocked(self):
        registry, calls = self._registry_with_stub()
        blocked = {"R1": {"debug all": "matched forbidden pattern"}}

        results = self._run(registry, self._entries("R1"), self._hosts(["R1"]), blocked=blocked)

        assert results[0]["status"] == "partial_success"
        assert results[0]["blocked_commands"] == ["debug all"]
        assert results[0]["blocked_info"] == blocked["R1"]

    def test_empty_commands_short_circuits_without_touching_the_device(self):
        # all commands filtered away (or none given): the old runners
        # short-circuited here — no console session, no empty commit on a
        # commit-model device
        registry, calls = self._registry_with_stub()

        results = self._run(registry, [{"device_name": "R1", "config_commands": []}], self._hosts(["R1"]))

        assert results == [
            {
                "device_name": "R1",
                "status": "success",
                "output": "No configuration commands to execute",
                "config_commands": [],
            }
        ]
        assert calls == []

    def test_empty_show_commands_use_the_diagnostic_text(self):
        registry = ExecutorRegistry()
        show_called = []
        m = types.ModuleType("stub_show")
        m.DEVICE_TYPES = ["cisco_ios_telnet"]
        m.DESCRIPTION = "stub"

        def execute_show(device, commands):
            show_called.append(device)
            return {"device_name": device.device_name, "status": "success", "result": "out"}

        m.execute_show = execute_show
        registry.register(m)

        results = run_devices(
            registry=registry,
            device_configs_list=[{"device_name": "R1", "commands": []}],
            device_configs_map={"R1": []},
            hosts_data=self._hosts(["R1"]),
            blocked_commands_map={},
            capability="execute_show",
            echo_field="diagnostic_commands",
            console_host_default="192.168.1.3",
        )

        assert results[0]["output"] == "No diagnostic commands to execute"
        assert show_called == []

    def test_all_commands_blocked_is_a_no_op_partial_success(self):
        # every command filtered away by the runner's filter (the map the
        # tools pass in already reflects the filtering): the device reports
        # the blocked list and nothing else — a module invocation would only
        # open a session to commit nothing
        registry, calls = self._registry_with_stub()
        blocked = {"R1": {"debug all": "matched forbidden pattern"}}

        results = self._run(
            registry, [{"device_name": "R1", "config_commands": []}], self._hosts(["R1"]), blocked=blocked
        )

        assert results[0]["status"] == "partial_success"
        assert results[0]["output"] == "No configuration commands to execute"
        assert results[0]["blocked_commands"] == ["debug all"]
        assert calls == []

    def test_devices_run_concurrently_not_serially(self):
        # dispatch must not block on the previous device: both invocations
        # hold a two-party barrier simultaneously. Serial execution cannot
        # pass — the first waiter would break the barrier on timeout.
        registry = ExecutorRegistry()
        barrier = threading.Barrier(2, timeout=5)
        m = types.ModuleType("stub_barrier")
        m.DEVICE_TYPES = ["cisco_ios_telnet"]
        m.DESCRIPTION = "stub"

        def execute_config(device, commands):
            barrier.wait()
            return {"device_name": device.device_name, "status": "success", "result": "out"}

        m.execute_config = execute_config
        registry.register(m)

        results = self._run(registry, self._entries("R1", "R2"), self._hosts(["R1", "R2"]))

        assert [entry["status"] for entry in results] == ["success", "success"]

    def test_results_stay_in_dispatch_order_when_completion_reverses(self):
        registry = ExecutorRegistry()
        m = types.ModuleType("stub_slow_first")
        m.DEVICE_TYPES = ["cisco_ios_telnet"]
        m.DESCRIPTION = "stub"

        def execute_config(device, commands):
            if device.device_name == "R1":
                import time

                time.sleep(0.2)  # first dispatched, last completed
            return {"device_name": device.device_name, "status": "success", "result": device.device_name}

        m.execute_config = execute_config
        registry.register(m)

        results = self._run(registry, self._entries("R1", "R2"), self._hosts(["R1", "R2"]))

        assert [entry["output"] for entry in results] == ["R1", "R2"]

    def test_escaping_module_exception_is_contained_in_the_device_entry(self):
        # modules report failures in-band; an escaping exception (a module
        # contract breach) must fail only its own device, not the batch
        registry = ExecutorRegistry()
        m = types.ModuleType("stub_boom")
        m.DEVICE_TYPES = ["cisco_ios_telnet"]
        m.DESCRIPTION = "stub"

        def execute_config(device, commands):
            if device.device_name == "R1":
                raise RuntimeError("contract breach")
            return {"device_name": device.device_name, "status": "success", "result": "out"}

        m.execute_config = execute_config
        registry.register(m)

        results = self._run(registry, self._entries("R1", "R2"), self._hosts(["R1", "R2"]))

        assert results[0]["status"] == "failed"
        assert "contract breach" in results[0]["error"]
        assert results[1]["status"] == "success"


class TestBaseRunRetry:
    """base.run's single retry: the nornir runners retried every failed
    task once (IOSv L2's delayed '#' prompt); ReadTimeout stays exempt."""

    def _device(self) -> base.DeviceTarget:
        return base.DeviceTarget(
            device_name="R1", console_host="127.0.0.1", console_port=5000, device_type="cisco_ios_telnet"
        )

    def test_transient_failure_is_retried_on_the_same_session(self, monkeypatch):
        conn = MagicMock()
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)
        attempts = []

        def flaky(op_conn):
            attempts.append(op_conn)
            if len(attempts) == 1:
                raise RuntimeError("prompt detection failed")
            return "recovered"

        entry = base.run(self._device(), flaky)

        assert entry == {"device_name": "R1", "status": "success", "result": "recovered"}
        assert attempts == [conn, conn]  # retried on the SAME connection
        conn.disconnect.assert_called_once()

    def test_read_timeout_is_not_retried(self, monkeypatch):
        from netmiko.exceptions import ReadTimeout

        conn = MagicMock()
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)
        attempts = []

        def stuck(op_conn):
            attempts.append(op_conn)
            raise ReadTimeout("session stuck")

        entry = base.run(self._device(), stuck)

        assert entry["status"] == "failed"
        assert len(attempts) == 1  # no second attempt: it would double the wait
        conn.disconnect.assert_called_once()

    def test_persistent_failure_reports_failed_after_the_single_retry(self, monkeypatch):
        conn = MagicMock()
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)
        attempts = []

        def always_fails(op_conn):
            attempts.append(op_conn)
            raise RuntimeError("still broken")

        entry = base.run(self._device(), always_fails)

        assert entry["status"] == "failed"
        assert "still broken" in entry["error"]
        assert len(attempts) == 2  # exactly one retry
        conn.disconnect.assert_called_once()

    def test_retry_once_disabled_fails_without_a_second_attempt(self, monkeypatch):
        conn = MagicMock()
        monkeypatch.setattr(base, "connect", lambda device, **extra: conn)
        attempts = []

        def always_fails(op_conn):
            attempts.append(op_conn)
            raise RuntimeError("no retry wanted")

        entry = base.run(self._device(), always_fails, retry_once=False)

        assert entry["status"] == "failed"
        assert len(attempts) == 1
