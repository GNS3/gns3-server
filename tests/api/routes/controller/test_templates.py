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

import json
import os
import unittest.mock
import uuid
from pathlib import Path
from typing import Optional

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from gns3server import schemas
from gns3server.api.routes.controller.dependencies.authentication import get_current_active_user
from gns3server.controller import Config, Controller
from gns3server.db.models import User
from gns3server.db.repositories.images import ImagesRepository
from gns3server.db.repositories.rbac import RbacRepository
from gns3server.db.repositories.templates import TemplatesRepository
from gns3server.db.repositories.users import UsersRepository
from gns3server.services import auth_service
from gns3server.services.authentication import DEFAULT_JWT_SECRET_KEY
from gns3server.services.templates import BUILTIN_TEMPLATES
from gns3server.utils.images import default_images_directory
from tests.utils import asyncio_patch

pytestmark = pytest.mark.asyncio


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
        return None


@pytest.fixture
def isolated_controller(controller):
    """
    The controller fixture resets the Controller singleton before the
    test; drop injected computes afterwards so they cannot leak into
    tests that do not reset the singleton.
    """

    yield controller
    controller._computes = {}


class TestTemplateRoutes:
    async def test_route_exist(self, app: FastAPI, client: AsyncClient) -> None:

        new_template = {
            "base_script_file": "vpcs_base_config.txt",
            "category": "guest",
            "console_auto_start": False,
            "console_type": "telnet",
            "default_name_format": "PC{0}",
            "name": "VPCS_TEST",
            "compute_id": "local",
            "symbol": ":/symbols/vpcs_guest.svg",
            "template_type": "vpcs",
            "tags": ["tag1", "tag2"],
        }

        response = await client.post(app.url_path_for("create_template"), json=new_template)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["template_id"] is not None

    async def test_template_list(self, app: FastAPI, client: AsyncClient) -> None:

        response = await client.get(app.url_path_for("get_templates"))
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) > 0

    @pytest.mark.parametrize(
        "tags, expected_match",
        (
            ([], True),
            (["tag1"], True),
            (["tag1", "tag2"], True),
            (["tag42"], False),
            (["tag1", "tag3"], False),
        ),
    )
    async def test_template_list_with_tags(
        self, app: FastAPI, client: AsyncClient, tags: list, expected_match: bool
    ) -> None:

        params = {"tags": tags}
        response = await client.get(app.url_path_for("get_templates"), params=params)
        assert response.status_code == status.HTTP_200_OK
        if expected_match:
            if not tags:
                assert len(response.json()) == 8
            else:
                assert response.json()[0]["name"] == "VPCS_TEST"
                assert len(response.json()) == 1
        else:
            assert len(response.json()) == 0

    @pytest.mark.parametrize(
        "name, tags, expected_names",
        (
            ("VPCS_TEST", None, ["VPCS_TEST"]),
            ("vpcs_test", None, []),
            ("missing", None, []),
            ("VPCS_TEST", ["tag1"], ["VPCS_TEST"]),
            ("VPCS_TEST", ["tag42"], []),
        ),
    )
    async def test_template_list_filter_by_name(
        self, app: FastAPI, client: AsyncClient, name: str, tags: Optional[list], expected_names: list
    ) -> None:

        params = {"name": name}
        if tags is not None:
            params["tags"] = tags
        response = await client.get(app.url_path_for("get_templates"), params=params)
        assert response.status_code == status.HTTP_200_OK
        assert [t["name"] for t in response.json()] == expected_names

    async def test_template_get(self, app: FastAPI, client: AsyncClient) -> None:

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "VPCS_TEST",
            "version": "1.0",
            "compute_id": "local",
            "template_type": "vpcs",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        response = await client.get(app.url_path_for("get_template", template_id=template_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["template_id"] == template_id

    async def test_template_create_same_name_and_version(
        self, app: FastAPI, client: AsyncClient, controller: Controller
    ) -> None:

        params = {"name": "VPCS_TEST", "version": "1.0", "compute_id": "local", "template_type": "vpcs"}

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_409_CONFLICT

    async def test_template_create_wrong_type(self, app: FastAPI, client: AsyncClient, controller: Controller) -> None:

        params = {
            "name": "VPCS_TEST",
            "version": "2.0",
            "compute_id": "local",
            "template_type": "invalid_template_type",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_422_UNPROCESSABLE_CONTENT)

    async def test_template_update(self, app: FastAPI, client: AsyncClient) -> None:

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "VPCS_TEST",
            "version": "3.0",
            "compute_id": "local",
            "template_type": "vpcs",
            "tags": ["tag1", "tag2"],
            "netmiko_device_type": "cisco_ios_telnet",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        response = await client.get(app.url_path_for("get_template", template_id=template_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["template_id"] == template_id
        assert response.json()["tags"] == ["tag1", "tag2"]
        assert response.json()["netmiko_device_type"] == "cisco_ios_telnet"

        params = {"name": "VPCS_TEST_RENAMED", "console_auto_start": True, "netmiko_device_type": "cisco_ios_telnet"}
        response = await client.put(app.url_path_for("update_template", template_id=template_id), json=params)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "VPCS_TEST_RENAMED"
        assert response.json()["netmiko_device_type"] == "cisco_ios_telnet"

        # the field can also be cleared with an empty string
        params = {"netmiko_device_type": ""}
        response = await client.put(app.url_path_for("update_template", template_id=template_id), json=params)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["netmiko_device_type"] == ""

    async def test_template_netmiko_device_type_rejected(self, app: FastAPI, client: AsyncClient) -> None:
        """
        Device types that cannot work over GNS3 console paths (e.g. SSH-only
        Netmiko types) are rejected on template creation and update, with an
        error listing the supported values.
        """

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "VPCS_TEST_NETMIKO_REJECTED",
            "compute_id": "local",
            "template_type": "vpcs",
            "netmiko_device_type": "fortinet",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "fortinet" in response.json()["message"]
        assert "cisco_ios_telnet" in response.json()["message"]

        # create a template to update, then try the unsupported value on update
        params = {
            "template_id": template_id,
            "name": "VPCS_TEST_NETMIKO_REJECTED",
            "compute_id": "local",
            "template_type": "vpcs",
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        params = {"netmiko_device_type": "fortinet"}
        response = await client.put(app.url_path_for("update_template", template_id=template_id), json=params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "fortinet" in response.json()["message"]

    @pytest.mark.parametrize(
        "device_type, stored",
        [
            ("arista_eos_telnet", "arista_eos_telnet"),
            # a stock telnet type is CAN-CONNECT over the console: kept even
            # without an executor module (execution fails cleanly at dispatch)
            ("nokia_sros_telnet", "nokia_sros_telnet"),
            # SSH-only types cannot drive a telnet console: dropped
            ("nokia_sros_ssh", None),
            # a configuration platform is not a Netmiko console type: dropped
            ("cisco_asa", None),
        ],
    )
    async def test_appliance_template_netmiko_device_type(
        self, app: FastAPI, client: AsyncClient, device_type: str, stored: str
    ) -> None:
        """An appliance install never fails over its device type: console-capable types are kept, others dropped."""

        params = {
            "name": f"Appliance template {device_type}",
            "compute_id": "local",
            "template_type": "qemu",
            "netmiko_device_type": device_type,
            "appliance_metadata": {"vendor_name": "Test vendor"},
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["netmiko_device_type"] == stored

    async def test_template_appliance_metadata_roundtrip(self, app: FastAPI, client: AsyncClient) -> None:
        """
        Appliance metadata persists with the template: create, read back,
        and replace on update. Unknown fields are kept (extra=allow) so that
        future appliance registry fields do not vanish.
        """

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "VPCS_METADATA",
            "compute_id": "local",
            "template_type": "vpcs",
            "appliance_metadata": {
                "vendor_name": "Test vendor",
                "default_username": "admin",
                "future_field": "kept",
            },
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        metadata = response.json()["appliance_metadata"]
        assert metadata["vendor_name"] == "Test vendor"
        assert metadata["default_username"] == "admin"
        assert metadata["future_field"] == "kept"

        # read back from the database
        response = await client.get(app.url_path_for("get_template", template_id=template_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["appliance_metadata"] == metadata

        # the metadata object is replaced as a whole on update
        params = {"appliance_metadata": {"default_username": "root"}}
        response = await client.put(app.url_path_for("update_template", template_id=template_id), json=params)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["appliance_metadata"] == {"default_username": "root"}

    async def test_template_delete(self, app: FastAPI, client: AsyncClient) -> None:

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "VPCS_TEST",
            "version": "4.0",
            "compute_id": "local",
            "template_type": "vpcs",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        response = await client.delete(app.url_path_for("delete_template", template_id=template_id))
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_template_delete_with_prune_images(
        self,
        app: FastAPI,
        client: AsyncClient,
        db_session: AsyncSession,
        tmpdir: str,
    ) -> None:

        image1 = os.path.join(tmpdir, "image1.qcow2")
        with open(image1, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")

        image2 = os.path.join(tmpdir, "image2.qcow2")
        with open(image2, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")

        images_repo = ImagesRepository(db_session)
        await images_repo.add_image("image1.qcow2", "qemu", 42, image1, "e342eb86c1229b6c154367a5476969b5", "md5")
        await images_repo.add_image("image2.qcow2", "qemu", 42, image2, "e342eb86c1229b6c154367a5476969b5", "md5")

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "QEMU_TEMPLATE",
            "compute_id": "local",
            "hda_disk_image": "image1.qcow2",
            "hdb_disk_image": "image2.qcow2",
            "template_type": "qemu",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        templates_repo = TemplatesRepository(db_session)
        images = await templates_repo.get_template_images(response.json().get("template_id"))
        assert len(images) == 2

        response = await client.delete(
            app.url_path_for("delete_template", template_id=template_id), params={"prune_images": True}
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT

        images = await images_repo.get_images()
        assert len(images) == 0

    async def test_template_delete_with_prune_images_propagates_to_computes(
        self,
        app: FastAPI,
        client: AsyncClient,
        db_session: AsyncSession,
        tmpdir: str,
        isolated_controller,
    ) -> None:
        """
        Images pruned with the template go through the same deletion
        semantics as the image manager: the checksum sidecar is removed and
        the connected computes are asked to delete their copies.
        """

        image1 = os.path.join(default_images_directory("qemu"), "image3.qcow2")
        os.makedirs(os.path.dirname(image1), exist_ok=True)
        with open(image1, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")
        with open(image1 + ".md5sum", "w") as f:
            f.write("0" * 32)

        images_repo = ImagesRepository(db_session)
        await images_repo.add_image("image3.qcow2", "qemu", 42, image1, "e342eb86c1229b6c154367a5476969b5", "md5")

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "QEMU_PRUNE_PROPAGATE",
            "compute_id": "local",
            "hda_disk_image": "image3.qcow2",
            "template_type": "qemu",
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        compute = FakeRemoteCompute("compute1")
        isolated_controller._computes["compute1"] = compute

        response = await client.delete(
            app.url_path_for("delete_template", template_id=template_id), params={"prune_images": True}
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(image1)
        # the cached checksum sidecar must not survive the image
        assert not os.path.exists(image1 + ".md5sum")
        assert {"method": "DELETE", "path": "/qemu/images/image3.qcow2", "params": None} in compute.queries

    async def test_template_delete_with_prune_images_skips_out_of_root_propagation(
        self,
        app: FastAPI,
        client: AsyncClient,
        db_session: AsyncSession,
        tmpdir: str,
        isolated_controller,
    ) -> None:
        """
        An image stored outside the images directory cannot be addressed on
        a compute without risking a basename collision with a different,
        live image: the pruning deletes it locally but its propagation is
        skipped.
        """

        image1 = os.path.join(tmpdir, "image4.qcow2")
        with open(image1, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")

        images_repo = ImagesRepository(db_session)
        await images_repo.add_image("image4.qcow2", "qemu", 42, image1, "e342eb86c1229b6c154367a5476969b5", "md5")

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "QEMU_PRUNE_OUT_OF_ROOT",
            "compute_id": "local",
            "hda_disk_image": "image4.qcow2",
            "template_type": "qemu",
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        compute = FakeRemoteCompute("compute1")
        isolated_controller._computes["compute1"] = compute

        response = await client.delete(
            app.url_path_for("delete_template", template_id=template_id), params={"prune_images": True}
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(image1)  # deleted locally
        assert compute.queries == []  # but not propagated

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
        # an explicit project_id marks this as an existing on-disk project
        # (same path load_project takes at startup)
        return await controller.add_project(
            project_id=project_id,
            name=name,
            path=project_dir,
            filename=f"{name}.gns3",
            status="closed",
        )

    async def test_template_delete_used_by_project(
        self,
        app: FastAPI,
        client: AsyncClient,
        controller: Controller,
    ) -> None:
        """
        A template referenced by a node in a project must not be deleted,
        even when the project is closed.
        """

        template_id = str(uuid.uuid4())
        params = {"template_id": template_id, "name": "VPCS_GUARDED", "compute_id": "local", "template_type": "vpcs"}

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        guarded_project = await self._add_closed_project_with_node(
            controller,
            "Guarded",
            {
                "node_id": str(uuid.uuid4()),
                "node_type": "vpcs",
                "compute_id": "local",
                "name": "n1",
                "template_id": template_id,
                "properties": {},
            },
        )

        response = await client.delete(app.url_path_for("delete_template", template_id=template_id))
        assert response.status_code == status.HTTP_409_CONFLICT
        assert "Guarded" in response.json()["message"]

        # the template survived the refused deletion
        response = await client.get(app.url_path_for("get_template", template_id=template_id))
        assert response.status_code == status.HTTP_200_OK

        # once no project uses it anymore the deletion goes through
        controller.remove_project(guarded_project)
        response = await client.delete(app.url_path_for("delete_template", template_id=template_id))
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_template_delete_with_prune_images_used_by_project(
        self,
        app: FastAPI,
        client: AsyncClient,
        controller: Controller,
        db_session: AsyncSession,
        tmpdir: str,
    ) -> None:
        """
        Pruning an image still referenced by a project node must be refused
        before any mutation: the template and the image file both survive.
        """

        image_path = os.path.join(tmpdir, "used.qcow2")
        with open(image_path, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")

        images_repo = ImagesRepository(db_session)
        await images_repo.add_image("used.qcow2", "qemu", 42, image_path, "e342eb86c1229b6c154367a5476969b5", "md5")

        template_id = str(uuid.uuid4())
        params = {
            "template_id": template_id,
            "name": "QEMU_GUARDED",
            "compute_id": "local",
            "hda_disk_image": "used.qcow2",
            "template_type": "qemu",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        # the node references the image but not the template: the template
        # check passes, the image check must still refuse the prune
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

        response = await client.delete(
            app.url_path_for("delete_template", template_id=template_id), params={"prune_images": True}
        )
        assert response.status_code == status.HTTP_409_CONFLICT
        assert "Guarded" in response.json()["message"]

        # neither the template nor the image file was touched
        response = await client.get(app.url_path_for("get_template", template_id=template_id))
        assert response.status_code == status.HTTP_200_OK
        assert os.path.exists(image_path)

        controller.remove_project(guarded_project)
        response = await client.delete(
            app.url_path_for("delete_template", template_id=template_id), params={"prune_images": True}
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(image_path)
        assert await images_repo.get_image(image_path) is None

    # async def test_create_node_from_template(self, controller_api, controller, project):
    #
    #     id = str(uuid.uuid4())
    #     controller.template_manager._templates = {id: Template(id, {
    #         "template_type": "qemu",
    #         "category": 0,
    #         "name": "test",
    #         "symbol": "guest.svg",
    #         "default_name_format": "{name}-{0}",
    #         "compute_id": "example.com"
    #     })}
    #     with asyncio_patch("gns3server.controller.project.Project.add_node_from_template", return_value={"name": "test", "node_type": "qemu", "compute_id": "example.com"}) as mock:
    #         response = await client.post("/projects/{}/templates/{}".format(project.id, id), {
    #             "x": 42,
    #             "y": 12
    #         })
    #     mock.assert_called_with(id, x=42, y=12, compute_id=None)
    #     assert response.status_code == status.HTTP_201_CREATED

    async def test_get_base_config(self, app: FastAPI, client: AsyncClient):

        async def mock_get_current_active_user():
            return schemas.User(username="admin", user_id=uuid.uuid4(), is_superadmin=True, is_active=True)

        app.dependency_overrides[get_current_active_user] = mock_get_current_active_user
        try:
            create_resp = await client.post(
                app.url_path_for("create_template"),
                json={"name": "TEST", "compute_id": "local", "template_type": "vpcs"},
            )

            assert create_resp.status_code == 201
            template_id = create_resp.json()["template_id"]

            await client.put(
                app.url_path_for("update_base_config", template_id=template_id, filename="test.txt"),
                json={"content": "hello"},
            )

            response = await client.get(
                app.url_path_for("get_base_config", template_id=template_id, filename="test.txt")
            )

            assert response.status_code == 200
            assert response.json()["content"] == "hello"
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

    async def test_update_base_config(self, app: FastAPI, client: AsyncClient):

        async def mock_get_current_active_user():
            return schemas.User(username="admin", user_id=uuid.uuid4(), is_superadmin=True, is_active=True)

        app.dependency_overrides[get_current_active_user] = mock_get_current_active_user
        try:
            template_name = f"TEST_UPDATE_{uuid.uuid4().hex[:8]}"
            create_resp = await client.post(
                app.url_path_for("create_template"),
                json={"name": template_name, "compute_id": "local", "template_type": "vpcs"},
            )
            assert create_resp.status_code == 201
            template_id = create_resp.json()["template_id"]

            payload = {"content": "hello world"}
            response = await client.put(
                app.url_path_for("update_base_config", template_id=template_id, filename="test.txt"), json=payload
            )

            assert response.status_code == 200
            assert response.json()["content"] == "hello world"
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

    async def test_update_base_config_missing_content(self, app: FastAPI, client: AsyncClient):

        async def mock_get_current_active_user():
            return schemas.User(username="admin", user_id=uuid.uuid4(), is_superadmin=True, is_active=True)

        app.dependency_overrides[get_current_active_user] = mock_get_current_active_user
        try:
            template_name = f"TEST_MISSING_{uuid.uuid4().hex[:8]}"
            create_resp = await client.post(
                app.url_path_for("create_template"),
                json={"name": template_name, "compute_id": "local", "template_type": "vpcs"},
            )
            assert create_resp.status_code == 201
            template_id = create_resp.json()["template_id"]

            response = await client.put(
                app.url_path_for("update_base_config", template_id=template_id, filename="test.txt"), json={}
            )

            assert response.status_code in (400, 422)
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

    async def test_base_config_template_not_found(self, app: FastAPI, client: AsyncClient):
        response = await client.get(
            app.url_path_for("get_base_config", template_id=str(uuid.uuid4()), filename="x.txt")
        )

        assert response.status_code == 404

    async def test_list_base_configs(self, app: FastAPI, client: AsyncClient):

        async def mock_get_current_active_user():
            return schemas.User(username="admin", user_id=uuid.uuid4(), is_superadmin=True, is_active=True)

        app.dependency_overrides[get_current_active_user] = mock_get_current_active_user
        try:
            template_name = f"TEST_LIST_{uuid.uuid4().hex[:8]}"
            create_resp = await client.post(
                app.url_path_for("create_template"),
                json={"name": template_name, "compute_id": "local", "template_type": "vpcs"},
            )
            assert create_resp.status_code == 201
            template_id = create_resp.json()["template_id"]

            await client.put(
                app.url_path_for("update_base_config", template_id=template_id, filename="config1.txt"),
                json={"content": "file1"},
            )
            await client.put(
                app.url_path_for("update_base_config", template_id=template_id, filename="config2.txt"),
                json={"content": "file2"},
            )

            response = await client.get(app.url_path_for("list_base_configs", template_id=template_id))

            assert response.status_code == 200
            filenames = [item["filename"] for item in response.json()]
            assert "config1.txt" in filenames
            assert "config2.txt" in filenames
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)


class TestDuplicateTemplates:
    async def test_template_duplicate(self, app: FastAPI, client: AsyncClient, controller: Controller) -> None:

        template_id = str(uuid.uuid4())
        params = {"template_id": template_id, "name": "VPCS_TEST", "compute_id": "local", "template_type": "vpcs"}

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        response = await client.post(app.url_path_for("duplicate_template", template_id=template_id))
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["template_id"] != template_id
        params.pop("template_id")
        for param, value in params.items():
            assert response.json()[param] == value

        response = await client.get(app.url_path_for("get_templates"))
        assert len(response.json()) == 9  # includes builtin templates

    async def test_template_duplicate_invalid_template_id(
        self, app: FastAPI, client: AsyncClient, controller: Controller
    ) -> None:

        template_id = str(uuid.uuid4())
        response = await client.post(app.url_path_for("duplicate_template", template_id=template_id))
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestBuiltinTemplates:
    async def test_list_builtin_templates(self, app: FastAPI, client: AsyncClient, controller: Controller) -> None:

        response = await client.get(app.url_path_for("get_templates"))
        assert len(response.json()) == 7  # there currently are 7 built-in templates

    async def test_get_builtin_template(self, app: FastAPI, client: AsyncClient, controller: Controller) -> None:

        template_id = str(BUILTIN_TEMPLATES[0]["template_id"])  # take the first built-in template
        response = await client.get(app.url_path_for("get_template", template_id=template_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["template_id"] == template_id

    async def test_update_builtin_template(self, app: FastAPI, client: AsyncClient, controller: Controller) -> None:

        template_id = str(BUILTIN_TEMPLATES[0]["template_id"])  # take the first built-in template
        params = {"name": "RENAME_BUILTIN_TEMPLATE"}
        response = await client.put(app.url_path_for("update_template", template_id=template_id), json=params)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_duplicate_builtin_template(self, app: FastAPI, client: AsyncClient, controller: Controller) -> None:

        template_id = str(BUILTIN_TEMPLATES[0]["template_id"])  # take the first built-in template
        response = await client.post(app.url_path_for("duplicate_template", template_id=template_id))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_delete_builtin_template(self, app: FastAPI, client: AsyncClient, controller: Controller) -> None:

        template_id = str(BUILTIN_TEMPLATES[0]["template_id"])  # take the first built-in template
        response = await client.delete(app.url_path_for("delete_template", template_id=template_id))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_list_builtin_templates_not_enabled(
        self, app: FastAPI, client: AsyncClient, controller: Controller
    ) -> None:

        config = Config.instance()
        config.settings.Server.enable_builtin_templates = False
        response = await client.get(app.url_path_for("get_templates"))
        assert not response.json()


class TestDynamipsTemplate:
    async def test_c7200_dynamips_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c7200 template",
            "platform": "c7200",
            "compute_id": "local",
            "image": "c7200-adventerprisek9-mz.124-24.T5.image",
            "template_type": "dynamips",
        }

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "template_type": "dynamips",
                "auto_delete_disks": False,
                "builtin": False,
                "category": "router",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "default_name_format": "R{0}",
                "disk0": 0,
                "disk1": 0,
                "exec_area": 64,
                "idlemax": 500,
                "idlepc": "",
                "idlesleep": 30,
                "image": "c7200-adventerprisek9-mz.124-24.T5.image",
                "mac_addr": "",
                "midplane": "vxr",
                "mmap": True,
                "name": "Cisco c7200 template",
                "npe": "npe-400",
                "nvram": 512,
                "platform": "c7200",
                "private_config": "",
                "ram": 512,
                "sparsemem": True,
                "startup_config": "ios_base_startup-config.txt",
                "symbol": unittest.mock.ANY,
                "system_id": "FTX0945W0MY",
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value

    async def test_c3745_dynamips_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c3745 template",
            "platform": "c3745",
            "compute_id": "local",
            "image": "c3745-adventerprisek9-mz.124-25d.image",
            "template_type": "dynamips",
        }

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "template_type": "dynamips",
                "auto_delete_disks": False,
                "builtin": False,
                "category": "router",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "default_name_format": "R{0}",
                "disk0": 0,
                "disk1": 0,
                "exec_area": 64,
                "idlemax": 500,
                "idlepc": "",
                "idlesleep": 30,
                "image": "c3745-adventerprisek9-mz.124-25d.image",
                "mac_addr": "",
                "mmap": True,
                "name": "Cisco c3745 template",
                "iomem": 5,
                "nvram": 256,
                "platform": "c3745",
                "private_config": "",
                "ram": 256,
                "sparsemem": True,
                "startup_config": "ios_base_startup-config.txt",
                "symbol": unittest.mock.ANY,
                "system_id": "FTX0945W0MY",
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value

    async def test_c3725_dynamips_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c3725 template",
            "platform": "c3725",
            "compute_id": "local",
            "image": "c3725-adventerprisek9-mz.124-25d.image",
            "template_type": "dynamips",
        }

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "template_type": "dynamips",
                "auto_delete_disks": False,
                "builtin": False,
                "category": "router",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "default_name_format": "R{0}",
                "disk0": 0,
                "disk1": 0,
                "exec_area": 64,
                "idlemax": 500,
                "idlepc": "",
                "idlesleep": 30,
                "image": "c3725-adventerprisek9-mz.124-25d.image",
                "mac_addr": "",
                "mmap": True,
                "name": "Cisco c3725 template",
                "iomem": 5,
                "nvram": 256,
                "platform": "c3725",
                "private_config": "",
                "ram": 128,
                "sparsemem": True,
                "startup_config": "ios_base_startup-config.txt",
                "symbol": unittest.mock.ANY,
                "system_id": "FTX0945W0MY",
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value

    async def test_c3600_dynamips_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c3600 template",
            "platform": "c3600",
            "chassis": "3660",
            "compute_id": "local",
            "image": "c3660-a3jk9s-mz.124-25d.image",
            "template_type": "dynamips",
        }

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "template_type": "dynamips",
                "auto_delete_disks": False,
                "builtin": False,
                "category": "router",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "default_name_format": "R{0}",
                "disk0": 0,
                "disk1": 0,
                "exec_area": 64,
                "idlemax": 500,
                "idlepc": "",
                "idlesleep": 30,
                "image": "c3660-a3jk9s-mz.124-25d.image",
                "mac_addr": "",
                "mmap": True,
                "name": "Cisco c3600 template",
                "iomem": 5,
                "nvram": 128,
                "platform": "c3600",
                "chassis": "3660",
                "private_config": "",
                "ram": 192,
                "sparsemem": True,
                "startup_config": "ios_base_startup-config.txt",
                "symbol": unittest.mock.ANY,
                "system_id": "FTX0945W0MY",
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value

    async def test_c3600_dynamips_template_create_wrong_chassis(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c3600 template with wrong chassis",
            "platform": "c3600",
            "chassis": "3650",
            "compute_id": "local",
            "image": "c3660-a3jk9s-mz.124-25d.image",
            "template_type": "dynamips",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    async def test_c2691_dynamips_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c2691 template",
            "platform": "c2691",
            "compute_id": "local",
            "image": "c2691-adventerprisek9-mz.124-25d.image",
            "template_type": "dynamips",
        }

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "template_type": "dynamips",
                "auto_delete_disks": False,
                "builtin": False,
                "category": "router",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "default_name_format": "R{0}",
                "disk0": 0,
                "disk1": 0,
                "exec_area": 64,
                "idlemax": 500,
                "idlepc": "",
                "idlesleep": 30,
                "image": "c2691-adventerprisek9-mz.124-25d.image",
                "mac_addr": "",
                "mmap": True,
                "name": "Cisco c2691 template",
                "iomem": 5,
                "nvram": 256,
                "platform": "c2691",
                "private_config": "",
                "ram": 192,
                "sparsemem": True,
                "startup_config": "ios_base_startup-config.txt",
                "symbol": unittest.mock.ANY,
                "system_id": "FTX0945W0MY",
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value

    async def test_c2600_dynamips_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c2600 template",
            "platform": "c2600",
            "chassis": "2651XM",
            "compute_id": "local",
            "image": "c2600-adventerprisek9-mz.124-25d.image",
            "template_type": "dynamips",
        }

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "template_type": "dynamips",
                "auto_delete_disks": False,
                "builtin": False,
                "category": "router",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "default_name_format": "R{0}",
                "disk0": 0,
                "disk1": 0,
                "exec_area": 64,
                "idlemax": 500,
                "idlepc": "",
                "idlesleep": 30,
                "image": "c2600-adventerprisek9-mz.124-25d.image",
                "mac_addr": "",
                "mmap": True,
                "name": "Cisco c2600 template",
                "iomem": 15,
                "nvram": 128,
                "platform": "c2600",
                "chassis": "2651XM",
                "private_config": "",
                "ram": 160,
                "sparsemem": True,
                "startup_config": "ios_base_startup-config.txt",
                "symbol": unittest.mock.ANY,
                "system_id": "FTX0945W0MY",
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value

    async def test_c2600_dynamips_template_create_wrong_chassis(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c2600 template with wrong chassis",
            "platform": "c2600",
            "chassis": "2660XM",
            "compute_id": "local",
            "image": "c2600-adventerprisek9-mz.124-25d.image",
            "template_type": "dynamips",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    async def test_c1700_dynamips_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c1700 template",
            "platform": "c1700",
            "chassis": "1760",
            "compute_id": "local",
            "image": "c1700-adventerprisek9-mz.124-25d.image",
            "template_type": "dynamips",
        }

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "template_type": "dynamips",
                "auto_delete_disks": False,
                "builtin": False,
                "category": "router",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "default_name_format": "R{0}",
                "disk0": 0,
                "disk1": 0,
                "exec_area": 64,
                "idlemax": 500,
                "idlepc": "",
                "idlesleep": 30,
                "image": "c1700-adventerprisek9-mz.124-25d.image",
                "mac_addr": "",
                "mmap": True,
                "name": "Cisco c1700 template",
                "iomem": 15,
                "nvram": 128,
                "platform": "c1700",
                "chassis": "1760",
                "private_config": "",
                "ram": 160,
                "sparsemem": False,
                "startup_config": "ios_base_startup-config.txt",
                "symbol": unittest.mock.ANY,
                "system_id": "FTX0945W0MY",
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value

    async def test_c1700_dynamips_template_create_wrong_chassis(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c1700 template with wrong chassis",
            "platform": "c1700",
            "chassis": "1770",
            "compute_id": "local",
            "image": "c1700-adventerprisek9-mz.124-25d.image",
            "template_type": "dynamips",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    async def test_dynamips_template_create_wrong_platform(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Cisco c3900 template",
            "platform": "c3900",
            "compute_id": "local",
            "image": "c3900-test.124-25d.image",
            "template_type": "dynamips",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestIOUTemplate:
    async def test_iou_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        image_path = str(Path("/path/to/i86bi_linux-ipbase-ms-12.4.bin"))
        params = {"name": "IOU template", "compute_id": "local", "path": image_path, "template_type": "iou"}

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "template_type": "iou",
                "builtin": False,
                "category": "router",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "default_name_format": "IOU{0}",
                "ethernet_adapters": 2,
                "name": "IOU template",
                "nvram": 256,
                "path": image_path,
                "private_config": "",
                "ram": 1024,
                "serial_adapters": 2,
                "startup_config": "iou_l3_base_startup-config.txt",
                "symbol": unittest.mock.ANY,
                "use_default_iou_values": False,
                "l1_keepalives": True,
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value


class TestDockerTemplate:
    async def test_docker_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Docker template",
            "compute_id": "local",
            "image": "gns3/endhost:latest",
            "template_type": "docker",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["template_id"] is not None

        expected_response = {
            "adapters": 1,
            "template_type": "docker",
            "builtin": False,
            "category": "guest",
            "compute_id": "local",
            "console_auto_start": False,
            "console_http_path": "/",
            "console_http_port": 80,
            "console_resolution": "1024x768",
            "console_type": "telnet",
            "default_name_format": "{name}-{0}",
            "environment": "",
            "extra_hosts": "",
            "image": "gns3/endhost:latest",
            "name": "Docker template",
            "start_command": "",
            "symbol": unittest.mock.ANY,
            "custom_adapters": [],
        }

        for item, value in expected_response.items():
            assert response.json().get(item) == value

    async def test_docker_template_create_rejects_invalid_extra_hosts(self, app: FastAPI, client: AsyncClient) -> None:
        """
        extra_hosts entries must be 'hostname:IP' pairs with a real IPv4/IPv6
        address: GNS3 containers have no default Docker network, so special
        values such as 'host-gateway' cannot resolve to anything.
        """

        params = {
            "name": "Docker template bad hosts",
            "compute_id": "local",
            "image": "gns3/endhost:latest",
            "template_type": "docker",
            "extra_hosts": "host.docker.internal:host-gateway",
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "host-gateway" in response.text

    async def test_docker_template_create_with_ipv6_extra_hosts(self, app: FastAPI, client: AsyncClient) -> None:
        """IPv6 addresses (which contain colons themselves) are valid extra_hosts addresses."""

        params = {
            "name": "Docker template ipv6 hosts",
            "compute_id": "local",
            "image": "gns3/endhost:latest",
            "template_type": "docker",
            "extra_hosts": "test:2001:db8::1",
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["extra_hosts"] == "test:2001:db8::1"

    async def test_docker_template_update_rejects_invalid_extra_hosts(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Docker template hosts update",
            "compute_id": "local",
            "image": "gns3/endhost:latest",
            "template_type": "docker",
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        template_id = response.json()["template_id"]

        response = await client.put(
            app.url_path_for("update_template", template_id=template_id), json={"extra_hosts": "test:not-an-ip"}
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestQemuTemplate:
    async def test_startup_media_profile_persists_and_unknown_profiles_are_rejected(self, app, client):
        params = {
            "name": "Day-0 router",
            "compute_id": "local",
            "template_type": "qemu",
            "startup_media_profile": "cisco-c8000v-autonomous",
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["startup_media_profile"] == "cisco-c8000v-autonomous"
        template_id = response.json()["template_id"]
        url = app.url_path_for("get_template", template_id=template_id)
        assert (await client.get(url)).json()["startup_media_profile"] == "cisco-c8000v-autonomous"
        update = app.url_path_for("update_template", template_id=template_id)
        response = await client.put(update, json={"startup_media_profile": "no-such-profile"})
        assert response.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_422_UNPROCESSABLE_CONTENT)
        assert "startup_media_profile_unknown" in response.text
        assert (await client.get(url)).json()["startup_media_profile"] == "cisco-c8000v-autonomous"
        # An empty value switches back to console restore.
        response = await client.put(update, json={"startup_media_profile": ""})
        assert response.status_code == status.HTTP_200_OK
        assert (await client.get(url)).json()["startup_media_profile"] is None
        response = await client.post(
            app.url_path_for("create_template"),
            json={**params, "name": "Day-0 other", "startup_media_profile": "no-such-profile"},
        )
        assert response.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_422_UNPROCESSABLE_CONTENT)

    async def test_cdrom_interfaces_persist_on_template_update(self, app, client):
        params = {
            "name": "SATA installer",
            "compute_id": "local",
            "template_type": "qemu",
            "cdrom_interface": "sata",
            "cdrom2_interface": "sata",
        }
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        template_id = response.json()["template_id"]
        url = app.url_path_for("get_template", template_id=template_id)
        saved = (await client.get(url)).json()
        assert saved["cdrom_interface"] == saved["cdrom2_interface"] == "sata"
        response = await client.put(
            app.url_path_for("update_template", template_id=template_id), json={"cdrom_interface": "ide"}
        )
        assert response.status_code == status.HTTP_200_OK
        saved = (await client.get(url)).json()
        assert saved["cdrom_interface"] == "ide"
        assert saved["cdrom2_interface"] == "sata"

    async def test_qemu_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Qemu template",
            "compute_id": "local",
            "platform": "i386",
            "hda_disk_image": "IOSvL2-15.2.4.0.55E.qcow2",
            "ram": 512,
            "template_type": "qemu",
        }

        with asyncio_patch("gns3server.services.templates.TemplatesService._find_images", return_value=[]) as mock:
            response = await client.post(app.url_path_for("create_template"), json=params)
            assert mock.called
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["template_id"] is not None

            expected_response = {
                "adapter_type": "e1000",
                "adapters": 1,
                "template_type": "qemu",
                "bios_image": "",
                "boot_priority": "c",
                "builtin": False,
                "category": "guest",
                "cdrom_image": "",
                "compute_id": "local",
                "console_auto_start": False,
                "console_type": "telnet",
                "cpu_throttling": 0,
                "cpus": 1,
                "default_name_format": "{name}-{0}",
                "first_port_name": "",
                "hda_disk_image": "IOSvL2-15.2.4.0.55E.qcow2",
                "hda_disk_interface": "none",
                "hdb_disk_image": "",
                "hdb_disk_interface": "none",
                "hdc_disk_image": "",
                "hdc_disk_interface": "none",
                "hdd_disk_image": "",
                "hdd_disk_interface": "none",
                "initrd": "",
                "kernel_command_line": "",
                "kernel_image": "",
                "linked_clone": True,
                "mac_address": "",
                "name": "Qemu template",
                "on_close": "power_off",
                "options": "",
                "platform": "i386",
                "port_name_format": "Ethernet{0}",
                "port_segment_size": 0,
                "process_priority": "normal",
                "qemu_path": "",
                "ram": 512,
                "symbol": unittest.mock.ANY,
                "usage": "",
                "custom_adapters": [],
            }

            for item, value in expected_response.items():
                assert response.json().get(item) == value


class TestVPCSTemplate:
    async def test_vpcs_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"name": "VPCS template", "compute_id": "local", "template_type": "vpcs"}

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["template_id"] is not None

        expected_response = {
            "template_type": "vpcs",
            "base_script_file": "vpcs_base_config.txt",
            "builtin": False,
            "category": "guest",
            "compute_id": "local",
            "console_auto_start": False,
            "console_type": "telnet",
            "default_name_format": "PC{0}",
            "name": "VPCS template",
            "symbol": unittest.mock.ANY,
        }

        for item, value in expected_response.items():
            assert response.json().get(item) == value


class TestEthernetSwitchTemplate:
    async def test_ethernet_switch_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"name": "Ethernet switch template", "compute_id": "local", "template_type": "ethernet_switch"}

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["template_id"] is not None

        expected_response = {
            "template_type": "ethernet_switch",
            "builtin": False,
            "category": "switch",
            "compute_id": "local",
            "console_type": "none",
            "default_name_format": "Switch{0}",
            "name": "Ethernet switch template",
            "ports_mapping": [
                {"ethertype": "0x8100", "name": "Ethernet0", "port_number": 0, "type": "access", "vlan": 1},
                {"ethertype": "0x8100", "name": "Ethernet1", "port_number": 1, "type": "access", "vlan": 1},
                {"ethertype": "0x8100", "name": "Ethernet2", "port_number": 2, "type": "access", "vlan": 1},
                {"ethertype": "0x8100", "name": "Ethernet3", "port_number": 3, "type": "access", "vlan": 1},
                {"ethertype": "0x8100", "name": "Ethernet4", "port_number": 4, "type": "access", "vlan": 1},
                {"ethertype": "0x8100", "name": "Ethernet5", "port_number": 5, "type": "access", "vlan": 1},
                {"ethertype": "0x8100", "name": "Ethernet6", "port_number": 6, "type": "access", "vlan": 1},
                {"ethertype": "0x8100", "name": "Ethernet7", "port_number": 7, "type": "access", "vlan": 1},
            ],
            "symbol": unittest.mock.ANY,
        }

        for item, value in expected_response.items():
            assert response.json().get(item) == value


class TestHubTemplate:
    async def test_ethernet_hub_template_create(self, app: FastAPI, client: AsyncClient) -> None:
        params = {"name": "Ethernet hub template", "compute_id": "local", "template_type": "ethernet_hub"}

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["template_id"] is not None

        expected_response = {
            "ports_mapping": [
                {"port_number": 0, "name": "Ethernet0"},
                {"port_number": 1, "name": "Ethernet1"},
                {"port_number": 2, "name": "Ethernet2"},
                {"port_number": 3, "name": "Ethernet3"},
                {"port_number": 4, "name": "Ethernet4"},
                {"port_number": 5, "name": "Ethernet5"},
                {"port_number": 6, "name": "Ethernet6"},
                {"port_number": 7, "name": "Ethernet7"},
            ],
            "compute_id": "local",
            "name": "Ethernet hub template",
            "symbol": unittest.mock.ANY,
            "default_name_format": "Hub{0}",
            "template_type": "ethernet_hub",
            "category": "switch",
            "builtin": False,
        }

        for item, value in expected_response.items():
            assert response.json().get(item) == value


class TestCloudTemplate:
    async def test_cloud_template_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"name": "Cloud template", "compute_id": "local", "template_type": "cloud"}

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["template_id"] is not None

        expected_response = {
            "template_type": "cloud",
            "builtin": False,
            "category": "guest",
            "compute_id": "local",
            "default_name_format": "Cloud{0}",
            "name": "Cloud template",
            "ports_mapping": [],
            "symbol": unittest.mock.ANY,
            "remote_console_host": "127.0.0.1",
            "remote_console_port": 23,
            "remote_console_type": "none",
            "remote_console_http_path": "/",
        }

        for item, value in expected_response.items():
            assert response.json().get(item) == value


class TestImageAssociationWithTemplate:
    @pytest.mark.parametrize(
        "image_name, image_type, params",
        (
            (
                "c7200-adventerprisek9-mz.124-24.T5.image",
                "ios",
                {
                    "template_id": "6d85c8db-640f-4547-8955-bc132f7d7196",
                    "name": "Cisco c7200 template",
                    "platform": "c7200",
                    "compute_id": "local",
                    "image": "<replace_image>",
                    "template_type": "dynamips",
                },
            ),
            (
                "i86bi_linux-ipbase-ms-12.4.bin",
                "iou",
                {
                    "template_id": "0014185e-bdfe-454b-86cd-9009c23900c5",
                    "name": "IOU template",
                    "compute_id": "local",
                    "path": "<replace_image>",
                    "template_type": "iou",
                },
            ),
            (
                "image.qcow2",
                "qemu",
                {
                    "template_id": "97ef56a5-7ae4-4795-ad4c-e7dcdd745cff",
                    "name": "Qemu template",
                    "compute_id": "local",
                    "platform": "i386",
                    "hda_disk_image": "<replace_image>",
                    "hdb_disk_image": "<replace_image>",
                    "hdc_disk_image": "<replace_image>",
                    "hdd_disk_image": "<replace_image>",
                    "cdrom_image": "<replace_image>",
                    "kernel_image": "<replace_image>",
                    "bios_image": "<replace_image>",
                    "ram": 512,
                    "template_type": "qemu",
                },
            ),
        ),
    )
    async def test_template_create_with_images(
        self,
        app: FastAPI,
        client: AsyncClient,
        db_session: AsyncSession,
        tmpdir: str,
        image_name: str,
        image_type: str,
        params: dict,
    ) -> None:

        path = os.path.join(tmpdir, image_name)
        with open(path, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")
        images_repo = ImagesRepository(db_session)
        await images_repo.add_image(image_name, image_type, 42, path, "e342eb86c1229b6c154367a5476969b5", "md5")
        for key, value in params.items():
            if value == "<replace_image>":
                params[key] = image_name
        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED

        templates_repo = TemplatesRepository(db_session)
        db_template = await templates_repo.get_template(uuid.UUID(params["template_id"]))
        assert len(db_template.images) == 1
        assert db_template.images[0].filename == image_name

    @pytest.mark.parametrize(
        "image_name, image_type, template_id, params",
        (
            (
                "c7200-adventerprisek9-mz.155-2.XB.image",
                "ios",
                "6d85c8db-640f-4547-8955-bc132f7d7196",
                {
                    "image": "<replace_image>",
                },
            ),
            (
                "i86bi-linux-l2-adventerprisek9-15.2d.bin",
                "iou",
                "0014185e-bdfe-454b-86cd-9009c23900c5",
                {
                    "path": "<replace_image>",
                },
            ),
            (
                "new_image.qcow2",
                "qemu",
                "97ef56a5-7ae4-4795-ad4c-e7dcdd745cff",
                {
                    "hda_disk_image": "<replace_image>",
                    "hdb_disk_image": "<replace_image>",
                    "hdc_disk_image": "<replace_image>",
                    "hdd_disk_image": "<replace_image>",
                    "cdrom_image": "<replace_image>",
                    "kernel_image": "<replace_image>",
                    "bios_image": "<replace_image>",
                },
            ),
        ),
    )
    async def test_template_update_with_images(
        self,
        app: FastAPI,
        client: AsyncClient,
        db_session: AsyncSession,
        tmpdir: str,
        image_name: str,
        image_type: str,
        template_id: str,
        params: dict,
    ) -> None:

        path = os.path.join(tmpdir, image_name)
        with open(path, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")
        images_repo = ImagesRepository(db_session)
        await images_repo.add_image(image_name, image_type, 42, path, "e342eb86c1229b6c154367a5476969b5", "md5")

        for key, value in params.items():
            if value == "<replace_image>":
                params[key] = image_name
        response = await client.put(app.url_path_for("update_template", template_id=template_id), json=params)
        assert response.status_code == status.HTTP_200_OK

        templates_repo = TemplatesRepository(db_session)
        db_template = await templates_repo.get_template(uuid.UUID(template_id))
        assert len(db_template.images) == 1
        assert db_template.images[0].filename == image_name

    @pytest.mark.parametrize(
        "template_id, params",
        (
            (
                "6d85c8db-640f-4547-8955-bc132f7d7196",
                {
                    "image": "<remove_image>",
                },
            ),
            (
                "0014185e-bdfe-454b-86cd-9009c23900c5",
                {
                    "path": "<remove_image>",
                },
            ),
            (
                "97ef56a5-7ae4-4795-ad4c-e7dcdd745cff",
                {
                    "hda_disk_image": "<remove_image>",
                    "hdb_disk_image": "<remove_image>",
                    "hdc_disk_image": "<remove_image>",
                    "hdd_disk_image": "<remove_image>",
                    "cdrom_image": "<remove_image>",
                    "kernel_image": "<remove_image>",
                    "bios_image": "<remove_image>",
                },
            ),
        ),
    )
    async def test_remove_images_from_template(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, template_id: str, params: dict
    ) -> None:

        for key, value in params.items():
            if value == "<remove_image>":
                params[key] = ""
        response = await client.put(app.url_path_for("update_template", template_id=template_id), json=params)
        assert response.status_code == status.HTTP_200_OK

        templates_repo = TemplatesRepository(db_session)
        db_template = await templates_repo.get_template(uuid.UUID(template_id))
        assert len(db_template.images) == 0

    async def test_template_create_with_image_in_subdir(
        self,
        app: FastAPI,
        client: AsyncClient,
        db_session: AsyncSession,
        tmpdir: str,
    ) -> None:

        params = {
            "name": "Qemu template",
            "version": "1.0",
            "compute_id": "local",
            "platform": "i386",
            "hda_disk_image": "subdir/image.qcow2",
            "ram": 512,
            "template_type": "qemu",
        }

        path = os.path.join(tmpdir, "subdir", "image.qcow2")
        os.makedirs(os.path.dirname(path))
        with open(path, "wb+") as f:
            f.write(b"\x42\x42\x42\x42")
        images_repo = ImagesRepository(db_session)
        await images_repo.add_image("image.qcow2", "qemu", 42, path, "e342eb86c1229b6c154367a5476969b5", "md5")

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        template_id = response.json()["template_id"]

        templates_repo = TemplatesRepository(db_session)
        db_template = await templates_repo.get_template(template_id)
        assert len(db_template.images) == 1
        assert db_template.images[0].path.endswith("subdir/image.qcow2")

    async def test_template_create_with_non_existing_image(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "name": "Qemu template with non existing image",
            "compute_id": "local",
            "platform": "i386",
            "hda_disk_image": "unkown_image.qcow2",
            "ram": 512,
            "template_type": "qemu",
        }

        response = await client.post(app.url_path_for("create_template"), json=params)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("reference", ["Vendor/router.bin", "router.bin"])
    async def test_nested_template_resolves_image_in_correct_type_root(self, client, images_dir, db_session, reference):
        repository = ImagesRepository(db_session)
        # Insert the wrong type first, then a suffix collision below QEMU itself.
        for index, relative in enumerate([f"IOU/{reference}", f"QEMU/Other/{reference}", f"QEMU/{reference}"]):
            path = Path(images_dir) / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"image bytes")
            await repository.add_image(
                path.name, "iou" if index == 0 else "qemu", 11, str(path), str(index) * 32, "md5"
            )
        expected_path = str(Path(images_dir) / "QEMU" / reference)
        response = await client.post(
            "/v3/templates",
            json={
                "name": f"Nested QEMU {reference}",
                "template_type": "qemu",
                "compute_id": "local",
                "hda_disk_image": reference,
                "ram": 512,
            },
        )
        assert response.status_code == 201, response.text
        templates = TemplatesRepository(db_session)
        template = await templates.get_template(uuid.UUID(response.json()["template_id"]))
        assert [image.path for image in template.images] == [expected_path]
        # Updating removes the association for the same correctly resolved path.
        response = await client.put(f"/v3/templates/{template.template_id}", json={"hda_disk_image": ""})
        assert response.status_code == 200, response.text
        await db_session.refresh(template, ["images"])
        assert template.images == []

    async def test_update_removes_legacy_association_when_new_exact_path_exists(self, client, images_dir, db_session):
        repository = ImagesRepository(db_session)
        legacy_path = Path(images_dir) / "QEMU/Other/Vendor/router.qcow2"
        canonical_path = Path(images_dir) / "QEMU/Vendor/router.qcow2"
        for index, path in enumerate([legacy_path, canonical_path]):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"image bytes")
            await repository.add_image(path.name, "qemu", 11, str(path), str(index) * 32, "md5")
        response = await client.post(
            "/v3/templates",
            json={
                "name": "Legacy nested association",
                "template_type": "qemu",
                "compute_id": "local",
                "hda_disk_image": str(legacy_path),
                "ram": 512,
            },
        )
        assert response.status_code == 201, response.text
        templates = TemplatesRepository(db_session)
        template = await templates.get_template(uuid.UUID(response.json()["template_id"]))
        # Simulate an existing template that used the legacy suffix lookup.
        await templates.update_template(template, {"hda_disk_image": "Vendor/router.qcow2"})
        legacy_image = template.images[0]
        legacy_image.availability = "missing"
        await db_session.commit()
        legacy_path.unlink()
        response = await client.put(f"/v3/templates/{template.template_id}", json={"hda_disk_image": ""})
        assert response.status_code == 200, response.text
        await db_session.refresh(template, ["images"])
        assert template.images == []


class TestTemplatePrivilegeEnforcement:
    """
    The Template.Audit checks on the template read routes were commented out in 2023
    as a workaround for a web-ui bug and are now restored. Users inserted directly
    (not via create_user) stay out of the "Users" group and only hold the
    privileges the test grants them.
    """

    @staticmethod
    async def _create_user_out_of_band(db_session: AsyncSession, username: str) -> User:

        db_user = User(username=username, hashed_password=auth_service.hash_password("password"))
        db_session.add(db_user)
        await db_session.commit()
        await db_session.refresh(db_user)  # the id must be a UUID, not the str default
        return db_user

    async def test_template_routes_deny_without_privilege(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        user = await self._create_user_out_of_band(db_session, "template-no-privilege")
        token = auth_service.create_access_token(user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        headers = {"Authorization": f"Bearer {token}"}

        response = await client.get(app.url_path_for("get_templates"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.get(app.url_path_for("get_template", template_id=str(uuid.uuid4())), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_template_list_allowed_with_ace(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        user = await self._create_user_out_of_band(db_session, "template-ace-user")
        rbac_repo = RbacRepository(db_session)
        role = await rbac_repo.get_role_by_name("Administrator")
        await rbac_repo.create_ace(
            schemas.ACECreate(path="/templates", ace_type="user", user_id=user.user_id, role_id=role.role_id)
        )

        token = auth_service.create_access_token(user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        response = await client.get(app.url_path_for("get_templates"), headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == status.HTTP_200_OK

    async def test_new_user_can_list_templates_out_of_the_box(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        # a user created in the "Users" group gets the "User" role (which
        # contains Template.Audit) on "/templates" from the seeded default ACEs
        users_repo = UsersRepository(db_session)
        group = await users_repo.get_user_group_by_name("Users")
        user = await users_repo.create_user(
            schemas.UserCreate(
                username="template-standard-user", password="password", user_group_id=group.user_group_id
            )
        )
        token = auth_service.create_access_token(user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        response = await client.get(app.url_path_for("get_templates"), headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == status.HTTP_200_OK
