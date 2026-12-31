#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# GNS3-Copilot - AI-powered Network Lab Assistant for GNS3
#
# Unit test script for custom Netmiko GNS3AristaTelnet driver
#

"""
Unit test script for GNS3AristaTelnet custom device driver.

This script tests:
1. Device type registration (CLASS_MAPPER / CLASS_MAPPER_BASE /
   telnet platforms, idempotent re-registration)
2. Inheritance from netmiko's native AristaTelnet (minimal subclass:
   only cleanup overridden)
3. cleanup behavior: disconnect keeps the shared Cli session logged in
   (never writes 'exit'), while still leaving config mode when a push
   failed mid-way

Run with: python -m pytest gns3server/agent/gns3_copilot/utils/custom_netmiko/tests/test_arista_telnet.py
"""

import unittest
from unittest.mock import Mock

from gns3server.agent.gns3_copilot.utils.custom_netmiko import arista_telnet


class TestGNS3AristaTelnetDriver(unittest.TestCase):
    """Test suite for GNS3AristaTelnet custom driver."""

    @classmethod
    def setUpClass(cls):
        """Set up test fixtures - import and register custom driver."""
        cls.arista_telnet = arista_telnet
        cls.GNS3AristaTelnet = arista_telnet.GNS3AristaTelnet

    def test_device_type_registered(self):
        """Test that gns3_arista_ceos_telnet is registered in Netmiko."""
        from netmiko.ssh_dispatcher import CLASS_MAPPER, CLASS_MAPPER_BASE

        self.assertIn("gns3_arista_ceos_telnet", CLASS_MAPPER)
        self.assertEqual(CLASS_MAPPER["gns3_arista_ceos_telnet"].__name__, self.GNS3AristaTelnet.__name__)

        self.assertIn("gns3_arista_ceos_telnet", CLASS_MAPPER_BASE)
        self.assertEqual(CLASS_MAPPER_BASE["gns3_arista_ceos_telnet"].__name__, self.GNS3AristaTelnet.__name__)

    def test_inheritance_from_arista_telnet(self):
        """Test that GNS3AristaTelnet inherits from netmiko's AristaTelnet."""
        from netmiko.arista.arista import AristaTelnet

        self.assertTrue(issubclass(self.GNS3AristaTelnet, AristaTelnet))

    def test_minimal_subclass_only_cleanup_overridden(self):
        """Only cleanup is overridden; the rest stays stock AristaTelnet."""
        from netmiko.arista.arista import AristaTelnet
        from netmiko.cisco_base_connection import CiscoBaseConnection

        self.assertIsNot(self.GNS3AristaTelnet.cleanup, CiscoBaseConnection.cleanup)
        self.assertIs(self.GNS3AristaTelnet.session_preparation, AristaTelnet.session_preparation)
        self.assertIs(self.GNS3AristaTelnet.config_mode, AristaTelnet.config_mode)
        self.assertIs(self.GNS3AristaTelnet.exit_config_mode, AristaTelnet.exit_config_mode)
        self.assertIs(self.GNS3AristaTelnet.check_config_mode, AristaTelnet.check_config_mode)

    def test_connect_handler_accepts_device_type(self):
        """Test that ConnectHandler accepts gns3_arista_ceos_telnet as telnet type."""
        from netmiko.ssh_dispatcher import telnet_platforms, telnet_platforms_str

        self.assertIn("gns3_arista_ceos_telnet", telnet_platforms)
        self.assertIn("gns3_arista_ceos_telnet", telnet_platforms_str)

    def test_registration_idempotent(self):
        """Test that register_custom_device_type() can be called again."""
        from netmiko.ssh_dispatcher import CLASS_MAPPER

        self.arista_telnet.register_custom_device_type()
        self.assertIs(CLASS_MAPPER["gns3_arista_ceos_telnet"], self.GNS3AristaTelnet)


class TestGNS3AristaCleanup(unittest.TestCase):
    """cleanup override: no logout on disconnect (shared console)."""

    @classmethod
    def setUpClass(cls):
        cls.GNS3AristaTelnet = arista_telnet.GNS3AristaTelnet

    def _make_instance(self, in_config_mode):
        """Bare instance with the config-mode interactions mocked."""
        instance = self.GNS3AristaTelnet.__new__(self.GNS3AristaTelnet)
        instance.RETURN = "\n"  # normally set in BaseConnection.__init__
        instance.write_channel = Mock()
        instance.check_config_mode = Mock(return_value=in_config_mode)
        instance.exit_config_mode = Mock(return_value="")
        return instance

    def test_cleanup_leaves_config_mode_but_never_logs_out(self):
        """A push that failed mid-way must not leave the shared console
        behind in (config)# — exit config mode, but never write 'exit'."""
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
        """A dying session (boot-window Cli restart) must not turn the
        disconnect itself into a new exception."""
        instance = self._make_instance(in_config_mode=True)
        instance.check_config_mode = Mock(side_effect=Exception("session dead"))
        instance.cleanup()  # must not raise


def run_tests():
    """Run all tests and print results."""
    # Create test suite
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()

    # Add test cases
    suite.addTests(loader.loadTestsFromTestCase(TestGNS3AristaTelnetDriver))
    suite.addTests(loader.loadTestsFromTestCase(TestGNS3AristaCleanup))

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
