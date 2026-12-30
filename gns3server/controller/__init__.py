#!/usr/bin/env python
#
# Copyright (C) 2016 GNS3 Technologies Inc.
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

import asyncio
import json
import os
import random
import shutil
import sys
import threading
import uuid
from typing import Optional

try:
    import importlib_resources
except ImportError:
    from importlib import resources as importlib_resources

import logging

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from watchdog.events import DirDeletedEvent, FileDeletedEvent, FileSystemEventHandler
from watchdog.observers import Observer

from ..config import Config
from ..db.models import Template as DbTemplate
from ..db.tasks import update_disk_checksums
from ..utils import md5sum, parse_version
from ..utils.asyncio import wait_run_in_executor
from ..utils.images import canonical_docker_image_name, default_images_directory, list_images
from ..version import __version__
from .appliance import Appliance as Appliance
from .appliance_manager import ApplianceManager
from .compute import Compute, ComputeError
from .controller_error import (
    ComputeConflictError,
    ControllerError,
    ControllerNotFoundError,
    ControllerTimeoutError,
)
from .node import Node
from .notification import Notification
from .project import Project, check_project_name
from .symbols import Symbols
from .topology import load_topology

log = logging.getLogger(__name__)

# Template attributes that hold disk image files (the IOU image is stored
# in the "path" attribute). Used by the image reconciliation reference
# guard: an attribute that does not exist on a template type is skipped.
_TEMPLATE_IMAGE_FIELDS = (
    "path",
    "image",
    "hda_disk_image",
    "hdb_disk_image",
    "hdc_disk_image",
    "hdd_disk_image",
    "cdrom_image",
    "cdrom2_image",
    "initrd",
    "kernel_image",
    "bios_image",
)


class _ProjectsDirectoryEventHandler(FileSystemEventHandler):
    """
    Watchdog handler for project directory changes.
    """

    def __init__(self, controller, projects_path):
        self._controller = controller
        self._projects_path = os.path.normpath(projects_path)

    def on_created(self, event):
        self._handle_event(event)

    def on_modified(self, event):
        if not event.is_directory:
            self._handle_event(event)

    def on_moved(self, event):
        self._handle_event(event)

    def on_deleted(self, event: DirDeletedEvent | FileDeletedEvent) -> None:
        self._handle_event(event)

    def _handle_event(self, event):
        if event.is_directory:
            # Only react to direct child directories of the projects path
            # to avoid noise from subdirectory changes in existing projects
            for path in (getattr(event, "src_path", ""), getattr(event, "dest_path", "")):
                if path and os.path.dirname(os.path.normpath(path)) == self._projects_path:
                    self._controller._notify_projects_directory_event()
                    return
        else:
            for path in (getattr(event, "src_path", ""), getattr(event, "dest_path", "")):
                if path and path.endswith(".gns3"):
                    self._controller._notify_projects_directory_event()
                    return


def _iter_string_values(value):
    """
    Yield every string contained in value, recursing into dicts and lists.
    """

    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _iter_string_values(child)
    elif isinstance(value, (list, tuple, set)):
        for child in value:
            yield from _iter_string_values(child)


def _image_referenced(node_properties, image_filename: str) -> bool:
    """
    Whether a node's properties reference an image by file name.

    Image references live under type-specific property keys
    (hda_disk_image, hda_disk_image_backing_file, image, initrd, path...)
    and are stored either as bare file names or as absolute paths
    depending on topology age, so every string value is matched on its
    base name instead of walking a fixed key list.
    """

    return any(os.path.basename(string) == image_filename for string in _iter_string_values(node_properties))


def _docker_image_referenced(node_properties, canonical_image: str) -> bool:
    """
    Whether a node's properties reference a Docker image, matched through
    the canonical image name spelling (a registry host, a library/ prefix
    or an explicit :latest do not change the identity).
    """

    image = node_properties.get("image")
    return bool(image) and canonical_docker_image_name(str(image)) == canonical_image


def _image_entry_key(entry: dict) -> str:
    """
    The name under which an image list entry is addressed on a compute: a
    path relative to the emulator images directory when the image lives
    there, the bare file name otherwise (an image outside the images
    directory is pushed to computes under its base name).
    """

    path = str(entry.get("path") or "")
    if not path or os.path.isabs(path):
        return os.path.basename(str(entry.get("filename") or path))
    return path


