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

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from gns3server.config import Config
from gns3server.controller import Controller
from gns3server.db.models import User
from gns3server.services import auth_service
from gns3server.services.authentication import DEFAULT_JWT_SECRET_KEY

pytestmark = pytest.mark.asyncio


class TestControllerRoutes:
    async def test_shutdown_local(self, app: FastAPI, client: AsyncClient, config: Config, monkeypatch) -> None:

        # monkeypatch (not bare assignment): a global `os.kill = MagicMock()`
        # is never restored and poisons every later test that kills a
        # subprocess — resident sharkd sessions would wait() forever on an
        # immortal process.
        kill_mock = MagicMock()
        monkeypatch.setattr(os, "kill", kill_mock)
        config.settings.Server.local = True
        response = await client.post(app.url_path_for("shutdown"))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert kill_mock.called

    async def test_shutdown_non_local(self, app: FastAPI, client: AsyncClient, config: Config) -> None:

        response = await client.post(app.url_path_for("shutdown"))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    # @pytest.mark.asyncio
    # async def test_debug(controller_api, config, tmpdir):
    #
    #     config._main_config_file = str(tmpdir / "test.conf")
    #     config.set("Server", "local", True)
    #     response = await controller_api.post('/debug')
    #     assert response.status_code == 201
    #     debug_dir = os.path.join(config.config_dir, "debug")
    #     assert os.path.exists(debug_dir)
    #     assert os.path.exists(os.path.join(debug_dir, "controller.txt"))
    #
    #
    # @pytest.mark.asyncio
    # async def test_debug_non_local(controller_api, config, tmpdir):
    #
    #     config._main_config_file = str(tmpdir / "test.conf")
    #     config.set("Server", "local", False)
    #     response = await controller_api.post('/debug')
    #     assert response.status_code == 403

    async def test_statistics_output(self, app: FastAPI, client: AsyncClient) -> None:

        response = await client.get(app.url_path_for("statistics"))
        assert response.status_code == status.HTTP_200_OK

    async def test_statistics_skips_a_stalled_compute(
        self, app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        async def stall(path: str) -> None:
            await asyncio.sleep(30)

        stalled = SimpleNamespace(id="stalled", name="stalled", get=stall)
        monkeypatch.setattr(Controller.instance(), "_computes", {"stalled": stalled})
        monkeypatch.setattr("gns3server.api.routes.controller.controller.COMPUTE_STATISTICS_TIMEOUT", 0.1)

        response = await client.get(app.url_path_for("statistics"))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["computes"] == []

    async def test_statistics_denied_without_privilege(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        # the client fixture authenticates as the super admin; a user without
        # Server.Audit must not read the server-wide statistics
        db_user = User(username="statistics-no-privilege", hashed_password=auth_service.hash_password("password"))
        db_session.add(db_user)
        await db_session.commit()

        token = auth_service.create_access_token(db_user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        response = await client.get(app.url_path_for("statistics"), headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_server_control_denied_without_privilege(
        self, app: FastAPI, client: AsyncClient, db_session: AsyncSession
    ) -> None:

        # reload, shutdown and the IOU license endpoints change or expose
        # server-level state: the privilege dependency denies before the
        # handler runs, so nothing is reloaded, killed or written
        db_user = User(username="server-control-no-privilege", hashed_password=auth_service.hash_password("password"))
        db_session.add(db_user)
        await db_session.commit()

        token = auth_service.create_access_token(db_user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        headers = {"Authorization": f"Bearer {token}"}

        response = await client.post(app.url_path_for("reload"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.post(app.url_path_for("shutdown"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.get(app.url_path_for("get_iou_license"), headers=headers)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        response = await client.put(
            app.url_path_for("update_iou_license"), headers=headers, json={"iourc_content": "", "license_check": False}
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_update_iou_license(self, app: FastAPI, client: AsyncClient) -> None:

        license_settings = {"iourc_content": "[license]\ngns3vm = 1234567890abcdef;", "license_check": False}
        response = await client.put(app.url_path_for("update_iou_license"), json=license_settings)
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == license_settings
