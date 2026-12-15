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

"""
API routes for computes.
"""

from typing import Any, List, Optional, Union
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, status

import gns3server.db.models as models
from gns3server import schemas
from gns3server.controller import Controller
from gns3server.controller.controller_error import ControllerBadRequestError, ControllerError
from gns3server.db.repositories.computes import ComputesRepository
from gns3server.db.repositories.rbac import RbacRepository
from gns3server.db.repositories.templates import TemplatesRepository
from gns3server.services.computes import ComputesService
from gns3server.utils.images import (
    DOCKER_IMAGE_NAME_PATTERN,
    canonical_docker_image_name,
    validate_docker_image_name,
)

from .dependencies.database import get_repository
from .dependencies.rbac import has_privilege

responses: dict[int | str, dict[str, Any]] = {404: {"model": schemas.ErrorMessage, "description": "Compute not found"}}

router = APIRouter(responses=responses)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=schemas.Compute,
    responses={
        404: {"model": schemas.ErrorMessage, "description": "Could not connect to compute"},
        409: {"model": schemas.ErrorMessage, "description": "Could not create compute"},
        401: {"model": schemas.ErrorMessage, "description": "Invalid authentication for compute"},
    },
    dependencies=[Depends(has_privilege("Compute.Allocate"))],
)
async def create_compute(
    compute_create: schemas.ComputeCreate,
    computes_repo: ComputesRepository = Depends(get_repository(ComputesRepository)),
    connect: Optional[bool] = False,
) -> models.Compute:
    """
    Create a new compute on the controller.

    Required privilege: Compute.Allocate
    """

    return await ComputesService(computes_repo).create_compute(compute_create, bool(connect))


@router.post(
    "/{compute_id}/connect",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Compute.Modify"))],
)
async def connect_compute(compute_id: Union[str, UUID]) -> None:
    """
    Connect to compute on the controller.

    Required privilege: Compute.Modify
    """

    compute = Controller.instance().get_compute(str(compute_id))
    if not compute.connected:
        await compute.connect(report_failed_connection=True)


@router.post(
    "/{compute_id}/disconnect",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={409: {"model": schemas.ErrorMessage, "description": "Compute is used by opened projects"}},
    dependencies=[Depends(has_privilege("Compute.Modify"))],
)
async def disconnect_compute(compute_id: Union[str, UUID], force: Optional[bool] = False) -> None:
    """
    Disconnect from a compute on the controller.

    The compute is not reconnected until an explicit connection is requested,
    or the controller restarts with auto_connect enabled for this compute.

    Rejected with 409 when an opened project still uses the compute, unless
    force is true. Forcing does not stop anything on the compute: only the
    controller-side control channel (notification stream and HTTP session) is
    torn down, nodes keep running unmanaged.

    Required privilege: Compute.Modify
    """

    if str(compute_id) == "local":
        raise ControllerBadRequestError("Cannot disconnect the local compute")
    controller = Controller.instance()
    compute = controller.get_compute(str(compute_id))
    if not force:
        open_projects = controller.get_compute_open_projects(compute)
        if open_projects:
            project_names = ", ".join(f"'{project.name}'" for project in open_projects)
            raise ControllerError(
                f"Compute '{compute_id}' is used by opened projects ({project_names}), "
                "disconnect anyway with force=true"
            )
    await compute.disconnect()


@router.get(
    "/{compute_id}",
    response_model=schemas.Compute,
    response_model_exclude_unset=True,
    dependencies=[Depends(has_privilege("Compute.Audit"))],
)
async def get_compute(
    compute_id: Union[str, UUID], computes_repo: ComputesRepository = Depends(get_repository(ComputesRepository))
) -> Union[models.Compute, dict]:
    """
    Return a compute from the controller.

    Required privilege: Compute.Audit
    """

    return await ComputesService(computes_repo).get_compute(compute_id)


@router.get(
    "",
    response_model=List[schemas.Compute],
    response_model_exclude_unset=True,
    dependencies=[Depends(has_privilege("Compute.Audit"))],
)
async def get_computes(
    computes_repo: ComputesRepository = Depends(get_repository(ComputesRepository)),
    name: Optional[str] = Query(None, description="Return only computes whose name exactly matches (case-sensitive)"),
) -> List[Union[models.Compute, dict]]:
    """
    Return all computes known by the controller: the registered computes with
    their runtime state (connected, usage), plus the built-in local compute.

    Required privilege: Compute.Audit

    Query Parameters:
    - name: Exact, case-sensitive match on the compute name.
    """

    return await ComputesService(computes_repo).get_computes(name=name)


