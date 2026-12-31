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

import bz2
import gzip
import io
import json
import lzma
import tarfile

import pytest

from gns3server.compute.docker.docker_archive import (
    DOCKER_SAVE,
    ROOTFS,
    detect_docker_archive_format,
)

pytestmark = pytest.mark.asyncio


async def collect(stream) -> bytes:
    chunks = []
    async for chunk in stream:
        chunks.append(chunk)
    return b"".join(chunks)


async def detect(content: bytes, chunk_size: int | None = None):
    async def byte_stream():
        if chunk_size is None:
            yield content
        else:
            for i in range(0, len(content), chunk_size):
                yield content[i : i + chunk_size]

    fmt, stream = await detect_docker_archive_format(byte_stream())
    replayed = await collect(stream)
    return fmt, replayed


def make_tar(entries) -> bytes:
    """Build a tar in memory from (name, type, content) tuples."""

    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, kind, content in entries:
            info = tarfile.TarInfo(name)
            data = content.encode() if isinstance(content, str) else content
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.size = 0
                archive.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.size = 0
                archive.addfile(info, None)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


def fake_save_archive(manifest_path="manifest.json") -> bytes:
    """A tar shaped like the output of docker save (legacy layout)."""

    layer_id = "a" * 64
    manifest = json.dumps(
        [{"Config": f"{layer_id}.json", "RepoTags": ["ubuntu:latest"], "Layers": [f"{layer_id}/layer.tar"]}]
    )
    return make_tar(
        [
            (layer_id + "/", "dir", ""),
            (layer_id + "/VERSION", "file", "1.0"),
            (layer_id + "/json", "file", "{}"),
            (layer_id + "/layer.tar", "file", b"layer-content"),
            ("repositories", "file", json.dumps({"ubuntu": {"latest": layer_id}})),
            (manifest_path, "file", manifest),
        ]
    )


def fake_oci_archive() -> bytes:
    """A tar shaped like an OCI image layout, as saved by newer daemons."""

    blob = "b" * 64
    index = json.dumps({"schemaVersion": 2, "manifests": [{"digest": f"sha256:{blob}"}]})
    return make_tar(
        [
            ("blobs/sha256/" + blob, "file", b"blob-content"),
            ("index.json", "file", index),
            ("oci-layout", "file", json.dumps({"imageLayoutVersion": "1.0.0"})),
        ]
    )


def fake_rootfs(manifest=None, index=None) -> bytes:
    """A tar shaped like a rootfs filesystem tarball (cEOS style, ./ prefixed)."""

    entries = [
        ("./", "dir", ""),
        ("./etc/", "dir", ""),
        ("./usr/", "dir", ""),
        ("./usr/bin/", "dir", ""),
        ("./etc/hostname", "file", "ceos"),
    ]
    if manifest is not None:
        entries.append(("./manifest.json", "file", manifest))
    if index is not None:
        entries.append(("./index.json", "file", index))
    return make_tar(entries)


def fake_export_rootfs() -> bytes:
    """A tar shaped like the output of docker export (no ./ prefix)."""

    return make_tar(
        [
            ("bin", "symlink", "usr/bin"),
            ("dev/", "dir", ""),
            ("etc/", "dir", ""),
            ("usr/", "dir", ""),
            ("etc/hostname", "file", "alpine"),
        ]
    )


async def test_detects_uncompressed_rootfs():
    fmt, replayed = await detect(fake_rootfs())
    assert fmt == ROOTFS
    assert replayed == fake_rootfs()


async def test_detects_xz_compressed_rootfs():
    content = lzma.compress(fake_rootfs())
    fmt, replayed = await detect(content)
    assert fmt == ROOTFS
    assert replayed == content


async def test_detects_gzip_compressed_rootfs():
    fmt, _ = await detect(gzip.compress(fake_rootfs()))
    assert fmt == ROOTFS


async def test_detects_bzip2_compressed_rootfs():
    fmt, _ = await detect(bz2.compress(fake_rootfs()))
    assert fmt == ROOTFS


async def test_detects_docker_save_archive():
    fmt, replayed = await detect(fake_save_archive())
    assert fmt == DOCKER_SAVE
    assert replayed == fake_save_archive()


async def test_detects_gzip_compressed_docker_save_archive():
    fmt, _ = await detect(gzip.compress(fake_save_archive()))
    assert fmt == DOCKER_SAVE


async def test_detects_xz_compressed_docker_save_archive():
    fmt, _ = await detect(lzma.compress(fake_save_archive()))
    assert fmt == DOCKER_SAVE


async def test_detects_oci_image_layout():
    fmt, _ = await detect(fake_oci_archive())
    assert fmt == DOCKER_SAVE


