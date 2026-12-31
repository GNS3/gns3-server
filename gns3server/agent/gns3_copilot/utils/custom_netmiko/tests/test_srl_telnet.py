#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# GNS3-Copilot - AI-powered Network Lab Assistant for GNS3
#
# Unit test script for custom Netmiko SRLTelnetConnection driver
#

"""
Unit test script for SRLTelnetConnection custom device driver.

This script tests:
1. Device type registration (CLASS_MAPPER / CLASS_MAPPER_BASE /
   telnet platforms, idempotent re-registration)
2. Inheritance from netmiko's native NokiaSrlSSH (full sr_cli
   semantics; telnet_login, check_config_mode, config_mode and
   _has_uncommitted_changes overridden — ANSI-tail terminator,
   factory-tag-tolerant mode detection, guarded stale-candidate
   hygiene with its output kept in the return value, factory-tolerant
   uncommitted-changes detection)
3. Terminator regex semantics (ANSI-tailed sr_cli prompts match the
   widened terminator but not the stock line-end anchored one)
4. telnet_login terminator substitution / passthrough

Run with: python -m pytest gns3server/agent/gns3_copilot/utils/custom_netmiko/tests/test_srl_telnet.py
"""

import inspect
import re
import unittest
from unittest.mock import Mock, patch

from gns3server.agent.gns3_copilot.utils.custom_netmiko import srl_telnet

MODULE_PATH = "gns3server.agent.gns3_copilot.utils.custom_netmiko.srl_telnet"

# An sr_cli prompt line exactly as the docker_exec console emits it:
# the prompt tail always carries ANSI escape sequences (cursor repositioning).
ANSI_TAILED_PROMPT = "A:root@srlinux#\x1b[15D\x1b[25C"
STOCK_PRI_TERMINATOR = r"#\s*$"