@router.put(
    "/{compute_id}",
    response_model=schemas.Compute,
    response_model_exclude_unset=True,
    dependencies=[Depends(has_privilege("Compute.Modify"))],
)
async def update_compute(
    compute_id: Union[str, UUID],
    compute_update: schemas.ComputeUpdate,
    computes_repo: ComputesRepository = Depends(get_repository(ComputesRepository)),
) -> models.Compute:
    """
    Update a compute on the controller.

    Required privilege: Compute.Modify
    """

    return await ComputesService(computes_repo).update_compute(compute_id, compute_update)


@router.delete(
    "/{compute_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(has_privilege("Compute.Allocate"))]
)
async def delete_compute(
    compute_id: Union[str, UUID],
    computes_repo: ComputesRepository = Depends(get_repository(ComputesRepository)),
    rbac_repo: RbacRepository = Depends(get_repository(RbacRepository)),
) -> None:
    """
    Delete a compute from the controller.

    Required privilege: Compute.Allocate
    """

    await ComputesService(computes_repo).delete_compute(compute_id)
    await rbac_repo.delete_all_ace_starting_with_path(f"/computes/{compute_id}")


@router.get("/{compute_id}/docker/images", response_model=List[schemas.ComputeDockerImage])
async def docker_get_images(compute_id: Union[str, UUID]) -> List[schemas.ComputeDockerImage]:
    """
    Get Docker images from a compute.
    """

    compute = Controller.instance().get_compute(str(compute_id))
    result = await compute.forward("GET", "docker", "images")
    return result


@router.post(
    "/{compute_id}/docker/images/pull",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Compute.Modify"))],
)
async def docker_pull_image(
    compute_id: Union[str, UUID],
    image: str = Body(..., embed=True, min_length=1, pattern=r"^\S+$"),
    progress_id: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Client supplied id to correlate progress notifications"
    ),
) -> None:
    """
    Pull or update a Docker image on a compute.

    The pull progress is reported on the controller notification stream as
    docker.image.pull events (started, downloading, completed or failed). The
    optional progress_id is echoed in every event so a client can correlate
    them with its own request.

    Required privilege: Compute.Modify
    """

    compute = Controller.instance().get_compute(str(compute_id))
    params = {"progress_id": progress_id} if progress_id is not None else None
    await compute.forward("POST", "docker", "images/pull", data={"image": image}, params=params)


@router.post(
    "/{compute_id}/docker/images/load",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Compute.Modify"))],
)
async def docker_load_image(
    compute_id: Union[str, UUID],
    request: Request,
    image: Optional[str] = Query(
        None,
        pattern=r"^\S+$",
        description="Tag of the image in the archive, or the repo:tag to give an imported rootfs tarball",
    ),
    digest: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Image id reported by the controller host daemon"
    ),
    progress_id: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Client supplied id to correlate progress notifications"
    ),
) -> None:
    """
    Load a Docker image on a compute from an archive stream.

    The archive (docker save or plain rootfs tarball, plain or compressed)
    is streamed to the compute, which detects its format and loads or
    imports it, without buffering the whole file in the controller memory.
    A rootfs tarball is imported with docker import semantics; it is named
    after its id unless the image query parameter provides one. The import
    is reported on the controller notification stream as docker.image.import
    events.

    Required privilege: Compute.Modify
    """

    compute = Controller.instance().get_compute(str(compute_id))
    params = {
        key: value
        for key, value in {"image": image, "digest": digest, "progress_id": progress_id}.items()
        if value is not None
    }
    await compute.http_query("POST", "/docker/images/load", data=request.stream(), params=params or None, timeout=None)


@router.post(
    "/{compute_id}/docker/images/import",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Compute.Modify"))],
)
async def docker_import_image(
    compute_id: Union[str, UUID],
    request: Request,
    image: str = Query(
        ...,
        pattern=DOCKER_IMAGE_NAME_PATTERN,
        description="Repository and tag to give the imported image (a rootfs tarball carries no name of its own)",
    ),
    digest: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Image id reported by the controller host daemon"
    ),
    progress_id: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Client supplied id to correlate progress notifications"
    ),
) -> None:
    """
    Import a rootfs image on a compute from a tarball stream, with docker
    import semantics.

    The stream is forwarded to the compute without buffering the whole
    file in the controller memory. The image name is required: it is the
    name the node templates will reference, the same on every compute.
    The import is reported on the controller notification stream as
    docker.image.import events.

    Required privilege: Compute.Modify
    """

    compute = Controller.instance().get_compute(str(compute_id))
    params = {
        key: value
        for key, value in {"image": image, "digest": digest, "progress_id": progress_id}.items()
        if value is not None
    }
    await compute.http_query(
        "POST", "/docker/images/import", data=request.stream(), params=params or None, timeout=None
    )


