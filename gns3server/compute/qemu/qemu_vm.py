#
# Copyright (C) 2014 GNS3 Technologies Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""
QEMU VM management (creates command line, processes, files etc.) in
order to run a QEMU VM.
"""

import asyncio
import json
import logging
import math
import os
import platform
import re
import shlex
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import psutil

import gns3server
from gns3server.schemas.compute.qemu_nodes import Qemu, QemuPlatform
from gns3server.services.configurations.boot_media.qemu_attachment import media_options, required_machine
from gns3server.services.configurations.boot_media.staging import reconcile_staged
from gns3server.services.configurations.shared.node_lease import lifecycle_action, while_current_process
from gns3server.services.configurations.shared.startup_journal import (
    forget_new_runtime,
    mark_started,
    require_launchable,
)
from gns3server.utils import parse_version
from gns3server.utils.asyncio import cancellable_wait_run_in_executor, subprocess_check_output
from gns3server.utils.kernel_anchor import kernel_anchor_name

from ...utils import int_to_macaddress, is_ipv6_enabled, macaddress_to_int
from ...utils.asyncio import monitor_process
from ...utils.hostname import is_rfc1123_hostname_valid
from ...utils.images import md5sum
from ..adapters.ethernet_adapter import EthernetAdapter
from ..base_node import BaseNode
from ..error import ImageMissingError, NodeError
from ..kernel_datapath import KernelDatapathMixin
from ..nios.nio_bridge import NIOBridge
from ..nios.nio_tap import NIOTAP
from ..nios.nio_udp import NIOUDP
from .qemu_error import QemuError
from .utils.qcow2 import Qcow2, Qcow2Error
from .utils.ziputils import pack_zip, unpack_zip

log = logging.getLogger(__name__)

# GPT partition type GUID of an EFI System Partition
EFI_SYSTEM_PARTITION_GUID = uuid.UUID("C12A7328-F81F-11D2-BA4B-00A0C93EC93B")

# forbidden additional options
FORBIDDEN_OPTIONS = {"-blockdev", "-drive", "-hda", "-hdb", "-hdc", "-hdd", "-fsdev", "-virtfs", "-nic", "-netdev"}
FORBIDDEN_OPTIONS |= {"-" + opt for opt in FORBIDDEN_OPTIONS if opt.startswith("-") and not opt.startswith("--")}

CLOCKSOURCE_PATH = "/sys/devices/system/clocksource/clocksource0/current_clocksource"

# Clocksources of a Linux host running on Hyper-V without a usable TSC. The guest
# timekeeping KVM derives from the TSC there is broken with recent kernels: kvmclock
# runs thousands of times too fast (Linux guests panic with soft lockups and reboot
# in a loop) and TSC deadline timers fire far too late (guests hang while booting).
HYPERV_CLOCKSOURCES = ("hyperv_clocksource_tsc_page", "hyperv_clocksource_msr")

# guest CPU features turned off on such hosts
KVMCLOCK_OFF_FEATURES = ("kvmclock", "tsc-deadline")

PCIE_PLATFORMS = ("aarch64", "i386", "x86_64")
PCIE_ADAPTER_TYPES = ("e1000e", "igb", "virtio-net-pci", "vmxnet3")
MAX_PCIE_ADAPTERS = 232


def host_clocksource():
    """
    Returns the clocksource used by the host kernel (Linux only).

    :returns: clocksource name or None
    """

    try:
        with open(CLOCKSOURCE_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


class QemuVM(KernelDatapathMixin, BaseNode):
    module_name = "qemu"

    """
    QEMU VM implementation.

    :param name: Qemu VM name
    :param node_id: Node identifier
    :param project: Project instance
    :param manager: Manager instance
    :param console: TCP console port
    :param console_type: Console type
    :param qemu_path: path to the QEMU binary
    :param platform: Platform to emulate
    """

    def __init__(
        self,
        name,
        node_id,
        project,
        manager,
        linked_clone=True,
        qemu_path=None,
        console=None,
        console_type="telnet",
        aux=None,
        aux_type="none",
        platform=None,
    ):

        if not is_rfc1123_hostname_valid(name):
            raise QemuError(f"'{name}' is an invalid name to create a Qemu node")

        super().__init__(
            name,
            node_id,
            project,
            manager,
            console=console,
            console_type=console_type,
            linked_clone=linked_clone,
            aux=aux,
            aux_type=aux_type,
            wrap_console=True,
            wrap_aux=True,
        )

        self._host = manager.config.settings.Server.host
        self._monitor_host = manager.config.settings.Qemu.monitor_host
        self._process = None
        self._cpulimit_process = None
        self._swtpm_process = None
        self._monitor = None
        self._stdout_file = ""
        self._qemu_img_stdout_file = ""
        self._execute_lock = asyncio.Lock()
        self._local_udp_tunnels = {}  # legacy datapath only (see _tap_datapath)
        self._kernel_taps = {}
        self._ubridge_tc_caps = None
        # Whether this VM runs on the TAP datapath (uBridge created the
        # adapter TAPs) or on the legacy socket-netdev one. Decided at start.
        self._tap_datapath = False
        self._guest_cid = None
        self._command_line_changed = False
        self._qemu_version = None

        # QEMU VM settings
        if qemu_path:
            try:
                self.qemu_path = qemu_path
            except QemuError:
                # If the binary is not found for topologies 1.4 and later
                # search via the platform otherwise use the binary name
                log.warning(
                    f"Could not find the QEMU binary {qemu_path} on this system, "
                    f"trying to find one using platform {platform}"
                )
                if platform:
                    self.platform = platform
                else:
                    self.qemu_path = os.path.basename(qemu_path)
        else:
            self.platform = platform

        self._hda_disk_image = ""
        self._hdb_disk_image = ""
        self._hdc_disk_image = ""
        self._hdd_disk_image = ""
        self._hda_disk_interface = "none"
        self._hdb_disk_interface = "none"
        self._hdc_disk_interface = "none"
        self._hdd_disk_interface = "none"
        self._cdrom_image = ""
        self._cdrom2_image = ""
        self._cdrom_interface = "ide"
        self._cdrom2_interface = "ide"
        self._bios_image = ""
        self._boot_priority = "c"
        self._mac_address = ""
        self._options = ""
        self._ram = 256
        self._cpus = 1
        self._maxcpus = 1
        self._ethernet_adapters = []
        self._adapter_type = "e1000"
        self._initrd = ""
        self._kernel_image = ""
        self._kernel_command_line = ""
        self._replicate_network_connection_state = True
        self._tpm = False
        self._uefi = False
        self._create_config_disk = False
        # Native boot media profile (services/configurations/boot_media); None = console restore.
        self.startup_media_profile = None
        self._on_close = "power_off"
        self._cpu_throttling = 0  # means no CPU throttling
        self._process_priority = "low"

        self.mac_address = ""  # this will generate a MAC address
        self.adapters = 1  # creates 1 adapter by default

        # config disk
        self.config_disk_name = self.manager.config_disk
        self.config_disk_image = ""
        if self.config_disk_name:
            if not shutil.which("mcopy"):
                log.warning("Config disk: 'mtools' are not installed. Creating a config disk will not work.")
                self.config_disk_name = ""
            else:
                try:
                    self.config_disk_image = self.manager.get_abs_image_path(self.config_disk_name)
                except (NodeError, ImageMissingError):
                    log.warning(f"Config disk: image '{self.config_disk_name}' missing")
                    self.config_disk_name = ""

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has been created')

    @property
    def name(self):
        return self._name

    @name.setter
    def name(self, new_name):
        """
        Sets the name of this Qemu VM.

        :param new_name: name
        """

        if not is_rfc1123_hostname_valid(new_name):
            raise QemuError(
                f"'{new_name}' is an invalid name to rename Qemu node '{self._name}'. Allowed characters: letters (a-z, A-Z), digits (0-9), and hyphens (-). The name cannot start or end with a hyphen."
            )
        super(QemuVM, QemuVM).name.__set__(self, new_name)

    @property
    def guest_cid(self):
        """
        Returns the CID (console ID) which is an unique identifier between 3 and 65535

        :returns: integer between 3 and 65535
        """

        return self._guest_cid

    @guest_cid.setter
    def guest_cid(self, guest_cid):
        """
        Set the CID (console ID) which is an unique identifier between 3 and 65535

        :returns: integer between 3 and 65535
        """

        self._guest_cid = guest_cid

    @property
    def monitor(self):
        """
        Returns the TCP monitor port.

        :returns: monitor port (integer)
        """

        return self._monitor

    @property
    def qemu_path(self):
        """
        Returns the QEMU binary path for this QEMU VM.

        :returns: QEMU path
        """

        return self._qemu_path

    @qemu_path.setter
    def qemu_path(self, qemu_path):
        """
        Sets the QEMU binary path this QEMU VM.

        :param qemu_path: QEMU path
        """

        if qemu_path and os.pathsep not in qemu_path:
            new_qemu_path = shutil.which(qemu_path, path=os.pathsep.join(self._manager.paths_list()))
            if new_qemu_path is None:
                raise QemuError(f"QEMU binary '{qemu_path}' cannot be found on the system")
            qemu_path = new_qemu_path

        self._check_qemu_path(qemu_path)
        self._qemu_path = qemu_path
        self._platform = os.path.basename(qemu_path)
        if self._platform == "qemu-kvm":
            self._platform = "x86_64"
        else:
            qemu_bin = os.path.basename(qemu_path)
            qemu_bin = re.sub(r"(w)?\.(exe|EXE)$", "", qemu_bin)
            # Old version of GNS3 provide a binary named qemu.exe
            if qemu_bin == "qemu":
                self._platform = "i386"
            else:
                self._platform = re.sub(r"^qemu-system-(\w+).*$", r"\1", qemu_bin, flags=re.IGNORECASE)
        if self._platform.split(".")[0] not in list(QemuPlatform):
            raise QemuError(f"Platform {self._platform} is unknown")
        log.debug(f'QEMU VM "{self._name}" [{self._name}] has set the QEMU path to {qemu_path}')

    def _check_qemu_path(self, qemu_path):

        if qemu_path is None:
            raise QemuError("QEMU binary path is not set")
        if not os.path.exists(qemu_path):
            raise QemuError(f"QEMU binary '{qemu_path}' is not accessible")
        if not os.access(qemu_path, os.X_OK):
            raise QemuError(f"QEMU binary '{qemu_path}' is not executable")

    @property
    def platform(self):
        """
        Return the current platform
        """
        return self._platform

    @platform.setter
    def platform(self, platform):

        self._platform = platform
        log.debug(f"QEMU VM '{self._name}' [{self._id}] has set the platform {platform}")
        self.qemu_path = f"qemu-system-{platform}"

    def _disk_setter(self, variable, value):
        """
        Use by disk image setter for checking and apply modifications

        :param variable: Variable name in the class
        :param value: New disk value
        """

        value = self.manager.get_abs_image_path(value, self.working_dir)
        if not self.linked_clone:
            for node in self.manager.nodes:
                if node != self and getattr(node, variable) == value:
                    raise QemuError(
                        f"Sorry a node without the linked base setting enabled can only be used once on your server. {value} is already used by {node.name} in project {node.project.name}"
                    )
        setattr(self, "_" + variable, value)
        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the QEMU {variable} path to {value}')

    @property
    def hda_disk_image(self):
        """
        Returns the hda disk image path for this QEMU VM.

        :returns: QEMU hda disk image path
        """

        return self._hda_disk_image

    @hda_disk_image.setter
    def hda_disk_image(self, hda_disk_image):
        """
        Sets the hda disk image for this QEMU VM.

        :param hda_disk_image: QEMU hda disk image path
        """

        self._disk_setter("hda_disk_image", hda_disk_image)

    @property
    def hdb_disk_image(self):
        """
        Returns the hdb disk image path for this QEMU VM.

        :returns: QEMU hdb disk image path
        """

        return self._hdb_disk_image

    @hdb_disk_image.setter
    def hdb_disk_image(self, hdb_disk_image):
        """
        Sets the hdb disk image for this QEMU VM.

        :param hdb_disk_image: QEMU hdb disk image path
        """

        self._disk_setter("hdb_disk_image", hdb_disk_image)

    @property
    def hdc_disk_image(self):
        """
        Returns the hdc disk image path for this QEMU VM.

        :returns: QEMU hdc disk image path
        """

        return self._hdc_disk_image

    @hdc_disk_image.setter
    def hdc_disk_image(self, hdc_disk_image):
        """
        Sets the hdc disk image for this QEMU VM.

        :param hdc_disk_image: QEMU hdc disk image path
        """

        self._disk_setter("hdc_disk_image", hdc_disk_image)

    @property
    def hdd_disk_image(self):
        """
        Returns the hdd disk image path for this QEMU VM.

        :returns: QEMU hdd disk image path
        """

        return self._hdd_disk_image

    @hdd_disk_image.setter
    def hdd_disk_image(self, hdd_disk_image):
        """
        Sets the hdd disk image for this QEMU VM.

        :param hdd_disk_image: QEMU hdd disk image path
        """

        self._disk_setter("hdd_disk_image", hdd_disk_image)

    @property
    def hda_disk_interface(self):
        """
        Returns the hda disk interface this QEMU VM.

        :returns: QEMU hda disk interface
        """

        return self._hda_disk_interface

    @hda_disk_interface.setter
    def hda_disk_interface(self, hda_disk_interface):
        """
        Sets the hda disk interface for this QEMU VM.

        :param hda_disk_interface: QEMU hda disk interface
        """

        self._hda_disk_interface = hda_disk_interface
        log.debug(
            f'QEMU VM "{self._name}" [{self._id}] has set the QEMU hda disk interface to {self._hda_disk_interface}'
        )

    @property
    def hdb_disk_interface(self):
        """
        Returns the hdb disk interface this QEMU VM.

        :returns: QEMU hdb disk interface
        """

        return self._hdb_disk_interface

    @hdb_disk_interface.setter
    def hdb_disk_interface(self, hdb_disk_interface):
        """
        Sets the hda disk interface for this QEMU VM.

        :param hdb_disk_interface: QEMU hdb disk interface
        """

        self._hdb_disk_interface = hdb_disk_interface
        log.debug(
            f'QEMU VM "{self._name}" [{self._id}] has set the QEMU hdb disk interface to {self._hdb_disk_interface}'
        )

    @property
    def hdc_disk_interface(self):
        """
        Returns the hdc disk interface this QEMU VM.

        :returns: QEMU hdc disk interface
        """

        return self._hdc_disk_interface

    @hdc_disk_interface.setter
    def hdc_disk_interface(self, hdc_disk_interface):
        """
        Sets the hdc disk interface for this QEMU VM.

        :param hdc_disk_interface: QEMU hdc disk interface
        """

        self._hdc_disk_interface = hdc_disk_interface
        log.debug(
            f'QEMU VM "{self._name}" [{self._id}] has set the QEMU hdc disk interface to {self._hdc_disk_interface}'
        )

    @property
    def hdd_disk_interface(self):
        """
        Returns the hda disk interface this QEMU VM.

        :returns: QEMU hda disk interface
        """

        return self._hdd_disk_interface

    @hdd_disk_interface.setter
    def hdd_disk_interface(self, hdd_disk_interface):
        """
        Sets the hdd disk interface for this QEMU VM.

        :param hdd_disk_interface: QEMU hdd disk interface
        """

        self._hdd_disk_interface = hdd_disk_interface
        log.debug(
            f'QEMU VM "{self._name}" [{self._id}] has set the QEMU hdd disk interface to {self._hdd_disk_interface}'
        )

    @property
    def cdrom_image(self):
        """
        Returns the cdrom image path for this QEMU VM.

        :returns: QEMU cdrom image path
        """

        return self._cdrom_image

    @cdrom_image.setter
    def cdrom_image(self, cdrom_image):
        """
        Sets the cdrom image for this QEMU VM.

        :param cdrom_image: QEMU cdrom image path
        """

        if cdrom_image:
            self._cdrom_image = self.manager.get_abs_image_path(cdrom_image, self.working_dir)

            log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the QEMU cdrom image path to {self._cdrom_image}')
        else:
            self._cdrom_image = ""

    @property
    def cdrom2_image(self):
        return self._cdrom2_image

    @cdrom2_image.setter
    def cdrom2_image(self, image):
        self._cdrom2_image = self.manager.get_abs_image_path(image, self.working_dir) if image else ""

    @property
    def cdrom_interface(self):
        return self._cdrom_interface

    @cdrom_interface.setter
    def cdrom_interface(self, interface):
        self.validate_cdrom_interface("cdrom_interface", interface)
        self._cdrom_interface = interface

    @property
    def cdrom2_interface(self):
        return self._cdrom2_interface

    @cdrom2_interface.setter
    def cdrom2_interface(self, interface):
        self.validate_cdrom_interface("cdrom2_interface", interface)
        self._cdrom2_interface = interface

    def validate_cdrom_interface(self, name, interface):
        """Validate without mutating the VM, including during API preflight."""
        if interface not in ("ide", "sata"):
            raise QemuError("CD/DVD interface must be ide or sata")
        if interface != getattr(self, name) and self.is_running():
            raise QemuError("Stop the VM before changing a CD/DVD interface")

    async def update_property(self, name, value):
        """
        Update Qemu VM properties.
        """

        previous = getattr(self, name)
        setattr(self, name, value)
        try:
            if name in {"cdrom_image", "cdrom2_image"}:
                await self._update_cdrom_image(name)
        except (Exception, asyncio.CancelledError):
            # Old media may have been deleted while QEMU still has it open.
            # Restore the stored path without resolving it again.
            setattr(self, f"_{name}", previous)
            raise
        self._command_line_changed = True

    async def _update_cdrom_image(self, name="cdrom_image"):
        """Change media only on an existing drive, validating the affected slot."""
        if not self.is_running():
            return
        image = getattr(self, name)
        self._cdrom_option(name)
        slot = 0 if name == "cdrom_image" else 1
        interface = self.cdrom_interface if slot == 0 else self.cdrom2_interface
        device = f"sata-cdrom{slot}" if interface == "sata" else f"ide1-cd{slot}"
        reader, writer = await self._open_qemu_monitor_connection_vm()
        if reader is None or writer is None:
            raise QemuError("Could not connect to the QEMU monitor to change CD/DVD media")

        async def command(text):
            writer.write((text + "\n").encode("utf-8"))
            await writer.drain()
            # Consume the echo first: a filename may itself contain "(qemu) ".
            await asyncio.wait_for(reader.readline(), timeout=3)
            output = await asyncio.wait_for(reader.readuntil(b"(qemu) "), timeout=3)
            response = output.decode("utf-8", errors="replace")
            response = response.removesuffix("(qemu) ").strip()
            if "Error:" in response or (text != "info block" and response):
                raise QemuError(response)
            return response

        try:
            await asyncio.wait_for(reader.readuntil(b"(qemu) "), timeout=3)
            blocks = await command("info block")
            if not re.search(rf"(?m)^{re.escape(device)}(?:\s+\([^\r\n]*\))?:", blocks):
                raise QemuError("Stop the VM before adding this CD/DVD drive")
            if image:
                filename = image
                if not image.isascii() or any(ord(char) < 32 for char in image):
                    # HMP's line editor cannot reliably handle non-ASCII bytes.
                    # A JSON block filename carries them as ASCII escapes, which
                    # the block layer decodes after the HMP parser has run.
                    filename = "json:" + json.dumps({"driver": "raw", "file": {"driver": "file", "filename": image}})
                await command(f"change {device} -f {json.dumps(filename)}")
            else:
                await command(f"eject -f {device}")
            log.debug('QEMU VM "%s" has changed %s to %s', self._name, name, image)
        except (TimeoutError, asyncio.IncompleteReadError, OSError) as e:
            raise QemuError(f"Could not change CD/DVD media: {e}") from e
        finally:
            writer.close()

    @property
    def bios_image(self):
        """
        Returns the bios image path for this QEMU VM.

        :returns: QEMU bios image path
        """

        return self._bios_image

    @bios_image.setter
    def bios_image(self, bios_image):
        """
        Sets the bios image for this QEMU VM.

        :param bios_image: QEMU bios image path
        """

        self._bios_image = self.manager.get_abs_image_path(bios_image, self.working_dir)
        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the QEMU bios image path to {self._bios_image}')

    @property
    def boot_priority(self):
        """
        Returns the boot priority for this QEMU VM.

        :returns: QEMU boot priority
        """

        return self._boot_priority

    @boot_priority.setter
    def boot_priority(self, boot_priority):
        """
        Sets the boot priority for this QEMU VM.

        :param boot_priority: QEMU boot priority
        """

        self._boot_priority = boot_priority
        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the boot priority to {self._boot_priority}')

    @property
    def ethernet_adapters(self):
        """
        Return the list of ethernet adapters of the node
        """
        return self._ethernet_adapters

    @property
    def adapters(self):
        """
        Returns the number of Ethernet adapters for this QEMU VM.

        :returns: number of adapters
        """

        return len(self._ethernet_adapters)

    @adapters.setter
    def adapters(self, adapters):
        """
        Sets the number of Ethernet adapters for this QEMU VM.

        :param adapters: number of adapters
        """

        self._ethernet_adapters.clear()
        for adapter_number in range(0, adapters):
            self._ethernet_adapters.append(EthernetAdapter())

        log.debug(f'QEMU VM "{self._name}" [{self._id}]: number of Ethernet adapters changed to {adapters}')

    @property
    def adapter_type(self):
        """
        Returns the adapter type for this QEMU VM.

        :returns: adapter type (string)
        """

        return self._adapter_type

    @adapter_type.setter
    def adapter_type(self, adapter_type):
        """
        Sets the adapter type for this QEMU VM.

        :param adapter_type: adapter type (string)
        """

        self._adapter_type = adapter_type

        log.debug(f'QEMU VM "{self._name}" [{self._id}]: adapter type changed to {adapter_type}')

    @property
    def mac_address(self):
        """
        Returns the MAC address for this QEMU VM.

        :returns: adapter type (string)
        """

        return self._mac_address

    @mac_address.setter
    def mac_address(self, mac_address):
        """
        Sets the MAC address for this QEMU VM.

        :param mac_address: MAC address
        """

        if not mac_address:
            # use the node UUID to generate a random MAC address
            self._mac_address = f"0c:{self.id[2:4]}:{self.id[4:6]}:{self.id[6:8]}:00:00"
        else:
            self._mac_address = mac_address

        log.debug(f'QEMU VM "{self._name}" [{self._id}]: MAC address changed to {self._mac_address}')

    @property
    def replicate_network_connection_state(self):
        """
        Returns whether the network connection state for links is replicated in QEMU.

        :returns: boolean
        """

        return self._replicate_network_connection_state

    @replicate_network_connection_state.setter
    def replicate_network_connection_state(self, replicate_network_connection_state):
        """
        Sets whether the network connection state for links is replicated in QEMU

        :param replicate_network_connection_state: boolean
        """

        if replicate_network_connection_state:
            log.debug(f'QEMU VM "{self._name}" [{self._id}] has enabled network connection state replication')
        else:
            log.debug(f'QEMU VM "{self._name}" [{self._id}] has disabled network connection state replication')
        self._replicate_network_connection_state = replicate_network_connection_state

    @property
    def create_config_disk(self):
        """
        Returns whether a config disk is automatically created on HDD disk interface (secondary slave)

        :returns: boolean
        """

        return self._create_config_disk

    @create_config_disk.setter
    def create_config_disk(self, create_config_disk):
        """
        Sets whether a config disk is automatically created on HDD disk interface (secondary slave)

        :param create_config_disk: boolean
        """

        if create_config_disk:
            log.debug(f'QEMU VM "{self._name}" [{self._id}] has enabled the config disk creation feature')
        else:
            log.debug(f'QEMU VM "{self._name}" [{self._id}] has disabled the config disk creation feature')
        self._create_config_disk = create_config_disk

    @property
    def on_close(self):
        """
        Returns the action to execute when the VM is stopped/closed

        :returns: string
        """

        return self._on_close

    @on_close.setter
    def on_close(self, on_close):
        """
        Sets the action to execute when the VM is stopped/closed

        :param on_close: string
        """

        log.debug(f'QEMU VM "{self._name}" [{self._id}] set the close action to "{on_close}"')
        self._on_close = on_close

    @property
    def cpu_throttling(self):
        """
        Returns the percentage of CPU allowed.

        :returns: integer
        """

        return self._cpu_throttling

    @cpu_throttling.setter
    def cpu_throttling(self, cpu_throttling):
        """
        Sets the percentage of CPU allowed.

        :param cpu_throttling: integer
        """

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the percentage of CPU allowed to {cpu_throttling}')
        self._cpu_throttling = cpu_throttling
        self._stop_cpulimit()
        if cpu_throttling:
            self._set_cpu_throttling()

    @property
    def process_priority(self):
        """
        Returns the process priority.

        :returns: string
        """

        return self._process_priority

    @process_priority.setter
    def process_priority(self, process_priority):
        """
        Sets the process priority.

        :param process_priority: string
        """

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the process priority to {process_priority}')
        self._process_priority = process_priority

    @property
    def ram(self):
        """
        Returns the RAM amount for this QEMU VM.

        :returns: RAM amount in MB
        """

        return self._ram

    @ram.setter
    def ram(self, ram):
        """
        Sets the amount of RAM for this QEMU VM.

        :param ram: RAM amount in MB
        """

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the RAM to {ram}')
        self._ram = ram

    @property
    def cpus(self):
        """
        Returns the number of vCPUs this QEMU VM.

        :returns: number of vCPUs.
        """

        return self._cpus

    @cpus.setter
    def cpus(self, cpus):
        """
        Sets the number of vCPUs this QEMU VM.

        :param cpus: number of vCPUs.
        """

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the number of vCPUs to {cpus}')
        self._cpus = cpus

    @property
    def maxcpus(self):
        """
        Returns the maximum number of hotpluggable vCPUs for this QEMU VM.

        :returns: maximum number of hotpluggable vCPUs.
        """

        return self._maxcpus

    @maxcpus.setter
    def maxcpus(self, maxcpus):
        """
        Sets the maximum number of hotpluggable vCPUs for this QEMU VM.

        :param maxcpus: maximum number of hotpluggable vCPUs
        """

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set maximum number of hotpluggable vCPUs to {maxcpus}')
        self._maxcpus = maxcpus

    @property
    def tpm(self):
        """
        Returns whether TPM is activated for this QEMU VM.

        :returns: boolean
        """

        return self._tpm

    @tpm.setter
    def tpm(self, tpm):
        """
        Sets whether TPM is activated for this QEMU VM.

        :param tpm: boolean
        """

        if tpm:
            log.debug(f'QEMU VM "{self._name}" [{self._id}] has enabled the Trusted Platform Module (TPM)')
        else:
            log.debug(f'QEMU VM "{self._name}" [{self._id}] has disabled the Trusted Platform Module (TPM)')
        self._tpm = tpm

    @property
    def uefi(self):
        """
        Returns whether UEFI boot mode is activated for this QEMU VM.

        :returns: boolean
        """

        return self._uefi

    @uefi.setter
    def uefi(self, uefi):
        """
        Sets whether UEFI boot mode is activated for this QEMU VM.

        :param uefi: boolean
        """

        if uefi:
            log.debug(f'QEMU VM "{self._name}" [{self._id}] has enabled the UEFI boot mode')
        else:
            log.debug(f'QEMU VM "{self._name}" [{self._id}] has disabled the UEFI boot mode')
        self._uefi = uefi

    @property
    def options(self):
        """
        Returns the options for this QEMU VM.

        :returns: QEMU options
        """

        return self._options

    @options.setter
    def options(self, options):
        """
        Sets the options for this QEMU VM.

        :param options: QEMU options
        """

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the QEMU options to {options}')

        # "-no-kvm" is deprecated since Qemu v5.2
        # https://www.qemu.org/docs/master/about/removed-features.html#no-kvm-removed-in-5-2
        if "-no-kvm" in options:
            options = options.replace("-no-kvm", "-machine accel=tcg")

        if "-enable-kvm" in options:
            options = options.replace("-enable-kvm", "-machine accel=kvm")

        self._options = options.strip()

    @property
    def initrd(self):
        """
        Returns the initrd path for this QEMU VM.

        :returns: QEMU initrd path
        """

        return self._initrd

    @initrd.setter
    def initrd(self, initrd):
        """
        Sets the initrd path for this QEMU VM.

        :param initrd: QEMU initrd path
        """

        initrd = self.manager.get_abs_image_path(initrd, self.working_dir)

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the QEMU initrd path to {initrd}')
        if "asa" in initrd and self._initrd != initrd:
            self.project.emit(
                "log.warning",
                {
                    "message": "Warning ASA 8 is not supported by GNS3 and Cisco, please use ASAv instead. Depending of your hardware and OS this could not work or you could be limited to one instance. If ASA 8 is not booting their is no GNS3 solution, you must to upgrade to ASAv."
                },
            )
        self._initrd = initrd

    @property
    def kernel_image(self):
        """
        Returns the kernel image path for this QEMU VM.

        :returns: QEMU kernel image path
        """

        return self._kernel_image

    @kernel_image.setter
    def kernel_image(self, kernel_image):
        """
        Sets the kernel image path for this QEMU VM.

        :param kernel_image: QEMU kernel image path
        """

        kernel_image = self.manager.get_abs_image_path(kernel_image, self.working_dir)
        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the QEMU kernel image path to {kernel_image}')
        self._kernel_image = kernel_image

    @property
    def kernel_command_line(self):
        """
        Returns the kernel command line for this QEMU VM.

        :returns: QEMU kernel command line
        """

        return self._kernel_command_line

    @kernel_command_line.setter
    def kernel_command_line(self, kernel_command_line):
        """
        Sets the kernel command line for this QEMU VM.

        :param kernel_command_line: QEMU kernel command line
        """

        log.debug(f'QEMU VM "{self._name}" [{self._id}] has set the QEMU kernel command line to {kernel_command_line}')
        self._kernel_command_line = kernel_command_line

    async def _set_process_priority(self):
        """
        Changes the process priority
        """

        if self._process_priority == "normal":
            return

        if self._process_priority == "realtime":
            priority = -20
        elif self._process_priority == "very high":
            priority = -15
        elif self._process_priority == "high":
            priority = -5
        elif self._process_priority == "low":
            priority = 5
        elif self._process_priority == "very low":
            priority = 19
        else:
            priority = 0
        try:
            process = await asyncio.create_subprocess_exec("renice", "-n", str(priority), "-p", str(self._process.pid))
            await process.wait()
        except (OSError, subprocess.SubprocessError) as e:
            log.error(f'Could not change process priority for QEMU VM "{self._name}": {e}')

    def _stop_cpulimit(self):
        """
        Stops the cpulimit process.
        """

        if self._cpulimit_process and self._cpulimit_process.returncode is None:
            self._cpulimit_process.terminate()
            self._cpulimit_process = None

    def _set_cpu_throttling(self):
        """
        Limits the CPU usage for current QEMU process.
        """

        if not self.is_running():
            return

        try:
            command = [
                "cpulimit",
                "--lazy",
                f"--pid={self._process.pid}",
                f"--limit={self._cpu_throttling}",
            ]
            self._cpulimit_process = subprocess.Popen(command, cwd=self.working_dir)
            log.debug(f"CPU throttled to {self._cpu_throttling}%")
        except FileNotFoundError:
            raise QemuError("cpulimit could not be found, please install it or deactivate CPU throttling")
        except (OSError, subprocess.SubprocessError) as e:
            raise QemuError(f"Could not throttle CPU: {e}")

    async def create(self):
        """
        Creates QEMU VM and sets proper MD5 hashes
        """

        # In case user upload image manually we don't have md5 sums.
        # We need generate hashes at this point, otherwise they will be generated
        # at asdict but not on separate thread.
        await cancellable_wait_run_in_executor(md5sum, self._hda_disk_image, self.working_dir)
        await cancellable_wait_run_in_executor(md5sum, self._hdb_disk_image, self.working_dir)
        await cancellable_wait_run_in_executor(md5sum, self._hdc_disk_image, self.working_dir)
        await cancellable_wait_run_in_executor(md5sum, self._hdd_disk_image, self.working_dir)
        super().create()

    @lifecycle_action
    async def start(self):
        """
        Starts this QEMU VM.
        """

        async with self._execute_lock:
            if self.is_running():
                # resume the VM if it is paused
                await self.resume()
                return

            require_launchable(self)
            reconcile_staged(self)

            if self._manager.config.settings.Qemu.enable_monitor:
                try:
                    info = socket.getaddrinfo(
                        self._monitor_host, 0, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, socket.AI_PASSIVE
                    )
                    if not info:
                        raise QemuError(f"getaddrinfo returns an empty list on {self._monitor_host}")
                    for res in info:
                        af, socktype, proto, _, sa = res
                        # let the OS find an unused port for the Qemu monitor
                        with socket.socket(af, socktype, proto) as sock:
                            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                            sock.bind(sa)
                            self._monitor = sock.getsockname()[1]
                except OSError as e:
                    raise QemuError(f"Could not find free port for the Qemu monitor: {e}")

            # check if there is enough RAM to run
            self.check_available_ram(self.ram)

            # start swtpm (TPM emulator) first if TPM is enabled
            if self._tpm:
                await self._start_swtpm()

            # uBridge owns the adapter TAPs and must be up before they are
            # created — and before QEMU opens them. Unlike a container, whose
            # veths are created after it starts, the TAP has to pre-exist the
            # process that reads it.
            #
            # The try starts here rather than at the launch: every step up to
            # the launch can fail (a broken qemu_path in _build_command, a
            # tap create refused), and each of those failures must take the
            # datapath down again — a node that reports stopped must not keep
            # a uBridge process and root-namespace TAPs alive, since nothing
            # else ever reclaims them.
            self._ubridge_tc_caps = None
            # Boot media is consumed only once the guest runs, so a launch that fails (QEMU
            # refuses an option, uBridge or NIO wiring fails and the controller retries)
            # keeps the media for the next attempt. Other nodes consume their preparation
            # at launch.
            consume_after_launch = bool(self.startup_media_profile)
            try:
                await self._start_ubridge()
                await self._prepare_tap_datapath()

                command = await self._build_command()
                command_string = " ".join(shlex.quote(s) for s in command)
                log.debug(f"Starting QEMU with: {command_string}")
                self._stdout_file = os.path.join(self.working_dir, "qemu.log")
                log.debug(f"logging to {self._stdout_file}")
                with open(self._stdout_file, "w", encoding="utf-8") as fd:
                    fd.write(f"Start QEMU with {command_string}\n\nExecution log:\n")
                    self.command_line = " ".join(command)
                    forget_new_runtime(self)
                    if not consume_after_launch:
                        mark_started(self)
                    self._process = await asyncio.create_subprocess_exec(
                        *command, stdout=fd, stderr=subprocess.STDOUT, cwd=self.working_dir
                    )
                log.debug(f'QEMU VM "{self._name}" started PID={self._process.pid}')
                self._command_line_changed = False
                self.status = "started"
                monitor_process(
                    self._process, while_current_process(self, "_process", self._process, self._termination_callback)
                )
            except (OSError, subprocess.SubprocessError, UnicodeEncodeError) as e:
                stdout = self.read_stdout()
                log.error(f"Could not start QEMU {self.qemu_path}: {e}\n{stdout}")
                # uBridge was started (and the adapter TAPs created) before
                # the launch: don't leave either behind on a failed start.
                await self._stop_ubridge()
                raise QemuError(f"Could not start QEMU {self.qemu_path}: {e}\n{stdout}")
            except Exception:
                # The same teardown for a failure raised as anything else
                # (QemuError from _build_command, UbridgeError from the tap
                # setup) — re-raised unchanged so callers keep their contract.
                await self._stop_ubridge()
                raise

            try:
                await self._set_process_priority()
                if self._cpu_throttling:
                    self._set_cpu_throttling()
                if "-machine accel=kvm" in command_string:
                    self._hw_virtualization = True

                set_link_commands = []
                for adapter_number, adapter in enumerate(self._ethernet_adapters):
                    nio = adapter.get_nio(0)
                    if nio:
                        await self._connect_nio(adapter_number, nio)
                        await self._set_adapter_carrier(adapter_number, not nio.suspend)
                        if nio.suspend and self._replicate_network_connection_state:
                            set_link_commands.append(f"set_link gns3-{adapter_number} off")
                    elif self._replicate_network_connection_state:
                        set_link_commands.append(f"set_link gns3-{adapter_number} off")

                if "-loadvm" not in command_string and self._replicate_network_connection_state:
                    # only set the link statuses if not restoring a previous VM state
                    await self._control_vm_commands(set_link_commands)
            finally:
                # QEMU runs: a failure in the steps above must not leave the media or prepared disk to be
                # written again over a guest that has used it.
                if consume_after_launch and self.is_running():
                    mark_started(self)

        try:
            if self.is_running():
                await self.start_wrap_console()
        except OSError as e:
            raise QemuError(f"Could not start Telnet QEMU console {e}\n")

    def _find_partition_for_path(self, path):
        """
        Finds the disk partition for a given path.
        """

        path = os.path.abspath(path)
        partitions = psutil.disk_partitions()
        # find the partition with the longest matching mount point
        matching_partition = None
        for partition in partitions:
            if path.startswith(partition.mountpoint):
                if matching_partition is None or len(partition.mountpoint) > len(matching_partition.mountpoint):
                    matching_partition = partition
        return matching_partition

    async def _termination_callback(self, returncode):
        """
        Called when the process has stopped.

        :param returncode: Process returncode
        """

        if self.started:
            log.debug("QEMU process has stopped, return code: %d", returncode)
            await self.stop()
            if returncode != 0:
                qemu_stdout = self.read_stdout()
                # additional permissions need to be configured for swtpm in AppArmor if the working dir
                # is located on a different partition than the partition for the root directory
                if "TPM result for CMD_INIT" in qemu_stdout:
                    partition = self._find_partition_for_path(self.project.path)
                    if partition and partition.mountpoint != "/":
                        qemu_stdout += (
                            "\nTPM error: the project directory is not on the same partition as the root directory which can be a problem when using AppArmor.\n"
                            "Please try to execute the following commands on the server:\n\n"
                            f"echo 'owner {os.path.dirname(self.project.path)}/** rwk,' | sudo tee /etc/apparmor.d/local/usr.bin.swtpm > /dev/null\n"
                            "sudo service apparmor restart"
                        )
                self.project.emit(
                    "log.error",
                    {"message": f"QEMU process has stopped, return code: {returncode}\n{qemu_stdout}"},
                )

    @lifecycle_action
    async def stop(self):
        """
        Stops this QEMU VM.
        """

        async with self._execute_lock:
            # stop the QEMU process
            self._hw_virtualization = False
            survived = False
            try:
                if self.is_running():
                    log.debug(f'Stopping QEMU VM "{self._name}" PID={self._process.pid}')
                    try:
                        if self.on_close == "save_vm_state":
                            await self._control_vm("stop")
                            await self._control_vm("savevm GNS3_SAVED_STATE")
                            wait_for_savevm = 120
                            while wait_for_savevm:
                                await asyncio.sleep(1)
                                status = await self._saved_state_option()
                                wait_for_savevm -= 1
                                if status != []:
                                    break

                        if self.on_close == "shutdown_signal":
                            await self._control_vm("system_powerdown")
                            await gns3server.utils.asyncio.wait_for_process_termination(self._process, timeout=120)
                        else:
                            self._process.terminate()
                            await gns3server.utils.asyncio.wait_for_process_termination(self._process, timeout=3)
                    except ProcessLookupError:
                        pass
                    except TimeoutError:
                        if self._process:
                            try:
                                self._process.kill()
                            except ProcessLookupError:
                                pass
                            try:
                                await gns3server.utils.asyncio.wait_for_process_termination(self._process, timeout=10)
                            except ProcessLookupError:
                                pass
                            except TimeoutError:
                                # Keep the handle: the guest may still be writing to its disks.
                                survived = True
                                raise QemuError(
                                    f'QEMU VM "{self._name}" PID={self._process.pid} did not exit after being killed'
                                )
                self._process = None
                self._stop_cpulimit()
                self._stop_swtpm()
                if self.on_close != "save_vm_state":
                    await self._clear_save_vm_stated()
                await self._export_config()
                await super().stop()
            finally:
                # Release the datapath once QEMU is gone: the process holds
                # the adapter TAPs open (it is the guest side), and uBridge's
                # tap delete refuses a held device ("Device or resource
                # busy") — deleting them while QEMU still ran leaked the
                # persistent TAPs, because that best-effort delete is
                # suppressed. Order: process side first, then the devices
                # (the same lesson as IOU's reverse stop order). The finally
                # keeps a mid-stop raise (a failed savevm, an export error)
                # from skipping the teardown entirely.
                #
                # It stays under the lock: the process monitor calls stop() on
                # its own when QEMU dies, so an API stop and a process-death
                # stop run concurrently in the normal case — and the TAP
                # sweep walks the adapter map across awaits, which the second
                # stop was free to clear underneath it ("dictionary changed
                # size during iteration"). Serialized, it finds uBridge
                # already gone and sweeps nothing.
                if not survived:
                    await self._stop_ubridge()

    async def _open_qemu_monitor_connection_vm(self, timeout=10):  # noqa: ASYNC109 - operation-specific timeout is intentional
        """
        Opens a connection to the QEMU monitor.

        :param timeout: timeout to connect to the monitor TCP server
        :returns: The reader returned is a StreamReader instance; the writer is a StreamWriter instance
        """

        begin = time.time()
        connection_success = False
        last_exception = None
        reader = writer = None
        while time.time() - begin < timeout:
            await asyncio.sleep(0.01)
            try:
                log.debug(f"Connecting to Qemu monitor on {self._monitor_host}:{self._monitor}")
                reader, writer = await asyncio.open_connection(self._monitor_host, self._monitor)
            except (TimeoutError, OSError) as e:
                last_exception = e
                continue
            connection_success = True
            break

        if not connection_success:
            log.warning(f"Could not connect to QEMU monitor on {self._monitor_host}:{self._monitor}: {last_exception}")
        else:
            log.debug(
                f"Connected to QEMU monitor on {self._monitor_host}:{self._monitor} after {time.time() - begin:.4f} seconds"
            )
        return reader, writer

    async def _control_vm(self, command, expected=None):
        """
        Executes a command with QEMU monitor when this VM is running.

        :param command: QEMU monitor command (e.g. info status, stop etc.)
        :param expected: An array of expected strings

        :returns: result of the command (matched object or None)
        """

        result = None
        if self.is_running() and self._monitor:
            log.debug(f"Execute QEMU monitor command: {command}")
            reader, writer = await self._open_qemu_monitor_connection_vm()
            if reader is None and writer is None:
                return result

            try:
                cmd_byte = command.encode("ascii")
                writer.write(cmd_byte + b"\n")
                if not expected:
                    while True:
                        line = await asyncio.wait_for(reader.readline(), timeout=3)  # echo of the command
                        if not line or cmd_byte in line:
                            break
            except TimeoutError:
                log.warning(f"Missing echo of command '{command}'")
            except OSError as e:
                log.warning(f"Could not write to QEMU monitor: {e}")
                writer.close()
                return result
            if expected:
                try:
                    while result is None:
                        line = await asyncio.wait_for(reader.readline(), timeout=3)
                        if not line:
                            break
                        for expect in expected:
                            if expect in line:
                                result = line.decode("utf-8").strip()
                                break
                except TimeoutError:
                    log.warning(f"Timeout while waiting for result of command '{command}'")
                except (ConnectionError, EOFError) as e:
                    log.warning(f"Could not read from QEMU monitor: {e}")
            writer.close()
        return result

    async def _control_vm_commands(self, commands):
        """
        Executes commands with QEMU monitor when this VM is running.

        :param commands: a list of QEMU monitor commands (e.g. info status, stop etc.)
        """

        if self.is_running() and self._monitor:
            reader, writer = await self._open_qemu_monitor_connection_vm()
            if reader is None and writer is None:
                return

            for command in commands:
                log.debug(f"Execute QEMU monitor command: {command}")
                try:
                    cmd_byte = command.encode("ascii")
                    writer.write(cmd_byte + b"\n")
                    while True:
                        line = await asyncio.wait_for(reader.readline(), timeout=3)  # echo of the command
                        if not line or cmd_byte in line:
                            break
                except TimeoutError:
                    log.warning(f"Missing echo of command '{command}'")
                except OSError as e:
                    log.warning(f"Could not write to QEMU monitor: {e}")
            writer.close()

    @lifecycle_action
    async def close(self):
        """
        Closes this QEMU VM.
        """

        if not (await super().close()):
            return False

        # FIXME: Don't wait for ACPI shutdown when closing the project, should we?
        if self.on_close == "shutdown_signal":
            self.on_close = "power_off"
        try:
            await self.stop()
        except QemuError as e:
            if not self.is_running():
                raise
            # A process that cannot be killed must not abort closing the node.
            log.error(e)

        for adapter in self._ethernet_adapters:
            if adapter is not None:
                for nio in adapter.ports.values():
                    if nio and isinstance(nio, NIOUDP):
                        self.manager.port_manager.release_udp_port(nio.lport, self._project)

        for udp_tunnel in self._local_udp_tunnels.values():
            self.manager.port_manager.release_udp_port(udp_tunnel[0].lport, self._project)
            self.manager.port_manager.release_udp_port(udp_tunnel[1].lport, self._project)
        self._local_udp_tunnels = {}

    async def _get_vm_status(self):
        """
        Returns this VM suspend status.

        Status are extracted from:
          https://github.com/qemu/qemu/blob/master/qapi-schema.json#L152

        :returns: status (string)
        """

        result = await self._control_vm(
            "info status",
            [
                b"debug",
                b"inmigrate",
                b"internal-error",
                b"io-error",
                b"paused",
                b"postmigrate",
                b"prelaunch",
                b"finish-migrate",
                b"restore-vm",
                b"running",
                b"save-vm",
                b"shutdown",
                b"suspended",
                b"watchdog",
                b"guest-panicked",
            ],
        )
        if result is None:
            return result
        status = result.rsplit(" ", 1)[1]
        if status == "running" or status == "prelaunch":
            self.status = "started"
        elif status == "suspended":
            self.status = "suspended"
        elif status == "shutdown":
            self.status = "stopped"
        return status

    @lifecycle_action
    async def suspend(self):
        """
        Suspends this QEMU VM.
        """

        if self.is_running():
            vm_status = await self._get_vm_status()
            if vm_status is None:
                raise QemuError("Suspending a QEMU VM is not supported")
            elif vm_status == "running" or vm_status == "prelaunch":
                await self._control_vm("stop")
                self.status = "suspended"
                log.debug("QEMU VM has been suspended")
            else:
                log.debug(f"QEMU VM is not running to be suspended, current status is {vm_status}")

    @lifecycle_action
    async def reload(self):
        """
        Reloads this QEMU VM.
        """

        if self._command_line_changed:
            await self.stop()
            await self.start()
        else:
            await self._control_vm("system_reset")
        log.debug("QEMU VM has been reset")

    @lifecycle_action
    async def resume(self):
        """
        Resumes this QEMU VM.
        """

        vm_status = await self._get_vm_status()
        if vm_status is None:
            raise QemuError("Resuming a QEMU VM is not supported")
        elif vm_status == "paused":
            await self._control_vm("cont")
            self.status = "started"
            log.debug("QEMU VM has been resumed")
        else:
            log.debug(f"QEMU VM is not paused to be resumed, current status is {vm_status}")

    # ------------------------------------------------------------------
    # Kernel datapath: the adapter anchor is a persistent TAP
    # ------------------------------------------------------------------

    def _tap_name(self, adapter_number, port_number=0):
        """
        Deterministic anchor TAP name for an adapter port (the shared
        utils.kernel_anchor naming contract — the controller names a peer's
        anchor with the same function when an Ethernet switch absorbs it).
        """

        return kernel_anchor_name("qemu", self._id, adapter_number, port_number)

    def _kernel_host_ifc(self, adapter_number, port_number=0):
        """
        The persistent TAP this adapter owns, or None before the VM started
        (or on the legacy socket-netdev datapath).
        """

        return self._kernel_taps.get((adapter_number, port_number))

    def _kernel_anchors(self):
        return set(self._kernel_taps.values())

    def _kernel_error(self, message):
        return QemuError(message)

    async def _prepare_tap_datapath(self):
        """
        Probe uBridge's tap module and, when it answers, create the TAP every
        adapter owns — before QEMU is launched, so the netdev is already
        there. A build without the module (or without CAP_NET_ADMIN) keeps the
        legacy socket-netdev datapath: the local UDP tunnels to a uBridge
        relay this node used before the TAP work. Kernel links require the TAP
        datapath.
        """

        self._tap_datapath = False
        self._kernel_taps.clear()
        if not self.ubridge:
            return

        probe_error = await self._probe_persistent_taps(f"gq{self._id.replace('-', '')[:8]}prob")
        if probe_error is not None:
            log.warning("QEMU VM '%s': uBridge cannot create persistent TAPs (%s)", self._name, probe_error)
            self.project.emit(
                "log.warning",
                {
                    "message": f"QEMU VM '{self._name}': uBridge does not support persistent TAPs ({probe_error}); "
                    "this node runs on the legacy relay datapath and cannot carry kernel links"
                },
            )
            return

        self._tap_datapath = True
        # Every adapter anchors (port 0 only — QEMU adapters are
        # single-port). The shared lifecycle sweeps leftovers first, creates
        # each TAP and hands it to this user (unprivileged QEMU opens it
        # itself), leaving it down until a link attaches.
        await self._create_anchor_taps(
            ((adapter_number, 0) for adapter_number, _adapter in enumerate(self._ethernet_adapters)), set_owner=True
        )

    async def _stop_ubridge(self):
        """
        Stops uBridge, removing the adapter TAPs first: they live in the root
        namespace and outlive it (the tap module needs the control channel to
        delete them), and QEMU holding the other end keeps each device alive
        until it exits — unpersisted here, they disappear with the process.
        The next start spawns a fresh uBridge, so the tc capabilities must be
        probed again.
        """

        await self._delete_anchor_taps()
        self._ubridge_tc_caps = None
        await super()._stop_ubridge()

    async def _connect_nio(self, adapter_number, nio, port_number=0):
        """
        Attach a link's NIO to the adapter's TAP anchor: a kernel link
        enslaves the TAP into the per-link kernel bridge, a relay link
        attaches it to the uBridge relay bridge as an AF_PACKET endpoint.
        """

        bridge_name = f"QEMU-{self._id}-{adapter_number}"
        if not self._tap_datapath:
            if isinstance(nio, NIOBridge):
                raise QemuError(
                    f"Adapter {adapter_number} of QEMU VM '{self._name}' runs on the legacy relay datapath "
                    "(this uBridge cannot create persistent TAPs) and cannot carry a kernel link"
                )
            await self.add_ubridge_udp_connection(bridge_name, self._local_udp_tunnels[adapter_number][1], nio)
            return

        anchor = self._kernel_host_ifc(adapter_number, port_number)
        if anchor is None:
            raise QemuError(
                f"Adapter {adapter_number} port {port_number} of QEMU VM '{self._name}' has no TAP interface; "
                "restart the node to attach a link to it"
            )
        if isinstance(nio, NIOBridge):
            await self._kernel_attach(anchor, nio)
            return
        await self._relay_attach(anchor, bridge_name, nio)

    async def adapter_add_nio_binding(self, adapter_number, nio):
        """
        Adds an adapter NIO binding.

        :param adapter_number: adapter number
        :param nio: NIO instance to add to the adapter
        """

        try:
            adapter = self._ethernet_adapters[adapter_number]
        except IndexError:
            raise QemuError(f'Adapter {adapter_number} does not exist on QEMU VM "{self._name}"')

        # The compute-side backstop of the controller's duplicate-port guard:
        # a port carries at most one NIO, and overwriting the one a link
        # still owns orphans that link's teardown (its host state leaks).
        if adapter.get_nio(0) is not None:
            raise QemuError(f'Adapter {adapter_number} of QEMU VM "{self._name}" already has a link')

        if self.is_running():
            try:
                await self._connect_nio(adapter_number, nio)
            except (IndexError, KeyError):
                raise QemuError(f'Adapter {adapter_number} does not exist on QEMU VM "{self._name}"')
            await self._set_adapter_carrier(adapter_number, not nio.suspend)
            if self._replicate_network_connection_state:
                await self._control_vm(f"set_link gns3-{adapter_number} on")

        adapter.add_nio(0, nio)
        log.debug(f'QEMU VM "{self._name}" [{self._id}]: {nio} added to adapter {adapter_number}')

    async def adapter_update_nio_binding(self, adapter_number, nio):
        """
        Update an adapter NIO binding.

        :param adapter_number: adapter number
        :param nio: NIO instance to update the adapter
        """

        if self.is_running():
            try:
                if self._tap_datapath and isinstance(nio, NIOBridge):
                    # Filters or markers changed on an attached kernel link:
                    # re-apply on the anchor, no re-enslaving.
                    anchor = self._kernel_host_ifc(adapter_number)
                    if anchor is not None:
                        await self._kernel_update(anchor, nio)
                elif self._tap_datapath:
                    # Relay link on the TAP anchor: re-apply on its bridge.
                    await self._ubridge_apply_filters(f"QEMU-{self._id}-{adapter_number}", nio.filters)
                    await self._ubridge_apply_markers(f"QEMU-{self._id}-{adapter_number}", nio)
                else:
                    await self.update_ubridge_udp_connection(
                        f"QEMU-{self._id}-{adapter_number}", self._local_udp_tunnels[adapter_number][1], nio
                    )
                await self._set_adapter_carrier(adapter_number, not nio.suspend)
                if self._replicate_network_connection_state:
                    if nio.suspend:
                        await self._control_vm(f"set_link gns3-{adapter_number} off")
                    else:
                        await self._control_vm(f"set_link gns3-{adapter_number} on")
            except IndexError:
                raise QemuError(f'Adapter {adapter_number} does not exist on QEMU VM "{self._name}"')

    async def adapter_remove_nio_binding(self, adapter_number):
        """
        Removes an adapter NIO binding.

        :param adapter_number: adapter number

        :returns: NIO instance
        """

        try:
            adapter = self._ethernet_adapters[adapter_number]
        except IndexError:
            raise QemuError(f'Adapter {adapter_number} does not exist on QEMU VM "{self._name}"')

        nio = adapter.get_nio(0)
        await self.stop_capture(adapter_number)
        if self.is_running():
            if self._replicate_network_connection_state:
                await self._control_vm(f"set_link gns3-{adapter_number} off")
            if isinstance(nio, NIOBridge):
                await self._remove_kernel_nio(nio, adapter_number)
            else:
                await self._relay_detach(f"QEMU-{self._id}-{adapter_number}")
        if isinstance(nio, NIOUDP):
            self.manager.port_manager.release_udp_port(nio.lport, self._project)
        adapter.remove_nio(0)

        log.debug(f'QEMU VM "{self._name}" [{self._id}]: {nio} removed from adapter {adapter_number}')
        return nio

    def get_nio(self, adapter_number):
        """
        Gets an adapter NIO binding.

        :param adapter_number: adapter number

        :returns: NIO instance
        """

        try:
            adapter = self._ethernet_adapters[adapter_number]
        except IndexError:
            raise QemuError(f'Adapter {adapter_number} does not exist on QEMU VM "{self._name}"')

        nio = adapter.get_nio(0)

        if not nio:
            raise QemuError(f"Adapter {adapter_number} is not connected")

        return nio

    async def start_capture(self, adapter_number, output_file):
        """
        Starts a packet capture.

        :param adapter_number: adapter number
        :param output_file: PCAP destination file for the capture
        """

        nio = self.get_nio(adapter_number)
        if nio.capturing:
            raise QemuError(f"Packet capture is already activated on adapter {adapter_number}")

        nio.start_packet_capture(output_file)
        if self.ubridge:
            anchor = self._kernel_host_ifc(adapter_number)
            if isinstance(nio, NIOBridge) and anchor is not None:
                # Kernel link: capture on the adapter's TAP anchor (AF_PACKET,
                # one capture per interface — a failed start rolls the port's
                # flag back).
                try:
                    await self._ubridge_send(f'capture start_kernel {anchor} "{output_file}"')
                except Exception:
                    nio.stop_packet_capture()
                    raise
            else:
                await self._ubridge_send(
                    'bridge start_capture {name} "{output_file}"'.format(
                        name=f"QEMU-{self._id}-{adapter_number}", output_file=output_file
                    )
                )

        log.debug(f"QEMU VM '{self.name}' [{self.id}]: starting packet capture on adapter {adapter_number}")

    async def stop_capture(self, adapter_number):
        """
        Stops a packet capture.

        :param adapter_number: adapter number
        """

        nio = self.get_nio(adapter_number)
        if not nio.capturing:
            return

        nio.stop_packet_capture()
        if self.ubridge:
            anchor = self._kernel_host_ifc(adapter_number)
            if isinstance(nio, NIOBridge) and anchor is not None:
                # Per-interface stop: only this port's capture is stopped.
                await self._ubridge_send(f"capture stop_kernel {anchor}")
            else:
                await self._ubridge_send("bridge stop_capture {name}".format(name=f"QEMU-{self._id}-{adapter_number}"))

        log.debug(f"QEMU VM '{self.name}' [{self.id}]: stopping packet capture on adapter {adapter_number}")

    async def create_disk_image(self, disk_name, options):
        """
        Create a Qemu disk

        :param disk_name: disk name
        :param options: disk creation options
        """

        try:
            qemu_img_path = self._get_qemu_img()
            img_format = options.pop("format")
            img_size = options.pop("size")
            disk_path = os.path.join(self.working_dir, disk_name)

            try:
                if os.path.exists(disk_path):
                    raise QemuError(f"Could not create disk image '{disk_name}', file already exists")
            except UnicodeEncodeError:
                raise QemuError(
                    f"Could not create disk image '{disk_name}', "
                    "Disk image name contains characters not supported by the filesystem"
                )

            command = [qemu_img_path, "create", "-f", img_format]
            for option in sorted(options.keys()):
                command.extend(["-o", f"{option}={options[option]}"])
            command.append(disk_path)
            command.append(f"{img_size}M")
            retcode = await self._qemu_img_exec(command)
            if retcode:
                stdout = self.read_qemu_img_stdout()
                raise QemuError(
                    f"Could not create '{disk_name}' disk image: qemu-img returned with {retcode}\n{stdout}"
                )
            else:
                log.debug(f"QEMU VM '{self.name}' [{self.id}]: Qemu disk image'{disk_name}' created")
        except (OSError, subprocess.SubprocessError) as e:
            stdout = self.read_qemu_img_stdout()
            raise QemuError(f"Could not create '{disk_name}' disk image: {e}\n{stdout}")

    async def resize_disk_image(self, disk_name, extend):
        """
        Resize a Qemu disk

        :param disk_name: disk name
        :param extend: new size
        """

        if self.is_running():
            raise QemuError(f"Cannot resize '{disk_name}' while the VM is running")

        try:
            qemu_img_path = self._get_qemu_img()
            disk_path = os.path.join(self.working_dir, disk_name)
            if not os.path.exists(disk_path):
                raise QemuError(f"Qemu disk image '{disk_name}' does not exist in the working directory")

            command = [qemu_img_path, "resize", disk_path, f"+{extend}M"]
            retcode = await self._qemu_img_exec(command)
            if retcode:
                stdout = self.read_qemu_img_stdout()
                raise QemuError(
                    f"Could not update '{disk_name}' disk image: qemu-img returned with {retcode}\n{stdout}"
                )
            else:
                log.debug(f"QEMU VM '{self.name}' [{self.id}]: Qemu disk image '{disk_name}' extended by {extend} MB")
        except (OSError, subprocess.SubprocessError) as e:
            stdout = self.read_qemu_img_stdout()
            raise QemuError(f"Could not update '{disk_name}' disk image: {e}\n{stdout}")

    def delete_disk_image(self, disk_name):
        """
        Delete a Qemu disk

        :param disk_name: disk name
        """

        disk_path = os.path.join(self.working_dir, disk_name)
        if not os.path.exists(disk_path):
            raise QemuError(f"Qemu disk image '{disk_name}' does not exist in the working directory")

        try:
            os.remove(disk_path)
            md5sum_path = disk_path + ".md5sum"
            if os.path.exists(md5sum_path):
                os.remove(md5sum_path)
        except OSError as e:
            raise QemuError(f"Could not delete '{disk_name}' disk image: {e}")

    @property
    def started(self):
        """
        Returns either this QEMU VM has been started or not.

        :returns: boolean
        """

        return self.status == "started"

    def read_stdout(self):
        """
        Reads the standard output of the QEMU process.
        Only use when the process has been stopped or has crashed.
        """

        output = ""
        if self._stdout_file:
            try:
                with open(self._stdout_file, "rb") as file:
                    output = file.read().decode("utf-8", errors="replace")
            except OSError as e:
                log.warning(f"Could not read {self._stdout_file}: {e}")
        return output

    def read_qemu_img_stdout(self):
        """
        Reads the standard output of the QEMU-IMG process.
        """

        output = ""
        if self._qemu_img_stdout_file:
            try:
                with open(self._qemu_img_stdout_file, "rb") as file:
                    output = file.read().decode("utf-8", errors="replace")
            except OSError as e:
                log.warning(f"Could not read {self._qemu_img_stdout_file}: {e}")
        return output

    def is_running(self):
        """
        Checks if the QEMU process is running

        :returns: True or False
        """

        if self._process:
            if self._process.returncode is None:
                return True
            else:
                self._process = None
        return False

    async def reset_console(self):
        """
        Reset console
        """

        if self.is_running():
            await self.reset_wrap_console()

    def command(self):
        """
        Returns the QEMU command line.

        :returns: QEMU command line (string)
        """

        return " ".join(self._build_command())

    @property
    def console_type(self):
        return self._console_type

    @console_type.setter
    def console_type(self, new_console_type):
        """
        Sets the console type for this QEMU VM.

        :param new_console_type: console type (string)
        """

        if self.is_running() and self.console_type != new_console_type:
            raise QemuError(f'"{self._name}" must be stopped to change the console type to {new_console_type}')

        super(QemuVM, QemuVM).console_type.__set__(self, new_console_type)

    def _arm64_options(self, additional_options, include_machine=True):

        arm64_host = platform.machine() in ("aarch64", "arm64")
        arm64_options = []
        if include_machine:
            if arm64_host:
                arm64_options.extend(["-machine", "virt,gic-version=host"])
            else:
                arm64_options.extend(["-machine", "virt,gic-version=3"])
        if "-cpu" not in additional_options:
            if arm64_host:
                arm64_options.extend(["-cpu", "max"])
            else:
                arm64_options.extend(["-cpu", "neoverse-n1"])
        return arm64_options

    @staticmethod
    def _machine_type(additional_options):

        machine_type = None
        for index, option in enumerate(additional_options):
            if option not in ("-machine", "-M") or index + 1 >= len(additional_options):
                continue
            for part in additional_options[index + 1].split(","):
                if part.startswith("type="):
                    machine_type = part.removeprefix("type=") or machine_type
                    break
                if "=" not in part:
                    machine_type = part
                    break
        return machine_type

    def _uses_pcie_network_layout(self, additional_options=()):

        machine_type = self._machine_type(additional_options) or required_machine(self)
        if self.platform in ("i386", "x86_64"):
            machine_type = machine_type or "q35"
            return machine_type == "q35" or machine_type.startswith("pc-q35-")
        if self.platform == "aarch64":
            machine_type = machine_type or "virt"
            return machine_type == "virt" or machine_type.startswith("virt-")
        return False

    def _machine_options(self, additional_options):

        if self.platform not in PCIE_PLATFORMS or self._machine_type(additional_options):
            if self.platform == "aarch64":
                return self._arm64_options(shlex.join(additional_options), include_machine=False)
            return []
        if self.platform == "aarch64":
            return self._arm64_options(shlex.join(additional_options))
        return ["-machine", required_machine(self) or "q35"]

    def _serial_options(self, internal_console_port, external_console_port):

        if external_console_port:
            return ["-serial", f"telnet:127.0.0.1:{internal_console_port},server,nowait"]

    def _vnc_options(self, port):

        if port:
            vnc_port = port - 5900  # subtract by 5900 to get the display number
            return ["-vnc", f"{self._manager.port_manager.console_host}:{vnc_port}", "-device", "virtio-gpu-pci"]

    def _spice_options(self, port):

        if port:
            console_host = self._manager.port_manager.console_host
            if console_host == "0.0.0.0":
                try:
                    if is_ipv6_enabled():
                        # to fix an issue with Qemu when IPv4 is not enabled
                        # see https://github.com/GNS3/gns3-gui/issues/2352
                        # FIXME: consider making this more global (not just for Qemu + SPICE)
                        console_host = "::"
                except OSError as e:
                    raise QemuError(f"Could not check if IPv6 is enabled: {e}")
            return ["-spice", f"addr={console_host},port={port},disable-ticketing=on", "-device", "virtio-gpu-pci"]

    def _spice_with_agent_options(self, port):

        spice_options = self._spice_options(port)
        if spice_options:
            # agent options (mouse/screen)
            agent_options = [
                "-device",
                "virtio-serial",
                "-chardev",
                "spicevmc,id=vdagent,debug=0,name=vdagent",
                "-device",
                "virtserialport,chardev=vdagent,name=com.redhat.spice.0",
            ]
            spice_options.extend(agent_options)
            # folder sharing options
            folder_sharing_options = [
                "-chardev",
                "spiceport,name=org.spice-space.webdav.0,id=charchannel0",
                "-device",
                "virtserialport,chardev=charchannel0,id=channel0,name=org.spice-space.webdav.0",
            ]
            spice_options.extend(folder_sharing_options)
        return spice_options

    def _console_options(self):

        console_options = []
        if self._console_type in ("telnet", "ssh") and self._wrap_console:
            console_options = self._serial_options(self._internal_console_port, self.console)
        elif self._console_type == "vnc":
            console_options = self._vnc_options(self.console)
        elif self._console_type == "spice":
            console_options = self._spice_options(self.console)
        elif self._console_type == "spice+agent":
            console_options = self._spice_with_agent_options(self.console)
        elif self._console_type != "none":
            raise QemuError(f"Console type {self._console_type} is unknown")

        if self._console_type in ("vnc", "spice"):
            if self.platform == "aarch64":
                # add a USB controller with a keyboard and mouse
                console_options.extend(
                    ["-device", "qemu-xhci,id=usb", "-device", "usb-kbd,bus=usb.0", "-device", "usb-tablet,bus=usb.0"]
                )
            else:
                # avoiding mouse offset (see https://github.com/GNS3/gns3-server/issues/2335)
                console_options.extend(["-machine", "usb=on", "-device", "usb-tablet"])

        return console_options

    def _aux_options(self):

        if self._aux_type != "none" and self._aux_type == self._console_type:
            raise QemuError(f"Auxiliary console type {self._aux_type} cannot be the same as console type")

        if self._aux_type in ("telnet", "ssh") and self._wrap_aux:
            return self._serial_options(self._internal_aux_port, self.aux)
        elif self._aux_type == "vnc":
            return self._vnc_options(self.aux)
        elif self._aux_type == "spice":
            return self._spice_options(self.aux)
        elif self._aux_type == "spice+agent":
            return self._spice_with_agent_options(self.aux)
        elif self._aux_type != "none":
            raise QemuError(f"Auxiliary console type {self._aux_type} is unknown")
        return []

    def _monitor_options(self):

        if self._monitor:
            return ["-monitor", f"tcp:{self._monitor_host}:{self._monitor},server,nowait"]
        else:
            return []

    def _get_qemu_img(self):
        """
        Search the qemu-img binary in the same binary of the qemu binary
        to avoid version incompatibility.

        :returns: qemu-img path or raise an error
        """

        qemu_path_dir = os.path.dirname(self.qemu_path)
        qemu_image_path = shutil.which("qemu-img", path=qemu_path_dir)
        if qemu_image_path:
            return qemu_image_path
        raise QemuError(f"Could not find qemu-img in {qemu_path_dir}")

    async def _qemu_img_exec(self, command):

        self._qemu_img_stdout_file = os.path.join(self.working_dir, "qemu-img.log")
        log.debug(f"logging to {self._qemu_img_stdout_file}")
        command_string = " ".join(shlex.quote(s) for s in command)
        log.debug(f"Executing qemu-img with: {command_string}")
        with open(self._qemu_img_stdout_file, "w", encoding="utf-8") as fd:
            process = await asyncio.create_subprocess_exec(
                *command, stdout=fd, stderr=subprocess.STDOUT, cwd=self.working_dir
            )
        retcode = await process.wait()
        if retcode != 0:
            log.debug(f"{self._get_qemu_img()} returned with {retcode}")
        return retcode

    async def _find_disk_file_format(self, disk):

        qemu_img_path = self._get_qemu_img()
        try:
            output = await subprocess_check_output(qemu_img_path, "info", "--output=json", disk)
        except subprocess.SubprocessError as e:
            raise QemuError(f"Error received while checking Qemu disk format: {e}")
        if output:
            try:
                json_data = json.loads(output)
            except ValueError as e:
                raise QemuError(f"Invalid JSON data returned by qemu-img: {e}")
            return json_data.get("format")

    async def _warn_if_uefi_disk_in_bios_mode(self, disk_image):
        """
        Emits a warning if the boot disk holds an EFI System Partition but the
        VM boots in BIOS mode (the guest would hang without a console).
        This is a hint only: any failure is ignored and the VM is started as configured.
        """

        try:
            disk_format = await self._find_disk_file_format(disk_image)
            if not disk_format:
                return
            with tempfile.TemporaryDirectory(dir=self.working_dir) as tmp_dir:
                output_file = os.path.join(tmp_dir, "gpt.raw")
                # the GPT header (LBA 1) and the 128 default partition entries (LBA 2-33)
                await subprocess_check_output(
                    self._get_qemu_img(),
                    *("dd", "-U", "-f", disk_format, "-O", "raw", "bs=512", "count=34"),
                    f"if={disk_image}",
                    f"of={output_file}",
                )
                with open(output_file, "rb") as f:
                    data = f.read()
        except Exception as e:  # a hint must never prevent the VM from starting
            log.debug(f"Could not look for an EFI System Partition in '{disk_image}': {e}")
            return
        # an active MBR partition (other than the protective 0xEE one) boots in BIOS mode
        if any(data[i : i + 1] == b"\x80" and data[i + 4] not in (0x00, 0xEE) for i in range(446, 510, 16)):
            return
        if data[512:520] == b"EFI PART" and EFI_SYSTEM_PARTITION_GUID.bytes_le in data[1024:]:
            message = (
                f"{self._name}: the boot disk looks installed for UEFI (EFI System Partition found) "
                "but the UEFI boot mode is disabled, the VM may not boot. Enable the UEFI boot mode in the template."
            )
            log.warning(message)
            self.project.emit("log.warning", {"message": message})

    async def _create_linked_clone(self, disk_name, disk_image, disk):

        try:
            qemu_img_path = self._get_qemu_img()
            backing_file_format = await self._find_disk_file_format(disk_image)
            if not backing_file_format:
                raise QemuError(f"Could not detect format for disk image: {disk_image}")
            backing_options, base_qcow2 = Qcow2.backing_options(disk_image)
            if base_qcow2 and base_qcow2.crypt_method:
                # Workaround for https://gitlab.com/qemu-project/qemu/-/issues/441
                # (we have to pass -u and the size).  Also embed secret name.
                command = [
                    qemu_img_path,
                    "create",
                    "-b",
                    backing_options,
                    "-F",
                    backing_file_format,
                    "-f",
                    "qcow2",
                    "-u",
                    disk,
                    str(base_qcow2.size),
                ]
            else:
                command = [
                    qemu_img_path,
                    "create",
                    "-o",
                    f"backing_file={disk_image}",
                    "-F",
                    backing_file_format,
                    "-f",
                    "qcow2",
                    disk,
                ]

            retcode = await self._qemu_img_exec(command)
            if retcode:
                stdout = self.read_qemu_img_stdout()
                raise QemuError(
                    f"Could not create '{disk_name}' disk image: qemu-img returned with {retcode}\n{stdout}"
                )
        except (OSError, subprocess.SubprocessError) as e:
            stdout = self.read_qemu_img_stdout()
            raise QemuError(f"Could not create '{disk_name}' disk image: {e}\n{stdout}")

    async def _mcopy(self, image, *args):
        try:
            # read offset of first partition from MBR
            with open(image, "rb") as img_file:
                mbr = img_file.read(512)
            part_type, offset, signature = struct.unpack("<450xB3xL52xH", mbr)
            if signature != 0xAA55:
                raise OSError(f"mcopy failure: {image}: invalid MBR")
            if part_type not in (1, 4, 6, 11, 12, 14):
                raise OSError(f"mcopy failure: {image}: invalid partition type {part_type:02X}")
            part_image = image + f"@@{offset}S"

            process = await asyncio.create_subprocess_exec(
                "mcopy",
                "-i",
                part_image,
                *args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=self.working_dir,
            )
            (stdout, _) = await process.communicate()
            retcode = process.returncode
        except (OSError, subprocess.SubprocessError) as e:
            raise OSError(f"mcopy failure: {e}")
        if retcode != 0:
            stdout = stdout.decode("utf-8").rstrip()
            if stdout:
                raise OSError(f"mcopy failure: {stdout}")
            else:
                raise OSError(f"mcopy failure: return code {retcode}")

    async def _export_config(self):
        disk_name = self.config_disk_name
        if not disk_name:
            return
        disk = os.path.join(self.working_dir, disk_name)
        if not os.path.exists(disk):
            return
        config_dir = os.path.join(self.working_dir, "configs")
        zip_file = os.path.join(self.working_dir, "config.zip")
        try:
            os.mkdir(config_dir)
            await self._mcopy(disk, "-s", "-m", "-n", "--", "::/", config_dir)
            if os.path.exists(zip_file):
                os.remove(zip_file)
            pack_zip(zip_file, config_dir)
        except OSError as e:
            log.warning(f"Can't export config: {e}")
            self.project.emit("log.warning", {"message": f"{self._name}: Can't export config: {e}"})
        shutil.rmtree(config_dir, ignore_errors=True)

    async def _import_config(self):
        disk_name = self.config_disk_name
        zip_file = os.path.join(self.working_dir, "config.zip")
        if not disk_name or not os.path.exists(zip_file):
            return
        config_dir = os.path.join(self.working_dir, "configs")
        disk = os.path.join(self.working_dir, disk_name)
        disk_tmp = disk + ".tmp"
        try:
            os.mkdir(config_dir)
            shutil.copyfile(self.config_disk_image, disk_tmp)
            unpack_zip(zip_file, config_dir)
            config_files = [os.path.join(config_dir, fname) for fname in os.listdir(config_dir)]
            if config_files:
                await self._mcopy(disk_tmp, "-s", "-m", "-o", "--", *config_files, "::/")
            os.replace(disk_tmp, disk)
        except OSError as e:
            log.warning(f"Can't import config: {e}")
            self.project.emit("log.warning", {"message": f"{self._name}: Can't import config: {e}"})
            if os.path.exists(disk_tmp):
                os.remove(disk_tmp)
                os.remove(zip_file)
        shutil.rmtree(config_dir, ignore_errors=True)

    async def _disk_interface_options(self, disk, disk_index, interface, format=None):
        options = []
        extra_drive_options = ""
        if format:
            extra_drive_options += f",format={format}"

        # From Qemu man page: if the filename contains comma, you must double it
        # (for instance, "file=my,,file" to use file "my,file").
        disk = disk.replace(",", ",,")

        if interface == "sata":
            # special case, sata controller doesn't exist in Qemu
            options.extend(["-device", f"ahci,id=ahci{disk_index}"])
            options.extend(
                [
                    "-drive",
                    f"file={disk},if=none,id=drive{disk_index},index={disk_index},media=disk{extra_drive_options}",
                ]
            )
            options.extend(["-device", f"ide-hd,drive=drive{disk_index},bus=ahci{disk_index}.0,id=drive{disk_index}"])
        elif interface == "nvme":
            options.extend(
                [
                    "-drive",
                    f"file={disk},if=none,id=drive{disk_index},index={disk_index},media=disk{extra_drive_options}",
                ]
            )
            options.extend(["-device", f"nvme,drive=drive{disk_index},serial={disk_index}"])
        elif interface == "scsi":
            options.extend(["-device", f"virtio-scsi-pci,id=scsi{disk_index}"])
            options.extend(
                [
                    "-drive",
                    f"file={disk},if=none,id=drive{disk_index},index={disk_index},media=disk{extra_drive_options}",
                ]
            )
            options.extend(["-device", f"scsi-hd,drive=drive{disk_index}"])
        # elif interface == "sd":
        #    options.extend(["-drive", 'file={},id=drive{},index={}{}'.format(disk, disk_index, disk_index, extra_drive_options)])
        #    options.extend(["-device", 'sd-card,drive=drive{},id=drive{}'.format(disk_index, disk_index, disk_index)])
        else:
            options.extend(
                [
                    "-drive",
                    f"file={disk},if={interface},index={disk_index},media=disk,id=drive{disk_index}{extra_drive_options}",
                ]
            )
        return options

    async def _disk_options(self):
        options = []
        qemu_img_path = self._get_qemu_img()

        drives = ["a", "b", "c", "d"]

        for disk_index, drive in enumerate(drives):
            # prioritize config disk over normal disks
            if drive == "d" and self._create_config_disk:
                continue

            disk_image = getattr(self, f"_hd{drive}_disk_image")
            if not disk_image:
                continue

            interface = getattr(self, f"hd{drive}_disk_interface")
            disk_name = f"hd{drive}"
            if not os.path.isfile(disk_image) or not os.path.exists(disk_image):
                if os.path.islink(disk_image):
                    raise QemuError(
                        f"'{disk_name}' disk image linked to '{os.path.realpath(disk_image)}' is not accessible"
                    )
                else:
                    raise QemuError(f"'{disk_image}' is not accessible")
            else:
                try:
                    # check for corrupt disk image
                    retcode = await self._qemu_img_exec([qemu_img_path, "check", disk_image])
                    # ignore retcode == 1, one reason is that the image is encrypted and
                    # there is no encrypt.key-secret available
                    if retcode == 3:
                        # image has leaked clusters, but is not corrupted, let's try to fix it
                        log.warning(f"Disk image '{disk_image}' has leaked clusters")
                        if await self._qemu_img_exec([qemu_img_path, "check", "-r", "leaks", f"{disk_image}"]) == 3:
                            self.project.emit(
                                "log.warning",
                                {"message": f"Disk image '{disk_image}' has leaked clusters and could not be fixed"},
                            )
                    elif retcode == 2:
                        # image is corrupted, let's try to fix it
                        log.warning(f"Disk image '{disk_image}' is corrupted")
                        if await self._qemu_img_exec([qemu_img_path, "check", "-r", "all", f"{disk_image}"]) == 2:
                            self.project.emit(
                                "log.warning",
                                {"message": f"Disk image '{disk_image}' is corrupted and could not be fixed"},
                            )
                except (OSError, subprocess.SubprocessError) as e:
                    stdout = self.read_qemu_img_stdout()
                    raise QemuError(f"Could not check '{disk_name}' disk image: {e}\n{stdout}")

                if drive == "a" and not self._uefi and not self._bios_image:
                    await self._warn_if_uefi_disk_in_bios_mode(disk_image)

            if self.linked_clone and os.path.dirname(disk_image) != self.working_dir:
                # cloned_disk_image = os.path.splitext(os.path.basename(disk_image))
                disk = os.path.join(self.working_dir, f"{disk_name}_disk.qcow2")
                if not os.path.exists(disk):
                    # create the disk
                    await self._create_linked_clone(disk_name, disk_image, disk)
                else:
                    backing_file_format = await self._find_disk_file_format(disk_image)
                    if not backing_file_format:
                        raise QemuError(f"Could not detect format for disk image '{disk_image}'")
                    # Rebase the image. This is in case the base image moved to a different directory,
                    # which will be the case if we imported a portable project. This uses
                    # get_abs_image_path(hdX_disk_image) and ignores the old base path embedded
                    # in the qcow2 file itself.
                    try:
                        qcow2 = Qcow2(disk)
                        await qcow2.rebase(qemu_img_path, disk_image, backing_file_format)
                    except (Qcow2Error, OSError) as e:
                        raise QemuError(f"Could not use qcow2 disk image '{disk_image}' for {disk_name} {e}")

            else:
                disk = disk_image

            options.extend(await self._disk_interface_options(disk, disk_index, interface))

        # config disk
        disk_image = self.config_disk_image
        if disk_image and self._create_config_disk:
            disk_name = self.config_disk_name
            disk = os.path.join(self.working_dir, disk_name)
            if self.hdd_disk_interface == "none":
                # use the HDA interface type if none has been configured for HDD
                self.hdd_disk_interface = getattr(self, "hda_disk_interface", "none")
            await self._import_config()
            disk_exists = os.path.exists(disk)
            if not disk_exists:
                try:
                    shutil.copyfile(disk_image, disk)
                    disk_exists = True
                except OSError as e:
                    log.warning(f"Could not create '{disk_name}' disk image: {e}")
            if disk_exists:
                options.extend(await self._disk_interface_options(disk, 3, self.hdd_disk_interface, "raw"))

        return options

    def _cdrom_option(self, name=None):
        options = []
        for slot, image_name in enumerate(("cdrom_image", "cdrom2_image")):
            image = getattr(self, image_name)
            if name not in (None, image_name) or not image:
                continue
            if not os.path.isfile(image):
                if os.path.islink(image):
                    raise QemuError(f"cdrom image '{image}' linked to '{os.path.realpath(image)}' is not accessible")
                raise QemuError(f"cdrom image '{image}' is not accessible")
            interface = self.cdrom_interface if slot == 0 else self.cdrom2_interface
            if interface == "sata":
                # Separate IDs avoid collisions with SATA hard disk controllers.
                options.extend(
                    [
                        "-device",
                        f"ich9-ahci,id=cdrom-ahci{slot}",
                        "-drive",
                        f"file={image.replace(',', ',,')},if=none,id=sata-cdrom{slot},media=cdrom,readonly=on",
                        "-device",
                        f"ide-cd,drive=sata-cdrom{slot},bus=cdrom-ahci{slot}.0",
                    ]
                )
            elif slot == 0:
                if self._hdc_disk_image and self._hdc_disk_interface == "ide":
                    raise QemuError("You cannot use an IDE hdc disk and a CDROM image at the same time")
                options.extend(["-cdrom", image.replace(",", ",,")])
            else:
                disk_interface = self._hdd_disk_interface
                if self._create_config_disk and disk_interface == "none":
                    disk_interface = self._hda_disk_interface
                if (self._hdd_disk_image or self._create_config_disk) and disk_interface == "ide":
                    raise QemuError("You cannot use an IDE hdd disk and a second CDROM image at the same time")
                options.extend(
                    [
                        "-drive",
                        f"file={image.replace(',', ',,')},if=ide,index=3,media=cdrom,readonly=on",
                    ]
                )
        return options

    def _bios_option(self):

        options = []
        if self._bios_image:
            if self._uefi:
                raise QemuError("Cannot use a bios image and the UEFI boot mode at the same time")
            if not os.path.isfile(self._bios_image) or not os.path.exists(self._bios_image):
                if os.path.islink(self._bios_image):
                    raise QemuError(
                        f"bios image '{self._bios_image}' linked to '{os.path.realpath(self._bios_image)}' is not accessible"
                    )
                else:
                    raise QemuError(f"bios image '{self._bios_image}' is not accessible")
            options.extend(["-bios", self._bios_image.replace(",", ",,")])

        elif self._uefi:
            if self.platform == "aarch64":
                firmware_dir = Path(self.manager.config.settings.Qemu.aavmf_firmware_dir)
                firmware_name = "AAVMF_CODE.fd"
                vars_name = "AAVMF_VARS.fd"
            else:
                firmware_dir = Path(self.manager.config.settings.Qemu.ovmf_firmware_dir)
                firmware_name = "OVMF_CODE_4M.fd"
                vars_name = "OVMF_VARS_4M.fd"
            log.debug(f"Using UEFI firmware directory: {firmware_dir}")
            old_ovmf_vars_path = os.path.join(self.working_dir, "OVMF_VARS.fd")
            if self.platform != "aarch64" and os.path.exists(old_ovmf_vars_path):
                # the node has its own UEFI variables store already, we must also use the old UEFI firmware
                firmware_path = self.manager.get_abs_image_path("OVMF_CODE.fd")
                vars_node_path = old_ovmf_vars_path
            else:
                system_firmware_path = next(
                    (f for f in firmware_dir.glob("*.fd") if f.name.lower() == firmware_name.lower()), None
                )
                if system_firmware_path:
                    firmware_path = str(system_firmware_path)
                else:
                    # otherwise, get the UEFI firmware from the images directory
                    firmware_path = self.manager.get_abs_image_path(firmware_name)

                # Each node must have its own writable UEFI variables store.
                vars_node_path = os.path.join(self.working_dir, vars_name)
                if not os.path.exists(vars_node_path):
                    system_vars_path = next(
                        (f for f in firmware_dir.glob("*.fd") if f.name.lower() == vars_name.lower()), None
                    )
                    if system_vars_path:
                        vars_path = str(system_vars_path)
                    else:
                        vars_path = self.manager.get_abs_image_path(vars_name)
                    try:
                        shutil.copyfile(vars_path, vars_node_path)
                    except OSError as e:
                        raise QemuError(f"Cannot copy {vars_name} file to the node working directory: {e}")

            log.debug(f"Configuring UEFI boot mode using firmware file: '{firmware_path}'")
            options.extend(["-drive", f"file={firmware_path},if=pflash,unit=0,format=raw,readonly=on"])
            options.extend(["-drive", f"file={vars_node_path},if=pflash,unit=1,format=raw"])

            # edk2 firmware requires a Random Number Generator (RNG) device in order to turn network adapters on
            options.extend(["-object", "rng-random,filename=/dev/urandom,id=rng0"])
            options.extend(["-device", "virtio-rng-pci,rng=rng0"])
        return options

    def _linux_boot_options(self):

        options = []
        if self._initrd:
            if not os.path.isfile(self._initrd) or not os.path.exists(self._initrd):
                if os.path.islink(self._initrd):
                    raise QemuError(
                        f"initrd file '{self._initrd}' linked to '{os.path.realpath(self._initrd)}' is not accessible"
                    )
                else:
                    raise QemuError(f"initrd file '{self._initrd}' is not accessible")
            options.extend(["-initrd", self._initrd.replace(",", ",,")])
        if self._kernel_image:
            if not os.path.isfile(self._kernel_image) or not os.path.exists(self._kernel_image):
                if os.path.islink(self._kernel_image):
                    raise QemuError(
                        f"kernel image '{self._kernel_image}' linked to '{os.path.realpath(self._kernel_image)}' is not accessible"
                    )
                else:
                    raise QemuError(f"kernel image '{self._kernel_image}' is not accessible")
            options.extend(["-kernel", self._kernel_image.replace(",", ",,")])
        if self._kernel_command_line:
            options.extend(["-append", self._kernel_command_line])
        return options

    async def _start_swtpm(self):
        """
        Start swtpm (TPM emulator)
        """

        tpm_dir = os.path.join(self.working_dir, "tpm")
        os.makedirs(tpm_dir, exist_ok=True)
        tpm_sock = os.path.join(self.temporary_directory, "swtpm.sock")
        swtpm = shutil.which("swtpm")
        if not swtpm:
            raise QemuError("Could not find swtpm (TPM emulator)")
        swtpm_version = await self.manager.get_swtpm_version(swtpm)
        if swtpm_version and parse_version(swtpm_version) < parse_version("0.8.0"):
            # swtpm >= version 0.8.0 is required
            raise QemuError(f"swtpm version 0.8.0 or above must be installed (detected version is {swtpm_version})")
        try:
            command = [
                swtpm,
                "socket",
                "--tpm2",
                "--tpmstate",
                f"dir={tpm_dir}",
                "--ctrl",
                f"type=unixio,path={tpm_sock},terminate",
            ]
            command_string = " ".join(shlex.quote(s) for s in command)
            log.debug(f"Starting swtpm (TPM emulator) with: {command_string}")
            self._swtpm_process = subprocess.Popen(command, cwd=self.working_dir)
            log.debug("swtpm (TPM emulator) has started")
        except (OSError, subprocess.SubprocessError) as e:
            raise QemuError(f"Could not start swtpm (TPM emulator): {e}")

    def _stop_swtpm(self):
        """
        Stop swtpm (TPM emulator)
        """

        if self._swtpm_process and self._swtpm_process.returncode is None:
            self._swtpm_process.terminate()
            self._swtpm_process = None

    def _tpm_options(self):
        """
        Return the TPM options for Qemu.
        """

        tpm_sock = os.path.join(self.temporary_directory, "swtpm.sock")
        if not os.path.exists(tpm_sock):
            raise QemuError(f"swtpm socket file '{tpm_sock}' does not exist")
        options = [
            "-chardev",
            f"socket,id=chrtpm,path={tpm_sock}",
            "-tpmdev",
            "emulator,id=tpm0,chardev=chrtpm",
            "-device",
            "tpm-tis,tpmdev=tpm0",
        ]
        return options

    async def _network_options(self, additional_options=()):

        network_options = []
        network_options.extend(
            ["-net", "none"]
        )  # we do not want any user networking back-end if no adapter is connected.
        pcie_enabled = self._uses_pcie_network_layout(additional_options)
        malta = (
            self.platform in ("mips", "mipsel", "mips64", "mips64el")
            and self._machine_type(additional_options) == "malta"
        )

        # PCIe network layout support:
        # x86 guests (i386 and x86_64) default to q35; ARM64 guests default to virt.
        # Explicit selections outside those machine families use the legacy PCI layout.
        #
        # PCIe-capable NICs (e1000e, igb, virtio-net-pci, and vmxnet3) each attach
        # to a dedicated PCIe root port at downstream slot 0. Root ports are grouped into
        # eight functions per root-bus slot. This gives path-based Linux interface names
        # a consistent bus/slot pattern, such as enp1s0, enp2s0, and enp3s0.
        # Exact names and bus numbers still depend on guest firmware, naming policy, and
        # other devices. Legacy NICs such as e1000 and rtl8139 continue to share PCI
        # bridges, with up to 32 NICs per bridge group.
        #
        # The PCIe layout supports at most 232 NIC root ports; disks, graphics, USB, and
        # user-supplied devices can impose lower resource limits. NICs with I/O BARs
        # (e1000e and igb) each consume an I/O bridge window. At most nine such
        # root ports and legacy PCI bridge groups are allowed in total to avoid
        # exhausting PCI I/O space. Use virtio-net-pci or vmxnet3 for large PCIe
        # NIC configurations. The existing 275-NIC limit remains available with legacy
        # NICs on shared bridges.

        custom_adapters = [self._get_custom_adapter_settings(n) for n in range(self.adapters)]
        adapter_types = [settings.get("adapter_type", self._adapter_type) for settings in custom_adapters]
        pcie_adapters = {
            n for n, adapter_type in enumerate(adapter_types) if pcie_enabled and adapter_type in PCIE_ADAPTER_TYPES
        }
        if len(pcie_adapters) > MAX_PCIE_ADAPTERS:
            raise QemuError(f"At most {MAX_PCIE_ADAPTERS} PCIe network adapters are supported")
        if pcie_enabled:
            io_ports = sum(adapter_types[n] in ("e1000e", "igb") for n in pcie_adapters)
            legacy_bridges = (self.adapters - len(pcie_adapters) + 31) // 32
            if io_ports + legacy_bridges > 9:
                raise QemuError(
                    "The network layout exceeds PCI I/O space: at most 9 I/O-bearing root ports "
                    "and legacy PCI bridge groups are supported in total; use virtio-net-pci or vmxnet3"
                )
        # Eight root-port functions per slot, leaving slots 0, 1 and 31 for platform devices.
        for port_number, adapter_number in enumerate(sorted(pcie_adapters)):
            slot, function = 2 + port_number // 8, port_number % 8
            network_options.extend(
                [
                    "-device",
                    f"pcie-root-port,id=gns3-pcie-{adapter_number},bus=pcie.0,"
                    f"addr=0x{slot:x}.{function},multifunction=on,chassis={port_number + 1},hotplug=off",
                ]
            )

        # Legacy PCI NICs share bridges to avoid exhausting the 64 KiB I/O space.
        # Each 32 PCI device we need to add a PCI bridge with max 9 bridges
        # Reserve 32 devices on root pci_bridge,
        # since the number of devices used by templates may differ significantly
        # and pci_bridges also consume IDs.
        # Move network devices to their own bridge
        pci_devices_reserved = 32
        pci_bridges_created = 0
        pci_device_id = pci_devices_reserved
        for adapter_number, adapter in enumerate(self._ethernet_adapters):
            mac = int_to_macaddress(macaddress_to_int(self._mac_address) + adapter_number)

            nio = adapter.get_nio(0)

            custom_adapter = custom_adapters[adapter_number]
            adapter_type = adapter_types[adapter_number]
            custom_mac_address = custom_adapter.get("mac_address")
            if custom_mac_address:
                mac = int_to_macaddress(macaddress_to_int(custom_mac_address))

            device_string = f"{adapter_type},mac={mac}"
            if adapter_type == "virtio-net-pci":
                device_string = f"{device_string},speed=10000,duplex=full"
            if adapter_number in pcie_adapters:
                device_string = f"{device_string},bus=gns3-pcie-{adapter_number},addr=0x00"
            else:
                bridge_id = math.floor(pci_device_id / 32)
                if pci_bridges_created < bridge_id:
                    if malta:
                        # Malta has a conventional PCI root bus and no Intel DMI bridge.
                        # Let QEMU choose a free slot alongside the onboard devices.
                        network_options.extend(
                            ["-device", f"pci-bridge,id=pci-bridge{bridge_id},chassis_nr={bridge_id},shpc=off"]
                        )
                    else:
                        network_options.extend(["-device", f"i82801b11-bridge,id=dmi_pci_bridge{bridge_id}"])
                        network_options.extend(
                            [
                                "-device",
                                f"pci-bridge,id=pci-bridge{bridge_id},bus=dmi_pci_bridge{bridge_id},chassis_nr=0x1,addr=0x{bridge_id},shpc=off",
                            ]
                        )
                    pci_bridges_created += 1
                addr = pci_device_id % 32
                device_string = f"{device_string},bus=pci-bridge{bridge_id},addr=0x{addr:02x}"
                pci_device_id += 1
            # Every adapter is backed by its own TAP (created before launch,
            # see _create_taps): the netdev is a kernel-side interface the
            # link attaches to, not a UDP socket into uBridge. A legacy
            # NIOTAP NIO still names its own device.
            if isinstance(nio, NIOTAP):
                tap = nio.tap_device
            else:
                tap = self._kernel_host_ifc(adapter_number) or self._tap_name(adapter_number)
            network_options.extend(["-device", f"{device_string},netdev=gns3-{adapter_number}"])
            if self._tap_datapath or isinstance(nio, NIOTAP):
                # vnet_hdr=off: with QEMU's default virtio-net header the
                # guest NIC offloads TCP/UDP checksums and TSO to the TAP.
                # A kernel bridge finishes such frames, but the uBridge relay
                # (cloud, NAT, ...) copies them off the TAP as they are, so
                # receivers drop them. Without the header QEMU and the guest
                # send finished frames, as with the 2.x socket netdev.
                network_options.extend(
                    ["-netdev", f"tap,id=gns3-{adapter_number},ifname={tap},script=no,downscript=no,vnet_hdr=off"]
                )
            else:
                # Legacy datapath (uBridge without the tap module): QEMU talks
                # UDP to a local tunnel, and uBridge relays it to the peer.
                if adapter_number not in self._local_udp_tunnels:
                    self._local_udp_tunnels[adapter_number] = self._create_local_udp_tunnel()
                tunnel_nio = self._local_udp_tunnels[adapter_number][0]
                network_options.extend(
                    [
                        "-netdev",
                        "socket,id=gns3-{},udp={}:{},localaddr={}:{}".format(
                            adapter_number, tunnel_nio.rhost, tunnel_nio.rport, "127.0.0.1", tunnel_nio.lport
                        ),
                    ]
                )

        return network_options

    async def _disable_graphics(self):
        """
        Disable graphics for Qemu if no graphics options are specified.
        """

        if any(opt in self._options for opt in ["-display", "-nographic", "-curses", "-sdl", "spice", "-vnc"]):
            return []
        return ["-display", "none"]

    async def _run_with_hardware_acceleration(self, qemu_path, options):
        """
        Check if we can run Qemu with hardware acceleration

        :param qemu_path: Path to qemu
        :param options: String of qemu user options
        :returns: Boolean True if we need to enable hardware acceleration
        """

        enable_hardware_accel = self.manager.config.settings.Qemu.enable_hardware_acceleration
        require_hardware_accel = self.manager.config.settings.Qemu.require_hardware_acceleration
        if enable_hardware_accel and "-machine accel=tcg" not in options:
            supported_binaries = ["qemu-system-x86_64", "qemu-system-i386", "qemu-kvm"]
            if platform.machine() in ("aarch64", "arm64"):
                supported_binaries = ["qemu-system-aarch64"]
            if os.path.basename(qemu_path) not in supported_binaries:
                if require_hardware_accel:
                    raise QemuError(
                        "Hardware acceleration can only be used with the following Qemu executables: {}".format(
                            ", ".join(supported_binaries)
                        )
                    )
                else:
                    return False

            if not os.path.exists("/dev/kvm"):
                if require_hardware_accel:
                    raise QemuError(
                        "KVM acceleration cannot be used (/dev/kvm doesn't exist). It is possible to turn off KVM support in the gns3_server.conf by adding enable_hardware_acceleration = false to the [Qemu] section."
                    )
                else:
                    return False
            return True
        return False

    def _kvmclock_off_reason(self):
        """
        Returns why kvmclock and the TSC deadline timer must be turned off for this KVM guest.

        :returns: reason (string) or None to keep them
        """

        kvmclock = self.manager.config.settings.Qemu.kvmclock
        if kvmclock == "disabled":
            return "kvmclock = disabled in the [Qemu] server settings"
        if kvmclock == "auto":
            clocksource = host_clocksource()
            if clocksource in HYPERV_CLOCKSOURCES:
                return (
                    f"the host runs on Hyper-V without a usable TSC (clocksource {clocksource}), "
                    "set kvmclock = enabled in the [Qemu] server settings to keep them"
                )
        return None

    def _kvmclock_off_options(self, additional_options):
        """
        Turns kvmclock and the TSC deadline timer off on the -cpu of the additional
        options (except the features it sets itself) or, without one, on QEMU's
        default CPU model.

        :param additional_options: additional options (list), updated in place
        :returns: options to add to the command line
        """

        for index in range(len(additional_options) - 2, -1, -1):
            if additional_options[index] in ("-cpu", "--cpu"):
                for feature in KVMCLOCK_OFF_FEATURES:
                    if feature not in additional_options[index + 1]:
                        additional_options[index + 1] += f",{feature}=off"
                return []
        cpu_model = "qemu32" if self._platform == "i386" else "qemu64"
        return ["-cpu", ",".join([cpu_model] + [f"{feature}=off" for feature in KVMCLOCK_OFF_FEATURES])]

    async def _clear_save_vm_stated(self, snapshot_name="GNS3_SAVED_STATE"):

        drives = ["a", "b", "c", "d"]
        qemu_img_path = self._get_qemu_img()
        for disk_index, drive in enumerate(drives):
            disk_image = getattr(self, f"_hd{drive}_disk_image")
            if not disk_image:
                continue
            try:
                if self.linked_clone:
                    disk = os.path.join(self.working_dir, f"hd{drive}_disk.qcow2")
                else:
                    disk = disk_image
                if not os.path.exists(disk):
                    continue
                output = await subprocess_check_output(qemu_img_path, "info", "--output=json", disk)
                if output:
                    try:
                        json_data = json.loads(output)
                    except ValueError as e:
                        raise QemuError(
                            f"Invalid JSON data returned by qemu-img while looking for the Qemu VM saved state snapshot: {e}"
                        )
                    if "snapshots" in json_data:
                        for snapshot in json_data["snapshots"]:
                            if snapshot["name"] == snapshot_name:
                                # delete the snapshot
                                command = [qemu_img_path, "snapshot", "-d", snapshot_name, disk]
                                retcode = await self._qemu_img_exec(command)
                                if retcode:
                                    stdout = self.read_qemu_img_stdout()
                                    log.warning(f"Could not delete saved VM state from disk {disk}: {stdout}")
                                else:
                                    log.debug(f"Deleted saved VM state from disk {disk}")
            except subprocess.SubprocessError as e:
                raise QemuError(f"Error while looking for the Qemu VM saved state snapshot: {e}")

    async def _saved_state_option(self, snapshot_name="GNS3_SAVED_STATE"):

        drives = ["a", "b", "c", "d"]
        qemu_img_path = self._get_qemu_img()
        for disk_index, drive in enumerate(drives):
            disk_image = getattr(self, f"_hd{drive}_disk_image")
            if not disk_image:
                continue
            try:
                if self.linked_clone:
                    disk = os.path.join(self.working_dir, f"hd{drive}_disk.qcow2")
                else:
                    disk = disk_image
                if not os.path.exists(disk):
                    continue
                output = await subprocess_check_output(qemu_img_path, "info", "--force-share", "--output=json", disk)
                if output:
                    try:
                        json_data = json.loads(output)
                    except ValueError as e:
                        raise QemuError(
                            f"Invalid JSON data returned by qemu-img while looking for the Qemu VM saved state snapshot: {e}"
                        )
                    if "snapshots" in json_data:
                        for snapshot in json_data["snapshots"]:
                            if snapshot["name"] == snapshot_name:
                                log.debug(
                                    f'QEMU VM "{self._name}" [{self.id}] VM saved state detected (snapshot name: {snapshot_name})'
                                )
                                return ["-loadvm", snapshot_name.replace(",", ",,")]

            except subprocess.SubprocessError as e:
                raise QemuError(f"Error while looking for the Qemu VM saved state snapshot: {e}")
        return []

    async def _build_command(self):
        """
        Command to start the QEMU process.
        (to be passed to subprocess.Popen())
        """

        self._qemu_version = await self.manager.get_qemu_version(self.qemu_path)
        if self._qemu_version and parse_version(self._qemu_version) < parse_version("6.2.0"):
            raise QemuError("Qemu version 6.2 or later is required to run Qemu VMs")
        vm_name = self._name.replace(",", ",,")
        project_path = self.project.path.replace(",", ",,")
        additional_options = self._options.strip()
        additional_options = additional_options.replace("%vm-name%", '"' + vm_name.replace('"', '\\"') + '"')
        additional_options = additional_options.replace("%vm-id%", self._id)
        additional_options = additional_options.replace("%project-id%", self.project.id)
        additional_options = additional_options.replace("%project-path%", '"' + project_path.replace('"', '\\"') + '"')
        additional_options = additional_options.replace("%guest-cid%", str(self._guest_cid))
        if self._console_type != "none" and self._console:
            additional_options = additional_options.replace("%console-port%", str(self._console))
        try:
            additional_opt_list = shlex.split(additional_options)
        except ValueError as e:
            raise QemuError(f"Invalid additional options: {additional_options} error {e}")
        allow_unsafe_options = self.manager.config.settings.Qemu.allow_unsafe_options
        if allow_unsafe_options is False:
            for opt in additional_opt_list:
                if opt in FORBIDDEN_OPTIONS:
                    raise QemuError(f"Forbidden additional option: {opt}")
        machine_options = self._machine_options(additional_opt_list)
        command = [self.qemu_path]
        command.extend(["-name", vm_name])
        command.extend(["-m", f"{self._ram}M"])
        # set the maximum number of the hotpluggable CPUs to match the number of CPUs to avoid issues.
        maxcpus = self._maxcpus
        if self._cpus > maxcpus:
            maxcpus = self._cpus
        command.extend(["-smp", f"cpus={self._cpus},maxcpus={maxcpus},sockets=1"])
        command.extend(machine_options)
        kvm_enabled = False
        if await self._run_with_hardware_acceleration(self.qemu_path, self._options):
            command.extend(["-machine", "accel=kvm"])
            kvm_enabled = True
        else:
            self.project.emit(
                "log.warning",
                {
                    "message": f'QEMU VM "{self._name}": KVM hardware acceleration is not available, performance will be reduced'
                },
            )
        command.extend(["-boot", f"order={self._boot_priority}"])
        # Reserve root-port addresses before other devices receive automatic PCI addresses.
        command.extend(await self._network_options(additional_opt_list))
        command.extend(self._cdrom_option())
        command.extend(await self._disk_options())
        # After the node's own disks: virtio disks get their PCI slots in command-line order, and the
        # first one is what the firmware boots from.
        command.extend(media_options(self))
        command.extend(self._linux_boot_options())
        if "-uuid" not in additional_options:
            command.extend(["-uuid", self._id])
        command.extend(self._console_options())
        command.extend(self._aux_options())
        command.extend(self._monitor_options())
        # bios options must be last to have predictable NIC numbering, see https://github.com/GNS3/gns3-server/issues/2838
        command.extend(self._bios_option())
        if self.on_close != "save_vm_state":
            await self._clear_save_vm_stated()
        else:
            command.extend(await self._saved_state_option())
        if self._console_type in ("telnet", "ssh"):
            command.extend(await self._disable_graphics())
        if self._tpm:
            command.extend(self._tpm_options())
        if kvm_enabled:
            kvmclock_off_reason = self._kvmclock_off_reason()
            if kvmclock_off_reason:
                log.info(
                    f'QEMU VM "{self._name}" [{self._id}]: kvmclock and TSC deadline timer turned off, '
                    f"{kvmclock_off_reason}"
                )
                command.extend(self._kvmclock_off_options(additional_opt_list))
        command.extend(additional_opt_list)
        return command

    def asdict(self):
        answer = {"project_id": self.project.id, "node_id": self.id, "node_directory": self.working_path}
        # Qemu has a long list of options. The JSON schema is the single source of information
        for field in Qemu.model_json_schema()["properties"]:
            if field not in answer:
                try:
                    answer[field] = getattr(self, field)
                except AttributeError:
                    pass

        for drive in ["a", "b", "c", "d"]:
            disk_image = getattr(self, f"_hd{drive}_disk_image")
            if not disk_image:
                continue
            answer[f"hd{drive}_disk_image"] = self.manager.get_relative_image_path(disk_image, self.working_dir)
            local_disk = os.path.join(self.working_dir, f"hd{drive}_disk.qcow2")
            if os.path.exists(local_disk):
                try:
                    qcow2 = Qcow2(local_disk)
                    if qcow2.backing_file:
                        # update disk image path to the local disk image and add the backing file name in the answer
                        answer[f"hd{drive}_disk_image_backing_file"] = os.path.basename(qcow2.backing_file)
                        answer[f"hd{drive}_disk_image"] = os.path.basename(local_disk)
                except (Qcow2Error, OSError) as e:
                    log.error(f"Could not read qcow2 disk image '{local_disk}': {e}")
                    continue
                # only compute the md5sum if the disk exists to avoid computing one for a backing file
                answer[f"hd{drive}_disk_image_md5sum"] = md5sum(local_disk, self.working_dir)

        answer["cdrom_image"] = self.manager.get_relative_image_path(self._cdrom_image, self.working_dir)
        answer["cdrom_image_md5sum"] = md5sum(self._cdrom_image, self.working_dir)
        answer["cdrom2_image"] = self.manager.get_relative_image_path(self._cdrom2_image, self.working_dir)
        answer["cdrom2_image_md5sum"] = md5sum(self._cdrom2_image, self.working_dir)
        answer["bios_image"] = self.manager.get_relative_image_path(self._bios_image, self.working_dir)
        answer["bios_image_md5sum"] = md5sum(self._bios_image, self.working_dir)
        answer["initrd"] = self.manager.get_relative_image_path(self._initrd, self.working_dir)
        answer["initrd_md5sum"] = md5sum(self._initrd, self.working_dir)
        answer["kernel_image"] = self.manager.get_relative_image_path(self._kernel_image, self.working_dir)
        answer["kernel_image_md5sum"] = md5sum(self._kernel_image, self.working_dir)
        return answer
