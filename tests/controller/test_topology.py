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

import json
import uuid
from unittest.mock import MagicMock, patch

import pytest

from gns3server.controller.compute import Compute
from gns3server.controller.controller_error import ControllerError
from gns3server.controller.project import Project
from gns3server.controller.topology import GNS3_FILE_FORMAT_REVISION, load_topology, project_to_topology
from gns3server.version import __version__
from tests.utils import asyncio_patch


@pytest.mark.asyncio
async def test_project_to_topology_empty(tmpdir):

    with patch("gns3server.controller.project.Project.emit_controller_notification"):
        project = Project(name="Test")
        topo = project_to_topology(project)
        assert topo == {
            "project_id": project.id,
            "name": "Test",
            "auto_start": False,
            "auto_close": True,
            "auto_open": False,
            "scene_width": 2000,
            "scene_height": 1000,
            "revision": GNS3_FILE_FORMAT_REVISION,
            "zoom": 100,
            "show_grid": False,
            "show_interface_labels": True,
            "show_layers": False,
            "snap_to_grid": False,
            "grid_size": 75,
            "drawing_grid_size": 25,
            "topology": {"nodes": [], "links": [], "computes": [], "drawings": []},
            "type": "topology",
            "supplier": None,
            "variables": None,
            "version": __version__,
            "marker_definitions": {},
            "created_by": None,
        }


@pytest.mark.asyncio
async def test_basic_topology(controller):

    project = Project(name="Test", controller=controller)
    compute = Compute("my_compute", controller)
    compute.http_query = MagicMock()

    with asyncio_patch("gns3server.controller.node.Node.create"):
        node1 = await project.add_node(compute, "Node 1", str(uuid.uuid4()), node_type="qemu")
        node2 = await project.add_node(compute, "Node 2", str(uuid.uuid4()), node_type="qemu")

    link = await project.add_link()
    await link.add_node(node1, 0, 0)
    with asyncio_patch("gns3server.controller.udp_link.UDPLink.create"):
        await link.add_node(node2, 0, 0)

    drawing = await project.add_drawing(svg="<svg></svg>")

    topo = project_to_topology(project)
    assert len(topo["topology"]["nodes"]) == 2
    assert node1.asdict(topology_dump=True) in topo["topology"]["nodes"]
    assert topo["topology"]["links"][0] == link.asdict(topology_dump=True)
    assert topo["topology"]["computes"][0] == compute.asdict(topology_dump=True)
    assert topo["topology"]["drawings"][0] == drawing.asdict(topology_dump=True)


@pytest.mark.asyncio
async def test_project_to_topology(controller):

    variables = [{"name": "TEST1"}, {"name": "TEST2", "value": "value1"}]
    supplier = {"logo": "logo.png", "url": "http://example.com"}

    project = Project(name="Test", controller=controller)
    compute = Compute("my_compute", controller)
    compute.http_query = MagicMock()
    project.variables = variables
    project.supplier = supplier
    topo = project_to_topology(project)
    assert topo["variables"] == variables
    assert topo["supplier"] == supplier


def test_load_topology(tmpdir):

    data = {
        "project_id": "69f26504-7aa3-48aa-9f29-798d44841211",
        "name": "Test",
        "revision": GNS3_FILE_FORMAT_REVISION,
        "topology": {"nodes": [], "links": [], "computes": [], "drawings": []},
        "type": "topology",
        "version": __version__,
    }

    path = str(tmpdir / "test.gns3")
    with open(path, "w+") as f:
        json.dump(data, f)
    topo = load_topology(path)
    assert topo == data


def test_load_topology_file_error(tmpdir):

    path = str(tmpdir / "test.gns3")
    with pytest.raises(ControllerError):
        load_topology(path)


def test_load_topology_file_error_schema_error(tmpdir):

    path = str(tmpdir / "test.gns3")
    with open(path, "w+") as f:
        json.dump({"revision": GNS3_FILE_FORMAT_REVISION}, f)
    with pytest.raises(ControllerError):
        load_topology(path)


@pytest.mark.parametrize("node_type", ["vmware", "virtualbox"])
@pytest.mark.parametrize("revision", [9, GNS3_FILE_FORMAT_REVISION])
def test_load_topology_rejects_unsupported_node_types(tmp_path, node_type, revision):

    data = {
        "project_id": "69f26504-7aa3-48aa-9f29-798d44841211",
        "name": "Test",
        "revision": revision,
        "topology": {"nodes": [{"node_type": node_type}], "links": [], "computes": [], "drawings": []},
        "type": "topology",
        "version": __version__,
    }
    path = tmp_path / "test.gns3"
    original = json.dumps(data)
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ControllerError) as exc_info:
        load_topology(str(path))

    assert str(exc_info.value) == (
        f"Topology {path} contains a node with node_type '{node_type}' "
        "which is not supported anymore in this version of GNS3."
    )
    assert path.read_text(encoding="utf-8") == original
    if revision < GNS3_FILE_FORMAT_REVISION:
        assert (tmp_path / f"test.gns3.backup{revision}").read_text(encoding="utf-8") == original


def test_load_newer_topology(tmpdir):
    """
    If a topology is design for a more recent GNS3 version
    we disallow the loading.
    """

    data = {
        "project_id": "69f26504-7aa3-48aa-9f29-798d44841211",
        "name": "Test",
        "revision": 42,
        "topology": {},
        "type": "topology",
        "version": __version__,
    }

    path = str(tmpdir / "test.gns3")
    with open(path, "w+") as f:
        json.dump(data, f)
    with pytest.raises(ControllerError):
        load_topology(path)


def test_load_topology_with_variables(tmpdir):

    variables = [{"name": "TEST1"}, {"name": "TEST2", "value": "value1"}]
    data = {
        "project_id": "69f26504-7aa3-48aa-9f29-798d44841211",
        "name": "Test",
        "revision": GNS3_FILE_FORMAT_REVISION,
        "topology": {"nodes": [], "links": [], "computes": [], "drawings": []},
        "variables": variables,
        "type": "topology",
        "version": __version__,
    }

    path = str(tmpdir / "test.gns3")
    with open(path, "w+") as f:
        json.dump(data, f)
    topo = load_topology(path)
    assert topo == data


def test_load_topology_with_supplier(tmpdir):

    supplier = {"logo": "logo.png", "url": "http://example.com"}
    data = {
        "project_id": "69f26504-7aa3-48aa-9f29-798d44841211",
        "name": "Test",
        "revision": GNS3_FILE_FORMAT_REVISION,
        "topology": {"nodes": [], "links": [], "computes": [], "drawings": []},
        "supplier": supplier,
        "type": "topology",
        "version": __version__,
    }

    path = str(tmpdir / "test.gns3")
    with open(path, "w+") as f:
        json.dump(data, f)
    topo = load_topology(path)
    assert topo == data
