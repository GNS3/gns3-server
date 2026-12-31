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

import asyncio
import json
import os
import shutil
import socket
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from watchdog.events import (
    DirCreatedEvent,
    DirDeletedEvent,
    DirModifiedEvent,
    DirMovedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
)

from gns3server.controller import _ProjectsDirectoryEventHandler
from gns3server.controller.compute import Compute
from gns3server.controller.controller_error import ControllerError, ControllerNotFoundError
from gns3server.version import __version__
from tests.utils import AsyncioMagicMock, asyncio_patch

# def test_save(controller, controller_config_path):
#
#     controller.save()
#     assert os.path.exists(controller_config_path)
#     with open(controller_config_path) as f:
#         data = json.load(f)
#         assert data["version"] == __version__
#         assert data["iou_license"] == controller.iou_license
#         assert data["gns3vm"] == controller.gns3vm.asdict()
#
#
# def test_load_controller_settings(controller, controller_config_path):
#
#     controller.save()
#     with open(controller_config_path) as f:
#         data = json.load(f)
#     data["gns3vm"] = {"vmname": "Test VM"}
#     with open(controller_config_path, "w+") as f:
#         json.dump(data, f)
#     controller._load_controller_settings()
#     assert controller.gns3vm.settings["vmname"] == "Test VM"
#
#
# def test_load_controller_settings_with_no_computes_section(controller, controller_config_path):
#
#     controller.save()
#     with open(controller_config_path) as f:
#         data = json.load(f)
#     with open(controller_config_path, "w+") as f:
#         json.dump(data, f)
#     assert len(controller._load_controller_settings()) == 0
#
#
# def test_import_computes_1_x(controller, controller_config_path):
#     """
#     At first start the server should import the
#     computes from the gns3_gui 1.X
#     """
#
#     gns3_gui_conf = {
#         "Servers": {
#             "remote_servers": [
#                 {
#                     "host": "127.0.0.1",
#                     "password": "",
#                     "port": 3081,
#                     "protocol": "http",
#                     "url": "http://127.0.0.1:3081",
#                     "user": ""
#                 }
#             ]
#         }
#     }
#     config_dir = os.path.dirname(controller_config_path)
#     os.makedirs(config_dir, exist_ok=True)
#     with open(os.path.join(config_dir, "gns3_gui.conf"), "w+") as f:
#         json.dump(gns3_gui_conf, f)
#
#     controller._load_controller_settings()
#     for compute in controller.computes.values():
#         if compute.id != "local":
#             assert len(compute.id) == 36
#             assert compute.host == "127.0.0.1"
#             assert compute.port == 3081
#             assert compute.protocol == "http"
#             assert compute.name == "http://127.0.0.1:3081"
#             assert compute.user is None
#             assert compute.password is None


@pytest.mark.asyncio
async def test_load_projects(controller, projects_dir):

    controller.save()
    os.makedirs(os.path.join(projects_dir, "project1"))
    with open(os.path.join(projects_dir, "project1", "project1.gns3"), "w+") as f:
        f.write("")
    with asyncio_patch("gns3server.controller.Controller.load_project") as mock_load_project:
        await controller.load_projects()
    mock_load_project.assert_called_with(os.path.join(projects_dir, "project1", "project1.gns3"), load=False)


@pytest.mark.asyncio
async def test_load_projects_skip_unexpected_errors(controller, projects_dir):

    os.makedirs(os.path.join(projects_dir, "broken_project"))
    with open(os.path.join(projects_dir, "broken_project", "broken.gns3"), "w+") as f:
        f.write("")

    with asyncio_patch(
        "gns3server.controller.Controller.load_project", side_effect=Exception("boom")
    ) as mock_load_project:
        await controller.load_projects()
    mock_load_project.assert_called_with(os.path.join(projects_dir, "broken_project", "broken.gns3"), load=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ControllerError("invalid topology"), NotImplementedError("unsupported project")])
