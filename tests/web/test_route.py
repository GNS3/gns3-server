import asyncio
import configparser
import re
from types import SimpleNamespace

import aiohttp
import pytest

from gns3server.web.route import Route


@pytest.fixture
def auth_config():
    config = configparser.ConfigParser()
    config["Server"] = {"auth": "true", "user": "admin", "password": "password"}
    return config["Server"]


def request(method, path, headers=None, **kwargs):
    return SimpleNamespace(method=method, path=path, headers=headers or {}, **kwargs)


def test_wildcard_routes_require_authentication(auth_config):
    routes = [(method, route) for method, route, _ in Route.get_routes()
              if route.endswith(":.+}") or route.endswith(":.*}")]
    assert len(routes) == 17
    for method, route in routes:
        path = re.sub(r"\{[^{}]+\}", "value", route)
        path = path.rsplit("/", 1)[0] + "/dir/console/ws"
        response = Route.authenticate(request(method, path), route, auth_config)
        assert response.status == 401, (method, route)
        assert response.headers["WWW-Authenticate"] == 'Basic realm="GNS3 server"'


def test_console_exemption_only_applies_to_matching_get_routes(auth_config):
    routes = [(method, route) for method, route, _ in Route.get_routes() if route.endswith("/console/ws")]
    assert len(routes) == 8
    for method, route in routes:
        path = route.replace("{project_id}", "project").replace("{node_id}", "node")
        assert method == "GET"
        assert Route.authenticate(request("GET", path), route, auth_config) is None
        assert Route.authenticate(request("POST", path), route, auth_config).status == 401
        assert Route.authenticate(request("GET", path + "/extra"), route, auth_config).status == 401
    controller_route = "/v2/projects/{project_id}/nodes/{node_id}/console/ws"
    compute_path = "/v2/compute/projects/project/qemu/nodes/node/console/ws"
    assert Route.authenticate(request("GET", compute_path), controller_route, auth_config).status == 401


def test_authentication_and_disabled_auth_still_work(auth_config):
    route = "/v2/compute/qemu/images/{filename:.+}"
    path = "/v2/compute/qemu/images/dir/console/ws"
    credentials = aiohttp.BasicAuth("admin", "password").encode()
    assert Route.authenticate(request("POST", path, {"AUTHORIZATION": credentials}), route, auth_config) is None
    assert Route.authenticate(request("POST", path), route, auth_config).status == 401
    auth_config["auth"] = "false"
    assert Route.authenticate(request("POST", path), route, auth_config) is None


async def test_wildcard_requests_are_rejected_by_router(http_client, config):
    config.set_section_config("Server", {"auth": True, "user": "admin", "password": "password"})
    try:
        routes = [(method, route) for method, route, _ in Route.get_routes()
                  if route.endswith(":.+}") or route.endswith(":.*}")]
        for method, route in routes:
            path = re.sub(r"\{[^{}]+\}", "value", route)
            path = path.rsplit("/", 1)[0] + "/dir/console/ws"
            response = await http_client.request(method, path)
            assert response.status == 401, (method, route)
        response = await http_client.get("/v2/version", auth=aiohttp.BasicAuth("admin", "password"))
        assert response.status == 200
    finally:
        config.clear()


async def test_node_file_console_suffix_does_not_skip_lock(config):
    entered = asyncio.Event()

    async def handler(request, response):
        entered.set()

    wrapped = Route.get("/v2/projects/{project_id}/nodes/{node_id}/files/{path:.+}",
                        raw=True, api_version=None)(handler)
    lock = asyncio.Lock()
    await lock.acquire()
    key = "controller:project:node"
    Route._node_locks[key] = {"lock": lock, "concurrency": 0}
    req = request("GET", "/v2/projects/project/nodes/node/files/console/ws",
                  match_info={"project_id": "project", "node_id": "node"}, query_string="")
    task = asyncio.create_task(wrapped(req))
    try:
        await asyncio.sleep(0)
        assert not entered.is_set()
        assert Route._node_locks[key]["concurrency"] == 1
    finally:
        lock.release()
        await task
        Route._node_locks.pop(key, None)
        Route._routes.pop()
    assert entered.is_set()