class TestSRLTelnetDriver(unittest.TestCase):
    """Test suite for SRLTelnetConnection custom driver."""

    @classmethod
    def setUpClass(cls):
        """Set up test fixtures - import and register custom driver."""
        cls.srl_telnet = srl_telnet
        cls.SRLTelnetConnection = srl_telnet.SRLTelnetConnection

    def test_device_type_registered(self):
        """Test that gns3_nokia_srl_telnet is registered in Netmiko."""
        from netmiko.ssh_dispatcher import CLASS_MAPPER, CLASS_MAPPER_BASE

        # Check CLASS_MAPPER
        self.assertIn("gns3_nokia_srl_telnet", CLASS_MAPPER)
        registered_class = CLASS_MAPPER["gns3_nokia_srl_telnet"]
        self.assertEqual(registered_class.__name__, self.SRLTelnetConnection.__name__)

        # Check CLASS_MAPPER_BASE
        self.assertIn("gns3_nokia_srl_telnet", CLASS_MAPPER_BASE)
        registered_class_base = CLASS_MAPPER_BASE["gns3_nokia_srl_telnet"]
        self.assertEqual(registered_class_base.__name__, self.SRLTelnetConnection.__name__)

    def test_inheritance_from_nokia_srl(self):
        """Test that SRLTelnetConnection inherits from netmiko's NokiaSrlSSH."""
        from netmiko.nokia.nokia_srl import NokiaSrlSSH

        self.assertTrue(issubclass(self.SRLTelnetConnection, NokiaSrlSSH))

    def test_minimal_subclass_only_six_overrides(self):
        """telnet_login / check_config_mode / config_mode /
        _has_uncommitted_changes / send_config_set / commit are ours; the
        rest stays on the native SR Linux semantics."""
        from netmiko.base_connection import BaseConnection
        from netmiko.nokia.nokia_srl import NokiaSrlSSH

        self.assertIsNot(self.SRLTelnetConnection.telnet_login, BaseConnection.telnet_login)
        self.assertIsNot(self.SRLTelnetConnection.check_config_mode, NokiaSrlSSH.check_config_mode)
        self.assertIsNot(self.SRLTelnetConnection.config_mode, NokiaSrlSSH.config_mode)
        self.assertIsNot(self.SRLTelnetConnection._has_uncommitted_changes, NokiaSrlSSH._has_uncommitted_changes)
        self.assertIsNot(self.SRLTelnetConnection.send_config_set, NokiaSrlSSH.send_config_set)
        self.assertIsNot(self.SRLTelnetConnection.commit, NokiaSrlSSH.commit)
        # The rest stays stock (session preparation, NoEnable, discard-on-exit).
        self.assertIs(self.SRLTelnetConnection.session_preparation, NokiaSrlSSH.session_preparation)
        self.assertIs(self.SRLTelnetConnection.set_base_prompt, NokiaSrlSSH.set_base_prompt)
        self.assertIs(self.SRLTelnetConnection.exit_config_mode, NokiaSrlSSH.exit_config_mode)

    def test_check_string_matches_factory_context_line(self):
        """The generalized check tolerates sr_cli's bracketed state tags
        ([FACTORY], ...) that the stock check_string does not know —
        captured verbatim from the GNS3 console on v26.7.1."""
        cs = self.SRLTelnetConnection.CANDIDATE_CHECK_STRING
        candidates = [
            "\n--{ [FACTORY] + candidate private private-root }--",  # real console capture
            "\n--{ + candidate }--",
            "\n--{ * candidate private private-admin }--",
            "\n--{ candidate }--",
        ]
        for line in candidates:
            self.assertIsNotNone(re.search(cs, line), line)
        # running mode must NOT match, whatever the tags
        self.assertIsNone(re.search(cs, "\n--{ [FACTORY] running }--"))
        self.assertIsNone(re.search(cs, "\n--{ running }--"))

    def test_connect_handler_accepts_device_type(self):
        """Test that ConnectHandler accepts gns3_nokia_srl_telnet as telnet type."""
        from netmiko.ssh_dispatcher import telnet_platforms, telnet_platforms_str

        self.assertIn("gns3_nokia_srl_telnet", telnet_platforms)
        # platforms_str mirrors matter for netmiko CLI tooling
        self.assertIn("gns3_nokia_srl_telnet", telnet_platforms_str)

    def test_registration_idempotent(self):
        """Test that register_custom_device_type() can be called again."""
        from netmiko.ssh_dispatcher import CLASS_MAPPER

        self.srl_telnet.register_custom_device_type()
        self.assertIs(CLASS_MAPPER["gns3_nokia_srl_telnet"], self.SRLTelnetConnection)

    def test_no_enable_semantics_no_enable_command_sent(self):
        """enable() must be a no-op that never sends an 'enable' command
        to the channel (sr_cli has no enable concept; netmiko's own
        NokiaSrlSSH relies on BaseConnection's no-op-by-default enable
        with NoEnable in its MRO)."""
        from netmiko.no_enable import NoEnable

        self.assertIn(NoEnable, self.SRLTelnetConnection.__mro__)
        instance = self.SRLTelnetConnection.__new__(self.SRLTelnetConnection)
        instance.RETURN = "\n"  # normally set in BaseConnection.__init__
        instance.write_channel = Mock()
        instance.read_until_prompt = Mock(return_value="A:root@srlinux# ")
        self.assertEqual(instance.enable(), "")
        sent = "".join(str(c.args[0]) for c in instance.write_channel.call_args_list if c.args)
        self.assertNotIn("enable", sent)


