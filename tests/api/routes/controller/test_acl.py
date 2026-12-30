#!/usr/bin/env python
#
# Copyright (C) 2023 GNS3 Technologies Inc.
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

import uuid

import pytest
import pytest_asyncio
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from gns3server.db.repositories.rbac import RbacRepository
from gns3server.db.repositories.users import UsersRepository
from gns3server.schemas.controller.rbac import ACECreate
from gns3server.schemas.controller.users import User

pytestmark = pytest.mark.asyncio


class TestACLRoutes:
    @pytest_asyncio.fixture
    async def group_id(self, db_session: AsyncSession) -> str:

        users_repo = UsersRepository(db_session)
        group_in_db = await users_repo.get_user_group_by_name("Users")
        group_id = str(group_in_db.user_group_id)
        return group_id

    @pytest_asyncio.fixture
    async def role_id(self, db_session: AsyncSession) -> str:

        rbac_repo = RbacRepository(db_session)
        role_in_db = await rbac_repo.get_role_by_name("User")
        role_id = str(role_in_db.role_id)
        return role_id

    async def test_create_ace(
        self, app: FastAPI, authorized_client: AsyncClient, db_session: AsyncSession, test_user: User, role_id: str
    ) -> None:

        # allow the user to create an ACE
        rbac_repo = RbacRepository(db_session)
        admin_role_id = (await rbac_repo.get_role_by_name("Administrator")).role_id
        ace = ACECreate(path="/access/acl", ace_type="user", user_id=test_user.user_id, role_id=admin_role_id)
        await rbac_repo.create_ace(ace)

        # add an ACE on /projects to allow user to create a project
        path = "/projects"
        new_ace = {"path": path, "ace_type": "user", "user_id": str(test_user.user_id), "role_id": role_id}

        response = await authorized_client.post(app.url_path_for("create_ace"), json=new_ace)
        assert response.status_code == status.HTTP_201_CREATED

        rbac_repo = RbacRepository(db_session)
        assert await rbac_repo.check_user_has_privilege(test_user.user_id, path, "Project.Allocate") is True

        response = await authorized_client.post(app.url_path_for("create_project"), json={"name": "test"})
        assert response.status_code == status.HTTP_201_CREATED

    async def test_create_ace_not_existing_endpoint(
        self, app: FastAPI, client: AsyncClient, group_id: str, role_id: str
    ) -> None:

        new_ace = {"path": "/projects/invalid", "ace_type": "group", "group_id": group_id, "role_id": role_id}
        response = await client.post(app.url_path_for("create_ace"), json=new_ace)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    async def test_create_ace_stores_canonical_path(
        self, app: FastAPI, client: AsyncClient, test_user: User, role_id: str
    ) -> None:
        """
        Any spelling of a UUID the routes accept is stored in canonical form:
        the ACE path is matched against canonicalized request paths.
        """

        project_id = str(uuid.uuid4()).upper()
        new_ace = {
            "path": f"/projects/{project_id}",
            "ace_type": "user",
            "user_id": str(test_user.user_id),
            "role_id": role_id,
        }
        response = await client.post(app.url_path_for("create_ace"), json=new_ace)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["path"] == f"/projects/{project_id.lower()}"

    # async def test_create_ace_non_existing_resource(
    #         self,
    #         app: FastAPI,
    #         client: AsyncClient,
    #         group_id: str,
    #         role_id: str
    # ) -> None:
    #
    #     new_ace = {
    #         "path": f"/projects/{str(uuid.uuid4())}",
    #         "ace_type": "group",
    #         "group_id": group_id,
    #         "role_id": role_id
    #     }
    #     response = await client.post(app.url_path_for("create_ace"), json=new_ace)
    #     assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_get_ace(self, app: FastAPI, client: AsyncClient, db_session: AsyncSession) -> None:

        rbac_repo = RbacRepository(db_session)
        ace_in_db = await rbac_repo.get_ace_by_path("/projects")
        response = await client.get(app.url_path_for("get_ace", ace_id=ace_in_db.ace_id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["ace_id"] == str(ace_in_db.ace_id)

    async def test_list_aces(self, app: FastAPI, client: AsyncClient) -> None:

        response = await client.get(app.url_path_for("get_aces"))
        assert response.status_code == status.HTTP_200_OK
        paths = {ace["path"] for ace in response.json()}
        # the 7 default seeded ACEs are always listed; the tests above may have
        # added more (including a per-project owner ACE)
        assert {
            "/projects",
            "/templates",
            "/computes",
            "/symbols",
            "/appliances",
            "/images",
            "/access/users",
        } <= paths
        assert len(response.json()) >= 7

    async def test_update_ace(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, test_user: User, role_id: str
    ) -> None:

        rbac_repo = RbacRepository(db_session)
        ace_in_db = await rbac_repo.get_ace_by_path("/projects")

        update_ace = {"path": "/appliances", "ace_type": "user", "user_id": str(test_user.user_id), "role_id": role_id}
        response = await client.put(app.url_path_for("update_ace", ace_id=ace_in_db.ace_id), json=update_ace)
        assert response.status_code == status.HTTP_200_OK
        updated_ace_in_db = await rbac_repo.get_ace(ace_in_db.ace_id)
        assert updated_ace_in_db.path == "/appliances"

    async def test_update_ace_validates_path_like_creation(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession, role_id: str
    ) -> None:
        """
        An updated path must match an existing endpoint, like on creation, or
        the ACE silently stops applying to anything (issue #3400: a deny ACE
        updated with an upper case UUID never matched a request again).
        """

        rbac_repo = RbacRepository(db_session)
        ace_in_db = await rbac_repo.get_ace_by_path("/projects")

        # a path matching no endpoint is rejected, like on creation
        update = {"ace_type": "user", "path": "/projects/invalid", "role_id": role_id}
        response = await client.put(app.url_path_for("update_ace", ace_id=ace_in_db.ace_id), json=update)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (await rbac_repo.get_ace(ace_in_db.ace_id)).path == "/projects"

        # another spelling of a UUID is accepted and stored in canonical form
        project_id = str(uuid.uuid4()).upper()
        update = {"ace_type": "user", "path": f"/projects/{project_id}", "role_id": role_id}
        response = await client.put(app.url_path_for("update_ace", ace_id=ace_in_db.ace_id), json=update)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["path"] == f"/projects/{project_id.lower()}"
        assert (await rbac_repo.get_ace(ace_in_db.ace_id)).path == f"/projects/{project_id.lower()}"

    async def test_delete_ace(
        self,
        app: FastAPI,
        client: AsyncClient,
        db_session: AsyncSession,
    ) -> None:

        rbac_repo = RbacRepository(db_session)
        ace_in_db = await rbac_repo.get_ace_by_path("/appliances")
        response = await client.delete(app.url_path_for("delete_ace", ace_id=ace_in_db.ace_id))
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_ace_cleanup(
        self,
        app: FastAPI,
        authorized_client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        role_id: str,
    ) -> None:

        # allow the user to create projects
        rbac_repo = RbacRepository(db_session)
        ace = ACECreate(path="/projects", ace_type="user", user_id=test_user.user_id, role_id=role_id)
        await rbac_repo.create_ace(ace)

        response = await authorized_client.post(app.url_path_for("create_project"), json={"name": "test2"})
        assert response.status_code == status.HTTP_201_CREATED
        project_id = response.json()["project_id"]

        path = f"/projects/{project_id}"
        ace = ACECreate(path=path, ace_type="user", user_id=test_user.user_id, role_id=role_id)
        await rbac_repo.create_ace(ace)
        assert await rbac_repo.get_ace_by_path(path)

        response = await authorized_client.delete(app.url_path_for("delete_project", project_id=project_id))
        assert response.status_code == status.HTTP_204_NO_CONTENT

        # the ACE should have been deleted after deleting the project
        assert not await rbac_repo.get_ace_by_path(path)

    async def test_get_endpoints(self, app: FastAPI, client: AsyncClient) -> None:

        response = await client.get(app.url_path_for("endpoints"))
        assert response.status_code == status.HTTP_200_OK
