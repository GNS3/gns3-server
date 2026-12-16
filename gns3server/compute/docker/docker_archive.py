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
Format detection for Docker image archive streams.

The image load endpoint receives two kinds of tar streams that users cannot
tell apart: an archive produced by ``docker save`` (or an OCI image layout),
which the daemon loads with POST /images/load, and a plain rootfs filesystem
tarball as shipped by some vendors (Arista cEOS for example), which must be
imported with ``docker import`` semantics (Engine API POST /images/create).

Only the head of the stream is decoded to make the call: the compression is
detected by magic bytes, then the first tar entries are classified until one
format shows its signature. The bytes read while sniffing are chained back
in front of the stream, so the archive reaches the daemon exactly once.
"""

import bz2
import json
import lzma
import re
import zlib
from collections.abc import AsyncIterator

DOCKER_SAVE = "docker-save"
ROOTFS = "rootfs"

# Magic bytes of the compression formats the daemon accepts on both
# endpoints, so compression never changes the routing: it is only decoded
# far enough to read the first tar entries. zstd has no decompressor in the
# standard library: a zstd stream cannot be inspected and is sent to the
# load endpoint, which is what the endpoint did before detection existed.
_COMPRESSION_MAGICS = (
    (b"\xfd7zXZ\x00", "xz"),
    (b"\x1f\x8b", "gzip"),
    (b"BZh", "bzip2"),
    (b"\x28\xb5\x2f\xfd", None),  # zstd: recognized, not inspectable
)

# Magic detection must see enough of the stream to match the longest magic:
# streams may yield arbitrarily small chunks, so the head is buffered until
# the longest one could match before anything is classified.
_MAX_MAGIC_LENGTH = max(len(magic) for magic, _ in _COMPRESSION_MAGICS)

# Entries of a docker save archive: layer directories named by the 64 hex
# characters of their content hash, the files stored under them, the
# top-level <hash>.tar / <hash>.json blobs of the buildah/podman layout
# (Juniper cJunosEvolved for example), and the blobs/ tree of an OCI
# layout. No rootfs tarball carries such paths.
_SAVE_HASH_ENTRY_RE = re.compile(r"^[0-9a-f]{64}(/|\.tar$|\.json$|$)")

# Both formats show their signature within the first entries: stop sniffing
# after this much decompressed data and fall back on what was seen.
_SNIFF_LIMIT = 512 * 1024

# Filesystem entries that convince us the stream is a rootfs tarball.
_MIN_ROOTFS_ENTRIES = 2

_TAR_BLOCK_SIZE = 512

_DECOMPRESSION_ERRORS = (zlib.error, lzma.LZMAError, EOFError, ValueError, OSError)


def _make_decompressor(compression: str | None):
    """A streaming decompressor for the detected compression, or None to pass the bytes through."""

    if compression == "gzip":
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    if compression == "bzip2":
        return bz2.BZ2Decompressor()
    if compression == "xz":
        return lzma.LZMADecompressor()
    return None


def _padded_size(size: int) -> int:
    """Size of a tar entry, including the padding up to the next block boundary."""

    return size + (-size % _TAR_BLOCK_SIZE)


def _classify_entry(name: str) -> str | None:
    """Decide from an entry name alone. None means the entry carries no evidence."""

    if name.startswith("blobs/") or _SAVE_HASH_ENTRY_RE.match(name):
        return DOCKER_SAVE
    if name in ("oci-layout", "repositories"):
        return DOCKER_SAVE
    return None


def _is_save_manifest(name: str, data: bytes) -> bool:
    """
    True if the content of a manifest-like entry has the shape of its
    docker save counterpart. Rootfs tarballs may legitimately carry a file
    with the same name, so the name alone is not enough.
    """

    try:
        content = json.loads(data)
    except ValueError:
        return False
    if name == "manifest.json":
        return (
            isinstance(content, list)
            and len(content) > 0
            and all(
                isinstance(item, dict) and "Config" in item and isinstance(item.get("Layers"), list) for item in content
            )
        )
    # index.json of an OCI image layout
    return isinstance(content, dict) and isinstance(content.get("manifests"), list)


class _HeadClassifier:
    """Incremental tar header scanner over the decompressed head of a stream."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._offset = 0
        self._rootfs_entries = 0

    def fallback(self) -> str:
        """Verdict when the stream ended or the sniff limit was reached without a decision."""

        return ROOTFS if self._rootfs_entries else DOCKER_SAVE

    def feed(self, data: bytes) -> str | None:
        """Consume newly decompressed bytes, and return a verdict once one is reached."""

        self._buffer.extend(data)
        buf = self._buffer
        while True:
            if len(buf) - self._offset < _TAR_BLOCK_SIZE:
                return None  # wait for the next header block
            block = bytes(buf[self._offset : self._offset + _TAR_BLOCK_SIZE])
            if block.count(0) == _TAR_BLOCK_SIZE:
                return self.fallback()  # end of archive
            name = block[:100].split(b"\0", 1)[0].decode("utf-8", errors="replace")
            prefix = block[345:500].split(b"\0", 1)[0]
            if prefix:
                name = prefix.decode("utf-8", errors="replace") + "/" + name
            typeflag = block[156:157]
            size = _entry_size(block)

            if typeflag in (b"x", b"g", b"L", b"K"):
                # pax / GNU metadata entries carry no evidence either way
                self._offset += _TAR_BLOCK_SIZE + _padded_size(size)
                continue

            if name in ("manifest.json", "index.json") and typeflag in (b"0", b"\0", b""):
                content_start = self._offset + _TAR_BLOCK_SIZE
                if len(buf) < content_start + size:
                    return None  # wait for the content of the entry
                if _is_save_manifest(name, bytes(buf[content_start : content_start + size])):
                    return DOCKER_SAVE
                # an impostor inside a rootfs: no evidence either way
            else:
                verdict = _classify_entry(name)
                if verdict is not None:
                    return verdict
                self._rootfs_entries += 1
                if self._rootfs_entries >= _MIN_ROOTFS_ENTRIES:
                    return ROOTFS

            self._offset += _TAR_BLOCK_SIZE + _padded_size(size)
            if self._offset > _SNIFF_LIMIT:
                return self.fallback()


