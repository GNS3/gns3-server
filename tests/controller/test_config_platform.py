"""``config_platform``: conversion of older data, validation, and independence from the Netmiko device type."""

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from gns3server.controller.appliance import Appliance
from gns3server.controller.appliance_to_template import ApplianceToTemplate
from gns3server.controller.configurations import startup_delivery
from gns3server.controller.node import Node
from gns3server.controller.topology import GNS3_FILE_FORMAT_REVISION, load_topology
from gns3server.db_migrations.versions import d3f8a1c6e492_add_config_platform_to_templates as migration
from gns3server.schemas.configurations import CONFIG_PLATFORMS, convert_netmiko_device_type

APPLIANCES = Path(__file__).parents[2] / "gns3server" / "appliances"


@pytest.mark.parametrize(
    "node_type,declared,expected",
    [
        ("qemu", "cisco_xe", "cisco_ios"),
        ("qemu", "arista_eos_telnet", "arista_eos"),
        ("qemu", "linux", None),
        ("qemu", "gns3_frr_telnet", None),
        ("docker", "gns3_frr_telnet", "frr"),
        ("docker", "linux", "linux_interfaces"),
        ("docker", "cisco_xr_telnet", "cisco_xr"),
        ("docker", "gns3_nokia_srl_telnet", None),
        ("vpcs", "gns3_vpcs_telnet", None),
        ("iou", "cisco_ios", None),
        ("docker", None, None),
        ("docker", "", None),
    ],
)
def test_older_device_types_are_converted(node_type, declared, expected):
    assert convert_netmiko_device_type(node_type, declared) == expected


def test_opening_a_project_converts_only_nodes_that_never_had_the_field(tmp_path):
    def node(**fields):
        return {"node_id": str(uuid4()), "compute_id": "local", "name": "n", "node_type": "docker", **fields}

    nodes = [
        node(netmiko_device_type="gns3_frr_telnet"),
        node(netmiko_device_type="gns3_frr_telnet", config_platform=None),
        node(netmiko_device_type="cisco_xr_telnet", config_platform="linux_interfaces"),
        # An unknown value must not stop the project from opening.
        node(config_platform="from the future"),
    ]
    path = tmp_path / "project.gns3"
    path.write_text(
        json.dumps(
            {
                "auto_close": True,
                "name": "p",
                "project_id": str(uuid4()),
                "revision": GNS3_FILE_FORMAT_REVISION,
                "topology": {"computes": [], "drawings": [], "links": [], "nodes": nodes},
                "type": "topology",
                "version": "3.1.0a8",
            }
        )
    )
    loaded = load_topology(str(path))["topology"]["nodes"]
    assert [n["config_platform"] for n in loaded] == ["frr", None, "linux_interfaces", "from the future"]


@pytest.mark.parametrize(
    "filename,platform,resolved",
    [
        ("frr-docker", "frr", ("native", "frr")),
        ("cisco-csr1000v", "cisco_ios", ("console", "cisco_ios")),
        ("arista-veos", "arista_eos", ("media", "arista_eos")),
        ("cisco-xrd-control-plane", "cisco_xr", ("console", "cisco_xr")),
        # These run without GNS3's network setup and have no recipe: no platform, not a Linux container.
        ("arista-ceos", None, ("console", None)),
        ("srlinux", None, ("console", None)),
    ],
)
def test_bundled_appliances_install_with_a_platform(controller, filename, platform, resolved):
    appliance = Appliance("path", json.loads((APPLIANCES / f"{filename}.gns3a").read_text()))
    appliance.convert_device_type()
    data = appliance.asdict()
    version = data["versions"][0] if data.get("versions") else None
    template = ApplianceToTemplate().new_template(data, version, "local")
    assert template.get("config_platform") == platform
    node = SimpleNamespace(
        node_type=template["template_type"],
        config_platform=template.get("config_platform"),
        console_type=template.get("console_type"),
        properties=template,
    )
    delivery = startup_delivery(node)
    assert (delivery.method, delivery.driver) == resolved


def test_an_unusable_appliance_platform_never_fails_an_installation(controller):
    data = json.loads((APPLIANCES / "frr-docker.gns3a").read_text()) | {"config_platform": "nonsense"}
    assert "config_platform" not in ApplianceToTemplate().new_template(data, None, "local")


def test_the_automation_type_does_not_change_the_platform():
    node = SimpleNamespace(
        node_type="qemu", config_platform="cisco_asa", netmiko_device_type="cisco_xr_telnet", properties={}
    )
    assert startup_delivery(node).driver == "cisco_asa"
    node.config_platform = None
    assert startup_delivery(node).driver is None


def test_the_migration_converts_templates_like_projects():
    engine = sa.create_engine("sqlite://")
    declared = {*migration.DOCKER_PLATFORMS, "gns3_nokia_srl_telnet", "", None}
    rows = [(kind, value) for kind in (*CONFIG_PLATFORMS, "vpcs") for value in declared]
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE templates (template_type TEXT, netmiko_device_type TEXT)")
        connection.exec_driver_sql("INSERT INTO templates VALUES (?, ?)", rows)
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
            stored = connection.exec_driver_sql("SELECT * FROM templates").all()
            assert len(stored) == len(rows)
            for kind, value, platform in stored:
                assert platform == convert_netmiko_device_type(kind, value)
            migration.downgrade()
        assert len(sa.inspect(connection).get_columns("templates")) == 2


@pytest.mark.parametrize(
    "node_type,fields,expected",
    [
        ("vpcs", {}, {"platform": "vpcs", "delivery": "native"}),
        ("docker", {"properties": {"image": "gns3/frr", "adapters": 1}}, {"platform": "frr", "delivery": "native"}),
        (
            "docker",
            {"properties": {"image": "alpine", "adapters": 1}},
            {"platform": "linux_interfaces", "delivery": "native"},
        ),
        ("qemu", {"config_platform": "cisco_asa"}, {"platform": "cisco_asa", "delivery": "console"}),
        (
            "qemu",
            {"properties": {"startup_media_profile": "cisco-viptela"}},
            {"platform": None, "delivery": "media"},
        ),
        ("cloud", {}, None),
    ],
)
def test_a_node_reports_its_resolved_platform_without_saving_it(project, compute, node_type, fields, expected):
    node = Node(project, compute, "n", node_type=node_type, **fields)
    assert node.asdict()["configuration"] == expected
    assert "configuration" not in node.asdict(topology_dump=True)
