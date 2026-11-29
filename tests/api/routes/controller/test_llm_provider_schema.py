"""
Tests for the LLM provider schema endpoint and provider validation on save.

GET /v3/access/llm-model-configs/provider-schema returns field descriptors
for declared AND installed providers. Saving a configuration rejects
providers without declared metadata; legacy configs keep an unknown
provider as long as it is not switched.
"""

import os

import pytest
import pytest_asyncio

from gns3server.api.routes.controller import llm_model_configs as llm_routes
from gns3server.config import Config
from gns3server.controller.controller_error import ControllerBadRequestError
from gns3server.schemas.controller.rbac import ACECreate
from gns3server.services import auth_service
from gns3server.services.authentication import DEFAULT_JWT_SECRET_KEY

pytestmark = pytest.mark.asyncio


def _config_payload(provider: str) -> dict:
    return {
        "name": f"cfg-{provider}",
        "model_type": "text",
        "provider": provider,
        "base_url": "https://api.deepseek.com/v1" if provider == "deepseek" else "https://api.example.com",
        "model": "deepseek-flash",
        "api_key": "test-key",
        "context_limit": 128,
    }


class TestProviderSchemaEndpoint:
    async def test_lists_declared_and_installed_providers(self, client, app) -> None:
        response = await client.get(app.url_path_for("get_llm_provider_schemas"))

        assert response.status_code == 200
        data = response.json()
        providers = {p["provider"]: p for p in data["providers"]}
        assert data["total"] == len(data["providers"])
        assert "deepseek" in providers
        assert "anthropic" in providers
        assert "openai" in providers
        assert "google_genai" in providers
        # Not declared in the registry: never offered, installed or not
        assert "ollama" not in providers
        assert "aws" not in providers

    async def test_no_provider_schema_offers_temperature(self, client, app) -> None:
        """Sampling parameters are gone entirely: Anthropic rejects them on
        every model, OpenAI reasoning models reject temperature."""
        response = await client.get(app.url_path_for("get_llm_provider_schemas"))

        assert response.status_code == 200
        for provider in response.json()["providers"]:
            field_names = [f["name"] for f in provider["fields"]]
            assert "temperature" not in field_names

    async def test_unknown_provider_filter_is_empty(self, client, app) -> None:
        response = await client.get(app.url_path_for("get_llm_provider_schemas") + "?provider=bogus")

        assert response.status_code == 200
        assert response.json() == {"providers": [], "total": 0}

    async def test_base_url_and_context_limit_carry_defaults(self, client, app) -> None:
        """The web UI pre-fills from field.default; placeholder is hint text
        only. Every current catalog is 1M or larger, so context_limit
        defaults to 1000 everywhere."""
        response = await client.get(app.url_path_for("get_llm_provider_schemas"))

        assert response.status_code == 200
        for provider in response.json()["providers"]:
            fields = {f["name"]: f for f in provider["fields"]}
            assert fields["base_url"]["default"]
            assert fields["context_limit"]["default"] == 1000

    async def test_model_field_is_free_text(self, client, app) -> None:
        """Model names are never hardcoded; the catalog comes from the
        live fetch endpoint, with free text as the fallback."""
        response = await client.get(app.url_path_for("get_llm_provider_schemas"))

        assert response.status_code == 200
        for provider in response.json()["providers"]:
            fields = {f["name"]: f for f in provider["fields"]}
            assert fields["model"]["type"] == "string"
            # Serialized ProviderField always carries the key; unset is null
            assert fields["model"]["options"] is None