async def test_load_projects_logs_incompatible_project(controller, projects_dir, caplog, error):

    project_dir = os.path.join(projects_dir, "broken_project")
    os.makedirs(project_dir)
    project_file = os.path.join(project_dir, "broken.gns3")
    with open(project_file, "w") as f:
        f.write("")

    with asyncio_patch("gns3server.controller.Controller.load_project", side_effect=error):
        await controller.load_projects()

    assert f"Could not load project from '{project_file}': {error}" in caplog.text


def _write_topology_file(path, project_id, name):
    with open(path, "w+") as f:
        json.dump(
            {
                "name": name,
                "project_id": project_id,
                "version": __version__,
                "revision": 10,
                "type": "topology",
                "topology": {"computes": [], "drawings": [], "links": [], "nodes": []},
            },
            f,
        )


@pytest.mark.asyncio
async def test_invalid_legacy_topology_backup_does_not_schedule_rescan(controller, projects_dir, monkeypatch, caplog):

    project_dir = os.path.join(projects_dir, "legacy")
    os.makedirs(project_dir)
    project_file = os.path.join(project_dir, "legacy.gns3")
    _write_topology_file(project_file, str(uuid.uuid4()), "legacy")
    with open(project_file) as f:
        topology = json.load(f)
    topology["revision"] = 9
    topology["topology"]["nodes"] = [{"node_type": "virtualbox"}]
    with open(project_file, "w") as f:
        json.dump(topology, f)

    controller._notify_projects_directory_event = MagicMock()
    handler = _ProjectsDirectoryEventHandler(controller, projects_dir)
    copy = shutil.copy

    def copy_and_notify(src, dst):
        result = copy(src, dst)
        handler.on_modified(FileModifiedEvent(dst))
        handler.on_modified(DirModifiedEvent(project_dir))
        return result

    monkeypatch.setattr("gns3server.controller.topology.shutil.copy", copy_and_notify)
    await controller.load_projects()

    assert os.path.exists(project_file + ".backup9")
    with open(project_file) as f:
        assert json.load(f)["revision"] == 9
    assert "virtualbox" in caplog.text
    controller._notify_projects_directory_event.assert_not_called()


@pytest.mark.asyncio
async def test_project_with_an_unsupported_node_is_listed_but_not_opened(controller, projects_dir):

    project_file = Path(projects_dir, "old", "old.gns3")
    project_file.parent.mkdir()
    _write_topology_file(project_file, str(uuid.uuid4()), "old")
    project_file.write_text(project_file.read_text().replace('"nodes": []', '"nodes": [{"node_type": "vmware"}]'))

    await controller.load_projects()
    (project,) = controller.projects.values()
    with pytest.raises(ControllerError, match="'vmware' which is not supported"):
        await project.open()
    assert os.listdir(project.path) == ["old.gns3"]
    await project.delete()


def test_save_removes_iou_license_when_content_is_empty(controller, config):
    iourc_path = os.path.join(config.settings.Server.secrets_dir, "iou_license")
    with open(iourc_path, "w") as f:
        f.write("license")

    controller._vars_loaded = True
    controller._iou_license_settings = {"iourc_content": "", "license_check": False}
    controller.save()

    assert not os.path.exists(iourc_path)


@pytest.mark.asyncio
async def test_load_project_refuses_gns3_in_projects_directory(controller, projects_dir):
    """
    A .gns3 placed directly in the projects directory must not be
    loadable: its parent directory (the shared projects root) would become
    the project directory, and deleting that project would wipe every
    project on the controller.
    """

    topology_file = os.path.join(projects_dir, "root-level.gns3")
    _write_topology_file(topology_file, str(uuid.uuid4()), "root-level")

    with pytest.raises(ControllerError):
        await controller.load_project(topology_file)
    assert not controller._projects


