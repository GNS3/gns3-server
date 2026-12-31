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

import configparser
import json
import logging
import os

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient

from gns3server.config import Config
from gns3server.schemas.config import ServerConfig
from gns3server.schemas.controller.settings import (
    SECRET_MASK,
    ControllerSettingsUpdate,
    DockerSettingsUpdate,
    DynamipsSettingsUpdate,
    IOUSettingsUpdate,
    LDAPSettingsUpdate,
    QemuSettingsUpdate,
    ServerSettingsUpdate,
    SettingsUpdate,
    VPCSSettingsUpdate,
    WebWiresharkSettingsUpdate,
)
from gns3server.services import auth_service, ldap_service
from gns3server.services.authentication import DEFAULT_JWT_SECRET_KEY

# no module-level pytestmark: this file also holds one sync (schema parity)
# test, so the asyncio mark is scoped to the route test class below


@pytest.fixture
def stable_jwt_secret(config):
    """
    A settings update reloads the configuration, which re-reads the JWT
    secret from <secrets dir>/gns3_jwt_secret_key. Pin it to the default
    key so the class-scoped bearer token stays valid across PUT tests.
    """

    path = os.path.join(os.path.dirname(config._main_config_file), "gns3_jwt_secret_key")
    with open(path, "w") as f:
        f.write(DEFAULT_JWT_SECRET_KEY)
    return path


# Configuration fields deliberately absent from the PUT /v3/settings update
# whitelist:
# - Controller.jwt_secret_key: managed via the secrets directory, the API must
#   neither expose it nor write it (see the settings schemas module docstring)
SETTINGS_UPDATE_EXCLUDED_FIELDS = {
    "Controller": {"jwt_secret_key"},
}


def test_settings_update_models_cover_all_config_fields():
    """
    PUT /v3/settings validates each section against a hand-maintained
    "*SettingsUpdate" whitelist (extra="forbid"), while GET reuses the
    configuration schema directly. A field added to the configuration schema
    but forgotten in the update model silently becomes unsettable through
    the API: visible in GET, rejected by PUT.

    Unannotated like tests/controller/test_update_schemas.py: pydantic
    model_fields introspection is not mypy-clean on class objects.
    """

    update_sections = {
        "Server": ServerSettingsUpdate,
        "Controller": ControllerSettingsUpdate,
        "LDAP": LDAPSettingsUpdate,
        "VPCS": VPCSSettingsUpdate,
        "Dynamips": DynamipsSettingsUpdate,
        "IOU": IOUSettingsUpdate,
        "Qemu": QemuSettingsUpdate,
        "Docker": DockerSettingsUpdate,
        "WebWireshark": WebWiresharkSettingsUpdate,
    }
    # a section added to the configuration must be writable through the API too
    assert set(update_sections) == set(SettingsUpdate.model_fields) == set(ServerConfig.model_fields)

    for section, update_model in update_sections.items():
        expected = set(
            ServerConfig.model_fields[section].annotation.model_fields
        ) - SETTINGS_UPDATE_EXCLUDED_FIELDS.get(section, set())
        assert set(update_model.model_fields) == expected, (
            f"{section} section: the PUT /v3/settings whitelist diverged from the configuration "
            f"schema (missing: {sorted(expected - set(update_model.model_fields))}, "
            f"stale: {sorted(set(update_model.model_fields) - expected)})"
        )