def fake_buildah_archive() -> bytes:
    """A tar shaped like a buildah/podman docker-save archive (Juniper
    cJunosEvolved): the layer blob and the config sit at the TOP LEVEL as
    <64hex>.tar / <64hex>.json files, not under <64hex>/ directories."""

    layer_id = "d" * 64
    config_id = "e" * 64
    manifest = json.dumps(
        [{"Config": f"{config_id}.json", "RepoTags": ["cjunosevolved:26.2R1.7-EVO"], "Layers": [f"{layer_id}.tar"]}]
    )
    return make_tar(
        [
            (layer_id + ".tar", "file", b"x" * (4 * 1024 * 1024)),  # big first entry
            (config_id + ".json", "file", json.dumps({"config": {}})),
            ("manifest.json", "file", manifest),
            ("repositories", "file", json.dumps({"cjunosevolved": {"26.2R1.7-EVO": layer_id}})),
        ]
    )


async def test_detects_buildah_top_level_layout():
    # the first entry is a huge <hash>.tar blob: the name alone must decide
    # the format before the sniff limit is reached (the entry is never read)
    fmt, _ = await detect(fake_buildah_archive())
    assert fmt == DOCKER_SAVE


async def test_detects_gzip_compressed_buildah_top_level_layout():
    fmt, _ = await detect(gzip.compress(fake_buildah_archive()))
    assert fmt == DOCKER_SAVE


async def test_detects_docker_export_rootfs_without_dot_slash_prefix():
    fmt, _ = await detect(fake_export_rootfs())
    assert fmt == ROOTFS


async def test_detects_docker_save_archive_with_early_layer_data():
    # a save archive whose first layer tar is big: the signature entries
    # (hash directory) must be seen before the sniff gives up
    layer_id = "c" * 64
    content = make_tar(
        [
            (layer_id + "/layer.tar", "file", b"x" * (4 * 1024 * 1024)),
            ("manifest.json", "file", json.dumps([{"Config": "cfg", "RepoTags": [], "Layers": []}])),
        ]
    )
    fmt, _ = await detect(content)
    assert fmt == DOCKER_SAVE


async def test_rootfs_with_manifest_json_impostor():
    # a rootfs may carry a file named manifest.json: it is not a save
    # archive unless the content has the save manifest shape
    fmt, _ = await detect(fake_rootfs(manifest=json.dumps({"app": "inventory"})))
    assert fmt == ROOTFS


async def test_rootfs_with_index_json_impostor():
    fmt, _ = await detect(fake_rootfs(index=json.dumps({"something": []})))
    assert fmt == ROOTFS


async def test_rootfs_with_invalid_json_manifest_impostor():
    fmt, _ = await detect(fake_rootfs(manifest="not json at all"))
    assert fmt == ROOTFS


async def test_rootfs_spread_over_tiny_chunks():
    # header parsing must survive data split in the middle of tar blocks
    fmt, replayed = await detect(fake_rootfs(), chunk_size=7)
    assert fmt == ROOTFS
    assert replayed == fake_rootfs()


async def test_save_archive_spread_over_tiny_chunks():
    fmt, replayed = await detect(fake_save_archive(), chunk_size=13)
    assert fmt == DOCKER_SAVE
    assert replayed == fake_save_archive()


async def test_compressed_rootfs_spread_over_tiny_chunks():
    fmt, replayed = await detect(gzip.compress(fake_rootfs()), chunk_size=31)
    assert fmt == ROOTFS
    assert replayed == gzip.compress(fake_rootfs())


async def test_compressed_stream_whose_first_chunk_is_smaller_than_a_magic():
    # streams may yield arbitrarily small chunks: a first chunk holding only
    # the first gzip magic byte must not classify the stream as uncompressed
    # and feed deflated bytes to the tar classifier
    compressed = gzip.compress(fake_rootfs())
    fmt, replayed = await detect(compressed, chunk_size=1)
    assert fmt == ROOTFS
    assert replayed == compressed


async def test_compressed_save_archive_whose_first_chunk_is_smaller_than_a_magic():
    compressed = gzip.compress(fake_save_archive())
    fmt, replayed = await detect(compressed, chunk_size=1)
    assert fmt == DOCKER_SAVE
    assert replayed == compressed


async def test_truncated_rootfs_falls_back_on_rootfs():
    # one filesystem entry then end of stream: still a rootfs
    content = make_tar([("./etc/", "dir", "")])
    fmt, _ = await detect(content)
    assert fmt == ROOTFS


async def test_empty_stream_defaults_to_save():
    fmt, _ = await detect(b"")
    assert fmt == DOCKER_SAVE


async def test_zstd_magic_defaults_to_save():
    # no zstd decompressor in the standard library: the stream cannot be
    # inspected and goes to the load endpoint, as before detection existed
    fmt, _ = await detect(b"\x28\xb5\x2f\xfd" + b"pretend-zstd-data")
    assert fmt == DOCKER_SAVE


async def test_corrupt_gzip_falls_back_on_save():
    fmt, _ = await detect(b"\x1f\x8b" + b"garbage-not-really-gzip")
    assert fmt == DOCKER_SAVE
