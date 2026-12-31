#
# Copyright (C) 2025 GNS3 Technologies Inc.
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
Vendor NOS Docker container subclass.

Provides support for vendor NOS containers (Nokia SR Linux, Arista cEOS,
Juniper cRPD, …) whose CLI is a separate TUI process not exposed on PID 1
stdio, and whose boot model requires skipping GNS3's init.sh bootstrapping.

The subclass is selected automatically when ``console_type == "docker_exec"``.
All vendor features are opt-in — without GNS3_* environment variables the
container behaves identically to DockerVM.
"""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tempfile

from gns3server.compute.docker.docker_error import DockerError, DockerHttp304Error, DockerHttp404Error
from gns3server.compute.docker.docker_vm import DockerVM
from gns3server.compute.nios.nio_bridge import NIOBridge
from gns3server.services.configurations.shared.node_lease import lifecycle_action
from gns3server.utils.asyncio import wait_for_file_creation
from gns3server.utils.asyncio.telnet_server import AsyncioTelnetServer

log = logging.getLogger(__name__)


class VendorDockerVM(DockerVM):
    """
    DockerVM subclass for vendor NOS containers.

    Opt-in features, activated by GNS3_-prefixed environment entries
    (host-side only — GNS3_ entries are never forwarded into the container):

    * ``GNS3_SKIP_INIT=1`` — do not prepend /gns3/init.sh; the container runs
      its own entrypoint (e.g. SR Linux's ``sr_linux``). Persistent volumes
      are seeded host-side and bound directly at their real in-container
      paths at create time (see ``_prepare_volumes`` / ``_mount_binds``), so
      the NOS sees its saved configuration from the very first process —
      no post-start mount pass that could race the NOS reading its config.
    * ``GNS3_INTERFACE_NAMES=mgmt0,e1-1,e1-2`` — rename injected interfaces
      (adapter order) instead of default ``eth{N}``.
    * ``GNS3_RAISE_INTERFACES=1`` — set each injected interface admin-up
      inside the container as soon as it lands in the namespace. For images
      that never raise their ports themselves and count on the deployment
      tool to do it (Juniper cJunosEvolved: its entrypoint scans for ``UP``
      flags while collecting the WAN ports it hands to the data-plane
      simulator, and gives up after a 300 s timeout when none are up).
      GNS3's carrier semantics are untouched — the guest end is raised, the
      root-namespace end stays down until a link attaches.
    * ``extra_hosts`` (node/template property) — honored on skip_init
      containers too. Docker does not generate /etc/hosts for containers
      created with ``NetworkDisabled`` (GNS3's default: it wires the
      adapters itself), so the file would be whatever the image ships — an
      empty file on buildah-built images (Juniper cJunosEvolved), leaving
      "localhost" unresolvable. When set, GNS3 writes what init.sh writes
      for standard containers plus the extra hosts entries and binds it at
      /etc/hosts.
    * ``GNS3_CONSOLE_CMD=/opt/srlinux/bin/sr_cli`` — command run inside the
      container by the ``docker_exec`` console (defaults to ``/bin/sh``).
    * ``GNS3_CONSOLE_RESIZE=0`` — ignore client-driven console resizes
      (WS terminal-size frames / telnet NAWS). Set for CLIs that page on the
      PTY window size (IOS-XR): the exec PTY must stay at the tall
      no-NAWS default for every client, including concurrent netmiko
      sessions on the shared exec.
    * ``GNS3_STOP_TIMEOUT=60`` — SIGTERM grace period in seconds when stopping
      the container (default 60; Docker SIGKILLs once it expires).
    * ``GNS3_UNIX_SOCKET_NIO=1`` — wire adapters through AF_UNIX datagram
      socket files instead of a TAP interface moved into the container's
      network namespace. For images whose network agent exposes, per adapter
      ``N``, a receive socket ``s%02d.sock`` and a send-to path ``c%02d.sock``
      (raw Ethernet frames, one datagram per frame) inside the container —
      e.g. Cisco CML's iol-runner (see IOLDockerVM). uBridge binds
      ``c{N:02d}.sock`` (its receive side) and sends to ``s{N:02d}.sock``.
      Unless the directory is already covered by a persisted volume, a
      per-node directory from the runtime directory is bind-mounted there —
      owned by the server user (such agents drop privileges and cannot write
      into a root-owned directory) and short enough for an AF_UNIX path,
      which a node directory inside the projects tree exceeds. No TAP is
      created, the container's network namespace is untouched and the
      ``mac_address`` template field is ignored (the image's agent owns the
      MAC scheme).
    * ``GNS3_UNIX_SOCKET_DIR=<dir>`` — in-container directory holding the
      socket files (default ``/tmp``).
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self._console_exec_writer = None
        # One warning per start sequence when the raise exec fails (an image
        # without the `ip` binary would otherwise spam one line per adapter).
        self._raise_interfaces_warned = False
        # Parsed eagerly so _get_container_ifname can return the right name,
        # and re-parsed on every create() so a PUT to the node's environment
        # takes effect on the next (re)create instead of the next reload.
        self._parse_vendor_environment()

    # Vendor nodes parse and honor the vendor-only GNS3_* environment knobs
    # (see _VENDOR_ONLY_ENV_KNOBS in docker_vm); standard nodes refuse them.
    _is_vendor_vm = True

    def _parse_vendor_environment(self):
        """
        (Re)parse the GNS3_* knobs from the current ``environment`` value,
        resetting to defaults first so removed entries stop applying.
        """

        self._gns3_init = True
        self._interface_names = []
        self._raise_interfaces = False
        self._console_cmd = None
        self._console_resize = True
        self._stop_timeout = 60
        self._unix_socket_nio = False
        self._unix_socket_dir = "/tmp"
        if self._environment:
            for _line in self._environment.splitlines():
                _line = _line.strip().rstrip(",")
                if _line.startswith("GNS3_SKIP_INIT="):
                    self._gns3_init = _line.split("=", 1)[1].strip().lower() not in ("1", "true", "yes")
                elif _line.startswith("GNS3_INTERFACE_NAMES="):
                    self._interface_names = [n.strip() for n in _line.split("=", 1)[1].split(",") if n.strip()]
                elif _line.startswith("GNS3_RAISE_INTERFACES="):
                    self._raise_interfaces = _line.split("=", 1)[1].strip().lower() in ("1", "true", "yes")
                elif _line.startswith("GNS3_CONSOLE_CMD="):
                    self._console_cmd = _line.split("=", 1)[1].strip()
                elif _line.startswith("GNS3_CONSOLE_RESIZE="):
                    self._console_resize = _line.split("=", 1)[1].strip().lower() not in ("0", "false", "no")
                elif _line.startswith("GNS3_UNIX_SOCKET_NIO="):
                    self._unix_socket_nio = _line.split("=", 1)[1].strip().lower() in ("1", "true", "yes")
                elif _line.startswith("GNS3_UNIX_SOCKET_DIR="):
                    socket_dir = _line.split("=", 1)[1].strip().rstrip("/") or "/"
                    if os.path.isabs(socket_dir) and ".." not in socket_dir.split("/"):
                        self._unix_socket_dir = socket_dir
                elif _line.startswith("GNS3_STOP_TIMEOUT="):
                    try:
                        timeout = int(_line.split("=", 1)[1].strip())
                        # Ceiling is derived from the call chain, not arbitrary:
                        # the controller's stop request times out at 240 s
                        # (controller/node.py) and the Docker stop query gets
                        # this value +30 s as its HTTP timeout — so anything
                        # above 210 would abort upstream first.
                        if 1 <= timeout <= 210:
                            self._stop_timeout = timeout
                    except ValueError:
                        pass

        if not self._gns3_init and self.privileged is None:
            # Privileges resolve solely from the explicit privileged field:
            # a SKIP_INIT container whose template does not declare
            # privileged=true runs unprivileged and a NOS needing
            # host-root capabilities will fail to boot. Point at the fix.
            log.warning(
                f"{self.manager.module_name}: '{self.name}' [{self._image}]: GNS3_SKIP_INIT is set but the "
                "template does not declare privileged=true: the container will run unprivileged (NET_ADMIN "
                '+ SYS_ADMIN, mount(2) blocked). Add "privileged": true to the template if the NOS needs it'
            )

    @lifecycle_action
    async def create(self):
        # The environment may have changed since __init__ (PUT on the node) —
        # re-parse the knobs so the recreated container picks them up.
        self._parse_vendor_environment()
        return await super().create()

    # ---- hook overrides ---------------------------------------------------

    def _mount_binds(self, image_info):
        """
        Override: for SKIP_INIT containers, drop GNS3's hardcoded
        /etc/network volume. It holds GNS3's own network config consumed by
        init.sh's `ifup`; init.sh never runs for SKIP_INIT containers (the
        NOS manages its own interfaces), so the mount would be dead weight.
        Removes the bind, drops the volume from self._volumes and deletes
        the host-side skeleton directory the base class just created.
        """
        binds = super()._mount_binds(image_info)
        if self._unix_socket_nio:
            socket_dir = self._unix_socket_dir.rstrip("/")
            if not any(
                v.rstrip("/") == socket_dir or socket_dir.startswith(v.rstrip("/") + "/") for v in self._volumes
            ):
                # The image's network agent drops privileges before using the
                # socket directory, so it must be writable by the server user:
                # bind a per-node directory from the runtime directory (see
                # _unix_socket_host_dir).
                binds.append(
                    {
                        "Type": "bind",
                        "Source": self._unix_socket_host_dir(),
                        "Target": socket_dir,
                        "BindOptions": {"Propagation": "rprivate"},
                    }
                )
        if self._gns3_init:
            return binds
        binds = [b for b in binds if b.get("Target") != "/etc/network"]
        self._volumes = [v for v in self._volumes if v != "/etc/network"]
        shutil.rmtree(os.path.join(self.working_dir, "etc", "network"), ignore_errors=True)
        with contextlib.suppress(OSError):
            os.rmdir(os.path.join(self.working_dir, "etc"))

        # Docker skips its managed /etc/hosts generation for containers
        # created with NetworkDisabled (GNS3's default: it wires the adapters
        # itself), so a skip_init container sees the image's own file — empty
        # on buildah-built images (Juniper cJunosEvolved): "localhost" does
        # not resolve, and the GNS3_EXTRA_HOSTS environment has no init.sh
        # left to consume it. Write what init.sh would have written and bind
        # it at /etc/hosts (writable, like the file init.sh creates).
        if self._extra_hosts:
            hosts_path = os.path.join(self.working_dir, "hosts")
            with open(hosts_path, "w", encoding="utf-8") as f:
                f.write(self._skip_init_hosts_content())
            binds.append({"Type": "bind", "Source": hosts_path, "Target": "/etc/hosts"})

        return binds

    def _skip_init_hosts_content(self):
        """
        The /etc/hosts content init.sh writes for standard containers
        (resources/init.sh ``[ -s /etc/hosts ]`` block) plus the extra hosts
        entries, for skip_init containers that declare ``extra_hosts``.
        """

        lines = [
            f"127.0.1.1\t{self._name}",
            "127.0.0.1\tlocalhost",
            "::1\tlocalhost ip6-localhost ip6-loopback",
            "fe00::0\tip6-localnet",
            "ff00::0\tip6-mcastprefix",
            "ff02::1\tip6-allnodes",
            "ff02::2\tip6-allrouters",
        ]
        extra = self._format_extra_hosts(self._extra_hosts)
        if extra:
            lines.append("# GNS3_EXTRA_HOSTS_START")
            lines.extend(extra.splitlines())
            lines.append("# GNS3_EXTRA_HOSTS_END")
        return "\n".join(lines) + "\n"

    def _prepare_init_and_interface_env(self, params):
        """
        Override: conditionally prepend init.sh, and honour
        GNS3_INTERFACE_NAMES (if set) for GNS3_MAX_ETHERNET.
        """
        if self._gns3_init:
            params["Entrypoint"].insert(0, "/gns3/init.sh")

        # Tell init.sh which last interface to wait for; honour the rename if any
        # (no-op when init is skipped, but kept consistent).
        if self._interface_names and self.adapters - 1 < len(self._interface_names):
            last_ifname = self._interface_names[self.adapters - 1]
        else:
            last_ifname = f"eth{self.adapters - 1}"
        params["Env"].append(f"GNS3_MAX_ETHERNET={last_ifname}")

    def _get_container_ifname(self, adapter_number):
        """
        Override: honour GNS3_INTERFACE_NAMES (e.g. mgmt0, e1-1) in adapter
        order; fall back to eth{N} for unlisted ports.
        """
        if self._interface_names and adapter_number < len(self._interface_names):
            return self._interface_names[adapter_number]
        return f"eth{adapter_number}"

    async def _create_veth(self, adapter_number, port_number=0):
        """
        Override: with GNS3_RAISE_INTERFACES, set the freshly injected
        interface admin-up inside the container namespace (see the knob in
        the class docstring). The root-namespace end is left alone, so the
        carrier stays off until a link attaches.
        """
        await super()._create_veth(adapter_number, port_number)
        if self._raise_interfaces:
            await self._raise_container_interface(self._get_container_ifname(adapter_number))

    async def _raise_container_interface(self, ifname):
        """
        Raise one injected interface inside the container, through the Docker
        exec API (the interface's veth end already lives in the container's
        namespace, where uBridge cannot reach it).

        Fail-soft: a missing ``ip`` binary or a transient daemon error logs a
        warning (once per start) and continues — the knob's consumers (NOS
        entrypoints that scan for UP flags) surface the consequence
        themselves, and a failed node start would hide the actual boot logs.
        """
        process = await asyncio.subprocess.create_subprocess_exec(
            "docker",
            "exec",
            "-u",
            "root",
            self._cid,
            "ip",
            "link",
            "set",
            ifname,
            "up",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(30):
                _, stderr = await process.communicate()
        except TimeoutError:
            process.kill()
            await process.wait()
            log.warning("Timed out raising interface '%s' in container '%s'", ifname, self._name)
            return
        if process.returncode != 0:
            detail = stderr.decode(errors="replace").strip() or f"exit code {process.returncode}"
            if self._raise_interfaces_warned:
                log.debug("Could not raise interface '%s' in container '%s': %s", ifname, self._name, detail)
            else:
                self._raise_interfaces_warned = True
                log.warning(
                    "Could not raise interface '%s' in container '%s': %s (does the image ship the 'ip' binary?)",
                    ifname,
                    self._name,
                    detail,
                )

    def _unix_socket_host_dir(self):
        """
        Host-side directory bind-mounted at the in-container socket directory
        when the latter is not already covered by a persisted volume: a
        per-node directory under the runtime directory, next to the uBridge
        control sockets.

        AF_UNIX paths are capped at 107 bytes (sun_path minus the NUL) — a
        node directory inside the projects tree (projects/<uuid>/
        project-files/docker/<uuid>/tmp) alone is ~120, so uBridge would
        reject the NIO with "invalid file path size". The runtime directory
        path stays short no matter where the projects live, and being owned
        by the server user, the image's privilege-dropping agent can write
        to it.
        """

        runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
        host_dir = os.path.join(runtime_dir, "gns3", "unixio", self.id)
        try:
            os.makedirs(host_dir, mode=0o700, exist_ok=True)
        except OSError as e:
            raise DockerError(f"Could not create unix-socket directory '{host_dir}' for container '{self._name}': {e}")
        return host_dir

    def _remove_unix_socket_host_dir(self):
        """Best-effort removal of the per-node unix-socket directory."""

        if self._unix_socket_nio:
            shutil.rmtree(self._unix_socket_host_dir(), ignore_errors=True)

    def _unix_socket_wiring_dir(self):
        """
        Directory referenced in the uBridge unix-NIO commands: the persisted
        volume holding the socket directory, or the per-node runtime
        directory bound there by _mount_binds.
        """

        socket_dir = self._unix_socket_dir.rstrip("/")
        for volume in self._volumes:
            if socket_dir == volume.rstrip("/") or socket_dir.startswith(volume.rstrip("/") + "/"):
                return os.path.join(self.working_dir, os.path.relpath(socket_dir, "/"))
        return self._unix_socket_host_dir()

    async def delete(self):
        # The per-node socket directory is ephemeral; the node is not.
        await super().delete()
        self._remove_unix_socket_host_dir()

    async def _add_ubridge_connection(self, nio, adapter_number, port_number=0):
        """
        Override: with GNS3_UNIX_SOCKET_NIO, bridge the adapter port through
        the image's AF_UNIX datagram socket pair (raw Ethernet frames)
        instead of a TAP interface moved into the container's network
        namespace — see ``_ensure_unix_port_bridge`` for the wiring.
        """

        if not self._unix_socket_nio:
            return await super()._add_ubridge_connection(nio, adapter_number, port_number)

        if isinstance(nio, NIOBridge):
            raise DockerError(
                f"Container '{self._name}' bridges its adapters through AF_UNIX sockets; "
                "kernel-datapath links are not supported for this container"
            )

        await self._ensure_unix_port_bridge(adapter_number, port_number)

        if nio:
            await self._connect_nio(adapter_number, nio, port_number)

    async def _ensure_unix_port_bridge(self, adapter_number, port_number):
        """
        The adapter port's uBridge bridge with its unix-socket NIO — the
        guest leg every link topology rides on. Idempotent: an already
        created bridge (this start wired it) is left alone.

        Ports are addressed flat across adapters: interface index = adapter
        number × ports-per-adapter + port number (single-port adapters
        reduce to the adapter number). Per interface N the image's network
        agent is expected to create, inside GNS3_UNIX_SOCKET_DIR:

        * ``s{N:02d}.sock`` — its receive socket; frames sent there are
          injected into guest interface N;
        * ``c{N:02d}.sock`` — the path it sends guest-egress frames to.

        uBridge binds the c-socket as its receive side and sends to the
        s-socket (both on the host side of the socket directory — see
        _unix_socket_wiring_dir). No TAP is allocated, the namespace is
        untouched and guest MAC addresses are whatever the image's agent
        uses.
        """

        try:
            adapter = self._ethernet_adapters[adapter_number]
        except IndexError:
            raise DockerError(f"Adapter {adapter_number} doesn't exist on Docker container '{self.name}'")

        interface_number = adapter_number * adapter.interfaces + port_number
        bridge_name = self._bridge_name(adapter_number, port_number)
        if bridge_name in self._bridges:
            return
        try:
            await self._ubridge_send(f"bridge create {bridge_name}")
            self._bridges.add(bridge_name)

            wiring_dir = self._unix_socket_wiring_dir()
            local_sock = os.path.join(wiring_dir, f"c{interface_number:02d}.sock")
            remote_sock = os.path.join(wiring_dir, f"s{interface_number:02d}.sock")

            # A c-socket left over from a previous ubridge run would fail its bind.
            with contextlib.suppress(OSError):
                os.unlink(local_sock)

            # The socket appears when the container's agent finishes its interface
            # setup; wait instead of silently blackholing the adapter.
            try:
                await wait_for_file_creation(remote_sock, timeout=30)
            except TimeoutError:
                raise DockerError(
                    f"Socket '{remote_sock}' for adapter {adapter_number} of container "
                    f"'{self._name}' did not appear within 30 seconds. Check that the "
                    f"container's port count covers adapter {adapter_number} and that "
                    f"its network agent creates the per-adapter socket pair in "
                    f"'{self._unix_socket_dir}'."
                )

            await self._ubridge_send(f'bridge add_nio_unix {bridge_name} "{local_sock}" "{remote_sock}"')
        except Exception:
            # A half-wired bridge would make the next start fail with
            # "bridge already exist": uBridge stops with the failed start.
            await self._stop_ubridge()
            raise
        adapter.host_ifc = local_sock  # bookkeeping / removal logging only
        log.debug(
            "Adapter %d port %d of container '%s' wired via unix sockets %s <-> %s",
            adapter_number,
            port_number,
            self._name,
            local_sock,
            remote_sock,
        )

    async def _set_adapter_carrier(self, adapter_number, connected, port_number=0):
        """
        Override: with GNS3_UNIX_SOCKET_NIO the bridges carry only unix and
        UDP NIOs — there is no TAP, and uBridge rejects the carrier command
        ("bridge has no TAP NIO"), which would fail every link create,
        update or delete on a running node. The link state is the socket
        pair itself.
        """

        if not self._unix_socket_nio:
            await super()._set_adapter_carrier(adapter_number, connected, port_number)

    async def _start_interface_monitor(self):
        """
        Override: with GNS3_UNIX_SOCKET_NIO no GNS3-managed eth interface
        exists in the container's network namespace — the busybox poll would
        idle forever (or misreport the Docker default eth0 as adapter 0
        status). Vendor images with TAP wiring keep the base monitor.
        """

        if not self._unix_socket_nio:
            await super()._start_interface_monitor()

    async def _stop_interface_monitor(self):
        """
        Override: mirror _start_interface_monitor — there is nothing to stop
        when the monitor never started under unix-socket NIO.
        """

        if not self._unix_socket_nio:
            await super()._stop_interface_monitor()

    def _cleanup_console_resources(self):
        """
        Override: close the docker-exec pty socket, if any, so the next
        restart or stop doesn't leak it.
        """
        if self._console_exec_writer:
            try:
                self._console_exec_writer.close()
            except Exception:
                pass
            self._console_exec_writer = None

    async def _terminate_container(self, graceful: bool = False):
        """
        Override: vendor NOS containers run systemd and require a graceful
        shutdown (e.g. Cisco XRd treats an abrupt SIGKILL as an unclean
        shutdown).

        With ``graceful`` (explicit user stop), send SIGTERM and wait up to
        ``GNS3_STOP_TIMEOUT`` seconds (default 60, 1-210 — the ceiling keeps
        the +30 s HTTP margin inside the controller's 240 s stop budget) for
        the services to stop; Docker SIGKILLs the container itself once the
        grace period expires, so no fallback kill is needed.

        Without ``graceful`` (delete/update/close/crash cleanup), fall back to
        the base immediate kill: those paths force-delete or recreate the
        container right after anyway, so a grace period buys nothing but
        latency.
        """
        if not graceful:
            await super()._terminate_container(graceful=False)
            return
        try:
            response = await self.manager.http_query(
                "POST",
                f"containers/{self._cid}/stop",
                params={"t": self._stop_timeout},
                timeout=self._stop_timeout + 30,
            )
            response.close()
        except DockerHttp304Error:
            pass  # already stopped

    @lifecycle_action
    async def start(self):
        await super().start()
        if self.status == "started" and not self._gns3_init:
            # Persistent volumes are seeded and bound directly at create time
            # (see _prepare_volumes / _mount_binds), so there is no post-start
            # bridge to run. Fix host-side ownership right away so the
            # controller can read project files while the node runs, and reset
            # the "fixed" flag: files written by the container during runtime
            # still need the stop-time pass.
            await self._fix_permissions()
            self._permissions_fixed = False

    async def _fix_permissions(self):
        """
        Container-side override of DockerVM._fix_permissions for vendor NOS
        containers. The persistent volumes are Docker bind mounts created
        with the container (see _mount_binds), so the in-container paths
        resolve to the host-side files for the container's whole lifetime —
        no /gns3volumes aliasing is needed.

        The busybox script runs inside the container as root (a host-side
        GNS3 process may be unprivileged and cannot chown root-owned files).

        Unlike the base implementation, a stopped/exited container is NOT
        restarted just to fix permissions (vendor NOS images are heavy to
        boot): the pass is skipped and the next start fixes ownership.
        """
        try:
            state = await self._get_container_state()
        except DockerHttp404Error:
            log.warning("Container '%s' does not exist, skipping permission fix", self._name)
            return
        if state == "stopped" or state == "exited":
            log.info(
                "Container '%s' is %s, skipping permission fix (next start will fix)",
                self._name,
                state,
            )
            return

        uid, gid = os.getuid(), os.getgid()
        for volume in self._volumes:
            target = volume
            log.debug("Docker container '%s' fix ownership on %s", self._name, target)
            try:
                # chown prefers the container's own coreutils over /gns3/bin/busybox:
                # busybox is static, and its chown dlopens NSS modules from the
                # container, which mismatch the static glibc and abort (glibc
                # "sym != NULL") on NOS images whose glibc differs from the host's
                # (e.g. Cisco XRd). It falls back to busybox on minimal images that
                # ship no chown. cp/chmod/find/stat don't use NSS, so stay busybox.
                process = await asyncio.subprocess.create_subprocess_exec(
                    "docker",
                    "exec",
                    self._cid,
                    "/gns3/bin/busybox",
                    "sh",
                    "-c",
                    "("
                    f'/gns3/bin/busybox find "{target}" -depth -print0'
                    f" | /gns3/bin/busybox xargs -0 /gns3/bin/busybox stat -c '%a:%u:%g:%n' > \"{target}/.gns3_perms\""
                    ")"
                    f' && /gns3/bin/busybox chmod -R u+rX "{target}"'
                    f' && ( command -v chown >/dev/null 2>&1 && chown {uid}:{gid} -R "{target}" || /gns3/bin/busybox chown {uid}:{gid} -R "{target}" )',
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

    async def _start_console_server(self):
        """
        Override: add the ``docker_exec`` console type alongside the
        telnet/ssh/http types supported by the base class.
        """
        if self.console_type == "docker_exec":
            await self._start_docker_exec_console()
        else:
            await super()._start_console_server()

    # ---- docker_exec console implementation --------------------------------

    async def _start_docker_exec_console(self):
        """
        Start a console that runs a command inside the container via the Docker
        exec API, bridged to a telnet server. Intended for vendor NOS containers
        (e.g. Nokia SR Linux) whose CLI is a separate TUI process not exposed on
        PID 1's stdio.

        The exec is created lazily on the first client connection (not when the
        node starts) so the command's startup terminal probe has a real xterm.js
        client to answer it (CPR / prompt_toolkit). The single exec is then
        shared (broadcast) by all clients, matching GNS3's console model.
        Command from GNS3_CONSOLE_CMD.
        """

        telnet = _LazyExecTelnetServer(
            self,
            self.manager,
            self._cid,
            self._console_cmd or "/bin/sh",
            allow_resize=self._console_resize,
        )
        try:
            self._telnet_servers.append(await telnet.start(self._manager.port_manager.console_host, self.console))
        except OSError as e:
            raise DockerError(
                f"Could not start console server on socket {self._manager.port_manager.console_host}:{self.console}: {e}"
            )
        log.debug(f"Docker container '{self.name}' started docker_exec console (lazy) on {self.console}")


class _LazyExecTelnetServer(AsyncioTelnetServer):
    """Telnet console whose docker exec (pty + command) is created lazily on
    the first client connection and recreated if the upstream dies.

    Extracted to module level (rather than a closure inside
    _start_docker_exec_console) so the reconnect/recreate logic is unit-testable.

    Lifecycle: the exec is created on the first connect. When the CLI exits
    (quit / idle timeout / crash) the exec pty closes, the broadcast task ends,
    and the *next* client connection recreates the exec — with a terminal
    attached, so the CLI's startup CPR probe is answered. No ``while true``
    wrapper: that would restart the CLI mid-session with no client to answer
    CPR, producing a blank/degraded screen on reconnect.
    """

    def __init__(self, vm, manager, cid, command, allow_resize=True):
        super().__init__(
            reader=None,
            writer=None,
            binary=True,
            echo=False,
            naws=True,
            window_size_changed_callback=self._on_naws,
        )
        self._vm = vm
        self._manager = manager
        self._cid = cid
        self._command = command
        self._allow_resize = allow_resize
        self._exec_id = None
        self._client_size = None  # size received while no exec existed yet
        self._broadcast_task = None
        self._lock = asyncio.Lock()
        self._log_name = f"docker_exec console '{vm.name}'"

    def _upstream_alive(self):
        """True if the exec pty + broadcast task are still pumping."""
        if self._exec_id is None or self._writer is None:
            return False
        if self._writer.is_closing():
            return False
        if self._broadcast_task is not None and self._broadcast_task.done():
            return False
        return True

    async def _disconnect_client(self, network_writer):
        await super()._disconnect_client(network_writer)
        # When the last client leaves, restore the tall no-NAWS default: a
        # browser client resizes the exec to its own geometry (WS terminal
        # size control frames -> NAWS), and the next non-NAWS client (netmiko,
        # bare telnet) connecting to the still-live exec would otherwise
        # inherit it and hit PTY-window paging (the IOS-XR --More-- trap).
        if self._exec_id and not await self._get_connections_snapshot():
            with contextlib.suppress(Exception):
                self._client_size = None
                await self._resize_exec(511, 10000)

    async def _resize_exec(self, columns, rows):
        if not self._exec_id:
            # No exec yet (first client still inside client_connected_hook):
            # remember the size — the hook applies it right after creation
            # instead of the tall default, so it doesn't get overwritten.
            self._client_size = (columns, rows)
            return
        try:
            await self._manager.query(
                "POST",
                f"exec/{self._exec_id}/resize",
                params={"h": str(rows), "w": str(columns)},
            )
        except DockerError:
            pass

    async def _on_naws(self, columns, rows):
        # Client-driven resize (WS terminal-size control frames, telnet NAWS).
        # Ignored for paging CLIs (GNS3_CONSOLE_RESIZE=0): with the exec shared
        # by all clients, one browser resize would break concurrent netmiko
        # sessions that rely on the tall no-paging geometry.
        if not self._allow_resize:
            return
        await self._resize_exec(columns, rows)

    async def run(self, network_reader, network_writer):
        """Catch and log any exception that kills the client session."""
        try:
            await super().run(network_reader, network_writer)
        except Exception as exc:
            log.warning(f"{self._log_name}: client session terminated: {exc}", exc_info=True)

    async def _create_exec(self):
        # create exec with a pty; run as root (vendor CLIs reject the image's
        # default unprivileged user) and export TERM=xterm.
        result = await self._manager.query(
            "POST",
            f"containers/{self._cid}/exec",
            data={
                "AttachStdin": True,
                "AttachStdout": True,
                "AttachStderr": True,
                "Tty": True,
                "User": "root",
                "Env": ["TERM=xterm"],
                "Cmd": ["sh", "-c", self._command],
            },
        )
        self._exec_id = result["Id"]
        log.info(f"{self._log_name}: exec created ({self._exec_id})")

        # start the exec via a hijacked raw HTTP request on the Docker unix
        # socket; with Tty:true the response body is a raw bidirectional pty
        # byte stream (no multiplexing).
        reader, writer = await asyncio.open_unix_connection(self._manager._server_url)
        body = json.dumps({"Detach": False, "Tty": True})
        request = (
            f"POST /v{self._manager._api_version}/exec/{self._exec_id}/start HTTP/1.1\r\n"
            "Host: docker\r\n"
            "Connection: Upgrade\r\n"
            "Upgrade: tcp\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n{body}"
        ).encode()
        writer.write(request)
        await writer.drain()
        try:
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        except (TimeoutError, asyncio.IncompleteReadError) as e:
            writer.close()
            raise DockerError(f"Docker exec start failed: {e}")
        status_line = headers.split(b"\r\n", 1)[0]
        log.info(f"{self._log_name}: hijacked start -> {status_line.decode(errors='ignore')}")
        if b" 101 " not in status_line and b" 200 " not in status_line:
            writer.close()
            raise DockerError(f"Docker exec start rejected: {status_line.decode(errors='ignore')}")

        # wire the exec stream as this server's upstream and start the broadcast
        # task. AsyncioTelnetServer.start() only starts the broadcast when a
        # reader is set at construction time, so with a lazy upstream we start
        # it manually here.
        self._reader = reader
        self._writer = writer
        self._vm._console_exec_writer = writer  # for stop() cleanup
        self._broadcast_task = asyncio.create_task(self._broadcast_from_upstream())
        log.info(f"{self._log_name}: broadcast task started, upstream wired, ready")

    async def client_connected_hook(self):
        await super().client_connected_hook()
        async with self._lock:
            # (Re)create the exec if it was never created or has died (CLI
            # exited → pty EOF → broadcast task ended). Doing this with a
            # client attached means the CLI's startup CPR probe is answered by
            # a real terminal.
            if not self._upstream_alive():
                log.info(f"{self._log_name}: client connected, (re)creating exec")
                # close the old writer unconditionally before replacing it: a
                # writer that already reports closing may still own a live
                # docker exec process (a console command that never exits —
                # a serial relay for example) whose lingering connection
                # holds resources the new exec needs; a single-client qemu
                # serial socket locks every later session out with silence.
                if self._writer is not None:
                    with contextlib.suppress(Exception):
                        self._writer.close()
                try:
                    await self._create_exec()
                except Exception as exc:
                    log.warning(f"{self._log_name}: failed to create exec: {exc}", exc_info=True)
                    raise
                try:
                    # Tall/wide default geometry before any NAWS arrives: a
                    # 24-row PTY makes CLIs that page on the PTY window size
                    # (e.g. the IOS-XR pager) park at --More-- for clients
                    # that never negotiate NAWS (netmiko, bare telnet).
                    # Width 511 matches netmiko's 'terminal width 511'.
                    # A size already pushed by this client (WS terminal-size
                    # control frames -> NAWS, racing the exec creation) wins
                    # over the default.
                    if self._client_size:
                        await self._resize_exec(*self._client_size)
                    else:
                        await self._resize_exec(511, 10000)
                except Exception:
                    pass
            else:
                log.info(f"{self._log_name}: client connected, reusing live exec")
        # ask the TUI to (re)draw for the client that just connected.
        if self._writer:
            try:
                self._writer.write(b"\x0c")  # Ctrl-L -> TUI redraws
                await self._writer.drain()
            except Exception as exc:
                log.warning(f"{self._log_name}: Ctrl-L write failed: {exc}")
        log.info(f"{self._log_name}: client_connected_hook done")
