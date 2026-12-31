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

import logging
from typing import Any, List, Optional, Union, cast
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, status

import gns3server.db.models as models
from gns3server import schemas
from gns3server.controller import Controller
from gns3server.controller.controller_error import (
    ComputeConflictError,
    ComputeError,
    ControllerBadRequestError,
    ControllerError,
    ControllerTimeoutError,
)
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

log = logging.getLogger(__name__)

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


@router.get(
    "/{compute_id}/network/interfaces",
    response_model=List[schemas.HostInterface],
    dependencies=[Depends(has_privilege("Compute.Audit"))],
)
async def get_network_interfaces(compute_id: Union[str, UUID]) -> List[schemas.HostInterface]:
    """
    Get the network interfaces available on a compute.

    Required privilege: Compute.Audit
    """

    compute = Controller.instance().get_compute(str(compute_id))
    return await compute.forward("GET", "network", "interfaces")


async def _docker_templates_referencing(templates_repo: TemplatesRepository, image: str, compute_id: str) -> list:
    """
    Docker templates whose image is the given one, matched through the
    canonical image name spelling. A template pinned to another compute
    cannot run this compute's copy of the image, so it is not counted.
    """

    canonical_image = canonical_docker_image_name(image)
    return [
        template
        for template in await templates_repo.get_templates()
        if isinstance(template, models.DockerTemplate)
        and template.image
        and (cast(Optional[str], template.compute_id) is None or str(template.compute_id) == compute_id)
        and canonical_docker_image_name(str(template.image)) == canonical_image
    ]


