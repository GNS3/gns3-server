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

import copy
import json
import logging
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gns3server.controller.appliance import Appliance
from gns3server.controller.appliance_manager import ApplianceManager


def _v8_appliance(settings, versions=None):
    """
    A minimal but fully valid registry version 8 appliance (it must pass
    ApplianceModel validation, like appliances loaded by load_appliances).
    """

    data = {
        "registry_version": 8,
        "appliance_id": str(uuid.uuid4()),
        "name": "Test appliance",
        "category": "router",
        "description": "Appliance description",
        "vendor_name": "Test vendor",
        "vendor_url": "https://example.com/",
        "product_name": "Test product",
        "status": "stable",
        "maintainer": "Test maintainer",
        "maintainer_email": "maintainer@example.com",
        "symbol": ":/symbols/router.svg",
        "settings": settings,
    }
    if versions:
        data["versions"] = versions
    return data


class _FakeTemplatesService:
    """
    Stands in for TemplatesService so install_appliance can be exercised
    without a controller instance or database.
    """

    created = []

    def __init__(self, templates_repo):
        self._templates_repo = templates_repo

    async def create_template(self, template_create):
        _FakeTemplatesService.created.append(template_create)
        return {"name": template_create.name}


@pytest.mark.asyncio
async def test_install_docker_version_skips_image_resolution(monkeypatch):
    """
    v8 docker appliances have no image files: installing a version must not
    resolve an image directory (default_images_directory does not support
    docker) nor iterate the appliance images list.
    """

    _FakeTemplatesService.created = []
    appliance_data = _v8_appliance(
        [
            {
                "name": "default",
                "default": True,
                "template_type": "docker",
                "template_properties": {"image": "xrd:latest"},
            },
        ],
        versions=[{"name": "1.0", "images": {"image": "xrd:1.0"}}],
    )
    manager = ApplianceManager()
    appliance = Appliance("test.gns3a", appliance_data)
    manager._appliances[appliance.id] = appliance

    def _boom(image_type):
        raise AssertionError(f"default_images_directory must not be called for docker (got '{image_type}')")

    monkeypatch.setattr("gns3server.controller.appliance_manager.default_images_directory", _boom)
    monkeypatch.setattr("gns3server.controller.appliance_manager.TemplatesService", _FakeTemplatesService)

    await manager.install_appliance(uuid.UUID(appliance.id), "1.0", None, None, None, None)

    assert len(_FakeTemplatesService.created) == 1
    template = _FakeTemplatesService.created[0].model_dump()
    assert template["template_type"] == "docker"
    # the version image name is injected into the template
    assert template["image"] == "xrd:1.0"
    # appliance metadata survives the install and validates through TemplateCreate
    metadata = template["appliance_metadata"]
    assert metadata["vendor_name"] == "Test vendor"
    assert metadata["appliance_id"] == appliance.id


@pytest.mark.asyncio
async def test_install_iou_version_maps_image_to_path(monkeypatch, tmp_path):
    """
    v8 IOU versions install: the version image is mapped to the template
    path (an IOU template has no 'image' field).
    """

    _FakeTemplatesService.created = []
    appliance_data = _v8_appliance(
        [
            {
                "name": "default",
                "default": True,
                "template_type": "iou",
                "template_properties": {"ethernet_adapters": 4, "ram": 256},
            },
        ],
        versions=[{"name": "15.9", "images": {"image": "i86bi-linux-l3-15.9.bin"}}],
    )
    manager = ApplianceManager()
    appliance = Appliance("test.gns3a", appliance_data)
    manager._appliances[appliance.id] = appliance

    monkeypatch.setattr(
        "gns3server.controller.appliance_manager.default_images_directory",
        lambda image_type: str(tmp_path),
    )
    monkeypatch.setattr("gns3server.controller.appliance_manager.TemplatesService", _FakeTemplatesService)

    await manager.install_appliance(uuid.UUID(appliance.id), "15.9", None, None, None, None)

    assert len(_FakeTemplatesService.created) == 1
    template = _FakeTemplatesService.created[0].model_dump()
    assert template["template_type"] == "iou"
    assert template["path"] == "i86bi-linux-l3-15.9.bin"
    assert "image" not in template


