#
# Copyright (C) 2026 GNS3 Technologies Inc.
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
from types import SimpleNamespace

import pytest

from gns3server.config import Config
from gns3server.controller.controller_error import ControllerError, ControllerNotFoundError

pytestmark = pytest.mark.asyncio


class FakeCompute:
    """
    A minimal stand-in for a remote compute, answering image list queries
    from a canned payload and recording every query it receives.
    """

    def __init__(self, compute_id="compute1", remote=None, fail_paths=()):
        self.id = compute_id
        self.connected = True
        self.remote = remote or {"qemu": [], "iou": [], "dynamips": []}
        self.fail_paths = tuple(fail_paths)
        self.queries = []

    async def http_query(self, method, path, data=None, params=None, **kwargs):
        self.queries.append((method, path))
        if method == "GET":
            image_type = path.split("/")[1]
            return SimpleNamespace(json=self.remote.get(image_type, []))
        if path in self.fail_paths:
            raise ControllerError(f"compute refused {path}")
        return SimpleNamespace(json={})


def _write_controller_image(image_type_directory: str, filename: str) -> str:
    directory = os.path.join(Config.instance().settings.Server.images_path, image_type_directory)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, filename)
    with open(path, "wb") as f:
        f.write(b"\x00" * 8)
    return path


@pytest.fixture
def clean_controller(controller):
    """
    The controller fixture resets the Controller singleton before the
    test; drop the state mutated during the test afterwards, so it cannot
    leak into tests that do not reset the singleton.
    """

    yield controller
    controller._computes = {}
    controller._pending_docker_image_deletions = {}


@pytest.fixture
def capture_notifications(clean_controller, monkeypatch):
    events = []
    monkeypatch.setattr(
        clean_controller.notification, "controller_emit", lambda event, data: events.append((event, data))
    )
    return events


