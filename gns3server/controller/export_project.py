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
import logging
import os
import tempfile
import zipfile
from datetime import datetime

import aiofiles

from gns3server.services.configurations.boot_media.staging import WORKDIR_PREFIX
from gns3server.services.configurations.sets.store import StartupStore, store_lock
from gns3server.services.configurations.sets.transaction import JOURNAL, recover
from gns3server.services.configurations.shared.safe_io import MAX_JSON_BYTES, run_file_io, stable_read

from .controller_error import ControllerError, ControllerNotFoundError, ControllerTimeoutError

log = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 8  # 8KB


async def export_project(
    zstream,
    project,
    temporary_dir,
    include_images=False,
    include_snapshots=False,
    keep_compute_ids=False,
    reset_mac_addresses=False,
):
    """
    Export a project to a zip file.

    The file will be read chunk by chunk when you iterate over the zip stream.
    Some files like snapshots and packet captures are ignored.

    :param zstream: ZipStream object
    :param project: Project instance
    :param temporary_dir: A temporary dir where to store intermediate data
    :param include_images: save OS images to the zip file
    :param include_snapshots: save snapshots to the zip file
    :param keep_compute_ids: If false replace all compute IDs by local (standard behavior for .gns3project to make it portable)
    :param reset_mac_addresses: Reset MAC addresses for each node.
    """

    # To avoid issue with data not saved we disallow the export of a running project
    if project.is_running():
        raise ControllerError("Project must be stopped in order to export it")

    # Make sure we save the project
    project.dump()

    if not os.path.exists(project._path):
        raise ControllerNotFoundError(f"Project could not be found at '{project._path}'")

    # First we process the .gns3 in order to be sure we don't have an error
    for file in os.listdir(project._path):
        if file.endswith(".gns3"):
            await _patch_project_file(
                project,
                os.path.join(project._path, file),
                zstream,
                include_images,
                keep_compute_ids,
                temporary_dir,
                reset_mac_addresses,
            )

    # ZipStream opens paths later, so capture both startup manifests under one
    # lock and pass their bytes rather than paths to the stream.
    store = StartupStore(project)
    startup_paths = (store.path, store.root / "nodes" / "selections.json")
    startup_names = {os.path.relpath(path, project._path) for path in (*startup_paths, store.root / JOURNAL)}

    def snapshot():
        with store_lock(project):
            recover(store.root)
            return [
                (os.path.relpath(path, project._path), stable_read(str(store.root), path, MAX_JSON_BYTES))
                for path in startup_paths
                if path.exists() or path.is_symlink()
            ]

    for name, content in await run_file_io(snapshot):
        zstream.writestr(name, content)

    # Export the local files
    # Symbolic links are not exported: an archive link entry carries only the
    # target path, which is meaningless on another machine, and restoring links
    # from an archive is a path traversal risk on import.
    symlink_count = 0
    for root, dirs, files in os.walk(project._path, topdown=True, followlinks=False):
        try:
            files = [f for f in files if _is_exportable(os.path.join(root, f), include_snapshots)]
            for file in files:
                path = os.path.join(root, file)
                if os.path.relpath(path, project._path) in startup_names:
                    continue
                if os.path.islink(path):
                    symlink_count += 1
                    continue
                try:
                    # check if we can export the file
                    open(path).close()
                except OSError as e:
                    msg = f"Could not export file {path}: {e}"
                    log.warning(msg)
                    project.emit_notification("log.warning", {"message": msg})
                    continue
                # ignore the .gns3 file
                if file.endswith(".gns3"):
                    continue
                _patch_mtime(path)
                zstream.write(path, os.path.relpath(path, project._path))
            # save empty directories
            for directory in dirs:
                path = os.path.join(root, directory)
                if os.path.islink(path):
                    symlink_count += 1
                    continue
                if path == temporary_dir:
                    continue
                if include_snapshots is False and path.endswith("snapshots"):
                    continue
                if not os.listdir(path):
                    zstream.write(path, os.path.relpath(path, project._path))
        except FileNotFoundError as e:
            log.warning(f"Cannot export local file: {e}")
            continue
    if symlink_count:
        msg = (
            f"{symlink_count} symbolic link(s) in the project directory were not exported: "
            "links are no longer included in project archives. "
            "Copy the target file into the project if you need it."
        )
        log.warning(msg)
        project.emit_notification("log.warning", {"message": msg})

    # Export files from remote computes
    for compute in project.computes:
        if compute.id != "local":
            compute_files = await compute.list_files(project)
            for compute_file in compute_files:
                if os.path.normpath(compute_file["path"]) in startup_names:
                    continue
                if _is_exportable(compute_file["path"], include_snapshots):
                    log.debug("Downloading file '{}' from compute '{}'".format(compute_file["path"], compute.id))
                    response = await compute.download_file(project, compute_file["path"])
                    if response.status != 200:
                        log.warning(
                            f"Cannot export file from compute '{compute.id}'. Compute returned status code {response.status}."
                        )
                        continue
                    (fd, temp_path) = tempfile.mkstemp(dir=temporary_dir)
                    async with aiofiles.open(fd, "wb") as f:
                        while True:
                            try:
                                data = await response.content.read(CHUNK_SIZE)
                            except TimeoutError:
                                raise ControllerTimeoutError(
                                    "Timeout when downloading file '{}' from remote compute {}:{}".format(
                                        compute_file["path"], compute.host, compute.port
                                    )
                                )
                            if not data:
                                break
                            await f.write(data)
                    response.close()
                    _patch_mtime(temp_path)
                    zstream.write(temp_path, arcname=compute_file["path"])