@pytest.mark.asyncio
async def test_install_version_not_found(monkeypatch):
    manager = ApplianceManager()
    appliance_data = _v8_appliance(
        [{"name": "only", "default": True, "template_type": "docker", "template_properties": {"image": "xrd:latest"}}],
        versions=[{"name": "1.0", "images": {"image": "xrd:1.0"}}],
    )
    appliance = Appliance("test.gns3a", appliance_data)
    manager._appliances[appliance.id] = appliance

    from gns3server.controller.controller_error import ControllerNotFoundError

    with pytest.raises(ControllerNotFoundError):
        await manager.install_appliance(uuid.UUID(appliance.id), "9.9", None, None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dependency_state",
    ["missing", "selected", "existing", "downloadable"],
)
async def test_image_compatibility_accounts_for_dependencies_without_installing(dependency_state):
    data = json.loads(Path("gns3server/appliances/empty-vm.gns3a").read_text())
    primary, dependency = data["images"][:2]
    if dependency_state != "downloadable":
        dependency.pop("direct_download_url")
    data["images"] = [primary, dependency]
    data["versions"] = [
        {
            "name": primary["version"],
            "images": {"hda_disk_image": primary["filename"], "hdb_disk_image": dependency["filename"]},
        }
    ]
    original = copy.deepcopy(data)
    appliance = Appliance("test.gns3a", data)
    manager = ApplianceManager()
    manager._appliances[appliance.id] = appliance
    repo = AsyncMock()
    repo.get_image_by_checksum.return_value = object() if dependency_state == "existing" else None
    manager._download_image = AsyncMock()
    manager._create_template = AsyncMock()
    checksums = [primary["md5sum"]]
    if dependency_state == "selected":
        checksums.append(dependency["md5sum"])
    result = await manager.check_image_compatibility(checksums, repo)
    match = result[0]["matches"][0]
    assert match["name"] == "Empty VM"
    assert match["version"] == primary["version"]
    assert match["missing_images"] == ([dependency["filename"]] if dependency_state == "missing" else [])
    assert match["downloadable_images"] == ([dependency["filename"]] if dependency_state == "downloadable" else [])
    manager._download_image.assert_not_awaited()
    manager._create_template.assert_not_awaited()
    assert appliance._data == original


@pytest.mark.asyncio
async def test_image_compatibility_returns_no_matches_for_custom_checksum():
    manager = ApplianceManager()
    repo = AsyncMock()
    result = await manager.check_image_compatibility(["A" * 32, "a" * 32], repo)
    assert result == [{"checksum": "a" * 32, "matches": []}]
    repo.get_image_by_checksum.assert_not_awaited()


def test_image_catalog_filter_is_conservative_and_does_not_match_by_filename():
    manager = ApplianceManager()
    manager._appliances = {
        "a": SimpleNamespace(
            images=[
                {"md5sum": "a" * 32, "filesize": 123, "filename": "router.qcow2"},
                {"md5sum": "b" * 32, "filesize": 123},
                {"filesize": 456},
            ]
        )
    }
    assert manager.image_compatibility_catalog() == {"image_sizes": [123], "has_unknown_sizes": False}
    manager._appliances["a"].images.append({"md5sum": "c" * 32})
    assert manager.image_compatibility_catalog()["has_unknown_sizes"] is True


def test_load_appliances_logs_warning_for_invalid_file(tmp_path, monkeypatch, caplog):
    """
    An appliance file that fails ApplianceModel validation is skipped and the
    failure is logged as a warning, not printed to bare stdout.
    """

    builtin_dir = tmp_path / "builtin"
    custom_dir = tmp_path / "custom"
    builtin_dir.mkdir()
    custom_dir.mkdir()
    monkeypatch.setattr(ApplianceManager, "builtin_appliances_path", lambda self: str(builtin_dir))
    monkeypatch.setattr(ApplianceManager, "_custom_appliances_path", lambda self: str(custom_dir))

    appliance_data = _v8_appliance(
        [
            {
                "name": "default",
                "default": True,
                "template_type": "docker",
                "template_properties": {"image": "test-image:latest"},
            },
        ]
    )
    # a custom symbol keeps load_appliances away from the controller instance
    appliance_data["symbol"] = "test_symbol.svg"
    (builtin_dir / "valid.gns3a").write_text(json.dumps(appliance_data))

    invalid_data = copy.deepcopy(appliance_data)
    # an unknown registry version is rejected by the schema union (and must
    # stay rejected: do not pick a version that a future schema may accept)
    invalid_data["registry_version"] = 7
    (custom_dir / "invalid.gns3a").write_text(json.dumps(invalid_data))

    manager = ApplianceManager()
    with caplog.at_level(logging.WARNING, logger="gns3server.controller.appliance_manager"):
        manager.load_appliances()

    assert appliance_data["appliance_id"] in manager._appliances
    warnings = [record for record in caplog.records if "Cannot load appliance file" in record.getMessage()]
    assert len(warnings) == 1
    assert str(custom_dir / "invalid.gns3a") in warnings[0].getMessage()