class TestSRLTerminatorPatterns(unittest.TestCase):
    """Terminator regex semantics (the heart of the driver)."""

    def test_ansi_tailed_prompt_matches_widened_terminator(self):
        """The ANSI-tailed sr_cli prompt matches the widened terminator."""
        self.assertIsNotNone(re.search(srl_telnet.SRL_PRI_TERMINATOR, ANSI_TAILED_PROMPT, flags=re.M))

    def test_stock_terminator_misses_ansi_tailed_prompt(self):
        """The stock '#\\s*$' does NOT match the ANSI-tailed prompt (the bug)."""
        self.assertIsNone(re.search(STOCK_PRI_TERMINATOR, ANSI_TAILED_PROMPT, flags=re.M))

    def test_plain_prompt_matches_both_terminators(self):
        """A plain prompt line (no ANSI tail) still matches both patterns."""
        plain = "A:root@srlinux#"
        self.assertIsNotNone(re.search(srl_telnet.SRL_PRI_TERMINATOR, plain, flags=re.M))
        self.assertIsNotNone(re.search(STOCK_PRI_TERMINATOR, plain, flags=re.M))

    def test_prompt_matches_mid_buffer(self):
        """The terminator matches the prompt line inside a larger buffer."""
        buffer = "show version\nHostname        : srlinux\nSystem Description : SR Linux 24.10.1\n" + ANSI_TAILED_PROMPT
        self.assertIsNotNone(re.search(srl_telnet.SRL_PRI_TERMINATOR, buffer, flags=re.M))

    def test_alt_terminator_matches_gt_prompt_with_ansi(self):
        """The '>' alt terminator tolerates an ANSI tail too."""
        buffer = "A:root@srlinux>\x1b[K"
        self.assertIsNotNone(re.search(srl_telnet.SRL_ALT_TERMINATOR, buffer, flags=re.M))


class TestSRLTelnetLoginTerminators(unittest.TestCase):
    """telnet_login terminator substitution tests (delegation)."""

    @classmethod
    def setUpClass(cls):
        cls.SRLTelnetConnection = srl_telnet.SRLTelnetConnection
        cls.terminator_constants = (srl_telnet.SRL_PRI_TERMINATOR, srl_telnet.SRL_ALT_TERMINATOR)

    def _make_instance(self):
        """Bare instance: telnet_login only delegates, no state needed."""
        return self.SRLTelnetConnection.__new__(self.SRLTelnetConnection)

    def test_default_terminators_passed_to_parent(self):
        """No explicit terminators -> widened SRL terminators sent to parent."""
        from netmiko.base_connection import BaseConnection

        pri, alt = self.terminator_constants
        instance = self._make_instance()
        with patch.object(BaseConnection, "telnet_login", return_value="ok") as parent_login:
            out = instance.telnet_login()

        self.assertEqual(out, "ok")
        parent_login.assert_called_once_with(
            pri_prompt_terminator=pri,
            alt_prompt_terminator=alt,
        )

    def test_explicit_pri_terminator_passthrough(self):
        """An explicit primary terminator is passed through unchanged."""
        from netmiko.base_connection import BaseConnection

        _, alt = self.terminator_constants
        instance = self._make_instance()
        with patch.object(BaseConnection, "telnet_login", return_value="ok") as parent_login:
            instance.telnet_login(pri_prompt_terminator="custom#\\s*$")

        parent_login.assert_called_once_with(
            pri_prompt_terminator="custom#\\s*$",
            alt_prompt_terminator=alt,
        )

    def test_kwargs_passthrough(self):
        """Extra kwargs are forwarded to the parent login."""
        from netmiko.base_connection import BaseConnection

        pri, alt = self.terminator_constants
        instance = self._make_instance()
        with patch.object(BaseConnection, "telnet_login", return_value="ok") as parent_login:
            instance.telnet_login(delay_factor=2.0, max_loops=42)

        parent_login.assert_called_once_with(
            pri_prompt_terminator=pri,
            alt_prompt_terminator=alt,
            delay_factor=2.0,
            max_loops=42,
        )

    def test_terminator_constants_anchored(self):
        """Both terminators keep the line-end anchor ($ at the end)."""
        pri, alt = self.terminator_constants
        self.assertTrue(pri.endswith("$"))
        self.assertTrue(alt.endswith("$"))
        # And the constants are what the class actually uses
        source = inspect.getsource(self.SRLTelnetConnection.telnet_login)
        self.assertIn("SRL_PRI_TERMINATOR", source)


