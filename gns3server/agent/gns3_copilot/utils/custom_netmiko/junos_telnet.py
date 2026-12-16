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

# mypy: ignore-errors

"""
Custom Netmiko device driver for Juniper Junos devices in GNS3 emulation.

This module provides the device type 'gns3_cjunos_telnet' for Junos nodes
whose console is a telnet serial console (GNS3 docker_exec console, e.g.
cJunosEvolved containers). Netmiko's stock 'juniper_junos_telnet' expects
a single fixed login flow and fails on the two-phase console behavior of
emulated Junos Evolved nodes:

Console states handled by this driver:

1. Bootstrap state (first connect after node start): the container drops
   straight into the Junos CLI (``root@re0>``) with NO authentication.
2. Getty state (any session exited before): the console sits at a FreeBSD
   getty prompt (``re0 login:``) which needs username + password. Netmiko
   cannot distinguish a *fresh* password prompt from a rejected one here
   (no echo, no banner), so this driver tracks the getty state machine
   explicitly.
3. mgd cold start: after login the CLI may take a while to appear with
   transient "System is not yet ready..." messages; the driver keeps
   polling until a real prompt shows up.

Prompt handling (JuniperBase) is inherited unchanged from Netmiko:

* ``session_preparation`` tests for ``[%>$#]``, converts a FreeBSD shell
  (``%`` / ``root@...``) into the Junos CLI via ``enter_cli_mode()``, then
  widens the terminal (``set cli screen-width 511``), disables paging
  (``set cli screen-length 0``) and space completion
  (``set cli complete-on-space off``).
* ``config_mode`` / ``exit_config_mode`` / ``commit`` keep the Junos
  semantics (``Entering configuration mode ... #`` pattern,
  ``exit configuration-mode``, "commit complete" marker).

Device Type: gns3_cjunos_telnet
"""

import importlib
import logging
import re
import time

from netmiko.exceptions import NetmikoAuthenticationException
from netmiko.juniper.juniper import JuniperBase

from gns3server.agent.gns3_copilot.utils.custom_netmiko.console_errors import (
    console_closed_error,
    guarded_write,
)

logger = logging.getLogger(__name__)

# A logged-in prompt line: Junos CLI operational ends with '>' (root@re0>),
# config mode ends with '#', a FreeBSD shell ends with '%' or '$'.
PROMPT_PATTERN = r"[%>$#]\s*$"
# Getty prompts on the emulated console (username pre-staged variants
# like "(root@176.1.1.1) login:" included via the generic suffixes).
LOGIN_PATTERN = r"(?:ogin:|sername:)\s*$"
PASSWORD_PATTERN = r"assword:\s*$"  # noqa: S105 -- getty prompt regex, not a secret
AUTH_FAILURE_PATTERN = r"Login incorrect|Login timed out"