def _patch_mtime(path):
    """
    Patch the file mtime because ZIP does not support timestamps before 1980

    :param path: file path
    """

    st = os.stat(path, follow_symlinks=False)
    file_date = datetime.fromtimestamp(st.st_mtime)
    if file_date.year < 1980:
        new_mtime = file_date.replace(year=1980).timestamp()
        os.utime(path, (st.st_atime, new_mtime))


def _is_exportable(path, include_snapshots=False):
    """
    :returns: True if file should not be included in the final archive
    """

    # do not export snapshots by default
    if include_snapshots is False and os.path.dirname(path).endswith("snapshots"):
        return False

    # do not export directories of snapshots
    if include_snapshots is False and f"{os.path.sep}snapshots{os.path.sep}" in path:
        return False

    try:
        # do not export captures and other temporary directory
        s = os.path.normpath(path).split(os.path.sep)
        i = s.index("project-files")
        if include_snapshots is False and s[i + 1] == "snapshots":
            return False
        if s[i + 1] in ("tmp", "captures"):
            return False
    except (ValueError, IndexError):
        pass

    # Work files of an interrupted boot media preparation: they can hold a multi-GB copy of a disk.
    if any(part.startswith((WORKDIR_PREFIX, ".disk-copy-")) for part in os.path.normpath(path).split(os.path.sep)):
        return False

    # ASAv recovery logs: diagnostics of a one-off erase, rebuilt on demand.
    if ".asav-recovery" in os.path.normpath(path).split(os.path.sep):
        return False

    # do not export log files and OS noise
    filename = os.path.basename(path)
    if filename.endswith("_log.txt") or filename.endswith(".log") or filename == ".DS_Store":
        return False
    return True


async def _patch_project_file(
    project, path, zstream, include_images, keep_compute_ids, temporary_dir, reset_mac_addresses
):
    """
    Patch a project file (.gns3) to export a project.
    The .gns3 file is renamed to project.gns3

    :param path: path of the .gns3 file
    """

    # image files that we need to include in the exported archive
    images = []
    portable_references = []

    try:
        with open(path) as f:
            topology = json.load(f)
    except (OSError, ValueError) as e:
        raise ControllerError(f"Project file '{path}' cannot be read: {e}")

    # the distribution markers are server-local lifecycle state (a frozen
    # template, a copy bound to its template): they mean nothing wherever the
    # archive is imported
    topology.pop("frozen", None)
    topology.pop("distribution_master_id", None)

    if "topology" in topology:
        if "nodes" in topology["topology"]:
            for node in topology["topology"]["nodes"]:
                compute_id = node.get("compute_id", "local")

                if not keep_compute_ids:
                    node["compute_id"] = "local"  # To make project portable all node by default run on local

                if "properties" in node:
                    for prop, value in node["properties"].items():
                        # reset the MAC address
                        if reset_mac_addresses and prop in ("mac_addr", "mac_address"):
                            node["properties"][prop] = None

                        if node["node_type"] == "docker":
                            continue

                        if node["node_type"] == "iou":
                            if not prop == "path":
                                continue
                        elif not prop.endswith("image"):
                            continue
                        if value is None or value.strip() == "":
                            continue

                        if not keep_compute_ids:
                            node["properties"][prop] = os.path.basename(value)

                        if include_images:
                            image = {"compute_id": compute_id, "image": value, "image_type": node["node_type"]}
                            images.append(image)
                            if not keep_compute_ids:
                                portable_references.append((node["properties"], prop, image))

        if not keep_compute_ids:
            topology["topology"][
                "computes"
            ] = []  # Strip compute information because could contain secret info like password

    destinations = _image_export_names(images)
    for properties, prop, image in portable_references:
        properties[prop] = destinations[(image["compute_id"], image["image_type"], image["image"])]

    for (compute_id, image_type, image), export_name in destinations.items():
        if compute_id == "local":
            _export_local_image(image, zstream, export_name, image_type)
        else:
            await _export_remote_images(project, compute_id, image_type, image, zstream, temporary_dir, export_name)

    zstream.writestr("project.gns3", json.dumps(topology, indent=4, sort_keys=True).encode())
    return images


