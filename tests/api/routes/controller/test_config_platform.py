"""Routes that list and validate ``config_platform``."""

import uuid

import pytest
from sqlalchemy import update

from gns3server.db.models import Template
from gns3server.schemas.configurations import CONFIG_PLATFORMS

pytestmark = pytest.mark.asyncio


async def test_the_supported_platforms_are_listed(client):
    response = await client.get("/v3/startup-configurations/platforms")
    assert response.status_code == 200
    platforms = {item.pop("name"): item for item in response.json()}
    assert set(platforms) == set().union(*CONFIG_PLATFORMS.values())
    assert platforms["frr"] == {
        "title": "FRRouting (Docker)",
        "node_types": ["docker"],
        "restorable": True,
    }
    assert platforms["cisco_xr"]["node_types"] == ["qemu", "docker"]
    assert platforms["cisco_xr"]["restorable"] is True
    assert platforms["cisco_viptela"]["restorable"] is False


@pytest.mark.parametrize(
    "template_type,platform,status",
    [
        ("docker", "frr", 201),
        # Stored under the name of its recipe.
        ("docker", "cisco_xr_telnet", 201),
        ("qemu", "frr", 400),
        ("qemu", "cisco_ios_telnet", 201),
        ("vpcs", "cisco_ios", 400),
        ("docker", "gns3_frr_telnet", 422),
    ],
)
async def test_templates_accept_only_a_platform_of_their_type(client, template_type, platform, status):
    params = {"name": str(uuid.uuid4()), "compute_id": "local", "template_type": template_type}
    if template_type == "docker":
        params["image"] = "gns3/frr"
    response = await client.post("/v3/templates", json=params | {"config_platform": platform})
    assert response.status_code == status, response.text
    if status == 201:
        assert response.json()["config_platform"] == platform.removesuffix("_telnet")
        return
    created = await client.post("/v3/templates", json=params)
    assert created.status_code == 201 and created.json()["config_platform"] is None
    url = f"/v3/templates/{created.json()['template_id']}"
    assert (await client.put(url, json={"config_platform": platform})).status_code == status


async def test_a_platform_is_not_a_netmiko_device_type(client, db_session):
    """It is refused as a new value, but a template that already stores one can still be edited."""
    params = {"name": str(uuid.uuid4()), "compute_id": "local", "template_type": "qemu", "platform": "x86_64"}
    refused = await client.post("/v3/templates", json=params | {"netmiko_device_type": "cisco_asa"})
    assert refused.status_code == 400 and "cisco_asa" in refused.json()["message"]

    created = await client.post("/v3/templates", json=params)
    assert created.status_code == 201
    template_id = created.json()["template_id"]
    url = f"/v3/templates/{template_id}"
    assert (await client.put(url, json={"netmiko_device_type": "cisco_asa"})).status_code == 400

    query = update(Template).where(Template.template_id == uuid.UUID(template_id))
    await db_session.execute(query.values(netmiko_device_type="cisco_asa"))
    await db_session.commit()
    saved = await client.put(url, json={"netmiko_device_type": "cisco_asa", "usage": "edited"})
    assert saved.status_code == 200, saved.text
    assert (saved.json()["netmiko_device_type"], saved.json()["usage"]) == ("cisco_asa", "edited")
    assert (await client.put(url, json={"netmiko_device_type": "mikrotik_routeros"})).status_code == 400