@pytest.mark.asyncio
async def test_load_project_from_own_subdirectory(controller, projects_dir):
    """
    The normal layout — a .gns3 inside its own subdirectory — keeps
    loading, with the subdirectory as the project directory.
    """

    project_dir = os.path.join(projects_dir, "sub-project")
    os.makedirs(project_dir)
    topology_file = os.path.join(project_dir, "sub-project.gns3")
    _write_topology_file(topology_file, str(uuid.uuid4()), "sub-project")

    project = await controller.load_project(topology_file, load=False)
    assert project.path == project_dir


def test_projects_directory_event_handler_filters_events(controller):

    controller._notify_projects_directory_event = MagicMock()
    handler = _ProjectsDirectoryEventHandler(controller, "/projects")

    # Non-.gns3 file should be ignored
    handler.on_created(FileCreatedEvent("/projects/project1/README.txt"))
    assert controller._notify_projects_directory_event.call_count == 0

    # .gns3 file creation should trigger
    handler.on_created(FileCreatedEvent("/projects/project1/project1.gns3"))
    assert controller._notify_projects_directory_event.call_count == 1

    # Direct child directory creation should trigger
    handler.on_created(DirCreatedEvent("/projects/project1"))
    assert controller._notify_projects_directory_event.call_count == 2

    # Deep subdirectory creation should be ignored
    handler.on_created(DirCreatedEvent("/projects/project1/captures"))
    assert controller._notify_projects_directory_event.call_count == 2


@pytest.mark.parametrize(
    "method,event,expected",
    [
        ("on_modified", DirModifiedEvent("/projects/project1"), False),
        ("on_modified", FileModifiedEvent("/projects/project1/project1.gns3.backup9"), False),
        ("on_modified", FileModifiedEvent("/projects/project1/project1.gns3"), True),
        ("on_deleted", FileDeletedEvent("/projects/project1/project1.gns3"), True),
        ("on_moved", FileMovedEvent("/elsewhere/project1.gns3", "/projects/project1/project1.gns3"), True),
        ("on_deleted", DirDeletedEvent("/projects/project1"), True),
        ("on_moved", DirMovedEvent("/elsewhere/project1", "/projects/project1"), True),
        ("on_moved", DirMovedEvent("/projects/project1", "/elsewhere/project1"), True),
        ("on_deleted", DirDeletedEvent("/projects/project1/captures"), False),
    ],
)
def test_projects_directory_event_handler_changes(controller, method, event, expected):

    controller._notify_projects_directory_event = MagicMock()
    handler = _ProjectsDirectoryEventHandler(controller, "/projects")

    getattr(handler, method)(event)

    assert controller._notify_projects_directory_event.call_count == int(expected)


@pytest.mark.asyncio
async def test_schedule_projects_scan_is_debounced(controller):

    scan_called = asyncio.Event()

    async def _mark_scan_called(*args, **kwargs):
        scan_called.set()

    with asyncio_patch("gns3server.controller.Controller._scan_projects_directory") as mock_scan_projects:
        mock_scan_projects.side_effect = _mark_scan_called
        controller._projects_monitor_loop = asyncio.get_running_loop()
        controller._schedule_projects_scan(delay=0.01)
        controller._schedule_projects_scan(delay=0.01)
        await asyncio.wait_for(scan_called.wait(), timeout=1)
        assert mock_scan_projects.call_count == 1


@pytest.mark.asyncio
async def test_add_compute(controller):

    controller._notification = MagicMock()
    c = await controller.add_compute(compute_id="test1", connect=False)
    controller._notification.controller_emit.assert_called_with("compute.created", c.asdict())
    assert len(controller.computes) == 1
    await controller.add_compute(compute_id="test1", connect=False)
    controller._notification.controller_emit.assert_called_with("compute.updated", c.asdict())
    assert len(controller.computes) == 1
    await controller.add_compute(compute_id="test2", connect=False)
    assert len(controller.computes) == 2


