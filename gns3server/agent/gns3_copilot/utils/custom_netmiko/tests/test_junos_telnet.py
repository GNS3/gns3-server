#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# GNS3-Copilot - AI-powered Network Lab Assistant for GNS3
#
# Unit test script for custom Netmiko GNS3JuniperTelnet driver
#

"""
Unit test script for GNS3JuniperTelnet custom device driver.

This script tests:
1. Device type registration
2. Inheritance from JuniperBase
3. Login state machine (mocked channel: bootstrap prompt / getty login /
   password / auth failure paths)
4. Junos methods inherited from JuniperBase

Run with: python -m pytest gns3server/agent/gns3_copilot/utils/custom_netmiko/tests/test_junos_telnet.py
"""

import unittest
from unittest.mock import Mock, patch

from gns3server.agent.gns3_copilot.utils.custom_netmiko import junos_telnet

MODULE_PATH = "gns3server.agent.gns3_copilot.utils.custom_netmiko.junos_telnet"


class TestGNS3JuniperTelnetDriver(unittest.TestCase):
    """Test suite for GNS3JuniperTelnet custom driver."""

    @classmethod
    def setUpClass(cls):
        """Set up test fixtures - import and register custom driver."""
        cls.junos_telnet = junos_telnet
        cls.GNS3JuniperTelnet = junos_telnet.GNS3JuniperTelnet

    def test_device_type_registered(self):
        """Test that gns3_cjunos_telnet is registered in Netmiko."""
        from netmiko.ssh_dispatcher import CLASS_MAPPER, CLASS_MAPPER_BASE

        # Check CLASS_MAPPER
        self.assertIn("gns3_cjunos_telnet", CLASS_MAPPER)
        registered_class = CLASS_MAPPER["gns3_cjunos_telnet"]
        self.assertEqual(registered_class.__name__, self.GNS3JuniperTelnet.__name__)

        # Check CLASS_MAPPER_BASE
        self.assertIn("gns3_cjunos_telnet", CLASS_MAPPER_BASE)
        registered_class_base = CLASS_MAPPER_BASE["gns3_cjunos_telnet"]
        self.assertEqual(registered_class_base.__name__, self.GNS3JuniperTelnet.__name__)

    def test_inheritance_from_juniper_base(self):
        """Test that GNS3JuniperTelnet inherits from JuniperBase."""
        from netmiko.juniper.juniper import JuniperBase

        self.assertTrue(issubclass(self.GNS3JuniperTelnet, JuniperBase))

    def test_junos_base_methods_available(self):
        """Test that Junos-specific methods are inherited from JuniperBase."""
        junos_methods = [
            "session_preparation",
            "enter_cli_mode",
            "config_mode",
            "check_config_mode",
            "exit_config_mode",
            "commit",
            "send_command",
            "disable_paging",
        ]

        for method_name in junos_methods:
            self.assertTrue(
                hasattr(self.GNS3JuniperTelnet, method_name),
                f"Method {method_name} not found in GNS3JuniperTelnet",
            )

    def test_connect_handler_accepts_device_type(self):
        """Test that ConnectHandler accepts gns3_cjunos_telnet as telnet type."""
        from netmiko.ssh_dispatcher import CLASS_MAPPER

        platforms = list(CLASS_MAPPER.keys())
        self.assertIn("gns3_cjunos_telnet", platforms)

        telnet_platforms = [x for x in platforms if "telnet" in x]
        self.assertIn("gns3_cjunos_telnet", telnet_platforms)

    def test_default_enter_parameter(self):
        """Test that default_enter is set to \\r\\n for telnet."""
        import inspect

        init_source = inspect.getsource(self.GNS3JuniperTelnet.__init__)
        self.assertIn("default_enter", init_source)
        self.assertIn("\\r\\n", init_source)


