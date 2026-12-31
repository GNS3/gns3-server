"""
Dispatch-layer transport-error mapping (upstream issue #3315).

``_run_handler_sync`` must turn requests transport failures into in-band
``{"error": ...}`` results instead of letting them escape as exceptions
the mcpserver framework wraps into a bare "Error executing tool ..." —
the tool result is the only channel the AI reads, so the failure facts
(host, URL, reason) must be in it.
"""

import json

import pytest
import requests

from gns3server.agent.mcp import _run_handler_sync

UUID_PROJ = "01234567-89ab-cdef-0123-456789abcdef"


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setattr(
        "gns3server.agent.mcp._gns3_ctx",
        lambda: {"server_url": "http://192.0.2.1:3080", "jwt_token": "t", "jwt_username": "admin"},
    )


def _entries(handler, params):
    entries = _run_handler_sync(handler, params)
    assert len(entries) == 1 and entries[0]["type"] == "text"
    return json.loads(entries[0]["text"])


def test_connection_error_is_in_band(ctx):
    """Server unreachable -> in-band error carrying the host fact."""

    def handler(params, gns3_ctx):
        raise requests.ConnectionError("HTTPConnectionPool(host='192.0.2.1', port=3080): Max retries exceeded")

    result = _entries(handler, {"project_id": UUID_PROJ})
    assert result["error"].startswith("ConnectionError:")
    assert "192.0.2.1" in result["error"]


def test_read_timeout_is_in_band(ctx):
    """Read timeout -> in-band error carrying the timeout fact."""

    def handler(params, gns3_ctx):
        raise requests.ReadTimeout(
            "HTTPConnectionPool(host='192.0.2.1', port=3080): Read timed out. (read timeout=30.0)"
        )

    result = _entries(handler, {"project_id": UUID_PROJ})
    assert result["error"].startswith("ReadTimeout:")
    assert "Read timed out" in result["error"]


def test_http_error_status_is_in_band(ctx):
    """HTTP error status (raised by http_call's raise_for_status) rides
    the same mapping — its enhanced GNS3 message lands in the result."""

    def handler(params, gns3_ctx):
        raise requests.HTTPError("404: Project 'ghost' not found (Original 404 Error)")

    result = _entries(handler, {"project_id": UUID_PROJ})
    assert result["error"].startswith("HTTPError:")
    assert "404" in result["error"]


def test_locator_path_maps_too(ctx, monkeypatch):
    """The name-resolution pre-pass calls handlers too; a transport
    failure there maps instead of escaping, and the tool handler never
    runs."""

    def boom(params, gns3_ctx):
        raise requests.ConnectionError("no route to host")

    monkeypatch.setattr("gns3server.agent.mcp.locators.list_projects_handler", boom)

    calls = []

    def handler(params, gns3_ctx):
        calls.append(params)
        return {"ok": True}

    result = _entries(handler, {"project_id": "my-project"})
    assert result["error"].startswith("ConnectionError:")
    assert calls == []


def test_success_path_untouched(ctx):
    """A normal result still round-trips as the single text entry."""

    def handler(params, gns3_ctx):
        return {"message": "All nodes stopped", "project_id": params["project_id"]}

    result = _entries(handler, {"project_id": UUID_PROJ})
    assert result == {"message": "All nodes stopped", "project_id": UUID_PROJ}
