#!/usr/bin/env python
#
# Copyright (C) 2021 GNS3 Technologies Inc.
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

import hashlib
import json
import os
import uuid

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from gns3server.compute.qemu import Qemu
from gns3server.controller import Controller
from gns3server.controller.controller_error import ControllerError, ControllerNotFoundError
from gns3server.db.repositories.images import ImagesRepository
from gns3server.db.repositories.templates import TemplatesRepository
from gns3server.services import image_prune_token_store
from tests.utils import AsyncioMagicMock, asyncio_patch

pytestmark = pytest.mark.asyncio


@pytest.fixture
def iou_32_bit_image(tmpdir) -> str:
    """
    Create a fake IOU image on disk
    """

    path = os.path.join(tmpdir, "iou_32bit.bin")
    with open(path, "wb+") as f:
        f.write(b"\x7fELF\x01\x01\x01")
    return path


@pytest.fixture
def iou_64_bit_image(tmpdir) -> str:
    """
    Create a fake IOU image on disk
    """

    path = os.path.join(tmpdir, "iou_64bit.bin")
    with open(path, "wb+") as f:
        f.write(b"\x7fELF\x02\x01\x01")
    return path


@pytest.fixture
def ios_image(tmpdir) -> str:
    """
    Create a fake IOS image on disk
    """

    path = os.path.join(tmpdir, "ios_image.bin")
    with open(path, "wb+") as f:
        f.write(b"\x7fELF\x01\x02\x01")
    return path


@pytest.fixture
def qcow2_image(tmpdir) -> str:
    """
    Create a fake Qemu qcow2 image on disk
    """

    path = os.path.join(tmpdir, "image.qcow2")
    with open(path, "wb+") as f:
        f.write(b"QFI\xfb\x00\x00\x00")
    return path


@pytest.fixture
def invalid_image(tmpdir) -> str:
    """
    Create a fake invalid image on disk
    """

    path = os.path.join(tmpdir, "invalid_image.bin")
    with open(path, "wb+") as f:
        f.write(b"\x01\x01\x01\x01")
    return path


@pytest.fixture
def empty_image(tmpdir) -> str:
    """
    Create a fake empty image on disk
    """

    path = os.path.join(tmpdir, "empty_image.bin")
    with open(path, "wb+") as f:
        f.write(b"")
    return path


