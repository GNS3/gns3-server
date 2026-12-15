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
Custom Netmiko device driver for FRR (FRRouting) in GNS3 emulation.

This module provides the device type 'gns3_frr_telnet' for FRR nodes
whose console is vtysh living on a shell console: the GNS3 telnet
attach lands on the container/shell, and the appliance drops into
vtysh automatically (the login profile runs it). vtysh is IOS-shaped
(config t / end, config lines apply immediately, no commit model),
but the shell underneath changes the two session-edge behaviors:

* ``telnet_login`` anchors the console: the landed prompt is
  classified, and a shell-shaped prompt (``root@R1:/#`` — the leftover
  state of an 'exit' typed inside vtysh, by an earlier stock-driver
  run or by hand) is healed by re-running ``vtysh``. A console that
  stays shell-shaped fails the connection with a clean
  NetmikoTimeoutException instead of letting config commands land on
  the shell.
* ``cleanup()`` never sends the stock logout 'exit': in vtysh, 'exit'
  quits the CLI back to the shell and strands every later automation
  call at the shell prompt. Only a stuck config mode is escaped.

Everything else is stock CiscoIosTelnet. Known prompt edge: a shell
with PS1 unset prints ``bash-5.2#`` — the classifier also rejects
prompts starting with ``bash-``; Debian's default PS1 (``root@host:/#``)
is always shell-shaped to it.

Device Type: gns3_frr_telnet
"""

import importlib
import logging
import re
import time

from netmiko.cisco.cisco_ios import CiscoIosTelnet
from netmiko.exceptions import NetmikoTimeoutException

logger = logging.getLogger(__name__)

# vtysh prompts: hostname + optional (node) chain, terminated by # or >
# (R1#, R1(config)#, R1(config-router)#). Shell prompts are everything
# else: '@' (root@host), '/' (cwd paths), a bare '#', or PS1-less shells.
_VTYSH_PROMPT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,48}(?:\([^()]{1,64}\))*[#>]$")

# stock netmiko getty prompt regex, not a secret
_PWD_PATTERN = r"assword"  # noqa: S105


def _is_vtysh_prompt(prompt: str) -> bool:
    """True when the prompt is vtysh-shaped (not a shell prompt)."""

    prompt = prompt.strip()
    if not prompt or prompt.startswith("bash-"):
        return False
    return bool(_VTYSH_PROMPT_RE.match(prompt))


class GNS3FrrTelnet(CiscoIosTelnet):
    """
    Custom FRR device driver for GNS3 telnet consoles.

    Two overrides on top of stock CiscoIosTelnet: the telnet_login
    vtysh anchor and a cleanup that keeps vtysh alive across calls.
    """

    def telnet_login(
        self,
        pri_prompt_terminator: str = r"\#\s*$",
        alt_prompt_terminator: str = r">\s*$",
        username_pattern: str = r"(?:user:|username|login|user name)",
        pwd_pattern: str = _PWD_PATTERN,
        delay_factor: float = 1.0,
        max_loops: int = 20,
    ) -> str:
        """Stock telnet login, then anchor the session in vtysh."""

        return_msg = super().telnet_login(
            pri_prompt_terminator=pri_prompt_terminator,
            alt_prompt_terminator=alt_prompt_terminator,
            username_pattern=username_pattern,
            pwd_pattern=pwd_pattern,
            delay_factor=delay_factor,
            max_loops=max_loops,
        )
        self._anchor_vtysh()
        return return_msg

    def _anchor_vtysh(self) -> None:
        """
        Classify the landed prompt; re-enter vtysh from a shell prompt.

        The FRR console is the appliance shell with vtysh on top: a prior
        'exit' (or a shell-shaped cold state) leaves it at ``root@R1:/#``,
        which the stock flow would mistake for an enable prompt and feed
        config commands to bash. Re-entering vtysh here means every later
        invocation lands on the routing CLI again. Session preparation
        (terminal width, 'terminal length 0') runs after this, so its
        commands land inside vtysh.
        """

        prompt = self.find_prompt()
        if _is_vtysh_prompt(prompt):
            return
        logger.debug("FRR console %s is at a shell prompt (%r); re-entering vtysh", self.host, prompt)
        self.write_channel("vtysh" + self.RETURN)
        time.sleep(1.0)  # vtysh banner + daemon attach
        prompt = self.find_prompt()
        if not _is_vtysh_prompt(prompt):
            msg = (
                f"FRR console {self.host}:{self.port} is still at a shell prompt "
                f"('{prompt}') after re-entering vtysh — vtysh is not reachable"
            )
            raise NetmikoTimeoutException(msg)

    def cleanup(self, command: str = "exit") -> None:
        """
        Disconnect without logging vtysh out.

        Keep the config-mode escape from the stock cleanup (a failed push
        must not leave the console in ``(config)#``), but drop the final
        'exit': in vtysh it would quit the CLI back to the shell.
        """

        try:
            if self.check_config_mode():
                self.exit_config_mode()
        except Exception:
            pass


# Register the custom device type with Netmiko
_registered = False  # Flag to prevent duplicate registration


def register_custom_device_type() -> None:
    """
    Register the GNS3FrrTelnet device type with Netmiko.

    This function adds 'gns3_frr_telnet' to Netmiko's CLASS_MAPPER
    and CLASS_MAPPER_BASE and updates the platforms lists.

    Note: This function is idempotent - multiple calls will only
    register once.
    """

    global _registered

    # Prevent duplicate registration
    if _registered:
        logger.debug("GNS3 FRR device type already registered, skipping")
        return

    sd = importlib.import_module("netmiko.ssh_dispatcher")

    # Register in both mappers
    sd.CLASS_MAPPER_BASE["gns3_frr_telnet"] = GNS3FrrTelnet
    sd.CLASS_MAPPER["gns3_frr_telnet"] = GNS3FrrTelnet

    # Update the static platforms lists (computed at import time)
    sd.platforms = list(sd.CLASS_MAPPER.keys())
    sd.platforms.sort()
    sd.platforms_base = list(sd.CLASS_MAPPER_BASE.keys())
    sd.platforms_base.sort()
    sd.telnet_platforms = [x for x in sd.platforms if "telnet" in x]
    sd.platforms_str = "\n" + "\n".join(sd.platforms)
    sd.telnet_platforms_str = "\n" + "\n".join(sd.telnet_platforms)

    # Mark as registered
    _registered = True

    logger.info("Successfully registered GNS3 FRR device type with Netmiko")


# Auto-register on import
try:
    register_custom_device_type()
except Exception as e:
    # Log but don't fail on import
    logger.warning(f"Failed to register GNS3 FRR device type: {e}", exc_info=True)
