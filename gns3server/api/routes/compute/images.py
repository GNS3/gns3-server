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
API routes for images.
"""

import os
import time
import urllib.parse
from typing import List, Optional

from fastapi import APIRouter, Body, HTTPException, Path, Query, Request, status
from fastapi.responses import FileResponse

from gns3server.compute.compute_error import ComputeNotFoundError
from gns3server.compute.docker import Docker
from gns3server.compute.docker.docker_archive import ROOTFS, detect_docker_archive_format
from gns3server.compute.docker.docker_error import DockerError, DockerHttp404Error
from gns3server.compute.dynamips import Dynamips
from gns3server.compute.iou import IOU
from gns3server.compute.notification_manager import NotificationManager
from gns3server.compute.qemu import Qemu
from gns3server.utils.images import DOCKER_IMAGE_NAME_PATTERN, validate_docker_image_name

# Daemon progress lines arrive dozens of times per second per layer: emit at
# most one downloading event per second per pull.
PULL_PROGRESS_INTERVAL = 1.0

router = APIRouter()


@router.get("/docker/images")
async def get_docker_images() -> List[dict]:
    """
    Get all Docker images.
    """

    docker_manager = Docker.instance()
    return await docker_manager.list_images()


@router.post("/docker/images/pull", status_code=status.HTTP_204_NO_CONTENT)
async def pull_docker_image(
    image: str = Body(..., embed=True, min_length=1, pattern=r"^\S+$"),
    progress_id: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Client supplied id to correlate progress notifications"
    ),
) -> None:
    """
    Pull or update a Docker image.

    The pull progress is reported as docker.image.pull notifications: a
    started event, throttled downloading events and a terminal completed or
    failed event. The optional progress_id is echoed in every event so a
    client can correlate them with its own request.
    """

    docker_manager = Docker.instance()

    def emit(state: str, message: Optional[str] = None, progress: Optional[dict] = None) -> None:
        event = {"image": image, "state": state}
        if message is not None:
            event["message"] = message
        if progress is not None:
            event["layers_total"] = progress["layers_total"]
            event["layers_done"] = progress["layers_done"]
        if progress_id is not None:
            event["progress_id"] = progress_id
        NotificationManager.instance().emit("docker.image.pull", event)

    last_emit = 0.0

    def progress_callback(progress: dict) -> None:
        nonlocal last_emit
        # the started event comes from the pull itself, once it owns the lock,
        # and is never throttled
        if progress.get("state") == "started":
            emit("started", progress["message"])
            return
        now = time.monotonic()
        if now - last_emit < PULL_PROGRESS_INTERVAL:
            return
        last_emit = now
        emit("downloading", progress["message"], progress)

    try:
        await docker_manager.pull_image(image, progress_callback=progress_callback, force=True)
    except DockerError as e:
        emit("failed", str(e))
        raise
    emit("completed", f"Success pulling image {image}")


@router.post("/docker/images/load", status_code=status.HTTP_204_NO_CONTENT)
async def load_docker_image(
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
    Load a docker-save archive into the Docker daemon from a stream.

    The archive carries its own name (RepoTags): no image name is asked
    for. A rootfs filesystem tarball is refused — it is imported instead,
    via POST /docker/images/import with an explicit name. The load is
    reported as docker.image.load notifications: a started event and a
    terminal completed or failed event, echoing the optional progress_id.
    """

    archive_format, stream = await detect_docker_archive_format(request.stream())
    if archive_format == ROOTFS:
        # finish receiving the body before answering: an early response
        # while the client is still streaming races the remaining upload
        async for _ in stream:
            pass
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This is a rootfs filesystem tarball, not a docker-save archive: "
            "import it via POST /docker/images/import (or choose 'rootfs image' "
            "in the upload form).",
        )

    def emit(state: str, event_image: Optional[str] = None, message: Optional[str] = None) -> None:
        event = {"state": state}
        if event_image is not None:
            event["image"] = event_image
        if message is not None:
            event["message"] = message
        if progress_id is not None:
            event["progress_id"] = progress_id
        NotificationManager.instance().emit("docker.image.load", event)

    emit("started", image)
    try:
        await Docker.instance().load_image(stream, image=image, digest=digest)
    except DockerError as e:
        emit("failed", image, str(e))
        raise
    emit("completed", image)


@router.post("/docker/images/import", status_code=status.HTTP_204_NO_CONTENT)
async def import_docker_image(
    request: Request,
    image: str = Query(
        ...,
        pattern=DOCKER_IMAGE_NAME_PATTERN,
        description="Repository and tag to give the imported image, e.g. ceos:4.25.1F "
        "(a rootfs tarball carries no name of its own)",
    ),
    digest: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Image id reported by the controller host daemon"
    ),
    progress_id: Optional[str] = Query(
        None, pattern=r"^\S+$", description="Client supplied id to correlate progress notifications"
    ),
) -> None:
    """
    Import a plain rootfs filesystem tarball into the Docker daemon from a
    stream, with docker import semantics.

    A rootfs tarball carries no name of its own, so the image name is
    required: pass the name the node templates will reference. The import
    is reported as docker.image.import notifications: a started event and a
    terminal completed or failed event, echoing the optional progress_id.
    """

    archive_format, stream = await detect_docker_archive_format(request.stream())
    if archive_format != ROOTFS:
        # finish receiving the body before answering (early-response race)
        async for _ in stream:
            pass
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This is a docker-save archive and it carries its own image name: "
            "load it via POST /docker/images/load (or choose 'docker archive' "
            "in the upload form).",
        )

    def emit(state: str, event_image: Optional[str] = None, message: Optional[str] = None) -> None:
        event = {"state": state}
        if event_image is not None:
            event["image"] = event_image
        if message is not None:
            event["message"] = message
        if progress_id is not None:
            event["progress_id"] = progress_id
        NotificationManager.instance().emit("docker.image.import", event)

    emit("started", image)
    try:
        await Docker.instance().import_image(stream, image=image, digest=digest)
    except DockerError as e:
        emit("failed", image, str(e))
        raise
    emit("completed", image)


