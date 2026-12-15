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

"""
Custom Netmiko drivers for GNS3-emulated network devices.

This package contains custom Netmiko drivers optimized for GNS3
emulation environments where devices may have non-standard
authentication or behavior patterns.

Supported Drivers:
- huawei_ce: GNS3HuaweiTelnetCE for CloudEngine devices (no authentication)
- ruijie_telnet: RuijieTelnetEnhanced for Ruijie devices (interactive prompt handling)
- vpcs_telnet: VPCSTelnet for VPCS virtual PC simulator devices (no authentication)
- junos_telnet: GNS3JuniperTelnet for Junos devices (telnet serial console
  state-machine login: bootstrap CLI / getty / mgd cold start)
- srl_telnet: SRLTelnetConnection for Nokia SR Linux devices (netmiko's native
  SR Linux sr_cli semantics; telnet login terminator tolerant of the ANSI
  escapes trailing sr_cli prompts)
- arista_telnet: GNS3AristaTelnet for Arista cEOS devices (disconnect keeps
  the shared docker_exec console session alive instead of logging the Cli out)
- frr_telnet: GNS3FrrTelnet for FRRouting devices (vtysh console anchor: a
  shell-shaped prompt is healed by re-entering vtysh, and disconnect keeps
  vtysh alive instead of quitting the CLI back to the shell)

All drivers use 'gns3_' prefix to clearly distinguish them from Netmiko's
built-in drivers.

Usage:
    from gns3server.agent.gns3_copilot.utils import custom_netmiko

    # Auto-registers all drivers on import
    from netmiko import ConnectHandler

    # Huawei device
    device = {
        "device_type": "gns3_huawei_telnet_ce",
        "host": "127.0.0.1",
        "port": 5000,
    }

    with ConnectHandler(**device) as conn:
        output = conn.send_command("display version")
"""

import logging

logger = logging.getLogger(__name__)

# Import all custom drivers (auto-registers them with Netmiko)
try:
    from . import huawei_ce
except Exception as e:
    logger.warning(f"Failed to import Huawei CE driver: {e}", exc_info=True)

try:
    from .ruijie_telnet import RuijieTelnetEnhanced as RuijieTelnetEnhanced
except Exception as e:
    logger.warning(f"Failed to import Ruijie driver: {e}", exc_info=True)

try:
    from . import vpcs_telnet
except Exception as e:
    logger.warning(f"Failed to import VPCS driver: {e}", exc_info=True)

try:
    from . import junos_telnet
except Exception as e:
    logger.warning(f"Failed to import Junos driver: {e}", exc_info=True)

try:
    from . import srl_telnet
except Exception as e:
    logger.warning(f"Failed to import SR Linux driver: {e}", exc_info=True)

try:
    from . import arista_telnet
except Exception as e:
    logger.warning(f"Failed to import Arista cEOS driver: {e}", exc_info=True)

try:
    from . import frr_telnet
except Exception as e:
    logger.warning(f"Failed to import FRR driver: {e}", exc_info=True)

__all__ = [
    "arista_telnet",
    "frr_telnet",
    "huawei_ce",
    "junos_telnet",
    "ruijie_telnet",
    "srl_telnet",
    "vpcs_telnet",
]
