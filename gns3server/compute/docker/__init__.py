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
Docker server module.
"""

import asyncio
import contextlib
import json
import logging
import os
import stat
import sys
import time

import aiohttp
import platformdirs

from gns3server.compute.base_manager import BaseManager
from gns3server.compute.docker.docker_error import (
    DockerError,
    DockerHttp304Error,
    DockerHttp404Error,
    DockerHttp409Error,
)
from gns3server.compute.docker.docker_images import DockerImagesMixin
from gns3server.compute.docker.docker_vm import DockerVM
from gns3server.compute.docker.iol_docker_vm import IOLDockerVM
from gns3server.compute.docker.vendor_docker_vm import VendorDockerVM
from gns3server.config import Config
from gns3server.utils import parse_version
from gns3server.utils.docker_node_type import docker_node_kind

log = logging.getLogger(__name__)


# Be careful to keep it consistent
DOCKER_MINIMUM_API_VERSION = "1.40"
DOCKER_MINIMUM_VERSION = "19.03.8"
DOCKER_PREFERRED_API_VERSION = "1.44"


class Docker(DockerImagesMixin, BaseManager):
    _NODE_CLASS = DockerVM

    def __init__(self):

        super().__init__()
        self._server_url = "/var/run/docker.sock"
        self._connected = False
        # Allow locking during ubridge operations
        self.ubridge_lock = asyncio.Lock()
        self._connector = None
        self._session = None
        self._api_version = DOCKER_MINIMUM_API_VERSION
        self._host_checked = False
        # Image name -> (controller digest, local id) for the images synced from
        # the controller. The controller pins the id its own daemon reports,
        # which is not comparable with the id this daemon reports for the same
        # content (see load_image()).
        self._image_id_translations = {}
        # Authoritative container lifecycle feed (docker events): nodes learn
        # about the death of their container from here.
        self._events_task = None
        self._last_event_time = None
        self._converge_tasks = set()
        self._EVENTS_RECONNECT_DELAY = 2.0

    def _select_node_class(self, **kwargs):
        """
        Select the node class based on console_type and GNS3_* environment
        markers. Like console_type, the environment is fixed at node creation
        time: toggling a marker via PUT takes effect after a project reload.
        """
        kind = docker_node_kind(kwargs.get("console_type"), kwargs.get("environment"))
        return {"iol": IOLDockerVM, "vendor": VendorDockerVM, "standard": DockerVM}[kind]

    async def create_node(self, name, project_id, node_id, *args, **kwargs):
        self._NODE_CLASS = self._select_node_class(**kwargs)
        return await super().create_node(name, project_id, node_id, *args, **kwargs)

    # The busybox mounted as /gns3/bin/busybox must be a static musl build:
    # a static glibc build crashes on images whose glibc is older than its
    # own (su/chown dlopen the container's NSS modules -- Ubuntu 16.04/18.04
    # bases died at PID1 on every start). The official busybox:musl image
    # provides exactly that, for every architecture.
    BUSYBOX_IMAGE = "busybox:musl"

    @staticmethod
    async def _valid_busybox(path):
        """
        The fixed-location busybox is usable: present, executable, a musl
        build (no glibc version symbols -- a static glibc build would dlopen
        the container's NSS modules and abort) and it actually runs on this
        host (catches a wrong-architecture binary).
        """

        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            return False
        with open(path, "rb") as f:
            if b"GLIBC_2." in f.read():
                return False
        proc = await asyncio.create_subprocess_exec(
            path,
            "true",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        return proc.returncode == 0

    @staticmethod
    async def _extract_busybox_from_image(dst_busybox):
        """
        Extract /bin/busybox from the official busybox:musl image into
        dst_busybox (static musl build, multi-arch -- the daemon provides
        the host architecture). The image is pulled only when not present
        locally. Raises DockerError on failure.
        """

        proc = await asyncio.create_subprocess_exec(
            "docker",
            "image",
            "inspect",
            Docker.BUSYBOX_IMAGE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        if proc.returncode != 0:
            proc = await asyncio.create_subprocess_exec(
                "docker",
                "pull",
                Docker.BUSYBOX_IMAGE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise DockerError(f"Could not pull {Docker.BUSYBOX_IMAGE}: {stderr.decode(errors='replace').strip()}")
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "create",
            Docker.BUSYBOX_IMAGE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise DockerError(
                f"Could not create the busybox extraction container: {stderr.decode(errors='replace').strip()}"
            )
        cid = stdout.decode().strip()
        tmp_path = dst_busybox + ".tmp"
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "cp",
            f"{cid}:/bin/busybox",
            tmp_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        cleanup = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            cid,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await cleanup.wait()
        if proc.returncode != 0:
            raise DockerError(
                f"Could not extract busybox from the {Docker.BUSYBOX_IMAGE} image: "
                f"{stderr.decode(errors='replace').strip()}"
            )
        # keep the file's rw bits and add execute for everyone: the busybox
        # helper runs inside containers as whatever user the image declares
        # (world-executable is the point, not an accident)
        os.chmod(tmp_path, os.stat(tmp_path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)  # noqa: S103
        os.replace(tmp_path, dst_busybox)

    @staticmethod
    async def install_busybox(dst_dir):
        """
        Install /gns3/bin/busybox: a static musl build extracted from the
        official busybox:musl image. No host fallback -- whatever the host
        provides is unvalidated and a static glibc build was the source of
        crashes on older-glibc images. A legacy binary already in place is
        kept (with a warning) when the extraction cannot run, so an offline
        upgrade never breaks a working deployment.
        """

        dst_busybox = os.path.join(dst_dir, "bin", "busybox")
        if await Docker._valid_busybox(dst_busybox):
            return
        try:
            await Docker._extract_busybox_from_image(dst_busybox)
            log.info(f"Installed busybox from the {Docker.BUSYBOX_IMAGE} image to '{dst_busybox}'")
        except DockerError as e:
            if os.path.isfile(dst_busybox):
                log.warning(
                    f"busybox at '{dst_busybox}' is not a musl build and could not be refreshed: {e}; keeping it"
                )
                return
            raise

    @staticmethod
    def resources_path():
        """
        Get the Docker resources storage directory
        """

        resources_path = Config.instance().settings.Server.resources_path
        if not resources_path:
            appname = vendor = "GNS3"
            resources_path = platformdirs.user_data_dir(appname, vendor, roaming=True)
        else:
            resources_path = os.path.expanduser(resources_path)
        docker_resources_dir = os.path.join(resources_path, "docker")
        os.makedirs(docker_resources_dir, exist_ok=True)
        return docker_resources_dir

    async def install_resources(self):
        """
        Copy the necessary resources to a writable location and install busybox
        """

        try:
            dst_path = self.resources_path()
            log.info(f"Installing Docker resources in '{dst_path}'")
            from gns3server.controller import Controller

            await Controller.instance().install_resource_files(dst_path, "compute/docker/resources")
            await self.install_busybox(dst_path)
        except OSError as e:
            raise DockerError(f"Could not install Docker resources to {dst_path}: {e}")

    async def _check_connection(self):

        if not self._connected:
            try:
                self._connected = True
                docker_info = await self.query("GET", "version")
            except (aiohttp.ClientError, FileNotFoundError):
                self._connected = False
                raise DockerError("Can't connect to Docker daemon")

            api_version = parse_version(docker_info["ApiVersion"])
            version = docker_info["Version"]

            if api_version < parse_version(DOCKER_MINIMUM_API_VERSION):
                raise DockerError(
                    f"Docker version is {version}. GNS3 requires a minimum version of {DOCKER_MINIMUM_VERSION}"
                )

            preferred_api_version = parse_version(DOCKER_PREFERRED_API_VERSION)
            if api_version >= preferred_api_version:
                self._api_version = DOCKER_PREFERRED_API_VERSION
            else:
                # use the Min API version supported by the daemon
                self._api_version = docker_info["MinAPIVersion"]
                log.warning(f"Using Docker client with the minimum API version {self._api_version}")

            log.info(f"Connected to Docker daemon version {version} using API version {self._api_version}")
            self._check_host_readiness()

    def _check_host_readiness(self):
        """
        Best-effort, read-only check of kernel settings that heavy NOS containers
        (e.g. Cisco XRd) need. The server runs unprivileged (only the setuid
        ubridge helper gets root), so we cannot raise these limits ourselves --
        we only warn, with the exact commands to fix, when they are too low or
        when FUSE support is missing. Runs at most once per process.
        """

        if self._host_checked:
            return
        self._host_checked = True

        # Thresholds recommended for running several heavy containers (sized for
        # ~15 XRd-style nodes). Raising them is harmless; the stock Linux defaults
        # (e.g. max_user_instances=128) are far too low and break such images.
        thresholds = {
            "fs.inotify.max_user_instances": 64000,
            "fs.inotify.max_user_watches": 524288,
            "fs.file-max": 1000000,
        }
        low = []
        for key, minimum in thresholds.items():
            try:
                with open(f"/proc/sys/{key.replace('.', '/')}") as f:
                    current = int(f.read().strip())
            except (OSError, ValueError):
                # One unreadable key must not discard the warnings already
                # collected nor skip the FUSE check — skip just this key.
                continue
            if current < minimum:
                low.append((key, current, minimum))

        fuse_supported = False
        try:
            with open("/proc/filesystems") as f:
                filesystems = {parts[-1] for parts in (line.split() for line in f) if parts}
            fuse_supported = "fuse" in filesystems or "fuseblk" in filesystems
        except OSError:
            pass

        if low:
            details = ", ".join(f"{k}={c} (need >={m})" for k, c, m in low)
            raise_cmd = " ".join(f"{k}={m}" for k, _, m in low)
            log.warning(
                f"Low kernel limits for heavy Docker containers ({details}). "
                f"Some NOS images (e.g. Cisco XRd) may fail to start. Raise once: "
                f"'sudo sysctl -w {raise_cmd}' and persist it under /etc/sysctl.d/."
            )
        if not fuse_supported:
            log.warning(
                "FUSE filesystem support is not available in the kernel. "
                "Containers that need it (e.g. Cisco XRd) will fail. Load it: 'sudo modprobe fuse'."
            )

    def connector(self):

        if self._connector is None or self._connector.closed:
            if not sys.platform.startswith("linux"):
                raise DockerError("Docker is supported only on Linux")
            try:
                self._connector = aiohttp.connector.UnixConnector(self._server_url, limit=None)
            except (aiohttp.ClientError, FileNotFoundError):
                raise DockerError("Can't connect to docker daemon")
        return self._connector

    async def unload(self):

        task = self._events_task
        self._events_task = None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await super().unload()
        if self._connected:
            if self._connector and not self._connector.closed:
                await self._connector.close()
        if self._session and not self._session.closed:
            await self._session.close()

    def ensure_events_monitor(self):
        """Arm the container lifecycle feed, once, for this daemon."""

        if self._events_task is None or self._events_task.done():
            self._events_task = asyncio.create_task(self._monitor_events())

    async def _monitor_events(self):
        """Consume the daemon's container events stream for the lifetime of this manager.

        This is the authoritative source for the death of a container: the
        daemon pushes a ``die`` event (carrying the exit code) when a
        container exits and a ``destroy`` event when it is removed, whatever
        the cause — a crash, an OOM kill, or an external "docker stop".

        When the connection breaks (e.g. a daemon restart) it is re-opened
        with ``since`` set to the last event seen, so the daemon replays
        everything that happened while we were blind instead of the deaths
        being lost.
        """

        log.info("Monitoring Docker container events")
        while True:
            params = {
                "filters": json.dumps({"type": ["container"], "event": ["die", "destroy"]}),
            }
            if self._last_event_time is not None:
                params["since"] = str(self._last_event_time)
            else:
                params["since"] = str(int(time.time()))
            try:
                response = await self.http_query("GET", "events", params=params, timeout=None)
            except (aiohttp.ClientError, OSError, DockerError, TimeoutError) as e:
                log.warning("Docker events stream could not be opened, retrying: %s", e)
                await asyncio.sleep(self._EVENTS_RECONNECT_DELAY)
                continue
            try:
                await self._read_events_stream(response)
            except (aiohttp.ClientError, OSError, asyncio.IncompleteReadError, ValueError) as e:
                log.warning("Docker events stream was interrupted, reconnecting: %s", e)
            finally:
                response.close()
            await asyncio.sleep(self._EVENTS_RECONNECT_DELAY)

    async def _read_events_stream(self, response):
        """Consume one connection of the events stream and dispatch each event."""

        async for raw_line in response.content:
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                log.debug("Undecodable Docker event: %r", line)
                continue
            self._last_event_time = event.get("time", self._last_event_time)
            self._dispatch_container_event(event)

    def _dispatch_container_event(self, event):
        """Hand a die/destroy event to the node owning that container, if any."""

        actor = event.get("Actor") or {}
        container_id = actor.get("ID")
        if not container_id:
            return
        for node in self._nodes.values():
            node_cid = getattr(node, "_cid", None)
            if node_cid and container_id.startswith(node_cid):
                converge_task = asyncio.create_task(node._converge_on_container_death(event))
                self._converge_tasks.add(converge_task)
                converge_task.add_done_callback(self._converge_tasks.discard)

    async def query(self, method, path, data={}, params={}):
        """
        Makes a query to the Docker daemon and decode the request

        :param method: HTTP method
        :param path: Endpoint in API
        :param data: Dictionary with the body. Will be transformed to a JSON
        :param params: Parameters added as a query arg
        """

        response = await self.http_query(method, path, data=data, params=params)
        body = await response.read()
        response.close()
        if response.headers.get("CONTENT-TYPE") == "application/json":
            body = json.loads(body.decode("utf-8", errors="ignore"))
        else:
            body = body.decode("utf-8", errors="ignore")
        log.debug("Query Docker %s %s params=%s data=%s Response: %s", method, path, params, data, body)
        return body

    async def http_query(self, method, path, data={}, params={}, timeout=300):  # noqa: ASYNC109 - operation-specific timeout is intentional
        """
        Makes a query to the docker daemon

        :param method: HTTP method
        :param path: Endpoint in API
        :param data: Dictionary with the body. Will be transformed to a JSON
        :param params: Parameters added as a query arg
        :param timeout: Total timeout in seconds, an aiohttp ClientTimeout object
            for a finer policy (e.g. an idle socket read timeout), or None for no timeout
        :returns: HTTP response
        """

        if isinstance(data, dict):
            data = json.dumps(data)
            headers = {"content-type": "application/json"}
        else:
            # not a dict (e.g. a Docker image tar stream): let aiohttp stream the raw body
            headers = {"content-type": "application/x-tar"}
        if timeout is None:
            timeout = aiohttp.ClientTimeout(total=None)

        if path == "version":
            url = "http://docker/" + path
        else:
            await self._check_connection()  # version is use by check connection
            url = "http://docker/v" + self._api_version + "/" + path
        try:
            if self._session is None or self._session.closed:
                connector = self.connector()
                self._session = aiohttp.ClientSession(connector=connector)
            response = await self._session.request(
                method,
                url,
                params=params,
                data=data,
                headers=headers,
                timeout=timeout,
            )
        except aiohttp.ClientError as e:
            raise DockerError(f"Docker has returned an error: {e}")
        except TimeoutError:
            raise DockerError("Docker timeout " + method + " " + path)
        if response.status >= 300:
            body = await response.read()
            try:
                body = json.loads(body.decode("utf-8"))["message"]
            except ValueError:
                pass
            log.debug(f"Query Docker {method} {path} params={params} data={data} Response: {body}")
            if response.status == 304:
                raise DockerHttp304Error(f"Docker has returned an error: {response.status} {body}")
            elif response.status == 404:
                raise DockerHttp404Error(f"Docker has returned an error: {response.status} {body}")
            elif response.status == 409:
                raise DockerHttp409Error(f"Docker has returned an error: {response.status} {body}")
            else:
                raise DockerError(f"Docker has returned an error: {response.status} {body}")
        return response

    async def websocket_query(self, path, params={}):
        """
        Opens a websocket connection

        :param path: Endpoint in API
        :param params: Parameters added as a query arg
        :returns: Websocket
        """

        url = "http://docker/v" + self._api_version + "/" + path
        connection = await self._session.ws_connect(url, origin="http://docker", autoping=True)
        return connection
