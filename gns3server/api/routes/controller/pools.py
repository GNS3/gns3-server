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

"""
API routes for resource pools.
"""

import logging
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, status

import gns3server.db.models as models
from gns3server import schemas
from gns3server.controller import Controller
from gns3server.controller.controller_error import ControllerBadRequestError, ControllerError, ControllerNotFoundError
from gns3server.db.repositories.pools import ResourcePoolsRepository
from gns3server.db.repositories.rbac import RbacRepository

from .dependencies.authentication import get_current_active_user
from .dependencies.database import get_repository
from .dependencies.rbac import has_privilege

log = logging.getLogger(__name__)

router = APIRouter()


@router.get("", response_model=List[schemas.ResourcePool])
async def get_resource_pools(
    current_user: schemas.User = Depends(get_current_active_user),
    pools_repo: ResourcePoolsRepository = Depends(get_repository(ResourcePoolsRepository)),
    rbac_repo: RbacRepository = Depends(get_repository(RbacRepository)),
) -> List[models.ResourcePool]:
    """
    Get all resource pools accessible to the current user.

    Superadmins and users with global Pool.Audit see all resource pools.
    Other users see resource pools where they have an explicit ACE granting
    Pool.Audit or Project.Allocate.
    """

    all_pools = await pools_repo.get_resource_pools()
    if current_user.is_superadmin:
        return all_pools

    accessible_pools = []
    for pool in all_pools:
        pool_path = f"/pools/{pool.resource_pool_id}"
        if await rbac_repo.check_user_has_privilege(
            current_user.user_id, pool_path, "Pool.Audit"
        ) or await rbac_repo.check_user_has_privilege(current_user.user_id, pool_path, "Project.Allocate"):
            accessible_pools.append(pool)

    return accessible_pools


@router.post(
    "",
    response_model=schemas.ResourcePool,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(has_privilege("Pool.Allocate"))],
)
async def create_resource_pool(
    resource_pool_create: schemas.ResourcePoolCreate,
    pools_repo: ResourcePoolsRepository = Depends(get_repository(ResourcePoolsRepository)),
) -> models.ResourcePool:
    """
    Create a new resource pool

    Required privilege: Pool.Allocate
    """

    if await pools_repo.get_resource_pool_by_name(resource_pool_create.name):
        raise ControllerBadRequestError(f"Resource pool '{resource_pool_create.name}' already exists")

    return await pools_repo.create_resource_pool(resource_pool_create)


@router.get(
    "/{resource_pool_id}", response_model=schemas.ResourcePool, dependencies=[Depends(has_privilege("Pool.Audit"))]
)
async def get_resource_pool(
    resource_pool_id: UUID, pools_repo: ResourcePoolsRepository = Depends(get_repository(ResourcePoolsRepository))
) -> models.ResourcePool:
    """
    Get a resource pool.

    Required privilege: Pool.Audit
    """

    resource_pool = await pools_repo.get_resource_pool(resource_pool_id)
    if not resource_pool:
        raise ControllerNotFoundError(f"Resource pool '{resource_pool_id}' not found")
    return resource_pool


@router.put(
    "/{resource_pool_id}", response_model=schemas.ResourcePool, dependencies=[Depends(has_privilege("Pool.Modify"))]
)
async def update_resource_pool(
    resource_pool_id: UUID,
    resource_pool_update: schemas.ResourcePoolUpdate,
    pools_repo: ResourcePoolsRepository = Depends(get_repository(ResourcePoolsRepository)),
) -> Optional[models.ResourcePool]:
    """
    Update a resource pool.

    Required privilege: Pool.Modify
    """

    resource_pool = await pools_repo.get_resource_pool(resource_pool_id)
    if not resource_pool:
        raise ControllerNotFoundError(f"Resource pool '{resource_pool_id}' not found")

    if resource_pool_update.name != resource_pool.name:
        if await pools_repo.get_resource_pool_by_name(resource_pool_update.name):
            raise ControllerBadRequestError(f"Resource pool '{resource_pool_update.name}' already exists")

    return await pools_repo.update_resource_pool(resource_pool_id, resource_pool_update)