class TestGNS3JuniperTelnetLogin(unittest.TestCase):
    """Login state machine tests (mocked channel)."""

    @classmethod
    def setUpClass(cls):
        cls.GNS3JuniperTelnet = junos_telnet.GNS3JuniperTelnet

    def _make_instance(self, chunks):
        """
        Build a bare instance whose read_channel() replays ``chunks``
        (one entry per poll iteration, empty string afterwards).
        """
        instance = self.GNS3JuniperTelnet.__new__(self.GNS3JuniperTelnet)
        instance.host = "127.0.0.1"
        instance.username = "root"
        instance.password = "admin@123"  # noqa: S105 -- dummy lab credential
        instance.RETURN = "\r\n"
        instance.global_delay_factor = 1.0
        instance.fast_cli = False
        instance.select_delay_factor = lambda x: x

        replay = list(chunks)
        instance.read_channel = lambda: replay.pop(0) if replay else ""
        instance.write_channel = Mock()
        return instance

    def test_login_bootstrap_prompt(self):
        """Console already at Junos CLI prompt (bootstrap): no credentials sent."""
        instance = self.GNS3JuniperTelnet.__new__(self.GNS3JuniperTelnet)
        instance.host = "127.0.0.1"
        instance.username = "root"
        instance.password = "admin@123"  # noqa: S105 -- dummy lab credential
        instance.RETURN = "\r\n"
        instance.global_delay_factor = 1.0
        chunks = ["\r\nroot@re0> ", "", ""]
        replay = list(chunks)
        instance.read_channel = lambda: replay.pop(0) if replay else ""
        writes = []

        def _write(data):
            writes.append(data)

        instance.write_channel = Mock(side_effect=_write)
        instance.select_delay_factor = lambda x: x
        instance.fast_cli = False

        # Patch time.sleep via max_loops=1 path: prompt matches on first poll
        with patch(f"{MODULE_PATH}.time.sleep"):
            out = instance.telnet_login(max_loops=5)

        self.assertIn("root@re0>", out)
        # No username/password write should have happened
        self.assertNotIn("admin@123", "".join(writes))

    def test_login_getty_flow(self):
        """Getty login: -> Password: -> prompt: username+password sent once."""
        instance = self._make_instance(
            [
                "\r\nre0 login: ",
                "root\r\nPassword: ",
                "\r\nroot@re0> ",
            ]
        )

        with patch(f"{MODULE_PATH}.time.sleep"):
            out = instance.telnet_login(max_loops=10)

        self.assertIn("root@re0>", out)
        sent = instance.write_channel.call_args_list
        sent_data = [call.args[0] for call in sent if call.args]
        self.assertIn("root\r\n", sent_data)
        self.assertIn("admin@123\r\n", sent_data)

    def test_login_console_closed_raises_connection_error(self):
        """Console bridge gone (node booting/recycling): the poke write hits
        BrokenPipeError on the half-closed socket and must surface as a
        NetmikoTimeoutException with the node-state hint, not a raw errno."""
        from netmiko.exceptions import NetmikoTimeoutException

        # reads replay nothing: the dead console looks "silent"
        instance = self._make_instance([])
        instance.write_channel = Mock(side_effect=BrokenPipeError(32, "Broken pipe"))

        with patch(f"{MODULE_PATH}.time.sleep"):
            with self.assertRaises(NetmikoTimeoutException) as ctx:
                instance.telnet_login(max_loops=5)

        self.assertIn("closed during login", str(ctx.exception))
        self.assertIn("node running", str(ctx.exception))

    def test_login_read_eof_raises_connection_error(self):
        """telnetlib raises EOFError once the connection is closed; the
        login loop must not swallow it as silence."""
        from netmiko.exceptions import NetmikoTimeoutException

        instance = self._make_instance([])
        instance.read_channel = Mock(side_effect=EOFError)

        with self.assertRaises(NetmikoTimeoutException):
            instance.telnet_login(max_loops=5)

    def test_login_auth_failure_raises(self):
        """Two 'Login incorrect' cycles raise NetmikoAuthenticationException."""
        from netmiko.exceptions import NetmikoAuthenticationException

        instance = self._make_instance(
            [
                "\r\nre0 login: ",
                "Password: \r\nLogin incorrect\r\nre0 login: ",
                "Password: \r\nLogin incorrect\r\nre0 login: ",
            ]
        )

        with patch(f"{MODULE_PATH}.time.sleep"):
            with self.assertRaises(NetmikoAuthenticationException):
                instance.telnet_login(max_loops=20)

    def test_login_no_username_configured(self):
        """Getty prompt with no username configured raises auth exception."""
        from netmiko.exceptions import NetmikoAuthenticationException

        instance = self._make_instance(["\r\nre0 login: "])
        instance.username = ""

        with patch(f"{MODULE_PATH}.time.sleep"):
            with self.assertRaises(NetmikoAuthenticationException):
                instance.telnet_login(max_loops=10)

    def test_login_shell_prompt_accepted(self):
        """FreeBSD shell prompt (% at line end) is accepted as logged-in."""
        instance = self._make_instance(["\r\nroot@re0:~ % ", ""])

        with patch(f"{MODULE_PATH}.time.sleep"):
            out = instance.telnet_login(max_loops=5)

        self.assertIn("%", out)

    def test_mgd_not_ready_messages_skipped(self):
        """Transient 'System is not yet ready' messages keep the loop polling."""
        instance = self._make_instance(
            [
                "\r\nSystem is not yet ready... ",
                "System is not yet ready...\r\n",
                "\r\nroot@re0> ",
            ]
        )

        with patch(f"{MODULE_PATH}.time.sleep"):
            out = instance.telnet_login(max_loops=10)

        self.assertIn("root@re0>", out)

    def test_poll_pacing_fixed_not_delay_factor_scaled(self):
        """netmiko 4.x normalizes delay_factor (1.0 -> 0.1 internally); the
        poll cadence must stay at the explicit 0.5s, not 0.5*delay_factor
        (the 50ms collapse killed cold-idle getty logins)."""
        instance = self.GNS3JuniperTelnet.__new__(self.GNS3JuniperTelnet)
        instance.host = "127.0.0.1"
        instance.username = "root"
        instance.password = "admin@123"  # noqa: S105 -- dummy lab credential
        instance.RETURN = "\r\n"
        instance.global_delay_factor = 1.0
        instance.fast_cli = False
        # Normalized value, as netmiko 4.x select_delay_factor returns it
        instance.select_delay_factor = lambda x: 0.1

        replay = [""] * 5 + ["\r\nroot@re0> ", ""]
        instance.read_channel = lambda: replay.pop(0) if replay else ""
        instance.write_channel = Mock()

        sleeps = []

        def _record_sleep(seconds):
            sleeps.append(seconds)

        with patch(f"{MODULE_PATH}.time.sleep", side_effect=_record_sleep):
            out = instance.telnet_login()

        self.assertIn("root@re0>", out)
        self.assertTrue(sleeps, "login loop never slept")
        self.assertTrue(all(s == 0.5 for s in sleeps), sleeps)