@pytest.mark.asyncio
async def test_addDuplicateCompute(controller):

    controller._notification = MagicMock()
    c = await controller.add_compute(compute_id="test1", name="Test", connect=False)
    assert len(controller.computes) == 1
    with pytest.raises(ControllerError):
        await controller.add_compute(compute_id="test2", name="Test", connect=False)


@pytest.mark.asyncio
async def test_deleteComputeProjectOpened(controller, controller_config_path):
    """
    When you delete a compute the project using it are close
    """

    c = await controller.add_compute(compute_id="test1", connect=False)
    c.post = AsyncioMagicMock()
    assert len(controller.computes) == 1

    project1 = await controller.add_project(name="Test1")
    await project1.open()
    # We simulate that the project use this compute
    project1._project_created_on_compute.add(c)

    project2 = await controller.add_project(name="Test2")
    await project2.open()

    controller._notification = MagicMock()
    c._connected = True
    await controller.delete_compute("test1")
    assert len(controller.computes) == 0
    controller._notification.controller_emit.assert_called_with("compute.deleted", c.asdict())
    assert c.connected is False

    # Project 1 use this compute it should be close before deleting the compute
    assert project1.status == "closed"
    assert project2.status == "opened"


@pytest.mark.asyncio
async def test_getCompute(controller):

    compute = await controller.add_compute(compute_id="test1", connect=False)
    assert controller.get_compute("test1") == compute
    with pytest.raises(ControllerNotFoundError):
        assert controller.get_compute("dsdssd")


@pytest.mark.asyncio
async def test_has_compute(controller):

    await controller.add_compute(compute_id="test1", connect=False)
    assert controller.has_compute("test1")
    assert not controller.has_compute("test2")


@pytest.mark.asyncio
async def test_add_project(controller):

    uuid1 = str(uuid.uuid4())
    uuid2 = str(uuid.uuid4())
    await controller.add_project(project_id=uuid1, name="Test")
    assert len(controller.projects) == 1
    await controller.add_project(project_id=uuid1, name="Test")
    assert len(controller.projects) == 1
    await controller.add_project(project_id=uuid2, name="Test 2")
    assert len(controller.projects) == 2


@pytest.mark.asyncio
async def test_addDuplicateProject(controller):

    uuid1 = str(uuid.uuid4())
    uuid2 = str(uuid.uuid4())
    await controller.add_project(project_id=uuid1, name="Test")
    assert len(controller.projects) == 1
    with pytest.raises(ControllerError):
        await controller.add_project(project_id=uuid2, name="Test")


@pytest.mark.asyncio
async def test_remove_project(controller):

    uuid1 = str(uuid.uuid4())
    project1 = await controller.add_project(project_id=uuid1, name="Test")
    assert len(controller.projects) == 1
    controller.remove_project(project1)
    assert len(controller.projects) == 0


@pytest.mark.asyncio
async def test_addProject_with_compute(controller):

    uuid1 = str(uuid.uuid4())
    compute = Compute("test1", controller=MagicMock())
    compute.post = MagicMock()
    controller._computes = {"test1": compute}
    await controller.add_project(project_id=uuid1, name="Test")


@pytest.mark.asyncio
async def test_getProject(controller):

    uuid1 = str(uuid.uuid4())
    project = await controller.add_project(project_id=uuid1, name="Test")
    assert controller.get_project(uuid1) == project
    with pytest.raises(ControllerNotFoundError):
        assert controller.get_project("dsdssd")


@pytest.mark.asyncio
async def test_start(controller):

    # with asyncio_patch("gns3server.controller.compute.Compute.connect") as mock:
    with asyncio_patch("gns3server.controller.Controller._install_builtin_disks", return_value=[]):
        await controller.start()
    # assert mock.called
    assert len(controller.computes) == 1  # Local compute is created
    assert controller.computes["local"].name == f"{socket.gethostname()} (controller)"