class TestImageRoutes:
    async def test_create_image(self, app: FastAPI, client: AsyncClient, images_dir) -> None:

        async def create_disk(path, options):
            with open(path, "wb") as f:
                f.write(b"QFI\xfb\x00\x00\x00")

        Qemu.instance().create_disk_image = AsyncioMagicMock(side_effect=create_disk)
        path = os.path.join(os.path.join(images_dir, "QEMU", "new_image.qcow2"))
        image_name = os.path.basename(path)
        response = await client.post(
            app.url_path_for("create_qemu_image", image_path=image_name), json={"format": "qcow2", "size": 30}
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert os.path.isfile(path)

    @pytest.mark.parametrize(
        "image_type, fixture_name, valid_request",
        (
            ("iou", "iou_32_bit_image", True),
            ("iou", "iou_64_bit_image", True),
            ("iou", "invalid_image", False),
            ("ios", "ios_image", True),
            ("ios", "invalid_image", False),
            ("qemu", "qcow2_image", True),
            ("qemu", "empty_image", False),
        ),
    )
    async def test_upload_image(
        self,
        app: FastAPI,
        client: AsyncClient,
        images_dir: str,
        image_type: str,
        fixture_name: str,
        valid_request: bool,
        request,
    ) -> None:

        image_path = request.getfixturevalue(fixture_name)
        image_name = os.path.basename(image_path)
        image_checksum = hashlib.md5()
        with open(image_path, "rb") as f:
            image_data = f.read()
        image_checksum.update(image_data)

        response = await client.post(app.url_path_for("upload_image", image_path=image_name), content=image_data)

        if valid_request:
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["filename"] == image_name
            assert response.json()["checksum"] == image_checksum.hexdigest()
            assert os.path.exists(os.path.join(images_dir, image_type.upper(), image_name))
        else:
            assert response.status_code != status.HTTP_201_CREATED

    async def test_image_list(self, app: FastAPI, client: AsyncClient) -> None:

        response = await client.get(app.url_path_for("get_images"))
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == 5  # 4 valid images uploaded before + 1 created

    async def test_image_list_filter_by_name(self, app: FastAPI, client: AsyncClient, qcow2_image: str) -> None:

        image_name = os.path.basename(qcow2_image)
        response = await client.get(app.url_path_for("get_images"), params={"name": image_name})
        assert response.status_code == status.HTTP_200_OK
        assert [i["filename"] for i in response.json()] == [image_name]

        response = await client.get(app.url_path_for("get_images"), params={"name": image_name.upper()})
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

        response = await client.get(app.url_path_for("get_images"), params={"name": image_name, "image_type": "iou"})
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    async def test_image_get(self, app: FastAPI, client: AsyncClient, qcow2_image: str) -> None:

        image_name = os.path.basename(qcow2_image)
        response = await client.get(app.url_path_for("get_image", image_path=image_name))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["filename"] == image_name

    async def test_same_image_is_uploaded(self, app: FastAPI, client: AsyncClient, qcow2_image: str) -> None:

        with open(qcow2_image, "rb") as f:
            image_data = f.read()
        response = await client.post(app.url_path_for("upload_image", image_path="image1.qcow2"), content=image_data)
        assert response.status_code == status.HTTP_201_CREATED

        # same image with same name is uploaded again, it should return 409 Conflict
        response = await client.post(app.url_path_for("upload_image", image_path="image1.qcow2"), content=image_data)
        assert response.status_code == status.HTTP_409_CONFLICT

        # same image with different name but same checksum is uploaded again, it should return 409 Conflict
        response = await client.post(app.url_path_for("upload_image", image_path="image2.qcow2"), content=image_data)
        assert response.status_code == status.HTTP_409_CONFLICT

    async def test_image_delete(self, app: FastAPI, client: AsyncClient, qcow2_image: str) -> None:

        image_name = os.path.basename(qcow2_image)
        response = await client.delete(app.url_path_for("delete_image", image_path=image_name))
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_not_found_image(self, app: FastAPI, client: AsyncClient, qcow2_image: str) -> None:

        image_name = os.path.basename(qcow2_image)
        response = await client.get(app.url_path_for("get_image", image_path=image_name))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_image_deleted_on_disk(
        self, app: FastAPI, client: AsyncClient, images_dir: str, qcow2_image: str
    ) -> None:

        image_name = os.path.basename(qcow2_image)
        with open(qcow2_image, "rb") as f:
            image_data = f.read()
        response = await client.post(app.url_path_for("upload_image", image_path=image_name), content=image_data)
        assert response.status_code == status.HTTP_201_CREATED

        # a stale cached checksum sidecar must not survive the image
        checksum_path = os.path.join(images_dir, "QEMU", image_name + ".md5sum")
        with open(checksum_path, "w") as f:
            f.write("0" * 32)

        response = await client.delete(app.url_path_for("delete_image", image_path=image_name))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(os.path.join(images_dir, "QEMU", image_name))
        assert not os.path.exists(checksum_path)

    @pytest.mark.parametrize(
        "subdir, expected_result",
        (
            ("subdir", status.HTTP_201_CREATED),
            ("subdir2", status.HTTP_201_CREATED),
        ),
    )
    async def test_upload_image_subdir(
        self,
        app: FastAPI,
        client: AsyncClient,
        images_dir: str,
        qcow2_image: str,
        subdir: str,
        expected_result: int,
        db_session: AsyncSession,
    ) -> None:

        image_name = os.path.basename(qcow2_image)
        with open(qcow2_image, "rb") as f:
            image_data = f.read()
        image_path = os.path.join(subdir, image_name)
        response = await client.post(app.url_path_for("upload_image", image_path=image_path), content=image_data)
        assert response.status_code == expected_result

    async def test_image_delete_multiple_match(self, app: FastAPI, client: AsyncClient, qcow2_image: str) -> None:

        image_name = os.path.basename(qcow2_image)
        response = await client.delete(app.url_path_for("delete_image", image_path=image_name))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    async def test_image_get_multiple_match(self, app: FastAPI, client: AsyncClient, qcow2_image: str) -> None:

        image_name = os.path.basename(qcow2_image)
        response = await client.get(app.url_path_for("get_image", image_path=image_name))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    async def test_image_delete_with_subdir(self, app: FastAPI, client: AsyncClient, qcow2_image: str) -> None:

        image_name = os.path.basename(qcow2_image)
        image_path = os.path.join("subdir", image_name)
        response = await client.delete(app.url_path_for("delete_image", image_path=image_path))
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_prune_images(self, app: FastAPI, client: AsyncClient, db_session: AsyncSession) -> None:

        images_repo = ImagesRepository(db_session)
        images_in_db = await images_repo.get_images()
        assert len(images_in_db) != 0

        # the preview lists the candidates and mints the one-time token
        response = await client.post(app.url_path_for("prune_images_preview"))
        assert response.status_code == status.HTTP_200_OK
        preview = response.json()
        assert {image["filename"] for image in preview["images"]} == {image.filename for image in images_in_db}
        assert preview["prune_token"]
        assert preview["expires_at"]

        # pruning requires the previewed token: no token and a wrong token are rejected
        response = await client.delete(app.url_path_for("prune_images"))
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        response = await client.request("DELETE", app.url_path_for("prune_images"), json={"prune_token": "bogus"})
        assert response.status_code == status.HTTP_409_CONFLICT
        assert len(await images_repo.get_images()) == len(images_in_db)

        response = await client.request(
            "DELETE", app.url_path_for("prune_images"), json={"prune_token": preview["prune_token"]}
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()
        assert {image["filename"] for image in result["deleted"]} == {image.filename for image in images_in_db}
        assert result["skipped"] == []
        # these rows come from earlier tests whose per-test image files are
        # long gone: the stale catalog rows are purged, and zero bytes are
        # honestly reported as freed
        assert result["bytes_freed"] == 0
        assert len(await images_repo.get_images()) == 0

        # the token is single-use
        response = await client.request(
            "DELETE", app.url_path_for("prune_images"), json={"prune_token": preview["prune_token"]}
        )
        assert response.status_code == status.HTTP_409_CONFLICT

    @staticmethod
    async def _add_closed_project_with_node(controller: Controller, name: str, node: dict):
        """
        Register a closed project whose .gns3 contains a single node,
        mirroring how the controller picks up existing projects from disk.
        """

        project_dir = os.path.join(controller.projects_directory(), name)
        os.makedirs(project_dir)
        project_id = str(uuid.uuid4())
        topology = {
            "name": name,
            "project_id": project_id,
            "topology": {"computes": [], "links": [], "drawings": [], "nodes": [node]},
        }
        with open(os.path.join(project_dir, f"{name}.gns3"), "w+") as f:
            json.dump(topology, f)
        return await controller.add_project(
            project_id=project_id,
            name=name,
            path=project_dir,
            filename=f"{name}.gns3",
            status="closed",
        )

    async def test_image_delete_used_by_project(
        self,
        app: FastAPI,
        client: AsyncClient,
        controller: Controller,
        db_session: AsyncSession,
        tmpdir: str,
    ) -> None:
        """
        An image referenced by a node in a project must not be deleted,
        even when the project is closed and no template uses the image.
        """

        image_path = os.path.join(tmpdir, "used.qcow2")
        with open(image_path, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")

        images_repo = ImagesRepository(db_session)
        await images_repo.add_image("used.qcow2", "qemu", 42, image_path, "e342eb86c1229b6c154367a5476969b5", "md5")

        guarded_project = await self._add_closed_project_with_node(
            controller,
            "Guarded",
            {
                "node_id": str(uuid.uuid4()),
                "node_type": "qemu",
                "compute_id": "local",
                "name": "n1",
                "properties": {"hda_disk_image_backing_file": "used.qcow2"},
            },
        )

        response = await client.delete(app.url_path_for("delete_image", image_path="used.qcow2"))
        assert response.status_code == status.HTTP_409_CONFLICT
        assert "Guarded" in response.json()["message"]
        assert os.path.exists(image_path)

        # once no project uses it anymore the deletion goes through
        controller.remove_project(guarded_project)
        response = await client.delete(app.url_path_for("delete_image", image_path="used.qcow2"))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(image_path)

    async def test_prune_images_keeps_project_referenced(
        self,
        app: FastAPI,
        client: AsyncClient,
        controller: Controller,
        db_session: AsyncSession,
        tmpdir: str,
    ) -> None:
        """
        Pruning must keep images referenced by a project node while
        removing the unreferenced ones.
        """

        images_repo = ImagesRepository(db_session)
        for filename in ("used.qcow2", "unused.qcow2"):
            image_path = os.path.join(tmpdir, filename)
            with open(image_path, "wb+") as f:
                f.write(b"\x42\x42\x42\x42")
            await images_repo.add_image(filename, "qemu", 42, image_path, "e342eb86c1229b6c154367a5476969b5", "md5")

        await self._add_closed_project_with_node(
            controller,
            "Guarded",
            {
                "node_id": str(uuid.uuid4()),
                "node_type": "qemu",
                "compute_id": "local",
                "name": "n1",
                "properties": {"hda_disk_image_backing_file": "used.qcow2"},
            },
        )

        response = await client.post(app.url_path_for("prune_images_preview"))
        assert response.status_code == status.HTTP_200_OK
        preview = response.json()
        # the project-referenced image is not offered for deletion
        assert [image["filename"] for image in preview["images"]] == ["unused.qcow2"]

        response = await client.request(
            "DELETE", app.url_path_for("prune_images"), json={"prune_token": preview["prune_token"]}
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()
        assert [image["filename"] for image in result["deleted"]] == ["unused.qcow2"]
        # the file really existed in this test's image directory: its bytes
        # are reported, unlike stale rows whose files are already gone
        assert result["bytes_freed"] == 42

        assert await images_repo.get_image(os.path.join(tmpdir, "used.qcow2")) is not None
        assert os.path.exists(os.path.join(tmpdir, "used.qcow2"))
        assert await images_repo.get_image(os.path.join(tmpdir, "unused.qcow2")) is None
        assert not os.path.exists(os.path.join(tmpdir, "unused.qcow2"))

    async def test_prune_images_tolerates_vanished_confirmation(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, tmpdir: str
    ) -> None:
        """
        An image confirmed by a preview but deleted through another path
        before the prune is simply absent from the run: the confirmed set
        never resurrects files, and the prune still succeeds for the rest.
        """

        images_repo = ImagesRepository(db_session)
        for filename in ("kept.qcow2", "gone.qcow2"):
            image_path = os.path.join(tmpdir, filename)
            with open(image_path, "wb+") as f:
                f.write(b"\x42\x42\x42\x42")
            await images_repo.add_image(filename, "qemu", 42, image_path, "e342eb86c1229b6c154367a5476969b5", "md5")

        response = await client.post(app.url_path_for("prune_images_preview"))
        assert response.status_code == status.HTTP_200_OK
        preview = response.json()
        preview_names = [image["filename"] for image in preview["images"]]
        assert "kept.qcow2" in preview_names
        assert "gone.qcow2" in preview_names

        # 'gone.qcow2' disappears between the preview and the prune
        response = await client.delete(app.url_path_for("delete_image", image_path="gone.qcow2"))
        assert response.status_code == status.HTTP_204_NO_CONTENT

        response = await client.request(
            "DELETE", app.url_path_for("prune_images"), json={"prune_token": preview["prune_token"]}
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()
        deleted_names = [image["filename"] for image in result["deleted"]]
        assert "kept.qcow2" in deleted_names
        assert "gone.qcow2" not in deleted_names
        # the row was already gone, so the pre-deletion recheck never saw it
        assert result["skipped"] == []

    async def test_prune_images_skips_image_gained_template(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, tmpdir: str
    ) -> None:
        """
        An image that gained a template between the preview and the prune
        is skipped, not deleted.
        """

        images_repo = ImagesRepository(db_session)
        templates_repo = TemplatesRepository(db_session)
        image_path = os.path.join(tmpdir, "guarded.qcow2")
        with open(image_path, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")
        await images_repo.add_image("guarded.qcow2", "qemu", 42, image_path, "e342eb86c1229b6c154367a5476969b5", "md5")

        response = await client.post(app.url_path_for("prune_images_preview"))
        assert response.status_code == status.HTTP_200_OK
        preview = response.json()
        assert "guarded.qcow2" in [image["filename"] for image in preview["images"]]

        # the image gains a template after the preview
        template = await templates_repo.create_template("qemu", {"name": "Guarding template"})
        image_in_db = await images_repo.get_image(image_path)
        assert image_in_db is not None
        await templates_repo.add_image_to_template(template.template_id, image_in_db)

        response = await client.request(
            "DELETE", app.url_path_for("prune_images"), json={"prune_token": preview["prune_token"]}
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()
        assert "guarded.qcow2" not in [image["filename"] for image in result["deleted"]]
        # the template existed before the prune's snapshot query, so the
        # image is excluded there rather than reported in "skipped"
        assert await images_repo.get_image(image_path) is not None
        assert os.path.exists(image_path)

        # clean up: later tests in this file count templates and images
        await templates_repo.delete_template(template.template_id)
        response = await client.delete(app.url_path_for("delete_image", image_path="guarded.qcow2"))
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_prune_images_rejects_expired_token(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, tmpdir: str
    ) -> None:
        """
        A preview token whose TTL has passed is rejected and prunes nothing.
        """

        images_repo = ImagesRepository(db_session)
        image_path = os.path.join(tmpdir, "expire.qcow2")
        with open(image_path, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")
        await images_repo.add_image("expire.qcow2", "qemu", 42, image_path, "e342eb86c1229b6c154367a5476969b5", "md5")

        response = await client.post(app.url_path_for("prune_images_preview"))
        assert response.status_code == status.HTTP_200_OK
        preview = response.json()
        token = preview["prune_token"]
        assert "expire.qcow2" in [image["filename"] for image in preview["images"]]

        # simulate expiry: force the minted token's deadline into the past
        image_prune_token_store._tokens[token].expires_at = 0.0

        response = await client.request("DELETE", app.url_path_for("prune_images"), json={"prune_token": token})
        assert response.status_code == status.HTTP_409_CONFLICT
        assert os.path.exists(image_path)

    async def test_image_usage_fields(
        self, app: FastAPI, client: AsyncClient, controller: Controller, db_session: AsyncSession, tmpdir: str
    ) -> None:
        """
        The image list and single-image endpoints report how many templates
        use an image and whether any project references it.
        """

        images_repo = ImagesRepository(db_session)
        templates_repo = TemplatesRepository(db_session)
        image_path = os.path.join(tmpdir, "badged.qcow2")
        with open(image_path, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")
        await images_repo.add_image("badged.qcow2", "qemu", 42, image_path, "e342eb86c1229b6c154367a5476969b5", "md5")

        response = await client.get(app.url_path_for("get_images"))
        assert response.status_code == status.HTTP_200_OK
        entries = {image["filename"]: image for image in response.json()}
        assert entries["badged.qcow2"]["templates_count"] == 0
        assert entries["badged.qcow2"]["used_by_projects"] is False

        template = await templates_repo.create_template("qemu", {"name": "Badging template"})
        image_in_db = await images_repo.get_image(image_path)
        assert image_in_db is not None
        await templates_repo.add_image_to_template(template.template_id, image_in_db)

        badged_project = await self._add_closed_project_with_node(
            controller,
            "Badged",
            {
                "node_id": str(uuid.uuid4()),
                "node_type": "qemu",
                "compute_id": "local",
                "name": "n1",
                "properties": {"hda_disk_image_backing_file": "badged.qcow2"},
            },
        )

        response = await client.get(app.url_path_for("get_images"))
        entries = {image["filename"]: image for image in response.json()}
        assert entries["badged.qcow2"]["templates_count"] == 1
        assert entries["badged.qcow2"]["used_by_projects"] is True

        response = await client.get(app.url_path_for("get_image", image_path="badged.qcow2"))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["templates_count"] == 1
        assert response.json()["used_by_projects"] is True

        # clean up: later tests in this file count templates and images
        await templates_repo.delete_template(template.template_id)
        controller.remove_project(badged_project)
        response = await client.delete(app.url_path_for("delete_image", image_path="badged.qcow2"))
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_image_upload_create_appliance(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, controller: Controller
    ) -> None:

        await controller.appliance_manager.install_builtin_appliances()
        controller.appliance_manager.load_appliances()  # make sure appliances are loaded
        image_path = "tests/resources/empty30G.qcow2"
        image_name = os.path.basename(image_path)
        with open(image_path, "rb") as f:
            image_data = f.read()
        response = await client.post(
            app.url_path_for("upload_image", image_path=image_name),
            params={"install_appliances": "true"},
            content=image_data,
        )
        assert response.status_code == status.HTTP_201_CREATED

        templates_repo = TemplatesRepository(db_session)
        templates = await templates_repo.get_templates()
        assert len(templates) == 1
        assert templates[0].name == "Empty VM"
        assert templates[0].version == "30G"
        await templates_repo.delete_template(templates[0].template_id)

    async def test_install_all(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, controller: Controller
    ) -> None:

        image_path = "tests/resources/empty100G.qcow2"
        image_name = os.path.basename(image_path)
        with open(image_path, "rb") as f:
            image_data = f.read()
        response = await client.post(app.url_path_for("upload_image", image_path=image_name), content=image_data)
        assert response.status_code == status.HTTP_201_CREATED

        controller.appliance_manager.load_appliances()  # make sure appliances are loaded
        with asyncio_patch("gns3server.api.routes.controller.images.get_builtin_disks", return_value=[]) as mock:
            response = await client.post(app.url_path_for("install_images"))
            assert mock.called
            assert response.status_code == status.HTTP_200_OK
            created = response.json()["created"]
            assert len(created) == 1
            assert created[0]["name"] == "Empty VM"
            assert created[0]["version"] == "100G"

        templates_repo = TemplatesRepository(db_session)
        templates = await templates_repo.get_templates()
        assert len(templates) == 1
        assert templates[0].name == "Empty VM"
        assert templates[0].version == "100G"
        await templates_repo.delete_template(templates[0].template_id)

    async def test_install_all_skips_existing_template_name(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, controller: Controller
    ) -> None:
        # two images matching two versions of the same appliance must not
        # produce two templates with the same name
        #
        # earlier tests in this class uploaded the same filenames from different
        # (function-scoped) images directories; drop those stale rows so the
        # install route only sees this test's uploads
        images_repo = ImagesRepository(db_session)
        for image_name in ("empty30G.qcow2", "empty100G.qcow2"):
            await images_repo.delete_image(image_name)
        for image_path in ("tests/resources/empty30G.qcow2", "tests/resources/empty100G.qcow2"):
            with open(image_path, "rb") as f:
                image_data = f.read()
            response = await client.post(
                app.url_path_for("upload_image", image_path=os.path.basename(image_path)), content=image_data
            )
            assert response.status_code == status.HTTP_201_CREATED

        controller.appliance_manager.load_appliances()  # make sure appliances are loaded
        with asyncio_patch("gns3server.api.routes.controller.images.get_builtin_disks", return_value=[]):
            response = await client.post(app.url_path_for("install_images"))
            assert response.status_code == status.HTTP_200_OK

        manifest = response.json()
        assert len(manifest["created"]) == 1
        assert manifest["created"][0]["name"] == "Empty VM"
        assert any("already exists" in skipped["reason"] for skipped in manifest["skipped"])

        templates_repo = TemplatesRepository(db_session)
        templates = await templates_repo.get_templates()
        assert len(templates) == 1
        assert templates[0].name == "Empty VM"
        await templates_repo.delete_template(templates[0].template_id)


class TestIsoImages:
    async def test_iso_uploads_can_be_used_together_in_a_template(self, app, client, config, images_dir):
        config.settings.Server.allow_raw_images = False
        references = []
        for index, name in enumerate(("installer.ISO", "drivers.iso")):
            content = bytes(16 * 2048) + b"\x01CD001\x01" + bytes([index]) * 2041
            response = await client.post(
                app.url_path_for("upload_image", image_path=name),
                params={"subdirectory": "installers"} if index == 0 else {},
                content=content,
            )
            assert response.status_code == status.HTTP_201_CREATED, response.text
            assert response.json()["image_type"] == "qemu"
            relative = "installers/" + name if index == 0 else name
            assert response.json()["path"] == os.path.join(images_dir, "QEMU", relative)
            assert response.json()["reference"] == relative
            assert Qemu.instance().get_abs_image_path(relative) == response.json()["path"]
            references.append(relative)

        response = await client.post(
            app.url_path_for("create_template"),
            json={
                "name": "Windows installer with drivers",
                "template_type": "qemu",
                "compute_id": "local",
                "cdrom_image": references[0],
                "cdrom2_image": references[1],
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.text
        template_id = response.json()["template_id"]
        response = await client.get(app.url_path_for("get_template", template_id=template_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["cdrom_image"] == references[0]
        assert response.json()["cdrom2_image"] == references[1]


class FakeRemoteCompute:
    """
    A minimal stand-in for a registered remote compute, recording the
    queries it receives.
    """

    def __init__(self, compute_id, connected=True):
        self.id = compute_id
        self.connected = connected
        self.queries = []

    async def http_query(self, method, path, data=None, params=None, **kwargs):
        self.queries.append({"method": method, "path": path, "params": params})
        if path.endswith("missing-on-compute.qcow2"):
            raise ControllerNotFoundError(f"{path} not found")
        if path.endswith("broken-on-compute.qcow2"):
            raise ControllerError("compute exploded")
        return None


@pytest.fixture
def isolated_controller(controller):
    """
    The controller fixture resets the Controller singleton before the
    test; drop the computes injected during the test afterwards, so they
    cannot leak into tests that do not reset the singleton.
    """

    yield controller
    controller._computes = {}


class TestImageDeletionPropagation:
    async def _upload_qcow2(self, app, client, image_name):
        # distinct content per image: identical checksums are refused as duplicates
        image_data = b"QFI\xfb\x00\x00\x00" + image_name.encode()
        response = await client.post(app.url_path_for("upload_image", image_path=image_name), content=image_data)
        assert response.status_code == status.HTTP_201_CREATED

    async def test_image_delete_propagates_to_connected_computes(
        self, app, client, images_dir, monkeypatch, isolated_controller
    ) -> None:

        image_name = "propagate-me.qcow2"
        await self._upload_qcow2(app, client, image_name)

        controller = isolated_controller
        compute1 = FakeRemoteCompute("compute1")
        compute2 = FakeRemoteCompute("compute2", connected=False)
        controller._computes["compute1"] = compute1
        controller._computes["compute2"] = compute2
        events = []
        monkeypatch.setattr(
            controller.notification, "controller_emit", lambda event, data: events.append((event, data))
        )

        response = await client.delete(app.url_path_for("delete_image", image_path=image_name))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        # only the connected compute is asked, under the image's relative path
        assert compute1.queries == [{"method": "DELETE", "path": f"/qemu/images/{image_name}", "params": None}]
        assert compute2.queries == []
        assert [
            (event, data["image_type"], data["computes"]) for event, data in events if event == "image.deleted"
        ] == [("image.deleted", "qemu", [{"compute_id": "compute1", "image": image_name, "status": "deleted"}])]

    async def test_image_delete_propagates_ios_type_to_dynamips_route(
        self, app, client, images_dir, monkeypatch, isolated_controller
    ) -> None:
        """
        The image catalog stores Dynamips images with the "ios" type, but
        the compute route is /dynamips/images: the propagation must target
        the dynamips route, not echo the catalog type.
        """

        image_name = "c3725-propagate.image"
        image_data = b"\x7fELF\x01\x02\x01" + b"0" * 4
        response = await client.post(app.url_path_for("upload_image", image_path=image_name), content=image_data)
        assert response.status_code == status.HTTP_201_CREATED

        controller = isolated_controller
        compute = FakeRemoteCompute("compute1")
        controller._computes["compute1"] = compute

        response = await client.delete(app.url_path_for("delete_image", image_path=image_name))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert {"method": "DELETE", "path": f"/dynamips/images/{image_name}", "params": None} in compute.queries
        assert not any(query["path"].startswith("/ios/") for query in compute.queries)

    async def test_image_delete_propagation_reports_missing_and_failed(
        self, app, client, images_dir, monkeypatch, isolated_controller
    ) -> None:

        await self._upload_qcow2(app, client, "missing-on-compute.qcow2")
        await self._upload_qcow2(app, client, "broken-on-compute.qcow2")

        controller = isolated_controller
        compute = FakeRemoteCompute("compute1")
        controller._computes["compute1"] = compute
        monkeypatch.setattr(
            controller.notification, "controller_emit", lambda event, data: events.append((event, data))
        )
        events = []

        response = await client.delete(app.url_path_for("delete_image", image_path="missing-on-compute.qcow2"))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        response = await client.delete(app.url_path_for("delete_image", image_path="broken-on-compute.qcow2"))
        assert response.status_code == status.HTTP_204_NO_CONTENT

        statuses = {data["image"]: data["computes"][0]["status"] for event, data in events if event == "image.deleted"}
        assert statuses == {"missing-on-compute.qcow2": "missing", "broken-on-compute.qcow2": "failed"}
        assert statuses  # both deletions were reported
        failed = next(
            data["computes"][0]
            for event, data in events
            if event == "image.deleted" and data["image"] == "broken-on-compute.qcow2"
        )
        assert "compute exploded" in failed["error"]

    async def test_prune_propagates_deletions(self, app, client, images_dir, monkeypatch, isolated_controller) -> None:

        await self._upload_qcow2(app, client, "prune-propagate.qcow2")
        controller = isolated_controller
        compute = FakeRemoteCompute("compute1")
        controller._computes["compute1"] = compute
        monkeypatch.setattr(
            controller.notification, "controller_emit", lambda event, data: events.append((event, data))
        )
        events = []

        response = await client.post(app.url_path_for("prune_images_preview"))
        assert response.status_code == status.HTTP_200_OK
        prune_token = response.json()["prune_token"]
        assert prune_token
        response = await client.request("DELETE", app.url_path_for("prune_images"), json={"prune_token": prune_token})
        assert response.status_code == status.HTTP_200_OK
        deleted_filenames = [candidate["filename"] for candidate in response.json()["deleted"]]
        assert "prune-propagate.qcow2" in deleted_filenames

        assert {"method": "DELETE", "path": "/qemu/images/prune-propagate.qcow2", "params": None} in compute.queries
        assert any(event == "image.deleted" and data["image"] == "prune-propagate.qcow2" for event, data in events)