def _image_export_names(images):
    """Allocate distinct portable names without changing ordinary image names."""
    destinations = {}
    used = set()
    for image in images:
        key = (image["compute_id"], image["image_type"], image["image"])
        if key in destinations:
            continue
        filename = os.path.basename(image["image"])
        stem, extension = os.path.splitext(filename)
        index = 1
        while (image["image_type"], filename) in used:
            index += 1
            filename = f"{stem}-{index}{extension}"
        used.add((image["image_type"], filename))
        destinations[key] = filename
    return destinations


def _export_local_image(image, zstream, export_name=None, image_type=None):
    """
    Exports a local image to the zip file.

    :param image: image path
    :param zstream: Zipfile instance for the export
    """

    from ..compute import MODULES
    from ..utils.images import images_directories
    from ..utils.path import is_safe_path

    for module in MODULES:
        if image_type and getattr(module, "_NODE_TYPE", None) != image_type:
            continue
        try:
            images_directory = module.instance().get_images_directory()
        except NotImplementedError:
            # Some modules don't have images
            continue

        directory = os.path.basename(images_directory)
        if os.path.exists(image):
            path = image
        else:
            path = os.path.join(images_directory, image)

        # only export files from the image directories, never another file of the server
        path = os.path.abspath(path)
        allowed_directories = [images_directory, *images_directories(module._NODE_TYPE)]
        if not any(is_safe_path(path, d) for d in allowed_directories):
            log.warning(f"Image '{image}' is not in an image directory and is not exported")
            continue

        if os.path.islink(path):
            # A symlinked image is not exported: the archive would carry only the target
            # path, and the image content must be provided by the importing side through
            # its own channels (image directories, etc).
            log.warning(f"Image '{image}' is a symbolic link and is not exported")
            continue

        if os.path.exists(path):
            arcname = os.path.join("images", directory, export_name or os.path.basename(image))
            _patch_mtime(path)
            zstream.write(path, arcname)
            return


async def _export_remote_images(
    project, compute_id, image_type, image, project_zipfile, temporary_dir, export_name=None
):
    """
    Export specific image from remote compute.
    """

    log.debug(f"Downloading image '{image}' from compute '{compute_id}'")
    try:
        compute = next(c for c in project.computes if c.id == compute_id)
    except IndexError:
        raise ControllerNotFoundError(f"Cannot export image from '{compute_id}' compute. Compute doesn't exist.")

    response = await compute.download_image(image_type, image)
    if response.status != 200:
        raise ControllerError(
            f"Cannot export image from compute '{compute_id}'. Compute returned status code {response.status}."
        )

    (fd, temp_path) = tempfile.mkstemp(dir=temporary_dir)
    async with aiofiles.open(fd, "wb") as f:
        while True:
            try:
                data = await response.content.read(CHUNK_SIZE)
            except TimeoutError:
                raise ControllerTimeoutError(
                    f"Timeout when downloading image '{image}' from remote compute {compute.host}:{compute.port}"
                )
            if not data:
                break
            await f.write(data)
    response.close()
    directory = "QEMU" if image_type == "qemu" else image_type
    arcname = os.path.join("images", directory, export_name or image)
    project_zipfile.write(temp_path, arcname=arcname, compress_type=zipfile.ZIP_DEFLATED)