class TestComputeImageReconciliation:
    async def test_reconcile_deletes_images_not_in_authority(self, clean_controller, capture_notifications) -> None:
        _write_controller_image("QEMU", "keep.qcow2")
        compute = FakeCompute(
            remote={
                "qemu": [
                    {"path": "keep.qcow2", "filename": "keep.qcow2"},
                    {"path": "garbage.qcow2", "filename": "garbage.qcow2"},
                ]
            }
        )

        await clean_controller._reconcile_compute_images(compute)

        assert ("DELETE", "/qemu/images/garbage.qcow2") in compute.queries
        assert ("DELETE", "/qemu/images/keep.qcow2") not in compute.queries
        reconciled = [data for event, data in capture_notifications if event == "compute.images.reconciled"]
        assert reconciled == [
            {"compute_id": "compute1", "deleted": ["garbage.qcow2"], "skipped": [], "failed": [], "types_failed": []}
        ]

    async def test_reconcile_skips_referenced_image(self, clean_controller, monkeypatch, capture_notifications) -> None:
        # the controller does not have the image anymore, but a project or
        # template still references it: the compute copy may be the last
        # one surviving, so it is reported instead of deleted
        monkeypatch.setattr(clean_controller, "collect_referenced_image_filenames", lambda: {"lastcopy.qcow2"})
        compute = FakeCompute(remote={"qemu": [{"path": "lastcopy.qcow2", "filename": "lastcopy.qcow2"}]})

        await clean_controller._reconcile_compute_images(compute)

        assert compute.queries == [("GET", "/qemu/images"), ("GET", "/iou/images"), ("GET", "/dynamips/images")]
        reconciled = [data for event, data in capture_notifications if event == "compute.images.reconciled"]
        assert reconciled[0]["skipped"] == ["lastcopy.qcow2"]
        assert reconciled[0]["deleted"] == []

    async def test_reconcile_deletes_when_authority_is_empty(self, clean_controller, capture_notifications) -> None:
        # the controller genuinely holds no image of this type (it deleted
        # its last one, say): every compute copy is a stray and follows the
        # authority. The unmounted-image-root hazard is covered by the
        # images directory existence check, and the reference guard still
        # protects images a project or template needs.
        compute = FakeCompute(remote={"qemu": [{"path": "stranded.qcow2", "filename": "stranded.qcow2"}]})

        await clean_controller._reconcile_compute_images(compute)

        assert ("DELETE", "/qemu/images/stranded.qcow2") in compute.queries
        reconciled = [data for event, data in capture_notifications if event == "compute.images.reconciled"]
        assert reconciled[0]["deleted"] == ["stranded.qcow2"]
        assert reconciled[0]["skipped"] == []
        assert reconciled[0]["types_failed"] == []

    async def test_reconcile_skipped_when_controller_images_directory_missing(
        self, clean_controller, monkeypatch
    ) -> None:
        monkeypatch.setattr(Config.instance().settings.Server, "images_path", "/nonexistent/images-dir-for-tests")
        compute = FakeCompute(remote={"qemu": [{"path": "anything.qcow2", "filename": "anything.qcow2"}]})

        await clean_controller._reconcile_compute_images(compute)

        assert compute.queries == []

    async def test_reconcile_records_failures(self, clean_controller, capture_notifications) -> None:
        _write_controller_image("QEMU", "keep.qcow2")
        compute = FakeCompute(
            remote={
                "qemu": [
                    {"path": "keep.qcow2", "filename": "keep.qcow2"},
                    {"path": "broken.qcow2", "filename": "broken.qcow2"},
                ]
            },
            fail_paths=("/qemu/images/broken.qcow2",),
        )

        await clean_controller._reconcile_compute_images(compute)

        reconciled = [data for event, data in capture_notifications if event == "compute.images.reconciled"]
        assert reconciled[0]["failed"] == [
            {"image": "broken.qcow2", "reason": "compute refused /qemu/images/broken.qcow2"}
        ]

    async def test_on_compute_connected_skips_local(self, clean_controller) -> None:
        assert clean_controller.on_compute_connected(SimpleNamespace(id="local")) is None

    async def test_on_compute_connected_runs_reconciliation(self, clean_controller) -> None:
        _write_controller_image("QEMU", "keep.qcow2")
        compute = FakeCompute(remote={"qemu": [{"path": "keep.qcow2", "filename": "keep.qcow2"}]})
        task = clean_controller.on_compute_connected(compute)
        assert task is not None
        await task
        assert ("GET", "/qemu/images") in compute.queries


class TestPendingDockerImageDeletions:
    async def test_delivered_on_connect(self, clean_controller, capture_notifications) -> None:
        clean_controller.queue_docker_image_deletion("compute1", "nginx:latest", False)
        compute = FakeCompute()

        await clean_controller.deliver_pending_docker_image_deletions(compute)

        assert ("DELETE", "/docker/images/nginx:latest") in compute.queries
        assert clean_controller._pending_docker_image_deletions.get("compute1") in (None, [])
        deleted = [data for event, data in capture_notifications if event == "docker.image.deleted"]
        assert deleted == [
            {
                "compute_id": "compute1",
                "image": "nginx:latest",
                "referenced_by_templates": [],
                "referenced_by_projects": [],
                "deferred": True,
            }
        ]

    async def test_failed_delivery_stays_queued(self, clean_controller) -> None:
        clean_controller.queue_docker_image_deletion("compute1", "nginx:latest", False)
        compute = FakeCompute(fail_paths=("/docker/images/nginx:latest",))

        await clean_controller.deliver_pending_docker_image_deletions(compute)

        assert clean_controller._pending_docker_image_deletions["compute1"] == [
            {"image": "nginx:latest", "force": False}
        ]

    async def test_already_gone_image_is_dropped(self, clean_controller) -> None:
        clean_controller.queue_docker_image_deletion("compute1", "nginx:latest", False)

        class GoneCompute(FakeCompute):
            async def http_query(self, method, path, data=None, params=None, **kwargs):
                self.queries.append((method, path))
                raise ControllerNotFoundError(f"{path} not found")

        compute = GoneCompute()
        await clean_controller.deliver_pending_docker_image_deletions(compute)
        assert clean_controller._pending_docker_image_deletions.get("compute1") in (None, [])

    async def test_queue_deduplicates_entries(self, clean_controller) -> None:
        clean_controller.queue_docker_image_deletion("compute1", "nginx:latest", False)
        clean_controller.queue_docker_image_deletion("compute1", "nginx:latest", True)
        assert clean_controller._pending_docker_image_deletions["compute1"] == [
            {"image": "nginx:latest", "force": False}
        ]


