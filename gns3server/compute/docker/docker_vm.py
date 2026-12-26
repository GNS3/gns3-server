#
# Copyright (C) 2015 GNS3 Technologies Inc.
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
Docker container instance.
"""

import asyncio
import contextlib
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import NamedTuple

import aiohttp
import psutil

from gns3server.compute.compute_error import ComputeError
from gns3server.compute.ubridge.ubridge_error import UbridgeNamespaceError
from gns3server.config import Config
from gns3server.services.configurations.shared.node_lease import lifecycle_action, node_lease
from gns3server.services.configurations.shared.startup_journal import mark_started
from gns3server.utils import int_to_macaddress, macaddress_to_int
from gns3server.utils.asyncio import monitor_process, wait_for_file_creation, wait_run_in_executor
from gns3server.utils.asyncio.raw_command_server import AsyncioRawCommandServer
from gns3server.utils.asyncio.ssh_server import AsyncioSSHServer
from gns3server.utils.asyncio.telnet_server import AsyncioTelnetServer
from gns3server.utils.hostname import is_rfc1123_hostname_valid

from ..adapters.ethernet_adapter import EthernetAdapter
from ..base_node import BaseNode
from ..error import ImageMissingError
from ..nios.nio_bridge import NIOBridge
from ..nios.nio_udp import NIOUDP
from .docker_error import DockerError, DockerHttp404Error, DockerHttp409Error
from .docker_kernel_datapath import DockerKernelDatapathMixin

log = logging.getLogger(__name__)


class _HostBind(NamedTuple):
    """A host path bind parsed from an extra_volumes entry ("host:container:rw" or "host:container:ro")."""

    source: str
    target: str
    read_only: bool


class _BindParse(NamedTuple):
    """
    Outcome of parsing an extra_volumes entry as a host path bind.

    bind is set only for a valid bind entry. error, when set, is a
    ready-to-raise refusal message. Bind-shaped errors (a bare
    "host:container" pair, an unsupported mount option suffix) are reported
    only when the allow_host_binds gate is enabled, so gate-off servers keep
    the plain "host binds are disabled" refusal; the "colon in a container
    path" error is gate-independent, because such an entry is invalid as a
    plain container path too.
    """

    bind: _HostBind | None
    error: str | None
    bind_shaped: bool


# Maximum symlink hops followed when seeding a volume whose in-image path is
# a symlink (e.g. XRd's /xr-storage/config -> /xr-storage-shadow/config).
_MAX_SEED_SYMLINK_HOPS = 8

# Outcomes of seeding one volume from the image. The distinction matters
# for the .gns3_perms record: only a volume the image demonstrably does not
# provide gets the not_in_image marker — an empty-but-maybe-seedable volume
# stays record-less so the next create() re-seeds it.
_SEED_SEEDED = "seeded"  # image content copied onto the host directory
_SEED_NOT_IN_IMAGE = "not_in_image"  # the image provides nothing at the volume path
_SEED_EMPTY = "empty"  # starts empty, but the image may still provide it


# GNS3_* environment knobs honored only by vendor-class nodes (VendorDockerVM
# and its IOL subclass; the class is selected by console_type=docker_exec or
# the GNS3_UNIX_SOCKET_NIO= / GNS3_IOL_RUNNER= markers -- see
# utils/docker_node_type.py). A standard node carrying any of them is refused
# at create time instead of silently ignoring the entry. GNS3_SYSCTLS and the
# GNS3_MASK_* knobs stay available to every class (the official FRR appliance,
# a standard node, consumes GNS3_SYSCTLS); GNS3_UNIX_SOCKET_NIO and
# GNS3_IOL_RUNNER are not in this set because they are class markers, not
# knobs.
_VENDOR_ONLY_ENV_KNOBS = frozenset(
    {
        "GNS3_SHM_SIZE",
        "GNS3_DEVICES",
        "GNS3_SKIP_INIT",
        "GNS3_INTERFACE_NAMES",
        "GNS3_RAISE_INTERFACES",
        "GNS3_CONSOLE_CMD",
        "GNS3_CONSOLE_RESIZE",
        "GNS3_UNIX_SOCKET_DIR",
        "GNS3_STOP_TIMEOUT",
    }
)


class DockerVM(DockerKernelDatapathMixin, BaseNode):
    """
    Docker container implementation.

    :param name: Docker container name
    :param node_id: Node identifier
    :param project: Project instance
    :param manager: Manager instance
    :param image: Docker image
    :param console: TCP console port
    :param console_type: console type
    :param aux: TCP aux console port
    :param aux_type: auxiliary console type
    :param console_resolution: Resolution of the VNC display
    :param console_http_port: Port to redirect HTTP queries
    :param console_http_path: Url part with the path of the web interface
    :param extra_hosts: Hosts which will be written into /etc/hosts into docker conainer
    :param extra_volumes: Additional directories to make persistent
    """

    # Displays already given to a node of this server: nodes are created in
    # parallel when a project is opened, and the X socket only appears once
    # Xvnc has started, so the filesystem alone cannot tell they are taken.
    _reserved_displays: set[int] = set()

    # systemd units masked by GNS3_MASK_UDEV=1: the udev daemon, its activation
    # sockets and the coldplug/settle triggers. Masking them stops a privileged
    # systemd container from replaying device events on the host.
    _UDEV_UNITS = (
        "systemd-udevd.service",
        "systemd-udevd-control.socket",
        "systemd-udevd-kernel.socket",
        "systemd-udev-trigger.service",
        "systemd-udev-settle.service",
    )

    # udevadm binary paths also null-bound by GNS3_MASK_UDEV=1. NOS startup
    # scripts call udevadm directly -- Cisco XRd's xr_startup.sh runs
    # `udevadm trigger --action=add --parent-match=<usb device>` (USB license
    # dongle probing), which synthesizes uevents into the host kernel from a
    # privileged container and reconnects host USB devices. Masking the units
    # alone does not stop this; the binary must be neutralized too. XRd boots
    # fine without udevadm (interfaces are pre-created by GNS3).
    _UDEVADM_PATHS = (
        "/bin/udevadm",
        "/sbin/udevadm",
        "/usr/bin/udevadm",
    )
    _INTERFACE_STATUS_RESYNC_INTERVAL = 10

    # Whether this class participates in the .gns3_perms ownership contract
    # (seed-time record, start-time native restore). Subclasses that map the
    # image to the server uid themselves (IOL's runner) or have no shell for
    # the busybox passes opt out.
    _MANAGES_VOLUME_OWNERSHIP = True

    def __init__(
        self,
        name,
        node_id,
        project,
        manager,
        image,
        console=None,
        aux=None,
        start_command=None,
        adapters=None,
        mac_address="",
        environment=None,
        console_type="telnet",
        aux_type="none",
        console_resolution="1024x768",
        console_http_port=80,
        console_http_path="/",
        extra_hosts=None,
        extra_volumes=[],
        extra_configs=None,
        memory=0,
        cpus=0,
        privileged=None,
        image_digest=None,
    ):

        if not is_rfc1123_hostname_valid(name):
            raise DockerError(f"'{name}' is an invalid name to create a Docker node")

        super().__init__(
            name, node_id, project, manager, console=console, console_type=console_type, aux=aux, aux_type=aux_type
        )

        # force the latest image if no version is specified
        if ":" not in image:
            image = f"{image}:latest"
        self._image = image
        # image id expected by the controller (set when the image is available on
        # the controller host): a different local image under the same tag is
        # treated as missing so the controller re-syncs the expected version
        self._image_digest = image_digest
        # assign through the property setters so creation and updates apply
        # the same value normalization (e.g. "" -> None)
        self.start_command = start_command
        self.environment = environment
        self._cid = None
        self._ethernet_adapters = []
        self._temporary_directory = None
        self._telnet_servers = []
        self._vnc_process = None
        self._vncconfig_process = None
        self._console_resolution = console_resolution
        self.console_http_path = console_http_path
        self._console_http_port = console_http_port
        self._console_websocket = None
        self.extra_hosts = extra_hosts
        self.extra_volumes = extra_volumes
        # Image ID captured at create time (see _mount_binds): unlike the
        # image tag it keeps resolving even if the tag is removed later.
        self._image_id = None
        self._extra_configs = extra_configs or []
        self._memory = memory
        self._cpus = cpus
        # whether this container runs /gns3/init.sh (vendor classes reset
        # this in _parse_vendor_environment): drives volume seeding and the
        # vendor post-start permission pass — NOT privileges, which resolve
        # solely from the explicit privileged field (see effective_privileged)
        self._gns3_init = True
        self.privileged = privileged
        self._permissions_fixed = True
        self._display = None
        self._closing = False
        self._interface_monitor_writer = None
        self._interface_monitor_task = None
        self._interface_statuses = {}
        self._interface_status_times = {}
        # When the current container run was started (host clock, ns). Die
        # events older than this are leftovers from a previous run and are
        # ignored — a "docker restart" delivers the old run's die while the
        # node is already running the new one.
        self._container_running_since_ns = 0

        self._volumes = []
        # Keep a list of created bridge
        self._bridges = set()
        # (adapter_number, port_number) -> veth host-end name. Every adapter
        # is born as a veth pair (unified interface): guest end in the
        # container, host end in the root namespace where it survives
        # container death. Kernel links enslave it into a Linux bridge,
        # relay links attach it to the uBridge relay via AF_PACKET.
        self._kernel_veths = {}
        # uBridge tc-module capability report, probed lazily once per uBridge
        # process (None = not probed yet, {} = no tc support, else the parsed
        # "tc capabilities" reply). Invalidated on stop: the next start runs a
        # fresh uBridge process which may differ (upgrade/downgrade).
        self._ubridge_tc_caps = None

        if adapters is None:
            self.adapters = 1
        else:
            self.adapters = adapters

        self.mac_address = mac_address

        log.debug(f"{self.manager.module_name}: {self.name} [{self._image}] initialized.")

    def asdict(self):
        return {
            "name": self._name,
            "usage": self.usage,
            "node_id": self._id,
            "container_id": self._cid,
            "project_id": self._project.id,
            "image": self._image,
            "adapters": self.adapters,
            "mac_address": self.mac_address,
            "console": self.console,
            "console_type": self.console_type,
            "console_resolution": self.console_resolution,
            "console_http_port": self.console_http_port,
            "console_http_path": self.console_http_path,
            "aux": self.aux,
            "aux_type": self.aux_type,
            "start_command": self.start_command,
            "status": self.status,
            "environment": self.environment,
            "node_directory": self.working_path,
            "extra_hosts": self.extra_hosts,
            "extra_volumes": self.extra_volumes,
            "extra_configs": self.extra_configs,
            "memory": self.memory,
            "cpus": self.cpus,
            "privileged": self.privileged,
        }

    @staticmethod
    def _display_in_use(display):
        """
        True if an X server owns this display (socket, or lock of a live process)
        """
        if os.path.exists(f"/tmp/.X11-unix/X{display}"):
            return True
        try:
            with open(f"/tmp/.X{display}-lock") as f:
                return psutil.pid_exists(int(f.read().strip()))
        except (OSError, ValueError):
            return False

    def _get_free_display_port(self):
        """
        Search a free display port and reserve it for this node
        """
        display = 100
        while display in DockerVM._reserved_displays or self._display_in_use(display):
            display += 1
        DockerVM._reserved_displays.add(display)
        return display

    def _release_display(self):
        if self._display is not None:
            DockerVM._reserved_displays.discard(self._display)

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
            raise DockerError(
                f"'{new_name}' is an invalid name to rename Docker container '{self._name}'. Allowed characters: letters (a-z, A-Z), digits (0-9), and hyphens (-). The name cannot start or end with a hyphen."
            )
        super(DockerVM, DockerVM).name.__set__(self, new_name)

    @property
    def ethernet_adapters(self):
        return self._ethernet_adapters

    @property
    def docker_name(self):
        """
        Container name in Docker
        """

        return f"GNS3.{self.name}.{self._project.id}"

    @property
    def mac_address(self):
        """
        Returns the MAC address for this Docker container.

        :returns: adapter type (string)
        """

        return self._mac_address

    @mac_address.setter
    def mac_address(self, mac_address):
        """
        Sets the MAC address for this Docker container.

        :param mac_address: MAC address
        """

        if not mac_address:
            # use the node UUID to generate a random MAC address
            self._mac_address = f"02:42:{self.id[2:4]}:{self.id[4:6]}:{self.id[6:8]}:00"
        else:
            self._mac_address = mac_address

        log.debug(f'Docker container "{self._name}" [{self._id}]: MAC address changed to {self._mac_address}')

    @property
    def start_command(self):
        return self._start_command

    @start_command.setter
    def start_command(self, command):
        if command:
            command = command.strip()
        if command is None or len(command) == 0:
            self._start_command = None
        else:
            self._start_command = command

    @property
    def console_resolution(self):
        return self._console_resolution

    @console_resolution.setter
    def console_resolution(self, resolution):
        self._console_resolution = resolution

    @property
    def console_http_path(self):
        return self._console_http_path

    @console_http_path.setter
    def console_http_path(self, path):
        # the canonical "no path" value is "/" so that "", None and "/"
        # all compare equal in the update diff
        self._console_http_path = path or "/"

    @property
    def console_http_port(self):
        return self._console_http_port

    @console_http_port.setter
    def console_http_port(self, port):
        self._console_http_port = port

    @property
    def environment(self):
        return self._environment

    @environment.setter
    def environment(self, command):
        # "" and None are the same "no environment variables" value
        self._environment = command or None

    @property
    def extra_hosts(self):
        return self._extra_hosts

    @extra_hosts.setter
    def extra_hosts(self, extra_hosts):
        # "" and None are the same "no extra hosts" value
        self._extra_hosts = extra_hosts or None

    @property
    def extra_volumes(self):
        return self._extra_volumes

    @extra_volumes.setter
    def extra_volumes(self, extra_volumes):
        self._set_extra_volumes(extra_volumes)

    @property
    def host_bind_targets(self):
        """Container paths mounted directly from a host path via extra_volumes host binds."""
        return [bind.target for bind in self._host_binds]

    # False on the plain class: the vendor-only GNS3_* environment knobs are
    # refused here at create (see _VENDOR_ONLY_ENV_KNOBS).
    _is_vendor_vm = False

    @property
    def privileged(self):
        return self._privileged

    @privileged.setter
    def privileged(self, privileged):
        # stored raw: None means "auto" (see effective_privileged)
        self._privileged = privileged if privileged is None else bool(privileged)

    @property
    def effective_privileged(self):
        """
        The privileged mode the container actually runs with, resolved solely
        from the explicit ``privileged`` field: True grants all capabilities
        (host-root equivalent), False runs with NET_ADMIN only, and unset
        (None) runs on the auto tier (NET_ADMIN + SYS_ADMIN; the default
        seccomp profile keeps mount(2) blocked). GNS3_SKIP_INIT no longer
        implies privileged: images that need host-root equivalent capabilities
        must declare ``privileged: true`` in the template.
        """

        return bool(self._privileged)

    @staticmethod
    def _parse_host_bind(entry):
        """
        Parse an extra_volumes entry as a host path bind.

        A host bind entry is "host:container:rw" or "host:container:ro":
        both paths absolute, mount mode always explicit. There is no
        default: a bare "host:container" pair is refused, so a stored entry
        always shows its mode. Refusals (see _BindParse) cover the bare
        pair, an unsupported docker-style option suffix ("host:container:z")
        and any colonful entry that is not a bind ("/data:ro") — the latter
        because it is not a valid container path either.
        """

        if not isinstance(entry, str):
            return _BindParse(None, None, False)
        rest = entry
        read_only = None
        if rest.endswith(":rw"):
            rest = rest[: -len(":rw")]
            read_only = False
        elif rest.endswith(":ro"):
            rest = rest[: -len(":ro")]
            read_only = True
        host_path, sep, container_path = rest.rpartition(":")
        pair_shaped = bool(sep and host_path.startswith("/") and container_path.startswith("/"))
        if read_only is not None and pair_shaped:
            return _BindParse(
                _HostBind(source=host_path, target=container_path.rstrip("/") or "/", read_only=read_only),
                None,
                True,
            )
        if ":" in entry:
            if sep and host_path.startswith("/") and ":" in host_path:
                # "host:/container:z": a docker-style bind with an option
                # this implementation does not support
                return _BindParse(
                    None,
                    f"Host path bind '{entry}' uses an unsupported mount option: "
                    "only ':rw' (read-write) and ':ro' (read-only) are supported",
                    True,
                )
            if read_only is None and pair_shaped:
                # bare "host:container" pair: docker would default it to
                # read-write, we require the mode to be spelled out
                return _BindParse(
                    None,
                    f"Host path bind '{entry}' is missing its mount mode: "
                    "append ':rw' (read-write) or ':ro' (read-only)",
                    True,
                )
            # "/data:ro" or any other colonful single path: nothing sensible
            # persists at a container path with a colon, and it is not a
            # bind either (no host path). Refused regardless of the
            # allow_host_binds gate.
            return _BindParse(
                None,
                f"Extra volume '{entry}' is invalid: ':' is not allowed in a container path. "
                "A container path must be a plain absolute path (e.g. '/data'); "
                "to mount a host path, use '<host path>:<container path>:rw' or ':ro'",
                False,
            )
        return _BindParse(None, None, False)

    @staticmethod
    def _targets_overlap(a, b):
        """Whether container paths a and b are equal or one covers the other."""

        def normalize(path):
            path = path.rstrip("/") or "/"
            return path if path.endswith("/") else path + "/"

        na, nb = normalize(a), normalize(b)
        return na == nb or na.startswith(nb) or nb.startswith(na)

    @staticmethod
    def _is_within_root(path, root):
        """
        Whether path is root itself or one of its descendants. Compared by
        path components after resolving symlinks: a symlink placed under an
        allowed root must not escape to outside.
        """

        real_path = os.path.realpath(path)
        real_root = os.path.realpath(root)
        return real_path == real_root or real_path.startswith(real_root + os.sep)

    def _validate_host_bind_target(self, target, entry):
        if not target.startswith("/") or ".." in target.split("/"):
            raise DockerError(
                f"Host bind target '{target}' in extra volume '{entry}' must be an absolute container path and not contain '..'."
            )
        if target == "/gns3" or target.startswith("/gns3/"):
            raise DockerError(
                f"Host bind target '{target}' in extra volume '{entry}' conflicts with the GNS3 resources mounted at /gns3."
            )
        if target == "/gns3volumes" or target.startswith("/gns3volumes/"):
            raise DockerError(
                f"Host bind target '{target}' in extra volume '{entry}' conflicts with the persistent volume mount point /gns3volumes."
            )

    def _set_extra_volumes(self, extra_volumes):
        """
        Validate and store extra_volumes, splitting container paths (made
        persistent on /gns3volumes) from host path binds
        ("/host:/container:rw" or ":ro").

        Host binds are kept out of the persistence chain by construction: they
        never enter _persistent_volume_list or the permission fixes, and are
        mounted directly by _mount_binds.

        Bind-shaped entries (a host:container pair) only get their syntax
        checked when the allow_host_binds gate is enabled: gate-off servers
        keep the plain "host binds are disabled" refusal. Entries carrying a
        colon but not shaped as a bind ("/data:ro") are refused regardless of
        the gate, because they are not valid container paths either.
        """

        entries = list(extra_volumes or [])
        host_binds = []
        host_bind_entries = set()
        container_paths = []
        allow_host_binds = Config.instance().settings.Docker.allow_host_binds
        for entry in entries:
            parsed = self._parse_host_bind(entry)
            if parsed.error is not None and not parsed.bind_shaped:
                raise DockerError(parsed.error)
            if not parsed.bind_shaped:
                container_paths.append(entry)
                continue
            if not allow_host_binds:
                raise DockerError(
                    f"Host path bind '{entry}' is refused: host binds in extra_volumes are disabled "
                    "on this server (allow_host_binds in the [Docker] section of the config)"
                )
            if parsed.error is not None:
                raise DockerError(parsed.error)
            bind = parsed.bind
            assert bind is not None  # a bind-shaped parse without an error always carries a bind
            host_bind_entries.add(entry)
            if not bind.source.startswith("/") or ".." in bind.source.split("/"):
                raise DockerError(
                    f"Host path '{bind.source}' in extra volume '{entry}' must be an absolute path and not contain '..'."
                )
            roots = Config.instance().settings.Docker.host_bind_roots
            if roots and not any(self._is_within_root(bind.source, root) for root in roots):
                raise DockerError(
                    f"Host path '{bind.source}' in extra volume '{entry}' is outside the directories allowed "
                    "by host_bind_roots in the [Docker] section of the config"
                )
            self._validate_host_bind_target(bind.target, entry)
            for other in host_binds:
                if self._targets_overlap(bind.target, other.target):
                    raise DockerError(
                        f"Host bind target '{bind.target}' in extra volume '{entry}' overlaps "
                        f"host bind target '{other.target}'"
                    )
            host_binds.append(bind)
        for container_path in container_paths:
            for bind in host_binds:
                if self._targets_overlap(container_path, bind.target):
                    raise DockerError(f"Extra volume '{container_path}' overlaps host bind target '{bind.target}'")
        self._extra_volumes = entries
        self._host_binds = host_binds
        self._host_bind_entries = host_bind_entries

    @property
    def extra_configs(self):
        return self._extra_configs

    @extra_configs.setter
    def extra_configs(self, extra_configs):
        self._extra_configs = extra_configs or []

    @property
    def memory(self):
        return self._memory

    @memory.setter
    def memory(self, memory):
        self._memory = memory

    @property
    def cpus(self):
        return self._cpus

    @cpus.setter
    def cpus(self, cpus):
        self._cpus = cpus

    async def _get_container_state(self):
        """
        Returns the container state (e.g. running, paused etc.)

        :returns: state
        :rtype: str
        """

        try:
            result = await self.manager.query("GET", f"containers/{self._cid}/json")
        except DockerError:
            return "exited"

        if result["State"]["Paused"]:
            return "paused"
        if result["State"]["Running"]:
            return "running"
        return "exited"

    async def _get_image_information(self):
        """
        :returns: Dictionary information about the container image
        """

        image = getattr(self, "_startup_restore_image", None) or self._image
        result = await self.manager.query("GET", f"images/{image}/json")
        return result

    def _persistent_volume_list(self, image_info, include_network_config=True):
        """
        The in-container paths that get a persistent volume mount: GNS3's
        /etc/network, every VOLUME declared by the image and the node's
        extra_volumes. Overlapping paths are de-duplicated so that a path
        covered by a more general volume is not mounted twice.

        :param include_network_config: include GNS3's hardcoded /etc/network
            volume (consumed by init.sh; subclasses that skip init.sh pass
            False so the list matches the mounts they actually create).
        """

        for volume in self._extra_volumes:
            if not volume.strip() or volume[0] != "/" or volume.find("..") >= 0:
                raise DockerError(
                    f"Persistent volume '{volume}' has invalid format. It must start with a '/' and not contain '..'."
                )
        volumes = []
        if include_network_config:
            volumes.append("/etc/network")
        volumes.extend((image_info.get("Config", {}).get("Volumes") or {}).keys())
        # Host path binds never become persistent volumes: they are mounted
        # directly by _mount_binds, outside the /gns3volumes chain.
        volumes.extend(v for v in self._extra_volumes if v not in self._host_bind_entries)

        deduped = []
        # define lambdas for validation checks
        nf = lambda x: re.sub(r"//+", "/", (x if x.endswith("/") else x + "/"))
        generalises = lambda v1, v2: nf(v2).startswith(nf(v1))
        for volume in volumes:
            # remove any mount that is equal or more specific, then append this one
            deduped = list(filter(lambda v: not generalises(volume, v), deduped))
            # if there is nothing more general, append this mount
            if not [v for v in deduped if generalises(v, volume)]:
                deduped.append(volume)
        return deduped

    async def _prepare_volumes(self, image_info):
        """
        Seed persistent volumes with the image's original content BEFORE the
        container is created. This is the host-side replacement of init.sh's
        first-copy: volumes are bound directly at their real in-container
        paths (see _mount_binds), so the seed must exist first or the
        container would boot with an empty directory shadowing the image's
        files. /etc/network is skipped: GNS3 generates its skeleton
        server-side (see _create_network_config).

        The seed carries the image-native ownership of the volume root with
        it (the directory is copied, not its content into a server-created
        directory), and `.gns3_perms` records the seeded tree in the
        mode:uid:gid:path format the ownership restore applies at every
        start (see _ensure_native_volume_ownership). A volume that has the
        record (every node that ever started, on any GNS3 version) is never
        re-seeded — a re-seed would overwrite the node's saved configuration
        with the factory image content.

        A tree the server does not fully own (a start-time native ownership
        left behind by a session that never closed cleanly — crash, power
        off) is reclaimed before the record check: the record inside is
        unreadable from outside a foreign-owned root, and treating it as an
        unseeded volume would re-seed over the node's saved content and
        then crash writing the record.
        """

        volumes = [v for v in self._persistent_volume_list(image_info) if v != "/etc/network"]
        to_seed = []
        for volume in volumes:
            host_dir = os.path.join(self.working_dir, os.path.relpath(volume, "/"))
            if not os.path.isdir(host_dir):
                os.makedirs(os.path.dirname(host_dir), exist_ok=True)
                to_seed.append((volume, host_dir))
            elif not os.path.exists(os.path.join(host_dir, ".gns3_perms")):
                # A record "missing" from outside a foreign-owned tree is not
                # an unseeded volume: it is the running-state native ownership
                # a start established, left behind by a session that never
                # closed cleanly (crash, power-off). The close-time reclaim
                # normally restores it, but a node whose create crashes has no
                # close to run — reclaim here instead, or the tree would be
                # re-seeded over on every load and the record write would
                # fail with a raw PermissionError.
                if await self._volume_tree_is_foreign(host_dir):
                    if not await self._reclaim_directory_ownership(host_dir):
                        raise DockerError(
                            f"Persistent volume '{volume}' on '{self._name}' is left owned by another user "
                            f"(the previous session did not close cleanly) and could not be reclaimed. "
                            f"Reclaim it manually with: "
                            f'docker run --rm --user 0:0 -v "{host_dir}":/target --entrypoint /bin/sh '
                            f"{self._image} -c 'chown -R {os.getuid()}:{os.getgid()} /target'"
                        )
                    if os.path.exists(os.path.join(host_dir, ".gns3_perms")):
                        # the record was there all along, hidden behind the
                        # foreign root: honor it, never re-seed over it
                        continue
                to_seed.append((volume, host_dir))
        if not to_seed:
            return
        seed_cid = await self._create_seed_container()
        try:
            for volume, host_dir in to_seed:
                outcome = await self._seed_volume_from_container(seed_cid, volume, host_dir)
                os.makedirs(host_dir, exist_ok=True)
                if outcome == _SEED_SEEDED:
                    # The volume exists in the image. The record written here
                    # describes the tree as it currently is (server-owned:
                    # docker cp extracts as the invoking user and cannot
                    # chown) — at the first start the ownership restore
                    # detects it as needing establishment and brings the
                    # tree to its image-native owner under root, via the
                    # helper. Writing it server-side keeps this window
                    # writable for the server itself (startup-config staging
                    # etc.); the establish happens later, at start.
                    self._write_volume_perms_record(volume, host_dir)
                elif outcome == _SEED_NOT_IN_IMAGE:
                    # The image does not provide the volume: it stays a
                    # server-owned empty directory for good. Mark the record
                    # so the start-time restore does not chase an owner the
                    # image cannot provide. Written after the copy attempt,
                    # mirroring init.sh: a volume without the record is
                    # (re)seeded on the next create(), so a partial seed
                    # self-heals.
                    self._write_volume_perms_record(volume, host_dir, not_in_image=True)
                # _SEED_EMPTY: the volume started empty but the image may
                # still provide it (symlink chain too deep to follow, or the
                # target copy failed). NO record: the next create() re-seeds,
                # keeping the self-heal the no-record path documents.
        finally:
            await self._remove_seed_container(seed_cid)

    async def _create_seed_container(self):
        """
        A throwaway ``docker create`` container (nothing executes) used as
        the copy source for seeding persistent volumes with the image's
        original content.
        """

        try:
            process = await asyncio.subprocess.create_subprocess_exec(
                "docker",
                "create",
                getattr(self, "_startup_restore_image", None) or self._image,
                # The daemon refuses "docker create" with neither image
                # ENTRYPOINT nor CMD (e.g. ceos). The seed container never
                # starts, so any command satisfies it -- /bin/true is fine
                # even when the image does not contain it (the path is only
                # resolved at start time).
                "/bin/true",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            raise DockerError(f"Could not seed persistent volumes for '{self._name}': {e}")
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            raise DockerError(
                f"Could not create a seeding container for image '{self._image}': "
                f"{stderr.decode(errors='replace').strip()}"
            )
        return stdout.decode().strip()

    async def _docker_cp(self, seed_cid, source, target, volume):
        """
        One ``docker cp -a`` against the seeding container. Returns None on
        success, the command's stderr on failure.
        """

        try:
            process = await asyncio.subprocess.create_subprocess_exec(
                "docker",
                "cp",
                "-a",
                source,
                target,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            raise DockerError(f"Could not seed persistent volume '{volume}' for '{self._name}': {e}")
        _, stderr = await process.communicate()
        if process.returncode != 0:
            return stderr.decode(errors="replace").strip()
        return None

    async def _seed_volume_from_container(self, seed_cid, volume, host_dir):
        """
        Copy one volume's original content from the seeding container to its
        host directory with ``docker cp -a`` (preserves modes; no dependency
        on tools inside the image).

        On the first seed the volume DIRECTORY itself is copied, so the
        image-native modes of its root (e.g. 700 on /etc/frr) land on the
        host tree — a merged-in copy into a server-created directory would
        leave a 755 root where the image expects a 700 service dir.
        Ownership does NOT survive this copy on an unprivileged server
        (docker cp extracts as the invoking user and silently drops chown);
        the native owner is established right after, under root, see
        _establish_volume_ownership. A directory left behind by an
        interrupted earlier seed is merged into instead.

        If the image's entry at the volume path is a symlink (XRd's
        /xr-storage/config -> /xr-storage-shadow/config), docker cp lands
        the link itself and the bind mounted at start would shadow it with
        an empty directory — so the link is replaced by a directory holding
        the symlink target's content, following up to
        _MAX_SEED_SYMLINK_HOPS hops (relative targets resolve against the
        volume's parent directory). A target the image does not provide
        leaves an empty directory.

        Returns _SEED_SEEDED (image content copied), _SEED_NOT_IN_IMAGE
        (the image provides nothing at the volume path) or _SEED_EMPTY
        (starts empty; the image may still provide it, so the caller
        leaves the record out and the next create() re-seeds).
        """

        if not os.path.isdir(host_dir):
            # A path the image does not contain (e.g. XRd's
            # /xr-storage-shadow) is not an error: the volume starts empty.
            # Same tolerance as init.sh's first copy.
            error = await self._docker_cp(seed_cid, f"{seed_cid}:{volume}", os.path.dirname(host_dir) + "/", volume)
        else:
            error = await self._docker_cp(seed_cid, f"{seed_cid}:{volume}/.", host_dir + "/", volume)
        if error is not None:
            log.info(
                "Persistent volume '%s' on '%s' not seedable from image '%s' (%s); starting empty",
                volume,
                self._name,
                self._image,
                error,
            )
            return _SEED_NOT_IN_IMAGE

        hops = 0
        while os.path.islink(host_dir):
            if hops >= _MAX_SEED_SYMLINK_HOPS:
                # deeper than we are willing to follow: keep an empty directory.
                # The image demonstrably provides SOMETHING at the volume path
                # (the link itself was copied), so this is not a not_in_image
                # outcome: leaving no record keeps the next create() re-seeding.
                os.unlink(host_dir)
                os.makedirs(host_dir)
                return _SEED_EMPTY
            resolved = os.readlink(host_dir)
            if not resolved.startswith("/"):
                resolved = posixpath.normpath(posixpath.join(posixpath.dirname(volume), resolved))
            os.unlink(host_dir)
            os.makedirs(host_dir)
            error = await self._docker_cp(seed_cid, f"{seed_cid}:{resolved}/.", host_dir + "/", volume)
            if error is not None:
                log.info(
                    "Volume '%s' on '%s': symlink target '%s' not seedable (%s); starting empty",
                    volume,
                    self._name,
                    resolved,
                    error,
                )
                return _SEED_EMPTY
            hops += 1

        log.info("Seeded persistent volume '%s' for '%s' from image '%s'", volume, self._name, self._image)
        return _SEED_SEEDED

    async def _remove_seed_container(self, seed_cid):
        """
        Best-effort removal of the seeding container.
        """

        try:
            process = await asyncio.subprocess.create_subprocess_exec(
                "docker",
                "rm",
                "-f",
                seed_cid,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            return
        await process.communicate()

    # ------------------------------------------------------------------
    # Volume ownership contract
    #
    # The image's own startup logic must meet its volumes in the ownership
    # the image expects (images running their services as a non-root USER —
    # osixia/openldap's slapadd is the canonical case — cannot even read
    # server-owned mode-700 volume files), while the server-uid runtime
    # pass (_fix_permissions, for the web file browser) leaves them owned
    # by the server user. The bridge between the two states is the
    # .gns3_perms record (mode:uid:gid:path lines, paths at their real
    # in-container locations): written at seed time from the image's
    # original content and re-applied at every start before the image
    # entrypoint runs — by init.sh for standard images, by the one-shot
    # helper container for skip-init images.
    # ------------------------------------------------------------------

    @staticmethod
    def _volume_tree_stats(host_dir, volume):
        """
        Snapshot the ownership/modes of the volume's host tree, keyed by
        the paths' real in-container locations (the volume root included).
        """

        stats = {}
        try:
            st = os.lstat(host_dir)
            stats[volume] = (st.st_mode & 0o7777, st.st_uid, st.st_gid)
        except OSError:
            return stats
        for root, dirs, files in os.walk(host_dir):
            for entry in dirs + files:
                path = os.path.join(root, entry)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                rel = os.path.join(volume, os.path.relpath(path, host_dir))
                stats[rel] = (st.st_mode & 0o7777, st.st_uid, st.st_gid)
        return stats

    def _write_volume_perms_record(self, volume, host_dir, not_in_image=False):
        """
        Write the volume's current ownership/modes to .gns3_perms as the
        native-ownership record applied at every start. A volume the image
        does not provide gets a marker line: there is no image-side owner to
        repair from, so the poison-repair heuristic must leave it alone
        (its server-uid state is the best derivable).
        """

        stats = self._volume_tree_stats(host_dir, volume)
        record = os.path.join(host_dir, ".gns3_perms")
        tmp = f"{record}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                if not_in_image:
                    f.write("# gns3: volume not provided by the image\n")
                for path in sorted(stats):
                    mode, uid, gid = stats[path]
                    f.write(f"{mode:o}:{uid}:{gid}:{path}\n")
            os.replace(tmp, record)
        except OSError as e:
            # a raw PermissionError here would surface as a bare traceback
            # out of the ASGI layer: fail the create with a reason instead
            raise DockerError(
                f"Could not write the ownership record for persistent volume '{volume}' on '{self._name}': {e}"
            )

    @staticmethod
    def _read_volume_perms_record(host_dir):
        """
        Parse .gns3_perms into ({in-container path: (mode, uid, gid)},
        not_in_image). Comment lines are ignored.
        """

        try:
            with open(os.path.join(host_dir, ".gns3_perms"), encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return {}, False
        entries = {}
        not_in_image = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("#"):
                not_in_image = not_in_image or "not provided by the image" in stripped
                continue
            parts = line.rstrip("\n").split(":", 3)
            if len(parts) != 4:
                continue
            try:
                entries[parts[3]] = (int(parts[0], 8), int(parts[1]), int(parts[2]))
            except ValueError:
                continue
        return entries, not_in_image

    def _record_matches_tree(self, entries, host_dir, volume):
        """
        True when every recorded entry still exists on the host tree with
        exactly the recorded ownership/modes. Entries for files that no
        longer exist are ignored (runtime files may legitimately have been
        deleted while the node was stopped).
        """

        current = self._volume_tree_stats(host_dir, volume)
        for path, expected in entries.items():
            if path in current and current[path] != expected:
                return False
        return True

    async def _ensure_native_volume_ownership(self):
        """
        Bring the persistent volumes back to their recorded native
        ownership before the container starts (the binds put the host
        trees in front of the image verbatim). Standard images get this
        from init.sh; skip-init images, which never run init.sh, get it
        from the one-shot helper container here. A poisoned record — one a
        fix-permissions pass wrote over an already server-owned tree, e.g.
        in a failed-startup loop — is repaired from the image's own
        directory owner first.

        The restore is a precondition of the start, not a nicety: images
        running their services as a non-root USER cannot use server-owned
        volumes, so a failed restore fails the start with the reason
        instead of deferring the breakage to a cryptic runtime error.
        """

        if not self._MANAGES_VOLUME_OWNERSHIP:
            return
        for volume in self._volumes:
            if volume == "/etc/network":
                # server-generated skeleton, server-uid owned by design
                continue
            host_dir = os.path.join(self.working_dir, os.path.relpath(volume, "/"))
            if not os.path.isdir(host_dir):
                continue
            entries, not_in_image = self._read_volume_perms_record(host_dir)
            poisoned = bool(entries) and not not_in_image and all(uid == os.getuid() for _, uid, _ in entries.values())
            if poisoned or (not entries and not not_in_image and self._volume_tree_stats(host_dir, volume)):
                # Lost or poisoned record (or a non-server-owned tree whose
                # record is unreadable): re-own from the image and write a
                # fresh record. Idempotent — for restrictive trees the
                # record stays unreadable to the server, so this reruns on
                # every start and always converges.
                log.info(
                    "Volume '%s' on '%s' has lost its native ownership record; repairing from image '%s'",
                    volume,
                    self._name,
                    self._image,
                )
                await self._establish_volume_ownership(volume, host_dir)
            elif entries and not self._gns3_init and not self._record_matches_tree(entries, host_dir, volume):
                # init.sh never runs for skip-init images: apply host-side
                await self._apply_volume_perms_record(volume, host_dir)

    async def _establish_volume_ownership(self, volume, host_dir):
        """
        Bring a volume tree to its image-native ownership and write the
        .gns3_perms record — both under root, in the one-shot helper
        container mounted at the volume's real in-container path:

        - docker cp preserved the image's modes but lands the tree owned
          by the server user (the CLI-side extraction cannot chown), and
          the server can neither chown it back nor write into the
          restrictive modes the copy preserved;
        - the record (mode:uid:gid:path lines, excluding the record file
          itself, root-owned world-readable) is what init.sh and the
          skip-init apply re-establish at every start.

        Raises DockerError on failure — the caller fails the create/start
        with this reason.
        """

        log.info(
            "Establishing native ownership of volume '%s' on '%s' from image '%s'",
            volume,
            self._name,
            self._image,
        )
        # The tree is mounted at /hostvol so that <volume> still resolves to
        # the image's own directory inside the helper — the owner we want is
        # the image's, not the tree's current one (binding at the real path
        # would shadow it and reduce the whole pass to a no-op). The record
        # is written under root (the server cannot write into the re-owned
        # restrictive tree) and its paths are rewritten to the real
        # in-container locations (the stat lines start with the mode, so the
        # sed must NOT anchor at line start).
        #
        # When the image does not contain the volume at all there is no
        # owner to establish: write the marker-only record and exit cleanly,
        # so the volume is never re-attempted (a failed establish here
        # would fail every start of the node).
        script = (
            f'OWNER=$(/gns3/bin/busybox stat -c "%u:%g" "{volume}" 2>/dev/null)\n'
            f'if [ -z "$OWNER" ]; then\n'
            f'    echo "# gns3: volume not provided by the image" > /hostvol/.gns3_perms\n'
            f"    exit 0\n"
            f"fi\n"
            f'/gns3/bin/busybox find /hostvol -depth -exec /gns3/bin/busybox chown -h "$OWNER" {{}} +\n'
            f'/gns3/bin/busybox find /hostvol -depth ! -name ".gns3_perms" -print0 | '
            f"/gns3/bin/busybox xargs -0 /gns3/bin/busybox stat -c '%a:%u:%g:%n' | "
            f'/gns3/bin/busybox sed "s|/hostvol|{volume}|" > /hostvol/.gns3_perms\n'
            f"/gns3/bin/busybox chmod 644 /hostvol/.gns3_perms"
        )
        await self._run_ownership_helper(script, [(host_dir, "/hostvol")])

    async def _apply_volume_perms_record(self, volume, host_dir):
        """
        Apply a volume's .gns3_perms record with the one-shot helper
        container (the host-side twin of the init.sh restore loop, for
        images that skip init.sh).
        """

        script = (
            "while IFS=: read -r PERMS OWNER GROUP FILE; do\n"
            '    case "$PERMS" in "#"*) continue ;; esac\n'
            '    [ -L "$FILE" ] || /gns3/bin/busybox chmod "$PERMS" "$FILE"\n'
            '    /gns3/bin/busybox chown -h "${OWNER}:${GROUP}" "$FILE"\n'
            f'done < "{volume}/.gns3_perms"'
        )
        await self._run_ownership_helper(script, [(host_dir, volume)])

    async def _run_ownership_helper(self, script, binds):
        """
        Run a sh script as root in a one-shot container built from the
        node's own image (its chown, not the static busybox one — busybox
        chown dlopens NSS modules from the image and can abort on NOS
        images with a different glibc, same reasoning as the reclaim
        helper). ``binds`` maps host paths into the helper.

        Raises DockerError on any failure (docker missing, script exit,
        timeout) — ownership surgery is a precondition of create/start,
        and the caller reports it verbatim.
        """

        try:
            resources_path = self.manager.resources_path()
        except OSError as e:
            raise DockerError(f"Ownership helper for '{self._name}' cannot access resources: {e}")
        cmd = [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--pull",
            "never",
            "--user",
            "0:0",
            "--entrypoint",
            "/gns3/bin/busybox",
            "-v",
            f"{resources_path}:/gns3:ro",
        ]
        for host_path, container_path in binds:
            cmd += ["-v", f"{host_path}:{container_path}"]
        cmd += [self._image_id or self._image, "sh", "-c", script]
        try:
            process = await asyncio.subprocess.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
        except OSError as e:
            raise DockerError(f"Ownership helper for '{self._name}' could not run: {e}")
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
        except TimeoutError:
            process.kill()
            await process.communicate()
            raise DockerError(f"Ownership helper for '{self._name}' timed out")
        if process.returncode != 0:
            raise DockerError(
                f"Ownership helper for '{self._name}' failed (exit {process.returncode}): "
                f"{stderr.decode(errors='replace').strip()}"
            )

    def _mount_binds(self, image_info):
        """
        :returns: Return the path that we need to map to local folders
        """

        try:
            resources_path = self.manager.resources_path()
        except OSError as e:
            raise DockerError(f"Cannot access resources: {e}")

        log.debug(f'Mount resources from "{resources_path}"')
        binds = [{"Type": "bind", "Source": resources_path, "Target": "/gns3", "ReadOnly": True}]
        self._image_id = image_info.get("Id") or self._image_id

        # We mount our own etc/network
        try:
            self._create_network_config()
        except OSError as e:
            raise DockerError(f"Could not create network config in the container: {e}")
        self._volumes = self._persistent_volume_list(image_info)

        # Persistent volumes are bound DIRECTLY at their real in-container
        # paths: the content is seeded host-side before the container is
        # created (see _prepare_volumes), so no /gns3volumes aliasing and no
        # in-container mount pass (init.sh) is needed anymore.
        for volume in self._volumes:
            source = os.path.join(self.working_dir, os.path.relpath(volume, "/"))
            os.makedirs(source, exist_ok=True)
            binds.append({"Type": "bind", "Source": source, "Target": volume})

        # Host path binds from extra_volumes ("host:container:rw" or ":ro"): mount a
        # host path directly at its container path, outside the /gns3volumes
        # persistence chain (init.sh seeding, permission fixes never see it).
        # Refuse a target that an image-declared volume would shadow, or that
        # would shadow one: the winner depends on mount order and would be
        # silently platform-dependent.
        for bind in self._host_binds:
            for volume in self._volumes:
                if self._targets_overlap(bind.target, volume):
                    raise DockerError(
                        f"Host bind target '{bind.target}' conflicts with persisted volume '{volume}' "
                        f"on container '{self._name}'"
                    )
            # Create missing host directories as the GNS3 user: a bind to a
            # non-existent path would be created by Docker as root, causing
            # root-owned files the GNS3 process cannot clean up. A path that
            # already exists as a file is a legitimate single-file bind:
            # only create anything when the path is missing (makedirs raises
            # FileExistsError on an existing file, even with exist_ok=True).
            if not os.path.exists(bind.source):
                os.makedirs(bind.source, exist_ok=True)
            binds.append(
                {
                    "Type": "bind",
                    "Source": bind.source,
                    "Target": bind.target,
                    "ReadOnly": bind.read_only,
                }
            )

        # Inject extra config files: write each to the node working directory and
        # bind-mount it read-only at its target path. Single-file binds are applied
        # at create time, so this works for the generic init.sh path AND for vendor
        # nodes that skip init.sh (the NOS reads its startup config from the mount).
        for cfg in self._extra_configs:
            target = cfg["target"] if isinstance(cfg, dict) else cfg.target
            content = cfg["content"] if isinstance(cfg, dict) else cfg.content
            if not target.startswith("/") or target.endswith("/") or ".." in target.split("/"):
                raise DockerError(f"Extra config target '{target}' must be an absolute file path and not contain '..'.")
            for volume in self._volumes:
                # A single-file bind gets covered by the volume's bind mount at
                # start (init.sh or the vendor volume bridge), so the injected
                # content would never be seen — or worse, frozen at whatever
                # the first-start seed copied.
                if target == volume or target.startswith(volume.rstrip("/") + "/"):
                    log.warning(
                        "Extra config target '%s' on container '%s' is shadowed by persisted volume '%s' "
                        "and will not take effect; pick a target outside persisted volumes.",
                        target,
                        self._name,
                        volume,
                    )
            for bind_target in self.host_bind_targets:
                # Same story for a single-file bind hidden by a host path bind.
                if target == bind_target or target.startswith(bind_target.rstrip("/") + "/"):
                    log.warning(
                        "Extra config target '%s' on container '%s' is shadowed by host bind '%s' "
                        "and will not take effect; pick a target outside host binds.",
                        target,
                        self._name,
                        bind_target,
                    )
            host_path = os.path.join(self.working_dir, "configs", target.lstrip("/"))
            os.makedirs(os.path.dirname(host_path), exist_ok=True)
            with open(host_path, "w") as f:
                f.write(content)
            # injected files may be scripts that the image's own entrypoint
            # or init scripts execute in place (a first-boot helper, an init.d
            # service wrapper...): without the exec bit the kernel refuses the
            # direct invocation and the container boots without its payload.
            # 0755 is intentional: the file is a container-bound asset, not a
            # host secret
            os.chmod(host_path, 0o755)  # noqa: S103
            binds.append(
                {
                    "Type": "bind",
                    "Source": host_path,
                    "Target": target,
                    "ReadOnly": True,
                }
            )

        return binds

    def _create_network_config(self):
        """
        If network config is empty we create a sample config
        """
        path = os.path.join(self.working_dir, "etc", "network")
        os.makedirs(path, exist_ok=True)
        open(os.path.join(path, ".gns3_perms"), "a").close()
        os.makedirs(os.path.join(path, "if-up.d"), exist_ok=True)
        os.makedirs(os.path.join(path, "if-down.d"), exist_ok=True)
        os.makedirs(os.path.join(path, "if-pre-up.d"), exist_ok=True)
        os.makedirs(os.path.join(path, "if-post-down.d"), exist_ok=True)
        os.makedirs(os.path.join(path, "interfaces.d"), exist_ok=True)

        if not os.path.exists(os.path.join(path, "interfaces")):
            with open(os.path.join(path, "interfaces"), "w+") as f:
                f.write("""#
