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
device type (that absence is the only gap this driver fills), so the
telnet login is the one override here.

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

from netmiko.nokia.nokia_srl import NokiaSrlSSH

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
    stripping); only ``telnet_login`` is replaced, to substitute an
    ANSI-tail-tolerant prompt terminator for the telnet login.
    """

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
