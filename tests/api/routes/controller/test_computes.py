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
import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from gns3server.controller import Controller
from gns3server.controller.controller_error import ComputeConflictError, ComputeError
from gns3server.db.models import User
from gns3server.db.repositories.rbac import RbacRepository
from gns3server.db.repositories.users import UsersRepository
from gns3server.schemas.controller.computes import Compute
from gns3server.schemas.controller.rbac import ACECreate
from gns3server.schemas.controller.users import UserCreate
from gns3server.services import auth_service
from gns3server.services.authentication import DEFAULT_JWT_SECRET_KEY

pytestmark = pytest.mark.asyncio

from tests.utils import AsyncioMagicMock, asyncio_patch


class TestComputeRoutes:
    async def test_compute_create(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 84, "user": "julien", "password": "secure"}

        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["compute_id"] is not None

        del params["password"]
        for param, value in params.items():
            assert response.json()[param] == value

    async def test_compute_create_with_id(self, app: FastAPI, client: AsyncClient) -> None:

        compute_id = str(uuid.uuid4())
        params = {
            "compute_id": compute_id,
            "protocol": "http",
            "host": "127.0.0.1",
            "port": 84,
            "user": "julien",
            "password": "secure",
        }

        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["compute_id"] == compute_id

        del params["password"]
        for param, value in params.items():
            assert response.json()[param] == value

    async def test_compute_list(self, app: FastAPI, client: AsyncClient, test_compute: Compute) -> None:

        response = await client.get(app.url_path_for("get_computes"))
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) > 0

    async def test_compute_list_filter_by_name(self, app: FastAPI, client: AsyncClient) -> None:

        for name, port in (("compute-a", 85), ("compute-b", 86)):
            params = {
                "name": name,
                "protocol": "http",
                "host": "localhost",
                "port": port,
                "user": "julien",
                "password": "secure",
            }
            response = await client.post(app.url_path_for("create_compute"), json=params)
            assert response.status_code == status.HTTP_201_CREATED

        response = await client.get(app.url_path_for("get_computes"), params={"name": "compute-a"})
        assert response.status_code == status.HTTP_200_OK
        assert [c["name"] for c in response.json()] == ["compute-a"]

        response = await client.get(app.url_path_for("get_computes"), params={"name": "COMPUTE-A"})
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

        response = await client.get(app.url_path_for("get_computes"))
        assert len(response.json()) >= 2

    async def test_compute_get(self, app: FastAPI, client: AsyncClient, test_compute: Compute) -> None:

        response = await client.get(app.url_path_for("get_compute", compute_id=test_compute.compute_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["compute_id"] == str(test_compute.compute_id)

    async def test_compute_get_reports_every_capability(self, app: FastAPI, client: AsyncClient, controller) -> None:
        """
        The capabilities payload the compute reports must survive the
        response model intact. The local compute is the interesting one: it
        is the controller object serialized straight through, and a second,
        private Capabilities definition in the response schema silently
        stripped the kernel-datapath fields (ubridge_tap, ubridge_iol_tap)
        there — links were then built on a datapath clients could not see.
        """

        await controller.add_compute(
            compute_id="local", name="local", host="127.0.0.1", port=3080, force=True, connect=False
        )
        controller.get_compute("local")._capabilities.update(
            {
                "version": "3.1.0",
                "node_types": ["docker"],
                "platform": "linux",
                "cpus": 4,
                "memory": 1024,
                "disk_size": 2048,
                "ubridge_tc": {"netem": ["delay"], "ebpf": True, "ebpf_modes": ["nth"], "cbpf": True},
                "ubridge_tap": True,
                "ubridge_iol_tap": False,
            }
        )

        response = await client.get(app.url_path_for("get_compute", compute_id="local"))
        assert response.status_code == status.HTTP_200_OK
        capabilities = response.json()["capabilities"]
        assert capabilities["ubridge_tap"] is True
        assert capabilities["ubridge_iol_tap"] is False
        assert capabilities["ubridge_tc"]["netem"] == ["delay"]

    async def test_compute_get_local(self, app: FastAPI, client: AsyncClient, controller) -> None:

        await controller.add_compute(
            compute_id="local", name="local", host="127.0.0.1", port=3080, force=True, connect=False
        )

        response = await client.get(app.url_path_for("get_compute", compute_id="local"))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["compute_id"] == "local"
        assert response.json()["name"] == "local"

    async def test_compute_update(self, app: FastAPI, client: AsyncClient, test_compute: Compute) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 42, "user": "julien", "password": "secure"}

        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        params["protocol"] = "https"
        response = await client.put(app.url_path_for("update_compute", compute_id=compute_id), json=params)
        assert response.status_code == status.HTTP_200_OK

        del params["password"]
        for param, value in params.items():
            assert response.json()[param] == value

    async def test_compute_delete(self, app: FastAPI, client: AsyncClient, test_compute: Compute) -> None:

        response = await client.delete(app.url_path_for("delete_compute", compute_id=test_compute.compute_id))
        assert response.status_code == status.HTTP_204_NO_CONTENT


class TestComputeFeatures:
    async def test_compute_list_docker_images(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 84, "user": "julien", "password": "secure"}

        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        with asyncio_patch(
            "gns3server.controller.compute.Compute.forward", return_value=[{"image": "docker1"}, {"image": "docker2"}]
        ) as mock:
            response = await client.get(app.url_path_for("docker_get_images", compute_id=compute_id))
            mock.assert_called_with("GET", "docker", "images")
            # containers_count is null: this compute did not report it
            assert response.json() == [
                {
                    "image": "docker1",
                    "id": None,
                    "size": None,
                    "created": None,
                    "templates_count": 0,
                    "containers_count": None,
                    "projects_count": 0,
                },
                {
                    "image": "docker2",
                    "id": None,
                    "size": None,
                    "created": None,
                    "templates_count": 0,
                    "containers_count": None,
                    "projects_count": 0,
                },
            ]

    async def test_compute_list_network_interfaces(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 4242, "user": "julien", "password": "secure"}

        response = await client.post(app.url_path_for("create_compute"), json=params)
        compute_id = response.json()["compute_id"]

        interfaces = [
            {"name": "eth0", "type": "ethernet", "special": False},
            {"name": "tap0", "type": "tap", "special": False},
        ]
        with asyncio_patch("gns3server.controller.compute.Compute.forward", return_value=interfaces) as mock:
            response = await client.get(f"/v3/computes/{compute_id}/network/interfaces")
            assert response.status_code == status.HTTP_200_OK
            mock.assert_called_with("GET", "network", "interfaces")
            assert [(i["name"], i["type"]) for i in response.json()] == [("eth0", "ethernet"), ("tap0", "tap")]

    async def test_compute_list_docker_images_reports_template_usage(self, app: FastAPI, client: AsyncClient) -> None:
        """
        The docker image list reports how many Docker templates reference
        each image, matched through the canonical name spelling. Unpinned
        templates count for every compute; a template pinned to another
        compute counts only there.
        """

        params = {"protocol": "http", "host": "localhost", "port": 85, "user": "julien", "password": "secure"}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        unpinned_template = {
            "name": "Usage count template",
            # a different spelling of the listed image
            "image": "docker.io/library/usage-count:1",
            "template_type": "docker",
        }
        response = await client.post(app.url_path_for("create_template"), json=unpinned_template)
        assert response.status_code == status.HTTP_201_CREATED
        template_id = response.json()["template_id"]

        pinned_elsewhere_template = {
            "name": "Pinned elsewhere template",
            "compute_id": "local",
            "image": "usage-count:1",
            "template_type": "docker",
        }
        response = await client.post(app.url_path_for("create_template"), json=pinned_elsewhere_template)
        assert response.status_code == status.HTTP_201_CREATED
        pinned_elsewhere_template_id = response.json()["template_id"]

        pinned_here_template = {
            "name": "Pinned here template",
            "compute_id": compute_id,
            "image": "usage-count:1",
            "template_type": "docker",
        }
        response = await client.post(app.url_path_for("create_template"), json=pinned_here_template)
        assert response.status_code == status.HTTP_201_CREATED
        pinned_here_template_id = response.json()["template_id"]

        with asyncio_patch(
            "gns3server.controller.compute.Compute.forward",
            return_value=[{"image": "usage-count:1", "id": "aaa", "size": 1, "created": 1, "containers_count": 2}],
        ):
            response = await client.get(app.url_path_for("docker_get_images", compute_id=compute_id))
            assert response.status_code == status.HTTP_200_OK
            body = response.json()
            # the unpinned template and the one pinned to this compute
            # count; the one pinned to another compute does not
            assert body[0]["templates_count"] == 2
            assert body[0]["containers_count"] == 2

        # clean up so later tests counting templates are not affected
        await client.delete(app.url_path_for("delete_template", template_id=template_id))
        await client.delete(app.url_path_for("delete_template", template_id=pinned_elsewhere_template_id))
        await client.delete(app.url_path_for("delete_template", template_id=pinned_here_template_id))

    async def test_compute_pull_docker_image(self, app: FastAPI, client: AsyncClient, test_compute: Compute) -> None:

        compute = MagicMock()
        compute.forward = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            response = await client.post(
                app.url_path_for("docker_pull_image", compute_id=test_compute.compute_id),
                json={"image": "nginx:latest"},
            )
            compute.forward.assert_called_with(
                "POST", "docker", "images/pull", data={"image": "nginx:latest"}, params=None
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_compute_pull_docker_image_progress_id(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:

        compute = MagicMock()
        compute.forward = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            response = await client.post(
                app.url_path_for("docker_pull_image", compute_id=test_compute.compute_id),
                json={"image": "nginx:latest"},
                params={"progress_id": "abc123"},
            )
            compute.forward.assert_called_with(
                "POST",
                "docker",
                "images/pull",
                data={"image": "nginx:latest"},
                params={"progress_id": "abc123"},
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_compute_delete_docker_image(self, app: FastAPI, client: AsyncClient, test_compute: Compute) -> None:

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            response = await client.delete(
                app.url_path_for(
                    "docker_delete_image",
                    compute_id=test_compute.compute_id,
                    image="ios-xr/xrd-control-plane:24.4.1",
                ),
                params={"force": True},
            )
            compute.http_query.assert_called_once_with(
                "DELETE",
                "/docker/images/ios-xr/xrd-control-plane:24.4.1",
                params={"force": "true"},
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_compute_delete_docker_image_rejects_path_traversal(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        # percent encoded so the client does not normalize the ".." segments
        # away before the request reaches the server
        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            response = await client.delete(
                f"/v3/computes/{test_compute.compute_id}/docker/images/a%2F..%2F..%2Fversion"
            )
            compute.http_query.assert_not_called()
            assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_compute_delete_docker_image_refused_while_referenced_by_templates(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        A deletion is refused while a template that can run on this compute
        references the image, matched through the image reference spelling,
        and the compute is not touched.
        """

        new_template = {
            "name": "Alpine conflict test",
            "compute_id": str(test_compute.compute_id),
            # a different spelling of the deleted 'alpine:3'
            "image": "docker.io/library/alpine:3",
            "template_type": "docker",
        }
        response = await client.post(app.url_path_for("create_template"), json=new_template)
        assert response.status_code == status.HTTP_201_CREATED

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            response = await client.delete(
                app.url_path_for("docker_delete_image", compute_id=test_compute.compute_id, image="alpine:3")
            )
            assert response.status_code == status.HTTP_409_CONFLICT
            body = response.json()
            assert body["code"] == "image_referenced_by_templates"
            assert body["details"]["referenced_by_templates"] == ["Alpine conflict test"]
            assert "referenced by template(s): Alpine conflict test" in body["message"]
            compute.http_query.assert_not_called()

    async def test_compute_delete_docker_image_ignores_templates_pinned_elsewhere(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        A template pinned to another compute cannot run this compute's copy
        of the image, so it does not block the deletion and is absent from
        the deletion notification.
        """

        new_template = {
            "name": "Pinned elsewhere conflict test",
            "compute_id": "local",
            # an image no other test in this class references: the assertions
            # below are exact and the class shares one database
            "image": "gns3/pinned-elsewhere:1",
            "template_type": "docker",
        }
        response = await client.post(app.url_path_for("create_template"), json=new_template)
        assert response.status_code == status.HTTP_201_CREATED
        template_id = response.json()["template_id"]

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            controller.return_value.find_projects_using_docker_image = MagicMock(return_value=[])
            controller.return_value.propagate_docker_image_deletion = AsyncioMagicMock(return_value=[])
            response = await client.delete(
                app.url_path_for(
                    "docker_delete_image", compute_id=test_compute.compute_id, image="gns3/pinned-elsewhere:1"
                )
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            compute.http_query.assert_called_once_with(
                "DELETE", "/docker/images/gns3/pinned-elsewhere:1", params={"force": "false"}
            )
            controller.return_value.notification.controller_emit.assert_called_once_with(
                "docker.image.deleted",
                {
                    "compute_id": str(test_compute.compute_id),
                    "image": "gns3/pinned-elsewhere:1",
                    "referenced_by_templates": [],
                    "referenced_by_projects": [],
                    "computes": [],
                },
            )

        # clean up: the class shares one database and counts templates
        await client.delete(app.url_path_for("delete_template", template_id=template_id))

    async def test_compute_delete_docker_image_force_overrides_template_reference(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        force=true deletes an image referenced by templates and the deletion
        notification reports them.
        """

        new_template = {
            "name": "Alpine force test",
            "compute_id": str(test_compute.compute_id),
            # an image no other test in this class references: the assertions
            # below are exact and the class shares one database
            "image": "gns3/force-delete-test:2",
            "template_type": "docker",
        }
        response = await client.post(app.url_path_for("create_template"), json=new_template)
        assert response.status_code == status.HTTP_201_CREATED

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            controller.return_value.find_projects_using_docker_image = MagicMock(return_value=[])
            controller.return_value.propagate_docker_image_deletion = AsyncioMagicMock(return_value=[])
            response = await client.delete(
                app.url_path_for(
                    "docker_delete_image", compute_id=test_compute.compute_id, image="gns3/force-delete-test:2"
                ),
                params={"force": True},
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            compute.http_query.assert_called_once_with(
                "DELETE", "/docker/images/gns3/force-delete-test:2", params={"force": "true"}
            )
            controller.return_value.notification.controller_emit.assert_called_once_with(
                "docker.image.deleted",
                {
                    "compute_id": str(test_compute.compute_id),
                    "image": "gns3/force-delete-test:2",
                    "referenced_by_templates": ["Alpine force test"],
                    "referenced_by_projects": [],
                    "computes": [],
                },
            )

    async def test_compute_delete_docker_image_notifies_without_templates(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        A deletion nothing references still emits a docker.image.deleted
        notification, so clients can refresh their image lists.
        """

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            controller.return_value.find_projects_using_docker_image = MagicMock(return_value=[])
            controller.return_value.propagate_docker_image_deletion = AsyncioMagicMock(return_value=[])
            response = await client.delete(
                app.url_path_for(
                    "docker_delete_image", compute_id=test_compute.compute_id, image="gns3/delete-event-test:1"
                )
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            controller.return_value.notification.controller_emit.assert_called_once_with(
                "docker.image.deleted",
                {
                    "compute_id": str(test_compute.compute_id),
                    "image": "gns3/delete-event-test:1",
                    "referenced_by_templates": [],
                    "referenced_by_projects": [],
                    "computes": [],
                },
            )

    @staticmethod
    async def _add_closed_project_with_docker_node(controller: Controller, name: str, compute_id: str, image: str):
        """
        Register a closed project whose .gns3 contains a single Docker node,
        mirroring how the controller picks up existing projects from disk.
        """

        project_dir = os.path.join(controller.projects_directory(), name)
        os.makedirs(project_dir)
        project_id = str(uuid.uuid4())
        topology = {
            "name": name,
            "project_id": project_id,
            "topology": {
                "computes": [],
                "links": [],
                "drawings": [],
                "nodes": [
                    {
                        "node_id": str(uuid.uuid4()),
                        "node_type": "docker",
                        "compute_id": compute_id,
                        "name": "docker-node",
                        "properties": {"image": image},
                    }
                ],
            },
        }
        with open(os.path.join(project_dir, f"{name}.gns3"), "w+") as f:
            json.dump(topology, f)
        return await controller.add_project(
            project_id=project_id, name=name, path=project_dir, filename=f"{name}.gns3", status="closed"
        )

    async def test_compute_delete_docker_image_refused_while_used_by_project(
        self, app: FastAPI, client: AsyncClient, controller: Controller
    ) -> None:
        """
        A deletion is refused while a node in a project (opened or closed)
        on this compute uses the image: closed projects leave no container
        behind, so only the topology can tell. The scan matches the
        canonical image name spelling and only protects the compute the
        node runs on.
        """

        params = {"protocol": "http", "host": "localhost", "port": 87, "user": "julien", "password": "secure"}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        project = await self._add_closed_project_with_docker_node(
            controller, "Docker image guard", compute_id, "docker.io/gns3/project-guard:1"
        )
        try:
            response = await client.delete(
                app.url_path_for("docker_delete_image", compute_id=compute_id, image="gns3/project-guard:1")
            )
            assert response.status_code == status.HTTP_409_CONFLICT
            body = response.json()
            assert body["code"] == "image_referenced_by_projects"
            assert body["details"]["referenced_by_projects"] == ["Docker image guard"]
            assert "referenced by node(s) in project(s): Docker image guard" in body["message"]

            # the same image on another compute is not protected by this node
            assert controller.find_projects_using_docker_image("local", "gns3/project-guard:1") == []
            assert controller.find_projects_using_docker_image(compute_id, "gns3/project-guard:1") == [
                "Docker image guard"
            ]
        finally:
            controller.remove_project(project)

    async def test_compute_delete_docker_image_force_overrides_project_reference(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        force=true deletes an image referenced by project nodes and the
        deletion notification reports the projects.
        """

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            controller.return_value.find_projects_using_docker_image = MagicMock(return_value=["Guarded project"])
            controller.return_value.propagate_docker_image_deletion = AsyncioMagicMock(return_value=[])
            response = await client.delete(
                app.url_path_for(
                    "docker_delete_image", compute_id=test_compute.compute_id, image="gns3/project-force:1"
                ),
                params={"force": True},
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            compute.http_query.assert_called_once_with(
                "DELETE", "/docker/images/gns3/project-force:1", params={"force": "true"}
            )
            controller.return_value.notification.controller_emit.assert_called_once_with(
                "docker.image.deleted",
                {
                    "compute_id": str(test_compute.compute_id),
                    "image": "gns3/project-force:1",
                    "referenced_by_templates": [],
                    "referenced_by_projects": ["Guarded project"],
                    "computes": [],
                },
            )

    async def test_compute_delete_docker_image_queued_while_compute_offline(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        An unreachable compute does not fail the deletion: the request is
        queued and delivered when the compute connects again.
        """

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(side_effect=ComputeError("Cannot connect to compute"))
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            controller.return_value.find_projects_using_docker_image = MagicMock(return_value=[])
            controller.return_value.propagate_docker_image_deletion = AsyncioMagicMock(return_value=[])
            response = await client.delete(
                app.url_path_for("docker_delete_image", compute_id=test_compute.compute_id, image="gns3/offline:1")
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            controller.return_value.queue_docker_image_deletion.assert_called_once_with(
                str(test_compute.compute_id), "gns3/offline:1", False
            )
            queued_calls = [
                c
                for c in controller.return_value.notification.controller_emit.call_args_list
                if c.args[0] == "docker.image.delete.queued"
            ]
            assert queued_calls == [
                (
                    (
                        "docker.image.delete.queued",
                        {"compute_id": str(test_compute.compute_id), "image": "gns3/offline:1"},
                    ),
                    {},
                )
            ]

    async def test_compute_delete_docker_image_propagates_to_other_computes(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        A Docker image deletion is a named action: after the addressed
        compute, the same image is deleted on the other computes and the
        per-compute outcome lands in the notification.
        """

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            controller.return_value.find_projects_using_docker_image = MagicMock(return_value=[])
            controller.return_value.propagate_docker_image_deletion = AsyncioMagicMock(
                return_value=[
                    {"compute_id": "other", "image": "gns3/fanout:1", "status": "deleted"},
                ]
            )
            response = await client.delete(
                app.url_path_for("docker_delete_image", compute_id=test_compute.compute_id, image="gns3/fanout:1")
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            controller.return_value.propagate_docker_image_deletion.assert_called_once_with(
                str(test_compute.compute_id), "gns3/fanout:1", False
            )
            controller.return_value.notification.controller_emit.assert_called_once_with(
                "docker.image.deleted",
                {
                    "compute_id": str(test_compute.compute_id),
                    "image": "gns3/fanout:1",
                    "referenced_by_templates": [],
                    "referenced_by_projects": [],
                    "computes": [{"compute_id": "other", "image": "gns3/fanout:1", "status": "deleted"}],
                },
            )

    async def test_compute_delete_docker_image_without_propagation(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        propagate=false restricts the deletion to the addressed compute.
        """

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            controller.return_value.find_projects_using_docker_image = MagicMock(return_value=[])
            controller.return_value.propagate_docker_image_deletion = AsyncioMagicMock(return_value=[])
            response = await client.delete(
                app.url_path_for("docker_delete_image", compute_id=test_compute.compute_id, image="gns3/local-only:1"),
                params={"propagate": False},
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            controller.return_value.propagate_docker_image_deletion.assert_not_called()
            controller.return_value.notification.controller_emit.assert_called_once_with(
                "docker.image.deleted",
                {
                    "compute_id": str(test_compute.compute_id),
                    "image": "gns3/local-only:1",
                    "referenced_by_templates": [],
                    "referenced_by_projects": [],
                    "computes": [],
                },
            )

    async def test_compute_delete_docker_image_surfaces_daemon_conflict(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:
        """
        A 409 from the Docker daemon (image used by a container) is a real
        refusal, not a connection problem: it is not queued.
        """

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(side_effect=ComputeConflictError("url", {"message": "in use"}))
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            controller.return_value.find_projects_using_docker_image = MagicMock(return_value=[])
            controller.return_value.propagate_docker_image_deletion = AsyncioMagicMock(return_value=[])
            response = await client.delete(
                app.url_path_for("docker_delete_image", compute_id=test_compute.compute_id, image="gns3/busy:1")
            )
            assert response.status_code == status.HTTP_409_CONFLICT
            controller.return_value.queue_docker_image_deletion.assert_not_called()

    async def test_compute_list_docker_images_reports_project_usage(
        self, app: FastAPI, client: AsyncClient, controller: Controller
    ) -> None:
        """
        The docker image list reports how many projects (opened or closed)
        use each image on this compute, matched through the canonical image
        name spelling.
        """

        params = {"protocol": "http", "host": "localhost", "port": 89, "user": "julien", "password": "secure"}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        project = await self._add_closed_project_with_docker_node(
            controller, "Docker image usage", compute_id, "docker.io/gns3/project-usage:1"
        )
        try:
            with asyncio_patch(
                "gns3server.controller.compute.Compute.forward",
                return_value=[{"image": "gns3/project-usage:1"}, {"image": "unused:latest"}],
            ):
                response = await client.get(app.url_path_for("docker_get_images", compute_id=compute_id))
            assert response.status_code == status.HTTP_200_OK
            body = response.json()
            assert body[0]["projects_count"] == 1
            assert body[1]["projects_count"] == 0
        finally:
            controller.remove_project(project)

    async def test_compute_load_docker_image(self, app: FastAPI, client: AsyncClient, test_compute: Compute) -> None:

        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            response = await client.post(
                app.url_path_for("docker_load_image", compute_id=test_compute.compute_id),
                content=b"docker save tar data",
                headers={"Content-Type": "application/octet-stream"},
            )
            compute.http_query.assert_called_once()
            args, kwargs = compute.http_query.call_args
            assert args[0] == "POST"
            assert args[1] == "/docker/images/load"
            assert kwargs["timeout"] is None
            # the request body must be streamed, not buffered
            assert hasattr(kwargs["data"], "__aiter__")
            assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_compute_import_docker_image(self, app: FastAPI, client: AsyncClient, test_compute: Compute) -> None:
        # the rootfs sibling of the load forward: the required image name and
        # the optional digest ride along as query parameters
        compute = MagicMock()
        compute.http_query = AsyncioMagicMock(return_value={})
        with patch("gns3server.api.routes.controller.computes.Controller.instance") as controller:
            controller.return_value.get_compute.return_value = compute
            response = await client.post(
                app.url_path_for("docker_import_image", compute_id=test_compute.compute_id),
                params={"image": "ceos:4.25.1F", "digest": "sha256:" + "a" * 64},
                content=b"rootfs tar data",
                headers={"Content-Type": "application/octet-stream"},
            )
            compute.http_query.assert_called_once()
            args, kwargs = compute.http_query.call_args
            assert args[0] == "POST"
            assert args[1] == "/docker/images/import"
            assert kwargs["params"] == {"image": "ceos:4.25.1F", "digest": "sha256:" + "a" * 64}
            assert kwargs["timeout"] is None
            # the request body must be streamed, not buffered
            assert hasattr(kwargs["data"], "__aiter__")
            assert response.status_code == status.HTTP_204_NO_CONTENT

    def test_vm_inventory_routes_are_removed(self, app: FastAPI) -> None:

        paths = app.openapi()["paths"]
        assert any(path.endswith("/auto_idlepc") for path in paths)  # the paths of this application are listed
        assert not any(path.endswith(("/virtualbox/vms", "/vmware/vms")) for path in paths)

    # async def test_compute_create_img(self, app: FastAPI, client: AsyncClient) -> None:
    #
    #     params = {
    #         "protocol": "http",
    #         "host": "localhost",
    #         "port": 4284,
    #         "user": "julien",
    #         "password": "secure"
    #     }
    #
    #     response = await client.post(app.url_path_for("get_computes"), json=params)
    #     assert response.status_code == status.HTTP_201_CREATED
    #     compute_id = response.json()["compute_id"]
    #
    #     params = {"path": "/test"}
    #     with asyncio_patch("gns3server.controller.compute.Compute.forward", return_value=[]) as mock:
    #         response = await client.post(app.url_path_for("get_compute", compute_id=compute_id) + "/qemu/img", json=params)
    #         assert response.json() == []
    #         mock.assert_called_with("POST", "qemu", "img", data=unittest.mock.ANY)

    # async def test_compute_autoidlepc(self, app: FastAPI, client: AsyncClient) -> None:
    #
    #     params = {
    #         "protocol": "http",
    #         "host": "localhost",
    #         "port": 84,
    #         "user": "julien",
    #         "password": "secure"
    #     }
    #
    #     response = await client.post(app.url_path_for("get_computes"), json=params)
    #     assert response.status_code == status.HTTP_201_CREATED
    #     compute_id = response.json()["compute_id"]
    #
    #     params = {
    #         "platform": "c7200",
    #         "image": "test.bin",
    #         "ram": 512
    #     }
    #
    #     with asyncio_patch("gns3server.controller.Controller.autoidlepc", return_value={"idlepc": "0x606de20c"}) as mock:
    #         response = await client.post(app.url_path_for("autoidlepc", compute_id=compute_id) + "/auto_idlepc", json=params)
    #         assert mock.called
    #         assert response.status_code == status.HTTP_200_OK


class TestComputeAutoConnect:
    async def test_compute_create_with_auto_connect(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "protocol": "http",
            "host": "localhost",
            "port": 84,
            "user": "julien",
            "password": "secure",
            "auto_connect": True,
        }

        with patch("gns3server.controller.compute.Compute.connect", new_callable=AsyncioMagicMock) as connect_mock:
            response = await client.post(app.url_path_for("create_compute"), json=params)
            assert response.status_code == status.HTTP_201_CREATED
            assert response.json()["auto_connect"] is True
            # the create request returns immediately, the connection happens
            # in the background
            await asyncio.sleep(0)
            assert connect_mock.call_count == 1

        # persisted, not just echoed back
        compute_id = response.json()["compute_id"]
        response = await client.get(app.url_path_for("get_compute", compute_id=compute_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["auto_connect"] is True

    async def test_compute_create_auto_connect_defaults_to_false(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 85, "user": "julien", "password": "secure"}

        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["auto_connect"] is False

    async def test_compute_update_enable_auto_connect_connects(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 86, "name": "auto-connect-target"}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        with patch("gns3server.controller.compute.Compute.connect", new_callable=AsyncioMagicMock) as connect_mock:
            response = await client.put(
                app.url_path_for("update_compute", compute_id=compute_id), json={"auto_connect": True}
            )
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["auto_connect"] is True
            await asyncio.sleep(0)  # give the background connection task a tick
            assert connect_mock.call_count == 1

            # saving the same value again must not reconnect: a manual
            # disconnect has to survive an unrelated edit of the compute
            response = await client.put(
                app.url_path_for("update_compute", compute_id=compute_id), json={"auto_connect": True}
            )
            assert response.status_code == status.HTTP_200_OK
            await asyncio.sleep(0)
            assert connect_mock.call_count == 1

    async def test_compute_update_preserves_auto_connect(self, app: FastAPI, client: AsyncClient) -> None:

        params = {
            "protocol": "http",
            "host": "localhost",
            "port": 87,
            "user": "julien",
            "password": "secure",
            "auto_connect": True,
        }
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        response = await client.put(app.url_path_for("update_compute", compute_id=compute_id), json={"name": "renamed"})
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "renamed"

        response = await client.get(app.url_path_for("get_compute", compute_id=compute_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["auto_connect"] is True


class TestComputeDisconnect:
    async def test_compute_disconnect(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 88, "user": "julien", "password": "secure"}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        compute = Controller.instance().get_compute(compute_id)
        compute._connected = True

        response = await client.post(app.url_path_for("disconnect_compute", compute_id=compute_id))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert compute._manual_disconnect is True
        assert compute.connected is False

    async def test_compute_disconnect_in_use_rejected(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 89, "user": "julien", "password": "secure"}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        compute = Controller.instance().get_compute(compute_id)
        compute._connected = True

        open_project = MagicMock()
        open_project.name = "project-using-the-compute"
        with patch("gns3server.controller.Controller.get_compute_open_projects", return_value=[open_project]):
            response = await client.post(app.url_path_for("disconnect_compute", compute_id=compute_id))
        assert response.status_code == status.HTTP_409_CONFLICT
        # the offending project names are reported to the client
        assert "project-using-the-compute" in response.json()["message"]
        # the compute is left untouched
        assert compute._manual_disconnect is False
        assert compute.connected is True

    async def test_compute_disconnect_in_use_forced(self, app: FastAPI, client: AsyncClient) -> None:

        params = {"protocol": "http", "host": "localhost", "port": 90, "user": "julien", "password": "secure"}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]

        compute = Controller.instance().get_compute(compute_id)
        compute._connected = True

        with patch("gns3server.controller.Controller.get_compute_open_projects", return_value=[MagicMock()]):
            response = await client.post(
                app.url_path_for("disconnect_compute", compute_id=compute_id), params={"force": True}
            )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert compute._manual_disconnect is True
        assert compute.connected is False

    async def test_compute_disconnect_local_rejected(self, app: FastAPI, client: AsyncClient) -> None:

        response = await client.post(app.url_path_for("disconnect_compute", compute_id="local"))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    async def test_compute_disconnect_unknown(self, app: FastAPI, client: AsyncClient) -> None:

        response = await client.post(app.url_path_for("disconnect_compute", compute_id=str(uuid.uuid4())))
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestComputeRuntimeState:
    """
    GET /computes merges the runtime state the controller keeps in memory
    (connected, last error, usage) into the static database rows and appends
    the built-in local compute, which never goes to the database: clients can
    sense compute state through the REST list instead of the global
    notification stream.
    """

    @staticmethod
    async def _create_compute(client: AsyncClient, app: FastAPI, name: str, port: int) -> str:

        params = {"name": name, "protocol": "http", "host": "localhost", "port": port}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        return response.json()["compute_id"]

    async def test_list_includes_local_compute(self, app: FastAPI, client: AsyncClient, controller) -> None:

        await controller.add_compute(
            compute_id="local", name="local", host="127.0.0.1", port=3080, force=True, connect=False
        )

        response = await client.get(app.url_path_for("get_computes"))
        assert response.status_code == status.HTTP_200_OK
        entry = next(compute for compute in response.json() if compute["compute_id"] == "local")
        assert entry["name"] == "local"
        assert "connected" in entry  # runtime state is part of the list
        assert "capabilities" not in entry  # the payload is too large for a list

        response = await client.get(app.url_path_for("get_computes"), params={"name": "local"})
        assert [compute["compute_id"] for compute in response.json()] == ["local"]

    async def test_list_overlays_runtime_state(self, app: FastAPI, client: AsyncClient, controller) -> None:

        compute_id = await self._create_compute(client, app, "runtime-list-compute", 4910)
        compute = controller.get_compute(compute_id)
        compute._connected = True
        compute._cpu_usage_percent = 12.5

        response = await client.get(app.url_path_for("get_computes"))
        entry = next(compute for compute in response.json() if compute["compute_id"] == compute_id)
        assert entry["connected"] is True
        assert entry["cpu_usage_percent"] == 12.5

    async def test_get_overlays_runtime_state_and_capabilities(
        self, app: FastAPI, client: AsyncClient, controller
    ) -> None:

        compute_id = await self._create_compute(client, app, "runtime-get-compute", 4911)
        compute = controller.get_compute(compute_id)
        compute._connected = True
        compute._last_error = None
        compute._capabilities = {
            "version": "3.1.0",
            "node_types": ["docker"],
            "platform": "linux",
            "cpus": 4,
            "memory": 1024,
            "disk_size": 2048,
        }

        response = await client.get(app.url_path_for("get_compute", compute_id=compute_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["connected"] is True
        assert response.json()["capabilities"]["version"] == "3.1.0"

    async def test_row_without_controller_state_stays_static(
        self, app: FastAPI, client: AsyncClient, test_compute: Compute
    ) -> None:

        # the fixture only inserts the database row, the controller does not
        # know the compute: the list falls back to the static registration
        response = await client.get(app.url_path_for("get_computes"))
        entry = next(compute for compute in response.json() if compute["compute_id"] == str(test_compute.compute_id))
        assert "connected" not in entry
        assert "capabilities" not in entry


class TestComputePrivilegeEnforcement:
    """
    The compute read routes require Compute.Audit, and connect/disconnect require
    Compute.Modify: they change the connection state, so reading the list must not
    imply being able to disconnect a compute (disconnect even forces with force=true).
    Users inserted directly (not via create_user) stay out of the "Users" group and
    only hold the privileges the test grants them.
    """

    @staticmethod
    async def _create_user_out_of_band(db_session: AsyncSession, username: str) -> User:

        db_user = User(username=username, hashed_password=auth_service.hash_password("password"))
        db_session.add(db_user)
        await db_session.commit()
        await db_session.refresh(db_user)  # the id must be a UUID, not the str default
        return db_user

    async def test_compute_routes_deny_without_privilege(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        user = await self._create_user_out_of_band(db_session, "compute-no-privilege")
        token = auth_service.create_access_token(user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        headers = {"Authorization": f"Bearer {token}"}

        # the privilege check runs as a route dependency and must deny before the handler is called
        response = await client.get(app.url_path_for("get_computes"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.get(app.url_path_for("get_compute", compute_id="local"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.get(app.url_path_for("docker_get_images", compute_id="local"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.post(app.url_path_for("connect_compute", compute_id="local"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.post(app.url_path_for("disconnect_compute", compute_id="local"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_audit_alone_cannot_connect_or_disconnect(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        # a user created in the "Users" group gets the "User" role (which
        # contains Compute.Audit, not Compute.Modify) on "/computes" from the
        # seeded default ACEs: the list works, the state-changing routes do not
        users_repo = UsersRepository(db_session)
        group = await users_repo.get_user_group_by_name("Users")
        user = await users_repo.create_user(
            UserCreate(username="compute-audit-only-user", password="password", user_group_id=group.user_group_id)
        )
        token = auth_service.create_access_token(user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        headers = {"Authorization": f"Bearer {token}"}

        response = await client.get(app.url_path_for("get_computes"), headers=headers)
        assert response.status_code == status.HTTP_200_OK
        # the docker image list is also a Compute.Audit read route: the admin
        # creates a compute, the Compute.Audit-only user lists its images
        params = {"protocol": "http", "host": "localhost", "port": 84, "user": "julien", "password": "secure"}
        response = await client.post(app.url_path_for("create_compute"), json=params)
        assert response.status_code == status.HTTP_201_CREATED
        compute_id = response.json()["compute_id"]
        with asyncio_patch("gns3server.controller.compute.Compute.forward", return_value=[]):
            response = await client.get(app.url_path_for("docker_get_images", compute_id=compute_id), headers=headers)
            assert response.status_code == status.HTTP_200_OK
        response = await client.post(app.url_path_for("connect_compute", compute_id="local"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.post(app.url_path_for("disconnect_compute", compute_id="local"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_connect_allowed_with_modify_ace(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        user = await self._create_user_out_of_band(db_session, "compute-modify-ace-user")
        rbac_repo = RbacRepository(db_session)
        role = await rbac_repo.get_role_by_name("Administrator")  # holds every privilege
        await rbac_repo.create_ace(
            ACECreate(path="/computes", ace_type="user", user_id=user.user_id, role_id=role.role_id)
        )

        token = auth_service.create_access_token(user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        headers = {"Authorization": f"Bearer {token}"}

        # the privilege check passes and the handler runs: an unknown compute
        # answers 404, a denied user would never get past the dependency (403)
        response = await client.post(app.url_path_for("connect_compute", compute_id=str(uuid.uuid4())), headers=headers)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_compute_list_allowed_with_ace(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        user = await self._create_user_out_of_band(db_session, "compute-ace-user")
        rbac_repo = RbacRepository(db_session)
        role = await rbac_repo.get_role_by_name("Administrator")
        await rbac_repo.create_ace(
            ACECreate(path="/computes", ace_type="user", user_id=user.user_id, role_id=role.role_id)
        )

        token = auth_service.create_access_token(user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        response = await client.get(app.url_path_for("get_computes"), headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == status.HTTP_200_OK

    async def test_new_user_can_list_computes_out_of_the_box(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        # a user created in the "Users" group gets the "User" role (which
        # contains Compute.Audit) on "/computes" from the seeded default ACEs
        users_repo = UsersRepository(db_session)
        group = await users_repo.get_user_group_by_name("Users")
        user = await users_repo.create_user(
            UserCreate(username="compute-standard-user", password="password", user_group_id=group.user_group_id)
        )
        token = auth_service.create_access_token(user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        response = await client.get(app.url_path_for("get_computes"), headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == status.HTTP_200_OK