class TestSettingsRoutes:
    pytestmark = pytest.mark.asyncio

    async def test_get_settings(self, app: FastAPI, client: AsyncClient) -> None:

        response = await client.get(app.url_path_for("get_server_settings"))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert sorted(body.keys()) == [
            "Controller",
            "Docker",
            "Dynamips",
            "IOU",
            "LDAP",
            "Qemu",
            "Server",
            "VPCS",
            "WebWireshark",
        ]
        # secret managed outside of the configuration file
        assert "jwt_secret_key" not in body["Controller"]
        # secrets are masked (an empty secret serializes as "", it is
        # only generated when the server actually starts)
        assert body["Server"]["compute_password"] in ("", SECRET_MASK)
        assert body["Controller"]["default_admin_password"] in ("", SECRET_MASK)
        assert body["LDAP"]["enabled"] is False
        assert body["LDAP"]["uri"] == "ldap://localhost:389"

    async def test_get_settings_unauthorized(self, app: FastAPI, client: AsyncClient) -> None:

        # send an explicit invalid token: the class-scoped clients share the same
        # underlying httpx client and its default headers depend on the fixture
        # instantiation order
        response = await client.get(
            app.url_path_for("get_server_settings"), headers={"Authorization": "Bearer invalid_token"}
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_get_settings_forbidden(self, app: FastAPI, client: AsyncClient, test_user) -> None:

        # the "User" role has no Server.Audit privilege
        token = auth_service.create_access_token(test_user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        response = await client.get(
            app.url_path_for("get_server_settings"), headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_put_settings(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        response = await client.put(
            app.url_path_for("update_server_settings"),
            json={
                "Server": {
                    "port": 3081,
                    "allowed_interfaces": ["eth0"],
                    "default_symbol_theme": "Classic",
                    "report_errors": False,
                },
                "Qemu": {
                    "enable_monitor": False,
                },
            },
        )
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["Server"]["port"] == 3081
        assert body["Server"]["allowed_interfaces"] == ["eth0"]
        assert body["Server"]["default_symbol_theme"] == "Classic"
        assert body["Server"]["report_errors"] is False
        assert body["Qemu"]["enable_monitor"] is False
        assert "Server.port" in body["restart_required"]
        assert "Server.report_errors" not in body["restart_required"]

        # the configuration file holds the serialized INI values
        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert parsed["Server"]["port"] == "3081"
        assert parsed["Server"]["allowed_interfaces"] == "eth0"
        assert parsed["Server"]["default_symbol_theme"] == "Classic"
        assert parsed["Server"]["report_errors"] == "False"
        assert parsed["Qemu"]["enable_monitor"] == "False"

    async def test_put_settings_preserves_unknown_options(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        with open(config._main_config_file, "w") as f:
            f.write("[Server]\nhost = 127.0.0.1\nfrobnicate = 42\n")

        response = await client.put(app.url_path_for("update_server_settings"), json={"Server": {"port": 3082}})
        assert response.status_code == status.HTTP_200_OK

        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert parsed["Server"]["frobnicate"] == "42"
        assert parsed["Server"]["host"] == "127.0.0.1"

    async def test_put_settings_secrets(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        # masked secret means "unchanged": nothing is written
        response = await client.put(
            app.url_path_for("update_server_settings"), json={"Server": {"compute_password": SECRET_MASK}}
        )
        assert response.status_code == status.HTTP_200_OK
        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert not parsed.has_option("Server", "compute_password")

        # empty string means "unchanged" too
        response = await client.put(
            app.url_path_for("update_server_settings"), json={"Server": {"compute_password": ""}}
        )
        assert response.status_code == status.HTTP_200_OK
        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert not parsed.has_option("Server", "compute_password")

        # an explicit new value is written in clear text (like a hand-edited file)
        response = await client.put(
            app.url_path_for("update_server_settings"), json={"Server": {"compute_password": "secret123"}}
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["Server"]["compute_password"] == SECRET_MASK  # masked in the response
        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert parsed["Server"]["compute_password"] == "secret123"

    async def test_put_settings_null_removes_option(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        with open(config._main_config_file, "w") as f:
            f.write("[Server]\nhost = 127.0.0.1\n")

        response = await client.put(app.url_path_for("update_server_settings"), json={"Server": {"host": None}})
        assert response.status_code == status.HTTP_200_OK

        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert not parsed.has_option("Server", "host")
        assert response.json()["Server"]["host"] == "0.0.0.0"  # default restored

    async def test_put_settings_validation_failure(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        with open(config._main_config_file, "w") as f:
            f.write("[Server]\nhost = 127.0.0.1\n")
        with open(config._main_config_file) as f:
            content_before = f.read()

        # cross-field violation: console_end_port_range must be > console_start_port_range
        response = await client.put(
            app.url_path_for("update_server_settings"),
            json={"Server": {"console_start_port_range": 10000, "console_end_port_range": 5000}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        with open(config._main_config_file) as f:
            assert f.read() == content_before

    async def test_put_settings_unknown_option_rejected(
        self, app: FastAPI, client: AsyncClient, stable_jwt_secret: str
    ) -> None:

        response = await client.put(app.url_path_for("update_server_settings"), json={"Server": {"prot": "http"}})
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_put_settings_qemu_kvmclock(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        response = await client.put(app.url_path_for("update_server_settings"), json={"Qemu": {"kvmclock": "disabled"}})
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["Qemu"]["kvmclock"] == "disabled"
        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert parsed["Qemu"]["kvmclock"] == "disabled"

        response = await client.put(app.url_path_for("update_server_settings"), json={"Qemu": {"kvmclock": "off"}})
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_put_settings_docker(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        response = await client.put(
            app.url_path_for("update_server_settings"),
            json={"Docker": {"allow_host_binds": True, "host_bind_roots": "/srv/lab;/opt/gns3/share"}},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["Docker"]["allow_host_binds"] is True
        assert response.json()["Docker"]["host_bind_roots"] == ["/srv/lab", "/opt/gns3/share"]
        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert parsed.getboolean("Docker", "allow_host_binds") is True
        assert parsed["Docker"]["host_bind_roots"] == "/srv/lab;/opt/gns3/share"  # semicolon-separated

        # a relative host_bind_root fails validation in update_config, the file is left untouched
        response = await client.put(
            app.url_path_for("update_server_settings"), json={"Docker": {"host_bind_roots": "srv/lab"}}
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        # unknown Docker options are rejected at request validation
        response = await client.put(app.url_path_for("update_server_settings"), json={"Docker": {"frobnicate": True}})
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_put_settings_server_kernel_datapath(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        # the kernel datapath settings are read per-link at wiring time
        # (udp_link): they hot-apply, no restart is required
        response = await client.put(
            app.url_path_for("update_server_settings"),
            json={"Server": {"enable_kernel_datapath": False, "vxlan_dstport": 4790}},
        )
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["Server"]["enable_kernel_datapath"] is False
        assert body["Server"]["vxlan_dstport"] == 4790
        assert "Server.enable_kernel_datapath" not in body["restart_required"]
        assert "Server.vxlan_dstport" not in body["restart_required"]

        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert parsed["Server"]["enable_kernel_datapath"] == "False"
        assert parsed["Server"]["vxlan_dstport"] == "4790"

        # out-of-range port rejected at request validation
        response = await client.put(
            app.url_path_for("update_server_settings"), json={"Server": {"vxlan_dstport": 70000}}
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_put_settings_jwt_secret_key_rejected(
        self, app: FastAPI, client: AsyncClient, stable_jwt_secret: str
    ) -> None:

        response = await client.put(
            app.url_path_for("update_server_settings"), json={"Controller": {"jwt_secret_key": "nope"}}
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_put_settings_conflict(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str, tmpdir
    ) -> None:

        override_path = str(tmpdir / "override.conf")
        with open(override_path, "w") as f:
            f.write("[Server]\nhost = 10.0.0.1\n")
        # a later configuration file takes precedence over the main one
        Config.instance()._files.append(override_path)

        response = await client.put(
            app.url_path_for("update_server_settings"), json={"Server": {"host": "192.168.1.1"}}
        )
        assert response.status_code == status.HTTP_409_CONFLICT

    async def test_put_settings_empty_body(self, app: FastAPI, client: AsyncClient, config: Config) -> None:

        response = await client.put(app.url_path_for("update_server_settings"), json={})
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["restart_required"] == []
        assert body["Server"]["host"]  # current values are returned

    async def test_put_settings_ldap(
        self, app: FastAPI, client: AsyncClient, config: Config, stable_jwt_secret: str
    ) -> None:

        response = await client.put(
            app.url_path_for("update_server_settings"),
            json={
                "LDAP": {
                    "enabled": True,
                    "uri": "ldaps://ldap.example.com:636",
                    "bind_dn": "cn=admin,dc=example,dc=com",
                    "bind_password": "placeholder_password",
                    "base_dn": "ou=users,dc=example,dc=com",
                    "group_mapping": {"vCenter Users": ["vCenter", "Users"]},
                }
            },
        )
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["LDAP"]["enabled"] is True
        assert body["LDAP"]["uri"] == "ldaps://ldap.example.com:636"
        assert body["LDAP"]["bind_dn"] == "cn=admin,dc=example,dc=com"
        assert body["LDAP"]["bind_password"] == SECRET_MASK
        assert body["LDAP"]["group_mapping"] == {"vCenter Users": ["vCenter", "Users"]}
        assert "LDAP.enabled" not in body["restart_required"]

        parsed = configparser.ConfigParser()
        parsed.read(config._main_config_file)
        assert parsed["LDAP"]["enabled"] == "True"
        assert parsed["LDAP"]["uri"] == "ldaps://ldap.example.com:636"
        assert parsed["LDAP"]["bind_password"] == "placeholder_password"
        assert json.loads(parsed["LDAP"]["group_mapping"]) == {"vCenter Users": ["vCenter", "Users"]}

    async def test_post_test_ldap_connection(self, app: FastAPI, client: AsyncClient, config: Config) -> None:
        from ldap3 import MOCK_SYNC, NONE, Connection, Server

        server = Server("mock_ldap_test", get_info=NONE)
        conn = Connection(
            server,
            user="cn=admin,dc=example,dc=com",
            password="placeholder_password",
            client_strategy=MOCK_SYNC,
        )
        conn.bind()
        conn.strategy.add_entry(
            "cn=admin,dc=example,dc=com",
            {"userPassword": "placeholder_password", "cn": "admin"},
        )
        conn.strategy.add_entry(
            "uid=testuser,ou=users,dc=example,dc=com",
            {"objectClass": ["person"], "uid": "testuser"},
        )

        orig_server = ldap_service._server
        orig_strategy = ldap_service._client_strategy
        ldap_service._server = server
        ldap_service._client_strategy = MOCK_SYNC

        try:
            response = await client.post(
                app.url_path_for("test_ldap_connection"),
                json={
                    "enabled": True,
                    "uri": "ldap://mock_ldap_test:389",
                    "bind_dn": "cn=admin,dc=example,dc=com",
                    "bind_password": "placeholder_password",
                    "base_dn": "ou=users,dc=example,dc=com",
                },
            )
            assert response.status_code == status.HTTP_200_OK
            body = response.json()
            assert body["status"] == "success"
            assert body["bind_successful"] is True
            assert body["user_search_successful"] is True
            assert body["users_found"] >= 1
            assert "Directory server bind successful" in body["message"]
        finally:
            ldap_service._server = orig_server
            ldap_service._client_strategy = orig_strategy

    async def test_update_settings_warns_when_ldap_enabled_without_ssl(
        self, app: FastAPI, client: AsyncClient, config: Config, caplog: pytest.LogCaptureFixture
    ) -> None:
        """
        Verify that enabling LDAP while native SSL is disabled logs a prominent security warning.
        """
        try:
            with caplog.at_level(logging.WARNING):
                response = await client.put(
                    app.url_path_for("update_server_settings"),
                    json={"LDAP": {"enabled": True}},
                )
                assert response.status_code == status.HTTP_200_OK
                assert any(
                    "SECURITY WARNING: LDAP authentication is active over unencrypted HTTP" in record.message
                    for record in caplog.records
                )
        finally:
            await client.put(
                app.url_path_for("update_server_settings"),
                json={"LDAP": {"enabled": False}},
            )