class TestProviderValidationOnSave:
    # The table allows one config row per user (UNIQUE constraint), so the
    # tests in this class share a single created row.
    @pytest_asyncio.fixture(loop_scope="class", scope="class")
    @classmethod
    async def deepseek_config(cls, client, app, test_user) -> dict:
        # A freshly created app generates its own JWT secret file; pin it
        # to the default key so the class-scoped bearer token is accepted
        # even when this class runs first (stable_jwt_secret pattern).
        path = os.path.join(os.path.dirname(Config.instance()._main_config_file), "gns3_jwt_secret_key")
        with open(path, "w") as f:
            f.write(DEFAULT_JWT_SECRET_KEY)

        url = app.url_path_for("create_user_llm_model_config", user_id=str(test_user.user_id))
        response = await client.post(url, json=_config_payload("deepseek"))
        assert response.status_code == 201, response.text
        return response.json()

    async def _current_version(self, client, app, test_user) -> int:
        """Update tests mutate the shared row, so always PUT against the
        version that is current on the server."""
        url = app.url_path_for("get_user_own_llm_model_configs", user_id=str(test_user.user_id))
        response = await client.get(url)
        assert response.status_code == 200, response.text
        return response.json()[0]["version"]

    async def test_create_rejects_undeclared_provider(self, client, app, test_user) -> None:
        url = app.url_path_for("create_user_llm_model_config", user_id=str(test_user.user_id))
        response = await client.post(url, json=_config_payload("ollama"))

        assert response.status_code == 400
        assert "Unsupported LLM provider" in response.json()["message"]

    async def test_created_config_has_declared_provider(self, deepseek_config) -> None:
        assert deepseek_config["config"]["provider"] == "deepseek"

    async def test_update_rejects_switching_to_undeclared_provider(
        self, client, app, test_user, deepseek_config
    ) -> None:
        version = await self._current_version(client, app, test_user)
        url = app.url_path_for(
            "update_user_llm_model_config", user_id=str(test_user.user_id), config_id=deepseek_config["config_id"]
        )
        response = await client.put(
            url,
            json={"provider": "mistral", "expected_version": version},
        )

        assert response.status_code == 400
        assert "Unsupported LLM provider" in response.json()["message"]

    async def test_update_allows_unchanged_provider(self, client, app, test_user, deepseek_config) -> None:
        version = await self._current_version(client, app, test_user)
        url = app.url_path_for(
            "update_user_llm_model_config", user_id=str(test_user.user_id), config_id=deepseek_config["config_id"]
        )
        response = await client.put(
            url,
            json={"provider": "deepseek", "expected_version": version},
        )

        assert response.status_code == 200
        assert response.json()["config"]["provider"] == "deepseek"

    async def test_update_normalizes_null_string_numbers(self, client, app, test_user, deepseek_config) -> None:
        """The web UI serializes empty form fields as the string 'null'."""
        version = await self._current_version(client, app, test_user)
        url = app.url_path_for(
            "update_user_llm_model_config", user_id=str(test_user.user_id), config_id=deepseek_config["config_id"]
        )
        response = await client.put(
            url,
            json={
                "provider": "deepseek",
                "max_steps": "null",
                "request_timeout": "null",
                "expected_version": version,
            },
        )

        assert response.status_code == 200, response.text