@router.delete(
    "/{compute_id}/docker/images/{image:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Compute.Modify"))],
)
async def docker_delete_image(
    compute_id: Union[str, UUID],
    image: str = Path(..., pattern=DOCKER_IMAGE_NAME_PATTERN),
    force: bool = Query(False, description="Remove the image even if a container uses it"),
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
) -> None:
    """
    Delete a Docker image on a compute.

    The deletion is refused while templates reference the image, unless force
    is set. The compute also refuses an image used by a container (even a
    stopped one) and answers a conflict naming the GNS3 nodes and projects
    using it.

    After a successful deletion a docker.image.deleted notification is
    emitted on the controller notification stream, with the templates that
    referenced the image, so clients can refresh their image lists.

    Required privilege: Compute.Modify
    """

    try:
        validate_docker_image_name(image)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e

    canonical_image = canonical_docker_image_name(image)
    referencing_templates = [
        str(template.name)
        for template in await templates_repo.get_templates()
        if isinstance(template, models.DockerTemplate)
        and template.image
        and canonical_docker_image_name(str(template.image)) == canonical_image
    ]

    if referencing_templates and not force:
        # refuse before touching the compute: the client can prompt the user
        # and repeat with force once the user confirms
        raise ControllerError(
            f"Image '{image}' is referenced by template(s): {', '.join(referencing_templates)}. "
            f"Delete the templates first or repeat with force=true.",
            code="image_referenced_by_templates",
            details={"referenced_by_templates": referencing_templates},
        )

    compute = Controller.instance().get_compute(str(compute_id))
    await compute.http_query("DELETE", f"/docker/images/{image}", params={"force": str(force).lower()})
    # tell the clients the image changed on this compute: they can refresh
    # their image lists, and the templates that referenced the image can no
    # longer start their nodes
    Controller.instance().notification.controller_emit(
        "docker.image.deleted",
        {
            "compute_id": str(compute_id),
            "image": image,
            "referenced_by_templates": referencing_templates,
        },
    )


@router.get("/{compute_id}/virtualbox/vms", response_model=List[schemas.ComputeVirtualBoxVM])
async def virtualbox_vms(compute_id: Union[str, UUID]) -> List[schemas.ComputeVirtualBoxVM]:
    """
    Get VirtualBox VMs from a compute.
    """

    compute = Controller.instance().get_compute(str(compute_id))
    result = await compute.forward("GET", "virtualbox", "vms")
    return result


@router.get("/{compute_id}/vmware/vms", response_model=List[schemas.ComputeVMwareVM])
async def vmware_vms(compute_id: Union[str, UUID]) -> List[schemas.ComputeVMwareVM]:
    """
    Get VMware VMs from a compute.
    """

    compute = Controller.instance().get_compute(str(compute_id))
    result = await compute.forward("GET", "vmware", "vms")
    return result


@router.post("/{compute_id}/dynamips/auto_idlepc", response_model=schemas.IdlePC)
async def dynamips_autoidlepc(compute_id: Union[str, UUID], auto_idle_pc: schemas.AutoIdlePC):
    """
    Find a suitable Idle-PC value for a given IOS image. This may take a few minutes.
    """

    controller = Controller.instance()
    return await controller.autoidlepc(str(compute_id), auto_idle_pc.platform, auto_idle_pc.image, auto_idle_pc.ram)


@router.get("/{compute_id}/{emulator}/{endpoint_path:path}", deprecated=True)
async def forward_get(compute_id: Union[str, UUID], emulator: str, endpoint_path: str) -> Any:
    """
    Forward a GET request to a compute.
    Read the full compute API documentation for available routes.
    """

    compute = Controller.instance().get_compute(str(compute_id))
    result = await compute.forward("GET", emulator, endpoint_path)
    return result


@router.post("/{compute_id}/{emulator}/{endpoint_path:path}", deprecated=True)
async def forward_post(compute_id: Union[str, UUID], emulator: str, endpoint_path: str, compute_data: dict) -> Any:
    """
    Forward a POST request to a compute.
    Read the full compute API documentation for available routes.
    """

    compute = Controller.instance().get_compute(str(compute_id))
    return await compute.forward("POST", emulator, endpoint_path, data=compute_data)


@router.put("/{compute_id}/{emulator}/{endpoint_path:path}", deprecated=True)
async def forward_put(compute_id: Union[str, UUID], emulator: str, endpoint_path: str, compute_data: dict) -> Any:
    """
    Forward a PUT request to a compute.
    Read the full compute API documentation for available routes.
    """

    compute = Controller.instance().get_compute(str(compute_id))
    return await compute.forward("PUT", emulator, endpoint_path, data=compute_data)
