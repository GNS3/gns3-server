#!/usr/bin/env python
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

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Callable, List, Optional, cast

from sqlalchemy import delete, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

import gns3server.db.models as models
from gns3server.utils.image_inventory import fingerprint, image_lock, normalized_path

from .base import BaseRepository

log = logging.getLogger(__name__)


@dataclass
class PruneCandidate:
    """An image that pruning would delete."""

    image_id: int
    filename: str
    path: str
    image_size: int
    checksum: Optional[str] = None
    file_fingerprint: Optional[str] = None
    image_type: Optional[str] = None


@dataclass
class PruneReport:
    """Outcome of a prune run."""

    deleted: list[PruneCandidate] = field(default_factory=list)
    # confirmed candidates that could not be pruned anymore (a template or
    # project started using them, or the image changed concurrently)
    skipped: list[str] = field(default_factory=list)
    bytes_freed: int = 0


class ImagesRepository(BaseRepository):
    def __init__(self, db_session: AsyncSession) -> None:

        super().__init__(db_session)

    async def get_image(self, image_path: str, *, refresh: bool = False) -> Optional[models.Image]:
        """
        Get an image by its path.
        """

        image_dir, image_name = os.path.split(image_path)
        if os.path.isabs(image_path):
            query = select(models.Image).where(models.Image.path == image_path)
        elif image_dir:
            query = select(models.Image).where(
                models.Image.filename == image_name, models.Image.path.endswith(os.sep + image_path, autoescape=True)
            )
        else:
            query = select(models.Image).where(models.Image.filename == image_name)
        result = await self._db_session.execute(query.execution_options(populate_existing=refresh))
        return result.scalars().one_or_none()

    async def get_image_by_checksum(self, checksum: str, image_dir: Optional[str] = None) -> Optional[models.Image]:
        """
        Get an image by its checksum.
        """

        query = select(models.Image).where(models.Image.checksum == checksum).order_by(models.Image.image_id)
        result = await self._db_session.execute(query)
        for image in result.scalars().all():
            if image_dir and normalized_path(os.path.dirname(image.path)) != normalized_path(image_dir):
                continue
            if await self.is_usable(image):
                return image
        return None

    async def is_usable(self, image: models.Image) -> bool:
        """Validate a checksum candidate without trusting stale catalog/sidecar data."""
        from gns3server.utils.images import InvalidImageError, inspect_image_file

        try:
            current = await asyncio.to_thread(fingerprint, image.path)
            if image.availability == "available" and image.file_fingerprint == current:
                return True
            info = await asyncio.to_thread(inspect_image_file, image.path, image.image_type, True)
            return info["checksum"] == image.checksum and info["image_size"] == image.image_size
        except (OSError, InvalidImageError):
            return False

    async def get_images(self, image_type=None, availability=None, name=None) -> List[models.Image]:
        """
        Get all images.
        """

        if image_type:
            query = select(models.Image).where(models.Image.image_type == image_type)
        else:
            query = select(models.Image)
        if availability:
            query = query.where(models.Image.availability == availability)
        if name is not None:
            query = query.where(models.Image.filename == name)
        # eager-load the template association: the list endpoint reports
        # templates_count, and lazy loading is not allowed on async sessions
        query = query.options(selectinload(models.Image.templates))
        result = await self._db_session.execute(query)
        return list(result.scalars().all())

    async def get_image_templates(self, image_id: int) -> List[models.Template]:
        """
        Get all templates that an image belongs to.
        """

        query = select(models.Template).join(models.Template.images).filter(models.Image.image_id == image_id)

        result = await self._db_session.execute(query)
        return list(result.scalars().all())

    async def add_image(
        self, image_name, image_type, image_size, path, checksum, checksum_algorithm, file_fingerprint=None
    ) -> models.Image:
        """
        Create a new image.
        """

        db_image = models.Image(
            image_id=None,
            filename=image_name,
            image_type=image_type,
            image_size=image_size,
            path=path,
            checksum=checksum,
            checksum_algorithm=checksum_algorithm,
            file_fingerprint=file_fingerprint,
            availability="available" if file_fingerprint else "unknown",
        )

        self._db_session.add(db_image)
        try:
            await self._db_session.commit()
        except Exception:
            await self._db_session.rollback()
            raise
        await self._db_session.refresh(db_image)
        return db_image

    async def update_image(self, image_path: str, checksum: str, checksum_algorithm: str) -> Optional[models.Image]:
        """
        Update an image.
        """

        query = (
            update(models.Image)
            .where(models.Image.path == image_path)
            .values(checksum=checksum, checksum_algorithm=checksum_algorithm)
        )

        await self._db_session.execute(query)
        await self._db_session.commit()
        image_db = await self.get_image(image_path)
        if image_db:
            await self._db_session.refresh(image_db)  # force refresh of updated_at value
        return image_db

    async def save_verified_image(self, info: dict) -> Optional[models.Image]:
        """Upsert an exact path, preserving template associations and the image ID.

        Callers coordinate publication/inspection with image_lock(). Each commit
        is short, and a concurrent insert from a legacy caller is retried safely.
        """
        values = dict(info)
        values["filename"] = values.pop("image_name")
        values.update(
            availability="available",
            last_error=None,
            last_seen_at=datetime.now(UTC).replace(tzinfo=None),
            last_verified_at=datetime.now(UTC).replace(tzinfo=None),
        )
        for attempt in range(2):
            try:
                image = (
                    await self._db_session.execute(
                        select(models.Image)
                        .where(models.Image.path == info["path"])
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
                if image is None:
                    # A legacy spelling (e.g. /images/QEMU/./disk.qcow2) can
                    # refer to the same destination restored by an API upload.
                    candidates = (
                        (
                            await self._db_session.execute(
                                select(models.Image).where(models.Image.filename == values["filename"])
                            )
                        )
                        .scalars()
                        .all()
                    )
                    aliases = [
                        candidate
                        for candidate in candidates
                        if normalized_path(candidate.path) == normalized_path(info["path"])
                    ]
                    if len(aliases) > 1:
                        raise MultipleResultsFound("Ambiguous image path aliases; manual review required")
                    if aliases:
                        image = aliases[0]
                        values["path"] = image.path
                if image is None:
                    image = models.Image(**values)
                    self._db_session.add(image)
                else:
                    for key, value in values.items():
                        setattr(image, key, value)
                await self._db_session.commit()
                await self._db_session.refresh(image)
                return image
            except IntegrityError:
                await self._db_session.rollback()
                if attempt:
                    raise
            except Exception:
                await self._db_session.rollback()
                raise
        return None

    async def delete_image_exact(self, image_id: int) -> bool:
        result = await self._db_session.execute(delete(models.Image).where(models.Image.image_id == image_id))
        await self._db_session.commit()
        return cast(CursorResult, result).rowcount > 0

    async def delete_image(self, image_path: str) -> bool:
        """
        Delete an image.
        """

        image_dir, image_name = os.path.split(image_path)
        if os.path.isabs(image_path):
            query = delete(models.Image).where(models.Image.path == image_path)
        elif image_dir:
            query = (
                delete(models.Image)
                .where(
                    models.Image.filename == image_name,
                    models.Image.path.endswith(os.sep + image_path, autoescape=True),
                )
                .execution_options(synchronize_session=False)
            )
        else:
            query = delete(models.Image).where(models.Image.filename == image_name)
        result = await self._db_session.execute(query)
        await self._db_session.commit()
        return cast(CursorResult, result).rowcount > 0

    async def get_prunable_images(
        self, skip_images: Optional[list[str]] = None, is_in_use: Optional[Callable] = None
    ) -> list[PruneCandidate]:
        """
        List the images that pruning would delete: not attached to any
        template, not in the skip list, and not referenced by any project.
        """

        query = select(models.Image).filter(~models.Image.templates.any())
        result = await self._db_session.execute(query)
        # Snapshot scalar values; commits can expire ORM instances.
        images = [
            (
                image.image_id,
                str(image.filename),
                image.path,
                cast(Optional[str], image.checksum),
                cast(Optional[str], image.file_fingerprint),
                int(image.image_size or 0),
                cast(Optional[str], image.image_type),
            )
            for image in result.scalars().all()
        ]
        candidates = []
        for image_id, filename, path, checksum, file_fingerprint, image_size, image_type in images:
            if skip_images and filename in skip_images:
                continue
            if is_in_use and is_in_use(filename):
                continue
            candidates.append(
                PruneCandidate(
                    image_id=image_id,
                    filename=filename,
                    path=path,
                    image_size=image_size,
                    checksum=checksum,
                    file_fingerprint=file_fingerprint,
                    image_type=image_type,
                )
            )
        return candidates

    async def prune_images(
        self,
        skip_images: Optional[list[str]] = None,
        is_in_use: Optional[Callable] = None,
        allowed_records: Optional[frozenset[tuple[int, Optional[str], Optional[str]]]] = None,
    ) -> PruneReport:
        """
        Prune images not attached to any template.

        When allowed_records is given, only those images are considered:
        the (image id, checksum, file fingerprint) set confirmed by a prune
        preview. Anything that became prunable since the preview — or whose
        contents changed, including a row reusing a deleted image's id —
        is left untouched. Every candidate is re-checked before deletion,
        so images that gained a template or a project reference in the
        meantime are skipped.
        """

        query = select(models.Image).filter(~models.Image.templates.any())
        result = await self._db_session.execute(query)
        # Snapshot scalar values; commits can expire ORM instances.
        images = [
            (
                image.image_id,
                str(image.filename),
                image.path,
                cast(Optional[str], image.checksum),
                cast(Optional[str], image.file_fingerprint),
                int(image.image_size or 0),
                cast(Optional[str], image.image_type),
            )
            for image in result.scalars().all()
        ]
        report = PruneReport()
        errors = []
        for image_id, filename, path, checksum, file_fingerprint, image_size, image_type in images:
            if allowed_records is not None and (image_id, checksum, file_fingerprint) not in allowed_records:
                continue
            if skip_images and filename in skip_images:
                continue
            async with image_lock(path):
                # refresh by primary key: a path spelling lookup can be
                # ambiguous (legacy relative rows), an id never is
                current = (
                    await self._db_session.execute(
                        select(models.Image)
                        .where(models.Image.image_id == image_id)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
                if current is None or (
                    current.image_id,
                    cast(Optional[str], current.checksum),
                    cast(Optional[str], current.file_fingerprint),
                ) != (
                    image_id,
                    checksum,
                    file_fingerprint,
                ):
                    report.skipped.append(filename)
                    continue  # A concurrent request removed or replaced this image.
                if await self.get_image_templates(image_id) or (is_in_use and is_in_use(filename)):
                    report.skipped.append(filename)
                    continue
                file_removed = False
                try:
                    os.remove(path)
                    file_removed = True
                except FileNotFoundError:
                    pass  # nothing to free: only the stale row is removed
                except OSError as e:
                    errors.append(f"{path}: {e}")
                    continue
                # do not leave the cached checksum sidecar behind: a different
                # file re-uploaded under the same name must not inherit the old
                # digest (local import: utils.images imports this module)
                from gns3server.utils.images import remove_checksum

                try:
                    remove_checksum(path)
                except OSError as e:
                    log.warning("Could not remove checksum sidecar of '%s': %s", path, e)
                if await self.delete_image_exact(image_id):
                    report.deleted.append(
                        PruneCandidate(
                            image_id=image_id,
                            filename=filename,
                            path=path,
                            image_size=image_size,
                            checksum=checksum,
                            file_fingerprint=file_fingerprint,
                            image_type=image_type,
                        )
                    )
                    if file_removed:
                        report.bytes_freed += image_size
        log.info(f"{len(report.deleted)} image(s) have been deleted")
        if errors:
            from gns3server.controller.controller_error import ControllerError

            raise ControllerError("Could not delete image files: " + "; ".join(errors))
        return report
