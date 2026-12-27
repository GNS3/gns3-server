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

import asyncio
import json
import struct
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import FastAPI, status
from httpx import AsyncClient
from httpx_ws import aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport

from gns3server.api.routes.compute import cloud_nodes
from gns3server.compute.builtin import Builtin
from gns3server.compute.project import Project
from tests.utils import asyncio_patch

pytestmark = pytest.mark.asyncio


class TestCloudNodesRoutes:
    @pytest_asyncio.fixture
    async def vm(self, app: FastAPI, compute_client: AsyncClient, compute_project: Project, on_gns3vm) -> dict:

        with asyncio_patch("gns3server.compute.builtin.nodes.cloud.Cloud._start_ubridge"):
            response = await compute_client.post(
                app.url_path_for("compute:create_cloud", project_id=compute_project.id), json={"name": "Cloud 1"}
            )
        assert response.status_code == status.HTTP_201_CREATED
        return response.json()

    async def test_cloud_create(self, app: FastAPI, compute_client: AsyncClient, compute_project: Project) -> None:

        with asyncio_patch("gns3server.compute.builtin.nodes.cloud.Cloud._start_ubridge"):
            response = await compute_client.post(
                app.url_path_for("compute:create_cloud", project_id=compute_project.id), json={"name": "Cloud 1"}
            )
        assert response.status_code == 201
        assert response.json()["name"] == "Cloud 1"
        assert response.json()["project_id"] == compute_project.id

    async def test_get_cloud(
        self, app: FastAPI, compute_client: AsyncClient, compute_project: Project, vm: dict
    ) -> None:

        response = await compute_client.get(
            app.url_path_for("compute:get_cloud", project_id=vm["project_id"], node_id=vm["node_id"])
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "Cloud 1"
        assert response.json()["project_id"] == compute_project.id
        assert response.json()["status"] == "started"

    async def test_cloud_nio_create_udp(
        self, app: FastAPI, compute_client: AsyncClient, compute_project: Project, vm: dict
    ) -> None:

        params = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}

        url = app.url_path_for(
            "compute:create_cloud_nio",
            project_id=vm["project_id"],
            node_id=vm["node_id"],
            adapter_number="0",
            port_number="0",
        )
        response = await compute_client.post(url, json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["type"] == "nio_udp"

    async def test_cloud_nio_update_udp(
        self, app: FastAPI, compute_client: AsyncClient, compute_project: Project, vm: dict
    ) -> None:

        params = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1", "filters": {"packet_loss": 10}}

        url = app.url_path_for(
            "compute:create_cloud_nio",
            project_id=vm["project_id"],
            node_id=vm["node_id"],
            adapter_number="0",
            port_number="0",
        )
        response = await compute_client.post(url, json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["filters"] == {"packet_loss": 10}
        params["filters"].clear()

        url = app.url_path_for(
            "compute:create_cloud_nio",
            project_id=vm["project_id"],
            node_id=vm["node_id"],
            adapter_number="0",
            port_number="0",
        )
        response = await compute_client.put(url, json=params)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["type"] == "nio_udp"
        assert response.json()["filters"] == {}

    async def test_cloud_delete_nio(
        self, app: FastAPI, compute_client: AsyncClient, compute_project: Project, vm: dict
    ) -> None:

        params = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}

        url = app.url_path_for(
            "compute:create_cloud_nio",
            project_id=vm["project_id"],
            node_id=vm["node_id"],
            adapter_number="0",
            port_number="0",
        )
        await compute_client.post(url, json=params)

        url = app.url_path_for(
            "compute:delete_cloud_nio",
            project_id=vm["project_id"],
            node_id=vm["node_id"],
            adapter_number="0",
            port_number="0",
        )
        with asyncio_patch("gns3server.compute.builtin.nodes.cloud.Cloud._start_ubridge"):
            response = await compute_client.delete(url)
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_cloud_delete(
        self, app: FastAPI, compute_client: AsyncClient, compute_project: Project, vm: dict
    ) -> None:

        response = await compute_client.delete(
            app.url_path_for("compute:delete_cloud", project_id=vm["project_id"], node_id=vm["node_id"])
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_cloud_stop(
        self, app: FastAPI, compute_client: AsyncClient, compute_project: Project, vm: dict
    ) -> None:

        response = await compute_client.post(
            app.url_path_for("compute:stop_cloud", project_id=vm["project_id"], node_id=vm["node_id"])
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    async def test_cloud_suspend(
        self, app: FastAPI, compute_client: AsyncClient, compute_project: Project, vm: dict
    ) -> None:

        response = await compute_client.post(
            app.url_path_for("compute:suspend_cloud", project_id=vm["project_id"], node_id=vm["node_id"])
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    async def test_cloud_update(self, app: FastAPI, compute_client: AsyncClient, vm: dict) -> None:

        response = await compute_client.put(
            app.url_path_for("compute:update_cloud", project_id=vm["project_id"], node_id=vm["node_id"]),
            json={"name": "test"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "test"

    async def test_cloud_start_capture(self, app: FastAPI, compute_client: AsyncClient, vm: dict) -> None:

        params = {"capture_file_name": "test.pcap", "data_link_type": "DLT_EN10MB"}

        with asyncio_patch("gns3server.compute.builtin.nodes.cloud.Cloud.start_capture") as mock:
            response = await compute_client.post(
                app.url_path_for(
                    "compute:start_cloud_capture",
                    project_id=vm["project_id"],
                    node_id=vm["node_id"],
                    adapter_number="0",
                    port_number="0",
                ),
                json=params,
            )
            assert response.status_code == status.HTTP_200_OK
            assert mock.called
            assert "test.pcap" in response.json()["pcap_file_path"]

    async def test_cloud_stop_capture(self, app: FastAPI, compute_client: AsyncClient, vm: dict) -> None:

        with asyncio_patch("gns3server.compute.builtin.nodes.cloud.Cloud.stop_capture") as mock:
            response = await compute_client.post(
                app.url_path_for(
                    "compute:stop_cloud_capture",
                    project_id=vm["project_id"],
                    node_id=vm["node_id"],
                    adapter_number="0",
                    port_number="0",
                )
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT
            assert mock.called

    # @pytest.mark.asyncio
    # async def test_cloud_pcap(self, compute_api, vm, compute_project):
    #
    #     from itertools import repeat
    #     stream = repeat(42, times=10)
    #
    #     with asyncio_patch("gns3server.compute.builtin.nodes.cloud.Cloud.get_nio"):
    #         with asyncio_patch("gns3server.compute.builtin.Builtin.stream_pcap_file", return_value=stream):
    #             response = await compute_api.get("/projects/{project_id}/cloud/nodes/{node_id}/adapters/0/ports/0/pcap".format(project_id=compute_project.id, node_id=vm["node_id"]))
    #             assert response.status_code == 200
    #

    async def test_unbridged_connected_tap_update(self, app, compute_client, compute_project):
        ports = [{"interface": "tap0", "name": "tap0", "port_number": 0, "type": "tap"}]
        with asyncio_patch("gns3server.compute.builtin.nodes.cloud.Cloud._start_ubridge"):
            response = await compute_client.post(
                app.url_path_for("compute:create_cloud", project_id=compute_project.id),
                json={"name": "Cloud TAP", "ports_mapping": ports},
            )
        assert response.status_code == 201
        data = response.json()
        node = Builtin.instance().get_node(data["node_id"], project_id=compute_project.id)
        node.nios[0] = object()
        response = await compute_client.put(
            app.url_path_for("compute:update_cloud", project_id=compute_project.id, node_id=node.id),
            json={"usage": "Updated usage", "ports_mapping": data["ports_mapping"]},
        )
        assert response.status_code == 200
        assert response.json()["usage"] == "Updated usage"

    @pytest.mark.parametrize("name", ["tap-interface-too-long", "tap bad", "/dev/tap0"])
    async def test_invalid_bridged_tap_rejected_before_save(self, app, compute_client, compute_project, name):
        with asyncio_patch("gns3server.compute.builtin.nodes.cloud.Cloud._start_ubridge") as start:
            response = await compute_client.post(
                app.url_path_for("compute:create_cloud", project_id=compute_project.id),
                json={
                    "name": "Invalid TAP",
                    "ports_mapping": [
                        {"interface": name, "name": name, "port_number": 0, "type": "tap", "bridge": "virbr0"}
                    ],
                },
            )
        assert response.status_code == 422
        start.assert_not_called()

    async def test_console_ws_routes_registered(self) -> None:
        # WebSocket routes live on ws_router, mounted without the include-level
        # compute authentication (see cloud_nodes.ws_router)
        paths = {getattr(route, "path", "") for route in cloud_nodes.ws_router.routes}
        assert any(path.endswith("/console/ws") for path in paths)
        assert any(path.endswith("/console/vnc") for path in paths)

    async def test_console_ws_rejects_invalid_credentials(
        self, app: FastAPI, compute_client: AsyncClient, vm: dict
    ) -> None:
        # regression test: the console handler must not run after compute WebSocket
        # authentication failed (it used to crash with "AttributeError: 'NoneType'
        # object has no attribute 'client'", see issue #3076)
        ws_path = f"/v3/compute/projects/{vm['project_id']}/cloud/nodes/{vm['node_id']}/console/ws"

        with patch(
            "gns3server.compute.builtin.nodes.cloud.Cloud.start_websocket_console", new_callable=AsyncMock
        ) as mock:
            async with AsyncClient(base_url="http://test-api", transport=ASGIWebSocketTransport(app=app)) as ws_client:
                async with aconnect_ws(ws_path, ws_client, auth=("wrong_user", "wrong_password")) as ws:
                    json_error = await ws.receive_json()
                    assert json_error["event"]["message"] == (
                        "Could not authenticate while connecting to compute WebSocket: Could not validate credentials"
                    )
            assert not mock.called

    async def test_vnc_console_ws_rejects_invalid_credentials(
        self, app: FastAPI, compute_client: AsyncClient, vm: dict
    ) -> None:

        ws_path = f"/v3/compute/projects/{vm['project_id']}/cloud/nodes/{vm['node_id']}/console/vnc"

        with patch(
            "gns3server.compute.builtin.nodes.cloud.Cloud.start_vnc_websocket_console", new_callable=AsyncMock
        ) as mock:
            async with AsyncClient(base_url="http://test-api", transport=ASGIWebSocketTransport(app=app)) as ws_client:
                async with aconnect_ws(ws_path, ws_client, auth=("wrong_user", "wrong_password")) as ws:
                    json_error = await ws.receive_json()
                    assert json_error["event"]["message"] == (
                        "Could not authenticate while connecting to compute WebSocket: Could not validate credentials"
                    )
            assert not mock.called

    async def test_console_ws_proxies_to_remote_console(
        self, app: FastAPI, compute_client: AsyncClient, vm: dict
    ) -> None:
        # the cloud console WebSocket must proxy to the user-configured remote
        # console host:port and forward terminal resizes as telnet NAWS
        # subnegotiations (issue #3281)
        resize_received = bytearray()

        async def handle_client(reader, writer):
            try:
                while True:
                    data = await reader.read(1024)
                    if not data:
                        break
                    if data.startswith(b"\xff\xfb\x1f"):
                        resize_received.extend(data)
                    else:
                        writer.write(b"echo:" + data)
                        await writer.drain()
            finally:
                # The compute side half-closes (FIN) and asyncio keeps this
                # server-side transport open (eof_received returns True on a
                # plain socket), so the connection is never detached and
                # Server.wait_closed() hangs on Python 3.12: close our side.
                writer.close()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            response = await compute_client.put(
                app.url_path_for("compute:update_cloud", project_id=vm["project_id"], node_id=vm["node_id"]),
                json={"remote_console_type": "telnet", "remote_console_host": "127.0.0.1", "remote_console_port": port},
            )
            assert response.status_code == status.HTTP_200_OK

            ws_path = f"/v3/compute/projects/{vm['project_id']}/cloud/nodes/{vm['node_id']}/console/ws"
            async with AsyncClient(base_url="http://test-api", transport=ASGIWebSocketTransport(app=app)) as ws_client:
                async with aconnect_ws(ws_path, ws_client, auth=("gns3", "")) as ws:
                    await ws.send_text("show version")
                    data = await asyncio.wait_for(ws.receive_bytes(), timeout=5)
                    assert data == b"echo:show version"

                    await ws.send_bytes(json.dumps({"cols": 120, "rows": 40}).encode())
                    for _ in range(50):
                        if resize_received:
                            break
                        await asyncio.sleep(0.05)
                    assert resize_received.startswith(b"\xff\xfb\x1f\xff\xfa\x1f")  # IAC WILL NAWS + SB NAWS
                    assert struct.pack("!HH", 120, 40) in resize_received
        finally:
            server.close()
            await server.wait_closed()

    async def test_vnc_console_ws_proxies_to_remote_vnc(
        self, app: FastAPI, compute_client: AsyncClient, vm: dict
    ) -> None:
        # the cloud VNC WebSocket must proxy to the user-configured remote VNC
        # host:port (issue #3281)
        received = bytearray()

        async def handle_client(reader, writer):
            try:
                while True:
                    data = await reader.read(65536)
                    if not data:
                        break
                    received.extend(data)
                    writer.write(data)
                    await writer.drain()
            finally:
                # See the telnet test: without closing our side the server-side
                # transport stays half-open and wait_closed() hangs on 3.12.
                writer.close()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            response = await compute_client.put(
                app.url_path_for("compute:update_cloud", project_id=vm["project_id"], node_id=vm["node_id"]),
                json={"remote_console_type": "vnc", "remote_console_host": "127.0.0.1", "remote_console_port": port},
            )
            assert response.status_code == status.HTTP_200_OK

            ws_path = f"/v3/compute/projects/{vm['project_id']}/cloud/nodes/{vm['node_id']}/console/vnc"
            async with AsyncClient(base_url="http://test-api", transport=ASGIWebSocketTransport(app=app)) as ws_client:
                async with aconnect_ws(ws_path, ws_client, auth=("gns3", "")) as ws:
                    await ws.send_bytes(b"\x00RFB probe")
                    data = await asyncio.wait_for(ws.receive_bytes(), timeout=5)
                    assert data == b"\x00RFB probe"
                    assert bytes(received) == b"\x00RFB probe"
        finally:
            server.close()
            await server.wait_closed()
