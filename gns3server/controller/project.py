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
import copy
import functools
import json
import logging
import os
import pathlib
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from datetime import UTC, datetime
from uuid import UUID, uuid4

import aiofiles
from fastapi import HTTPException, status

from gns3server.agent.web_wireshark.manager import WebWiresharkManager

from ..config import Config
from ..services.configurations.sets.selections import remove_node_configuration
from ..services.configurations.shared.errors import ConfigurationError
from ..services.configurations.shared.safe_io import run_file_io
from ..utils.application_id import get_next_application_id, is_iol_runner_environment
from ..utils.asyncio import aiozipstream, locking, wait_run_in_executor
from ..utils.asyncio.pool import Pool
from ..utils.hostname import template_name_to_node_name
from ..utils.packet_filter_validation import validate_bpf_syntax
from ..utils.path import check_path_allowed, get_default_project_directory
from .compute import ComputeError
from .controller_error import (
    ControllerBadRequestError,
    ControllerError,
    ControllerForbiddenError,
    ControllerNotFoundError,
)
from .drawing import Drawing
from .export_project import export_project
from .import_project import import_project, regenerate_topology_ids, update_snapshots
from .link import _UNSET
from .node import Node
from .qemu_overlay import create_overlay_disks
from .quota_usage import QUOTA_COUNTED_TYPES, reserve_create, reserve_import
from .snapshot import Snapshot
from .topology import load_topology, project_to_topology
from .udp_link import _VXLAN_ATTEMPTS, UDPLink

log = logging.getLogger(__name__)


def check_project_name(name):
    """
    The name is used as the name of the .gns3 file: a slash would write it in another directory
    """

    if "/" in name:
        raise ControllerBadRequestError(f"The project name '{name}' cannot contain '/'")


def open_required(func):
    """
    Use this decorator to raise an error if the project is not opened
    """

    def wrapper(self, *args, **kwargs):
        if self._status == "closed":
            raise ControllerForbiddenError("The project is not opened")
        return func(self, *args, **kwargs)

    return wrapper


def _is_iol_docker_kwargs(kwargs) -> bool:
    """
    Whether add_node() kwargs describe an iol-runner Docker node. The
    environment can arrive nested in a ``properties`` dict or as a top-level
    kwarg (the template path spreads it), matching the two shapes IOU
    application-id injection handles.
    """

    if "properties" in kwargs.keys():
        environment = (kwargs.get("properties") or {}).get("environment")
    else:
        environment = kwargs.get("environment")
    return is_iol_runner_environment(environment)