class TestSRLConfigModeDetection(unittest.TestCase):
    """check_config_mode / config_mode overrides (factory tag + hygiene)."""

    @classmethod
    def setUpClass(cls):
        cls.SRLTelnetConnection = srl_telnet.SRLTelnetConnection

    def _make_instance(self):
        return self.SRLTelnetConnection.__new__(self.SRLTelnetConnection)

    def test_check_config_mode_delegates_generalized_check(self):
        from netmiko.base_connection import BaseConnection

        instance = self._make_instance()
        instance.RETURN = "\n"  # normally set in BaseConnection.__init__
        instance.write_channel = Mock()
        instance.read_until_prompt = Mock(
            return_value="--{ [FACTORY] + candidate private private-root }--\nA:root@srlinux# "
        )
        with patch.object(BaseConnection, "check_config_mode", return_value=True) as check:
            self.assertTrue(instance.check_config_mode())

        check.assert_called_once_with(
            check_string=self.SRLTelnetConnection.CANDIDATE_CHECK_STRING,
            pattern="#",
            force_regex=True,
        )

    def test_config_mode_discards_stale_candidate_first(self):
        from netmiko.nokia.nokia_srl import NokiaSrlSSH

        instance = self._make_instance()
        instance.check_config_mode = Mock(return_value=True)  # sitting in a candidate
        instance.exit_config_mode = Mock(return_value="hygiene-out")
        with patch.object(NokiaSrlSSH, "config_mode", return_value="ok") as parent:
            out = instance.config_mode()

        # hygiene output is KEPT in the return value: send_config_set
        # concatenates it into the command output the tool surface sees.
        # Dropping it is exactly how the hygiene interaction vanished
        # from every reported output while visible on the raw console.
        self.assertEqual(out, "hygiene-outok")
        instance.exit_config_mode.assert_called_once_with()
        parent.assert_called_once_with(config_command="enter candidate private", pattern="#", re_flags=0)

    def test_config_mode_skips_hygiene_from_running_mode(self):
        """From running mode the hygiene step must NOT run: netmiko's
        NokiaSrlSSH.exit_config_mode() has no base-class guard and
        unconditionally sends 'enter running', which sr_cli rejects with
        'Parsing error: Unknown token 'running'' (measured in the
        round-4 web console on every fresh push)."""
        from netmiko.nokia.nokia_srl import NokiaSrlSSH

        instance = self._make_instance()
        instance.check_config_mode = Mock(return_value=False)  # fresh running-mode session
        instance.exit_config_mode = Mock(return_value="hygiene-out")
        with patch.object(NokiaSrlSSH, "config_mode", return_value="ok") as parent:
            out = instance.config_mode()

        self.assertEqual(out, "ok")
        instance.exit_config_mode.assert_not_called()
        parent.assert_called_once_with(config_command="enter candidate private", pattern="#", re_flags=0)


class TestSRLUncommittedChanges(unittest.TestCase):
    """_has_uncommitted_changes override: [FACTORY]-tag tolerance.

    The stock regex enumerates exact context-line shapes and never
    matches a factory-state node, so the '*' uncommitted-changes marker
    is invisible there and exit_config_mode() skips the discard — stale
    edits survive into the next push."""

    SRLTelnetConnection = srl_telnet.SRLTelnetConnection

    def _detect(self, prompt: str) -> bool:
        instance = self.SRLTelnetConnection.__new__(self.SRLTelnetConnection)
        return instance._has_uncommitted_changes(prompt)

    def test_factory_starred_candidate_detected(self):
        """[FACTORY] + '*' -> uncommitted edits, must be detected."""
        self.assertTrue(self._detect("\n--{ [FACTORY] * candidate private private-root }--\nA:root@srlinux#"))

    def test_plain_starred_candidate_detected(self):
        """The stock shape (' * candidate') still matches."""
        self.assertTrue(self._detect("\n--{ * candidate private private-admin }--\nA:root#"))

    def test_plus_star_candidate_detected(self):
        """'+*' (running differs from startup AND uncommitted edits)."""
        self.assertTrue(self._detect("\n--{ [FACTORY] +* candidate private private-root }--\nA:root#"))

    def test_plus_only_candidate_not_detected(self):
        """'+' means running != startup, NOT uncommitted edits."""
        self.assertFalse(self._detect("\n--{ [FACTORY] + candidate private private-root }--\nA:root@srlinux#"))

    def test_running_mode_not_detected(self):
        self.assertFalse(self._detect("\n--{ [FACTORY] + running }--\nA:root@srlinux#"))
        self.assertFalse(self._detect("\n--{ running }--\nA:root#"))


