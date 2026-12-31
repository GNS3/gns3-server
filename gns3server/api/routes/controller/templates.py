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

"""
API routes for templates.
"""

import hashlib
import json
import logging
import os

log = logging.getLogger(__name__)

from typing import Any, List, Optional, Union
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status

from gns3server import schemas
from gns3server.controller import Controller
from gns3server.controller.controller_error import ControllerBadRequestError, ControllerError
from gns3server.db.repositories.images import ImagesRepository
from gns3server.db.repositories.rbac import RbacRepository
from gns3server.db.repositories.templates import TemplatesRepository
from gns3server.services.templates import TemplatesService
from gns3server.utils.image_inventory import image_lock
from gns3server.utils.images import get_builtin_disks, remove_checksum

from .dependencies.authentication import get_current_active_user
from .dependencies.database import get_repository
from .dependencies.rbac import has_privilege

responses: dict[int | str, dict[str, Any]] = {
    404: {"model": schemas.ErrorMessage, "description": "Could not find template"}
}

router = APIRouter(responses=responses)


@router.post(
    "",
    response_model=schemas.Template,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(has_privilege("Template.Allocate"))],
)
async def create_template(
    template_create: schemas.TemplateCreate,
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
) -> dict:
    """
    Create a new template.

    Required privilege: Template.Allocate
    """

    template = await TemplatesService(templates_repo).create_template(template_create)
    return template


@router.get(
    "/{template_id}",
    response_model=schemas.Template,
    response_model_exclude_unset=True,
    dependencies=[Depends(has_privilege("Template.Audit"))],
)
async def get_template(
    template_id: UUID,
    request: Request,
    response: Response,
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
) -> Union[dict, Response]:
    """
    Return a template.

    Required privilege: Template.Audit
    """

    request_etag = request.headers.get("If-None-Match", "")
    template = await TemplatesService(templates_repo).get_template(template_id)
    data = json.dumps(template, default=str)
    template_etag = '"' + hashlib.md5(data.encode()).hexdigest() + '"'
    if template_etag == request_etag:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": template_etag})
    else:
        response.headers["ETag"] = template_etag
        return template


@router.put(
    "/{template_id}",
    response_model=schemas.Template,
    response_model_exclude_unset=True,
    dependencies=[Depends(has_privilege("Template.Modify"))],
)
async def update_template(
    template_id: UUID,
    template_update: schemas.TemplateUpdate,
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
) -> dict:
    """
    Update a template.

    Required privilege: Template.Modify
    """

    return await TemplatesService(templates_repo).update_template(template_id, template_update)


async def _prune_template_images(images_repo: ImagesRepository, controller: Controller, images: list) -> None:
    """
    Delete the files and catalog rows of the images released by a template
    deletion, with the same semantics as DELETE /v3/images/{image_path}:
    per-image lock, checksum sidecar cleanup, and propagation of the
    deletion to the connected computes. A propagation failure never fails
    the template deletion.
    """

    for image in images:
        image_type = image.image_type
        path = image.path
        file_removed = False
        async with image_lock(path):
            try:
                os.remove(path)
                file_removed = True
            except FileNotFoundError:
                pass  # nothing on disk: only the stale row is removed
            except OSError as e:
                log.warning(f"Could not delete image file {path}: {e}")
            if file_removed:
                # do not leave the cached checksum sidecar behind: a different
                # file re-uploaded under the same name must not inherit the old
                # digest
                try:
                    remove_checksum(path)
                except OSError as e:
                    log.warning(f"Could not remove checksum sidecar of '{path}': {e}")
            if not await images_repo.delete_image(path):
                raise ControllerError(f"Image '{path}' could not be removed from the database")
            if file_removed:
                log.info(f"Image '{path}' ({image_type}) has been deleted")
        if file_removed:
            try:
                await controller.propagate_image_deletion(image_type, path)
            except Exception as e:  # propagation must never fail the template deletion
                log.warning(f"Could not propagate deletion of image '{path}' to computes: {e}")


