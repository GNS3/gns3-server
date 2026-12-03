#!/usr/bin/env python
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

"""
Adversarial fault-injection and boundary stress tests for Resource Pool project
assignment, cascading orphan cleanup, scoped pool enumeration, dynamic revocation,
and LDAP 1-to-many group mapping edge cases.
"""

import uuid
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from gns3server import schemas
from gns3server.api.routes.controller.dependencies.authentication import get_current_active_user
from gns3server.db.models.pools import Resource, resource_pool_map
from gns3server.db.rbac_state import RbacState
from gns3server.db.repositories.pools import ResourcePoolsRepository
from gns3server.db.repositories.rbac import RbacRepository
from gns3server.db.repositories.users import UsersRepository
from gns3server.services.ldap import _map_to_user_groups

pytestmark = pytest.mark.asyncio


class TestAdversarialPoolAssignment:
    """Rigorous adversarial test battery targeting pool assignment and RBAC boundaries."""

    async def test_adversarial_cross_tenant_pool_creation_blocked(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """
        Adversarial Test 1: Cross-Tenant Pool Creation.
        A standard user in Team Alpha attempts to create a project assigned to Team Beta's pool.
        The server MUST reject with HTTP 403 Forbidden and create zero projects on disk or database.
        """
        users_repo = UsersRepository(db_session)
        pools_repo = ResourcePoolsRepository(db_session)
        rbac_repo = RbacRepository(db_session)

        group_alpha = await users_repo.create_user_group(schemas.UserGroupCreate(name=f"Alpha_{uuid.uuid4().hex[:6]}"))
        group_beta = await users_repo.create_user_group(schemas.UserGroupCreate(name=f"Beta_{uuid.uuid4().hex[:6]}"))

        alice = await users_repo.create_user(
            schemas.UserCreate(
                username=f"alice_{uuid.uuid4().hex[:6]}", password="password", user_group_id=group_alpha.user_group_id
            )
        )

        pool_alpha = await pools_repo.create_resource_pool(
            schemas.ResourcePoolCreate(name=f"Pool_Alpha_{uuid.uuid4().hex[:6]}")
        )
        pool_beta = await pools_repo.create_resource_pool(
            schemas.ResourcePoolCreate(name=f"Pool_Beta_{uuid.uuid4().hex[:6]}")
        )

        user_role_id = (await db_session.execute(sa.text("SELECT role_id FROM roles WHERE name = 'User'"))).scalar()

        # Grant Alpha group User role on /projects and on pool_alpha only
        await rbac_repo.create_ace(
            schemas.ACECreate(
                ace_type="group",
                path="/projects",
                propagate=False,
                allowed=True,
                role_id=uuid.UUID(str(user_role_id)),
                group_id=group_alpha.user_group_id,
            )
        )
        await rbac_repo.create_ace(
            schemas.ACECreate(
                ace_type="group",
                path=f"/pools/{pool_alpha.resource_pool_id}",
                propagate=True,
                allowed=True,
                role_id=uuid.UUID(str(user_role_id)),
                group_id=group_alpha.user_group_id,
            )
        )
        # Grant Beta group User role on pool_beta
        await rbac_repo.create_ace(
            schemas.ACECreate(
                ace_type="group",
                path=f"/pools/{pool_beta.resource_pool_id}",
                propagate=True,
                allowed=True,
                role_id=uuid.UUID(str(user_role_id)),
                group_id=group_beta.user_group_id,
            )
        )

        RbacState.instance().mark_dirty()
        await RbacState.instance().ensure_loaded(db_session)

        app.dependency_overrides[get_current_active_user] = lambda: alice
        try:
            # Alice attempts to create project in pool_beta
            malicious_payload = {
                "name": f"cross_tenant_{uuid.uuid4().hex[:6]}",
                "resource_pool_id": str(pool_beta.resource_pool_id),
            }
            response = await client.post(app.url_path_for("create_project"), json=malicious_payload)
            assert response.status_code == status.HTTP_403_FORBIDDEN
            err_msg = str(response.json().get("message") or response.json().get("detail", ""))
            assert "User does not have Project.Allocate privilege on resource pool" in err_msg

            # Alice creates in pool_alpha (allowed)
            valid_payload = {
                "name": f"valid_proj_{uuid.uuid4().hex[:6]}",
                "resource_pool_id": str(pool_alpha.resource_pool_id),
            }
            response = await client.post(app.url_path_for("create_project"), json=valid_payload)
            assert response.status_code == status.HTTP_201_CREATED
            created_id = UUID(response.json()["project_id"])

            # Verify pool membership in database
            memberships = await pools_repo.get_resource_memberships(created_id)
            assert len(memberships) == 1
            assert memberships[0].resource_pool_id == pool_alpha.resource_pool_id
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

    async def test_adversarial_cross_tenant_duplication_blocked(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """
        Adversarial Test 2: Cross-Tenant Duplication Injection.
        A user attempts to duplicate their own project into an unauthorized resource pool.
        The server MUST reject with HTTP 403 Forbidden.
        """
        users_repo = UsersRepository(db_session)
        pools_repo = ResourcePoolsRepository(db_session)
        rbac_repo = RbacRepository(db_session)

        group_alpha = await users_repo.create_user_group(schemas.UserGroupCreate(name=f"Alpha_{uuid.uuid4().hex[:6]}"))
        alice = await users_repo.create_user(
            schemas.UserCreate(
                username=f"alice_{uuid.uuid4().hex[:6]}", password="password", user_group_id=group_alpha.user_group_id
            )
        )
        pool_alpha = await pools_repo.create_resource_pool(
            schemas.ResourcePoolCreate(name=f"Pool_Alpha_{uuid.uuid4().hex[:6]}")
        )
        forbidden_pool = await pools_repo.create_resource_pool(
            schemas.ResourcePoolCreate(name=f"Forbidden_Pool_{uuid.uuid4().hex[:6]}")
        )

        user_role_id = (await db_session.execute(sa.text("SELECT role_id FROM roles WHERE name = 'User'"))).scalar()
        await rbac_repo.create_ace(
            schemas.ACECreate(
                ace_type="group",
                path="/projects",
                propagate=False,
                allowed=True,
                role_id=uuid.UUID(str(user_role_id)),
                group_id=group_alpha.user_group_id,
            )
        )
        await rbac_repo.create_ace(
            schemas.ACECreate(
                ace_type="group",
                path=f"/pools/{pool_alpha.resource_pool_id}",
                propagate=True,
                allowed=True,
                role_id=uuid.UUID(str(user_role_id)),
                group_id=group_alpha.user_group_id,
            )
        )

        RbacState.instance().mark_dirty()
        await RbacState.instance().ensure_loaded(db_session)

        app.dependency_overrides[get_current_active_user] = lambda: alice
        try:
            # Create base project in pool_alpha
            create_res = await client.post(
                app.url_path_for("create_project"),
                json={
                    "name": f"source_proj_{uuid.uuid4().hex[:6]}",
                    "resource_pool_id": str(pool_alpha.resource_pool_id),
                },
            )
            assert create_res.status_code == status.HTTP_201_CREATED
            source_id = create_res.json()["project_id"]

            # Attempt duplicate targeting forbidden pool
            dup_res = await client.post(
                app.url_path_for("duplicate_project", project_id=source_id),
                json={
                    "name": f"dup_illegal_{uuid.uuid4().hex[:6]}",
                    "resource_pool_id": str(forbidden_pool.resource_pool_id),
                },
            )
            assert dup_res.status_code == status.HTTP_403_FORBIDDEN
            dup_msg = str(dup_res.json().get("message") or dup_res.json().get("detail", ""))
            assert "User does not have Project.Allocate privilege on resource pool" in dup_msg
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

    async def test_adversarial_pool_schema_fuzzing(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """
        Adversarial Test 3: Schema Fuzzing on resource_pool_id.
        Tests malformed types, non-UUIDs, empty strings, 'none', and missing pools.
        """
        # Malformed non-UUID string -> 422
        res1 = await client.post(
            app.url_path_for("create_project"),
            json={"name": f"fuzz_1_{uuid.uuid4().hex[:6]}", "resource_pool_id": "not-a-valid-uuid"},
        )
        assert res1.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        # Numeric type confusion -> 422
        res2 = await client.post(
            app.url_path_for("create_project"),
            json={"name": f"fuzz_2_{uuid.uuid4().hex[:6]}", "resource_pool_id": 999999},
        )
        assert res2.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        # Random non-existent UUID -> 404
        non_existent_uuid = str(uuid.uuid4())
        res3 = await client.post(
            app.url_path_for("create_project"),
            json={"name": f"fuzz_3_{uuid.uuid4().hex[:6]}", "resource_pool_id": non_existent_uuid},
        )
        assert res3.status_code == status.HTTP_404_NOT_FOUND
        fuzz_msg = str(res3.json().get("message") or res3.json().get("detail", ""))
        assert f"Resource pool '{non_existent_uuid}' not found" in fuzz_msg

        # 'none' keyword -> 201 unpooled
        res4 = await client.post(
            app.url_path_for("create_project"),
            json={"name": f"fuzz_none_{uuid.uuid4().hex[:6]}", "resource_pool_id": "none"},
        )
        assert res4.status_code == status.HTTP_201_CREATED

        # Empty string -> 201 unpooled
        res5 = await client.post(
            app.url_path_for("create_project"),
            json={"name": f"fuzz_empty_{uuid.uuid4().hex[:6]}", "resource_pool_id": ""},
        )
        assert res5.status_code == status.HTTP_201_CREATED

    async def test_adversarial_orphan_cleanup_and_double_delete(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """
        Adversarial Test 4: Orphan Record Cleanup and Double-Delete Safety.
        Ensures deleting a project purges all resource and pool map records,
        and subsequent deletes return 404 rather than server crashes.
        """
        pools_repo = ResourcePoolsRepository(db_session)
        pool = await pools_repo.create_resource_pool(
            schemas.ResourcePoolCreate(name=f"Pool_Cleanup_{uuid.uuid4().hex[:6]}")
        )

        create_res = await client.post(
            app.url_path_for("create_project"),
            json={"name": f"cleanup_proj_{uuid.uuid4().hex[:6]}", "resource_pool_id": str(pool.resource_pool_id)},
        )
        assert create_res.status_code == status.HTTP_201_CREATED
        project_id = UUID(create_res.json()["project_id"])

        # Confirm resources and mapping records exist
        res_count = (
            await db_session.execute(
                sa.select(sa.func.count()).select_from(Resource).where(Resource.resource_id == project_id)
            )
        ).scalar()
        map_count = (
            await db_session.execute(
                sa.select(sa.func.count())
                .select_from(resource_pool_map)
                .where(resource_pool_map.c.resource_id == project_id)
            )
        ).scalar()
        assert res_count == 1
        assert map_count == 1

        # Delete project
        del_res = await client.delete(app.url_path_for("delete_project", project_id=str(project_id)))
        assert del_res.status_code == status.HTTP_204_NO_CONTENT

        # Confirm 100% purged: zero orphaned rows
        res_count_after = (
            await db_session.execute(
                sa.select(sa.func.count()).select_from(Resource).where(Resource.resource_id == project_id)
            )
        ).scalar()
        map_count_after = (
            await db_session.execute(
                sa.select(sa.func.count())
                .select_from(resource_pool_map)
                .where(resource_pool_map.c.resource_id == project_id)
            )
        ).scalar()
        assert res_count_after == 0
        assert map_count_after == 0

        # Adversarial Double-Delete: MUST return 404 cleanly, zero 500 crashes
        del_res_2 = await client.delete(app.url_path_for("delete_project", project_id=str(project_id)))
        assert del_res_2.status_code == status.HTTP_404_NOT_FOUND

    async def test_adversarial_second_request_pool_revocation(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """
        Adversarial Test 5: Dynamic ACE Revocation on Next HTTP Request.
        Asserts that revoking a pool ACE immediately denies the user on the
        very next HTTP request without stale RBAC caching.
        """
        users_repo = UsersRepository(db_session)
        pools_repo = ResourcePoolsRepository(db_session)
        rbac_repo = RbacRepository(db_session)

        group = await users_repo.create_user_group(schemas.UserGroupCreate(name=f"RevokeGrp_{uuid.uuid4().hex[:6]}"))
        user = await users_repo.create_user(
            schemas.UserCreate(
                username=f"user_{uuid.uuid4().hex[:6]}", password="password", user_group_id=group.user_group_id
            )
        )
        pool = await pools_repo.create_resource_pool(
            schemas.ResourcePoolCreate(name=f"Pool_Rev_{uuid.uuid4().hex[:6]}")
        )

        user_role_id = (await db_session.execute(sa.text("SELECT role_id FROM roles WHERE name = 'User'"))).scalar()
        ace = await rbac_repo.create_ace(
            schemas.ACECreate(
                ace_type="group",
                path=f"/pools/{pool.resource_pool_id}",
                propagate=True,
                allowed=True,
                role_id=uuid.UUID(str(user_role_id)),
                group_id=group.user_group_id,
            )
        )

        RbacState.instance().mark_dirty()
        await RbacState.instance().ensure_loaded(db_session)

        app.dependency_overrides[get_current_active_user] = lambda: user
        try:
            # First request: pool is visible
            res1 = await client.get(app.url_path_for("get_resource_pools"))
            assert res1.status_code == status.HTTP_200_OK
            assert pool.name in [p["name"] for p in res1.json()]

            # Administrator revokes ACE
            await rbac_repo.delete_ace(ace.ace_id)

            # Second request: MUST immediately reflect revocation without server restart or delay
            res2 = await client.get(app.url_path_for("get_resource_pools"))
            assert res2.status_code == status.HTTP_200_OK
            assert pool.name not in [p["name"] for p in res2.json()]

            # Attempting to allocate project into revoked pool MUST fail immediately
            res3 = await client.post(
                app.url_path_for("create_project"),
                json={"name": f"revoked_{uuid.uuid4().hex[:6]}", "resource_pool_id": str(pool.resource_pool_id)},
            )
            assert res3.status_code == status.HTTP_403_FORBIDDEN
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

    async def test_adversarial_ldap_group_mapping_chaos(self, app: FastAPI, client: AsyncClient) -> None:
        """
        Adversarial Test 6: Malformed, Whitespace, and Empty-Item LDAP Group Mappings.
        Verifies that PUT /v3/settings and _map_to_user_groups() resist invalid elements.
        """
        raw_groups = {
            "CN=Enterprise Admins,OU=Groups,DC=example,DC=org",
            "CN=DevOps Team,OU=Groups,DC=example,DC=org",
            "CN=Stray Team,OU=Groups,DC=example,DC=org",
        }

        # Mapping with empty strings, whitespace padding, and empty lists
        chaos_mapping = {
            "Enterprise Admins": ["Administrators", "Users", "", "  "],
            "DevOps Team": "  set-test ,  Users ,  ",
            "Stray Team": [],
            "Ghost Group": ["NonExistentGroup999"],
        }

        # Test resolver resilience
        resolved = _map_to_user_groups(raw_groups, chaos_mapping, default_group="Users")
        assert "Administrators" in resolved
        assert "Users" in resolved
        assert "set-test" in resolved
        assert "" not in resolved
        assert " " not in resolved

        # Test PUT /v3/settings resilience with chaos mapping
        payload = {
            "LDAP": {
                "enabled": True,
                "group_mapping": chaos_mapping,
            }
        }
        response = await client.put(app.url_path_for("update_server_settings"), json=payload)
        assert response.status_code == status.HTTP_200_OK
        returned_mapping = response.json()["LDAP"]["group_mapping"]
        assert "Enterprise Admins" in returned_mapping
        assert "DevOps Team" in returned_mapping

    async def test_adversarial_project_reuse_authorization_check(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """
        Adversarial Test 7: Unauthorized project reuse when pooled creation targets existing project.
        Verifies that an attacker cannot pool someone else's existing project without Project.Allocate.
        """
        from gns3server.controller import Controller

        users_repo = UsersRepository(db_session)
        pools_repo = ResourcePoolsRepository(db_session)
        rbac_repo = RbacRepository(db_session)

        # Victim user & attacker user
        grp = await users_repo.create_user_group(schemas.UserGroupCreate(name="VictimGroup"))
        victim = await users_repo.create_user(
            schemas.UserCreate(username="victim", password="password", user_group_id=grp.user_group_id)
        )
        attacker = await users_repo.create_user(
            schemas.UserCreate(username="attacker", password="password", user_group_id=grp.user_group_id)
        )

        # Attacker's pool with Project.Allocate
        attacker_pool = await pools_repo.create_resource_pool(schemas.ResourcePoolCreate(name="AttackerPool"))
        user_role = (await db_session.execute(sa.text("SELECT role_id FROM roles WHERE name = 'User'"))).scalar()
        await rbac_repo.create_ace(
            schemas.ACECreate(
                ace_type="user",
                path=f"/pools/{attacker_pool.resource_pool_id}",
                propagate=True,
                allowed=True,
                role_id=uuid.UUID(str(user_role)),
                user_id=attacker.user_id,
            )
        )

        # Victim creates a project
        controller = Controller.instance()
        project = await controller.add_project(name="VictimProject", created_by="victim")

        # Attacker attempts to create project targeting existing victim project id
        app.dependency_overrides[get_current_active_user] = lambda: attacker
        try:
            res = await client.post(
                app.url_path_for("create_project"),
                json={
                    "name": "VictimProject",
                    "project_id": project.id,
                    "resource_pool_id": str(attacker_pool.resource_pool_id),
                },
            )
            assert res.status_code == status.HTTP_403_FORBIDDEN
            body = res.json()
            assert "Project.Allocate" in (body.get("detail") or body.get("message", ""))
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)
            await project.delete()

    async def test_idempotent_pooled_project_creation_and_retry(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """
        Adversarial Test 8: Retrying project creation with target pool succeeds idempotently.
        """
        pools_repo = ResourcePoolsRepository(db_session)
        pool = await pools_repo.create_resource_pool(schemas.ResourcePoolCreate(name="RetryPool"))

        proj_name = f"RetryProject_{uuid.uuid4().hex[:8]}"
        res1 = await client.post(
            app.url_path_for("create_project"),
            json={"name": proj_name, "resource_pool_id": str(pool.resource_pool_id)},
        )
        assert res1.status_code == status.HTTP_201_CREATED
        proj_id = res1.json()["project_id"]

        try:
            # Retry with identical payload & project_id
            res2 = await client.post(
                app.url_path_for("create_project"),
                json={"name": proj_name, "project_id": proj_id, "resource_pool_id": str(pool.resource_pool_id)},
            )
            assert res2.status_code == status.HTTP_201_CREATED

            # Verify resource exists and pool membership is unique
            resource = await pools_repo.get_resource(uuid.UUID(proj_id))
            assert resource is not None
            memberships = await pools_repo.get_resource_memberships(uuid.UUID(proj_id))
            assert len(memberships) == 1
            assert memberships[0].resource_pool_id == pool.resource_pool_id
        finally:
            await client.delete(app.url_path_for("delete_project", project_id=proj_id))

    async def test_project_rename_synchronizes_resource_name(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """
        Adversarial Test 9: Renaming a pooled project updates Resource.name in SQLite.
        """
        pools_repo = ResourcePoolsRepository(db_session)
        pool = await pools_repo.create_resource_pool(schemas.ResourcePoolCreate(name="RenamePool"))

        original_name = f"OriginalProject_{uuid.uuid4().hex[:8]}"
        new_name = f"RenamedProject_{uuid.uuid4().hex[:8]}"

        res = await client.post(
            app.url_path_for("create_project"),
            json={"name": original_name, "resource_pool_id": str(pool.resource_pool_id)},
        )
        assert res.status_code == status.HTTP_201_CREATED
        proj_id = res.json()["project_id"]

        try:
            # Rename project via PUT
            put_res = await client.put(
                app.url_path_for("update_project", project_id=proj_id),
                json={"name": new_name},
            )
            assert put_res.status_code == status.HTTP_200_OK

            # Verify resource table has updated name
            resource = await pools_repo.get_resource(uuid.UUID(proj_id))
            assert resource is not None
            assert resource.name == new_name
        finally:
            await client.delete(app.url_path_for("delete_project", project_id=proj_id))
