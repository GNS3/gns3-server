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
Custom Netmiko device driver for Arista cEOS in GNS3 emulation.

This module provides the device type 'gns3_arista_ceos_telnet' for cEOS
nodes whose console is the GNS3 docker_exec console — a shared
broadcast session whose exec process is the Cli itself. Every client
(web-console viewers and netmiko alike) watches the same exec.

The one override is ``cleanup()``: netmiko's stock CiscoBase cleanup
writes ``exit`` on disconnect, which terminates the Cli, EOFs the exec,
and disconnects every attached viewer (measured in the acceptance
rounds: the whole web console dropped the moment a config push
finished). This driver keeps the session logged in — it only leaves
config mode if a push failed mid-way, so the console is never left
behind in ``(config)#``.

Everything else is stock AristaTelnet (EOS has no commit model: config
lines apply immediately as they are entered).

Device Type: gns3_arista_ceos_telnet
"""

import importlib
import logging

from netmiko.arista.arista import AristaTelnet

logger = logging.getLogger(__name__)


class GNS3AristaTelnet(AristaTelnet):
    """
    Custom cEOS device driver for GNS3 telnet consoles.

    Minimal subclass of AristaTelnet: only ``cleanup`` is replaced, so
    disconnecting no longer logs the shared Cli out. All CLI semantics
    are inherited unchanged.
    """

    def cleanup(self, command: str = "") -> None:
        """
        Disconnect without logging out of the Cli.

        Keep the config-mode exit from the stock cleanup (a failed push
        must not leave the shared console behind in ``(config)#``), but
        drop the final ``exit`` logout: on the shared docker_exec
        console it would kill the Cli and drop every viewer.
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
    Register the GNS3AristaTelnet device type with Netmiko.

    This function adds 'gns3_arista_ceos_telnet' to Netmiko's CLASS_MAPPER
    and CLASS_MAPPER_BASE and updates the platforms lists.

    Note: This function is idempotent - multiple calls will only
    register once.
    """
    global _registered

    # Prevent duplicate registration
    if _registered:
        logger.debug("GNS3 cEOS device type already registered, skipping")
        return

    sd = importlib.import_module("netmiko.ssh_dispatcher")

    # Register in both mappers
    sd.CLASS_MAPPER_BASE["gns3_arista_ceos_telnet"] = GNS3AristaTelnet
    sd.CLASS_MAPPER["gns3_arista_ceos_telnet"] = GNS3AristaTelnet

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

    logger.info("Successfully registered GNS3 cEOS device type with Netmiko")


# Auto-register on import
try:
    register_custom_device_type()
except Exception as e:
    # Log but don't fail on import
    logger.warning(f"Failed to register GNS3 cEOS device type: {e}", exc_info=True)