class TestDockerImageDeletionPropagation:
    async def test_propagates_to_other_connected_computes(self, clean_controller) -> None:
        origin = FakeCompute("local")
        target = FakeCompute("compute1")
        other = FakeCompute("compute2")
        clean_controller._computes = {"local": origin, "compute1": target, "compute2": other}

        results = await clean_controller.propagate_docker_image_deletion("local", "gns3/frr:latest", False)

        assert origin.queries == []  # the origin is not its own target
        assert ("DELETE", "/docker/images/gns3/frr:latest") in target.queries
        assert ("DELETE", "/docker/images/gns3/frr:latest") in other.queries
        assert [r["compute_id"] for r in results] == ["compute1", "compute2"]
        assert all(r["status"] == "deleted" for r in results)

    async def test_skips_target_referenced_by_project_unless_forced(self, clean_controller, monkeypatch) -> None:
        compute = FakeCompute("compute1")
        clean_controller._computes = {"compute1": compute}
        monkeypatch.setattr(
            clean_controller,
            "find_projects_using_docker_image",
            lambda compute_id, image: ["Guarded project"],
        )

        results = await clean_controller.propagate_docker_image_deletion("local", "gns3/guarded:1", False)

        assert compute.queries == []
        assert results == [
            {
                "compute_id": "compute1",
                "image": "gns3/guarded:1",
                "status": "skipped",
                "referenced_by_projects": ["Guarded project"],
            }
        ]

        results = await clean_controller.propagate_docker_image_deletion("local", "gns3/guarded:1", True)

        assert ("DELETE", "/docker/images/gns3/guarded:1") in compute.queries
        assert results[0]["status"] == "deleted"

    async def test_offline_target_is_queued(self, clean_controller) -> None:
        offline = FakeCompute("compute1")
        offline.connected = False
        clean_controller._computes = {"compute1": offline}

        results = await clean_controller.propagate_docker_image_deletion("local", "gns3/offline:2", False)

        assert offline.queries == []
        assert results == [{"compute_id": "compute1", "image": "gns3/offline:2", "status": "queued"}]
        assert clean_controller._pending_docker_image_deletions["compute1"] == [
            {"image": "gns3/offline:2", "force": False}
        ]

    async def test_connection_failure_is_queued_and_conflict_is_reported(self, clean_controller) -> None:
        from gns3server.controller.controller_error import ComputeError

        flaky = FakeCompute("compute1", fail_paths=("/docker/images/gns3/conflict:1",))

        class ConnectionLostCompute(FakeCompute):
            async def http_query(self, method, path, data=None, params=None, **kwargs):
                self.queries.append((method, path))
                raise ComputeError("connection lost")

        lost = ConnectionLostCompute("compute2")
        clean_controller._computes = {"compute1": flaky, "compute2": lost}

        results = await clean_controller.propagate_docker_image_deletion("local", "gns3/conflict:1", False)

        by_compute = {r["compute_id"]: r for r in results}
        assert by_compute["compute1"]["status"] == "failed"
        assert by_compute["compute2"]["status"] == "queued"
        assert clean_controller._pending_docker_image_deletions["compute2"] == [
            {"image": "gns3/conflict:1", "force": False}
        ]