# This is a sample network config, please uncomment lines to configure the network
#
# NOTE: at boot /gns3/init.sh applies this file with BusyBox ifup ("ifup -a -f").
# BusyBox ifupdown only brings up "auto" stanzas and requires separate
# "address <ip>" and "netmask <mask>" lines: CIDR notation such as
# "address 10.0.0.1/24" is rejected and the interface stays unconfigured.
#

# Uncomment this line to load custom interface files
# source /etc/network/interfaces.d/*
""")
                for adapter in range(0, self.adapters):
                    f.write(
                        f"""
# Static config for eth{adapter}
#auto eth{adapter}
#iface eth{adapter} inet static
#\taddress 192.168.{adapter}.2
#\tnetmask 255.255.255.0
#\tgateway 192.168.{adapter}.1
#\tup echo nameserver 192.168.{adapter}.1 > /etc/resolv.conf

# DHCP config for eth{adapter}
#auto eth{adapter}
#iface eth{adapter} inet dhcp
#\thostname {self._name}
"""
                    )
        return path

    def _prepare_init_and_interface_env(self, params):
        """
        Prepare the init-script entrypoint and GNS3_MAX_ETHERNET env var.
        May be overridden by subclasses (e.g. VendorDockerVM) to skip init.sh
        or rename injected interfaces.
        """
        params["Entrypoint"].insert(0, "/gns3/init.sh")  # FIXME /gns3/init.sh is not found?
        # Give the information to the container on how many interface should be inside
        params["Env"].append(f"GNS3_MAX_ETHERNET=eth{self.adapters - 1}")

    @lifecycle_action
    async def create(self):
        """
        Creates the Docker container.
        """

        if ":" in os.path.splitdrive(self.working_dir)[1]:
            raise DockerError(
                "Cannot create a Docker container with a project directory containing a colon character (':')"
            )

        # await self.manager.install_resources()

        try:
            image_infos = await self._get_image_information()
        except DockerHttp404Error:
            # the image is not on the local Docker daemon: raise ImageMissingError so the
            # controller can sync it (docker save -> load from the controller host, or pull)
            # and retry the node creation
            raise ImageMissingError(self._image)

        if image_infos is None:
            raise DockerError(f"Cannot get information for image '{self._image}', please try again.")

        local_id = image_infos.get("Id")
        if self._image_digest and local_id != self._image_digest:
            # the tag exists but points to a different image (e.g. a moved :latest):
            # report it as missing so the controller re-syncs the expected version.
            # Image ids are not comparable across image stores (a classic store
            # reports the config digest where a containerd store, or an image
            # loaded from an OCI archive, reports the manifest digest), so accept
            # the pin for the image this compute received from the controller.
            if self.manager.image_id_translation(self._image) != (self._image_digest, local_id):
                log.info(
                    f"Image '{self._image}' version mismatch on this compute: "
                    f"local id '{local_id}' != expected '{self._image_digest}'"
                )
                raise ImageMissingError(self._image)

        available_cpus = psutil.cpu_count(logical=True)
        if self._cpus > available_cpus:
            raise DockerError(
                f"You have allocated too many CPUs for the Docker container (max available is {available_cpus} CPUs)"
            )

        # Prepare persistent volume content before the container and its
        # mounts are created (no-op for the init.sh path).
        await self._prepare_volumes(image_infos)
        # The volume list (recomputed identically inside _mount_binds below)
        # is handed to init.sh via GNS3_VOLUMES: the direct binds put the
        # host trees at the real paths and init.sh applies each volume's
        # recorded native ownership before the image entrypoint runs.
        self._volumes = self._persistent_volume_list(image_infos)

        params = {
            "Hostname": self._name,
            "Image": getattr(self, "_startup_restore_image", None) or self._image,
            "NetworkDisabled": True,
            "Tty": True,
            "OpenStdin": True,
            "StdinOnce": False,
            "HostConfig": {
                # Three capability tiers (see effective_privileged), resolved
                # solely from the explicit privileged field:
                # - privileged=true: all capabilities;
                # - unset (auto tier): NET_ADMIN + SYS_ADMIN. SYS_ADMIN is
                #   kept for images whose daemons raise it at startup (FRR
                #   zebra's privs_init). The default seccomp profile keeps
                #   mount(2) blocked, so the container-to-host filesystem
                #   access of #1944 stays closed; umount(2) of the
                #   container's own mounts stays possible (self-inflicted
                #   config loss only, the host is untouched);
                # - privileged=false: strict NET_ADMIN -- no SYS_ADMIN, so
                #   umount(2) is refused too (images needing SYS_ADMIN to
                #   boot, like FRR, cannot run on this tier).
                "CapAdd": ["ALL"]
                if self.effective_privileged
                else (["NET_ADMIN"] if self.privileged is False else ["NET_ADMIN", "SYS_ADMIN"]),
                "Privileged": self.effective_privileged,
                "Mounts": self._mount_binds(image_infos),
                "Memory": self._memory * (1024 * 1024),  # convert memory to bytes
                "NanoCpus": int(self._cpus * 1e9),  # convert cpus to nano cpus
                "UsernsMode": "host",
            },
            "Volumes": {},
            # container=docker: https://github.com/GNS3/gns3-server/issues/573.
            # GNS3_VOLUMES feeds the init.sh ownership-restore loop only (the
            # volumes themselves are bound at their real paths, see
            # _mount_binds); self._volumes is set just above.
            "Env": ["container=docker", "GNS3_VOLUMES=" + ":".join(self._volumes)],
            "Cmd": [],
            "Entrypoint": image_infos.get("Config", {"Entrypoint": []}).get("Entrypoint"),
        }

        # Optional /dev/shm size and host device mappings requested through the
        # environment (GNS3_SHM_SIZE in MB, GNS3_DEVICES). These are native Docker
        # HostConfig keys applied at create time, so they work whether or not
        # init.sh runs -- heavy NOS containers such as Cisco XRd (which skips
        # init.sh via the vendor/docker_exec path) rely on them. Only injected
        # when set, so ordinary nodes keep the default Docker behaviour.
        # GNS3_SYSCTLS (parsed below) follows the same native-HostConfig-key
        # pattern: entries collected here, applied once after the loop.
        # Vendor-only GNS3_* knobs on a standard node used to be silently
        # ignored, which read as an image failure; refuse them outright
        # instead. Vendor and IOL nodes consume them (XRd needs GNS3_DEVICES
        # for /dev/fuse and a /dev/shm above the 64 MB Docker default).
        if self._environment and not self._is_vendor_vm:
            offenders = sorted(
                {
                    line.strip().rstrip(",").split("=", 1)[0]
                    for line in self._environment.splitlines()
                    if line.strip().rstrip(",").split("=", 1)[0] in _VENDOR_ONLY_ENV_KNOBS
                }
            )
            if offenders:
                raise DockerError(
                    f"Environment keys {', '.join(offenders)} are vendor-only knobs and are refused "
                    "on standard Docker nodes: they apply to vendor nodes (console_type=docker_exec, "
                    "or the GNS3_UNIX_SOCKET_NIO= / GNS3_IOL_RUNNER= markers)"
                )
        sysctls = {}
        if self._environment:
            for line in self._environment.splitlines():
                # Strip a trailing comma like the vendor-class parser does, so
                # "GNS3_MASK_UDEV=1," composed from a comma-separated list
                # still activates (values are never comma-separated here).
                line = line.strip().rstrip(",")
                if line.startswith("GNS3_SHM_SIZE="):
                    try:
                        params["HostConfig"]["ShmSize"] = int(line.split("=", 1)[1].strip()) * (1024 * 1024)
                    except ValueError:
                        pass
                elif line.startswith("GNS3_DEVICES="):
                    devices = self._format_devices(line.split("=", 1)[1])
                    if devices:
                        params["HostConfig"]["Devices"] = devices
                elif line.startswith("GNS3_MASK_UDEV=") and line.split("=", 1)[1].strip().lower() in (
                    "1",
                    "true",
                    "yes",
                ):
                    # A privileged systemd-based NOS container (e.g. Cisco XRd)
                    # runs systemd-udevd, which coldplugs every device it can see
                    # -- and in privileged mode that includes the HOST's USB/input/
                    # audio/disk devices, reconnecting/muting them on every start.
                    # XRd doesn't need udev (interfaces are pre-created by GNS3), so
                    # bind /dev/null over the udev units to keep it from running.
                    for target in [f"/etc/systemd/system/{u}" for u in self._UDEV_UNITS] + list(self._UDEVADM_PATHS):
                        params["HostConfig"]["Mounts"].append(
                            {
                                "Type": "bind",
                                "Source": "/dev/null",
                                "Target": target,
                                "ReadOnly": True,
                            }
                        )
                elif line.startswith("GNS3_MASK_SYSTEMD="):
                    # Generic form: comma/semicolon-separated unit names to mask
                    # the same way (bind /dev/null over /etc/systemd/system/<unit>).
                    for unit in line.split("=", 1)[1].replace(";", ",").split(","):
                        unit = unit.strip()
                        if unit and "/" not in unit and ".." not in unit:
                            params["HostConfig"]["Mounts"].append(
                                {
                                    "Type": "bind",
                                    "Source": "/dev/null",
                                    "Target": f"/etc/systemd/system/{unit}",
                                    "ReadOnly": True,
                                }
                            )
                elif line.startswith("GNS3_SYSCTLS="):
                    # Comma/semicolon-separated key=value list (FRR needs e.g.
                    # "net.ipv4.ip_forward=1,net.ipv6.conf.all.forwarding=1").
                    # Native HostConfig.Sysctls: the runtime applies namespaced
                    # sysctls host-side when the netns is created, so they land
                    # even where the container cannot write /proc/sys (Docker
                    # mounts it read-only for non-privileged containers, and
                    # LSMs block the write regardless of capabilities) -- no
                    # privileged flag, works on every capability tier.
                    # Entries without '=', or with an empty key or value, are
                    # skipped; the daemon rejects non-namespaced keys at
                    # create, which keeps this inside the netns.
                    for item in line.split("=", 1)[1].replace(";", ",").split(","):
                        key, sep, value = item.strip().partition("=")
                        key, value = key.strip(), value.strip()
                        if sep and key and value:
                            sysctls[key] = value

        # Overlapping bind targets (GNS3_MASK_UDEV together with a
        # GNS3_MASK_SYSTEMD entry for the same unit, an extra_configs target
        # equal to a masked unit, a unit named twice in the list) make Docker
        # reject the create outright ("Duplicate mount point") — keep only
        # the first occurrence of each target.
        seen_targets = set()
        deduped_mounts = []
        for mount in params["HostConfig"]["Mounts"]:
            if mount["Target"] not in seen_targets:
                seen_targets.add(mount["Target"])
                deduped_mounts.append(mount)
        params["HostConfig"]["Mounts"] = deduped_mounts

        if sysctls:
            params["HostConfig"]["Sysctls"] = sysctls

        if params["Entrypoint"] is None:
            params["Entrypoint"] = []
        if self._start_command:
            try:
                params["Cmd"] = shlex.split(self._start_command)
            except ValueError as e:
                raise DockerError(f"Invalid start command '{self._start_command}': {e}")
        if len(params["Cmd"]) == 0:
            params["Cmd"] = image_infos.get("Config", {"Cmd": []}).get("Cmd")
            if params["Cmd"] is None:
                params["Cmd"] = []
        if len(params["Cmd"]) == 0 and len(params["Entrypoint"]) == 0:
            params["Cmd"] = ["/bin/sh"]
        self._prepare_init_and_interface_env(params)

        # Pass user configured for image to init script
        if image_infos.get("Config", {"User": ""}).get("User"):
            params["User"] = "root"
            params["Env"].append("GNS3_USER={}".format(image_infos.get("Config", {"User": ""})["User"]))

        variables = self.project.variables
        if not variables:
            variables = []

        for var in variables:
            # Handle both Pydantic Variable objects and dictionaries
            if hasattr(var, "name"):
                # Pydantic Variable object
                var_name = var.name
                var_value = getattr(var, "value", "") or ""
            else:
                # Dictionary format
                var_name = var.get("name", "")
                var_value = var.get("value", "") or ""

            formatted = self._format_env(variables, var_value)
            params["Env"].append(f"{var_name}={formatted}")

        if self._environment:
            for env in self._environment.strip().split("\n"):
                env = env.strip()
                if env.split("=")[0] == "":
                    self.project.emit(
                        "log.warning", {"message": f"{self.name} has invalid environment variable: {env}"}
                    )
                    continue
                if not env.startswith("GNS3_"):
                    formatted = self._format_env(variables, env)
                    vm_name = self._name.replace(",", ",,")
                    project_path = self.project.path.replace(",", ",,")
                    formatted = formatted.replace("%vm-name%", '"' + vm_name.replace('"', '\\"') + '"')
                    formatted = formatted.replace("%vm-id%", self._id)
                    formatted = formatted.replace("%project-id%", self.project.id)
                    formatted = formatted.replace("%project-path%", '"' + project_path.replace('"', '\\"') + '"')
                    params["Env"].append(formatted)

        if self._console_type == "vnc":
            await self._start_vnc()
            params["Env"].append(
                "QT_GRAPHICSSYSTEM=native"
            )  # To fix a Qt issue: https://github.com/GNS3/gns3-server/issues/556
            params["Env"].append(f"DISPLAY=:{self._display}")
            params["HostConfig"]["Mounts"].append(
                {
                    "Type": "bind",
                    "Source": f"/tmp/.X11-unix/X{self._display}",
                    "Target": f"/tmp/.X11-unix/X{self._display}",
                    "ReadOnly": True,
                }
            )

        if self._extra_hosts:
            extra_hosts = self._format_extra_hosts(self._extra_hosts)
            if extra_hosts:
                params["Env"].append(f"GNS3_EXTRA_HOSTS={extra_hosts}")

        # Support name in Doker: [a-zA-Z0-9][a-zA-Z0-9_.-]
        try:
            result = await self.manager.query("POST", f"containers/create?name={self.docker_name}", data=params)
        except DockerHttp409Error:
            # Container name already exists. This can happen when the server crashes
            # and leaves containers behind. Try to remove the conflicting container.
            log.warning(
                f"Container name '{self.docker_name}' is already in use, attempting to clean up the stale container..."
            )
            try:
                # Try to get and remove the conflicting container
                try:
                    container_info = await self.manager.query("GET", f"containers/{self.docker_name}/json")
                    container_id = container_info["Id"]
                    # Force remove the container
                    await self.manager.query("DELETE", f"containers/{container_id}", params={"force": 1, "v": 1})
                    log.info(f"Removed stale container '{self.docker_name}' ({container_id})")
                except DockerHttp404Error:
                    # Container doesn't exist anymore, race condition - just continue
                    pass
                # Retry creating the container
                result = await self.manager.query("POST", f"containers/create?name={self.docker_name}", data=params)
            except DockerError as e:
                log.error(f"Failed to clean up conflicting container '{self.docker_name}': {e}")
                raise
        self._cid = result["Id"]
        log.debug(f"Docker container '{self._name}' [{self._id}] created")
        if self._cpus > 0:
            log.debug(f"CPU limit set to {self._cpus} CPUs")
        if self._memory > 0:
            log.debug(f"Memory limit set to {self._memory} MB")
        return True

    def _format_env(self, variables, env):
        for variable in variables:
            # Handle both Pydantic Variable objects and dictionaries
            if hasattr(variable, "name"):
                # Pydantic Variable object
                var_name = variable.name
                var_value = getattr(variable, "value", "") or ""
            else:
                # Dictionary format
                var_name = variable.get("name", "")
                var_value = variable.get("value", "") or ""

            env = env.replace("${" + var_name + "}", var_value)
        return env

    def _format_extra_hosts(self, extra_hosts):
        # Split on the first colon only: the hostname cannot contain colons,
        # while IPv6 addresses do. A plain split(":") would break on IPv6.
        lines = [h.strip() for h in self._extra_hosts.split("\n") if h.strip() != ""]
        hosts = []
        for host in lines:
            hostname, separator, ip = host.partition(":")
            if not separator:
                raise DockerError(f"Can't apply `ExtraHosts`, wrong format: {extra_hosts}")
            hostname = hostname.strip()
            ip = ip.strip()
            if hostname and ip:
                hosts.append((hostname, ip))
        return "\n".join([f"{h[1]}\t{h[0]}" for h in hosts])

    def _format_devices(self, devices_value):
        """
        Parse a GNS3_DEVICES value into Docker HostConfig Devices entries.

        Mirrors `docker run --device`: items are whitespace/comma-separated and
        each is ``host[:container[:permissions]]`` (e.g. /dev/fuse,
        /dev/fuse:/dev/fuse:rwm). Docker resolves type/major/minor from the host
        node itself, so the device must exist on the host -- the host-readiness
        check warns when /dev/fuse is missing (load the fuse module).
        """

        formatted = []
        for raw in devices_value.replace(",", " ").split():
            parts = raw.split(":")
            if len(parts) == 1:
                on_host = in_container = parts[0]
                permissions = "rwm"
            elif len(parts) == 2:
                on_host, in_container = parts
                permissions = "rwm"
            elif len(parts) == 3:
                on_host, in_container, permissions = parts
            else:
                continue
            formatted.append(
                {
                    "PathOnHost": on_host,
                    "PathInContainer": in_container,
                    "CgroupPermissions": permissions,
                }
            )
        return formatted

    @lifecycle_action
    async def update(self):
        """
        Destroy and recreate the container with the new settings
        """

        # We need to save the console and state and restore it
        console = self.console
        aux = self.aux
        state = await self._get_container_state()

        # reset the docker container, but don't release the NIO UDP ports
        await self.reset(False)
        await self.create()
        self.console = console
        self.aux = aux
        if state == "running":
            await self.start()

    @lifecycle_action
    async def start(self):
        """
        Starts this Docker container.
        """

        await self.manager.install_resources()

        try:
            state = await self._get_container_state()
        except DockerHttp404Error:
            raise DockerError(
                f"Docker container '{self.name}' with ID {self._cid} does not exist or is not ready yet. Please try again in a few seconds."
            )
        if state == "paused":
            await self.unpause()
        elif state == "running":
            self.status = "started"
            await self._start_interface_monitor()
            return
        else:
            if (
                self.aux_type != "none"
                and self.effective_privileged
                and not Config.instance().settings.Docker.allow_aux_console_on_privileged_containers
            ):
                # A privileged container is host-root equivalent and the aux shell bypasses the
                # image's own authentication (it is a docker exec from outside, gated by no vendor
                # login), so the aux server must not start without an explicit operator opt-in.
                # Checked before the container is started: a denial must not leave a running
                # container behind the failed start, and enabling the setting afterwards makes
                # the next start a full one (the running-state fast path never starts aux).
                raise DockerError(
                    "Auxiliary console is not allowed on privileged containers: set "
                    "allow_aux_console_on_privileged_containers = true in the [Docker] section of "
                    "gns3_server.conf to enable it"
                )

            if self._console_type == "vnc" and not self._vnc_process:
                # restart the vnc process in case it had previously crashed, on
                # the display the container was created with; the socket left by
                # the crashed process must go, the container bind-mounts the new
                # one when it starts
                x11_socket = f"/tmp/.X11-unix/X{self._display}"
                with contextlib.suppress(FileNotFoundError):
                    os.remove(x11_socket)
                await self._start_vnc_process(restart=True)
                try:
                    await wait_for_file_creation(x11_socket)
                except TimeoutError:
                    raise DockerError(f'x11 socket file "{x11_socket}" does not exist')
                monitor_process(self._vnc_process, self._vnc_callback)

            if self._console_websocket:
                await self._console_websocket.close()
                self._console_websocket = None
            self._cleanup_console_resources()
            await self._clean_servers()

            mark_started(self)
            # The image's startup logic must meet its volumes in their
            # recorded native ownership (see the volume ownership contract):
            # init.sh applies it in-container for standard images; skip-init
            # images get the host-side helper here.
            await self._ensure_native_volume_ownership()
            await self.manager.query("POST", f"containers/{self._cid}/start")
            await asyncio.sleep(0.5)  # give the Docker container some time to start
            # The server-uid ownership pass (_fix_permissions) deliberately
            # does NOT run at start: it would strip the native ownership the
            # image's startup logic is about to rely on. The runtime pass is
            # left to the stop path.
            self._namespace = await self._get_namespace()

            await self._start_ubridge(require_privileged_access=True)

            for adapter_number in range(0, self.adapters):
                adapter = self._ethernet_adapters[adapter_number]
                # Single-port adapters (the standard case) loop once, keeping
                # the historical command sequence; multi-port adapters
                # (e.g. IOL's 4-port units) get one bridge per port.
                for port_number in range(0, adapter.interfaces):
                    nio = adapter.get_nio(port_number)
                    async with self.manager.ubridge_lock:
                        try:
                            await self._add_ubridge_connection(nio, adapter_number, port_number)
                        except UbridgeNamespaceError:
                            log.error("Container %s failed to start", self.name)
                            await self.stop()

                            # The container can crash soon after the start, this means we can not move the interface to the container namespace
                            logdata = await self._get_log()
                            for line in logdata.split("\n"):
                                log.error(line)
                            raise DockerError(logdata)

            await self._start_console_server()

            if self.aux_type != "none":
                await self._start_aux()

        self._permissions_fixed = False
        self.status = "started"
        await self._start_interface_monitor()
        log.debug(
            f"Docker container '{self._name}' [{self._image}] started listen for {self.console_type} on {self.console}"
        )

    async def _start_console_server(self):
        """
        Dispatch the console server start based on console_type.
        May be overridden to add extra console types (e.g. docker_exec).
        """
        if self.console_type in ("telnet", "ssh"):
            await self._start_console()
        elif self.console_type == "http" or self.console_type == "https":
            await self._start_http()

    async def _start_aux(self):
        """
        Start an auxiliary console
        """

        # We can not use the API because docker doesn't expose a websocket api for exec
        # https://github.com/GNS3/gns3-gui/issues/1039
        try:
            process = await asyncio.subprocess.create_subprocess_exec(
                "script",
                "-qfc",
                f"docker exec -i -t {self._cid} /gns3/bin/busybox sh -c 'while true; do TERM=vt100 /gns3/bin/busybox sh; done'",
                "/dev/null",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            raise DockerError(f"Could not start auxiliary console process: {e}")
        if self.aux_type == "telnet":
            server = AsyncioTelnetServer(reader=process.stdout, writer=process.stdin, binary=True, echo=True)
            transport = "Telnet"
        else:
            server = AsyncioSSHServer(reader=process.stdout, writer=process.stdin)
            transport = "SSH"
        try:
            self._telnet_servers.append(await server.start(self._manager.port_manager.console_host, self.aux))
        except OSError as e:
            raise DockerError(
                f"Could not start {transport} server on socket {self._manager.port_manager.console_host}:{self.aux}: {e}"
            )
        log.debug(f"Docker container '{self.name}' started listening for auxiliary {self.aux_type} on {self.aux}")

    async def _fix_permissions(self):
        """
        Because docker run as root we need to fix permission and ownership to allow user to interact
        with it from their filesystem and do operation like file delete
        """

        state = await self._get_container_state()
        log.debug(f"Docker container '{self._name}' fix ownership, state = {state}")
        if state == "stopped" or state == "exited":
            # We need to restart it to fix permissions
            await self.manager.query("POST", f"containers/{self._cid}/start")

        for volume in self._volumes:
            log.debug(f"Docker container '{self._name}' [{self._image}] fix ownership on {volume}")

            try:
                process = await asyncio.subprocess.create_subprocess_exec(
                    "docker",
                    "exec",
                    self._cid,
                    "/gns3/bin/busybox",
                    "sh",
                    "-c",
                    "("
                    # preserve comment lines (e.g. the not_in_image marker):
                    # the stat pass must not wipe the record's annotations
                    f'[ -f "{volume}/.gns3_perms" ] && /gns3/bin/busybox grep "^#" "{volume}/.gns3_perms";'
                    f'/gns3/bin/busybox find "{volume}" -depth -print0'
                    f" | /gns3/bin/busybox xargs -0 /gns3/bin/busybox stat -c '%a:%u:%g:%n'"
                    ")"
                    f' > "{volume}/.gns3_perms"'
                    f' && /gns3/bin/busybox chmod -R u+rX "{volume}"'
                    f' && /gns3/bin/busybox chown {os.getuid()}:{os.getgid()} -R "{volume}"',
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as e:
                raise DockerError(f"Could not fix permissions for {volume}: {e}")
            await process.wait()
            if process.returncode != 0:
                stderr = (await process.stderr.read()).decode(errors="replace").strip()
                log.error(
                    "Failed to fix permissions on '%s' for container '%s': %s",
                    volume,
                    self._name,
                    stderr or f"exit code {process.returncode}",
                )
            else:
                self._permissions_fixed = True

    async def _volume_tree_is_foreign(self, host_dir):
        """
        True when the volume tree is not fully owned by the server user:
        the running-state native ownership a start established, left behind
        when the previous session never closed cleanly.

        The root itself is checked first: os.walk silently yields nothing
        for a directory it cannot list, and the restrictive root a
        start-time establish writes is exactly that — a walk alone would
        report the tree as clean.
        """

        try:
            if os.lstat(host_dir).st_uid != os.getuid():
                return True
        except OSError:
            return False  # gone under us: the seed creates it fresh
        return await wait_run_in_executor(self._directory_has_foreign_files, host_dir)

    def _directory_has_foreign_files(self, directory):
        """
        Synchronous walk (run in an executor): return True as soon as an
        entry not owned by the server user is found under ``directory``.
        What we are looking for are files the container wrote as root —
        the unprivileged server can neither chown nor delete them.
        """

        uid = os.getuid()
        for root, dirs, files in os.walk(directory):
            for entry in dirs + files:
                try:
                    if os.stat(os.path.join(root, entry)).st_uid != uid:
                        return True
                except OSError:
                    # An entry we cannot stat is not ours to delete either;
                    # treat it as foreign and let the reclaim sort it out.
                    return True
        return False

    async def _reclaim_directory_ownership(self, directory):
        """
        Best-effort reclaim of files the container left owned by root.

        The stop-time permission pass necessarily runs before the
        container's processes exit, so anything they write during the
        shutdown window (and everything after a SIGKILL path) lands as
        root-owned on the host. An unprivileged server cannot chown or
        delete those files, but it can ask Docker to run a throwaway
        container of the node's own image — entrypoint overridden to the
        GNS3 busybox, so nothing of the guest boots — and chown the tree
        back from the container's root side. Docker is the only privilege
        door a non-root server has.

        :returns: True when ``directory`` is (now) owned by the server
            user, False when the reclaim could not run or failed.
        """

        if not os.path.exists(directory):
            return True
        try:
            if not await wait_run_in_executor(self._directory_has_foreign_files, directory):
                log.debug(f"Docker container '{self._name}': no foreign-owned files under '{directory}'")
                return True
        except OSError as e:
            log.warning(f"Docker container '{self._name}': could not inspect '{directory}' for root-owned files: {e}")
            return False

        uid, gid = os.getuid(), os.getgid()
        try:
            resources_path = self.manager.resources_path()
        except OSError as e:
            log.warning(f"Docker container '{self._name}': cannot access resources to reclaim '{directory}': {e}")
            return False

        log.info(
            f"Docker container '{self._name}': reclaiming root-owned files under '{directory}' via a one-shot container"
        )
        # Prefer the image's own chown over the static busybox one: busybox's
        # chown dlopens NSS modules from the image, which mismatch the static
        # glibc and abort on NOS images whose glibc differs (same reasoning
        # as the container-side pass in _fix_permissions). --pull=never keeps
        # a stale tag reference from turning into a registry pull attempt,
        # and the create-time image ID (when known) is immune to retagging.
        # --user 0:0 overrides a USER baked into the image (e.g.
        # ghcr.io/nokia/srlinux runs as "user"): without it the "privileged"
        # helper is exactly as unprivileged as the server itself and
        # chmod/chown fail with EPERM on files written by other uids.
        image_ref = self._image_id or self._image
        try:
            process = await asyncio.subprocess.create_subprocess_exec(
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--pull",
                "never",
                "--user",
                "0:0",
                "--entrypoint",
                "/gns3/bin/busybox",
                "-v",
                f"{resources_path}:/gns3:ro",
                "-v",
                f"{directory}:/target",
                image_ref,
                "sh",
                "-c",
                "/gns3/bin/busybox chmod -R u+rwX /target"
                f" && ( command -v chown >/dev/null 2>&1 && chown {uid}:{gid} -R /target"
                f" || /gns3/bin/busybox chown {uid}:{gid} -R /target )",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            log.warning(f"Docker container '{self._name}': could not reclaim ownership of '{directory}': {e}")
            return False
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
        except TimeoutError:
            process.kill()
            await process.communicate()
            log.warning(f"Docker container '{self._name}': reclaiming '{directory}' timed out")
            return False
        if process.returncode != 0:
            log.warning(
                f"Docker container '{self._name}': reclaiming '{directory}' failed: "
                f"{stderr.decode(errors='replace').strip() or f'exit code {process.returncode}'}"
            )
            return False
        return True

    async def _start_vnc_process(self, restart=False):
        """
        Starts the VNC process.
        """

        # on restart, keep the display the container was created with
        if self._display is None:
            self._display = self._get_free_display_port()
        tigervnc_path = shutil.which("Xtigervnc") or shutil.which("Xvnc")

        if not tigervnc_path:
            raise DockerError("Please install TigerVNC server before using VNC support")

        if tigervnc_path:
            with open(os.path.join(self.working_dir, "vnc.log"), "w") as fd:
                self._vnc_process = await asyncio.create_subprocess_exec(
                    tigervnc_path,
                    "-extension",
                    "MIT-SHM",
                    "-geometry",
                    self._console_resolution,
                    "-depth",
                    "16",
                    "-interface",
                    self._manager.port_manager.console_host,
                    "-rfbport",
                    str(self.console),
                    "-AlwaysShared",
                    "-SecurityTypes",
                    "None",
                    "-desktop",
                    self.name,
                    f":{self._display}",
                    stdout=fd,
                    stderr=subprocess.STDOUT,
                )

    async def _start_vnc(self):
        """
        Starts a VNC server for this container
        """

        tigervnc_path = shutil.which("Xtigervnc") or shutil.which("Xvnc")
        if not tigervnc_path:
            raise DockerError("Please install TigerVNC server before using VNC support")
        self._release_display()
        self._display = self._get_free_display_port()
        await self._start_vnc_process()
        x11_socket = os.path.join("/tmp/.X11-unix/", f"X{self._display}")
        try:
            await wait_for_file_creation(x11_socket)
        except TimeoutError:
            raise DockerError(f'x11 socket file "{x11_socket}" does not exist')

        if not hasattr(sys, "_called_from_test") or not sys._called_from_test:
            # Start vncconfig for tigervnc clipboard support, connection available only after socket creation.
            tigervncconfig_path = shutil.which("vncconfig")
            if tigervnc_path and tigervncconfig_path:
                self._vncconfig_process = await asyncio.create_subprocess_exec(
                    tigervncconfig_path, "-display", f":{self._display}", "-nowin"
                )

        # sometimes the VNC process can crash
        monitor_process(self._vnc_process, self._vnc_callback)

    def _vnc_callback(self, returncode):
        """
        Called when the process has stopped.

        :param returncode: Process returncode
        """

        if returncode != 0 and self._closing is False:
            self.project.emit(
                "log.error",
                {
                    "message": f"The vnc process has stopped with return code {returncode} for node '{self.name}'. Please restart this node."
                },
            )
            self._vnc_process = None

    async def _start_http(self):
        """
        Starts an HTTP tunnel to container localhost. It's not perfect
        but the only way we have to inject network packet is using nc.
        """

        log.debug("Forward HTTP for %s to %d", self.name, self._console_http_port)
        command = [
            "docker",
            "exec",
            "-i",
            self._cid,
            "/gns3/bin/busybox",
            "nc",
            "127.0.0.1",
            str(self._console_http_port),
        ]
        # We replace host and port in the server answer otherwise some link could be broken
        server = AsyncioRawCommandServer(
            command,
            replaces=[
                (
                    b"://127.0.0.1",  # {{HOST}} mean client host
                    b"://{{HOST}}",
                ),
                (
                    f":{self._console_http_port}".encode(),
                    f":{self.console}".encode(),
                ),
            ],
        )
        self._telnet_servers.append(
            await asyncio.start_server(server.run, self._manager.port_manager.console_host, self.console)
        )

    async def _window_size_changed_callback(self, columns, rows):
        """
        Called when the console window size has been changed.
        (when naws is enabled in the Telnet server)

        :param columns: number of columns
        :param rows: number of rows
        """

        # resize the container TTY.
        try:
            await self._manager.query("POST", f"containers/{self._cid}/resize?h={rows}&w={columns}")
        except DockerError as e:
            log.warning(f"Could not resize the container TTY: {e}")

    async def _start_console(self):
        """
        Starts streaming the console via telnet or ssh
        """

        class InputStream:
            def __init__(self):
                self._data = b""

            def write(self, data):
                self._data += data

            async def drain(self):
                if not self.ws.closed:
                    await self.ws.send_bytes(self._data)
                self._data = b""

        output_stream = asyncio.StreamReader()
        input_stream = InputStream()
        if self.console_type == "telnet":
            telnet = AsyncioTelnetServer(
                reader=output_stream,
                writer=input_stream,
                echo=True,
                naws=True,
                window_size_changed_callback=self._window_size_changed_callback,
            )
            transport = "Telnet"
        else:
            telnet = AsyncioSSHServer(reader=output_stream, writer=input_stream)
            transport = "SSH"
        try:
            self._telnet_servers.append(await telnet.start(self._manager.port_manager.console_host, self.console))
        except OSError as e:
            raise DockerError(
                f"Could not start {transport} server on socket {self._manager.port_manager.console_host}:{self.console}: {e}"
            )

        self._console_websocket = await self.manager.websocket_query(
            f"containers/{self._cid}/attach/ws?stream=1&stdin=1&stdout=1&stderr=1"
        )
        input_stream.ws = self._console_websocket
        output_stream.feed_data(self.name.encode() + b" console is now available... Press RETURN to get started.\r\n")
        asyncio.ensure_future(self._read_console_output(self._console_websocket, output_stream))

    async def _read_console_output(self, ws, out):
        """
        Reads Websocket and forward it to the telnet

        :param ws: Websocket connection
        :param out: Output stream
        """

        while True:
            msg = await ws.receive()
            if msg.type == aiohttp.WSMsgType.TEXT:
                out.feed_data(msg.data.encode())
            elif msg.type == aiohttp.WSMsgType.BINARY:
                out.feed_data(msg.data)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                log.critical(f"Docker WebSocket Error: {ws.exception()}")
            else:
                out.feed_eof()
                await ws.close()
                break

    async def reset_console(self):
        """
        Reset the console.
        """

        if self.console_type not in ("telnet", "ssh"):
            return

        if self._console_websocket:
            await self._console_websocket.close()
        await self._clean_servers()
        await self._start_console()

    async def is_running(self):
        """
        Checks if the container is running.

        :returns: True or False
        :rtype: bool
        """

        state = await self._get_container_state()
        if state == "running":
            return True
        if self.status == "started":  # The container crashed we need to clean
            await self.stop()
        return False

    async def is_up(self):
        """
        Checks if the container exists in a running or paused state.

        Both mean the container holds live state that recreating it would
        discard. is_running() is not usable for that question: it reports a
        paused container as not running, and it stops a crashed container as
        a side effect.

        :returns: True or False
        :rtype: bool
        """

        return await self._get_container_state() in ("running", "paused")

    @lifecycle_action
    async def restart(self):
        """
        Restart this Docker container.
        """

        mark_started(self)
        await self._stop_interface_monitor()
        await self.manager.query("POST", f"containers/{self._cid}/restart")
        await self._start_interface_monitor()
        log.debug(f"Docker container '{self._name}' [{self._image}] restarted")

    def _cleanup_console_resources(self):
        """
        Clean up console resources before restart.
        May be overridden (e.g. VendorDockerVM closes the exec pty socket).
        """
        pass

    async def _clean_servers(self):
        """
        Clean the list of running console servers
        """

        if len(self._telnet_servers) > 0:
            for telnet_server in self._telnet_servers:
                telnet_server.close()
                await telnet_server.wait_closed()
            self._telnet_servers = []

    @lifecycle_action
    async def stop(self, graceful: bool = False):
        """
        Stops this Docker container.

        :param graceful: request a graceful SIGTERM shutdown (honoured by the
            vendor NOS override). The default immediate kill is used on the
            internal paths (delete, update, close, crash cleanup), where the
            container is force-deleted or recreated right after anyway.
        """

        try:
            await self._stop_interface_monitor()
            if self._console_websocket:
                await self._console_websocket.close()
                self._console_websocket = None
            self._cleanup_console_resources()
            await self._clean_servers()
            # The next start spawns a fresh uBridge process — its capabilities
            # must be re-probed (see _ubridge_tc_capabilities).
            self._ubridge_tc_caps = None
            # The uBridge process dies with every bridge it hosted — drop the
            # relay bridge names too, or the next start would skip
            # "bridge create" for them (the gate checks the name's presence)
            # and fail on "bridge add_nio_udp: bridge doesn't exist".
            self._bridges.clear()
            # veth host ends live in the root namespace but do NOT survive
            # container death: the kernel deletes the whole pair when the
            # container network namespace goes away. Remove them here so the
            # container-still-alive case is cleaned in a controlled way while
            # the uBridge channel is up; if the container is already dead the
            # sends fail with "no such device" and are suppressed inside.
            await self._remove_kernel_veths()
            await self._stop_ubridge()

            try:
                state = await self._get_container_state()
            except DockerHttp404Error:
                self.status = "stopped"
                return

            if state == "paused":
                await self.unpause()

            if not self._permissions_fixed:
                await self._fix_permissions()

            state = await self._get_container_state()
            if state != "stopped" and state != "exited":
                try:
                    await self._terminate_container(graceful=graceful)
                    log.debug(f"Docker container '{self._name}' [{self._image}] stopped")
                except DockerHttp409Error:
                    # Container is already stopped
                    pass
        # Ignore runtime error because when closing the server
        except RuntimeError as e:
            log.debug(f"Docker runtime error when closing: {e!s}")
            return
        self.status = "stopped"

    async def _terminate_container(self, graceful: bool = False):
        """
        Final termination of a still-running container: immediate SIGKILL.
        GNS3 has already persisted container state (permissions via
        _fix_permissions, /gns3volumes) before this point, and the business
        process (often an interactive shell) ignores SIGTERM — a stop grace
        period buys nothing but latency. Vendor NOS containers override this
        with a graceful SIGTERM shutdown when asked (see VendorDockerVM);
        the ``graceful`` flag is accepted here only for signature
        compatibility.
        """

        await self.manager.query("POST", f"containers/{self._cid}/kill")

    @lifecycle_action
    async def pause(self):
        """
        Pauses this Docker container.
        """

        await self.manager.query("POST", f"containers/{self._cid}/pause")
        self.status = "suspended"
        log.debug(f"Docker container '{self._name}' [{self._image}] paused")

    @lifecycle_action
    async def unpause(self):
        """
        Unpauses this Docker container.
        """

        await self.manager.query("POST", f"containers/{self._cid}/unpause")
        self.status = "started"
        log.debug(f"Docker container '{self._name}' [{self._image}] unpaused")

    @lifecycle_action
    async def close(self):
        """
        Closes this Docker container.
        """

        self._closing = True
        if not (await super().close()):
            return False
        await self.reset()
        # Whatever the container's processes wrote after the stop-time
        # permission pass (the shutdown window, or any SIGKILL path) is
        # still owned by root on the host and would make the node
        # directory undeletable for the unprivileged server. Reclaim it
        # before close() returns: project deletion rmtrees the directory
        # right after the nodes close.
        await self._reclaim_directory_ownership(self.working_dir)

    @lifecycle_action
    async def reset(self, release_nio_udp_ports=True):

        try:
            state = await self._get_container_state()
            if state == "paused" or state == "running":
                await self.stop()

            if self.console_type == "vnc":
                if self._vncconfig_process:
                    try:
                        self._vncconfig_process.terminate()
                        await self._vncconfig_process.wait()
                    except ProcessLookupError:
                        pass
                if self._vnc_process:
                    try:
                        self._vnc_process.terminate()
                        await self._vnc_process.wait()
                    except ProcessLookupError:
                        pass

                    # only remove the socket of our own Xvnc, never another node's
                    if self._display:
                        display = f"/tmp/.X11-unix/X{self._display}"
                        try:
                            if os.path.exists(display):
                                os.remove(display)
                        except OSError as e:
                            log.warning(f"Could not remove display {display}: {e}")
                self._release_display()
                self._display = None

            # v – 1/True/true or 0/False/false, Remove the volumes associated to the container. Default false.
            # force - 1/True/true or 0/False/false, Kill then remove the container. Default false.
            try:
                await self.manager.query("DELETE", f"containers/{self._cid}", params={"force": 1, "v": 1})
            except DockerHttp404Error:
                # Container already removed (normal case)
                pass
            except DockerError as e:
                # Container deletion failed - log warning but don't block project close
                # The stale container will be cleaned up when the project is opened again
                log.warning(f"Failed to delete Docker container '{self.docker_name}': {e}")
            log.debug(f"Docker container '{self._name}' [{self._image}] removed")

            if release_nio_udp_ports:
                for adapter in self._ethernet_adapters:
                    if adapter is not None:
                        for nio in adapter.ports.values():
                            if nio and isinstance(nio, NIOUDP):
                                self.manager.port_manager.release_udp_port(nio.lport, self._project)
        # Ignore runtime error because when closing the server
        except (DockerHttp404Error, RuntimeError) as e:
            log.debug(f"Docker error when closing: {e!s}")
            return

    def _get_container_ifname(self, adapter_number):
        """
        Return the interface name used inside the container for *adapter_number*.
        May be overridden to provide custom naming (e.g. mgmt0, e1-1).
        """
        return f"eth{adapter_number}"

    def _bridge_name(self, adapter_number, port_number=0):
        """
        uBridge bridge name for an adapter port. Adapters with a single
        port (every standard Docker node) keep the historical
        "bridge{adapter}" name; multi-port adapters (e.g. IOL's 4-port
        units) get one bridge per port.

        :param adapter_number: adapter number
        :param port_number: port number on the adapter
        """

        if port_number:
            return f"bridge{adapter_number}_{port_number}"
        return f"bridge{adapter_number}"

    async def _start_interface_monitor(self):
        """Monitor administrative state changes for this container's adapters.

        Docker does not expose guest ``ip link set`` changes as daemon events.
        Run one small BusyBox loop through the Engine exec API and keep its
        hijacked output stream open.  The loop samples all GNS3 interfaces in
        one process; notifications are emitted on changes and periodically to
        resynchronize newly connected Web UI clients.
        """

        if self._interface_monitor_task and not self._interface_monitor_task.done():
            return

        await self._stop_interface_monitor()
        # Remember when this container run began: die events older than this
        # belong to a previous run (e.g. the die a "docker restart" delivers
        # for the run it just replaced) and must be ignored by the
        # convergence handler.
        self._container_running_since_ns = time.time_ns()
        # The daemon events stream is what converges the node when the
        # container dies; the exec stream armed below only reports interface
        # state. Both are armed together, wherever a container run begins.
        self.manager.ensure_events_monitor()
        if not self._cid or not self.adapters:
            return

        interface_names = [self._get_container_ifname(adapter_number) for adapter_number in range(self.adapters)]
        script = (
            "while :; do "
            "for ifname do "
            'flags=$(/gns3/bin/busybox cat "/sys/class/net/$ifname/flags" 2>/dev/null) || continue; '
            '/gns3/bin/busybox printf \'%s=%s\\n\' "$ifname" "$flags"; '
            "done; "
            "/gns3/bin/busybox sleep 1; "
            "done"
        )

        try:
            result = await self.manager.query(
                "POST",
                f"containers/{self._cid}/exec",
                data={
                    "AttachStdout": True,
                    "AttachStderr": False,
                    "Tty": True,
                    "User": "root",
                    "Cmd": ["/gns3/bin/busybox", "sh", "-c", script, "sh", *interface_names],
                },
            )
            exec_id = result["Id"]
            reader, writer = await asyncio.open_unix_connection(self.manager._server_url)
            body = json.dumps({"Detach": False, "Tty": True})
            request = (
                f"POST /v{self.manager._api_version}/exec/{exec_id}/start HTTP/1.1\r\n"
                "Host: docker\r\n"
                "Connection: Upgrade\r\n"
                "Upgrade: tcp\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n\r\n{body}"
            ).encode()
            writer.write(request)
            await writer.drain()
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            status_line = headers.split(b"\r\n", 1)[0]
            if b" 101 " not in status_line and b" 200 " not in status_line:
                raise DockerError(f"Docker interface monitor was rejected: {status_line.decode(errors='ignore')}")
        except (
            TimeoutError,
            DockerError,
            OSError,
            KeyError,
            TypeError,
            RuntimeError,
            asyncio.IncompleteReadError,
        ) as e:
            if "writer" in locals():
                await self._close_interface_monitor_writer(writer)
            log.warning("Could not monitor interfaces for Docker container '%s': %s", self.name, e)
            return

        self._interface_statuses.clear()
        self._interface_status_times.clear()
        self._interface_monitor_writer = writer
        self._interface_monitor_task = asyncio.create_task(self._read_interface_statuses(reader))

    async def _stop_interface_monitor(self):
        """Close the Docker exec stream and its reader task."""

        task = self._interface_monitor_task
        self._interface_monitor_task = None
        if task:
            task.cancel()
        writer = self._interface_monitor_writer
        self._interface_monitor_writer = None
        if writer:
            await self._close_interface_monitor_writer(writer)
        if task:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._interface_statuses.clear()
        self._interface_status_times.clear()

    @staticmethod
    async def _close_interface_monitor_writer(writer):
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()

    async def _read_interface_statuses(self, reader):
        """Read ``ifname=flags`` records and emit changed adapter states."""

        interfaces = {
            self._get_container_ifname(adapter_number): adapter_number for adapter_number in range(self.adapters)
        }
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                record = line.decode(errors="replace").strip("\r\n")
                ifname, separator, flags_text = record.partition("=")
                adapter_number = interfaces.get(ifname)
                if not separator or adapter_number is None:
                    continue
                try:
                    is_up = bool(int(flags_text, 0) & 0x1)  # Linux IFF_UP
                except ValueError:
                    continue
                status = "started" if is_up else "stopped"
                now = asyncio.get_running_loop().time()
                if (
                    self._interface_statuses.get(adapter_number) == status
                    and now - self._interface_status_times.get(adapter_number, 0)
                    < self._INTERFACE_STATUS_RESYNC_INTERVAL
                ):
                    continue
                self._interface_statuses[adapter_number] = status
                self._interface_status_times[adapter_number] = now
                self.project.emit(
                    "node.interface_status",
                    {
                        "project_id": self.project.id,
                        "node_id": self.id,
                        "adapter_number": adapter_number,
                        "port_number": 0,
                        "status": status,
                    },
                )
        except asyncio.CancelledError:
            # stop()/restart() end the monitor on purpose: this is not a
            # container death, so the loss handler must not run.
            raise
        except (OSError, RuntimeError) as e:
            log.debug("Docker interface monitor for '%s' stopped: %s", self.name, e)
        finally:
            if self._interface_monitor_task is asyncio.current_task():
                self._interface_monitor_task = None
                writer = self._interface_monitor_writer
                self._interface_monitor_writer = None
                if writer:
                    await self._close_interface_monitor_writer(writer)
        # The stream ended on its own while the node is still considered
        # started: interface updates are gone. Whether the container died is
        # not inferred from this — the daemon events stream is the
        # authoritative death signal (Docker.ensure_events_monitor).
        if self.status == "started":
            log.warning(
                "The interface monitor of Docker container '%s' was lost;"
                " interface status updates will not resume until the node is restarted",
                self.name,
            )

    async def _converge_on_container_death(self, event):
        """Converge the node status when the daemon reports the container died.

        The daemon events stream is the authoritative death signal: it
        carries the exit code and replays whatever happened while the
        connection was down. This handler queues behind the node's lifecycle
        lease, so a death caused by our own stop/restart (which holds the
        lease) waits for it to finish and is then dropped by the guards
        below.
        """

        actor = event.get("Actor") or {}
        action = event.get("Action")
        async with node_lease(self):
            if self.status != "started" or self._closing:
                # Our own stop/restart/close already converged the node, or
                # it was never running.
                return
            container_id = actor.get("ID") or ""
            if not container_id.startswith(self._cid or ""):
                # The container of a previous generation of this node (it
                # was recreated, e.g. by an update).
                return
            if event.get("timeNano", 0) < self._container_running_since_ns:
                # The die of the previous run of this same container (e.g.
                # an external "docker restart").
                return
            if action == "die":
                attributes = actor.get("Attributes") or {}
                try:
                    exit_code = int(attributes.get("exitCode") or 0)
                except (TypeError, ValueError):
                    exit_code = 0
                if exit_code:
                    self.project.emit(
                        "log.error",
                        {"message": f"Docker container '{self.name}' has exited unexpectedly, exit code {exit_code}"},
                    )
                log.info(
                    "Docker container '%s' has exited (exit code %s), stopping the node",
                    self.name,
                    exit_code,
                )
            else:
                log.info("Docker container '%s' has been removed, stopping the node", self.name)
            await self.stop()

    async def _add_ubridge_connection(self, nio, adapter_number, port_number=0):
        """
        Create the adapter's interfaces at container start.

        Every adapter is born as a veth pair — the unified interface —
        regardless of NIO type: the guest end moves into the container
        namespace as eth{N}, the host end stays in the root namespace. A
        kernel-datapath NIO (NIOBridge) enslaves the host end into the
        per-link Linux bridge; a relay NIO (UDP) attaches it to the uBridge
        relay via AF_PACKET. The datapath is thus a runtime decision: any
        link type can be attached to a running container without touching
        its interfaces.

        :param nio: NIO instance, or None for an unconnected adapter — the
            veth still exists (carrier off) so the interface shows up inside
            the container
        :param adapter_number: adapter number
        :param port_number: port number on the adapter (standard Docker
            adapters have a single port, so this is always 0)
        """

        try:
            adapter = self._ethernet_adapters[adapter_number]
        except IndexError:
            raise DockerError(f"Adapter {adapter_number} doesn't exist on Docker container '{self.name}'")

        if port_number and adapter.interfaces == 1:
            raise DockerError(
                f"Port {port_number} doesn't exist on adapter {adapter_number} of Docker container '{self.name}'"
            )

        await self._create_veth(adapter_number, port_number)

        if nio:
            await self._connect_nio(adapter_number, nio, port_number)
            await self._set_adapter_carrier(adapter_number, not nio.suspend, port_number)

    def _adapter_mac_address(self, adapter_number):
        """
        MAC address for an adapter: the node base address plus the adapter
        number, unless the adapter has a custom MAC configured.
        """

        mac_address = int_to_macaddress(macaddress_to_int(self._mac_address) + adapter_number)
        custom_adapter = self._get_custom_adapter_settings(adapter_number)
        custom_mac_address = custom_adapter.get("mac_address")
        if custom_mac_address:
            mac_address = custom_mac_address
        return mac_address

    async def _get_namespace(self):

        result = await self.manager.query("GET", f"containers/{self._cid}/json")
        return int(result["State"]["Pid"])

    async def _connect_nio(self, adapter_number, nio, port_number=0):

        host_ifc = self._kernel_host_ifc(adapter_number, port_number)

        if isinstance(nio, NIOBridge):
            if host_ifc is None:
                # Only reachable for containers started before the
                # unified-veth change (or unix-socket vendor containers,
                # rejected earlier): the kernel path needs an anchor — the
                # veth host end, or the persistent TAP of an IOL runner.
                raise DockerError(
                    f"Adapter {adapter_number} port {port_number} of container '{self.name}' has no host-side "
                    "anchor interface (it was started before the unified-veth datapath); "
                    "restart the node to attach a kernel link to it"
                )
            # The mechanics (bridge create/addif, capture, markers, filters)
            # live in KernelDatapathMixin, shared with every other node type
            # whose adapters own a host-side anchor.
            await self._kernel_attach(host_ifc, nio)
            return

        # Relay NIO. On a veth-backed adapter (the unified Docker interface)
        # the uBridge bridge reads/writes the veth host end via AF_PACKET
        # (bridge add_nio_ethernet) instead of owning a TAP fd. Vendor
        # containers with unix-socket wiring have no veth: their bridge and
        # its unix NIO already exist (added by their _add_ubridge_connection
        # override), so only the UDP half is wired here.
        bridge_name = self._bridge_name(adapter_number, port_number)
        if host_ifc is not None and bridge_name not in self._bridges:
            await self._ubridge_send(f"bridge create {bridge_name}")
            self._bridges.add(bridge_name)
            # libpcap cannot open a packet socket on an admin-down interface
            # (its netlink promiscuous-mode transaction returns ENOENT), and
            # the unified veth host end is born down (carrier off until a
            # link attaches) — bring it up for the relay attach. The carrier
            # pass in the caller refines the state afterwards (a suspended
            # NIO sets it back down).
            await self._ubridge_send(f'link set "{host_ifc}" up')
            await self._ubridge_send(f'bridge add_nio_ethernet {bridge_name} "{host_ifc}"')
        await self._ubridge_send(f"bridge add_nio_udp {bridge_name} {nio.lport} {nio.rhost} {nio.rport}")
        if nio.capturing:
            await self._ubridge_send(f'bridge start_capture {bridge_name} "{nio.pcap_output_file}"')
        await self._ubridge_send(f"bridge start {bridge_name}")
        await self._ubridge_apply_filters(bridge_name, nio.filters)
        await self._ubridge_apply_markers(bridge_name, nio)

    async def adapter_add_nio_binding(self, adapter_number, nio, port_number=0):
        """
        Adds an adapter NIO binding.

        :param adapter_number: adapter number
        :param nio: NIO instance to add to the adapter/port
        :param port_number: port number on the adapter (0 for single-port adapters)
        """

        try:
            adapter = self._ethernet_adapters[adapter_number]
        except IndexError:
            raise DockerError(f"Adapter {adapter_number} doesn't exist on Docker container '{self.name}'")

        if not adapter.port_exists(port_number):
            raise DockerError(
                f"Port {port_number} doesn't exist on adapter {adapter_number} of Docker container '{self.name}'"
            )

        # The compute-side backstop of the controller's duplicate-port guard:
        # a port carries at most one NIO, and overwriting the one a link
        # still owns orphans that link's teardown (its host state leaks).
        if adapter.get_nio(port_number) is not None:
            raise DockerError(
                f"Port {port_number} on adapter {adapter_number} of Docker container '{self.name}' already has a link"
            )

        if self.status == "started" and self.ubridge:
            await self._connect_nio(adapter_number, nio, port_number)
            await self._set_adapter_carrier(adapter_number, not nio.suspend, port_number)

        adapter.add_nio(port_number, nio)
        log.debug(f"Docker container '{self.name}' [{self._id}]: {nio} added to adapter {adapter_number}")

    async def adapter_update_nio_binding(self, adapter_number, nio, port_number=0):
        """
        Update an adapter NIO binding.

        :param adapter_number: adapter number
        :param nio: NIO instance to update the adapter
        :param port_number: port number on the adapter (0 for single-port adapters)
        """

        if self.ubridge:
            if isinstance(nio, NIOBridge):
                if self.status == "started":
                    host_ifc = self._kernel_host_ifc(adapter_number, port_number)
                    if host_ifc is not None:
                        # Incremental marker + filter reconcile on the anchor
                        # — the relay-datapath equivalent of the branch below.
                        await self._kernel_update(host_ifc, nio)
                    await self._set_adapter_carrier(adapter_number, not nio.suspend, port_number)
                return

            bridge_name = self._bridge_name(adapter_number, port_number)
            if bridge_name in self._bridges:
                await self._ubridge_apply_filters(bridge_name, nio.filters)
                await self._ubridge_apply_markers(bridge_name, nio)
                if self.status == "started":
                    await self._set_adapter_carrier(adapter_number, not nio.suspend, port_number)

    async def adapter_remove_nio_binding(self, adapter_number, port_number=0):
        """
        Removes an adapter NIO binding.

        :param adapter_number: adapter number
        :param port_number: port number on the adapter (0 for single-port adapters)

        :returns: NIO instance
        """

        try:
            adapter = self._ethernet_adapters[adapter_number]
        except IndexError:
            raise DockerError(f"Adapter {adapter_number} doesn't exist on Docker VM '{self.name}'")

        await self.stop_capture(adapter_number, port_number)
        if self.ubridge:
            nio = adapter.get_nio(port_number)
            if isinstance(nio, NIOBridge):
                await self._remove_kernel_nio(nio, adapter_number, port_number)
            else:
                bridge_name = self._bridge_name(adapter_number, port_number)
                if self.status == "started":
                    await self._set_adapter_carrier(adapter_number, False, port_number)
                await self._ubridge_send(f"bridge stop {bridge_name}")
                await self._ubridge_send(f"bridge remove_nio_udp {bridge_name} {nio.lport} {nio.rhost} {nio.rport}")

        adapter.remove_nio(port_number)

        log.debug(f"Docker VM '{self.name}' [{self.id}]: {adapter.host_ifc} removed from adapter {adapter_number}")

    def get_nio(self, adapter_number, port_number=0):
        """
        Gets an adapter NIO binding.

        :param adapter_number: adapter number
        :param port_number: port number on the adapter (0 for single-port adapters)

        :returns: NIO instance
        """

        try:
            adapter = self._ethernet_adapters[adapter_number]
        except KeyError:
            raise DockerError(f"Adapter {adapter_number} doesn't exist on Docker VM '{self.name}'")

        nio = adapter.get_nio(port_number)

        if not nio:
            raise DockerError(f"Adapter {adapter_number} port {port_number} is not connected")

        return nio

    @property
    def adapters(self):
        """
        Returns the number of Ethernet adapters for this Docker VM.

        :returns: number of adapters
        :rtype: int
        """

        return len(self._ethernet_adapters)

    @adapters.setter
    def adapters(self, adapters):
        """
        Sets the number of Ethernet adapters for this Docker container.

        :param adapters: number of adapters
        """

        if len(self._ethernet_adapters) == adapters:
            return

        self._ethernet_adapters.clear()
        for adapter_number in range(0, adapters):
            self._ethernet_adapters.append(EthernetAdapter())

        log.debug(f'Docker container "{self._name}" [{self._id}]: number of Ethernet adapters changed to {adapters}')

    async def _start_ubridge_capture(self, adapter_number, output_file, port_number=0):
        """
        Starts a packet capture in uBridge.

        :param adapter_number: adapter number
        :param output_file: PCAP destination file for the capture
        :param port_number: port number on the adapter (0 for single-port adapters)
        """

        if not self.ubridge:
            raise DockerError("Cannot start the packet capture: uBridge is not running")
        nio = self._ethernet_adapters[adapter_number].get_nio(port_number)
        if isinstance(nio, NIOBridge):
            # Kernel datapath: no relay bridge exists — capture via uBridge's
            # AF_PACKET module bound to the anchor (a veth host end for the
            # standard container, a persistent TAP for an IOL runner).
            # uBridge serves one capture per interface, any number of
            # interfaces; a failed start rolls the port's capturing flag back.
            host_ifc = self._kernel_host_ifc(adapter_number, port_number)
            try:
                await self._ubridge_send(f'capture start_kernel {host_ifc} "{output_file}"')
            except Exception:
                nio.stop_packet_capture()
                raise
            return
        # Relay datapath (even though the adapter interface is a veth, the
        # traffic flows through the uBridge bridge — key on the NIO type,
        # not on the veth presence): capture at the relay.
        bridge_name = self._bridge_name(adapter_number, port_number)
        await self._ubridge_send(f'bridge start_capture {bridge_name} "{output_file}"')

    async def _stop_ubridge_capture(self, adapter_number, port_number=0):
        """
        Stops a packet capture in uBridge.

        :param adapter_number: adapter number
        :param port_number: port number on the adapter (0 for single-port adapters)
        """

        if not self.ubridge:
            raise DockerError("Cannot stop the packet capture: uBridge is not running")
        nio = self._ethernet_adapters[adapter_number].get_nio(port_number)
        if isinstance(nio, NIOBridge):
            # Per-interface stop: only this port's capture is stopped (the
            # capturing flag above gates it, so uBridge's 208-on-idle-
            # interface can only surface on a genuine desync).
            host_ifc = self._kernel_host_ifc(adapter_number, port_number)
            await self._ubridge_send(f"capture stop_kernel {host_ifc}")
            return
        bridge_name = self._bridge_name(adapter_number, port_number)
        await self._ubridge_send(f"bridge stop_capture {bridge_name}")

    async def start_capture(self, adapter_number, output_file, port_number=0):
        """
        Starts a packet capture.

        :param adapter_number: adapter number
        :param output_file: PCAP destination file for the capture
        :param port_number: port number on the adapter (0 for single-port adapters)
        """

        nio = self.get_nio(adapter_number, port_number)
        if nio.capturing:
            raise DockerError(f"Packet capture is already activated on adapter {adapter_number}")

        nio.start_packet_capture(output_file)
        if self.status == "started" and self.ubridge:
            await self._start_ubridge_capture(adapter_number, output_file, port_number)

        log.debug(f"Docker VM '{self.name}' [{self.id}]: starting packet capture on adapter {adapter_number}")

    async def stop_capture(self, adapter_number, port_number=0):
        """
        Stops a packet capture.

        :param adapter_number: adapter number
        :param port_number: port number on the adapter (0 for single-port adapters)
        """

        nio = self.get_nio(adapter_number, port_number)
        if not nio.capturing:
            return
        nio.stop_packet_capture()
        if self.status == "started" and self.ubridge:
            await self._stop_ubridge_capture(adapter_number, port_number)

        log.debug(f"Docker VM '{self.name}' [{self.id}]: stopping packet capture on adapter {adapter_number}")

    async def _get_log(self):
        """
        Returns the log from the container

        :returns: string
        """

        result = await self.manager.query("GET", f"containers/{self._cid}/logs", params={"stderr": 1, "stdout": 1})
        return result

    @lifecycle_action
    async def delete(self):
        """
        Deletes the VM (including all its files).
        """

        await self.close()
        try:
            await super().delete()
        except ComputeError as e:
            # close() already reclaimed once; the retry covers states where
            # it could not run (e.g. Docker was down) and Docker is back now.
            if await self._reclaim_directory_ownership(self.working_dir):
                try:
                    await super().delete()
                    return
                except ComputeError:
                    pass
            raise ComputeError(
                f"Could not delete the node directory '{self.working_dir}': files left owned by "
                f"another user could not be reclaimed ({e}). Reclaim them manually with: "
                f'docker run --rm --user 0:0 -v "{self.working_dir}":/target --entrypoint /bin/sh '
                f"{self._image} -c 'chown -R {os.getuid()}:{os.getgid()} /target'"
            )
