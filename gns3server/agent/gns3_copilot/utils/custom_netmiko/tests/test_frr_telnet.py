#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# GNS3-Copilot - AI-powered Network Lab Assistant for GNS3
#
# Unit test script for custom Netmiko GNS3FrrTelnet driver
#

"""
Unit test script for GNS3FrrTelnet custom device driver.

This script tests:
1. Device type registration (CLASS_MAPPER / CLASS_MAPPER_BASE /
   telnet platforms, idempotent re-registration)
2. Inheritance from netmiko's native CiscoIosTelnet (minimal subclass:
   only telnet_login and cleanup overridden)
3. The telnet_login vtysh anchor: a shell-shaped console prompt is
   healed by re-entering vtysh; a console that stays shell-shaped
   fails cleanly instead of feeding commands to the shell
4. cleanup behavior: disconnect never sends the stock logout 'exit'
   (in vtysh it would quit the CLI back to the shell), while still
   leaving config mode when a push failed mid-way

Run with: python -m pytest gns3server/agent/gns3_copilot/utils/custom_netmiko/tests/test_frr_telnet.py
"""

import unittest
from unittest.mock import Mock, patch

from gns3server.agent.gns3_copilot.utils.custom_netmiko import frr_telnet


class TestGNS3FrrTelnetDriver(unittest.TestCase):
    """Test suite for GNS3FrrTelnet custom driver."""

    @classmethod
    def setUpClass(cls):
        """Set up test fixtures - import and register custom driver."""
        cls.frr_telnet = frr_telnet
        cls.GNS3FrrTelnet = frr_telnet.GNS3FrrTelnet

    def test_device_type_registered(self):
        """Test that gns3_frr_telnet is registered in Netmiko."""
        from netmiko.ssh_dispatcher import CLASS_MAPPER, CLASS_MAPPER_BASE

        self.assertIn("gns3_frr_telnet", CLASS_MAPPER)
        self.assertEqual(CLASS_MAPPER["gns3_frr_telnet"].__name__, self.GNS3FrrTelnet.__name__)

        self.assertIn("gns3_frr_telnet", CLASS_MAPPER_BASE)
        self.assertEqual(CLASS_MAPPER_BASE["gns3_frr_telnet"].__name__, self.GNS3FrrTelnet.__name__)

    def test_inheritance_from_cisco_ios_telnet(self):
        """Test that GNS3FrrTelnet inherits from netmiko's CiscoIosTelnet."""
        from netmiko.cisco.cisco_ios import CiscoIosTelnet

        self.assertTrue(issubclass(self.GNS3FrrTelnet, CiscoIosTelnet))

    def test_minimal_subclass_only_login_and_cleanup_overridden(self):
        """Only telnet_login and cleanup are overridden; the rest stays stock CiscoIosTelnet."""
        from netmiko.cisco.cisco_ios import CiscoIosTelnet
        from netmiko.cisco_base_connection import CiscoBaseConnection

        self.assertIsNot(self.GNS3FrrTelnet.telnet_login, CiscoBaseConnection.telnet_login)
        self.assertIsNot(self.GNS3FrrTelnet.cleanup, CiscoBaseConnection.cleanup)
        self.assertIs(self.GNS3FrrTelnet.session_preparation, CiscoIosTelnet.session_preparation)
        self.assertIs(self.GNS3FrrTelnet.config_mode, CiscoIosTelnet.config_mode)
        self.assertIs(self.GNS3FrrTelnet.exit_config_mode, CiscoIosTelnet.exit_config_mode)
        self.assertIs(self.GNS3FrrTelnet.check_config_mode, CiscoIosTelnet.check_config_mode)

    def test_connect_handler_accepts_device_type(self):
        """Test that ConnectHandler accepts gns3_frr_telnet as telnet type."""
        from netmiko.ssh_dispatcher import telnet_platforms, telnet_platforms_str

        self.assertIn("gns3_frr_telnet", telnet_platforms)
        self.assertIn("gns3_frr_telnet", telnet_platforms_str)

    def test_registration_idempotent(self):
        """Test that register_custom_device_type() can be called again."""
        from netmiko.ssh_dispatcher import CLASS_MAPPER

        self.frr_telnet.register_custom_device_type()
        self.assertIs(CLASS_MAPPER["gns3_frr_telnet"], self.GNS3FrrTelnet)


class TestVtyshPromptClassifier(unittest.TestCase):
    """The prompt shape classifier behind the login anchor."""

    @classmethod
    def setUpClass(cls):
        cls.is_vtysh = staticmethod(frr_telnet._is_vtysh_prompt)

    def test_vtysh_prompts(self):
        for prompt in ["R1#", "R1>", "R1(config)#", "R1(config-router)#", "R1(config-if-eth0)#"]:
            with self.subTest(prompt=prompt):
                self.assertTrue(self.is_vtysh(prompt))

    def test_shell_prompts(self):
        for prompt in [
            "root@R1:/#",
            "root@R1:/etc/frr#",
            "root@R1:~$",
            "bash-5.2#",
            "#",
            "$ ",
            "",
        ]:
            with self.subTest(prompt=prompt):
                self.assertFalse(self.is_vtysh(prompt))


