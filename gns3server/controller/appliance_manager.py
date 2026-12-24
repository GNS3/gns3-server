#!/usr/bin/env python
#
# Copyright (C) 2019 GNS3 Technologies Inc.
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

import copy
import json
import logging
import os
from typing import List, Optional, Tuple
from uuid import UUID

import platformdirs
from aiohttp.client_exceptions import ClientError
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from gns3server import schemas
from gns3server.db.models import Image
from gns3server.db.repositories.images import ImagesRepository
from gns3server.db.repositories.rbac import RbacRepository
from gns3server.db.repositories.templates import TemplatesRepository
from gns3server.schemas.controller.appliances import ApplianceModel
from gns3server.services.templates import TemplatesService
from gns3server.utils.images import default_images_directory

from ..config import Config
from ..utils.asyncio import locking
from ..utils.http_client import HTTPClient
from ..utils.image_inventory import contained_path, image_lock
from ..utils.images import InvalidImageError, read_image_info, write_image
from .appliance import Appliance
from .appliance_to_template import ApplianceToTemplate
from .controller_error import ControllerBadRequestError, ControllerError, ControllerNotFoundError

log = logging.getLogger(__name__)


class ApplianceManager:
    """
    Manages appliances
    """

    def __init__(self):

        self._appliances = {}
        self._appliances_etag = None

    @property
    def appliances_etag(self) -> str:
        """
        :returns: ETag for downloaded appliances
        """

        return self._appliances_etag

    @appliances_etag.setter
    def appliances_etag(self, etag):
        """
        :param etag: ETag for downloaded appliances
        """

        self._appliances_etag = etag

    @property
    def appliances(self) -> dict:
        """
        :returns: The dictionary of appliances managed by GNS3
        """

        return self._appliances

    def _custom_appliances_path(self) -> str:
        """
        Get the custom appliance storage directory
        """

        server_config = Config.instance().settings.Server
        appliances_path = os.path.expanduser(server_config.appliances_path)
        os.makedirs(appliances_path, exist_ok=True)
        return appliances_path

    def builtin_appliances_path(self):
        """
        Get the built-in appliance storage directory
        """

        resources_path = Config.instance().settings.Server.resources_path
        if not resources_path:
            appname = vendor = "GNS3"
            resources_path = platformdirs.user_data_dir(appname, vendor, roaming=True)
        else:
            resources_path = os.path.expanduser(resources_path)
        appliances_dir = os.path.join(resources_path, "appliances")
        os.makedirs(appliances_dir, exist_ok=True)
        return appliances_dir

    async def install_builtin_appliances(self):
        """
        At startup we copy the built-in appliances files.
        """

        dst_path = self.builtin_appliances_path()
        log.info(f"Installing built-in appliances in '{dst_path}'")
        from . import Controller

        try:
            await Controller.instance().install_resource_files(dst_path, "appliances")
        except OSError as e:
            log.error(f"Could not install built-in appliance files to {dst_path}: {e}")

    def _find_appliances_from_image_checksum(self, image_checksum: str) -> List[Tuple[Appliance, str]]:
        """
        Find appliances that matches an image checksum.
        """

        appliances = []
        for appliance in self._appliances.values():
            if appliance.images:
                for image in appliance.images:
                    if image.get("md5sum") == image_checksum:
                        appliances.append((appliance, image.get("version")))
        return appliances

    def image_compatibility_catalog(self) -> dict:
        """Return a conservative size filter; uncertain metadata requires full hashing."""
        sizes = set()
        unknown = False
        for appliance in self._appliances.values():
            for image in appliance.images or []:
                if not image.get("md5sum"):
                    continue
                size = image.get("filesize")
                if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                    sizes.add(size)
                else:
                    unknown = True
        return {"image_sizes": sorted(sizes), "has_unknown_sizes": unknown}

    async def check_image_compatibility(self, checksums: list[str], images_repo: ImagesRepository) -> list[dict]:
        """Read catalog eligibility without uploading, downloading, or creating templates.

        Other images in the selected batch count as prospective dependencies.
        Final installation still verifies the uploaded contents and dependencies.
        """
        selected = {checksum.lower() for checksum in checksums}
        available = {}
        results = []
        for checksum in dict.fromkeys(checksum.lower() for checksum in checksums):
            matches = []
            seen = set()
            for appliance, image_version in self._find_appliances_from_image_checksum(checksum):
                try:
                    ApplianceModel.model_validate(appliance.asdict())
                except ValidationError:
                    continue
                for version in appliance.versions or []:
                    name = version.get("name")
                    if name != image_version or (appliance.id, name) in seen:
                        continue
                    seen.add((appliance.id, name))
                    missing, downloadable = [], []
                    definitions = {image.get("filename"): image for image in appliance.images or []}
                    for filename in dict.fromkeys((version.get("images") or {}).values()):
                        definition = definitions.get(filename, {})
                        dependency_checksum = (definition.get("md5sum") or "").lower()
                        if dependency_checksum in selected:
                            continue
                        if dependency_checksum not in available:
                            available[dependency_checksum] = bool(
                                dependency_checksum and await images_repo.get_image_by_checksum(dependency_checksum)
                            )
                        if available[dependency_checksum]:
                            continue
                        if definition.get("direct_download_url"):
                            downloadable.append(filename)
                        else:
                            missing.append(filename)
                    matches.append(
                        {
                            "name": appliance.name,
                            "version": name,
                            "missing_images": missing,
                            "downloadable_images": downloadable,
                        }
                    )
            results.append({"checksum": checksum, "matches": matches})
        return results

    async def _download_image(
        self, image_dir: str, image_name: str, image_type: str, image_url: str, images_repo: ImagesRepository
    ) -> Image:
        """
        Download an image.
        """

        log.info(f"Downloading image '{image_name}' from '{image_url}'")
        image_path = os.path.join(image_dir, image_name)
        try:
            async with HTTPClient.get(image_url) as response:
                if response.status != 200:
                    raise ControllerError(f"Could not download '{image_name}' due to HTTP error code {response.status}")
                # Explicit paths keep dependencies in the appliance's selected directory.
                return await write_image(
                    image_path, image_path, response.content.iter_any(), images_repo, allow_raw_image=True
                )
        except (OSError, InvalidImageError) as e:
            raise ControllerError(f"Could not save {image_type} image '{image_path}': {e}")
        except ClientError as e:
            raise ControllerError(f"Could not connect to download '{image_name}': {e}")
        except TimeoutError:
            raise ControllerError(f"Timeout while downloading '{image_name}' from '{image_url}'")

    async def _find_appliance_version_images(
        self, appliance: Appliance, version: dict, images_repo: ImagesRepository, image_dir: str
    ) -> None:
        """
        Find all the images belonging to a specific appliance version.
        """

        version_images = version.get("images")
        if version_images:
            for appliance_key, appliance_file in version_images.items():
                for image in appliance.images or []:
                    if appliance_file == image.get("filename"):
                        image_checksum = image.get("md5sum")
                        image_in_db = await images_repo.get_image_by_checksum(image_checksum, image_dir)
                        if image_in_db is None:
                            image_in_db = await images_repo.get_image_by_checksum(image_checksum)
                        if image_in_db:
                            version_images[appliance_key] = self._image_reference(image_in_db)
                        else:
                            # check if the image is on disk but it not yet in the database
                            image_path = os.path.join(image_dir, appliance_file)
                            if os.path.exists(image_path):
                                async with image_lock(image_path):
                                    image_info = await read_image_info(image_path, allow_raw_image=True)
                                    if image_info["checksum"] != image_checksum:
                                        raise ControllerError(
                                            f"Image '{image_path}' does not match the appliance checksum"
                                        )
                                    try:
                                        image_in_db = await images_repo.save_verified_image(image_info)
                                        if image_in_db is None:
                                            raise ControllerError(f"Could not register image '{image_path}'")
                                        version_images[appliance_key] = self._image_reference(image_in_db)
                                    except SQLAlchemyError as e:
                                        raise ControllerError(f"Could not register image '{image_path}': {e}") from e
                            else:
                                # download the image if there is a direct download URL
                                direct_download_url = image.get("direct_download_url")
                                if direct_download_url:
                                    image_in_db = await self._download_image(
                                        image_dir, appliance_file, appliance.type, direct_download_url, images_repo
                                    )
                                    version_images[appliance_key] = self._image_reference(image_in_db)
                                else:
                                    raise ControllerError(f"Could not find '{appliance_file}'")

    @staticmethod
    def _image_reference(image: Image) -> str:
        directory = default_images_directory(image.image_type)
        if contained_path(image.path, directory):
            return os.path.relpath(image.path, directory).replace(os.sep, "/")
        return image.path

    async def _create_template(self, template_data, templates_repo, rbac_repo, current_user) -> dict:
        """
        Create a new template and return it as a dict.
        """

        try:
            template_create = schemas.TemplateCreate(**template_data)
        except ValidationError as e:
            raise ControllerError(message=f"Could not validate template data: {e}")
        template = await TemplatesService(templates_repo).create_template(template_create)
        # template_id = template.get("template_id")
        # await rbac_repo.add_permission_to_user_with_path(current_user.user_id, f"/templates/{template_id}/*")
        log.info(f"Template '{template.get('name')}' has been created")
        return template

    async def _appliance_to_template(self, appliance: Appliance, version: Optional[dict] = None) -> dict:
        """
        Get template data from appliance
        """

        from . import Controller

        template_data = ApplianceToTemplate().new_template(appliance.asdict(), version, "local")  # FIXME: "local"
        # download the custom symbol used by the template if it is missing;
        # the symbol can be defined at the appliance, version or settings level
        symbol = template_data.get("symbol")
        if symbol and not symbol.startswith(":/symbols/"):
            destination_path = os.path.join(Controller.instance().symbols.symbols_path(), symbol)
            if not os.path.exists(destination_path):
                await self._download_symbol(symbol, destination_path)
        return template_data

    async def install_appliances_from_image(
        self,
        image_path: str,
        image_checksum: str,
        images_repo: ImagesRepository,
        templates_repo: TemplatesRepository,
        rbac_repo: RbacRepository,
        current_user: schemas.User,
        image_dir: str,
    ) -> List[dict]:
        """
        Install appliances using an image checksum.

        Returns a manifest of what happened: one entry per attempted template,
        either {"status": "created", ...template fields} or
        {"status": "skipped", "name", "reason"}.
        """

        results: List[dict] = []
        appliances_info = self._find_appliances_from_image_checksum(image_checksum)
        for appliance, image_version in appliances_info:
            try:
                # Validate with discriminated union - automatically routes to correct version
                ApplianceModel.model_validate(appliance.asdict())
            except ValidationError as e:
                log.warning(f"Could not validate appliance '{appliance.id}': {e}")
                results.append(
                    {
                        "status": "skipped",
                        "name": appliance.name,
                        "reason": f"could not validate appliance '{appliance.id}': {e}",
                    }
                )
                continue
            if appliance.versions:
                for version in appliance.versions:
                    if version.get("name") == image_version:
                        try:
                            version = copy.deepcopy(version)
                            await self._find_appliance_version_images(appliance, version, images_repo, image_dir)
                            template_data = await self._appliance_to_template(appliance, version)
                            name = template_data.get("name")
                            existing = await templates_repo.get_template_by_name(name) if name else None
                            if existing is not None:
                                # never automatically create a second template with the same
                                # name: the name+version check in TemplatesService would allow
                                # duplicates when the appliance version differs, but two
                                # templates sharing a name is never what the user asked for here
                                log.warning(f"Template '{name}' already exists, skipping automatic template creation")
                                results.append(
                                    {
                                        "status": "skipped",
                                        "name": name,
                                        "reason": f"a template named '{name}' already exists",
                                    }
                                )
                                continue
                            template = await self._create_template(
                                template_data, templates_repo, rbac_repo, current_user
                            )
                            results.append(
                                {
                                    "status": "created",
                                    "template_id": str(template.get("template_id")),
                                    "name": template.get("name"),
                                    "version": template.get("version"),
                                    "template_type": template.get("template_type"),
                                }
                            )
                        except (ControllerError, InvalidImageError) as e:
                            log.warning(f"Could not automatically create template using image '{image_path}': {e}")
                            results.append(
                                {
                                    "status": "skipped",
                                    "name": appliance.name,
                                    "reason": str(e),
                                }
                            )
        return results

    async def install_appliance(
        self,
        appliance_id: UUID,
        version: str,
        images_repo: ImagesRepository,
        templates_repo: TemplatesRepository,
        rbac_repo: RbacRepository,
        current_user: schemas.User,
    ) -> dict:
        """
        Install a new appliance
        """

        appliance = self._appliances.get(str(appliance_id))
        if not appliance:
            raise ControllerNotFoundError(message=f"Could not find appliance '{appliance_id}'")

        try:
            # Validate with discriminated union - automatically routes to correct version
            ApplianceModel.model_validate(appliance.asdict())
        except ValidationError as e:
            raise ControllerError(message=f"Could not validate appliance '{appliance_id}': {e}")

        if version:
            if not appliance.versions:
                raise ControllerBadRequestError(message=f"Appliance '{appliance_id}' do not have versions")

            for appliance_version_info in appliance.versions:
                if appliance_version_info.get("name") == version:
                    try:
                        appliance_version_info = copy.deepcopy(appliance_version_info)
                        template_type = ApplianceToTemplate().get_template_type(
                            appliance.asdict(), appliance_version_info
                        )
                        if template_type != "docker":
                            # docker appliances have no image files to find or download
                            image_dir = default_images_directory(template_type)
                            await self._find_appliance_version_images(
                                appliance, appliance_version_info, images_repo, image_dir
                            )
                    except InvalidImageError as e:
                        raise ControllerError(message=f"Image error: {e}")
                    template_data = await self._appliance_to_template(appliance, appliance_version_info)
                    return await self._create_template(template_data, templates_repo, rbac_repo, current_user)

            raise ControllerNotFoundError(message=f"Could not find version '{version}' in appliance '{appliance_id}'")

        else:
            if appliance.versions:
                # TODO: install appliance versions based on available images
                raise ControllerBadRequestError(
                    message=f"Selecting a version is required to install appliance '{appliance_id}'"
                )

            template_data = await self._appliance_to_template(appliance)
            return await self._create_template(template_data, templates_repo, rbac_repo, current_user)

    def load_appliances(self, symbol_theme: Optional[str] = None) -> None:
        """
        Loads appliance files from disk.
        """

        self._appliances = {}
        for directory, builtin in (
            (
                self.builtin_appliances_path(),
                True,
            ),
            (
                self._custom_appliances_path(),
                False,
            ),
        ):
            if directory and os.path.isdir(directory):
                for file in os.listdir(directory):
                    if not file.endswith(".gns3a") and not file.endswith(".gns3appliance"):
                        continue
                    path = os.path.join(directory, file)
                    try:
                        with open(path, encoding="utf-8") as f:
                            appliance = Appliance(path, json.load(f), builtin=builtin)
                            json_data = appliance.asdict()  # Check if loaded without error
                            if appliance.status != "broken":
                                # Validate using discriminated union - automatically routes to correct version
                                log.debug(
                                    f"Validating appliance '{appliance.id}' with registry version {appliance.registry_version}"
                                )
                                ApplianceModel.model_validate(json_data)
                                appliance.convert_device_type()
                                self._appliances[appliance.id] = appliance
                            if not appliance.symbol or appliance.symbol.startswith(":/symbols/"):
                                # use a default symbol if the appliance has none set already
                                # built-in symbols are prefixed with ":/symbols/"
                                default_symbol = self._get_default_symbol(json_data, symbol_theme)
                                if default_symbol:
                                    appliance.symbol = default_symbol
                    except (ValueError, OSError, KeyError, ValidationError) as e:
                        log.warning("Cannot load appliance file '%s': %s", path, e)
                        continue

    def _get_default_symbol(self, appliance: dict, symbol_theme: Optional[str]) -> str:
        """
        Returns the default symbol for a given appliance.
        """

        from . import Controller

        controller = Controller.instance()
        if not symbol_theme:
            symbol_theme = controller.symbols.theme
        category = appliance["category"]
        # pick the default symbol for the appliance based on the category
        if category == "guest":
            if appliance.get("registry_version", 0) >= 8:
                # registry version 8: the emulator type comes from the default
                # settings set (or the only one present), not a top-level block
                settings = appliance.get("settings") or []
                selected = next((s for s in settings if s.get("default")), settings[0] if settings else None)
                if selected and selected.get("template_type") == "docker":
                    return controller.symbols.get_default_symbol("docker.svg", symbol_theme)
                if selected:
                    return controller.symbols.get_default_symbol("client_vm.svg", symbol_theme)
            elif "docker" in appliance:
                return controller.symbols.get_default_symbol("docker.svg", symbol_theme)
            elif "qemu" in appliance:
                return controller.symbols.get_default_symbol("client_vm.svg", symbol_theme)
        return controller.symbols.get_default_symbol(category + ".svg", symbol_theme)

    async def download_custom_symbols(self) -> None:
        """
        Download custom appliance symbols from our GitHub registry repository.
        """

        from . import Controller

        symbol_dir = Controller.instance().symbols.symbols_path()
        self.load_appliances()
        for appliance in self._appliances.values():
            symbol = appliance.symbol
            if symbol and not symbol.startswith(":/symbols/"):
                destination_path = os.path.join(symbol_dir, symbol)
                if not os.path.exists(destination_path):
                    await self._download_symbol(symbol, destination_path)

        # refresh the symbol cache
        Controller.instance().symbols.list()

    async def _download_symbol(self, symbol: str, destination_path: str) -> None:
        """
        Download a custom appliance symbol from our GitHub registry repository.
        """

        symbol_url = f"https://raw.githubusercontent.com/GNS3/gns3-registry/master/symbols/{symbol}"
        log.info(f"Downloading symbol '{symbol}'")
        async with HTTPClient.get(symbol_url) as response:
            if response.status != 200:
                log.warning(
                    f"Could not retrieve appliance symbol {symbol} from GitHub due to HTTP error code {response.status}"
                )
            else:
                try:
                    symbol_data = await response.read()
                    log.info(f"Saving {symbol} symbol to {destination_path}")
                    with open(destination_path, "wb") as f:
                        f.write(symbol_data)
                except TimeoutError:
                    log.warning(f"Timeout while downloading '{symbol_url}'")
                except OSError as e:
                    log.warning(f"Could not write appliance symbol '{destination_path}': {e}")

    @locking
    async def download_appliances(self) -> None:
        """
        Downloads appliance files from GitHub registry repository.
        """

        try:
            headers = {}
            if self._appliances_etag:
                log.info(f"Checking if appliances are up-to-date (ETag {self._appliances_etag})")
                headers["If-None-Match"] = self._appliances_etag

            async with HTTPClient.get(
                "https://api.github.com/repos/GNS3/gns3-registry/contents/appliances", headers=headers
            ) as response:
                if response.status == 304:
                    log.info(f"Appliances are already up-to-date (ETag {self._appliances_etag})")
                    return
                elif response.status != 200:
                    raise ControllerError(
                        f"Could not retrieve appliances from GitHub due to HTTP error code {response.status}"
                    )
                etag = response.headers.get("ETag")
                if etag:
                    self._appliances_etag = etag
                    from . import Controller

                    Controller.instance().save()
                json_data = await response.json()
            appliances_dir = self.builtin_appliances_path()
            downloaded_appliance_files = []
            for appliance in json_data:
                if appliance["type"] == "file":
                    appliance_name = appliance["name"]
                    log.info("Download appliance file from '{}'".format(appliance["download_url"]))
                    async with HTTPClient.get(appliance["download_url"]) as response:
                        if response.status != 200:
                            log.warning(
                                "Could not download '{}' due to HTTP error code {}".format(
                                    appliance["download_url"], response.status
                                )
                            )
                            continue
                        try:
                            appliance_data = await response.read()
                        except TimeoutError:
                            log.warning("Timeout while downloading '{}'".format(appliance["download_url"]))
                            continue
                        path = os.path.join(appliances_dir, appliance_name)
                        try:
                            log.info(f"Saving {appliance_name} file to {path}")
                            with open(path, "wb") as f:
                                f.write(appliance_data)
                        except OSError as e:
                            raise ControllerError(f"Could not write appliance file '{path}': {e}")
                        downloaded_appliance_files.append(appliance_name)

            # delete old appliance files
            for filename in os.listdir(appliances_dir):
                file_path = os.path.join(appliances_dir, filename)
                if filename in downloaded_appliance_files:
                    continue
                try:
                    if os.path.isfile(file_path) or os.path.islink(file_path):
                        log.info(f"Deleting old appliance file {file_path}")
                        os.unlink(file_path)
                except OSError as e:
                    log.warning(f"Could not delete old appliance file '{file_path}': {e}")
                    continue

        except ValueError as e:
            raise ControllerError(f"Could not read appliances information from GitHub: {e}")

        # download the custom symbols
        await self.download_custom_symbols()
