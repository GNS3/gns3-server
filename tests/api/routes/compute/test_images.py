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

import io
import lzma
import os
import tarfile

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient

from gns3server.compute.docker.docker_error import DockerError, DockerHttp404Error
from gns3server.config import Config
from tests.utils import asyncio_patch

pytestmark = pytest.mark.asyncio


class TestImagesRoutes:
    async def test_pull_docker_image(self, app: FastAPI, compute_client: AsyncClient) -> None:

        async def fake_pull(image, progress_callback=None, force=False):
            progress_callback(
                {"layers_total": 0, "layers_done": 0, "message": "Pulling 'nginx:latest'", "state": "started"}
            )

        with asyncio_patch("gns3server.compute.docker.Docker.pull_image", side_effect=fake_pull) as mock:
            with asyncio_patch("gns3server.compute.notification_manager.NotificationManager.emit") as emit_mock:
                response = await compute_client.post(
                    app.url_path_for("compute:pull_docker_image"), json={"image": "nginx:latest"}
                )
                assert mock.call_args[0] == ("nginx:latest",)
                assert mock.call_args[1]["force"] is True
                assert callable(mock.call_args[1]["progress_callback"])
                # started and completed events are emitted to the notification stream
                assert [(c.args[0], c.args[1]["state"]) for c in emit_mock.call_args_list] == [
                    ("docker.image.pull", "started"),
                    ("docker.image.pull", "completed"),
                ]
                assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_pull_docker_image_progress_id(self, app: FastAPI, compute_client: AsyncClient) -> None:

        async def fake_pull(image, progress_callback=None, force=False):
            progress_callback({"layers_total": 1, "layers_done": 0, "message": "Pulling", "state": "started"})
            progress_callback({"layers_total": 1, "layers_done": 0, "message": "[==>   ] 10/100"})

        with asyncio_patch("gns3server.compute.docker.Docker.pull_image", side_effect=fake_pull):
            with asyncio_patch("gns3server.compute.notification_manager.NotificationManager.emit") as emit_mock:
                response = await compute_client.post(
                    app.url_path_for("compute:pull_docker_image"),
                    json={"image": "nginx:latest"},
                    params={"progress_id": "abc123"},
                )
                assert response.status_code == status.HTTP_204_NO_CONTENT
                assert all(c.args[1]["progress_id"] == "abc123" for c in emit_mock.call_args_list)

    async def test_pull_docker_image_reports_downloading(self, app: FastAPI, compute_client: AsyncClient) -> None:

        async def fake_pull(image, progress_callback=None, force=False):
            progress_callback({"layers_total": 2, "layers_done": 0, "message": "Pulling", "state": "started"})
            progress_callback({"layers_total": 2, "layers_done": 1, "message": "[==>   ] 40/100"})

        with asyncio_patch("gns3server.compute.docker.Docker.pull_image", side_effect=fake_pull):
            with asyncio_patch("gns3server.compute.notification_manager.NotificationManager.emit") as emit_mock:
                response = await compute_client.post(
                    app.url_path_for("compute:pull_docker_image"), json={"image": "nginx:latest"}
                )
                assert response.status_code == status.HTTP_204_NO_CONTENT
                states = [c.args[1]["state"] for c in emit_mock.call_args_list]
                assert states == ["started", "downloading", "completed"]
                downloading = emit_mock.call_args_list[1].args[1]
                assert downloading["layers_total"] == 2
                assert downloading["layers_done"] == 1
                assert downloading["message"] == "[==>   ] 40/100"

    async def test_pull_docker_image_emits_failed(self, app: FastAPI, compute_client: AsyncClient) -> None:

        async def fake_pull(image, progress_callback=None, force=False):
            raise DockerError("no data received for 60 seconds")

        with asyncio_patch("gns3server.compute.docker.Docker.pull_image", side_effect=fake_pull):
            with asyncio_patch("gns3server.compute.notification_manager.NotificationManager.emit") as emit_mock:
                response = await compute_client.post(
                    app.url_path_for("compute:pull_docker_image"), json={"image": "nginx:latest"}
                )
                assert response.status_code == status.HTTP_409_CONFLICT
                failed = emit_mock.call_args_list[-1].args[1]
                assert failed["state"] == "failed"
                assert "no data received" in failed["message"]

    @pytest.mark.parametrize("image", ["", "   ", "nginx latest"])
    async def test_pull_docker_image_rejects_invalid_name(
        self, app: FastAPI, compute_client: AsyncClient, image: str
    ) -> None:

        with asyncio_patch("gns3server.compute.docker.Docker.pull_image") as mock:
            response = await compute_client.post(app.url_path_for("compute:pull_docker_image"), json={"image": image})
            mock.assert_not_called()
            assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_load_docker_image(self, app: FastAPI, compute_client: AsyncClient) -> None:

        with asyncio_patch("gns3server.compute.docker.Docker.load_image") as mock:
            response = await compute_client.post(
                app.url_path_for("compute:load_docker_image"), content=b"docker-save-tar-bytes"
            )
            mock.assert_called_once()
            # the tar is streamed to the Docker daemon as an async iterable
            stream = mock.call_args[0][0]
            assert hasattr(stream, "__aiter__")
            assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_delete_docker_image(self, app: FastAPI, compute_client: AsyncClient) -> None:

        with asyncio_patch("gns3server.compute.docker.Docker.delete_image") as mock:
            response = await compute_client.delete(
                app.url_path_for("compute:delete_docker_image", image="ios-xr/xrd-control-plane:24.4.1")
            )
            mock.assert_called_once_with("ios-xr/xrd-control-plane:24.4.1", force=False)
            assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_delete_docker_image_answers_404_when_missing(
        self, app: FastAPI, compute_client: AsyncClient
    ) -> None:
        # the daemon answers 404 for a missing image: the route surfaces it
        # as a 404 instead of the generic NodeError conflict, so the
        # controller can report the image as absent instead of failed
        with asyncio_patch(
            "gns3server.compute.docker.Docker.delete_image", side_effect=DockerHttp404Error("No such image")
        ):
            response = await compute_client.delete(app.url_path_for("compute:delete_docker_image", image="gns3/gone:1"))
            assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_delete_docker_image_rejects_path_traversal(self, app: FastAPI, compute_client: AsyncClient) -> None:
        # percent encoded so the client does not normalize the ".." segments
        # away before the request reaches the server
        with asyncio_patch("gns3server.compute.docker.Docker.delete_image") as mock:
            response = await compute_client.delete("/v3/compute/docker/images/a%2F..%2F..%2Fversion")
            mock.assert_not_called()
            assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_delete_docker_image_force(self, app: FastAPI, compute_client: AsyncClient) -> None:

        with asyncio_patch("gns3server.compute.docker.Docker.delete_image") as mock:
            response = await compute_client.delete(
                app.url_path_for("compute:delete_docker_image", image="ubuntu:latest"),
                params={"force": "true"},
            )
            mock.assert_called_once_with("ubuntu:latest", force=True)
            assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_load_docker_image_with_image_and_digest(self, app: FastAPI, compute_client: AsyncClient) -> None:

        digest = "sha256:" + "a" * 64
        with asyncio_patch("gns3server.compute.docker.Docker.load_image") as mock:
            response = await compute_client.post(
                app.url_path_for("compute:load_docker_image"),
                params={"image": "gns3/frr:latest", "digest": digest},
                content=b"docker-save-tar-bytes",
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            # the tag and the digest pinned by the controller reach the manager
            assert mock.call_args[1] == {"image": "gns3/frr:latest", "digest": digest}

    async def test_load_docker_image_emits_progress_events(self, app: FastAPI, compute_client: AsyncClient) -> None:
        # the load endpoint reports started and completed events too, echoing
        # the progress_id; the archive carries its own name, so the events
        # only carry an image when the controller passed its name pin
        with asyncio_patch("gns3server.compute.docker.Docker.load_image") as load_mock:
            with asyncio_patch("gns3server.compute.notification_manager.NotificationManager.emit") as emit_mock:
                response = await compute_client.post(
                    app.url_path_for("compute:load_docker_image"),
                    params={"progress_id": "up42"},
                    content=b"docker-save-tar-bytes",
                )
                assert response.status_code == status.HTTP_204_NO_CONTENT
                load_mock.assert_called_once()
                assert [(c.args[0], c.args[1]["state"]) for c in emit_mock.call_args_list] == [
                    ("docker.image.load", "started"),
                    ("docker.image.load", "completed"),
                ]
                assert "image" not in emit_mock.call_args_list[0].args[1]
                completed = emit_mock.call_args_list[-1].args[1]
                assert completed["progress_id"] == "up42"

    async def test_load_docker_image_refuses_rootfs_tarball(self, app: FastAPI, compute_client: AsyncClient) -> None:
        # a rootfs filesystem tarball (here xz compressed, like the cEOS
        # distribution) is not a docker-save archive: the endpoint refuses it
        # with a pointer at the import endpoint instead of feeding it to
        # docker load
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as archive:
            info = tarfile.TarInfo("./etc/hostname")
            data = b"ceos"
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
            info = tarfile.TarInfo("./usr/")
            info.type = tarfile.DIRTYPE
            archive.addfile(info)
        content = lzma.compress(out.getvalue())

        with asyncio_patch("gns3server.compute.docker.Docker.load_image") as load_mock:
            with asyncio_patch("gns3server.compute.docker.Docker.import_image") as import_mock:
                with asyncio_patch("gns3server.compute.notification_manager.NotificationManager.emit") as emit_mock:
                    response = await compute_client.post(
                        app.url_path_for("compute:load_docker_image"),
                        content=content,
                    )
                    assert response.status_code == status.HTTP_400_BAD_REQUEST
                    assert "rootfs" in response.json()["message"]
                    assert "/docker/images/import" in response.json()["message"]
                    load_mock.assert_not_called()
                    import_mock.assert_not_called()
                    emit_mock.assert_not_called()

    async def test_load_docker_image_rootfs_import_carries_digest(
        self, app: FastAPI, compute_client: AsyncClient
    ) -> None:
        # the controller pins its daemon's image id on every push; the import
        # path must remember the translation just like the load path does
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as archive:
            info = tarfile.TarInfo("./etc/hostname")
            data = b"ceos"
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        digest = "sha256:" + "a" * 64
        with asyncio_patch("gns3server.compute.docker.Docker.import_image", return_value="ceos:4.25.1F") as import_mock:
            response = await compute_client.post(
                app.url_path_for("compute:import_docker_image"),
                params={"image": "ceos:4.25.1F", "digest": digest},
                content=out.getvalue(),
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            assert import_mock.call_args[1] == {"image": "ceos:4.25.1F", "digest": digest}

    async def test_import_docker_image_emits_progress_events(self, app: FastAPI, compute_client: AsyncClient) -> None:
        # the import endpoint reports started and completed events, echoing
        # the progress_id, with the caller-chosen image name
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as archive:
            info = tarfile.TarInfo("./etc/hostname")
            data = b"ceos"
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
            info = tarfile.TarInfo("./usr/")
            info.type = tarfile.DIRTYPE
            archive.addfile(info)

        with asyncio_patch("gns3server.compute.docker.Docker.import_image", return_value="ceos:4.25.1F") as import_mock:
            with asyncio_patch("gns3server.compute.notification_manager.NotificationManager.emit") as emit_mock:
                response = await compute_client.post(
                    app.url_path_for("compute:import_docker_image"),
                    params={"image": "ceos:4.25.1F", "progress_id": "up42"},
                    content=out.getvalue(),
                )
                assert response.status_code == status.HTTP_204_NO_CONTENT
                import_mock.assert_called_once()
                assert [(c.args[0], c.args[1]["state"]) for c in emit_mock.call_args_list] == [
                    ("docker.image.import", "started"),
                    ("docker.image.import", "completed"),
                ]
                completed = emit_mock.call_args_list[-1].args[1]
                assert completed["image"] == "ceos:4.25.1F"
                assert completed["progress_id"] == "up42"

    async def test_import_docker_image_refuses_docker_save_archive(
        self, app: FastAPI, compute_client: AsyncClient
    ) -> None:
        # a docker-save archive carries its own name: the import endpoint
        # refuses it with a pointer at the load endpoint instead of stripping
        # the archive's identity
        with asyncio_patch("gns3server.compute.docker.Docker.import_image") as import_mock:
            with asyncio_patch("gns3server.compute.docker.Docker.load_image") as load_mock:
                response = await compute_client.post(
                    app.url_path_for("compute:import_docker_image"),
                    params={"image": "ceos:4.25.1F"},
                    content=b"docker-save-tar-bytes",
                )
                assert response.status_code == status.HTTP_400_BAD_REQUEST
                assert "docker-save" in response.json()["message"]
                assert "/docker/images/load" in response.json()["message"]
                import_mock.assert_not_called()
                load_mock.assert_not_called()

    async def test_import_docker_image_requires_a_name(self, app: FastAPI, compute_client: AsyncClient) -> None:
        # a rootfs tarball carries no name of its own: importing one without
        # a name is refused in band, not named after its id
        with asyncio_patch("gns3server.compute.docker.Docker.import_image") as import_mock:
            response = await compute_client.post(
                app.url_path_for("compute:import_docker_image"),
                content=b"rootfs-tar-bytes",
            )
            assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
            import_mock.assert_not_called()

    async def _write_image_file(self, image_type_directory: str, filename: str) -> str:
        """
        Create a fake image file in an emulator images directory.
        """

        directory = os.path.join(Config.instance().settings.Server.images_path, image_type_directory)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, filename)
        with open(path, "wb") as f:
            f.write(b"QFI\xfb\x00\x00\x00")
        return path

    async def test_delete_qemu_image(self, app: FastAPI, compute_client: AsyncClient) -> None:

        image_path = await self._write_image_file("QEMU", "test-delete.qcow2")
        checksum_path = image_path + ".md5sum"
        with open(checksum_path, "w") as f:
            f.write("0" * 32)
        response = await compute_client.delete(
            app.url_path_for("compute:delete_qemu_image", filename="test-delete.qcow2")
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(image_path)
        # the cached checksum sidecar must not survive the image
        assert not os.path.exists(checksum_path)

    async def test_delete_qemu_image_in_subdirectory(self, app: FastAPI, compute_client: AsyncClient) -> None:

        image_path = await self._write_image_file(os.path.join("QEMU", "subdir"), "test-delete.qcow2")
        response = await compute_client.delete(
            app.url_path_for("compute:delete_qemu_image", filename="subdir/test-delete.qcow2")
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(image_path)

    async def test_delete_qemu_image_missing(self, app: FastAPI, compute_client: AsyncClient) -> None:

        response = await compute_client.delete(
            app.url_path_for("compute:delete_qemu_image", filename="not-there.qcow2")
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_delete_qemu_image_rejects_path_traversal(self, app: FastAPI, compute_client: AsyncClient) -> None:

        # percent encoded so the client does not normalize the ".." segments
        # away before the request reaches the server
        image_path = await self._write_image_file("QEMU", "test-keep.qcow2")
        response = await compute_client.delete("/v3/compute/qemu/images/test-keep.qcow2%2F..%2F..%2Fversion")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert os.path.exists(image_path)

    async def test_delete_dynamips_image(self, app: FastAPI, compute_client: AsyncClient) -> None:

        image_path = await self._write_image_file("IOS", "test-delete.image")
        response = await compute_client.delete(
            app.url_path_for("compute:delete_dynamips_image", filename="test-delete.image")
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(image_path)

    async def test_delete_iou_image(self, app: FastAPI, compute_client: AsyncClient) -> None:

        image_path = await self._write_image_file("IOU", "test-delete.bin")
        response = await compute_client.delete(app.url_path_for("compute:delete_iou_image", filename="test-delete.bin"))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not os.path.exists(image_path)