@pytest.mark.asyncio
async def test_stop(controller):

    c = await controller.add_compute(compute_id="test1", connect=False)
    c._connected = True
    await controller.stop()
    assert c.connected is False


@pytest.mark.asyncio
async def test_get_free_project_name(controller):

    await controller.add_project(project_id=str(uuid.uuid4()), name="Test")
    assert controller.get_free_project_name("Test") == "Test-1"
    await controller.add_project(project_id=str(uuid.uuid4()), name="Test-1")
    assert controller.get_free_project_name("Test") == "Test-2"
    assert controller.get_free_project_name("Hello") == "Hello"


@pytest.mark.asyncio
async def test_install_base_configs(controller, config, tmpdir):

    config.settings.Server.configs_path = str(tmpdir)
    with open(str(tmpdir / "iou_l2_base_startup-config.txt"), "w+") as f:
        f.write("test")

    await controller._install_base_configs()
    assert os.path.exists(str(tmpdir / "iou_l3_base_startup-config.txt"))
    # the IOL docker base config ships with the server too (referenced by the
    # GNS3_IOL_STARTUP_CONFIG knob in the documented template)
    assert os.path.exists(str(tmpdir / "iol-xe-base.txt"))

    # Check is the file has not been overwritten
    with open(str(tmpdir / "iou_l2_base_startup-config.txt")) as f:
        assert f.read() == "test"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "builtin_disk",
    [
        "empty8G.qcow2",
        "empty10G.qcow2",
        "empty20G.qcow2",
        "empty30G.qcow2",
        "empty40G.qcow2",
        "empty50G.qcow2",
        "empty100G.qcow2",
        "empty150G.qcow2",
        "empty200G.qcow2",
        "empty250G.qcow2",
        "empty500G.qcow2",
        "empty1T.qcow2",
    ],
)
async def test_install_builtin_disks(controller, config, tmpdir, builtin_disk):

    config.settings.Server.images_path = str(tmpdir)
    await controller._install_builtin_disks()
    # we only install Qemu empty disks at this time
    assert os.path.exists(str(tmpdir / "QEMU" / builtin_disk))


@pytest.mark.asyncio
async def test_appliances(controller, config, tmpdir):

    my_appliance = {"name": "My Appliance", "status": "stable"}
    with open(str(tmpdir / "my_appliance.gns3a"), "w+") as f:
        json.dump(my_appliance, f)
    # A broken appliance
    my_appliance = {"name": "Broken"}
    with open(str(tmpdir / "my_appliance2.gns3a"), "w+") as f:
        json.dump(my_appliance, f)

    config.settings.Server.appliances_path = str(tmpdir)
    await controller.appliance_manager.install_builtin_appliances()
    controller.appliance_manager.load_appliances()
    assert len(controller.appliance_manager.appliances) > 0
    for appliance in controller.appliance_manager.appliances.values():
        assert appliance.asdict()["status"] != "broken"
    assert "Alpine Linux" in [c.asdict()["name"] for c in controller.appliance_manager.appliances.values()]
    assert "My Appliance" not in [c.asdict()["name"] for c in controller.appliance_manager.appliances.values()]

    for c in controller.appliance_manager.appliances.values():
        j = c.asdict()
        if j["name"] == "Alpine Linux":
            assert j["builtin"]


@pytest.mark.asyncio
async def test_autoidlepc(controller):

    controller._computes["local"] = AsyncioMagicMock()
    node_mock = AsyncioMagicMock()
    with asyncio_patch("gns3server.controller.Project.add_node", return_value=node_mock):
        await controller.autoidlepc("local", "c7200", "test.bin", 512)
    assert node_mock.dynamips_auto_idlepc.called
    assert len(controller.projects) == 0