def frozen_guard(action):
    """
    Use this decorator to raise an error if the project is frozen: a project
    that was distributed keeps its copies' QEMU overlay disks pointing at its
    own files, so it must not be modified until every copy is gone. Opening
    the project replays its existing content and is always allowed.
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            self.check_mutable(action)
            return func(self, *args, **kwargs)

        return wrapper

    return decorator


class Project:
    """
    A project inside a controller

    :param project_id: force project identifier (None by default auto generate an UUID)
    :param path: path of the project. (None use the standard directory)
    :param status: Status of the project (opened / closed)
    """

    def __init__(
        self,
        name=None,
        project_id=None,
        path=None,
        controller=None,
        status="opened",
        filename=None,
        auto_start=False,
        auto_open=False,
        auto_close=True,
        scene_height=1000,
        scene_width=2000,
        zoom=100,
        show_layers=False,
        snap_to_grid=False,
        show_grid=False,
        grid_size=75,
        drawing_grid_size=25,
        show_interface_labels=True,
        variables=None,
        supplier=None,
        created_by=None,
        created_by_id=None,
        created_by_deleted=False,
        frozen=False,
        distribution_master_id=None,
        discarded_at=None,
        discard_reason=None,
    ):

        self._controller = controller
        assert name is not None
        if filename is None:
            check_project_name(name)
        self._name = name
        self._auto_start = auto_start
        self._auto_close = auto_close
        self._auto_open = auto_open
        self._status = status
        self._scene_height = scene_height
        self._scene_width = scene_width
        self._zoom = zoom
        self._show_layers = show_layers
        self._snap_to_grid = snap_to_grid
        self._show_grid = show_grid
        self._grid_size = grid_size
        self._drawing_grid_size = drawing_grid_size
        self._show_interface_labels = show_interface_labels
        self._variables = variables
        self._supplier = supplier
        self._created_by = created_by
        # Stable id of the owner: usernames are reused after a user is
        # deleted, so ownership must be matched by id, never by name.
        self._created_by_id = created_by_id
        # Set when the project was migrated and its owner no longer existed:
        # a user created later under the same name must not inherit it.
        self._created_by_deleted = bool(created_by_deleted)
        # a distributed (template) project is frozen: the overlay disks of its
        # copies point at its files, so it must not change until they are gone
        self._frozen = frozen
        # set on a distributed copy: the project id of the template it was
        # created from (the copy cannot be duplicated or exported)
        self._distribution_master_id = distribution_master_id
        # set when the project is discarded (moved to the discarded list):
        # no file is removed, the real delete is the only destructive step
        self._discarded_at = discarded_at
        self._discard_reason = discard_reason
        self._snapshots_config_file = "snapshots.conf"
        # set (and the config read) when the project is opened, see reset()
        self._snapshot_conf_path: str | None = None

        self._loading = False
        self._closing = False

        # Disallow overwrite of existing project
        if project_id is None and path is not None:
            if os.path.exists(path):
                raise ControllerForbiddenError(f"The path {path} already exists")
            else:
                raise ControllerForbiddenError("Providing a path to create a new project is deprecated.")

        if project_id is None:
            self._id = str(uuid4())
        else:
            try:
                UUID(project_id, version=4)
            except ValueError:
                raise ControllerError(f"{project_id} is not a valid UUID")
            self._id = project_id

        if path is None:
            path = os.path.join(get_default_project_directory(), self._id)
        self.path = path

        if filename is not None:
            self._filename = filename
        else:
            self._filename = self.name + ".gns3"

        self.reset()

        # At project creation we write an empty .gns3 with the meta
        if not os.path.exists(self._topology_file()):
            assert self._status != "closed"
            self.dump()

        self._application_id_lock = asyncio.Lock()
        # Serialise the "ensure project exists on this compute" check in
        # _create_node: without it, concurrent node creations all pass the
        # `compute not in _project_created_on_compute` check before any has
        # registered, and each fires a redundant POST /projects at the compute.
        self._create_node_lock = asyncio.Lock()
        self._preallocated_udp_ports = {}  # compute_id -> list of pre-allocated UDP ports
        log.debug(f'Project "{self.name}" [{self._id}] loaded')
        self.emit_controller_notification("project.created", self.asdict())

    def emit_notification(self, action, event):
        """
        Emit a project notification to all clients using this project.

        :param action: Action name
        :param event: Event to send
        """

        self._controller.notification.project_emit(action, event, project_id=self.id)

    def emit_controller_notification(self, action, event):
        """
        Emit a controller notification, all clients will see it.

        :param action: Action name
        :param event: Event to send
        """

        self._controller.notification.controller_emit(action, event)

    @frozen_guard("updating the project")
    async def update(self, **kwargs):
        """
        Update the project
        :param kwargs: Project properties
        """

        old_json = self.asdict()

        for prop in kwargs:
            setattr(self, prop, kwargs[prop])

        # We send notif only if object has changed
        if old_json != self.asdict():
            self.emit_controller_notification("project.updated", self.asdict())
            self.dump()

            # Only notify computes if the variables changed. None and an empty list are
            # equivalent, so clearing the last variable is sent as an explicit empty list.
            if "variables" in kwargs and (old_json.get("variables") or []) != (self.variables or []):
                for compute in list(self._project_created_on_compute):
                    await compute.put(f"/projects/{self._id}", {"variables": self.variables or []})

    def reset(self):
        """
        Called when open/close a project. Cleanup internal stuff
        """
        startup_state = getattr(self, "_startup_configuration_state", None)
        if startup_state is not None:
            for task in startup_state["tasks"].values():
                task.cancel()
            del self._startup_configuration_state
        self._allocated_node_names = set()
        self._nodes = {}
        self._links = {}
        self._marker_definitions = {}  # name → {bpf, tag, color, highlight_duration}
        self._drawings = {}
        self._snapshots = {}
        self._computes = []
        self._load_snapshot_config()
        # Create the project on demand on the compute node
        self._project_created_on_compute = set()
        self._preallocated_udp_ports = {}

    @property
    def scene_height(self):
        return self._scene_height

    @scene_height.setter
    def scene_height(self, val):
        """
        Height of the drawing area
        """
        self._scene_height = val

    @property
    def scene_width(self):
        return self._scene_width

    @scene_width.setter
    def scene_width(self, val):
        """
        Width of the drawing area
        """
        self._scene_width = val

    @property
    def zoom(self):
        """
        Zoom level in percentage
        :return: integer > 0
        """
        return self._zoom

    @zoom.setter
    def zoom(self, zoom):
        """
        Setter for zoom level in percentage
        """
        self._zoom = zoom

    @property
    def show_layers(self):
        """
        Show layers mode
        :return: bool
        """
        return self._show_layers

    @show_layers.setter
    def show_layers(self, show_layers):
        """
        Setter for show layers mode
        """
        self._show_layers = show_layers

    @property
    def snap_to_grid(self):
        """
        Snap to grid mode
        :return: bool
        """
        return self._snap_to_grid

    @snap_to_grid.setter
    def snap_to_grid(self, snap_to_grid):
        """
        Setter for snap to grid mode
        """
        self._snap_to_grid = snap_to_grid

    @property
    def show_grid(self):
        """
        Show grid mode
        :return: bool
        """
        return self._show_grid

    @show_grid.setter
    def show_grid(self, show_grid):
        """
        Setter for showing the grid mode
        """
        self._show_grid = show_grid

    @property
    def grid_size(self):
        """
        Grid size
        :return: integer
        """
        return self._grid_size

    @grid_size.setter
    def grid_size(self, grid_size):
        """
        Setter for grid size
        """
        self._grid_size = grid_size

    @property
    def drawing_grid_size(self):
        """
        Grid size
        :return: integer
        """
        return self._drawing_grid_size

    @drawing_grid_size.setter
    def drawing_grid_size(self, grid_size):
        """
        Setter for grid size
        """
        self._drawing_grid_size = grid_size

    @property
    def show_interface_labels(self):
        """
        Show interface labels mode
        :return: bool
        """
        return self._show_interface_labels

    @show_interface_labels.setter
    def show_interface_labels(self, show_interface_labels):
        """
        Setter for show interface labels
        """
        self._show_interface_labels = show_interface_labels

    @property
    def variables(self):
        """
        Variables applied to the project
        :return: list
        """
        return self._variables

    @variables.setter
    def variables(self, variables):
        """
        Setter for variables applied to the project
        """
        self._variables = variables

    @property
    def supplier(self):
        """
        Supplier of the project
        :return: dict
        """
        return self._supplier

    @supplier.setter
    def supplier(self, supplier):
        """
        Setter for supplier of the project
        """
        self._supplier = supplier

    @property
    def created_by(self):
        """
        Username of the user who created the project
        :return: str or None
        """
        return self._created_by

    @created_by.setter
    def created_by(self, created_by):
        """
        Setter for the username of the user who created the project
        """
        self._created_by = created_by

    @property
    def created_by_id(self):
        """
        Stable id of the user who created the project, or None for a
        project saved before owner ids existed.
        """
        return self._created_by_id

    @created_by_id.setter
    def created_by_id(self, created_by_id):
        self._created_by_id = created_by_id

    @property
    def created_by_deleted(self):
        """
        Whether the owner recorded on the project no longer existed when the
        project was migrated to a stable owner id.
        """
        return self._created_by_deleted

    @created_by_deleted.setter
    def created_by_deleted(self, created_by_deleted):
        self._created_by_deleted = created_by_deleted

    @property
    def frozen(self):
        """
        Whether the project is a distributed template frozen for modification.
        """
        return self._frozen

    @frozen.setter
    def frozen(self, val):
        self._frozen = val

    @property
    def distribution_master_id(self):
        """
        Project id of the template this distributed copy was created from,
        or None for a regular project.
        """
        return self._distribution_master_id

    @distribution_master_id.setter
    def distribution_master_id(self, val):
        self._distribution_master_id = val

    @property
    def discarded_at(self):
        """
        ISO 8601 UTC timestamp recorded when the project was discarded
        (moved to the discarded list), or None for a regular project.
        """
        return self._discarded_at

    @discarded_at.setter
    def discarded_at(self, val):
        self._discarded_at = val

    @property
    def discard_reason(self):
        """
        Reason recorded when the project was discarded, or None.
        """
        return self._discard_reason

    @discard_reason.setter
    def discard_reason(self, val):
        self._discard_reason = val

    @property
    def discarded(self):
        """
        Whether the project is on the discarded list.
        """
        return self._discarded_at is not None

    def check_mutable(self, action: str) -> None:
        """
        Raise when the project is a frozen template: its copies' QEMU overlay
        disks point at its files, so any modification (running a node,
        changing the topology, restoring a snapshot) would change or break
        what every recipient sees. Freezing and unfreezing go through the
        distribution endpoints, not through this check.
        """

        if self._frozen and not self._loading:
            raise ControllerForbiddenError(
                f"Project '{self._name}' is a distributed template and is frozen: {action} is not allowed "
                "until every distributed copy is deleted"
            )

    @property
    def auto_start(self):
        """
        Should project auto start when opened
        """
        return self._auto_start

    @auto_start.setter
    def auto_start(self, val):
        self._auto_start = val

    @property
    def auto_close(self):
        """
        Should project automatically closed when client
        stop listening for notification
        """
        return self._auto_close

    @auto_close.setter
    def auto_close(self, val):
        self._auto_close = val

    @property
    def auto_open(self):
        return self._auto_open

    @auto_open.setter
    def auto_open(self, val):
        self._auto_open = val

    @property
    def controller(self):
        return self._controller

    @property
    def name(self):
        return self._name

    @name.setter
    def name(self, val):
        if val != self._name:
            check_project_name(val)
        old_filename = self._filename
        self._name = val
        self._filename = val + ".gns3"

        # Rename the .gns3 file on disk when the project name changes
        if old_filename != self._filename:
            old_path = os.path.join(self._path, old_filename)
            new_path = os.path.join(self._path, self._filename)
            if os.path.exists(old_path):
                try:
                    shutil.move(old_path, new_path)
                    log.info(f"Project file renamed from '{old_filename}' to '{self._filename}'")
                except OSError as e:
                    log.warning(f"Could not rename project file from '{old_filename}' to '{self._filename}': {e}")
                    self._filename = old_filename

    @property
    def id(self):
        return self._id

    @property
    def path(self):
        return self._path

    @path.setter
    def path(self, path):
        check_path_allowed(path)

        # The projects directory itself (or one of its ancestors) must
        # never become a project directory: deleting such a "project"
        # would wipe every project on the controller.
        real_path = os.path.realpath(path)
        real_projects_path = os.path.realpath(get_default_project_directory())
        if os.path.commonpath([real_path, real_projects_path]) == real_path:
            raise ControllerForbiddenError(
                f"The project directory cannot be '{path}': it must be a subdirectory "
                f"of '{real_projects_path}', not the projects directory itself or one of its parents"
            )

        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            raise ControllerError(f"Could not create project directory: {e}")

        if '"' in path:
            raise ControllerForbiddenError(
                'You are not allowed to use " in the project directory path. Not supported by Dynamips.'
            )

        self._path = path

    @property
    def status(self):
        return self._status

    @property
    def captures_directory(self):
        """
        Location of the captures files
        """
        path = os.path.join(self._path, "project-files", "captures")
        os.makedirs(path, exist_ok=True)
        return path

    @property
    def markers_directory(self):
        """
        Location of the marker pcap files (same layout the compute side writes
        via ``markers_working_directory`` — single-server deployments share the
        project directory, which is what tag replay reads).
        """
        path = os.path.join(self._path, "project-files", "markers")
        os.makedirs(path, exist_ok=True)
        return path

    @property
    def pictures_directory(self):
        """
        Location of the images files
        """
        path = os.path.join(self._path, "project-files", "images")
        os.makedirs(path, exist_ok=True)
        return path

    @property
    def computes(self):
        """
        :return: List of computes used by the project
        """

        if self._status == "closed":
            return self._get_closed_data("computes", "compute_id").values()
        return self._project_created_on_compute

    def has_remote_compute(self):
        """
        Whether a node of the project runs on a remote compute (anything but
        the local compute). Unlike ``computes``, this works the same on an
        open project (compute objects) and on a closed one, whose nodes are
        read from the topology file.
        """

        if self._status == "closed":
            try:
                nodes = self._get_closed_data("nodes", "node_id").values()
            except ControllerNotFoundError:
                return False
            return any(node.get("compute_id", "local") != "local" for node in nodes)
        return any(compute.id != "local" for compute in self._project_created_on_compute)

    def remove_allocated_node_name(self, name):
        """
        Removes an allocated node name

        :param name: allocated node name
        """

        if name in self._allocated_node_names:
            self._allocated_node_names.remove(name)

    def update_allocated_node_name(self, base_name, strict=False):
        """
        Updates a node name or generate a new if no node
        name is available.

        :param base_name: new node base name
        :param strict: raise an error instead of renaming when the name is already taken
        """

        if base_name is None:
            return None
        base_name = re.sub(r"[ ]", "", base_name)  # remove spaces in node name
        if strict and base_name in self._allocated_node_names:
            raise ControllerError(f"Node name {base_name} is already used")
        if base_name in self._allocated_node_names:
            base_name = re.sub(r"[0-9]+$", "{0}", base_name)

        if "{0}" in base_name or "{id}" in base_name:
            # base name is a template, replace {0} or {id} by an unique identifier
            for number in range(1, 1000000):
                try:
                    name = base_name.format(number, id=number, name="Node")
                except KeyError as e:
                    raise ControllerError("{" + e.args[0] + "} is not a valid replacement string in the node name")
                except (ValueError, IndexError):
                    raise ControllerError(f"{base_name} is not a valid replacement string in the node name")
                if name not in self._allocated_node_names:
                    self._allocated_node_names.add(name)
                    return name
        else:
            if base_name not in self._allocated_node_names:
                self._allocated_node_names.add(base_name)
                return base_name
            # base name is not unique, let's find a unique name by appending a number
            for number in range(1, 1000000):
                name = base_name + str(number)
                if name not in self._allocated_node_names:
                    self._allocated_node_names.add(name)
                    return name
        raise ControllerError("A node name could not be allocated (node limit reached?)")

    def update_node_name(self, node, new_name, strict=False):

        if new_name and node.name != new_name:
            self.remove_allocated_node_name(node.name)
            return self.update_allocated_node_name(new_name, strict=strict)
        return new_name

    @open_required
    @frozen_guard("adding a node")
    async def add_node_from_template(self, template, x=0, y=0, name=None, compute_id=None):
        """
        Create a node from a template.
        """
        template["x"] = x
        template["y"] = y
        node_type = template.pop("template_type")

        if compute_id:
            compute = self.controller.get_compute(compute_id)
        else:
            compute = self.controller.get_compute(template.pop("compute_id"))
        template_name = template.pop("name")
        log.info(f'Creating node from template "{template_name}" on compute "{compute.name}" [{compute.id}]')
        default_name_format = template.pop("default_name_format", "{name}-{0}")
        if name is None:
            name = default_name_format.replace("{name}", template_name_to_node_name(template_name, node_type))
        # the appliance metadata stays template level: only the default
        # credentials are seeded on the node (where they can be overridden)
        appliance_metadata = template.pop("appliance_metadata", None) or {}
        for field in ("default_username", "default_password"):
            if appliance_metadata.get(field):
                template[field] = appliance_metadata[field]
        node_id = str(uuid.uuid4())
        node = await self.add_node(compute, name, node_id, node_type=node_type, **template)
        return node

    async def _create_node(
        self, compute, name, node_id, node_type=None, allow_missing_image=False, strict_names=False, **kwargs
    ):

        node = Node(self, compute, name, node_id=node_id, node_type=node_type, strict_names=strict_names, **kwargs)
        try:
            # Hold the lock across the check + POST + register so that concurrent
            # node creations on the same compute don't all race past the check and
            # each POST /projects (the compute-side sync handler then instantiated
            # the Project N times). Once one creation registers the compute, the
            # rest see it in the set and return immediately.
            async with self._create_node_lock:
                if compute not in self._project_created_on_compute:
                    if compute.id == "local":
                        data = {"name": self._name, "project_id": self._id, "path": self._path}
                    else:
                        data = {"name": self._name, "project_id": self._id}
                    if self._variables:
                        data["variables"] = self._variables
                    await compute.post("/projects", data=data)
                    self._project_created_on_compute.add(compute)

            await node.create(allow_missing_image=allow_missing_image)
        except BaseException:
            self.remove_allocated_node_name(node.name)
            raise
        self._nodes[node.id] = node

        return node

    @open_required
    @frozen_guard("adding a node")
    async def add_node(self, compute, name, node_id, dump=True, node_type=None, allow_missing_image=False, **kwargs):
        """
        Create a node or return an existing node

        :param dump: Dump topology to disk
        :param allow_missing_image: Keep the node on the controller in a
            degraded state instead of failing when its image is missing
        :param kwargs: See the documentation of node
        """

        if node_id in self._nodes:
            return self._nodes[node_id]

        # Opening a project replays its existing nodes through add_node:
        # they are not new creations and must not be quota-checked. Free
        # node types (Ethernet switch, hub, cloud, NAT) are not counted by
        # count_usage(), so they must not need a quota slot either.
        reservation = None
        if not self._loading and node_type in QUOTA_COUNTED_TYPES:
            reservation = reserve_create(self)
        try:
            if compute.id not in self._computes:
                self._computes.append(compute.id)

            if node_type == "iou":
                async with self._application_id_lock:
                    # IOU application IDs must be allocated serially to avoid duplicates.
                    # The lock must also cover _create_node() because get_next_application_id()
                    # checks in-memory nodes (self._nodes), which are only registered
                    # after _create_node() completes.
                    if "properties" in kwargs.keys():
                        kwargs.get("properties")["application_id"] = get_next_application_id(
                            self._controller.projects, self._computes
                        )
                    elif "application_id" not in kwargs.keys() and not kwargs.get("properties"):
                        kwargs["application_id"] = get_next_application_id(self._controller.projects, self._computes)
                    node = await self._create_node(
                        compute, name, node_id, node_type, allow_missing_image=allow_missing_image, **kwargs
                    )
            elif node_type == "docker" and _is_iol_docker_kwargs(kwargs):
                # IOL Docker nodes derive interface MACs from the application ID
                # exactly like IOU; they draw from the disjoint upper half of the
                # id space so the two node types can neither collide nor starve
                # each other.
                async with self._application_id_lock:
                    if "properties" in kwargs.keys():
                        properties = kwargs.get("properties") or {}
                        if "application_id" not in properties:
                            properties["application_id"] = get_next_application_id(
                                self._controller.projects, self._computes, iol_docker=True
                            )
                    elif "application_id" not in kwargs.keys():
                        kwargs["application_id"] = get_next_application_id(
                            self._controller.projects, self._computes, iol_docker=True
                        )
                    node = await self._create_node(
                        compute, name, node_id, node_type, allow_missing_image=allow_missing_image, **kwargs
                    )
            else:
                node = await self._create_node(
                    compute, name, node_id, node_type, allow_missing_image=allow_missing_image, **kwargs
                )
            self.emit_notification("node.created", node.asdict())
            if dump:
                self.dump()
        finally:
            if reservation is not None:
                reservation.release()
        return node

    @locking
    async def __delete_node_links(self, node):
        """
        Delete all link connected to this node.

        The operation use a lock to avoid cleaning links from
        multiple nodes at the same time.
        """
        for link in list(self._links.values()):
            if node in link.nodes:
                await self.delete_link(link.id, force_delete=True)

    @open_required
    @frozen_guard("deleting a node")
    async def delete_node(self, node_id):
        node = self.get_node(node_id)
        if node.locked:
            raise ControllerError(f"Node {node.name} cannot be deleted because it is locked")
        await self.__delete_node_links(node)
        self.remove_allocated_node_name(node.name)
        del self._nodes[node.id]
        await node.destroy()
        # Its saved startup configuration must not outlive it (a later export or copy would carry it along).
        try:
            await run_file_io(remove_node_configuration, self, node.id)
        except ConfigurationError:
            log.warning("Could not remove the startup configuration of deleted node %s", node.id, exc_info=True)
        # refresh the compute IDs list
        self._computes = [n.compute.id for n in self.nodes.values()]
        self.dump()
        self.emit_notification("node.deleted", node.asdict())

    @open_required
    def get_node(self, node_id):
        """
        Return the node or raise a 404 if the node is unknown
        """
        try:
            return self._nodes[node_id]
        except KeyError:
            raise ControllerNotFoundError(
                f"Node ID {node_id} doesn't exist", code="node_not_found", details={"node_id": node_id}
            )

    def _get_closed_data(self, section, id_key):
        """
        Get the data for a project from the .gns3 when
        the project is closed

        :param section: The section name in the .gns3
        :param id_key: The key for the element unique id
        """

        try:
            path = self._topology_file()
            with open(path) as f:
                topology = json.load(f)
        except OSError as e:
            raise ControllerError(f"Could not load topology: {e}")

        try:
            data = {}
            for elem in topology["topology"][section]:
                data[elem[id_key]] = elem
            return data
        except KeyError:
            raise ControllerNotFoundError(f"Section {section} not found in the topology")

    @property
    def nodes(self):
        """
        :returns: Dictionary of the nodes
        """
        if self._status == "closed":
            return self._get_closed_data("nodes", "node_id")
        return self._nodes

    @property
    def drawings(self):
        """
        :returns: Dictionary of the drawings
        """
        if self._status == "closed":
            return self._get_closed_data("drawings", "drawing_id")
        return self._drawings

    @open_required
    @frozen_guard("adding a drawing")
    async def add_drawing(self, drawing_id=None, dump=True, **kwargs):
        """
        Create an drawing or return an existing drawing

        :param dump: Dump the topology to disk
        :param kwargs: See the documentation of drawing
        """
        if drawing_id not in self._drawings:
            drawing = Drawing(self, drawing_id=drawing_id, **kwargs)
            self._drawings[drawing.id] = drawing
            self.emit_notification("drawing.created", drawing.asdict())
            if dump:
                self.dump()
            return drawing
        return self._drawings[drawing_id]

    @open_required
    def get_drawing(self, drawing_id):
        """
        Return the Drawing or raise a 404 if the drawing is unknown
        """
        try:
            return self._drawings[drawing_id]
        except KeyError:
            raise ControllerNotFoundError(
                f"Drawing ID {drawing_id} doesn't exist", code="drawing_not_found", details={"drawing_id": drawing_id}
            )

    @open_required
    @frozen_guard("deleting a drawing")
    async def delete_drawing(self, drawing_id):
        drawing = self.get_drawing(drawing_id)
        if drawing.locked:
            raise ControllerError(f"Drawing ID {drawing_id} cannot be deleted because it is locked")
        del self._drawings[drawing.id]
        self.dump()
        self.emit_notification("drawing.deleted", drawing.asdict())

    async def _create_link_from_topology_data(self, link_data):
        """
        Create a link from topology data (used during project loading).

        Extracted into a separate method so links can be created in parallel
        via Pool() during project.open().

        :param link_data: Link data from the topology file
        """
        link = await self.add_link(link_id=link_data["link_id"])
        if "filters" in link_data:
            try:
                await link.update_filters(link_data["filters"])
            except ControllerError as e:
                log.warning("Dropping invalid filters on link %s: %s", link_data.get("link_id"), e)
        # Restore traffic-insight markers directly into link state (mirrors how
        # filters are restored via update_filters). The capture_node_id persisted
        # last time is reused for NIO routing; no side resolution is possible here
        # because the link's nodes are added later. The marker is applied to
        # uBridge by _ubridge_apply_markers when create() runs. Invalid BPF is
        # dropped (like invalid filters).
        for name, marker in (link_data.get("markers") or {}).items():
            bpf = marker.get("bpf")
            if not bpf:
                log.warning("Dropping marker %s on link %s: missing bpf", name, link_data.get("link_id"))
                continue
            result = await asyncio.to_thread(validate_bpf_syntax, bpf)
            if not result.get("valid"):
                log.warning(
                    "Dropping marker %s on link %s: invalid BPF (%s)",
                    name,
                    link_data.get("link_id"),
                    result.get("error"),
                )
                continue
            link._markers[name] = {
                "bpf": bpf,
                "tag": marker.get("tag"),
                "enabled": marker.get("enabled", True),
                "color": marker.get("color"),
                "highlight_duration": marker.get("highlight_duration"),
                "capture_node_id": marker.get("capture_node_id"),
                "direction": marker.get("direction"),
            }
        if "link_style" in link_data:
            await link.update_link_style(link_data["link_style"])
        if "show_filters_icon" in link_data:
            await link.update_show_filters_icon(link_data["show_filters_icon"])
        for node_link in link_data.get("nodes", []):
            node = self.get_node(node_link["node_id"])
            port = node.get_port(node_link["adapter_number"], node_link["port_number"])
            if port is None:
                log.warning(
                    "Port {}/{} for {} not found".format(
                        node_link["adapter_number"], node_link["port_number"], node.name
                    )
                )
                continue
            if port.link is not None:
                log.warning(
                    "Port {}/{} is already connected to link ID {}".format(
                        node_link["adapter_number"], node_link["port_number"], port.link.id
                    )
                )
                continue
            await link.add_node(
                node,
                node_link["adapter_number"],
                node_link["port_number"],
                label=node_link.get("label"),
                dump=False,
            )
        if len(link.nodes) != 2:
            # a link should have 2 attached nodes, this can happen with corrupted projects
            await self.delete_link(link.id, force_delete=True)

    async def _prepare_link_from_topology(self, link_data):
        """
        Build a link locally from topology data WITHOUT dispatching NIOs to the
        computes.  Returns ``(link, entries)`` where ``entries`` is the list of
        ``(node, adapter_number, port_number, nio_data)`` tuples produced by
        ``UDPLink._prepare()``, or ``None`` if the link is invalid/incomplete.

        Used by the project-open bulk path so all NIOs can be sent in a single
        batch HTTP call per compute instead of one round-trip per link.
        """

        link = await self.add_link(link_id=link_data["link_id"], dump=False)
        if "filters" in link_data:
            try:
                await link.update_filters(link_data["filters"])
            except ControllerError as e:
                log.warning("Dropping invalid filters on link %s: %s", link_data.get("link_id"), e)
        for name, marker in (link_data.get("markers") or {}).items():
            bpf = marker.get("bpf")
            if not bpf:
                log.warning("Dropping marker %s on link %s: missing bpf", name, link_data.get("link_id"))
                continue
            result = await asyncio.to_thread(validate_bpf_syntax, bpf)
            if not result.get("valid"):
                log.warning(
                    "Dropping marker %s on link %s: invalid BPF (%s)",
                    name,
                    link_data.get("link_id"),
                    result.get("error"),
                )
                continue
            link._markers[name] = {
                "bpf": bpf,
                "tag": marker.get("tag"),
                "enabled": marker.get("enabled", True),
                "color": marker.get("color"),
                "highlight_duration": marker.get("highlight_duration"),
                "capture_node_id": marker.get("capture_node_id"),
                "direction": marker.get("direction"),
            }
        # Set style/icon directly: the update_* helpers unconditionally dump
        # the whole topology and emit "link.updated", neither of which is
        # appropriate mid-prepare (the link is finalised, notified and the
        # project dumped once at the end of open).
        if "link_style" in link_data:
            link._link_style = link_data["link_style"]
        if "show_filters_icon" in link_data:
            link._show_filters_icon = link_data["show_filters_icon"]
        for node_link in link_data.get("nodes", []):
            node = self.get_node(node_link["node_id"])
            port = node.get_port(node_link["adapter_number"], node_link["port_number"])
            if port is None:
                log.warning(
                    "Port {}/{} for {} not found".format(
                        node_link["adapter_number"], node_link["port_number"], node.name
                    )
                )
                continue
            if port.link is not None:
                log.warning(
                    "Port {}/{} is already connected to link ID {}".format(
                        node_link["adapter_number"], node_link["port_number"], port.link.id
                    )
                )
                continue
            # batch=True: attach the node without triggering per-link NIO HTTP
            await link.add_node(
                node,
                node_link["adapter_number"],
                node_link["port_number"],
                label=node_link.get("label"),
                dump=False,
                batch=True,
            )
        if len(link.nodes) != 2:
            # a link should have 2 attached nodes, this can happen with corrupted projects
            await self.delete_link(link.id, force_delete=True)
            return None
        if any(n["node"].missing_image for n in link._nodes):
            # One of the endpoints could not be created on its compute because
            # an image is missing. Keep the link on the controller (so the
            # topology is preserved) but defer the NIO creation until the
            # missing image is resolved.
            link._bind_members()
            link._deferred = True
            log.info(
                "Project '%s' [%s]: deferring link %s until missing image(s) are resolved",
                self._name,
                self._id,
                link.id,
            )
            return None
        # Apply project-level marker definitions onto the link's memory
        # (memory_only) before _prepare() so the inherited markers ride the
        # batch NIO dispatch — zero extra HTTP round-trips.  The final
        # apply_defs_to_new_link in finalize is removed.
        for def_name, d in self._marker_definitions.items():
            try:
                await link.inherit_marker(def_name, d, dump=False, memory_only=True)
            except ControllerError as e:
                log.warning("Marker definition '%s' could not be applied to link %s: %s", def_name, link.id, e)
        entries = await link._prepare()
        return (link, entries)

    async def _dispatch_nio_batch(self, compute, nio_entries):
        """
        POST one compute's NIO batch for this project, returning the entries
        it refused (VXLAN entries a compute could not wire — see the batch
        route; other NIO types fail the whole request).
        """

        response = await compute.post(
            f"/projects/{self._id}/nios/batch",
            data={"nios": nio_entries},
            timeout=300,
        )
        return response.json.get("failed") or []

    async def _redispatch_vxlan_links(self, links, downgrade):
        """
        Re-prepare *links* and dispatch their NIOs in a second per-compute
        batch, returning the links the computes still refused.

        With ``downgrade=False`` each link's VNI salt is bumped first — a
        fresh VNI, since the refused one was already registered on the
        host's shared dstport socket. With ``downgrade=True`` the links are
        marked degraded to the uBridge relay (whose UDP NIOs cannot fail
        this way) before re-preparing.
        """

        for link in links:
            if downgrade:
                log.warning(
                    "Project '%s' [%s]: VXLAN wiring failed for link %s — falling back to the uBridge relay datapath",
                    self._name,
                    self._id,
                    link.id,
                )
                link._vxlan_downgraded = True
            else:
                link._vxlan_salt += 1
        per_compute = {}
        by_key = {}
        for link in links:
            for node, adapter_number, port_number, nio_data in await link._prepare():
                by_key[(str(node.id), adapter_number, port_number)] = link
                per_compute.setdefault(node.compute, []).append(
                    {
                        "node_id": node.id,
                        "adapter_number": adapter_number,
                        "port_number": port_number,
                        "nio": nio_data,
                    }
                )
        if not per_compute:
            return []
        results = await asyncio.gather(
            *[self._dispatch_nio_batch(compute, entries) for compute, entries in per_compute.items()]
        )
        failed = []
        for item in (i for sub in results for i in sub):
            link = by_key.get((str(item["node_id"]), item["adapter_number"], item["port_number"]))
            if link is not None and link not in failed:
                failed.append(link)
        return failed

    async def _heal_refused_vxlan_links(self, pending):
        """
        Drive the links a compute refused at open onto a working datapath:
        fresh-VNI rounds first — the same candidate count an interactive
        link creation tries — then, for whatever still fails, the
        degradation to the uBridge relay (whose UDP NIOs cannot hit this
        refusal).
        """

        for _ in range(_VXLAN_ATTEMPTS - 1):
            if not pending:
                return
            pending = await self._redispatch_vxlan_links(pending, downgrade=False)
        if pending:
            await self._redispatch_vxlan_links(pending, downgrade=True)

    async def restore_deferred_links(self, node):
        """
        Create on the computes the NIOs of the links that were deferred while
        one of their endpoints had a missing image. Called once the node has
        been successfully created.

        :param node: node that has just been created on its compute
        """

        restored = []
        for link in list(node.links):
            if not link.deferred:
                continue
            if any(n["node"].missing_image for n in link._nodes):
                # the other endpoint is still missing an image
                continue
            try:
                await link.create()
                link._deferred = False
                restored.append(link)
            except Exception as e:
                log.exception("Could not restore deferred link %s: %s", link.id, e)
        for link in restored:
            self.emit_notification("link.updated", link.asdict())
        if restored:
            self.dump()

    @open_required
    @frozen_guard("adding a link")
    async def add_link(self, link_id=None, dump=True):
        """
        Create a link. By default the link is empty

        :param dump: Dump topology to disk
        """
        if link_id and link_id in self._links:
            return self._links[link_id]
        link = UDPLink(self, link_id=link_id)
        self._links[link.id] = link
        if dump:
            self.dump()
        return link

    async def preallocate_udp_ports_for_compute(self, compute, count):
        """
        Pre-allocate UDP ports from a compute in a single batch call.

        Used during project loading to reduce HTTP round-trips when
        creating many links.

        :param compute: Compute instance
        :param count: Number of UDP ports to pre-allocate
        """
        if count <= 0:
            return
        response = await compute.post(f"/projects/{self._id}/ports/udp/batch", data={"count": count})
        ports = response.json["udp_ports"]
        self._preallocated_udp_ports.setdefault(compute.id, [])
        self._preallocated_udp_ports[compute.id].extend(ports)

    def pop_preallocated_udp_port(self, compute_id):
        """
        Pop a pre-allocated UDP port for a compute.

        :param compute_id: Compute ID
        :returns: UDP port number or None if no pre-allocated port is available
        """
        ports = self._preallocated_udp_ports.get(compute_id, [])
        if ports:
            return ports.pop()
        return None

    @open_required
    @frozen_guard("deleting a link")
    async def delete_link(self, link_id, force_delete=False):
        link = self.get_link(link_id)
        del self._links[link.id]
        try:
            await link.delete()
        except Exception:
            if force_delete is False:
                raise
            # The compute-side teardown failed, but the controller state
            # must stay consistent: clear the port back-references that
            # Link.delete() would have cleared, or the "Port is already
            # used" guard in Link.add_node would block the port forever.
            # release_ports() is idempotent, so this is safe after a
            # partial teardown.
            link.release_ports()
        self.dump()
        self.emit_notification("link.deleted", link.asdict())

    @open_required
    def get_link(self, link_id):
        """
        Return the Link or raise a 404 if the link is unknown
        """
        try:
            return self._links[link_id]
        except KeyError:
            raise ControllerNotFoundError(
                f"Link ID {link_id} doesn't exist", code="link_not_found", details={"link_id": link_id}
            )

    @property
    def links(self):
        """
        :returns: Dictionary of the Links
        """
        if self._status == "closed":
            return self._get_closed_data("links", "link_id")
        return self._links

    @property
    def markers(self):
        """
        Project-level read-only aggregation of all markers across every link.

        Each entry is keyed ``"{link_id}/{marker_name}"`` so the flat dict is
        globally unique within the project.  The value is a clone of the link's
        per-marker dict plus ``link_id`` and ``node_id`` (the capture-side node)
        for convenience — the frontend can filter/group by link or node without
        extra round-trips.

        :returns: dict[str, dict] — keyed by "{link_id}/{marker_name}"
        """
        result = {}
        for link_id, link in self._links.items():
            for name, info in link.markers.items():
                key = f"{link_id}/{name}"
                result[key] = {
                    **info,
                    "link_id": link_id,
                    "node_id": info.get("capture_node_id"),
                }
        return result

    @frozen_guard("changing the marker definitions")
    async def pause_marker_definition(self, name):
        """
        Pause every inherited copy of a definition (``global-{name}``) on every
        link: toggle each filter off in place via ``update_marker(enabled=False)``
        — uBridge ``enable_packet_filter off``, no NIO rebuild, pcap/emitted
        preserved. The definition's ``paused`` flag is persisted, so links
        created later inherit the marker already paused.
        """

        if name not in self._marker_definitions:
            raise ControllerError(f"Marker definition '{name}' not found")
        self._marker_definitions[name]["paused"] = True
        marker_name = f"global-{name}"
        affected = [
            link
            for link in self._links.values()
            if marker_name in link.markers and link.markers[marker_name].get("inherited_from") == name
        ]
        await self._marker_apply_concurrently(
            affected,
            lambda link: link.update_marker(marker_name, enabled=False, inherited=True, dump=False),
            lambda link, e: f"Failed to pause marker {marker_name} on link {link.id}: {e}",
        )
        self.dump()
        self.emit_notification("project.updated", self.asdict())

    @frozen_guard("changing the marker definitions")
    async def resume_marker_definition(self, name):
        """Resume every inherited copy of a definition (toggle on)."""

        if name not in self._marker_definitions:
            raise ControllerError(f"Marker definition '{name}' not found")
        self._marker_definitions[name]["paused"] = False
        marker_name = f"global-{name}"
        affected = [
            link
            for link in self._links.values()
            if marker_name in link.markers and link.markers[marker_name].get("inherited_from") == name
        ]
        await self._marker_apply_concurrently(
            affected,
            lambda link: link.update_marker(marker_name, enabled=True, inherited=True, dump=False),
            lambda link, e: f"Failed to resume marker {marker_name} on link {link.id}: {e}",
        )
        self.dump()
        self.emit_notification("project.updated", self.asdict())

    @property
    def marker_definitions(self):
        """
        :returns: dict of project-level marker definitions (name → {bpf, tag, color, highlight_duration})
        """
        return self._marker_definitions

    async def _validate_marker_definition_bpf(self, name, bpf):
        """
        Validate a marker definition's BPF once, here, so the fan-out to every
        link (``_apply_def_to_all_links`` → ``inherit_marker`` → ``start_marker``)
        and the per-link sync (``update_marker_definition`` → ``update_marker``)
        can skip re-validation for the inherited copies — otherwise one
        ``tcpdump -d`` subprocess runs per link for the same expression. A
        private per-link marker still validates in ``start_marker``/``update_marker``.
        """
        result = await asyncio.to_thread(validate_bpf_syntax, bpf)
        if not result.get("valid"):
            raise ControllerError(f"Marker definition '{name}': invalid BPF — {result.get('error', 'unknown error')}")

    def _validate_marker_definition_direction(self, name, direction):
        """
        Reject tx/rx on a marker definition: a definition fans out to every link
        and auto-selects its capture node on each (``_choose_marker_side``),
        while tx/rx is relative to that node, so a fixed direction has no
        consistent meaning across links. Only 'both' (the default, = ``None``)
        is allowed — encode the direction in the BPF instead (e.g.
        ``icmp[icmptype]==8`` for echo requests), or use a per-link marker whose
        capture node is pinned.
        """
        if direction in ("tx", "rx"):
            raise ControllerError(
                f"Marker definition '{name}': direction '{direction}' is not allowed. "
                "A definition fans out to every link and auto-selects its capture node on each, "
                "but tx/rx is relative to that node, so a fixed direction has no consistent "
                "meaning across links. Keep 'both' (the default) and encode the direction in "
                "the BPF instead, e.g. 'icmp and icmp[icmptype]==8' for echo requests only. "
                "For a capture-node-relative direction on a single link, use a per-link marker."
            )

    @frozen_guard("changing the marker definitions")
    async def create_marker_definition(
        self, name, bpf, tag=None, direction=None, color=None, highlight_duration=None, data_link_type="DLT_EN10MB"
    ):
        """
        Create a project-level marker definition and fan out to every existing
        link that has a capable node.  Links without a capable node are silently
        skipped.
        """

        if name in self._marker_definitions:
            raise ControllerError(f"Marker definition '{name}' already exists in this project")

        await self._validate_marker_definition_bpf(name, bpf)
        self._validate_marker_definition_direction(name, direction)
        self._marker_definitions[name] = {
            "bpf": bpf,
            "tag": tag,
            "direction": direction,
            "color": color,
            "highlight_duration": highlight_duration,
            "data_link_type": data_link_type,
            "paused": False,
        }
        await self._apply_def_to_all_links(name)
        self.dump()
        self.emit_notification("project.updated", self.asdict())

    @frozen_guard("changing the marker definitions")
    async def update_marker_definition(
        self, name, bpf=None, tag=_UNSET, direction=_UNSET, color=None, highlight_duration=None, data_link_type=_UNSET
    ):
        """
        Update a marker definition and sync every inherited copy on every link.
        """

        if name not in self._marker_definitions:
            raise ControllerNotFoundError(f"Marker definition '{name}' not found in this project")

        # Validate everything before changing anything: a rejected update must leave the definition as it was
        if bpf is not None:
            await self._validate_marker_definition_bpf(name, bpf)
        if direction is not _UNSET:
            self._validate_marker_definition_direction(name, direction)

        d = self._marker_definitions[name]
        if bpf is not None:
            d["bpf"] = bpf
        if tag is not _UNSET:
            d["tag"] = tag
        if color is not None:
            d["color"] = color
        if highlight_duration is not None:
            d["highlight_duration"] = highlight_duration
        if direction is not _UNSET:
            d["direction"] = direction  # None = clear back to both directions
        if data_link_type is not _UNSET:
            d["data_link_type"] = data_link_type

        # Links that currently carry an inherited copy of this definition.
        affected = [
            link
            for link in self._links.values()
            if f"global-{name}" in link.markers and link.markers[f"global-{name}"].get("inherited_from") == name
        ]

        if data_link_type is not _UNSET:
            # data_link_type decides which links host an inherited copy (serial
            # links are skipped unless a WAN encapsulation is chosen), so a change
            # needs a full re-fan-out: drop every copy, then re-apply.
            for link in affected:
                try:
                    await link.stop_marker(f"global-{name}", inherited=True, dump=False, memory_only=True)
                except ControllerError as e:
                    log.warning("Failed to remove inherited marker global-%s from link %s: %s", name, link.id, e)
            await self._apply_def_to_all_links(name)
        else:
            # Sync: update every inherited copy across all links in memory, then
            # batch-push to computes (one PUT /nios/batch per compute).
            for link in affected:
                try:
                    await link.update_marker(
                        f"global-{name}",
                        bpf=d["bpf"],
                        tag=d.get("tag"),
                        direction=d.get("direction"),
                        color=d.get("color"),
                        highlight_duration=d.get("highlight_duration"),
                        inherited=True,
                        dump=False,
                        memory_only=True,
                    )
                except ControllerError as e:
                    log.warning("Failed to sync marker global-%s on link %s: %s", name, link.id, e)
            await self._batch_update_link_nios(affected)
        self.dump()
        self.emit_notification("project.updated", self.asdict())

    @frozen_guard("changing the marker definitions")
    async def delete_marker_definition(self, name):
        """
        Delete a marker definition and remove every inherited copy from every link.
        """

        if name not in self._marker_definitions:
            raise ControllerNotFoundError(f"Marker definition '{name}' not found in this project")

        del self._marker_definitions[name]

        affected = [
            link
            for link in self._links.values()
            if f"global-{name}" in link.markers and link.markers[f"global-{name}"].get("inherited_from") == name
        ]
        for link in affected:
            try:
                await link.stop_marker(f"global-{name}", inherited=True, memory_only=True)
            except ControllerError as e:
                # A missing compute or broken link shouldn't block the delete.
                log.warning("Failed to remove inherited marker global-%s from link %s: %s", name, link.id, e)
        await self._batch_update_link_nios(affected)

        self.dump()
        self.emit_notification("project.updated", self.asdict())

    async def _apply_def_to_all_links(self, def_name):
        """
        Fan out a single marker definition to every existing link in the project.
        Links that have no capable node (``_MARKER_CAPABLE_TYPES``) are silently
        skipped — the marker can only live on a uBridge bridge.

        Two-phase to avoid one HTTP round-trip per link end: (1) write the
        inherited marker into each link's memory (``memory_only`` refreshes
        ``_link_data`` without pushing), then (2) batch-update every affected
        NIO via a single ``PUT /projects/{id}/nios/batch`` per compute.
        """

        d = self._marker_definitions[def_name]
        affected = []
        for link in self._links.values():
            try:
                await link.inherit_marker(def_name, d, dump=False, memory_only=True)
                affected.append(link)
            except ControllerError as e:
                log.warning("Marker definition '%s' could not be applied to link %s: %s", def_name, link.id, e)
        await self._batch_update_link_nios(affected)

    async def _batch_update_link_nios(self, links):
        """
        Push the current ``_link_data`` (markers/filters) of *links* to their
        computes in one ``PUT /projects/{id}/nios/batch`` per compute — replacing
        one PUT /nio round-trip per link end. Started nodes re-apply uBridge;
        stopped nodes update in memory.
        """

        per_compute = {}
        for link in links:
            if len(link._link_data) < 2:
                continue
            for i, side in enumerate(link._nodes):
                node = side["node"]
                per_compute.setdefault(node.compute, []).append(
                    {
                        "node_id": node.id,
                        "adapter_number": side["adapter_number"],
                        "port_number": side["port_number"],
                        "nio": link._link_data[i],
                    }
                )

        async def _dispatch(compute, entries):
            await compute.put(
                f"/projects/{self._id}/nios/batch",
                data={"nios": entries},
                timeout=300,
            )

        if per_compute:
            await asyncio.gather(*[_dispatch(c, n) for c, n in per_compute.items()])

    async def apply_defs_to_new_link(self, link):
        """
        Apply every active marker definition to a newly created link so it
        inherits project-level rules automatically.

        Deliberately serial: all definitions share the same link, and each
        ``inherit_marker`` pushes the link's full marker set — concurrent
        pushes would race (a later push overwriting an earlier one's spec and
        losing markers).
        """

        for def_name, d in self._marker_definitions.items():
            try:
                # dump=False: the caller (link create / project open) dumps once
                # after; per-def dumps here would be N full topology writes.
                await link.inherit_marker(def_name, d, dump=False)
            except ControllerError as e:
                log.warning("Marker definition '%s' could not be applied to new link %s: %s", def_name, link.id, e)

    async def _marker_apply_concurrently(self, links, operation, fail_msg):
        """
        Run an async per-link marker operation across *links* with bounded
        concurrency. A serial loop takes N sequential compute round-trips — a
        definition over 1000 links would take minutes on remote computes — so
        fan out in parallel batches. Links are independent (own ``_markers`` /
        ``_link_data``), so this is race-free; per-link ``ControllerError`` is
        logged and skipped, preserving the serial loop's isolation semantics.
        ``Project.dump`` is synchronous and writes atomically (tmp + rename),
        so concurrent dumps from the fan-out cannot corrupt the topology file.

        :param links: iterable of links to operate on
        :param operation: async callable ``(link) -> coroutine``
        :param fail_msg: callable ``(link, error) -> log message``
        """

        links = list(links)
        if not links:
            return
        _t0 = time.time()
        log.info("Project '%s' [%s]: fanning out marker operation to %d links...", self._name, self._id, len(links))
        sem = asyncio.Semaphore(32)

        async def guarded(link):
            async with sem:
                try:
                    await operation(link)
                except ControllerError as e:
                    log.warning(fail_msg(link, e))

        await asyncio.gather(*(guarded(link) for link in links))
        log.info("Project '%s' [%s]: marker fan-out done in %.2fs", self._name, self._id, time.time() - _t0)

    @property
    def snapshots(self):
        """
        :returns: Dictionary of snapshots
        """
        return self._snapshots

    @open_required
    def get_snapshot(self, snapshot_id):
        """
        Return the snapshot or raise a 404 if the snapshot is unknown
        """
        try:
            return self._snapshots[snapshot_id]
        except KeyError:
            raise ControllerNotFoundError(
                f"Snapshot ID {snapshot_id} doesn't exist",
                code="snapshot_not_found",
                details={"snapshot_id": snapshot_id},
            )

    def _load_snapshot_config(self):

        snapshot_dir = os.path.join(self.path, "snapshots")
        self._snapshot_conf_path = os.path.join(snapshot_dir, self._snapshots_config_file)
        self._snapshot_conf = []
        if os.path.isfile(self._snapshot_conf_path):
            try:
                with open(self._snapshot_conf_path, encoding="utf-8") as f:
                    self._snapshot_conf = json.load(f)
            except (OSError, UnicodeDecodeError, ValueError) as e:
                raise ControllerError(f"Could not read snapshot config {e}")

        # Load all legacy snapshots (.gns3project files) to create an initial snapshot config if it doesn't exist
        if os.path.exists(snapshot_dir) and not self._snapshot_conf:
            for snap in os.listdir(snapshot_dir):
                if snap.endswith(".gns3project"):
                    try:
                        snapshot = Snapshot(self, filename=snap)
                    except ValueError:
                        log.error(f"Invalid snapshot file: {snap}")
                        continue
                    self._snapshots[snapshot.id] = snapshot
        else:
            # Create the Snapshot instances from the snapshot config file
            for snapshot_entry in self._snapshot_conf:
                try:
                    path = os.path.join(snapshot_dir, snapshot_entry["filename"])
                    if not os.path.isfile(path):
                        log.warning(f"Snapshot file '{path}' does not exist")
                        continue
                    snapshot_entry.pop("project_id")
                    snapshot = Snapshot(self, **snapshot_entry)
                    self._snapshots[snapshot.id] = snapshot
                except KeyError:
                    log.error(f"Invalid entry in snapshot config file: {snapshot_entry}")
                    continue

        self._save_snapshot_config()

    def _save_snapshot_config(self):

        # An existing config must be rewritten even when no snapshot is left:
        # deleting the last snapshot, or skipping a ghost entry whose file is
        # gone, has to clean the config up — otherwise the ghost entry warns
        # on every load forever.
        if self._snapshot_conf_path is None:
            return
        if not self._snapshots and not os.path.isfile(self._snapshot_conf_path):
            return

        self._snapshot_conf = []
        for snapshot in self._snapshots.values():
            self._snapshot_conf.append(snapshot.asdict())
        try:
            with open(self._snapshot_conf_path, "w+") as f:
                json.dump(self._snapshot_conf, f, indent=4)
        except OSError as e:
            log.error(f"Cannot write snapshot config '{self._snapshot_conf_path}': {e}")

    @open_required
    async def snapshot(self, name, description=None):
        """
        Snapshot the project

        :param name: Name of the snapshot
        :param description: Description of the snapshot
        """

        if name in [snap.name for snap in self._snapshots.values()]:
            raise ControllerError(f"The snapshot name {name} already exists")
        snapshot = Snapshot(self, name=name, description=description)
        await snapshot.create()
        self._snapshots[snapshot.id] = snapshot
        self._save_snapshot_config()
        return snapshot

    @open_required
    def update_snapshot(self, snapshot_id, description=None):
        """
        Update a snapshot, for example its description

        :param snapshot_id: ID of the snapshot
        :param description: New description of the snapshot
        """

        snapshot = self.get_snapshot(snapshot_id)
        snapshot.update(description=description)
        self._save_snapshot_config()
        return snapshot

    @open_required
    async def delete_snapshot(self, snapshot_id):
        snapshot = self.get_snapshot(snapshot_id)
        del self._snapshots[snapshot.id]
        self._save_snapshot_config()
        os.remove(snapshot.path)

    @locking
    async def close(self, ignore_notification=False):
        if self._status == "closed" or self._closing:
            return
        if self._loading:
            log.warning(f"Closing project '{self.name}' ignored because it is being loaded")
            return
        self._closing = True
        log.info("Project '%s' [%s]: closing...", self._name, self._id)
        try:
            await self.stop_all()
        except HTTPException as e:
            if not e.status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
                raise
        for compute in list(self._project_created_on_compute):
            try:
                await compute.post(f"/projects/{self._id}/close", dont_connect=True)
            except (ComputeError, ControllerError, TimeoutError) as e:
                log.warning(f"Could not close project '{self._id}' on compute '{compute.id}': {e}")
        self._clean_pictures()
        self._status = "closed"
        if not ignore_notification:
            self.emit_controller_notification("project.closed", self.asdict())

        # Stop Web Wireshark container (all xpra sessions terminate with container)
        await self._stop_web_wireshark_container()

        # Cleanup GNS3 Copilot AgentService for this project
        await self._cleanup_copilot_agent()

        self.reset()
        self._closing = False
        log.info("Project '%s' [%s]: closed", self._name, self._id)

    def _clean_pictures(self):
        """
        Delete unused pictures.
        """

        # Project have been deleted or is loading or is not opened
        if not os.path.exists(self.path) or self._loading or self._status != "opened":
            return
        try:
            pictures = set(os.listdir(self.pictures_directory))
            for drawing in self._drawings.values():
                try:
                    resource_filename = drawing.resource_filename
                    if resource_filename:
                        pictures.remove(resource_filename)
                except KeyError:
                    pass

            # don't remove supplier's logo
            if self.supplier:
                try:
                    logo = self.supplier["logo"]
                    pictures.remove(logo)
                except KeyError:
                    pass

            for pic_filename in pictures:
                path = os.path.join(self.pictures_directory, pic_filename)
                log.info(f"Deleting unused picture '{path}'")
                os.remove(path)
        except OSError as e:
            log.warning(f"Could not delete unused pictures: {e}")

    async def _cleanup_web_wireshark_xpra_sessions(self):
        """
        Cleanup all Web Wireshark xpra sessions (without deleting container).

        Called when project is closed to stop all xpra sessions and Wireshark processes,
        while keeping the container for quick reuse when project is reopened.
        """
        try:
            log.info("Stopping xpra sessions for project '%s' (%s)", self.name, self._id)

            manager = WebWiresharkManager()
            try:
                await manager.stop_all_sessions(self._id)
                log.info("Web Wireshark xpra sessions stopped successfully")
            finally:
                await manager.close()

        except Exception as e:
            # Don't raise exception to avoid affecting project close flow
            log.warning("Failed to cleanup xpra sessions for project '%s': %s", self.name, e)

    async def _stop_web_wireshark_container(self):
        """
        Stop Web Wireshark container (without deleting).

        Called when project is closed to stop the container and free memory,
        while keeping the container for quick startup when project is reopened.
        """
        try:
            container_name = f"gns3-wireshark-{self._id}"
            log.info("Stopping Web Wireshark container '%s' for project '%s'", container_name, self.name)

            manager = WebWiresharkManager()
            try:
                await manager.stop_container(self._id)
                log.info("Web Wireshark container stopped successfully")
            finally:
                await manager.close()

        except Exception as e:
            # Don't fail project close if container stop fails
            log.warning("Failed to stop container for project '%s': %s", self.name, e)

    async def _cleanup_web_wireshark_container(self):
        """
        Delete Web Wireshark container.

        Called when project is deleted to stop and remove the container.
        """
        try:
            container_name = f"gns3-wireshark-{self._id}"
            log.info("Deleting Web Wireshark container '%s' for project '%s'", container_name, self.name)

            manager = WebWiresharkManager()
            try:
                await manager.delete_container(self._id)
                log.info("Web Wireshark container deleted successfully")
            finally:
                await manager.close()

        except Exception as e:
            # Don't fail project delete if container cleanup fails
            log.warning("Failed to delete container for project '%s': %s", self.name, e)

    async def _cleanup_copilot_agent(self):
        """
        Cleanup GNS3 Copilot AgentService for this project.

        This should be called when the project is closed to free resources.
        """
        try:
            from gns3server.agent.gns3_copilot.project_agent_manager import get_project_agent_manager

            agent_manager = await get_project_agent_manager()
            if agent_manager.has_agent(self._id):
                log.info("Cleaning up AgentService for project '%s' (%s)", self.name, self._id)
                await agent_manager.remove_agent(self._id)
        except Exception as e:
            # Don't fail project close if agent cleanup fails
            log.warning("Failed to cleanup AgentService for project '%s': %s", self.name, e)

    async def discard(self, reason=None):
        """
        Move the project to the discarded list: stop it if it is running and
        mark it. No file is removed on the controller or on the computes; the
        real delete (DELETE /v3/projects/{id}) is the only destructive step.

        :param reason: optional text recorded with the discard mark
        """

        await self.close()  # no-op for a closed project
        self._discarded_at = datetime.now(UTC).isoformat()
        self._discard_reason = reason
        self.dump()
        self.emit_controller_notification("project.discarded", self.asdict())

    async def restore(self):
        """
        Remove the discard mark: the project shows up again in the projects
        list and can be opened.
        """

        self._discarded_at = None
        self._discard_reason = None
        self.dump()
        self.emit_controller_notification("project.restored", self.asdict())

    async def delete(self):

        # Check compute connectivity before open() to avoid 120s timeout
        # when remote computes are unreachable
        disconnected = self._get_disconnected_computes()
        if disconnected:
            compute_names = ", ".join([f"'{c.name}'" for c in disconnected])
            raise ControllerForbiddenError(
                f"Cannot delete project '{self.name}': {len(disconnected)} compute(s) are disconnected: {compute_names}. "
                f"Please fix the connection or delete the project manually on those computes."
            )

        if self._status != "opened":
            try:
                # allow_discarded: purge is a legal exit from the discarded
                # list, and opening the project here is what loads the nodes
                # so their close can reclaim root-owned leftovers
                await self.open(auto_start=False, allow_discarded=True)
            except ControllerError as e:
                # ignore missing images or other conflicts when deleting a project
                log.warning(f"Conflict while deleting project: {e}")

        await self.delete_on_computes()
        await self.close()

        # Delete Web Wireshark container
        await self._cleanup_web_wireshark_container()

        try:
            project_directory = os.path.realpath(get_default_project_directory())
            path = os.path.realpath(self.path)
            if os.path.commonpath([path, project_directory]) != project_directory:
                raise ControllerError(
                    f"Project '{self._name}' cannot be deleted because it is not in the default project directory: '{project_directory}'"
                )
            if path == project_directory:
                # A poisoned or hand-crafted entry whose path is the
                # projects root itself must never be deletable: rmtree
                # would wipe every project on the controller.
                raise ControllerError(
                    f"Project '{self._name}' cannot be deleted because its directory is the projects directory itself: '{path}'"
                )
            shutil.rmtree(self.path)
        except OSError as e:
            raise ControllerError(f"Cannot delete project directory {self.path}: {e!s}")
        self.emit_controller_notification("project.deleted", self.asdict())

    def _get_disconnected_computes(self):
        """
        Check compute connectivity by reading the topology file directly,
        without opening the project (which would try to connect to computes).
        Returns a list of disconnected Compute objects.
        """
        if self._status == "opened":
            # Project is already open, use the already-loaded _computes list
            compute_ids = self._computes
        else:
            # Read compute IDs from topology file without connecting
            path = self._topology_file()
            if not os.path.exists(path):
                return []
            try:
                project_data = load_topology(path, allow_unsupported_nodes=True)
            except (ValueError, OSError) as e:
                log.warning(f"Could not read topology file for project '{self._name}': {e}")
                return []
            topology = project_data.get("topology", {})
            compute_ids = set()
            for node in topology.get("nodes", []):
                compute_id = node.get("compute_id")
                if compute_id:
                    compute_ids.add(compute_id)

        disconnected = []
        for compute_id in compute_ids:
            try:
                compute = self._controller.get_compute(compute_id)
                if not compute.connected:
                    disconnected.append(compute)
            except ControllerError:
                log.warning(f"Compute '{compute_id}' not found in controller")
        return disconnected

    async def delete_on_computes(self):
        """
        Delete the project on computes but not on controller
        """
        for compute in list(self._project_created_on_compute):
            if compute.id != "local":
                try:
                    await compute.delete(f"/projects/{self._id}")
                except (ComputeError, TimeoutError) as e:
                    log.warning(f"Could not delete project '{self._id}' on compute '{compute.id}': {e}")
                self._project_created_on_compute.remove(compute)

    @classmethod
    def _get_default_project_directory(cls):
        """
        Return the default location for the project directory
        depending on the operating system
        """

        server_config = Config.instance().settings.Server
        path = os.path.expanduser(server_config.projects_path)
        path = os.path.normpath(path)
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            raise ControllerError(f"Could not create project directory: {e}")
        return path

    def _topology_file(self):
        return os.path.join(self.path, self._filename)

    @property
    def topology_file(self):
        """
        Absolute path of the .gns3 topology file
        """

        return self._topology_file()

    @locking
    async def open(self, auto_start=True, allow_discarded=False):
        """
        Load topology elements

        :param auto_start: whether the nodes may be started when the project
            has auto start enabled
        :param allow_discarded: bypass the discarded-project refusal. Only
            the delete path may use it: opening a discarded project before
            deleting it loads the nodes, and the node close is what reclaims
            root-owned files the containers left behind (without it the
            final rmtree would fail with permission denied).
        """

        if self._closing is True:
            raise ControllerError("Project is closing, please try again in a few seconds...")

        if self._discarded_at and not allow_discarded:
            raise ControllerError(f"Project '{self._name}' is discarded: restore it before opening it")

        if self._status == "opened":
            return

        path = self._topology_file()
        project_data = load_topology(path) if os.path.exists(path) else None

        self.reset()
        self._loading = True
        self._status = "opened"

        if project_data is None:
            self._loading = False
            return
        try:
            shutil.copy(path, path + ".backup")
        except OSError:
            pass
        try:
            # load meta of project
            keys_to_load = [
                "auto_start",
                "auto_close",
                "auto_open",
                "scene_height",
                "scene_width",
                "zoom",
                "show_layers",
                "snap_to_grid",
                "show_grid",
                "grid_size",
                "drawing_grid_size",
                "show_interface_labels",
            ]

            for key in keys_to_load:
                val = project_data.get(key, None)
                if val is not None:
                    setattr(self, key, val)

            # marker_definitions is loaded separately (it is not a __init__ kwarg
            # nor a simple attribute — it backs a read-only property). Each BPF
            # is validated once here so the inherited fan-out (start_marker) can
            # skip re-validation; an invalid definition is dropped with a warning
            # rather than failing the open — it could not fan out anyway.
            defs = project_data.get("marker_definitions")
            if isinstance(defs, dict):
                clean_defs = {}
                for def_name, d in defs.items():
                    bpf = d.get("bpf")
                    if not bpf:
                        log.warning("Dropping marker definition '%s' on load: missing bpf", def_name)
                        continue
                    result = await asyncio.to_thread(validate_bpf_syntax, bpf)
                    if not result.get("valid"):
                        log.warning(
                            "Dropping marker definition '%s' on load: invalid BPF (%s)", def_name, result.get("error")
                        )
                        continue
                    clean_defs[def_name] = d
                self._marker_definitions = clean_defs

            topology = project_data["topology"]
            for compute in topology.get("computes", []):
                compute_id = compute.get("compute_id")
                if compute_id not in self._controller._computes:
                    await self.controller.add_compute(**compute)

            # Get all compute used in the project
            # used to allocate application IDs for IOU nodes.
            for node in topology.get("nodes", []):
                compute_id = node.get("compute_id")
                if compute_id not in self._computes:
                    self._computes.append(compute_id)

            # Check compute connectivity before creating nodes to avoid
            # 120-second timeout when a remote compute is unreachable
            disconnected = self._get_disconnected_computes()
            if disconnected:
                compute_names = ", ".join([f"'{c.name}'" for c in disconnected])
                raise ControllerError(
                    f"Cannot open project '{self.name}': {len(disconnected)} compute(s) are disconnected: {compute_names}. "
                    f"Please check the connection and try again."
                )

            # Parallel node creation for improved performance
            # especially for projects with multiple Docker containers
            nodes_to_create = []
            for node in topology.get("nodes", []):
                compute = self.controller.get_compute(node.pop("compute_id"))
                name = node.pop("name")
                node_id = node.pop("node_id", str(uuid.uuid4()))
                nodes_to_create.append((compute, name, node_id, node))

            # Create nodes in parallel with limited concurrency
            # to avoid overwhelming the system with too many simultaneous operations
            log.info("Project '%s' [%s]: loading %d nodes...", self._name, self._id, len(nodes_to_create))
            pool = Pool(concurrency=100)
            for compute, name, node_id, node_data in nodes_to_create:
                pool.append(
                    self.add_node,
                    compute,
                    name,
                    node_id,
                    dump=False,
                    allow_missing_image=True,
                    **node_data,
                )
            await pool.join()
            log.info("Project '%s' [%s]: loaded %d nodes", self._name, self._id, len(nodes_to_create))
            # Pre-allocate UDP ports for all links in batch to reduce HTTP round-trips
            ports_per_compute = {}
            for link_data in topology.get("links", []):
                if "link_id" not in link_data.keys():
                    continue
                link_nodes = [self._nodes.get(nl["node_id"]) for nl in link_data.get("nodes", [])]
                if any(node is not None and node.missing_image for node in link_nodes):
                    # the link will be deferred, no NIO/port will be created now
                    continue
                for node in link_nodes:
                    if node is not None:
                        ports_per_compute[node.compute.id] = ports_per_compute.get(node.compute.id, 0) + 1
            for compute in self.computes:
                count = ports_per_compute.get(compute.id, 0)
                if count > 0:
                    await self.preallocate_udp_ports_for_compute(compute, count)
            # Create links via the bulk path: build every link locally (no NIO
            # HTTP), then dispatch all NIOs to each compute in a single batch
            # request. This replaces one HTTP round-trip per link (~5000 for a
            # 2500-link topology) with one round-trip per compute.
            link_data_list = [d for d in topology.get("links", []) if "link_id" in d.keys()]
            log.info("Project '%s' [%s]: creating %d links...", self._name, self._id, len(link_data_list))
            sem = asyncio.Semaphore(100)

            async def _prepare_one(data):
                async with sem:
                    try:
                        return await self._prepare_link_from_topology(data)
                    except Exception as e:
                        log.warning("Could not load link %s: %s", data.get("link_id"), e)
                        return None

            prepared = await asyncio.gather(*[_prepare_one(d) for d in link_data_list])
            valid = [p for p in prepared if p is not None]

            # Group the prepared NIO entries by destination compute and send
            # each compute a single /nios/batch request.
            per_compute = {}  # compute -> list of {node_id, adapter_number, port_number, nio}
            for link, entries in valid:
                for node, adapter_number, port_number, nio_data in entries:
                    per_compute.setdefault(node.compute, []).append(
                        {
                            "node_id": node.id,
                            "adapter_number": adapter_number,
                            "port_number": port_number,
                            "nio": nio_data,
                        }
                    )

            if per_compute:
                results = await asyncio.gather(
                    *[self._dispatch_nio_batch(compute, entries) for compute, entries in per_compute.items()]
                )
                failed = [item for sub in results for item in sub]
            else:
                failed = []
            # A VXLAN entry a compute refused (its VNI already registered on
            # the host's shared socket, no route to the peer) must not fail
            # the whole open: the refused links are healed onto a working
            # datapath (fresh VNIs, then the relay) — see
            # _heal_refused_vxlan_links.
            if failed:
                by_key = {}
                for link, entries in valid:
                    for node, adapter_number, port_number, nio_data in entries:
                        if nio_data.get("vxlan"):
                            by_key[(str(node.id), adapter_number, port_number)] = link
                pending = []
                for item in failed:
                    link = by_key.get((str(item["node_id"]), item["adapter_number"], item["port_number"]))
                    if link is not None and link not in pending:
                        pending.append(link)
                await self._heal_refused_vxlan_links(pending)

            # Finalise every link: wire node/port back-references, mark created,
            # notify clients, and apply project-level marker definitions.
            for link, _entries in valid:
                link._bind_members()
                link._created = True
                self.emit_notification("link.created", link.asdict())
            log.info("Project '%s' [%s]: created %d links", self._name, self._id, len(valid))
            # Release any pre-allocated UDP ports that were not consumed by links
            for compute_id, ports in self._preallocated_udp_ports.items():
                if ports:
                    log.warning(f"Releasing {len(ports)} unconsumed pre-allocated UDP ports on compute {compute_id}")
            self._preallocated_udp_ports.clear()
            for drawing_data in topology.get("drawings", []):
                await self.add_drawing(dump=False, **drawing_data)

            # Note: project-level marker definitions are applied to each link
            # inside UDPLink.create() (the inheritance hook), so they are
            # already present once links are loaded — no separate fan-out here.

            self.dump()
        # We catch all error to be able to roll back the .gns3 to the previous state
        except Exception as e:
            for compute in list(self._project_created_on_compute):
                try:
                    await compute.post(f"/projects/{self._id}/close")
                # We don't care if a compute is down at this step
                except ComputeError:
                    pass
            try:
                if os.path.exists(path + ".backup"):
                    shutil.copy(path + ".backup", path)
            except OSError:
                pass
            self._status = "closed"
            self._loading = False
            if isinstance(e, ComputeError):
                raise ControllerError(str(e))
            else:
                raise e
        try:
            os.remove(path + ".backup")
        except OSError:
            pass

        self._loading = False
        self.emit_controller_notification("project.opened", self.asdict())
        # Should we start the nodes when project is open
        # A frozen project never auto starts: its start_all is guarded and
        # the synchronous guard would raise before a coroutine exists,
        # breaking open() and the auto-open loop with it
        if self._auto_start and auto_start and not self._frozen:
            # Start all in the background without waiting for completion
            # we ignore errors because we want to let the user open
            # their project and fix it
            asyncio.ensure_future(self.start_all())

    async def wait_loaded(self):
        """
        Wait until the project finish loading
        """
        while self._loading:
            await asyncio.sleep(0.5)

    async def duplicate(
        self,
        name=None,
        reset_mac_addresses=True,
        user=None,
        user_id=None,
        overlay_from_master=False,
        archive_path=None,
    ):
        """
        Duplicate a project

        Implemented on top of the export / import features. It will generate a gns3p and reimport it.

        NEW: fast duplication is used if possible (when there are no remote computes).
        If not, the project is exported and reimported as explained above.

        :param name: Name of the new project. A new one will be generated in case of conflicts
        :param reset_mac_addresses: Reset MAC addresses for the new project
        :param user: The user duplicating the project. The new project is owned by this user
        :param user_id: Stable id of the user duplicating the project
        :param overlay_from_master: Create the copy for distribution: its QEMU
            disks become thin overlays pointing at this project's disks, and
            the copy is marked with this project's id. The project must not
            be a distributed copy itself.
        :param archive_path: A portable archive of this project to import the
            copy from. A distribution job exports it once and passes it to
            every recipient, instead of exporting again per recipient.
        """

        check_project_name(name or self._name)
        if self._distribution_master_id:
            raise ControllerForbiddenError(
                "A distributed copy cannot be duplicated: ask the template owner for a new copy instead"
            )
        if overlay_from_master:
            for compute in self.computes:
                if compute.id != "local":
                    raise ControllerError(
                        "Projects with nodes on a remote compute cannot be distributed as overlay copies"
                    )

        # If the project was not open we open it temporary
        previous_status = self._status
        if self._status == "closed":
            await self.open()

        self.dump()
        assert self._status != "closed"

        try:
            proj = await self._fast_duplication(
                name,
                reset_mac_addresses=reset_mac_addresses,
                user=user,
                user_id=user_id,
                overlay_from_master=overlay_from_master,
            )
            if proj:
                if previous_status == "closed":
                    await self.close()
                return proj
            else:
                log.info("Fast duplication failed, fallback to normal duplication")
        except Exception as e:
            raise ControllerError(f"Cannot duplicate project: {e!s}")

        try:
            begin = time.time()

            if archive_path is None:
                # use the parent directory of the project we are duplicating
                # as a temporary directory to avoid no space left issues when
                # '/tmp' is located on another partition.
                working_dir = os.path.abspath(os.path.join(self.path, os.pardir))
                with tempfile.TemporaryDirectory(dir=working_dir) as tmpdir:
                    archive_path = os.path.join(tmpdir, "project.gns3p")
                    await self.export_archive(archive_path)
                    project = await self._import_duplicate(archive_path, name, reset_mac_addresses, user, user_id)
            else:
                # a distribution job exported the project once and reuses the
                # archive for every recipient
                project = await self._import_duplicate(archive_path, name, reset_mac_addresses, user, user_id)

            log.info(f"Project '{project.name}' duplicated in {time.time() - begin:.4f} seconds")
        except (ValueError, OSError, UnicodeEncodeError) as e:
            raise ControllerError(f"Cannot duplicate project: {e!s}")

        if previous_status == "closed":
            await self.close()

        return project

    async def export_archive(self, path):
        """
        Write a portable archive of the project to ``path``, keeping the
        compute ids and the snapshots like the fallback duplication path.
        A distribution on a project with remote computes exports once and
        imports this archive for every recipient.
        """

        # Do not compress the exported project when duplicating
        with aiozipstream.ZipFile(compression=zipfile.ZIP_STORED) as zstream:
            await export_project(
                zstream,
                self,
                os.path.dirname(path),
                keep_compute_ids=True,
                include_snapshots=True,
            )
            log.info(f"Exporting project to '{path}'")
            async with aiofiles.open(path, "wb") as f:
                async for chunk in zstream:
                    await f.write(chunk)

    async def _import_duplicate(self, archive_path, name, reset_mac_addresses, user, user_id=None):
        """
        Import a copy of the project from a portable archive.
        """

        new_project_id = str(uuid.uuid4())
        with open(archive_path, "rb") as f:
            return await import_project(
                self._controller,
                new_project_id,
                f,
                name=name,
                reset_mac_addresses=reset_mac_addresses,
                keep_compute_ids=True,
                user=user,
                user_id=user_id,
            )

    async def _fast_duplication(
        self, name=None, location=None, reset_mac_addresses=True, user=None, user_id=None, overlay_from_master=False
    ):
        """
        Fast duplication of a project.

        Copy the project files directly rather than in an import-export fashion.

        :param name: Name of the new project. A new one will be generated in case of conflicts
        :param location: Parent directory of the new project
        :param reset_mac_addresses: Reset MAC addresses for the duplicated project
        :param user: The user duplicating the project. The new project is owned by this user
        :param user_id: Stable id of the user duplicating the project
        :param overlay_from_master: Skip the QEMU disks and the snapshots, and
            create thin overlay disks pointing at this project's disks
            instead (distribution copy)
        """

        # We don't duplicate a running project
        if self.is_running():
            raise ControllerError("Project must be stopped in order to duplicate it")

        # remote replication is not supported with remote computes
        for compute in self.computes:
            if compute.id != "local":
                log.warning(f"Fast duplication is not supported with remote compute: '{compute.id}'")
                return None

        # The copy carries the same nodes to a new owner: reserve them
        # against its quota before any file is written. The export/import
        # fallback path is covered by the check in import_project().
        node_count = sum(1 for node in self._nodes.values() if node.node_type in QUOTA_COUNTED_TYPES)
        reservation = reserve_import(user, node_count, user_id)
        try:
            # work dir
            p_work = pathlib.Path(location or self.path).parent.absolute()
            t0 = time.time()
            new_project_id = str(uuid.uuid4())
            if location:
                new_project_path = p_work.joinpath(location)
            else:
                new_project_path = p_work.joinpath(new_project_id)
            # copy dir: a distribution copy does not carry the snapshots (it
            # takes its own from its initial overlay state) and its QEMU
            # disks are replaced by overlays right after the copy
            ignore = None
            if overlay_from_master:
                ignored_dirs = {
                    os.path.normcase(os.path.join(self.path, "snapshots")),
                    os.path.normcase(os.path.join(self.path, "project-files", "qemu")),
                }

                def ignore(directory, names):
                    skipped = []
                    for entry in names:
                        full_path = os.path.join(directory, entry)
                        if os.path.isdir(full_path) and os.path.normcase(full_path) in ignored_dirs:
                            skipped.append(entry)
                    return skipped

            await wait_run_in_executor(
                shutil.copytree,
                self.path,
                new_project_path.as_posix(),
                symlinks=True,
                ignore_dangling_symlinks=True,
                ignore=ignore,
            )
            log.info(f"Project content copied from '{self.path}' to '{new_project_path}' in {time.time() - t0}s")

            # Read the topology file using the actual filename (self._filename), not self.name
            # This handles the case where a project has been renamed but we need to read the actual file
            old_gns3_file = new_project_path.joinpath(self._filename)
            topology = json.loads(old_gns3_file.read_bytes())

            if overlay_from_master:
                # create the thin disks before the node ids are regenerated:
                # the overlays land in the (still old) copied node directories
                # and follow them to their new ids. Like the copy above, the
                # qemu-img calls run in the executor: they must not block the
                # event loop (a whole class is distributed in one controller).
                # The topology names the disks: qemu-img probes any regular
                # file as raw, so the logs and checksum caches of the node
                # directories must be copied verbatim, not overlaid
                await wait_run_in_executor(create_overlay_disks, self.path, new_project_path.as_posix(), topology)
            project_name = name or topology["name"]
            # If the project name is already used we generate a new one
            project_name = self.controller.get_free_project_name(project_name)
            topology["name"] = project_name
            # To avoid unexpected behavior (project start without manual operations just after import)
            topology["auto_start"] = False
            topology["auto_open"] = False
            topology["auto_close"] = False

            # the owner is set from the trustable source, never copied
            topology.pop("created_by_id", None)
            topology.pop("created_by_deleted", None)
            if user:
                topology["created_by"] = user
                if user_id:
                    topology["created_by_id"] = user_id

            # a copy is never a frozen template: the flag belongs to the
            # source project only, also when a frozen template is duplicated
            topology.pop("frozen", None)
            if overlay_from_master:
                # the copy depends on this project: mark it so it cannot be
                # duplicated or exported, and the template cannot vanish
                # while copies exist
                topology["distribution_master_id"] = self._id

            # regenerate IDs for the duplicated project
            regenerate_topology_ids(topology, new_project_path, reset_mac_addresses)

            # dump the updated .gns3 project file
            dot_gns3_path = new_project_path.joinpath(f"{project_name}.gns3")
            topology["project_id"] = new_project_id
            with open(dot_gns3_path, "w+") as f:
                json.dump(topology, f, indent=4, sort_keys=True)

            # update the snapshots with new IDs
            snapshots_dir = os.path.join(new_project_path, "snapshots")
            if os.path.isdir(snapshots_dir):
                await update_snapshots(snapshots_dir, new_project_path, project_name, new_project_id)

            # Remove the old .gns3 file (which has the original file name)
            os.remove(old_gns3_file)
            project = await self.controller.load_project(dot_gns3_path, load=False)
        finally:
            reservation.release()
        log.info(f"Project '{project.name}': fast duplicated in {time.time() - t0:.4f} seconds")
        return project

    def is_running(self):
        """
        If a node is started or paused return True
        """
        for node in self._nodes.values():
            # Some node type are always running we ignore them
            if node.status != "stopped" and not node.is_always_running():
                return True
        return False

    @open_required
    @frozen_guard("locking the topology")
    def lock(self):
        """
        Lock all drawings and nodes
        """

        for drawing in self._drawings.values():
            if not drawing.locked:
                drawing.locked = True
                self.emit_notification("drawing.updated", drawing.asdict())
        for node in self.nodes.values():
            if not node.locked:
                node.locked = True
                self.emit_notification("node.updated", node.asdict())
        self.dump()

    @open_required
    @frozen_guard("unlocking the topology")
    def unlock(self):
        """
        Unlock all drawings and nodes
        """

        for drawing in self._drawings.values():
            if drawing.locked:
                drawing.locked = False
                self.emit_notification("drawing.updated", drawing.asdict())
        for node in self.nodes.values():
            if node.locked:
                node.locked = False
                self.emit_notification("node.updated", node.asdict())
        self.dump()

    @property
    @open_required
    def locked(self):
        """
        Check if all items in a project are locked and not
        """

        if not self._drawings and not self._nodes:
            # a project without drawings or nodes has nothing to lock and would
            # otherwise always report as locked, even after unlocking it
            return False
        for drawing in self._drawings.values():
            if not drawing.locked:
                return False
        for node in self.nodes.values():
            if not node.locked:
                return False
        return True

    def dump(self):
        """
        Dump topology to disk. A closed project has no in-memory topology
        (close() clears it), so only its project-level fields are written:
        rewriting the whole file from memory would drop its marker
        definitions (the nodes, links and drawings are re-read from the file,
        the marker definitions are only loaded by open()).
        """
        if self._status == "closed":
            self._dump_closed_meta()
            return
        try:
            topo = project_to_topology(self)
            path = self._topology_file()
            log.debug(f"Write topology file '{path}'")
            with open(path + ".tmp", "w+", encoding="utf-8") as f:
                json.dump(topo, f, indent=4, sort_keys=True)
            shutil.move(path + ".tmp", path)
        except OSError as e:
            raise ControllerError(f"Could not write topology: {e}")

    def _dump_closed_meta(self):
        """
        Write the project-level fields of a closed project into its topology
        file, keeping everything already on disk (topology content and marker
        definitions).
        """

        path = self._topology_file()
        try:
            with open(path, encoding="utf-8") as f:
                topo = json.load(f)
        except (OSError, ValueError) as e:
            raise ControllerError(f"Could not load topology: {e}")
        topo.update(
            {
                "project_id": self._id,
                "name": self._name,
                "auto_start": self._auto_start,
                "auto_open": self._auto_open,
                "auto_close": self._auto_close,
                "scene_width": self._scene_width,
                "scene_height": self._scene_height,
                "zoom": self._zoom,
                "show_layers": self._show_layers,
                "snap_to_grid": self._snap_to_grid,
                "show_grid": self._show_grid,
                "grid_size": self._grid_size,
                "drawing_grid_size": self._drawing_grid_size,
                "show_interface_labels": self._show_interface_labels,
                "variables": self._variables,
                "supplier": self._supplier,
                "created_by": self._created_by,
            }
        )
        if self._created_by_id:
            topo["created_by_id"] = self._created_by_id
        else:
            topo.pop("created_by_id", None)
        if self._created_by_deleted:
            topo["created_by_deleted"] = True
        else:
            topo.pop("created_by_deleted", None)
        if self._frozen:
            topo["frozen"] = True
        else:
            topo.pop("frozen", None)
        if self._distribution_master_id:
            topo["distribution_master_id"] = self._distribution_master_id
        else:
            topo.pop("distribution_master_id", None)
        # the pop on restore removes stale marks from an already discarded file
        if self._discarded_at:
            topo["discarded_at"] = self._discarded_at
        else:
            topo.pop("discarded_at", None)
        if self._discard_reason:
            topo["discard_reason"] = self._discard_reason
        else:
            topo.pop("discard_reason", None)
        log.debug(f"Write topology file '{path}' (project fields only)")
        try:
            with open(path + ".tmp", "w+", encoding="utf-8") as f:
                json.dump(topo, f, indent=4, sort_keys=True)
            shutil.move(path + ".tmp", path)
        except OSError as e:
            raise ControllerError(f"Could not write topology: {e}")

    @open_required
    @frozen_guard("starting the nodes")
    async def start_all(self):
        """
        Start all nodes (except always-running types like Ethernet switch, Cloud, NAT, etc.)
        """
        nodes_to_start = [n for n in self.nodes.values() if not n.is_always_running() and not n.missing_image]
        if not nodes_to_start:
            return
        log.info("Project '%s' [%s]: starting %d nodes...", self._name, self._id, len(nodes_to_start))
        pool = Pool(concurrency=10)
        for node in nodes_to_start:
            pool.append(node.start)
        await pool.join()
        log.info("Project '%s' [%s]: started %d nodes", self._name, self._id, len(nodes_to_start))

    @open_required
    async def stop_all(self):
        """
        Stop all nodes (except always-running types like Ethernet switch, Cloud, NAT, etc.)
        """
        nodes_to_stop = [n for n in self.nodes.values() if not n.is_always_running() and not n.missing_image]
        if not nodes_to_stop:
            return
        log.info("Project '%s' [%s]: stopping %d nodes...", self._name, self._id, len(nodes_to_stop))
        pool = Pool(concurrency=100)
        for node in nodes_to_stop:
            pool.append(node.stop)
        await pool.join()
        log.info("Project '%s' [%s]: stopped %d nodes", self._name, self._id, len(nodes_to_stop))

    @open_required
    async def suspend_all(self):
        """
        Suspend all nodes
        """
        pool = Pool(concurrency=50)
        for node in self.nodes.values():
            if node.missing_image:
                continue
            pool.append(node.suspend)
        await pool.join()

    @open_required
    async def reset_console_all(self):
        """
        Reset console for all nodes
        """

        pool = Pool(concurrency=3)
        for node in self.nodes.values():
            if node.missing_image:
                continue
            pool.append(node.reset_console)
        await pool.join()

    @open_required
    @frozen_guard("duplicating a node")
    async def duplicate_node(self, node, x, y, z):
        """
        Duplicate a node

        :param node: Node instance
        :param x: X position
        :param y: Y position
        :param z: Z position
        :returns: New node
        """

        # a locked node cannot be updated or deleted: duplicating it would
        # bypass the lock (the copy comes out unlocked)
        if node.locked:
            raise ControllerError(f"Node {node.name} cannot be duplicated because it is locked")
        data = copy.deepcopy(node.asdict(topology_dump=True))
        # Some properties like internal ID should not be duplicated
        for unique_property in (
            "node_id",
            "name",
            "mac_addr",
            "mac_address",
            "compute_id",
            "application_id",
            "dynamips_id",
        ):
            data.pop(unique_property, None)
            if "properties" in data:
                data["properties"].pop(unique_property, None)
        node_type = data.pop("node_type")
        data["x"] = x
        data["y"] = y
        data["z"] = z
        data["locked"] = False  # duplicated node must not be locked
        new_node_uuid = str(uuid.uuid4())
        new_node = await self.add_node(node.compute, node.name, new_node_uuid, node_type=node_type, **data)
        try:
            await node.post("/duplicate", timeout=None, data={"destination_node_id": new_node_uuid})
        except ControllerNotFoundError:
            await self.delete_node(new_node_uuid)
            raise ControllerError("This node type cannot be duplicated")
        except ControllerError as e:
            await self.delete_node(new_node_uuid)
            raise e
        return new_node

    def stats(self):
        """
        Return the project statistics.

        A closed project keeps no scene elements in memory: the counts come
        from the topology file instead (issue #1836).
        """

        if self._status == "closed":
            stats = self._stats_from_topology_file()
            if stats is not None:
                return stats
        return {
            "nodes": len(self._nodes),
            "links": len(self._links),
            "drawings": len(self._drawings),
            "snapshots": len(self._snapshots),
            "markers": sum(len(link.markers) for link in self._links.values()),
        }

    def _stats_from_topology_file(self):
        """
        Count the scene elements from the .gns3 file. The snapshots are
        already restored from the snapshot config, and the markers are
        counted from the per-link markers persisted with each link. Return
        None when the file cannot be read (e.g. a project never dumped), so
        the caller falls back to the in-memory counts.
        """

        try:
            with open(self.topology_file, encoding="utf-8") as f:
                topology = json.load(f)
        except (OSError, UnicodeDecodeError, ValueError) as e:
            log.warning(f"Could not read the topology file of project '{self._name}' for the statistics: {e}")
            return None

        scene = topology.get("topology") or {}
        links = scene.get("links") or []
        return {
            "nodes": len(scene.get("nodes") or []),
            "links": len(links),
            "drawings": len(scene.get("drawings") or []),
            "snapshots": len(self._snapshots),
            "markers": sum(len(link.get("markers") or {}) for link in links),
        }

    def asdict(self):
        return {
            "name": self._name,
            "project_id": self._id,
            "path": self._path,
            "filename": self._filename,
            "status": self._status,
            "auto_start": self._auto_start,
            "auto_close": self._auto_close,
            "auto_open": self._auto_open,
            "scene_height": self._scene_height,
            "scene_width": self._scene_width,
            "zoom": self._zoom,
            "show_layers": self._show_layers,
            "snap_to_grid": self._snap_to_grid,
            "show_grid": self._show_grid,
            "grid_size": self._grid_size,
            "drawing_grid_size": self._drawing_grid_size,
            "show_interface_labels": self._show_interface_labels,
            "supplier": self._supplier,
            "variables": self._variables,
            "created_by": self._created_by,
            "frozen": self._frozen,
            "distribution_master_id": self._distribution_master_id,
            "discarded_at": self._discarded_at,
            "discard_reason": self._discard_reason,
            "marker_definitions": self._marker_definitions,
        }

    def __repr__(self):
        return f"<gns3server.controller.Project {self._name} {self._id}>"