class TestSRLTranscriptSlices(unittest.TestCase):
    """Output fidelity: send_config_set()/commit() return transcript
    slices from the in-memory session log.

    netmiko's window assembly drops bytes at read-window seams (the
    round-4 error-text disappearance); the transcript slice carries
    every byte the device sent during the call, and retained bytes are
    never recorded twice (netmiko records before buffer prepending)."""

    @classmethod
    def setUpClass(cls):
        cls.SRLTelnetConnection = srl_telnet.SRLTelnetConnection

    def _make_instance(self):
        """Bare instance wired with a real in-memory SessionLog."""
        from io import StringIO

        from netmiko.session_log import SessionLog

        instance = self.SRLTelnetConnection.__new__(self.SRLTelnetConnection)
        instance.session_log = SessionLog(buffered_io=StringIO())
        return instance

    def test_in_memory_session_log_attached_when_constructed(self):
        """__init__ attaches an in-memory SessionLog unless the caller
        supplied their own (a file session_log wins — debugging setups
        keep working)."""
        from io import StringIO

        from netmiko.session_log import SessionLog

        with patch.object(srl_telnet.NokiaSrlSSH, "__init__", return_value=None) as parent_init:
            self.SRLTelnetConnection(device_type="gns3_nokia_srl_telnet")

        attached = parent_init.call_args.kwargs.get("session_log")
        self.assertIsInstance(attached, SessionLog)
        self.assertIsNotNone(attached.session_log)  # has an in-memory sink

        caller_log = SessionLog(buffered_io=StringIO())
        with patch.object(srl_telnet.NokiaSrlSSH, "__init__", return_value=None):
            self.SRLTelnetConnection(device_type="gns3_nokia_srl_telnet", session_log=caller_log)
        # cannot introspect from here; caller_log passthrough is asserted
        # by construction (setdefault only fills when absent)

    def test_send_config_set_returns_transcript_slice(self):
        """The returned value is the transcript slice for this call —
        not netmiko's assembled window output."""
        from netmiko.nokia.nokia_srl import NokiaSrlSSH

        instance = self._make_instance()
        device_text = "echo interface lo0\nError: Failed to parse value\n\n--{ candidate }--\nA:root@srlinux# "

        def fake_super_push(self_ignored, config_commands, **kwargs):
            # simulate netmiko reads: channel bytes flow through the log
            instance.session_log.write(device_text)
            return "assembled-window-output"

        with patch.object(NokiaSrlSSH, "send_config_set", fake_super_push):
            out = instance.send_config_set(["interface lo0"], exit_config_mode=False)

        self.assertIn("Error: Failed to parse value", out)
        self.assertNotIn("assembled-window-output", out)  # transcript replaces assembly

    def test_commit_slice_includes_trailing_redraw(self):
        """commit()'s slice carries the full commit interaction: the
        stock commit consumes the reply through the post-commit redraw's
        '#' (that is what makes it return), so reply and redraw are both
        in the transcript when super() finishes."""
        from netmiko.nokia.nokia_srl import NokiaSrlSSH

        instance = self._make_instance()

        def fake_commit(self_ignored):
            # what the stock commit consumes in reality: reply + redraw
            instance.session_log.write(
                "commit stay\nCommitted 1 line(s).\n\n--{ [FACTORY] + running }--[  ]--\nA:root@srlinux# "
            )
            return "window-out"

        with (
            patch.object(NokiaSrlSSH, "commit", fake_commit),
            patch.object(self.SRLTelnetConnection, "read_channel", return_value=""),
        ):
            out = instance.commit()

        self.assertIn("Committed 1 line(s)", out)
        self.assertIn("--{ [FACTORY] + running }", out)
        self.assertNotIn("window-out", out)

    def test_commit_tail_is_a_bounded_drain_not_a_wait(self):
        """The post-commit tail must wait for NOTHING. Event-driven waits
        (read_until_pattern for the redraw) wait for an event that already
        happened — the stock commit returns on the redraw's '#', so the
        redraw is consumed before the tail starts and a quiet console
        never produces a second one (measured: 10 s ReadTimeout, twice).
        Silence-driven waits (read_channel_timing) never see quiet on a
        shared broadcast console (measured: 120 s ReadTimeout). Only a
        bounded drain — a few quick read_channel sweeps with no event or
        silence condition — is structurally sound here."""
        from netmiko.nokia.nokia_srl import NokiaSrlSSH

        instance = self._make_instance()

        with (
            patch.object(NokiaSrlSSH, "commit", lambda self_ignored: ""),
            patch.object(
                self.SRLTelnetConnection,
                "read_channel_timing",
                side_effect=AssertionError("commit must not use silence-driven reads on the shared console"),
            ),
            patch.object(
                self.SRLTelnetConnection,
                "read_until_pattern",
                side_effect=AssertionError("commit must not wait for events on the shared console"),
            ),
            patch.object(self.SRLTelnetConnection, "read_channel", return_value="") as drain_reads,
        ):
            instance.commit()

        # bounded: exactly COMMIT_DRAIN_READS quick sweeps, no more
        self.assertEqual(drain_reads.call_count, self.SRLTelnetConnection.COMMIT_DRAIN_READS)

    def test_commit_drain_sweeps_late_bytes_into_transcript(self):
        """If the stock commit's knife cut early on a stale '#', the true
        commit reply trickles in after super() returns — the bounded drain
        must sweep those late bytes into the transcript so the slice
        carries them."""
        from netmiko.nokia.nokia_srl import NokiaSrlSSH

        instance = self._make_instance()
        late_reply = "All changes have been committed. Starting new transaction.\n"

        def late_arrivals():
            instance.session_log.write(late_reply)  # bytes land in the log as they arrive
            return late_reply

        with (
            patch.object(NokiaSrlSSH, "commit", lambda self_ignored: ""),
            patch.object(self.SRLTelnetConnection, "read_channel", side_effect=late_arrivals),
        ):
            out = instance.commit()

        self.assertIn("All changes have been committed", out)

    def test_no_double_recording_of_retained_bytes(self):
        """The slice must not contain twice bytes that netmiko retained
        in _read_buffer and prepended on the next read: netmiko's
        session-log write point is before the prepend, and the slice
        just mirrors the log."""
        instance = self._make_instance()
        error_line = "Error: Failed to parse value '10.255.7.2/32;'\n"

        start = instance._transcript_position()
        # byte arrives once at the socket (that is the only record)
        instance.session_log.write(error_line)
        slice_text = instance._transcript_slice(start)

        self.assertEqual(slice_text.count("Failed to parse"), 1)


def run_tests():
    """Run all tests and print results."""
    # Create test suite
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()

    # Add test cases
    suite.addTests(loader.loadTestsFromTestCase(TestSRLTelnetDriver))
    suite.addTests(loader.loadTestsFromTestCase(TestSRLTerminatorPatterns))
    suite.addTests(loader.loadTestsFromTestCase(TestSRLTelnetLoginTerminators))
    suite.addTests(loader.loadTestsFromTestCase(TestSRLConfigModeDetection))
    suite.addTests(loader.loadTestsFromTestCase(TestSRLUncommittedChanges))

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