class TestGNS3JuniperTelnetSessionPrep(unittest.TestCase):
    """session_preparation config-mode escape tests (mocked channel)."""

    @classmethod
    def setUpClass(cls):
        cls.GNS3JuniperTelnet = junos_telnet.GNS3JuniperTelnet

    def _make(self, in_config_mode):
        instance = self.GNS3JuniperTelnet.__new__(self.GNS3JuniperTelnet)
        instance._test_channel_read = Mock()
        instance.enter_cli_mode = Mock()
        instance.check_config_mode = Mock(return_value=in_config_mode)
        instance.exit_config_mode = Mock()
        instance.set_terminal_width = Mock()
        instance.disable_paging = Mock()
        instance.set_base_prompt = Mock()
        return instance

    def test_escapes_leftover_config_mode(self):
        """Console left in [edit] by a previous session -> exit first."""
        instance = self._make(in_config_mode=True)
        instance.session_preparation()
        instance.exit_config_mode.assert_called_once()
        # CLI prep still ran after the escape
        instance.set_base_prompt.assert_called_once()

    def test_normal_operational_state_untouched(self):
        """Console already operational -> no exit_config_mode call."""
        instance = self._make(in_config_mode=False)
        instance.session_preparation()
        instance.exit_config_mode.assert_not_called()
        instance.set_base_prompt.assert_called_once()


