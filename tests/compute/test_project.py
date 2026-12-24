#!/usr/bin/env python
#
# Copyright (C) 2020 GNS3 Technologies Inc.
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

import os
import uuid
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from gns3server.compute.compute_error import ComputeError, ComputeForbiddenError
from gns3server.compute.notification_manager import NotificationManager
from gns3server.compute.project import Project
from gns3server.compute.vpcs import VPCS, VPCSVM
from tests.utils import asyncio_patch


@pytest_asyncio.fixture(scope="function")
async def manager(port_manager):

    m = VPCS.instance()
    m.port_manager = port_manager
    return m


@pytest_asyncio.fixture(scope="function")
async def node(compute_project, manager):

    node = manager.create_node("test", compute_project.id, "00010203-0405-0607-0809-0a0b0c0d0e0f")
    return await node


@pytest.mark.asyncio
async def test_affect_uuid():

    p = Project(project_id="00010203-0405-0607-0809-0a0b0c0d0e0f")
    assert p.id == "00010203-0405-0607-0809-0a0b0c0d0e0f"


@pytest.mark.asyncio
async def test_clean_tmp_directory():
    """
    The tmp directory should be clean at project open and close
    """

    p = Project(project_id="00010203-0405-0607-0809-0a0b0c0d0e0f")
    path = p.tmp_working_directory()
    os.makedirs(path)
    await p.close()
    assert not os.path.exists(path)

    os.makedirs(path)
    p = Project(project_id="00010203-0405-0607-0809-0a0b0c0d0e0f")
    assert not os.path.exists(path)


@pytest.mark.asyncio
async def test_path(projects_dir):

    directory = projects_dir
    with patch("gns3server.utils.path.get_default_project_directory", return_value=directory):
        p = Project(project_id=str(uuid4()))
        assert p.path == os.path.join(directory, p.id)
        assert os.path.exists(os.path.join(directory, p.id))


@pytest.mark.asyncio
async def test_changing_path_not_allowed(tmpdir):

    with pytest.raises(ComputeForbiddenError):
        p = Project(project_id=str(uuid4()))
        p.path = str(tmpdir)


@pytest.mark.asyncio
async def test_variables():

    variables = [{"name": "VAR1", "value": "VAL1"}]
    p = Project(project_id=str(uuid4()), variables=variables)
    assert p.variables == variables


@pytest.mark.asyncio
async def test_json():

    p = Project(project_id=str(uuid4()))
    assert p.asdict() == {"name": p.name, "project_id": p.id, "variables": None}


@pytest.mark.asyncio
async def test_json_with_variables():

    variables = [{"name": "VAR1", "value": "VAL1"}]
    p = Project(project_id=str(uuid4()), variables=variables)
    assert p.asdict() == {"name": p.name, "project_id": p.id, "variables": variables}


@pytest.mark.asyncio
async def test_node_working_directory(node, projects_dir):

    directory = projects_dir
    p = Project(project_id=str(uuid4()))
    assert p.node_working_directory(node) == os.path.join(directory, p.id, "project-files", node.module_name, node.id)
    assert os.path.exists(p.node_working_directory(node))


@pytest.mark.asyncio
async def test_node_working_path(node, projects_dir):

    directory = projects_dir
    p = Project(project_id=str(uuid4()))
    assert p.node_working_path(node) == os.path.join(directory, p.id, "project-files", node.module_name, node.id)
    # after this execution directory structure should not be created
    assert not os.path.exists(p.node_working_path(node))


@pytest.mark.asyncio
async def test_project_delete():

    project = Project(project_id=str(uuid4()))
    directory = project.path
    assert os.path.exists(directory)
    await project.delete()
    assert os.path.exists(directory) is False


@pytest.mark.skipif(os.getuid() == 0, reason="Root can delete any project")
@pytest.mark.asyncio
async def test_project_delete_permission_issue():

    project = Project(project_id=str(uuid4()))
    directory = project.path
    assert os.path.exists(directory)
    os.chmod(directory, 0)
    with pytest.raises(ComputeError):
        await project.delete()
    os.chmod(directory, 700)


@pytest.mark.asyncio
async def test_project_add_node(manager):

    project = Project(project_id=str(uuid4()))
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", project, manager)
    project.add_node(node)
    assert len(project.nodes) == 1


@pytest.mark.asyncio
async def test_project_close(node, compute_project):

    directory = node.temporary_directory
    with asyncio_patch("gns3server.compute.vpcs.vpcs_vm.VPCSVM.close") as mock:
        await compute_project.close()
        assert mock.called
    assert node.id not in node.manager._nodes
    assert not os.path.exists(directory)