class GNS3JuniperTelnet(JuniperBase):
    """
    Custom Junos device driver for GNS3 telnet consoles.

    Inherits from JuniperBase for all Junos CLI semantics (prompt
    detection, shell->CLI conversion, config mode, commit). Only
    ``telnet_login`` is replaced: a state machine that walks the GNS3
    console from whatever state it is in (bootstrap CLI / getty login)
    to a logged-in prompt.
    """

    def __init__(
        self,
        *args,
        **kwargs,
    ) -> None:
        """Initialize GNS3JuniperTelnet connection."""
        # Same convention as Netmiko's JuniperTelnet: telnet line
        # termination needs CR+LF.
        default_enter = kwargs.get("default_enter")
        if default_enter is None:
            kwargs["default_enter"] = "\r\n"
        super().__init__(*args, **kwargs)

    def session_preparation(self) -> None:
        """
        Prepare the session after the connection has been established.

        Overrides JuniperBase to first ESCAPE a config mode left behind
        by a previous console session. The docker_exec console is a
        shared persistent session: the inherited
        ``_test_channel_read(r"[%>$#]")`` also matches the config-mode
        prompt tail ``[edit] ... #``, so an inherited ``[edit]`` state
        sails through prompt detection and every subsequent operational
        command (``set cli screen-width 511`` etc.) hits "syntax error".
        check_config_mode() + exit_config_mode() (auto-answers the
        uncommitted-changes confirm) bring the console back to
        operational before the CLI session prep runs.
        """
        pattern = r"[%>$#]"
        self._test_channel_read(pattern=pattern)
        self.enter_cli_mode()

        # Escape a config mode left by a previous session (shared console)
        if self.check_config_mode():
            logger.debug("GNS3 Junos: console left in config mode, exiting first")
            self.exit_config_mode()

        cmd = "set cli screen-width 511"
        self.set_terminal_width(command=cmd, pattern=r"Screen width set to")
        # Overloading disable_paging which is confusing
        self.disable_paging(
            command="set cli complete-on-space off",
            pattern=r"Disabling complete-on-space",
        )
        self.disable_paging(command="set cli screen-length 0", pattern=r"Screen length set to")
        self.set_base_prompt()

    def commit(
        self,
        confirm: bool = False,
        confirm_delay=None,
        check: bool = False,
        comment: str = "",
        and_quit: bool = False,
        read_timeout: float = 120.0,
        delay_factor=None,
    ) -> str:
        """
        Commit the candidate configuration (timing-based read).

        JuniperBase.commit() waits with expect_string
        ``(?:base_prompt|[>#]\\s*$)`` whose base_prompt alternative is
        NOT anchored — the command echo (``admin@re0# commit``) matches
        it instantly, so on a slow console the read returns before mgd
        finished and the transcript is truncated. Over docker_exec
        consoles this raced intermittently. This override keeps the
        parent's command-string construction but reads back with
        read_channel_timing (wait-for-quiet), which is echo-race free.

        The loop is a stop-reading criterion, not a verdict: reading
        ends when a terminal text shows up (the commit marker, or an
        error text), or the hard deadline passes. The returned
        transcript carries the outcome — "commit complete" or the
        device's error text — and interpreting it is the caller's
        business, exactly like any other command's output (the SR
        Linux commit() follows the same contract).
        """
        # Command-string construction mirrors JuniperBase.commit()
        command_string = "commit"
        commit_marker = "commit complete"
        if check:
            command_string = "commit check"
            commit_marker = "configuration check succeeds"
        elif confirm:
            if confirm_delay:
                command_string = "commit confirmed " + str(confirm_delay)
            else:
                command_string = "commit confirmed"
            commit_marker = "commit confirmed will be automatically rolled back in"

        if comment:
            if '"' in comment:
                raise ValueError("Invalid comment contains double quote")
            command_string += ' comment "' + comment + '"'
        if and_quit:
            command_string += " and-quit"

        output = self.config_mode()
        self.write_channel(command_string + self.RETURN)
        # Loop reads until a terminal text (the commit marker, or an
        # error text) shows up, or the hard deadline passes — a
        # stop-reading criterion, not a verdict. A single wait-for-quiet
        # read is not enough: when mgd is busy the 2s quiet window can
        # elapse BEFORE "commit complete" is printed. The transcript is
        # returned as-is either way.
        deadline = time.monotonic() + max(float(read_timeout), 60.0)
        while time.monotonic() < deadline:
            output += self.read_channel_timing(read_timeout=read_timeout, last_read=2.0)
            if commit_marker in output or re.search(r"error:", output):
                break
            time.sleep(1.0)

        return output

    def _login_write(self, data: str) -> None:
        """
        write_channel with a legible failure when the console is gone.

        A closed docker_exec console bridge keeps answering reads with
        EOF / empty data, but the first write raises BrokenPipeError.
        Without this guard the login loop reads the dead console as
        "silent", pokes it, and dies with a raw ``[Errno 32]`` that says
        nothing about the actual condition (node booting, restarting, or
        the console exec process gone).
        """
        guarded_write(self, data, vendor="Junos", device=self.host)

    def telnet_login(
        self,
        pri_prompt_terminator: str = PROMPT_PATTERN,
        alt_prompt_terminator: str = "",
        username_pattern: str = LOGIN_PATTERN,
        pwd_pattern: str = PASSWORD_PATTERN,
        delay_factor: float = 1.0,
        max_loops: int = 90,
    ) -> str:
        """
        Telnet login for GNS3 Junos consoles.

        State machine (observed on cJunosEvolved docker_exec console):

        * If the console already shows a Junos CLI / shell prompt
          (bootstrap state) the login completes immediately.
        * If the console is at the getty ``login:`` prompt the username
          is sent; at ``Password:`` the password is sent.
        * "Login incorrect" / "Login timed out" are counted; after two
          failures the connection is aborted with
          NetmikoAuthenticationException (netmiko's generic
          telnet_login cannot tell a *fresh* Password prompt from a
          rejected one on this console because the getty echoes
          nothing — that is why a state machine is used instead).
        * After credentials are accepted, mgd cold start can keep the
          console silent ("System is not yet ready...") for tens of
          seconds; the loop keeps polling until a real prompt appears.

        Args:
            pri_prompt_terminator: Logged-in prompt pattern.
            alt_prompt_terminator: Unused (signature compatibility).
            username_pattern: Getty username prompt pattern.
            pwd_pattern: Getty password prompt pattern.
            delay_factor: Unused (kept for signature compatibility; poll
                pacing is deliberately independent of it).
            max_loops: Minimum poll iterations; the actual budget is
                derived from the 240s wall-clock deadline (0.5s each).

        Returns:
            Output from the connection process.

        Raises:
            NetmikoAuthenticationException: repeated login failures, or
                a login prompt with no username configured.
        """
        output = ""
        return_msg = ""
        auth_failures = 0
        # Bounded wall-clock budget instead of trusting loop count:
        # the getty runs one login cycle per ~60s timeout when a
        # Password: prompt goes unanswered.
        deadline = time.monotonic() + 240
        password_sent = False
        # Explicit poll pacing: netmiko 4.x normalizes delay_factor (a
        # passed 1.0 becomes 0.1 internally), which collapsed the old
        # ``sleep(0.5 * delay_factor)`` to a 50 ms cadence and a ~5 s
        # total window — far too short for the cold-idle console path.
        # A fresh docker_exec attach delivers only qemu telnet
        # negotiation bytes (no scrollback replay), and the getty can
        # take tens of seconds to answer a poke with a fresh
        # ``re0 login:`` line (measured 10-40 s). The iteration budget
        # is therefore derived from the wall-clock deadline, not from
        # the caller's loop count.
        poll_interval = 0.5
        loop_budget = max(max_loops, int((deadline - time.monotonic()) / poll_interval))

        for _ in range(loop_budget):
            if time.monotonic() > deadline:
                break
            try:
                new_data = self.read_channel()
            except EOFError:
                # telnetlib raises EOFError once the connection is closed:
                # the docker_exec console bridge is gone. Swallowing it
                # would masquerade connection death as "console silent".
                raise console_closed_error("Junos", self.host) from None
            except Exception:
                new_data = ""
            if new_data:
                output += new_data
            return_msg += new_data

            recent = output[-2000:]

            if re.search(AUTH_FAILURE_PATTERN, recent):
                auth_failures += 1
                # Drop the failed cycle from the scan window so one
                # failure is only counted once; keep the last line (the
                # fresh getty prompt) for the state match below.
                lines = output.splitlines()
                output = (lines[-1] + "\n") if lines else ""
                if auth_failures >= 2:
                    raise NetmikoAuthenticationException(f"Login failed after {auth_failures} attempts: {self.host}")

            if re.search(pri_prompt_terminator, recent, flags=re.M):
                return return_msg

            if re.search(username_pattern, recent):
                if not self.username:
                    raise NetmikoAuthenticationException(
                        f"Console at getty login prompt but no username configured: {self.host}"
                    )
                logger.debug("GNS3 Junos: sending username")
                self._login_write(self.username + self.RETURN)
                # The next Password: prompt belongs to this attempt.
                password_sent = False
            elif re.search(pwd_pattern, recent) and not password_sent:
                logger.debug("GNS3 Junos: sending password")
                self._login_write((self.password or "") + self.RETURN)
                password_sent = True
            else:
                # Poke the console so a quiet bootstrap prompt shows up.
                self._login_write(self.RETURN)

            time.sleep(poll_interval)

        msg = f"Login failed (no prompt detected): {self.host}"
        raise NetmikoAuthenticationException(msg)


