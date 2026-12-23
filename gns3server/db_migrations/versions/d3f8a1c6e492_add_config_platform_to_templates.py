"""Add config_platform to templates, converted from the Netmiko device type."""

import sqlalchemy as sa
from alembic import op

revision = "d3f8a1c6e492"
down_revision = "b8e2c7d41a90"
branch_labels = None
depends_on = None

# Frozen copy of the conversion rule at this revision.
CONSOLE_PLATFORMS = {
    "cisco_ios": "cisco_ios",
    "cisco_ios_telnet": "cisco_ios",
    "cisco_xe": "cisco_ios",
    "cisco_xe_ssh": "cisco_ios",
    "cisco_xe_telnet": "cisco_ios",
    "cisco_nxos": "cisco_nxos",
    "cisco_nxos_telnet": "cisco_nxos",
    "cisco_asa": "cisco_asa",
    "cisco_asa_ssh": "cisco_asa",
    "cisco_asa_telnet": "cisco_asa",
    "cisco_xr": "cisco_xr",
    "cisco_xr_telnet": "cisco_xr",
    "cisco_viptela": "cisco_viptela",
    "cisco_viptela_telnet": "cisco_viptela",
    "mikrotik_routeros": "mikrotik_routeros",
    "mikrotik_routeros_telnet": "mikrotik_routeros",
    "paloalto_panos": "paloalto_panos",
    "paloalto_panos_telnet": "paloalto_panos",
    "arista_eos": "arista_eos",
    "arista_eos_telnet": "arista_eos",
    "juniper_junos": "juniper_junos",
    "juniper_junos_telnet": "juniper_junos",
}
DOCKER_PLATFORMS = CONSOLE_PLATFORMS | {
    "gns3_frr_telnet": "frr",
    "linux": "linux_interfaces",
    "linux_telnet": "linux_interfaces",
}


def upgrade():
    # Idempotent: a bare database without templates (created by create_all at first
    # startup, already with the column) needs no migration.
    inspector = sa.inspect(op.get_bind())
    if "templates" not in inspector.get_table_names():
        return
    if "config_platform" in {column["name"] for column in inspector.get_columns("templates")}:
        return
    op.add_column("templates", sa.Column("config_platform", sa.String()))
    templates = sa.table(
        "templates", sa.column("template_type"), sa.column("netmiko_device_type"), sa.column("config_platform")
    )
    for template_type, platforms in (("qemu", CONSOLE_PLATFORMS), ("docker", DOCKER_PLATFORMS)):
        for device_type, platform in platforms.items():
            op.execute(
                templates.update()
                .where(templates.c.template_type == template_type, templates.c.netmiko_device_type == device_type)
                .values(config_platform=platform)
            )


def downgrade():
    op.drop_column("templates", "config_platform")