@pytest.mark.asyncio
async def test_list_files():

    project = Project(project_id=str(uuid4()))
    path = project.path
    os.makedirs(os.path.join(path, "vm-1", "dynamips"))
    with open(os.path.join(path, "vm-1", "dynamips", "test.bin"), "w+") as f:
        f.write("test")
    open(os.path.join(path, "vm-1", "dynamips", "test.ghost"), "w+").close()
    with open(os.path.join(path, "test.txt"), "w+") as f:
        f.write("test2")

    files = await project.list_files()

    assert files == [
        {"path": "test.txt", "md5sum": "ad0234829205b9033196ba818f7a872b"},
        {"path": os.path.join("vm-1", "dynamips", "test.bin"), "md5sum": "098f6bcd4621d373cade4e832627b4f6"},
    ]


@pytest.mark.asyncio
async def test_emit():

    with NotificationManager.instance().queue() as queue:
        await queue.get(0.5)  #  Ping

        project = Project(project_id=str(uuid4()))
        project.emit("test", {})
        (action, event, context) = await queue.get(0.5)
        assert action == "test"
        assert context["project_id"] == project.id


@pytest.mark.asyncio
async def test_update_project():

    variables = [{"name": "TEST", "value": "VAL"}]
    project = Project(project_id=str(uuid.uuid4()))
    await project.update(variables=variables)
    assert project.variables == variables


@pytest.mark.asyncio
async def test_list_node_files_does_not_follow_symlinks(tmpdir):
    """
    Listing a node directory must not traverse symlinked path components: a
    symlink planted inside a container persistent volume (pointing at a host
    directory) would expose the host filesystem layout to the file manager.
    """

    p = Project(project_id="00010203-0405-0607-0809-0a0b0c0d0e0f")
    node_dir = os.path.join(p.path, "project-files", "docker", "node-1")
    os.makedirs(os.path.join(node_dir, "data"))
    outside_dir = str(tmpdir / "outside")
    os.makedirs(outside_dir)
    with open(os.path.join(outside_dir, "secret.txt"), "w+") as f:
        f.write("SECRET")
    os.symlink(outside_dir, os.path.join(node_dir, "data", "home"))

    with pytest.raises(HTTPException) as exc_info:
        await p.list_node_files("project-files/docker/node-1", subpath="data/home")
    assert exc_info.value.status_code == 403

    with open(os.path.join(node_dir, "data", "regular.txt"), "w+") as f:
        f.write("DATA")

    entries = await p.list_node_files("project-files/docker/node-1", subpath="data")
    by_path = {entry["path"]: entry for entry in entries}
    assert by_path["data/home"]["file_type"] == f"symbolic link to '{outside_dir}'"
    assert by_path["data/home"]["is_symlink"] is True
    assert by_path["data/regular.txt"]["is_symlink"] is False
    assert by_path["data/regular.txt"]["size"] == 4


@pytest.mark.asyncio
async def test_delete_node_file_symlink(tmpdir):
    """
    Deleting a symlink removes the link itself and never touches its target:
    links planted inside container persistent volumes must be cleanable even
    when they resolve outside the project directory.
    """

    from gns3server.api.routes.compute.projects import delete_compute_project_file

    p = Project(project_id="00010203-0405-0607-0809-0a0b0c0d0e0f")
    node_dir = os.path.join(p.path, "project-files", "docker", "node-1")
    os.makedirs(os.path.join(node_dir, "data"))
    outside_file = str(tmpdir / "outside.txt")
    with open(outside_file, "w+") as f:
        f.write("SECRET")
    outside_dir = str(tmpdir / "outside-dir")
    os.makedirs(outside_dir)

    os.symlink(outside_file, os.path.join(node_dir, "data", "etc"))
    os.symlink("/nonexistent-target", os.path.join(node_dir, "data", "dangling"))
    os.symlink(outside_dir, os.path.join(node_dir, "data", "home"))

    await delete_compute_project_file("project-files/docker/node-1/data/etc", p)
    assert not os.path.lexists(os.path.join(node_dir, "data", "etc"))
    assert os.path.exists(outside_file)

    await delete_compute_project_file("project-files/docker/node-1/data/dangling", p)
    assert not os.path.lexists(os.path.join(node_dir, "data", "dangling"))

    # deleting through a symlinked parent component is refused
    with pytest.raises(HTTPException):
        await delete_compute_project_file("project-files/docker/node-1/data/home/whatever.txt", p)
    assert os.path.exists(outside_dir)

    # a regular file in the volume still deletes
    with open(os.path.join(node_dir, "data", "regular.txt"), "w+") as f:
        f.write("DATA")
    await delete_compute_project_file("project-files/docker/node-1/data/regular.txt", p)
    assert not os.path.exists(os.path.join(node_dir, "data", "regular.txt"))