# Register the custom device type with Netmiko
_registered = False  # Flag to prevent duplicate registration


def register_custom_device_type() -> None:
    """
    Register the GNS3JuniperTelnet device type with Netmiko.

    This function adds 'gns3_cjunos_telnet' to Netmiko's CLASS_MAPPER
    and CLASS_MAPPER_BASE and updates the platforms lists.

    Note: This function is idempotent - multiple calls will only
    register once.
    """
    global _registered

    # Prevent duplicate registration
    if _registered:
        logger.debug("GNS3 Junos device type already registered, skipping")
        return

    sd = importlib.import_module("netmiko.ssh_dispatcher")

    # Register in both mappers
    sd.CLASS_MAPPER_BASE["gns3_cjunos_telnet"] = GNS3JuniperTelnet
    sd.CLASS_MAPPER["gns3_cjunos_telnet"] = GNS3JuniperTelnet

    # Update the static platforms lists (computed at import time)
    sd.platforms = list(sd.CLASS_MAPPER.keys())
    sd.platforms.sort()
    sd.platforms_base = list(sd.CLASS_MAPPER_BASE.keys())
    sd.platforms_base.sort()
    sd.telnet_platforms = [x for x in sd.platforms if "telnet" in x]
    sd.platforms_str = "\n" + "\n".join(sd.platforms_base)
    sd.telnet_platforms_str = "\n" + "\n".join(sd.telnet_platforms)

    # Mark as registered
    _registered = True

    logger.info("Successfully registered GNS3 Junos device type with Netmiko")


# Auto-register on import
try:
    register_custom_device_type()
except Exception as e:
    # Log but don't fail on import
    logger.warning(f"Failed to register GNS3 Junos device type: {e}", exc_info=True)