@router.delete(
    "/{template_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(has_privilege("Template.Allocate"))]
)
async def delete_template(
    template_id: UUID,
    prune_images: Optional[bool] = False,
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
    images_repo: ImagesRepository = Depends(get_repository(ImagesRepository)),
    rbac_repo: RbacRepository = Depends(get_repository(RbacRepository)),
) -> None:
    """
    Delete a template.

    Required privilege: Template.Allocate
    """

    controller = Controller.instance()
    images = await templates_repo.get_template_images(template_id)

    # Run every usage check before mutating anything, so a refused deletion
    # cannot leave the template gone while its images survive.
    images_to_prune = []
    if prune_images and images:
        skip_images = get_builtin_disks()
        # collected lazily: a single pass over all projects' node properties
        referenced_filenames = None
        for image in images:
            if image.filename in skip_images:
                continue
            # the template being deleted is still in the database at this
            # point, exclude it from the other-templates check
            other_templates = [
                template
                for template in await images_repo.get_image_templates(image.image_id)
                if str(template.template_id) != str(template_id)
            ]
            if other_templates:
                template_names = ", ".join([str(template.name) for template in other_templates])
                raise ControllerError(f"Image '{image.path}' is used by one or more templates: {template_names}")

            if referenced_filenames is None:
                referenced_filenames = controller.collect_referenced_image_filenames()
            if image.filename in referenced_filenames:
                project_names = controller.find_projects_using_image(image.filename)
                raise ControllerError(
                    f"Image '{image.path}' is used by one or more projects: {', '.join(project_names)}"
                )
            images_to_prune.append(image)

    await TemplatesService(templates_repo).delete_template(template_id)
    await rbac_repo.delete_all_ace_starting_with_path(f"/templates/{template_id}")

    await _prune_template_images(images_repo, controller, images_to_prune)


@router.get(
    "",
    response_model=List[schemas.Template],
    response_model_exclude_unset=True,
    dependencies=[Depends(has_privilege("Template.Audit"))],
)
async def get_templates(
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
    current_user: schemas.User = Depends(get_current_active_user),
    tags: Optional[List[str]] = Query(None, description="Filter by tags (e.g. tags=vendor:cisco&tags=model:7200)"),
    name: Optional[str] = Query(None, description="Return only templates whose name exactly matches (case-sensitive)"),
) -> List[dict]:
    """
    Return all templates.

    Required privilege: Template.Audit

    Query Parameters:
    - tags: Filter by tags. Multiple tags are ANDed together.
            Example: ?tags=vendor:cisco&tags=model:7200
    - name: Exact, case-sensitive match on the template name. Combined with other filters using AND.
    """

    templates = await TemplatesService(templates_repo).get_templates()

    if name is not None:
        templates = [template for template in templates if template.get("name") == name]

    # Filter by tags if provided (all filter tags have to match the node tags)
    if tags:
        filtered_templates = []
        for template in templates:
            template_tags = template.get("tags") or []
            match = True
            for tag_filter in tags:
                if tag_filter not in template_tags:
                    match = False
                    break
            if match:
                filtered_templates.append(template)
        templates = filtered_templates

    if current_user.is_superadmin:
        return templates
    else:
        user_templates = []
        for template in templates:
            # if template.get("builtin") is True:
            #     user_templates.append(template)
            #     continue
            # template_id = template.get("template_id")
            # authorized = await rbac_repo.check_user_is_authorized(
            #     current_user.user_id, "GET", f"/templates/{template_id}")
            # if authorized:
            user_templates.append(template)
    return user_templates


@router.post(
    "/{template_id}/duplicate",
    response_model=schemas.Template,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(has_privilege("Template.Allocate"))],
)
async def duplicate_template(
    template_id: UUID, templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository))
) -> dict:
    """
    Duplicate a template.

    Required privilege: Template.Allocate
    """

    template = await TemplatesService(templates_repo).duplicate_template(template_id)
    return template


@router.get("/{template_id}/base-config/{filename}", dependencies=[Depends(has_privilege("Template.Audit"))])
async def get_base_config(
    template_id: UUID,
    filename: str,
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
):

    service = TemplatesService(templates_repo)
    await service.get_template(template_id)
    content = service.get_file(str(template_id), filename)

    return {"template_id": str(template_id), "filename": os.path.basename(filename), "content": content}


@router.put("/{template_id}/base-config/{filename}", dependencies=[Depends(has_privilege("Template.Modify"))])
async def update_base_config(
    template_id: UUID,
    filename: str,
    body: dict,
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
):
    if not body or "content" not in body:
        raise ControllerBadRequestError("Missing 'content' field")

    service = TemplatesService(templates_repo)
    await service.get_template(template_id)
    service.update_file(str(template_id), filename, body["content"])

    return {"template_id": str(template_id), "filename": os.path.basename(filename), "content": body["content"]}


@router.get("/{template_id}/base-configs", dependencies=[Depends(has_privilege("Template.Audit"))])
async def list_base_configs(
    template_id: UUID,
    templates_repo: TemplatesRepository = Depends(get_repository(TemplatesRepository)),
):
    service = TemplatesService(templates_repo)
    await service.get_template(template_id)
    return service.list_files(str(template_id))
