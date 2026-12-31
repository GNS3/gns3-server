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
One-time confirmation tokens for image pruning.

Pruning deletes every image that is not attached to a template and not
referenced by any project — exactly the window where hard-to-reobtain
images live (uploaded but not yet templated, or their template was
deleted). To keep bulk deletion deliberate, DELETE /v3/images/prune
requires a token minted by POST /v3/images/prune/preview: the preview
returns the exact candidate list, and the token is bound to it by
contents — (id, checksum, file fingerprint) triples — not by id alone.
Only images from the confirmed set are considered for deletion;
everything that became prunable after the preview is left for the next
preview.

Tokens are single-use: executing the prune consumes them, so a replayed
request cannot resurrect a stale confirmation. They follow the same
short-ticket family as access tickets and, like them, vanish on restart —
clients simply run the preview again.
"""

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)

# Same short-ticket family as access tickets ("gns3t_"): distinguishes
# tickets from JWTs (which contain dots) and API keys ("gns3_")
PRUNE_TOKEN_PREFIX = "gns3t_"  # noqa: S105 -- opaque ticket prefix, not a secret
DEFAULT_PRUNE_TOKEN_TTL = 300  # seconds

# An image identity: the database id plus the content pair that pins the
# exact row contents the user confirmed. The id alone is not enough:
# SQLite can hand a deleted row's id to a freshly uploaded image, and a
# replaced file can keep its row id.
ImageRecord = tuple[int, Optional[str], Optional[str]]


@dataclass
class ImagePruneToken:
    image_records: frozenset[ImageRecord]  # the confirmed prunable set
    expires_at: float = 0.0  # time.monotonic() based


class ImagePruneTokenStore:
    """
    In-memory store of prune confirmation tokens.

    Same single-process assumptions as AccessTicketService: minting and
    consuming share one dict, whose get/set/del are atomic under the GIL
    and whose keys are random, so no locking is needed.
    """

    def __init__(self, ttl: int = DEFAULT_PRUNE_TOKEN_TTL) -> None:
        self._ttl = ttl
        self._tokens: dict[str, ImagePruneToken] = {}

    @property
    def ttl(self) -> int:
        return self._ttl

    def mint(self, image_records: list[ImageRecord]) -> str:
        token = PRUNE_TOKEN_PREFIX + secrets.token_urlsafe(12)
        self._sweep_expired()
        self._tokens[token] = ImagePruneToken(
            image_records=frozenset(image_records),
            expires_at=time.monotonic() + self._ttl,
        )
        return token

    def consume(self, token: str) -> ImagePruneToken | None:
        """
        One-time redemption: a valid, unexpired token is removed from the
        store and returned; anything else (unknown, expired, already used)
        returns None.
        """

        record = self._tokens.get(token)
        if record is None:
            return None
        # Remove before the expiry check so an expired token is discarded too.
        del self._tokens[token]
        if time.monotonic() >= record.expires_at:
            return None
        return record

    def _sweep_expired(self) -> None:
        now = time.monotonic()
        for token in [t for t, record in self._tokens.items() if now >= record.expires_at]:
            del self._tokens[token]