@router.get(
    "/{compute_id}/docker/images",
    response_model=List[schemas.ComputeDockerImage],
    dependencies=[Depends(has_privilege("Compute.Audit"))],
)
async def docker_get_images(
    compute_id: Union[str, UUID],
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
) -> List[schemas.ComputeDockerImage]:
    """
    Get Docker images from a compute.

    Required privilege: Compute.Audit

    Each image reports projects_count: the number of projects (opened or
    closed) with at least one node on this compute using it. Docker
    containers do not survive a closed project, so this is derived from the
    projects' topologies, not from the compute.
    """

    compute = Controller.instance().get_compute(str(compute_id))
    result = await compute.forward("GET", "docker", "images")
    # one pass over the templates: count them per canonical image name;
    # templates pinned to another compute cannot run this compute's copy
    # of the image, so they are not counted here
    templates_by_image: dict = {}
    for template in await templates_repo.get_templates():
        if (
            isinstance(template, models.DockerTemplate)
            and template.image
            and (cast(Optional[str], template.compute_id) is None or str(template.compute_id) == str(compute_id))
        ):
            canonical = canonical_docker_image_name(str(template.image))
            templates_by_image[canonical] = templates_by_image.get(canonical, 0) + 1
    # one pass over all projects: map each canonical image name to the
    # projects using it on this compute
    projects_by_image = Controller.instance().collect_docker_image_projects(str(compute_id))
    for image in result:
        canonical = canonical_docker_image_name(image["image"])
        image["templates_count"] = templates_by_image.get(canonical, 0)
        image["projects_count"] = len(projects_by_image.get(canonical, ()))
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
        description="Name the controller pins for this image (internal: the key for the digest "
        "translation). The archive itself carries the image name in its RepoTags.",
    ),
    digest: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Image id reported by the controller host daemon"
    ),
    progress_id: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Client supplied id to correlate progress notifications"
    ),
) -> None:
    """
    Load a Docker image on a compute from a docker-save archive stream.

    The archive carries its own name (RepoTags): no image name is asked
    for. A rootfs filesystem tarball is refused — import it instead via
    POST /computes/{compute_id}/docker/images/import with an explicit
    name. The load is reported as docker.image.load notifications on
    the controller notification stream, echoing the optional progress_id.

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
    propagate: bool = Query(
        True, description="Also delete the same image on the other computes (per-compute guards still apply)"
    ),
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
) -> None:
    """
    Delete a Docker image on a compute.

    The deletion is refused while templates reference the image, or while a
    node in any project (opened or closed) on this compute uses it, unless
    force is set. The compute also refuses an image used by a container
    (even a stopped one) and answers a conflict naming the GNS3 nodes and
    projects using it.

    A Docker image deletion is a named action: by default the same image is
    deleted on the other computes too (pass propagate=false to restrict the
    deletion to this compute). Each target compute applies its own project
    guard, its daemon still refuses an image used by one of its containers,
    a target not holding the image answers a tolerated 404, and a target
    that cannot be reached gets the deletion queued for its next
    connection. The propagation is a controller-level action applying the
    fleet-wide image list: it is not re-checked against the caller's
    privileges on each target compute.

    When the addressed compute is unreachable the deletion is queued
    instead: it is delivered when the compute connects again, and a
    docker.image.delete.queued notification is emitted. Docker images are
    re-pullable artifacts, so a queued deletion is not re-checked against
    the guards at delivery time.

    A docker.image.deleted notification is emitted on the controller
    notification stream, with the templates and projects that referenced
    the image and the per-compute outcome of the propagation, so clients
    can refresh their image lists.

    Required privilege: Compute.Modify
    """

    try:
        validate_docker_image_name(image)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e

    referencing_templates = [
        str(template.name) for template in await _docker_templates_referencing(templates_repo, image, str(compute_id))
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

    # a closed project leaves no container behind, so only the projects'
    # topologies can tell that this image is still needed on this compute
    using_projects = Controller.instance().find_projects_using_docker_image(str(compute_id), image)
    if using_projects and not force:
        raise ControllerError(
            f"Image '{image}' is referenced by node(s) in project(s): {', '.join(using_projects)}. "
            f"Delete the nodes first or repeat with force=true.",
            code="image_referenced_by_projects",
            details={"referenced_by_projects": using_projects},
        )

    compute = Controller.instance().get_compute(str(compute_id))
    try:
        await compute.http_query("DELETE", f"/docker/images/{image}", params={"force": str(force).lower()})
    except ComputeConflictError:
        # the daemon refused for a real reason (an image used by a
        # container): not a connection problem, surface it to the client
        raise
    except (ControllerTimeoutError, ComputeError):
        # the compute is unreachable (or the request timed out): queue the
        # deletion for the next connection instead of failing the request
        Controller.instance().queue_docker_image_deletion(str(compute_id), image, force)
        log.info(f"Docker image '{image}' deletion queued for compute '{compute_id}' (compute unreachable)")
        Controller.instance().notification.controller_emit(
            "docker.image.delete.queued",
            {"compute_id": str(compute_id), "image": image},
        )
    else:
        log.info(f"Docker image '{image}' has been deleted on compute '{compute_id}'")

    # a named deletion follows the image across the computes
    propagation_results = []
    if propagate:
        try:
            propagation_results = await Controller.instance().propagate_docker_image_deletion(
                str(compute_id), image, force
            )
        except Exception as e:  # propagation must never fail the deletion
            log.warning(f"Could not propagate Docker image '{image}' deletion to the other computes: {e}")

    # tell the clients the image changed: they can refresh their image
    # lists, and the templates or nodes that referenced the image can no
    # longer start
    Controller.instance().notification.controller_emit(
        "docker.image.deleted",
        {
            "compute_id": str(compute_id),
            "image": image,
            "referenced_by_templates": referencing_templates,
            "referenced_by_projects": using_projects,
            "computes": propagation_results,
        },
    )


@router.post("/{compute_id}/dynamips/auto_idlepc", response_model=schemas.IdlePC)
async def dynamips_autoidlepc(compute_id: Union[str, UUID], auto_idle_pc: schemas.AutoIdlePC):
    """
    Find a suitable Idle-PC value for a given IOS image. This may take a few minutes.
    """

    controller = Controller.instance()
    return await controller.autoidlepc(str(compute_id), auto_idle_pc.platform, auto_idle_pc.image, auto_idle_pc.ram)