def _entry_size(block: bytes) -> int:
    raw = block[124:136].split(b"\0", 1)[0].strip(b" ")
    try:
        return int(raw, 8) if raw else 0
    except ValueError:
        return 0


async def _chained(head: list[bytes], rest: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Replay the bytes read while sniffing, then continue with the original stream."""

    for chunk in head:
        yield chunk
    async for chunk in rest:
        yield chunk


async def detect_docker_archive_format(stream: AsyncIterator[bytes]) -> tuple[str, AsyncIterator[bytes]]:
    """
    Peek at the head of an archive stream and decide how the daemon must
    receive it.

    :param stream: an async iterable of bytes
    :returns: a (format, stream) pair, where format is DOCKER_SAVE or ROOTFS,
        and stream yields the whole archive: the bytes read while sniffing
        are chained back in front of the original stream, so the archive is
        sent to the daemon exactly once.
    """

    aiterator = stream.__aiter__()
    head: list[bytes] = []

    async def next_chunk() -> bytes | None:
        try:
            chunk = await aiterator.__anext__()
        except StopAsyncIteration:
            return None
        head.append(chunk)
        return chunk

    chunk = await next_chunk()
    if chunk is None:
        # empty stream: keep the legacy behavior, the daemon rejects it
        return DOCKER_SAVE, _chained(head, aiterator)

    # Buffer the head until the longest known magic could match: a first
    # chunk smaller than a magic (a 1-byte gzip header byte, say) must not
    # classify a compressed stream as uncompressed.
    while sum(map(len, head)) < _MAX_MAGIC_LENGTH:
        chunk = await next_chunk()
        if chunk is None:
            break

    blob = b"".join(head)
    compression = None
    for magic, name in _COMPRESSION_MAGICS:
        if blob.startswith(magic):
            compression = name
            break
    decompressor = _make_decompressor(compression)
    classifier = _HeadClassifier()

    decision = None
    # Feed the buffered head first (as one chunk — the classifier and the
    # decompressors split byte streams transparently), then the rest.
    pending: bytes | None = blob
    try:
        while pending is not None:
            output = decompressor.decompress(pending) if decompressor else pending
            decision = classifier.feed(output)
            if decision is not None:
                break
            pending = await next_chunk()
    except _DECOMPRESSION_ERRORS:
        pass  # corrupt or truncated stream: fall back on what was seen

    return decision or classifier.fallback(), _chained(head, aiterator)