class Controller:
    """
    The controller is responsible to manage one or more computes.
    """

    def __init__(self):

        self._computes = {}
        # Docker image deletions requested while a compute was unreachable,
        # delivered when the compute connects again: compute_id -> [entry]
        self._pending_docker_image_deletions = {}
        # Image reconciliation waits on this event so it never runs against
        # a half-loaded project list (a compute reconnecting one second after
        # startup would otherwise race Controller.start()'s load_projects()).
        # The event starts open: only start() closes it for the load.
        self._projects_loaded = asyncio.Event()
        self._projects_loaded.set()
        # Database engine handed over at startup, for background tasks that
        # need to query the database (see set_db_engine)
        self._db_engine: Optional[AsyncEngine] = None
        self._projects = {}
        self._ssl_context = None
        self._notification = Notification(self)
        self.symbols = Symbols()
        self._appliance_manager = ApplianceManager()
        self._iou_license_settings = {"iourc_content": "", "license_check": False}
        self._vars_loaded = False
        self._vars_file = Config.instance().controller_vars
        self._project_auto_open_task_handle = None
        self._projects_observer = None
        self._projects_scan_handle = None
        self._projects_scan_lock = asyncio.Lock()
        self._projects_monitor_loop = None
        self._projects_monitor_thread_id = None
        self._project_aces_hook = None
        log.info(f'Loading controller vars file "{self._vars_file}"')

    async def start(self, computes=None):

        log.info("Controller is starting")
        # computes reconnect about one second after start(): image
        # reconciliation must not run against a half-loaded project list
        self._projects_loaded.clear()
        self._projects_monitor_loop = asyncio.get_running_loop()
        self._projects_monitor_thread_id = threading.get_ident()
        await self._install_base_configs()
        await self._install_custom_symbols()
        installed_disks = await self._install_builtin_disks()
        if installed_disks:
            await update_disk_checksums(installed_disks)

        server_config = Config.instance().settings.Server
        Config.instance().listen_for_config_changes(self._update_config)
        name = server_config.name
        host = server_config.host
        port = server_config.port

        # clients will use the IP they use to connect to
        # the controller if console_host is 0.0.0.0
        console_host = host
        if host == "0.0.0.0":
            host = "127.0.0.1"

        await self._load_controller_vars()

        if server_config.enable_ssl:
            self._ssl_context = self._create_ssl_context(server_config)

        protocol = server_config.protocol.value
        if self._ssl_context and protocol != "https":
            log.warning("Protocol changed to 'https' for local compute because SSL is enabled")
            protocol = "https"
        try:
            self._local_server = await self.add_compute(
                compute_id="local",
                name=name,
                protocol=protocol,
                host=host,
                console_host=console_host,
                port=port,
                user=server_config.compute_username,
                password=server_config.compute_password,
                force=True,
                connect=True,
                wait_connection=False,
                ssl_context=self._ssl_context,
            )
        except ControllerError:
            log.fatal(
                f"Cannot access to the local server, make sure something else is not running on the TCP port {port}"
            )
            sys.exit(1)

        if computes:
            for c in computes:
                try:
                    await self.add_compute(
                        compute_id=str(c.compute_id),
                        # computes flagged auto_connect connect in the
                        # background, one second after the controller started
                        connect=c.auto_connect,
                        wait_connection=False,
                        **c.dict(exclude_unset=True, exclude={"compute_id", "created_at", "updated_at"}),
                        ssl_context=self._ssl_context,
                    )
                except (ControllerError, KeyError):
                    pass  # Skip not available servers at loading

        await self.load_projects()
        self._projects_loaded.set()
        self._start_projects_monitor()

        # start to auto open projects (if configured) 5 seconds after the controller has started
        self._project_auto_open_task_handle = asyncio.get_event_loop().call_later(
            5, lambda: asyncio.create_task(self._project_auto_open())
        )

    def _create_ssl_context(self, server_config):

        import ssl

        ssl_context = ssl.SSLContext(ssl.PROTOCOL_SSLv23)
        certfile = server_config.certfile
        certkey = server_config.certkey
        try:
            ssl_context.load_cert_chain(certfile, certkey)
        except FileNotFoundError:
            log.critical("Could not find the SSL certfile or certkey")
            raise SystemExit
        except ssl.SSLError as e:
            log.critical(f"SSL error: {e}")
            raise SystemExit
        return ssl_context

    def ssl_context(self):
        """
        Returns the SSL context for the server.
        """

        return self._ssl_context

    def _update_config(self):
        """
        Call this when the server configuration file changes.
        """

        if self._local_server:
            self._local_server.user = Config.instance().settings.Server.compute_username
            self._local_server.password = Config.instance().settings.Server.compute_password

    async def stop(self):

        log.info("Controller is stopping")
        self._stop_projects_monitor()
        if self._project_auto_open_task_handle is not None and not self._project_auto_open_task_handle.cancelled():
            self._project_auto_open_task_handle.cancel()
        for project in self._projects.values():
            await project.close()
        for compute in self._computes.values():
            try:
                await compute.close()
            # We don't care if a compute is down at this step
            except (ComputeError, ControllerError, OSError):
                pass
        self.save()
        self._computes = {}
        self._projects = {}

    async def reload(self):

        log.info("Controller is reloading")
        await self._load_controller_vars()

        # remove all projects deleted from disk.
        for project in self._projects.copy().values():
            if not os.path.exists(project.path) or not os.listdir(project.path):
                log.info(f"Project '{project.name}' doesn't exist on the disk anymore, closing...")
                await project.close()
                self.remove_project(project)

        await self.load_projects()

    def save(self):
        """
        Save the controller vars on disk
        """

        controller_vars = dict()
        if self._vars_loaded:
            controller_vars = {
                "appliances_etag": self._appliance_manager.appliances_etag,
                "iou_license_check": self._iou_license_settings["license_check"],
                "version": __version__,
            }

            server_config = Config.instance().settings.Server
            iourc_path = os.path.join(server_config.secrets_dir, "iou_license")
            if self._iou_license_settings["iourc_content"]:
                os.makedirs(server_config.secrets_dir, exist_ok=True)
                try:
                    with open(iourc_path, "w+") as f:
                        f.write(self._iou_license_settings["iourc_content"])
                        log.info(f"iourc file '{iourc_path}' saved")
                except OSError as e:
                    log.error(f"Cannot write IOU license file '{iourc_path}': {e}")
            else:
                try:
                    if os.path.isfile(iourc_path):
                        os.remove(iourc_path)
                        log.info(f"iourc file '{iourc_path}' removed")
                except OSError as e:
                    log.error(f"Cannot remove IOU license file '{iourc_path}': {e}")

        try:
            os.makedirs(os.path.dirname(self._vars_file), exist_ok=True)
            with open(self._vars_file, "w+") as f:
                json.dump(controller_vars, f, indent=4, sort_keys=True)
        except OSError as e:
            log.error(f"Cannot write controller vars file '{self._vars_file}': {e}")

    async def _load_controller_vars(self):
        """
        Reload the controller vars from disk
        """

        try:
            if not os.path.exists(self._vars_file):
                self.save()  # this will create the vars file
            with open(self._vars_file) as f:
                controller_vars = json.load(f)
        except (OSError, ValueError) as e:
            log.critical(f"Cannot load controller vars file '{self._vars_file}': {e}")
            return []

        # load the IOU license settings
        server_config = Config.instance().settings.Server

        if not server_config.secrets_dir:
            server_config.secrets_dir = os.path.dirname(Config.instance().server_config)
        iourc_path = os.path.join(server_config.secrets_dir, "iou_license")

        if os.path.exists(iourc_path):
            try:
                with open(iourc_path) as f:
                    self._iou_license_settings["iourc_content"] = f.read()
                log.info(f"iourc file '{iourc_path}' loaded")
            except OSError as e:
                log.error(f"Cannot read IOU license file '{iourc_path}': {e}")

        # IOU license check is disabled by default
        self._iou_license_settings["license_check"] = controller_vars.get("iou_license_check", False)
        log.info(
            "IOU license check is {} on the controller".format(
                "enabled" if self._iou_license_settings["license_check"] else "disabled"
            )
        )

        # install the built-in appliances if needed
        if Config.instance().settings.Server.install_builtin_appliances:
            previous_version = controller_vars.get("version")
            log.info(f"Comparing controller version {__version__} with config version {previous_version}")
            builtin_appliances_path = self._appliance_manager.builtin_appliances_path()
            if not previous_version or parse_version(__version__.split("+")[0]) > parse_version(
                previous_version.split("+")[0]
            ):
                await self._appliance_manager.install_builtin_appliances()
            elif not os.listdir(builtin_appliances_path):
                await self._appliance_manager.install_builtin_appliances()
            else:
                log.info(f"Built-in appliances are installed in '{builtin_appliances_path}'")

        self._appliance_manager.appliances_etag = controller_vars.get("appliances_etag")
        self._appliance_manager.load_appliances()
        self._vars_loaded = True

    async def load_projects(self):
        """
        Preload the list of projects from disk
        """

        async with self._projects_scan_lock:
            server_config = Config.instance().settings.Server
            projects_path = os.path.expanduser(server_config.projects_path)
            os.makedirs(projects_path, exist_ok=True)
            try:
                for project_path in os.listdir(projects_path):
                    project_dir = os.path.join(projects_path, project_path)
                    if os.path.isdir(project_dir):
                        for file in os.listdir(project_dir):
                            if file.endswith(".gns3"):
                                project_file = os.path.join(project_dir, file)
                                try:
                                    await self.load_project(project_file, load=False)
                                except (ControllerError, NotImplementedError) as e:
                                    log.warning(f"Could not load project from '{project_file}': {e}")
                                except Exception as e:
                                    log.warning(f"Could not load project from '{project_file}': {e}", exc_info=True)
            except OSError as e:
                log.error(str(e))

            # Projects loaded from disk may predate the per-project owner ACEs
            # (or have been copied into the projects directory): make sure the
            # owner ACE exists before any client can access them.
            if self._project_aces_hook is not None:
                try:
                    await self._project_aces_hook()
                except Exception as e:
                    log.warning(f"Could not ensure the project owner ACEs: {e}", exc_info=True)

    def set_project_aces_hook(self, hook):
        """
        Set the async callback making sure every loaded project has its owner ACE.

        The callback is invoked after the projects are (re)loaded from disk.
        """

        self._project_aces_hook = hook

    def _start_projects_monitor(self):
        """
        Monitor the projects directory for newly added projects.
        """

        if self._projects_observer is not None:
            return

        projects_path = self.projects_directory()
        os.makedirs(projects_path, exist_ok=True)

        try:
            observer = Observer()
            observer.schedule(_ProjectsDirectoryEventHandler(self, projects_path), projects_path, recursive=True)
            observer.start()
            self._projects_observer = observer
            log.info(f"Watching projects directory '{projects_path}' for changes")
        except OSError as e:
            log.warning(f"Could not watch projects directory '{projects_path}': {e}")

    def _stop_projects_monitor(self):
        """
        Stop projects directory monitoring.
        """

        if self._projects_scan_handle is not None:
            self._projects_scan_handle.cancel()
            self._projects_scan_handle = None

        self._projects_monitor_loop = None

        observer = self._projects_observer
        if observer is None:
            return

        self._projects_observer = None
        observer.stop()
        observer.join(timeout=2)

    def _notify_projects_directory_event(self):
        """
        Callback invoked by watchdog threads when the projects directory changes.
        """

        loop = self._projects_monitor_loop
        if loop is None:
            return

        if threading.get_ident() == self._projects_monitor_thread_id:
            self._schedule_projects_scan()
            return

        try:
            loop.call_soon_threadsafe(self._schedule_projects_scan)
        except RuntimeError:
            pass  # Event loop may be closed during shutdown

    def _schedule_projects_scan(self, delay=0.5):
        """
        Debounce projects directory scans to avoid excessive rescans during copy operations.
        """

        if self._projects_scan_handle is not None:
            self._projects_scan_handle.cancel()

        loop = self._projects_monitor_loop or asyncio.get_running_loop()
        self._projects_scan_handle = loop.call_later(
            delay, lambda: asyncio.create_task(self._scan_projects_directory())
        )

    async def _scan_projects_directory(self):
        """
        Refresh loaded projects after a filesystem change.
        """

        self._projects_scan_handle = None
        if self._projects_observer is None:
            return  # Monitor was stopped, skip the scan
        try:
            await self.load_projects()
            # Remove stale projects that no longer exist on disk
            for project_id in list(self._projects):
                project = self._projects[project_id]
                if not os.path.exists(project.path):
                    log.info(f"Removing stale project '{project.name}' ('{project.path}' no longer exists)")
                    del self._projects[project.id]
        except Exception as e:
            log.warning(f"Projects directory rescan failed: {e}")

    @staticmethod
    async def install_resource_files(dst_path, resource_name, upgrade_resources=True):
        """
        Install files from resources to user's file system
        """

        installed_resources = []

        async def should_copy(src, dst, upgrade_resources):
            if not os.path.exists(dst):
                return True
            if upgrade_resources is False:
                return False
            # copy the resource if it is different
            src_md5 = await wait_run_in_executor(md5sum, src)
            dst_md5 = await wait_run_in_executor(md5sum, dst)
            return src_md5 != dst_md5

        for entry in importlib_resources.files("gns3server").joinpath(resource_name).iterdir():
            full_path = os.path.join(dst_path, entry.name)
            if entry.is_file() and await should_copy(str(entry), full_path, upgrade_resources):
                log.debug(f'Installing {resource_name} resource file "{entry.name}" to "{full_path}"')
                shutil.copy(str(entry), os.path.join(full_path))
                installed_resources.append(full_path)
            elif entry.is_dir():
                os.makedirs(full_path, exist_ok=True)
                await Controller.install_resource_files(full_path, os.path.join(resource_name, entry.name))
        return installed_resources

    async def _install_base_configs(self):
        """
        At startup we copy base configs to the user location to allow
        them to customize it
        """

        dst_path = self.configs_path()
        log.info(f"Installing base configs in '{dst_path}'")
        try:
            # do not overwrite base configs because they may have been customized by the user
            await Controller.install_resource_files(dst_path, "configs", upgrade_resources=False)
        except OSError as e:
            log.error(f"Could not install base config files to {dst_path}: {e}")

    async def _install_builtin_disks(self):
        """
        At startup we copy built-in Qemu disks to the user location to allow
        them to use with appliances
        """

        dst_path = self.disks_path()
        log.info(f"Installing built-in disks in '{dst_path}'")
        try:
            return await Controller.install_resource_files(dst_path, "disks")
        except OSError as e:
            log.error(f"Could not install disk files to {dst_path}: {e}")

    async def _install_custom_symbols(self):
        """
        At startup we copy custom symbols to the user location to allow
        them to use with appliances
        """

        dst_path = self.symbols.symbols_path()
        log.info(f"Installing custom symbols in '{dst_path}'")
        try:
            return await Controller.install_resource_files(dst_path, "custom_symbols", upgrade_resources=False)
        except OSError as e:
            log.error(f"Could not install custom symbols to {dst_path}: {e}")

    def images_path(self):
        """
        Get the image storage directory
        """

        server_config = Config.instance().settings.Server
        images_path = os.path.expanduser(server_config.images_path)
        os.makedirs(images_path, exist_ok=True)
        return images_path

    def configs_path(self):
        """
        Get the configs storage directory
        """

        server_config = Config.instance().settings.Server
        configs_path = os.path.expanduser(server_config.configs_path)
        os.makedirs(configs_path, exist_ok=True)
        return configs_path

    def disks_path(self, emulator_type="qemu"):
        """
        Get the disks storage directory
        """

        disks_path = default_images_directory(emulator_type)
        os.makedirs(disks_path, exist_ok=True)
        return disks_path

    async def add_compute(self, compute_id=None, name=None, force=False, connect=True, wait_connection=True, **kwargs):
        """
        Add a server to the dictionary of computes controlled by this controller

        :param compute_id: Compute identifier
        :param name: Compute name
        :param force: True skip security check
        :param connect: True connect to the compute immediately
        :param kwargs: See the documentation of Compute
        """

        if compute_id not in self._computes:
            # We disallow to create from the outside the local and VM server
            if (compute_id == "local" or compute_id == "vm") and not force:
                return None

            for compute in self._computes.values():
                if name and compute.name == name and not force:
                    raise ControllerError(f'Compute name "{name}" already exists')

            compute = Compute(compute_id=compute_id, controller=self, name=name, **kwargs)
            self._computes[compute.id] = compute
            if connect:
                if wait_connection:
                    await compute.connect()
                elif not hasattr(sys, "_called_from_test"):
                    # connect in the background to give time to the controller to be fully
                    # started; goes through _try_reconnect so connection errors don't die
                    # as unretrieved task exceptions. Skipped during tests: the timer would
                    # leak the connection attempt into another test's event loop.
                    asyncio.get_event_loop().call_later(1, lambda: asyncio.ensure_future(compute._try_reconnect()))
            self.notification.controller_emit("compute.created", compute.asdict())
            return compute
        else:
            if connect:
                await self._computes[compute_id].connect()
            self.notification.controller_emit("compute.updated", self._computes[compute_id].asdict())
            return self._computes[compute_id]

    async def close_compute_projects(self, compute):
        """
        Close projects running on a compute
        """

        for project in self._projects.values():
            if compute in project.computes:
                await project.close()

    def get_compute_open_projects(self, compute):
        """
        Return the opened projects using a compute.

        :returns: List of opened projects
        """

        return [
            project for project in self._projects.values() if compute in project.computes and project.status == "opened"
        ]

    def compute_has_open_project(self, compute):
        """
        Check is compute has a project opened.

        :returns: True if a project is open
        """

        return bool(self.get_compute_open_projects(compute))

    async def delete_compute(self, compute_id):
        """
        Delete a compute node. Project using this compute will be close

        :param compute_id: Compute identifier
        """

        try:
            compute = self.get_compute(compute_id)
        except ControllerNotFoundError:
            return
        await self.close_compute_projects(compute)
        await compute.close()
        del self._computes[compute_id]
        # a deleted compute can never reconnect: drop its queued deletions
        self._pending_docker_image_deletions.pop(compute_id, None)
        self.notification.controller_emit("compute.deleted", compute.asdict())

    @property
    def notification(self):
        """
        The notification system
        """

        return self._notification

    @property
    def computes(self):
        """
        :returns: The dictionary of computes managed by this controller
        """

        return self._computes

    def get_compute(self, compute_id):
        """
        Returns a compute or raise a 404 error.
        """

        if compute_id is None:
            # get all connected computes
            computes = [compute for compute in self._computes.values() if compute.connected is True]
            if len(computes) == 1:
                # return the only available compute
                return computes[0]
            else:
                # randomly pick a compute until we have proper scalability handling
                # https://github.com/GNS3/gns3-server/issues/1676
                return random.choice(computes)

        try:
            return self._computes[compute_id]
        except KeyError:
            if compute_id == "vm":
                raise ControllerNotFoundError("Cannot use a node on the GNS3 VM server with the GNS3 VM not configured")
            raise ControllerNotFoundError(
                f"Compute ID {compute_id} doesn't exist", code="compute_not_found", details={"compute_id": compute_id}
            )

    def has_compute(self, compute_id):
        """
        Return True if the compute exist in the controller
        """

        return compute_id in self._computes

    async def add_project(self, project_id=None, name=None, path=None, **kwargs):
        """
        Creates a project or returns an existing project

        :param project_id: Project ID
        :param name: Project name
        :param kwargs: See the documentation of Project
        """

        if project_id not in self._projects:
            for project in self._projects.values():
                if name and project.name == name:
                    if path and path == project.path:
                        raise ControllerError(f'Project "{name}" already exists in location "{path}"')
                    else:
                        raise ControllerError(f'Project "{name}" already exists')
            project = Project(project_id=project_id, controller=self, name=name, path=path, **kwargs)
            self._projects[project.id] = project
            return self._projects[project.id]
        return self._projects[project_id]

    def get_project(self, project_id):
        """
        Returns a project or raise a 404 error.
        """

        try:
            return self._projects[project_id]
        except KeyError:
            raise ControllerNotFoundError(
                f"Project ID {project_id} doesn't exist", code="project_not_found", details={"project_id": project_id}
            )

    async def get_loaded_project(self, project_id):
        """
        Returns a project or raise a 404 error.

        If project is not finished to load wait for it
        """

        project = self.get_project(project_id)
        await project.wait_loaded()
        return project

    def remove_project(self, project):

        if project.id in self._projects:
            del self._projects[project.id]

    async def load_project(self, path, load=True):
        """
        Load a project from a .gns3

        :param path: Path of the .gns3
        :param load: Load the topology
        """

        if not os.path.exists(path):
            raise ControllerError(f"'{path}' does not exist on the controller")

        # A .gns3 file must live in its own directory: the project path is
        # the file's parent directory. A file placed directly in the
        # projects directory would register the shared projects root as the
        # project directory, and deleting that project would wipe every
        # project on the controller.
        projects_path = os.path.realpath(self.projects_directory())
        if os.path.realpath(os.path.dirname(path)) == projects_path:
            raise ControllerError(
                f"'{path}' cannot be loaded: the .gns3 file must be in its own subdirectory of '{projects_path}'"
            )

        topo_data = load_topology(path, allow_unsupported_nodes=not load)
        topo_data.pop("topology")
        topo_data.pop("version")
        topo_data.pop("revision")
        topo_data.pop("type")
        # marker_definitions is restored by Project.open() from the topology
        # file; it must not be passed to Project.__init__.
        topo_data.pop("marker_definitions", None)

        if topo_data["project_id"] in self._projects:
            project = self._projects[topo_data["project_id"]]
        else:
            project = await self.add_project(
                path=os.path.dirname(path), status="closed", filename=os.path.basename(path), **topo_data
            )
        if load or project.auto_open:
            await project.open()
        return project

    async def _project_auto_open(self):
        """
        Auto open the project with auto open enable
        """

        for project in self._projects.values():
            if not project.auto_open:
                continue
            # one project that fails to open must not stop the loop: the
            # projects after it still need to open
            try:
                await project.open()
            except ControllerError as e:
                log.error(f"Could not auto open project '{project.name}': {e}")

    def get_free_project_name(self, base_name):
        """
        Generate a free project name base on the base name
        """

        check_project_name(base_name)
        names = [p.name for p in self._projects.values()]
        if base_name not in names:
            return base_name
        i = 1

        projects_path = self.projects_directory()

        while True:
            new_name = f"{base_name}-{i}"
            if new_name not in names and not os.path.exists(os.path.join(projects_path, new_name)):
                break
            i += 1
            if i > 1000000:
                raise ControllerError("A project name could not be allocated (node limit reached?)")
        return new_name

    def _iter_project_nodes(self):
        """
        Iterate over (project, node) for every known project, opened or closed.

        Opened projects yield controller Node objects; closed projects yield
        the raw node dicts read from their .gns3 file. A project whose
        topology cannot be read is skipped — it must not block the usage
        checks that rely on this iterator.
        """

        for project in self._projects.values():
            try:
                nodes = project.nodes.values()
            except ControllerError:
                continue
            for node in nodes:
                yield project, node

    def find_projects_using_template(self, template_id) -> list:
        """
        Return the names of the projects with at least one node created
        from this template.

        Used to forbid template deletion while any project still
        references it.
        """

        template_id = str(template_id)
        project_names = []
        for project, node in self._iter_project_nodes():
            if isinstance(node, Node):
                node_template_id = node.template_id
            else:
                node_template_id = node.get("template_id")
            if node_template_id and str(node_template_id) == template_id and project.name not in project_names:
                project_names.append(project.name)
        return project_names

    def find_projects_using_image(self, image_filename: str) -> list:
        """
        Return the names of the projects with at least one node whose
        properties reference this image file.

        Used to forbid image deletion while any project still uses it.
        """

        project_names = []
        for project, node in self._iter_project_nodes():
            if isinstance(node, Node):
                node_properties = node.properties
            else:
                node_properties = node.get("properties") or {}
            if _image_referenced(node_properties, image_filename) and project.name not in project_names:
                project_names.append(project.name)
        return project_names

    def collect_docker_image_projects(self, compute_id: str) -> dict:
        """
        Map canonical Docker image name to the set of project names with at
        least one Docker node on this compute referencing it, across all
        projects (opened or closed).

        Docker containers do not survive a closed project, so this topology
        scan is the only way to tell that a compute's image is still needed:
        deletion guards and usage reports both rely on it.
        """

        compute_id = str(compute_id)
        projects_by_image: dict = {}
        for project, node in self._iter_project_nodes():
            if isinstance(node, Node):
                node_type = node.node_type
                node_compute_id = str(node.compute.id)
                node_properties = node.properties
            else:
                node_type = node.get("node_type")
                # an empty string never matches a real compute id
                node_compute_id = str(node.get("compute_id") or "")
                node_properties = node.get("properties") or {}
            if node_type != "docker" or node_compute_id != compute_id:
                continue
            image = node_properties.get("image")
            if not image:
                continue
            canonical = canonical_docker_image_name(str(image))
            projects_by_image.setdefault(canonical, set()).add(project.name)
        return projects_by_image

    def find_projects_using_docker_image(self, compute_id: str, image: str) -> list:
        """
        Return the names of the projects with at least one Docker node on
        this compute referencing this image (opened or closed projects),
        matched through the canonical image name spelling.

        Used to forbid Docker image deletion on a compute while a project
        still uses it there.
        """

        canonical_image = canonical_docker_image_name(image)
        return sorted(self.collect_docker_image_projects(compute_id).get(canonical_image, set()))

    def collect_referenced_image_filenames(self) -> set:
        """
        Return every file name referenced by a node property across all
        projects (opened or closed).

        The set deliberately over-approximates (any property string counts):
        it protects images from pruning, so a false positive only keeps a
        file alive. Used as a single-pass skip list for image pruning.
        """

        filenames = set()
        for _project, node in self._iter_project_nodes():
            if isinstance(node, Node):
                node_properties = node.properties
            else:
                node_properties = node.get("properties") or {}
            for string in _iter_string_values(node_properties):
                filenames.add(os.path.basename(string))
        return filenames

    def set_db_engine(self, engine: AsyncEngine) -> None:
        """
        Hand the database engine to background controller tasks: the image
        reconciliation reference guard reads the templates, which live in
        the database. Wired at startup, next to the project ACEs hook.
        """

        self._db_engine = engine

    async def collect_referenced_template_image_filenames(self) -> set:
        """
        The disk image files referenced by any template, matched the same
        over-approximate way as the project guard: the basename of every
        template image attribute. A false positive only keeps a file
        alive. Used by image reconciliation alongside
        collect_referenced_image_filenames, since the compute copy of a
        template-referenced image may be the last one surviving.
        """

        if self._db_engine is None:
            # no database wired (unit tests, or a standalone controller):
            # the project guard still applies
            return set()
        async with AsyncSession(self._db_engine, expire_on_commit=False) as db_session:
            templates = (await db_session.execute(select(DbTemplate))).scalars().all()
        filenames = set()
        for template in templates:
            for field in _TEMPLATE_IMAGE_FIELDS:
                value = getattr(template, field, None)
                if value:
                    filenames.add(os.path.basename(value))
        return filenames

    async def propagate_image_deletion(self, image_type: Optional[str], path: str) -> list:
        """
        Delete the copies of a controller image from every connected remote
        compute: the controller + local image list is the authority, so a
        deleted image must disappear everywhere.

        The local compute is skipped (its files live on the controller
        filesystem and are already gone) and unconnected computes are
        skipped: they catch up at connect time through image
        reconciliation. Docker images are not concerned: they are managed
        per compute, not through the controller image list.

        Returns one result per compute reached, and emits an image.deleted
        notification so clients can refresh their image lists.
        """

        if not image_type or image_type == "docker":
            return []
        # the image catalog stores Dynamips images with the "ios" type, but
        # the compute route is /dynamips/images/{filename}
        if image_type == "ios":
            image_type = "dynamips"
        root = os.path.abspath(default_images_directory(image_type))
        image_path = os.path.abspath(path)
        try:
            in_images_root = os.path.commonpath([root, image_path]) == root
        except ValueError:  # Different drives on Windows.
            in_images_root = False
        if not in_images_root:
            # the image lives outside the images directory: the compute
            # route can only address it by basename, which may collide
            # with a different, still-live image stored under the same
            # name inside the images directory. Deleting that copy would
            # break images nobody asked to delete: leave it to
            # reconciliation instead
            log.warning(
                "Image '%s' lives outside the %s images directory: skipping the propagation of its deletion",
                path,
                image_type,
            )
            return []
        destination = os.path.relpath(image_path, root)
        results = []
        for compute in list(self._computes.values()):
            if str(compute.id) == "local" or not compute.connected:
                continue
            try:
                await compute.http_query("DELETE", f"/{image_type}/images/{destination}")
                status, error = "deleted", None
            except ControllerNotFoundError:
                status, error = "missing", None
            except (ControllerError, HTTPException) as e:
                status, error = "failed", str(e)
            result = {"compute_id": str(compute.id), "image": destination, "status": status}
            if error is not None:
                result["error"] = error
            results.append(result)
            if status == "deleted":
                log.info(f"Image '{destination}' ({image_type}) has been deleted on compute '{compute.id}'")
            elif status == "failed":
                log.warning(f"Could not delete image '{destination}' on compute '{compute.id}': {error}")
            else:
                log.debug(f"Image '{destination}' was already absent from compute '{compute.id}'")
        if results:
            self.notification.controller_emit(
                "image.deleted",
                {"image": os.path.basename(path), "image_type": image_type, "computes": results},
            )
        return results

    def queue_docker_image_deletion(self, compute_id: str, image: str, force: bool) -> None:
        """
        Remember a Docker image deletion requested while the compute was
        unreachable, to deliver it when the compute connects again.

        Delivery does not re-run the template and project guards: a Docker
        image is a re-pullable artifact, so a deleted-but-referenced image
        is synced back by the next node start anyway.
        """

        pending = self._pending_docker_image_deletions.setdefault(str(compute_id), [])
        if not any(entry["image"] == image for entry in pending):
            pending.append({"image": image, "force": bool(force)})

    async def deliver_pending_docker_image_deletions(self, compute) -> None:
        """
        Deliver the Docker image deletions queued for a compute while it
        was unreachable. A delivery that fails keeps its entry queued for
        the next connection; an image already gone on the compute is
        simply dropped.
        """

        pending = self._pending_docker_image_deletions.pop(str(compute.id), None) or []
        for entry in pending:
            image = entry["image"]
            force = entry["force"]
            try:
                await compute.http_query("DELETE", f"/docker/images/{image}", params={"force": str(force).lower()})
            except ControllerNotFoundError:
                continue  # already gone on the compute
            except (ControllerError, HTTPException) as e:
                log.warning(
                    "Could not deliver deferred Docker image deletion of '%s' to compute '%s': %s",
                    image,
                    compute.id,
                    e,
                )
                self.queue_docker_image_deletion(compute.id, image, force)
                continue
            self.notification.controller_emit(
                "docker.image.deleted",
                {
                    "compute_id": str(compute.id),
                    "image": image,
                    "referenced_by_templates": [],
                    "referenced_by_projects": [],
                    "deferred": True,
                },
            )
            log.info(f"Deferred Docker image '{image}' deletion delivered to compute '{compute.id}'")

    async def propagate_docker_image_deletion(self, origin_compute_id: str, image: str, force: bool) -> list:
        """
        Delete the same Docker image from every other compute: a Docker
        image deletion is a named action from the controller, so the
        compute copies of that image follow the origin deletion.

        The project guard runs for every target, online or not: a target
        whose projects reference the image is skipped unless force is
        set. An unreachable target gets the deletion queued for its next
        connection, and an image absent from a target is simply missing.
        The Docker daemon of each target still refuses an image used by
        one of its containers.

        The propagation is a controller-level action applying the
        fleet-wide image list: it is not re-checked against the caller's
        privileges on each target compute.

        Returns one result per target, reported in the
        docker.image.deleted notification.
        """

        results: list = []
        for compute in list(self._computes.values()):
            compute_id = str(compute.id)
            if compute_id == str(origin_compute_id):
                continue
            # the guard is controller-side knowledge and applies whether
            # the target is reachable or not: an offline target must not
            # get a deletion queued that a connected target would have
            # been refused
            using_projects = self.find_projects_using_docker_image(compute_id, image)
            if using_projects and not force:
                log.warning(
                    f"Docker image '{image}' not deleted on compute '{compute_id}': "
                    f"referenced by project(s) {', '.join(using_projects)}"
                )
                results.append(
                    {
                        "compute_id": compute_id,
                        "image": image,
                        "status": "skipped",
                        "referenced_by_projects": using_projects,
                    }
                )
                continue
            if not compute.connected:
                self.queue_docker_image_deletion(compute_id, image, force)
                log.info(f"Docker image '{image}' deletion queued for compute '{compute_id}' (compute unreachable)")
                results.append({"compute_id": compute_id, "image": image, "status": "queued"})
                continue
            status: str
            error: Optional[str]
            try:
                await compute.http_query("DELETE", f"/docker/images/{image}", params={"force": str(force).lower()})
            except ControllerNotFoundError:
                # the image was already absent from this compute
                status, error = "missing", None
            except ComputeConflictError as e:
                status, error = "failed", str(e)
            except (ControllerTimeoutError, ComputeError):
                # the target became unreachable or timed out: queue for
                # the next connection
                self.queue_docker_image_deletion(compute_id, image, force)
                log.info(f"Docker image '{image}' deletion queued for compute '{compute_id}' (compute unreachable)")
                results.append({"compute_id": compute_id, "image": image, "status": "queued"})
                continue
            except (ControllerError, HTTPException) as e:
                status, error = "failed", str(e)
            else:
                status, error = "deleted", None
            result = {"compute_id": compute_id, "image": image, "status": status}
            if error is not None:
                result["error"] = error
            results.append(result)
            if status == "deleted":
                log.info(f"Docker image '{image}' has been deleted on compute '{compute_id}'")
            elif status == "failed":
                log.warning(f"Could not delete Docker image '{image}' on compute '{compute_id}': {error}")
            else:
                log.debug(f"Docker image '{image}' was already absent from compute '{compute_id}'")
        return results

    def on_compute_connected(self, compute):
        """
        A compute connected: reconcile its images with the controller's
        authoritative list and deliver the Docker image deletions queued
        while it was offline.

        Runs as a fire-and-forget task so connect() never blocks on it;
        the task is returned for tests.
        """

        if str(compute.id) == "local":
            # the local compute shares the controller filesystem: nothing
            # to reconcile, its images are the authority itself. Docker
            # deletions queued while it was unreachable are still delivered.
            if not self._pending_docker_image_deletions.get("local"):
                return None
            return asyncio.ensure_future(self.deliver_pending_docker_image_deletions(compute))
        task = asyncio.ensure_future(self._reconcile_compute_images(compute))

        def _log_failure(done):
            if not done.cancelled() and done.exception() is not None:
                log.error("Image reconciliation failed for compute '%s': %s", compute.id, done.exception())

        task.add_done_callback(_log_failure)
        return task

    async def _reconcile_compute_images(self, compute) -> None:
        """
        Reconcile a connected compute's disk images against the controller
        + local image list, which is the authority: an image the compute
        holds but the controller does not have anymore is deleted from the
        compute — unless a project or template still references it, since
        the compute copy may be the last one surviving. Then the Docker
        image deletions queued while the compute was offline are
        delivered.
        """

        # the reference guard snapshots the projects' node properties and the
        # templates: wait until the controller finished loading its projects,
        # or an image only a not-yet-loaded project still needs could be
        # deleted as a stray
        await self._projects_loaded.wait()
        results: dict = {"deleted": [], "skipped": [], "failed": [], "types_failed": []}
        referenced_filenames = self.collect_referenced_image_filenames()
        referenced_filenames |= await self.collect_referenced_template_image_filenames()
        main_images_directory = os.path.expanduser(Config.instance().settings.Server.images_path)
        if not os.path.isdir(main_images_directory):
            # A missing controller image root would empty every whitelist
            # (an unmounted images volume, for instance): never reconcile
            # in that state. Docker image deletions queued while the
            # compute was offline are not disk images: still deliver them.
            log.warning(
                "Skipping image reconciliation for compute '%s': controller images directory '%s' is missing",
                compute.id,
                main_images_directory,
            )
            await self.deliver_pending_docker_image_deletions(compute)
            return
        for image_type in ("qemu", "iou", "dynamips"):
            try:
                local_entries = await list_images(image_type)
            except OSError as e:
                results["types_failed"].append({"image_type": image_type, "reason": str(e)})
                continue
            whitelist = {_image_entry_key(entry) for entry in local_entries}
            try:
                response = await compute.http_query("GET", f"/{image_type}/images")
                remote_entries = response.json
            except ControllerNotFoundError:
                continue  # the compute does not serve this image type
            except (ControllerError, HTTPException) as e:
                results["types_failed"].append({"image_type": image_type, "reason": str(e)})
                continue
            if remote_entries and not whitelist:
                # The controller genuinely holds no image of this type: every
                # compute copy is a stray and follows the authority. The
                # unmounted-image-root hazard is covered above by the images
                # directory existence check, and the reference guard below
                # still protects images a project or template needs. A mass
                # deletion under this condition is unusual enough to shout
                # about in the log.
                log.warning(
                    "Controller holds no %s image: reconciling compute '%s' will delete %d stray image(s) there",
                    image_type,
                    compute.id,
                    len(remote_entries),
                )
            for entry in remote_entries:
                key = _image_entry_key(entry)
                if not key or key in whitelist:
                    continue
                if os.path.basename(key) in referenced_filenames:
                    # referenced by a project or template: possibly the last
                    # surviving copy, report it instead of deleting it
                    results["skipped"].append(key)
                    continue
                try:
                    await compute.http_query("DELETE", f"/{image_type}/images/{key}")
                    results["deleted"].append(key)
                except ControllerNotFoundError:
                    pass  # already gone on the compute
                except (ControllerError, HTTPException) as e:
                    results["failed"].append({"image": key, "reason": str(e)})
        if any(results.values()):
            log.info(
                "Reconciled images of compute '%s': %d deleted, %d skipped, %d failed",
                compute.id,
                len(results["deleted"]),
                len(results["skipped"]),
                len(results["failed"]),
            )
            for key in results["deleted"]:
                log.info(f"Stray image '{key}' has been deleted from compute '{compute.id}'")
            for failure in results["failed"]:
                log.warning(
                    "Could not delete stray image '%s' from compute '%s': %s",
                    failure["image"],
                    compute.id,
                    failure["reason"],
                )
            self.notification.controller_emit("compute.images.reconciled", {"compute_id": str(compute.id), **results})
        await self.deliver_pending_docker_image_deletions(compute)

    @property
    def projects(self):
        """
        :returns: The dictionary of projects managed by the controller
        """

        return self._projects

    @property
    def appliance_manager(self):
        """
        :returns: Appliance Manager instance
        """

        return self._appliance_manager

    @property
    def iou_license(self):
        """
        :returns: The dictionary of IOU license settings
        """

        return self._iou_license_settings

    def projects_directory(self):

        server_config = Config.instance().settings.Server
        return os.path.expanduser(server_config.projects_path)

    @staticmethod
    def instance():
        """
        Singleton to return only on instance of Controller.

        :returns: instance of Controller
        """

        if not hasattr(Controller, "_instance") or Controller._instance is None:
            Controller._instance = Controller()
        return Controller._instance

    async def autoidlepc(self, compute_id, platform, image, ram):
        """
        Compute and IDLE PC value for an image

        :param compute_id: ID of the compute where the idlepc operation need to run
        :param platform: Platform type
        :param image: Image to use
        :param ram: amount of RAM to use
        """

        compute = self.get_compute(compute_id)
        for project in list(self._projects.values()):
            if project.name == "AUTOIDLEPC":
                await project.delete()
                self.remove_project(project)
        project = await self.add_project(name="AUTOIDLEPC")
        node = await project.add_node(
            compute, "AUTOIDLEPC", str(uuid.uuid4()), node_type="dynamips", platform=platform, image=image, ram=ram
        )
        res = await node.dynamips_auto_idlepc()
        await project.delete()
        self.remove_project(project)
        return res