class TestProviderModelsEndpoint:
    @staticmethod
    async def _create_config(client, app, user_id, name: str, api_key: str) -> dict:
        url = app.url_path_for("create_user_llm_model_config", user_id=str(user_id))
        payload = {
            "name": name,
            "model_type": "text",
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "api_key": api_key,
            "context_limit": 1000,
        }
        response = await client.post(url, json=payload)
        assert response.status_code == 201, response.text
        return response.json()

    async def test_rejects_undeclared_provider(self, client, app) -> None:
        url = app.url_path_for("fetch_llm_provider_models")
        response = await client.post(url, json={"provider": "ollama", "api_key": "k"})

        assert response.status_code == 400
        assert "Unsupported LLM provider" in response.json()["message"]

    async def test_requires_api_key(self, client, app) -> None:
        url = app.url_path_for("fetch_llm_provider_models")
        response = await client.post(url, json={"provider": "deepseek"})

        assert response.status_code == 400
        assert "API key" in response.json()["message"]

    async def test_returns_live_catalog(self, client, app, monkeypatch) -> None:
        async def fake_fetch(url: str, headers: dict) -> dict:
            assert "api.deepseek.com" in url
            assert headers["Authorization"] == "Bearer k-test"
            return {"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]}

        monkeypatch.setattr(llm_routes, "_fetch_provider_models", fake_fetch)
        url = app.url_path_for("fetch_llm_provider_models")
        response = await client.post(url, json={"provider": "deepseek", "api_key": "k-test"})

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["provider"] == "deepseek"
        assert [m["id"] for m in data["models"]] == ["deepseek-flash", "deepseek-v4-pro"]
        assert data["total"] == 2

    async def test_provider_auth_error_maps_to_400(self, client, app, monkeypatch) -> None:
        async def fake_fetch(url: str, headers: dict) -> dict:
            raise ControllerBadRequestError("Could not list models: the provider rejected the API key")

        monkeypatch.setattr(llm_routes, "_fetch_provider_models", fake_fetch)
        url = app.url_path_for("fetch_llm_provider_models")
        response = await client.post(url, json={"provider": "anthropic", "api_key": "bad"})

        assert response.status_code == 400
        assert "rejected the API key" in response.json()["message"]

    async def test_fetch_maps_http_status(self, monkeypatch) -> None:
        class FakeResponse:
            def __init__(self, status_code: int) -> None:
                self.status = status_code

            async def json(self) -> dict:
                return {}

            async def __aenter__(self) -> "FakeResponse":
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

        class FakeSession:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            async def __aenter__(self) -> "FakeSession":
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            def get(self, url: str, headers: dict | None = None) -> FakeResponse:
                return FakeResponse(401)

        monkeypatch.setattr(llm_routes.aiohttp, "ClientSession", FakeSession)
        with pytest.raises(ControllerBadRequestError) as exc_info:
            await llm_routes._fetch_provider_models("https://example.com/models", {})
        assert "rejected the API key" in str(exc_info.value)

    async def test_stored_key_fallback_rules(self, client, app, test_user, monkeypatch) -> None:
        """The stored-key fallback works for the owner only: own config plus
        matching provider. Superadmins get no bypass here either."""
        # Grant test_user LLMConfig.Audit on the endpoint, otherwise the
        # privilege dependency denies before the fallback rules run.
        roles_response = await client.get(app.url_path_for("get_roles"))
        assert roles_response.status_code == 200, roles_response.text
        user_role_id = next(r["role_id"] for r in roles_response.json() if r["name"] == "User")
        ace = ACECreate(
            path="/access/llm-model-configs/provider-models",
            ace_type="user",
            user_id=test_user.user_id,
            role_id=user_role_id,
        )
        ace_response = await client.post(app.url_path_for("create_ace"), json=ace.model_dump(mode="json"))
        assert ace_response.status_code == 201, ace_response.text

        users_response = await client.get(app.url_path_for("get_users"))
        assert users_response.status_code == 200, users_response.text
        admin_id = next(u["user_id"] for u in users_response.json() if u["username"] == "admin")

        # Cross-user saving is allowed (create/update keep the existing
        # rules); only the stored-key fallback is strictly owner-only.
        own_config = await self._create_config(client, app, str(test_user.user_id), "cfg-fetch", "stored-key-123")
        admin_config = await self._create_config(client, app, admin_id, "cfg-admin", "admin-secret-key")

        # The encryption key lives in the per-test secrets dir, so the config
        # must be decrypted within the same test that created it.
        token = auth_service.create_access_token(test_user.username, secret_key=DEFAULT_JWT_SECRET_KEY)
        headers = {"Authorization": f"Bearer {token}"}
        url = app.url_path_for("fetch_llm_provider_models")
        captured: dict = {}

        async def fake_fetch(url: str, headers: dict) -> dict:
            captured["headers"] = headers
            return {"data": [{"id": "deepseek-flash"}]}

        monkeypatch.setattr(llm_routes, "_fetch_provider_models", fake_fetch)

        # Own config + matching provider: the stored key is used, decrypted
        response = await client.post(
            url, json={"provider": "deepseek", "config_id": own_config["config_id"]}, headers=headers
        )
        assert response.status_code == 200, response.text
        assert captured["headers"]["Authorization"] == "Bearer stored-key-123"

        # Own config but the provider was switched: the old key is useless
        response = await client.post(
            url, json={"provider": "anthropic", "config_id": own_config["config_id"]}, headers=headers
        )
        assert response.status_code == 400
        assert "API key" in response.json()["message"]

        # Another user's config: denied for regular users...
        response = await client.post(
            url, json={"provider": "deepseek", "config_id": admin_config["config_id"]}, headers=headers
        )
        assert response.status_code == 400
        assert "another user" in response.json()["message"]

        # ...and denied for superadmins too
        response = await client.post(url, json={"provider": "deepseek", "config_id": own_config["config_id"]})
        assert response.status_code == 400
        assert "another user" in response.json()["message"]

    async def test_unknown_config_id_is_404(self, client, app) -> None:
        url = app.url_path_for("fetch_llm_provider_models")
        response = await client.post(
            url, json={"provider": "deepseek", "config_id": "00000000-0000-0000-0000-000000000000"}
        )

        assert response.status_code == 404
        assert "not found" in response.json()["message"]