@router.delete("/docker/images/{image:path}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_docker_image(
    image: str = Path(..., pattern=DOCKER_IMAGE_NAME_PATTERN),
    force: bool = Query(False, description="Remove the image even if a container uses it"),
) -> None:
    """
    Delete a Docker image from the Docker daemon.

    The daemon refuses to delete an image used by a container (even a stopped
    one) and answers a conflict, unless force is set. An image the daemon does
    not hold answers a 404, so callers can tell "already gone" apart from a
    conflict.
    """

    image = urllib.parse.unquote(image)
    try:
        validate_docker_image_name(image)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
    docker_manager = Docker.instance()
    try:
        await docker_manager.delete_image(image, force=force)
    except DockerHttp404Error:
        # the daemon answers 404 for a missing image: surface it as 404
        # instead of the generic NodeError conflict, so the controller can
        # report the image as absent instead of failed
        raise ComputeNotFoundError(f"Docker image '{image}' does not exist on this compute")


@router.get("/dynamips/images")
async def get_dynamips_images() -> List[dict]:
    """
    Get all Dynamips images.
    """

    dynamips_manager = Dynamips.instance()
    return await dynamips_manager.list_images()


@router.delete("/dynamips/images/{filename:path}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_dynamips_image(filename: str) -> None:
    """
    Delete a Dynamips IOS image.
    """

    filename = urllib.parse.unquote(filename)
    dynamips_manager = Dynamips.instance()
    await dynamips_manager.delete_image(filename)


@router.post("/dynamips/images/{filename:path}", status_code=status.HTTP_204_NO_CONTENT)
async def upload_dynamips_image(filename: str, request: Request) -> None:
    """
    Upload a Dynamips IOS image.
    """

    dynamips_manager = Dynamips.instance()
    await dynamips_manager.write_image(urllib.parse.unquote(filename), request.stream())


@router.get("/dynamips/images/{filename:path}")
async def download_dynamips_image(filename: str) -> FileResponse:
    """
    Download a Dynamips IOS image.
    """

    filename = urllib.parse.unquote(filename)

    # Raise error if user try to escape
    if filename[0] == "." or os.path.sep in filename:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    dynamips_manager = Dynamips.instance()
    image_path = dynamips_manager.get_abs_image_path(filename)

    if not os.path.exists(image_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return FileResponse(image_path, media_type="application/octet-stream")


@router.get("/iou/images")
async def get_iou_images() -> List[dict]:
    """
    Get all IOU images.
    """

    iou_manager = IOU.instance()
    return await iou_manager.list_images()


@router.delete("/iou/images/{filename:path}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_iou_image(filename: str) -> None:
    """
    Delete an IOU image.
    """

    filename = urllib.parse.unquote(filename)
    iou_manager = IOU.instance()
    await iou_manager.delete_image(filename)


@router.post("/iou/images/{filename:path}", status_code=status.HTTP_204_NO_CONTENT)
async def upload_iou_image(filename: str, request: Request) -> None:
    """
    Upload an IOU image.
    """

    iou_manager = IOU.instance()
    await iou_manager.write_image(urllib.parse.unquote(filename), request.stream())


@router.get("/iou/images/{filename:path}")
async def download_iou_image(filename: str) -> FileResponse:
    """
    Download an IOU image.
    """

    filename = urllib.parse.unquote(filename)

    # Raise error if user try to escape
    if filename[0] == "." or os.path.sep in filename:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    iou_manager = IOU.instance()
    image_path = iou_manager.get_abs_image_path(filename)
    if not os.path.exists(image_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return FileResponse(image_path, media_type="application/octet-stream")


@router.get("/qemu/images")
async def get_qemu_images() -> List[dict]:

    qemu_manager = Qemu.instance()
    return await qemu_manager.list_images()


@router.delete("/qemu/images/{filename:path}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_qemu_image(filename: str) -> None:

    filename = urllib.parse.unquote(filename)
    qemu_manager = Qemu.instance()
    await qemu_manager.delete_image(filename)


@router.post("/qemu/images/{filename:path}", status_code=status.HTTP_204_NO_CONTENT)
async def upload_qemu_image(filename: str, request: Request) -> None:

    qemu_manager = Qemu.instance()
    await qemu_manager.write_image(urllib.parse.unquote(filename), request.stream())


@router.get("/qemu/images/{filename:path}")
async def download_qemu_image(filename: str) -> FileResponse:

    filename = urllib.parse.unquote(filename)

    # Raise error if user try to escape
    if filename[0] == "." or os.path.sep in filename:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    qemu_manager = Qemu.instance()
    image_path = qemu_manager.get_abs_image_path(filename)

    if not os.path.exists(image_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return FileResponse(image_path, media_type="application/octet-stream")
