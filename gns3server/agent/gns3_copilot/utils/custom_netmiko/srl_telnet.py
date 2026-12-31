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
Custom Netmiko device driver for Nokia SR Linux in GNS3 emulation.

This module provides the device type 'gns3_nokia_srl_telnet' for SR
Linux nodes whose console is a telnet serial console (GNS3 docker_exec
console: TCP telnet semantics, exec started on first connect, broadcast
shared between all clients, recreated after the CLI exits).

The base is netmiko's native SR Linux class (NokiaSrlSSH): it carries
the full sr_cli semantics — candidate config mode ('enter candidate
private'), 'commit stay', discard-on-exit with uncommitted-change
detection, the two-line '--{ ... }--' prompt handling, NoEnable — and
none of it is transport-specific. Netmiko ships no 'nokia_srl_telnet'
device type; that absence is the gap this driver fills, with a handful
of targeted overrides (telnet login, factory-tag-tolerant mode
detection, guarded candidate hygiene).

The login terminator matters: BaseConnection.telnet_login defaults to
``pri_prompt_terminator = r"#\\s*$"``, a line-end anchored regex,
while the sr_cli prompt tail ALWAYS carries ANSI escape sequences
(``A:root@srlinux#\\x1b[15D...``) — the ``#`` is never at end of line,
so the login loop exhausts its retries and raises
NetmikoAuthenticationException("Login failed"). This was the root
cause of a first validation round where 36 nodes x 540s all failed.

Fix: widen the terminator to ``r"#[^\\n]*$"`` — ``[^\\n]*`` absorbs the
same-line ANSI tail and re.M's ``$`` still anchors at the line end.

Device Type: gns3_nokia_srl_telnet
"""

import importlib
import logging
import re
import time
from io import StringIO

from netmiko.nokia.nokia_srl import NokiaSrlSSH
from netmiko.session_log import SessionLog

logger = logging.getLogger(__name__)

# Allow any same-line content (the ANSI escape sequence) after the '#',
# up to the line end.
SRL_PRI_TERMINATOR = r"#[^\n]*$"
SRL_ALT_TERMINATOR = r">[^\n]*$"


class SRLTelnetConnection(NokiaSrlSSH):
    """
    Custom SR Linux device driver for GNS3 telnet consoles.

    Full sr_cli semantics are inherited from NokiaSrlSSH (candidate
    config, commit stay, discard-on-exit, NoEnable, two-line prompt
    stripping). ``telnet_login`` substitutes an ANSI-tail-tolerant
    prompt terminator; ``check_config_mode`` generalizes the context-
    line detection; ``config_mode`` adds a guarded stale-candidate
    hygiene step and keeps its output in the return value;
    ``_has_uncommitted_changes`` tolerates the [FACTORY] tag.

    Output fidelity (the transcript): netmiko's own assembly drops
    bytes by design — read_until_pattern retains everything after the
    pattern match in _read_buffer (base_connection.py:751),
    check_config_mode probe reads keep only a bool, and
    command_echo_read discards everything before the command echo
    (base_connection.py:1510-1515, "Clear this out"). On this shared
    docker_exec console the resulting window alignment errors made a
    rejected config line's error text vanish from the tool output
    entirely (round-4: sr_cli printed "Error: Failed to parse value
    ..." on the console; the output had no trace). This driver keeps
    netmiko's own session_log as the source of truth — in memory, at
    netmiko's own write point (inside read_channel, BEFORE buffered
    data is prepended, so retained bytes are never recorded twice;
    base_connection.py:665-669) — and send_config_set()/commit()
    return slices of it instead of netmiko's assembled window output.
    Every byte the device sent during the interaction is therefore in
    the returned output, whatever the read windows did to it.
    """

    def __init__(self, *args, **kwargs):
        """Attach an in-memory session log (the transcript) unless the
        caller supplied their own (a file session_log wins — debugging
        setups keep working)."""
        kwargs.setdefault("session_log", SessionLog(buffered_io=StringIO()))
        super().__init__(*args, **kwargs)

    def telnet_login(
        self,
        pri_prompt_terminator: str | None = None,
        alt_prompt_terminator: str = SRL_ALT_TERMINATOR,
        **kwargs,
    ) -> str:
        """
        Telnet login for GNS3 SR Linux consoles.

        Delegates to BaseConnection with the prompt terminator widened
        so the ANSI escape sequence that always trails sr_cli prompts
        cannot defeat the line-end anchor.
        """
        return super().telnet_login(
            pri_prompt_terminator=pri_prompt_terminator or SRL_PRI_TERMINATOR,
            alt_prompt_terminator=alt_prompt_terminator,
            **kwargs,
        )

    # netmiko's check_string enumerates exact context-line shapes
    # (" " / " * " / " + " / " !+ " / " !* " / " +!* " / " +! " in front
    # of "candidate") and does not know sr_cli's "[FACTORY]" tag, so a
    # factory-state node — a fresh GNS3 lab node has never committed a
    # startup config — never matches and config_mode always raises
    # "Failed to enter configuration mode". The 'A:' prompt line is
    # identical in running and candidate mode; the '--{ ... }--' context
    # line above it is the only mode carrier, so it has to be matched
    # leniently: any context line containing 'candidate' counts.
    CANDIDATE_CHECK_STRING = r"\n--{[^\n]*\bcandidate\b"

    def check_config_mode(
        self,
        check_string: str = CANDIDATE_CHECK_STRING,
        pattern: str = "#",
        force_regex: bool = True,
    ) -> bool:
        """
        Detect candidate mode via the context line, tolerating sr_cli's
        bracketed state tags (``[FACTORY]``, ...).

        The stock NokiaSrlSSH check_string fails on factory-state nodes
        (measured on v26.7.1: ``--{ [FACTORY] + candidate private
        private-root }--`` never matched, so every config push died with
        "Failed to enter configuration mode" before sending a line).
        """
        return super().check_config_mode(
            check_string=check_string,
            pattern=pattern,
            force_regex=force_regex,
        )

    def config_mode(
        self,
        config_command: str = "enter candidate private",
        pattern: str = "#",
        re_flags: int = 0,
    ) -> str:
        """
        Enter candidate mode from a clean state.

        The docker_exec console is shared between sessions and may be
        left sitting in a stale private candidate, possibly holding
        uncommitted edits. When the session IS in a candidate,
        exit_config_mode() first discards those and returns to running,
        so every config push starts from a fresh candidate instead of
        committing stale lines together with the new ones.

        The guard matters: netmiko's NokiaSrlSSH.exit_config_mode()
        drops the base class's ``if check_config_mode()`` protection and
        unconditionally ends with ``enter running`` — which is an
        INVALID token from running mode itself ("Parsing error: Unknown
        token 'running'", measured in the round-4 web console on every
        push from a fresh running-mode session). Only exit when a
        candidate is actually active.

        The hygiene output is kept in the return value: the caller
        (netmiko's send_config_set) concatenates it into the command
        output, so the tool surface sees what the hygiene step actually
        did — discarding it here is exactly how that interaction
        vanished from every reported output while remaining visible on
        the raw console.
        """
        output = ""
        if self.check_config_mode():
            output += self.exit_config_mode()
        output += super().config_mode(config_command=config_command, pattern=pattern, re_flags=re_flags)
        return output

    # Same [FACTORY] blindness as the stock check_config_mode, in a
    # second copy of the stock regex: _has_uncommitted_changes() only
    # knows the ' / * / + / !+ / !* / +!* / +! ' context-line shapes, so
    # on a factory-state node it never sees the '*' uncommitted-changes
    # marker — exit_config_mode() then skips the discard and the stale
    # edits survive into the next push (the stale-candidate hygiene's
    # core purpose, defeated exactly where it matters). Lenient form:
    # any '--{ ... }--' context line that mentions 'candidate' AND
    # carries a '*' anywhere in the line.
    UNCOMMITTED_CHANGES_PATTERN = r"\n--{(?=[^\n]*\bcandidate\b)[^\n]*\*"

    def _has_uncommitted_changes(self, prompt: str) -> bool:
        """
        Detect uncommitted candidate edits, tolerating sr_cli's
        bracketed state tags (``[FACTORY]``, ...).
        """
        return bool(re.search(self.UNCOMMITTED_CHANGES_PATTERN, prompt))

    # --- Output fidelity: transcript slices ------------------------------
    # send_config_set()/commit() discard netmiko's assembled window output
    # and return the transcript slice for the interaction instead. The
    # slice is cut at the in-memory session log's position at method
    # entry, so the returned text is exactly what the device emitted
    # during this call, in order, with nothing lost and nothing twice
    # (netmiko records each socket byte once, before buffered data is
    # prepended — base_connection.py:665-669). SessionLog stages bytes
    # in slog_buffer and flushes them into its sink (the StringIO we
    # passed as buffered_io, reachable as session_log.session_log), so
    # the slice helpers flush first, then cut the sink.

    def _memory_sink(self):
        """The in-memory session log sink, or None when the caller
        supplied their own (e.g. a file session_log for debugging —
        slicing is impossible there, so the methods degrade to netmiko's
        stock output instead of crashing)."""
        sink = self.session_log.session_log if self.session_log else None
        return sink if hasattr(sink, "getvalue") else None

    def _transcript_slice(self, start: int, fallback: str = "") -> str:
        """Read the in-memory session log from position ``start``."""
        sink = self._memory_sink()
        if sink is None or start < 0:
            return fallback
        return sink.getvalue()[start:]

    def _transcript_position(self) -> int:
        """Current write position of the in-memory sink; -1 when the
        transcript is unavailable (caller-supplied file session_log)."""
        if self.session_log:
            self.session_log.flush()
        sink = self._memory_sink()
        return sink.tell() if sink else -1

    def send_config_set(self, config_commands=None, **kwargs) -> str:
        """Push config lines; return the transcript of the interaction.

        The stock assembled output drops bytes at window seams (see the
        class docstring); the transcript slice carries every byte the
        device sent while the lines were pushed — including error text
        that the window assembly lost.
        """
        start = self._transcript_position()
        output = super().send_config_set(config_commands=config_commands, **kwargs)
        return self._transcript_slice(start, fallback=output)

    # Post-commit tail: NO event or silence condition survives on this
    # console — both were measured to failure. Waiting for the redraw
    # (read_until_pattern) waits for an event that ALREADY happened: the
    # stock commit returns on the '#' of the post-commit redraw itself,
    # so the redraw is consumed before our tail read starts, and on a
    # quiet console no second redraw ever comes (10 s ReadTimeout). A
    # silence-driven read (read_channel_timing) never sees the quiet
    # moment on a shared broadcast console (120 s ReadTimeout). What CAN
    # still happen is a late-arriving tail — if the stock commit's knife
    # cut early on a stale '#', the true commit reply trickles in after
    # return — so finish with a short bounded drain: a few quick reads
    # that sweep any late bytes into the transcript without waiting for
    # anything, ~0.3 s total, no exception path.
    COMMIT_DRAIN_READS = 3
    COMMIT_DRAIN_DELAY = 0.1

    def commit(self) -> str:
        """Commit ('commit stay'); return the transcript of the commit."""
        start = self._transcript_position()
        output = super().commit()
        if start >= 0:
            for _ in range(self.COMMIT_DRAIN_READS):
                time.sleep(self.COMMIT_DRAIN_DELAY)
                self.read_channel()
        return self._transcript_slice(start, fallback=output)


# Register the custom device type with Netmiko
_registered = False  # Flag to prevent duplicate registration


def register_custom_device_type() -> None:
    """
    Register the SRLTelnetConnection device type with Netmiko.

    This function adds 'gns3_nokia_srl_telnet' to Netmiko's CLASS_MAPPER
    and CLASS_MAPPER_BASE and updates the platforms lists.

    Note: This function is idempotent - multiple calls will only
    register once.
    """
    global _registered

    # Prevent duplicate registration
    if _registered:
        logger.debug("GNS3 SR Linux device type already registered, skipping")
        return

    sd = importlib.import_module("netmiko.ssh_dispatcher")

    # Register in both mappers
    sd.CLASS_MAPPER_BASE["gns3_nokia_srl_telnet"] = SRLTelnetConnection
    sd.CLASS_MAPPER["gns3_nokia_srl_telnet"] = SRLTelnetConnection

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

    logger.info("Successfully registered GNS3 SR Linux device type with Netmiko")


# Auto-register on import
try:
    register_custom_device_type()
except Exception as e:
    # Log but don't fail on import
    logger.warning(f"Failed to register GNS3 SR Linux device type: {e}", exc_info=True)