class TestVtyshAnchor(unittest.TestCase):
    """telnet_login anchors the session: heal a shell console, fail cleanly otherwise."""

    @classmethod
    def setUpClass(cls):
        cls.GNS3FrrTelnet = frr_telnet.GNS3FrrTelnet

    def _make_instance(self, prompts):
        """Bare instance with the prompt interactions mocked; prompts is the
        sequence find_prompt() returns."""
        instance = self.GNS3FrrTelnet.__new__(self.GNS3FrrTelnet)
        instance.RETURN = "\n"  # normally set in BaseConnection.__init__
        instance.host = "127.0.0.1"
        instance.port = 5000
        instance.write_channel = Mock()
        instance.find_prompt = Mock(side_effect=prompts)
        return instance

    def test_vtysh_console_is_left_alone(self):
        """A healthy vtysh console: no anchor command is written."""
        instance = self._make_instance(["R1#", "R1(config)#"])

        instance._anchor_vtysh()

        instance.find_prompt.assert_called_once()
        instance.write_channel.assert_not_called()

    def test_shell_prompt_is_healed_back_into_vtysh(self):
        """A shell-shaped console (leftover 'exit') re-enters vtysh."""
        instance = self._make_instance(["root@R1:/#", "R1#"])

        instance._anchor_vtysh()

        sent = "".join(str(c.args[0]) for c in instance.write_channel.call_args_list if c.args)
        self.assertIn("vtysh", sent)
        self.assertEqual(instance.find_prompt.call_count, 2)

    def test_unhealable_shell_fails_cleanly(self):
        """vtysh unreachable: the connection fails instead of feeding
        config commands to the shell."""
        from netmiko.exceptions import NetmikoTimeoutException

        instance = self._make_instance(["root@R1:/#", "root@R1:/#"])

        with self.assertRaises(NetmikoTimeoutException) as ctx:
            instance._anchor_vtysh()

        self.assertIn("vtysh is not reachable", str(ctx.exception))

    def test_telnet_login_calls_the_anchor(self):
        """The anchor runs at the tail of telnet_login, before session
        preparation sends terminal width / terminal length commands."""
        from netmiko.cisco_base_connection import CiscoBaseConnection

        instance = self._make_instance([])
        instance._anchor_vtysh = Mock()
        with patch.object(CiscoBaseConnection, "telnet_login", return_value="login out") as login:
            result = instance.telnet_login()

        self.assertEqual(result, "login out")
        login.assert_called_once()
        instance._anchor_vtysh.assert_called_once()


class TestGNS3FrrCleanup(unittest.TestCase):
    """cleanup override: no logout on disconnect (vtysh must stay alive)."""

    @classmethod
    def setUpClass(cls):
        cls.GNS3FrrTelnet = frr_telnet.GNS3FrrTelnet

    def _make_instance(self, in_config_mode):
        """Bare instance with the config-mode interactions mocked."""
        instance = self.GNS3FrrTelnet.__new__(self.GNS3FrrTelnet)
        instance.RETURN = "\n"  # normally set in BaseConnection.__init__
        instance.write_channel = Mock()
        instance.check_config_mode = Mock(return_value=in_config_mode)
        instance.exit_config_mode = Mock(return_value="")
        return instance

    def test_cleanup_leaves_config_mode_but_never_logs_out(self):
        """A push that failed mid-way must not leave the console in
        (config)# — exit config mode, but never write 'exit'."""
        instance = self._make_instance(in_config_mode=True)
        instance.cleanup()

        instance.exit_config_mode.assert_called_once()
        sent = "".join(str(c.args[0]) for c in instance.write_channel.call_args_list if c.args)
        self.assertNotIn("exit", sent)

    def test_cleanup_at_operational_prompt_is_a_noop(self):
        """Already at the exec prompt: nothing written at all."""
        instance = self._make_instance(in_config_mode=False)
        instance.cleanup()

        instance.exit_config_mode.assert_not_called()
        instance.write_channel.assert_not_called()

    def test_cleanup_swallows_check_failures(self):
        """A dying session must not turn the disconnect itself into a
        new exception."""
        instance = self._make_instance(in_config_mode=True)
        instance.check_config_mode = Mock(side_effect=Exception("session dead"))
        instance.cleanup()  # must not raise


def run_tests():
    """Run all tests and print results."""
    # Create test suite
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()

    # Add test cases
    suite.addTests(loader.loadTestsFromTestCase(TestGNS3FrrTelnetDriver))
    suite.addTests(loader.loadTestsFromTestCase(TestVtyshPromptClassifier))
    suite.addTests(loader.loadTestsFromTestCase(TestVtyshAnchor))
    suite.addTests(loader.loadTestsFromTestCase(TestGNS3FrrCleanup))

    # Run tests
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    # Print summary
    print("\n" + "=" * 100)
    print("Test Summary:")
    print(f"  Run: {result.testsRun}")
    success_count = result.testsRun - len(result.failures) - len(result.errors)
    print(f"  Success: {success_count}")
    print(f"  Failed: {len(result.failures)}")
    print(f"  Errors: {len(result.errors)}")
    print("=" * 100)

    return result.wasSuccessful()


if __name__ == "__main__":
    success = run_tests()
    import sys

    sys.exit(0 if success else 1)