@pytest.mark.asyncio
async def test_find_projects_using_template_and_images(controller):
    """
    The template/image usage checks must see nodes of opened projects
    (in-memory Node objects) as well as nodes of closed projects (raw
    node dicts read back from the .gns3 file).
    """

    compute = MagicMock()
    response = MagicMock()
    response.json = {"console": 2048}
    compute.post = AsyncioMagicMock(return_value=response)

    project1 = await controller.add_project(name="Test1")
    project2 = await controller.add_project(name="Test2")

    template_id = str(uuid.uuid4())
    await project1.add_node(
        compute,
        "n1",
        None,
        node_type="vpcs",
        template_id=template_id,
        properties={"hda_disk_image": "/tmp/images/disk.qcow2", "hda_disk_image_backing_file": "base.qcow2"},
    )
    await project2.add_node(compute, "n2", None, node_type="vpcs", properties={})

    # opened projects
    assert controller.find_projects_using_template(template_id) == ["Test1"]
    assert controller.find_projects_using_template(str(uuid.uuid4())) == []
    # image references are matched on file name whether stored as a bare
    # name or as an absolute path
    assert controller.find_projects_using_image("base.qcow2") == ["Test1"]
    assert controller.find_projects_using_image("disk.qcow2") == ["Test1"]
    assert controller.find_projects_using_image("unknown.qcow2") == []
    referenced = controller.collect_referenced_image_filenames()
    assert "base.qcow2" in referenced
    assert "disk.qcow2" in referenced

    # a second node from the same template in the same project must not
    # list the project twice
    await project1.add_node(
        compute,
        "n1-bis",
        None,
        node_type="vpcs",
        template_id=template_id,
        properties={},
    )
    assert controller.find_projects_using_template(template_id) == ["Test1"]

    # a second project using the same template and image must be listed too
    await project2.add_node(
        compute,
        "n2-bis",
        None,
        node_type="vpcs",
        template_id=template_id,
        properties={"hda_disk_image_backing_file": "base.qcow2"},
    )
    assert controller.find_projects_using_template(template_id) == ["Test1", "Test2"]
    assert controller.find_projects_using_image("base.qcow2") == ["Test1", "Test2"]
    assert controller.find_projects_using_image("disk.qcow2") == ["Test1"]

    # closed projects: same answers from the .gns3 file on disk
    await project1.close()
    await project2.close()
    assert controller.find_projects_using_template(template_id) == ["Test1", "Test2"]
    assert controller.find_projects_using_image("base.qcow2") == ["Test1", "Test2"]
    assert controller.find_projects_using_image("disk.qcow2") == ["Test1"]


@pytest.mark.asyncio
async def test_find_projects_skips_unreadable_topology(controller):
    """
    A project whose topology cannot be read must not break the usage checks.
    """

    compute = MagicMock()
    response = MagicMock()
    response.json = {"console": 2048}
    compute.post = AsyncioMagicMock(return_value=response)

    project = await controller.add_project(name="Broken")
    await project.add_node(
        compute,
        "n1",
        None,
        node_type="vpcs",
        template_id=str(uuid.uuid4()),
        properties={"hda_disk_image": "lost.qcow2"},
    )
    await project.close()
    os.remove(project.topology_file)

    assert controller.find_projects_using_template(str(uuid.uuid4())) == []
    assert controller.find_projects_using_image("lost.qcow2") == []
    assert controller.collect_referenced_image_filenames() == set()


@pytest.mark.asyncio
async def test_auto_open_continues_after_a_failing_project(controller):
    """
    One project that fails to open must not stop the auto-open loop:
    every project after it still opens.
    """

    failing = await controller.add_project(name="failing")
    healthy = await controller.add_project(name="healthy")
    failing.auto_open = True
    healthy.auto_open = True
    failing.open = AsyncioMagicMock(side_effect=ControllerError("cannot open"))
    healthy.open = AsyncioMagicMock()

    await controller._project_auto_open()

    assert failing.open.called
    assert healthy.open.called