class TestGNS3JuniperTelnetCommit(unittest.TestCase):
    """Timing-based commit override tests (mocked channel)."""

    @classmethod
    def setUpClass(cls):
        cls.GNS3JuniperTelnet = junos_telnet.GNS3JuniperTelnet

    def _make(self, readback):
        """Bare instance with config_mode/write_channel/read_channel_timing mocked."""
        instance = self.GNS3JuniperTelnet.__new__(self.GNS3JuniperTelnet)
        instance.RETURN = "\r\n"
        instance.config_mode = Mock(return_value="")
        instance.write_channel = Mock()
        instance.read_channel_timing = Mock(return_value=readback)
        return instance

    def test_commit_complete_passes(self):
        """'commit complete' in readback -> returns output, no raise."""
        instance = self._make("commit complete\n\n[edit]\nadmin@re0# \n")
        out = instance.commit()
        self.assertIn("commit complete", out)
        instance.write_channel.assert_called_once_with("commit\r\n")

    def test_commit_race_output_still_verified(self):
        """Echo-only readback (the slow-console race) -> ValueError raised."""
        instance = self._make("commit\n\n[edit]\nadmin@re0# commit \n")
        with self.assertRaises(ValueError):
            instance.commit()

    def test_commit_failure_raises(self):
        """Device commit error -> ValueError with the device text."""
        instance = self._make("error: configuration check-out failed\n")
        with self.assertRaises(ValueError) as ctx:
            instance.commit()
        self.assertIn("configuration check-out failed", str(ctx.exception))

    def test_commit_marker_arrives_late(self):
        """mgd busy: first reads return quiet/echo only, marker arrives later
        -> keep polling until it shows up (no false negative)."""
        instance = self.GNS3JuniperTelnet.__new__(self.GNS3JuniperTelnet)
        instance.RETURN = "\r\n"
        instance.config_mode = Mock(return_value="")
        instance.write_channel = Mock()
        reads = iter(["commit\n\n[edit]\nadmin@re0# ", "", "commit complete\n\n[edit]\n"])
        instance.read_channel_timing = lambda **kw: next(reads, "commit complete")

        with patch(f"{MODULE_PATH}.time.sleep"):
            out = instance.commit()

        self.assertIn("commit complete", out)

    def test_commit_check_uses_marker(self):
        """commit check -> sends 'commit check', validates check marker."""
        instance = self._make("configuration check succeeds\n")
        out = instance.commit(check=True)
        self.assertIn("configuration check succeeds", out)
        instance.write_channel.assert_called_once_with("commit check\r\n")

    def test_commit_comment_quoted(self):
        """commit with comment -> comment wrapped in double quotes."""
        instance = self._make("commit complete\n")
        instance.commit(comment="demo run")
        instance.write_channel.assert_called_once_with('commit comment "demo run"\r\n')


def run_tests():
    """Run all tests and print results."""
    # Create test suite
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()

    # Add test cases
    suite.addTests(loader.loadTestsFromTestCase(TestGNS3JuniperTelnetDriver))
    suite.addTests(loader.loadTestsFromTestCase(TestGNS3JuniperTelnetLogin))
    suite.addTests(loader.loadTestsFromTestCase(TestGNS3JuniperTelnetSessionPrep))
    suite.addTests(loader.loadTestsFromTestCase(TestGNS3JuniperTelnetCommit))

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