@router.delete(
    "/{resource_pool_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Pool.Allocate"))],
)
async def delete_resource_pool(
    resource_pool_id: UUID,
    pools_repo: ResourcePoolsRepository = Depends(get_repository(ResourcePoolsRepository)),
    rbac_repo: RbacRepository = Depends(get_repository(RbacRepository)),
) -> None:
    """
    Delete a resource pool.

    Required privilege: Pool.Allocate
    """

    resource_pool = await pools_repo.get_resource_pool(resource_pool_id)
    if not resource_pool:
        raise ControllerNotFoundError(f"Resource pool '{resource_pool_id}' not found")

    # Check if there are any ACE configurations using this resource pool path
    pool_path = f"/pools/{resource_pool_id}"
    using_aces = await rbac_repo.get_aces_for_path(pool_path)

    if using_aces:
        # Build detailed error message with ACE information
        ace_details = []
        for ace in using_aces:
            identifier = ""
            if ace.ace_type == "user" and ace.user:
                identifier = f"User '{ace.user.username}'"
            elif ace.ace_type == "group" and ace.group:
                identifier = f"Group '{ace.group.name}'"
            else:
                identifier = f"{ace.ace_type.capitalize()} '{ace.user_id or ace.group_id}'"

            if ace.role:
                identifier += f" with role '{ace.role.name}'"

            ace_details.append(f"- {identifier}")

        error_message = (
            f"Resource pool '{resource_pool.name}' cannot be deleted because it is being used by {len(using_aces)} ACE configuration(s):\n"
            + "\n".join(ace_details)
            + f"\n\nPlease delete the ACE configuration(s) for resource pool '{resource_pool.name}' first."
        )
        raise ControllerBadRequestError(error_message)

    success = await pools_repo.delete_resource_pool(resource_pool_id)
    if not success:
        raise ControllerError(f"Resource pool '{resource_pool_id}' could not be deleted")
    await rbac_repo.delete_all_ace_starting_with_path(pool_path)


@router.get(
    "/{resource_pool_id}/resources",
    response_model=List[schemas.Resource],
    dependencies=[Depends(has_privilege("Pool.Audit"))],
)
async def get_pool_resources(
    resource_pool_id: UUID,
    pools_repo: ResourcePoolsRepository = Depends(get_repository(ResourcePoolsRepository)),
) -> List[models.Resource]:
    """
    Get all resource in a pool.

    Required privilege: Pool.Audit
    """

    return await pools_repo.get_pool_resources(resource_pool_id)


@router.put(
    "/{resource_pool_id}/resources/{resource_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Pool.Modify"))],
)
async def add_resource_to_pool(
    resource_pool_id: UUID,
    resource_id: UUID,
    pools_repo: ResourcePoolsRepository = Depends(get_repository(ResourcePoolsRepository)),
) -> None:
    """
    Add resource to a resource pool.

    Required privilege: Pool.Modify
    """

    resource_pool = await pools_repo.get_resource_pool(resource_pool_id)
    if not resource_pool:
        raise ControllerNotFoundError(f"Resource pool '{resource_pool_id}' not found")

    resources = await pools_repo.get_pool_resources(resource_pool_id)
    for resource in resources:
        if resource.resource_id == resource_id:
            raise ControllerBadRequestError(f"Resource '{resource_id}' is already in '{resource_pool.name}'")

    # we only support projects in resource pools for now
    project = Controller.instance().get_project(str(resource_id))

    db_resource = await pools_repo.get_resource(resource_id)
    if not db_resource:
        # the resource is not in the database yet, create it
        resource_create = schemas.ResourceCreate(resource_id=resource_id, resource_type="project", name=project.name)
        db_resource = await pools_repo.create_resource(resource_create)

    await pools_repo.add_resource_to_pool(resource_pool_id, db_resource)


@router.delete(
    "/{resource_pool_id}/resources/{resource_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Pool.Modify"))],
)
async def remove_resource_from_pool(
    resource_pool_id: UUID,
    resource_id: UUID,
    pools_repo: ResourcePoolsRepository = Depends(get_repository(ResourcePoolsRepository)),
) -> None:
    """
    Remove resource from a resource pool.

    Required privilege: Pool.Modify
    """

    resource = await pools_repo.get_resource(resource_id)
    if not resource:
        raise ControllerNotFoundError(f"Resource '{resource_id}' not found")

    resource_pool = await pools_repo.remove_resource_from_pool(resource_pool_id, resource)
    if not resource_pool:
        raise ControllerNotFoundError(f"Resource pool '{resource_pool_id}' not found")

    # a resource can belong to several pools: only delete its record after its last membership
    if not await pools_repo.get_resource_memberships(resource.resource_id):
        success = await pools_repo.delete_resource(resource.resource_id)
        if not success:
            raise ControllerError(f"Resource '{resource_id}' could not be deleted")
