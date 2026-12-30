"""Upgrade of a database created by GNS3 3.0."""

from importlib import import_module

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.orm import Session

from gns3server.db.models import Base
from gns3server.db.models.templates import Template
from gns3server.db_migrations.versions import (
    a7c3e5f9b214_remove_vmware_and_virtualbox_templates as removed_templates,
)


def test_vmware_and_virtualbox_templates_are_removed():
    with sa.create_engine("sqlite://").connect() as connection, Session(connection) as session:
        Base.metadata.create_all(connection)
        rows = [{"name": name, "template_type": name} for name in ("vmware", "virtualbox", "vpcs")]
        connection.execute(sa.insert(Template.__table__), rows)
        with Operations.context(MigrationContext.configure(connection)):
            removed_templates.upgrade()
        assert [template.name for template in session.scalars(sa.select(Template))] == ["vpcs"]


def test_the_mac_address_column_may_already_exist():
    # GNS3 3.0 does not save the revision of a new database, so every migration runs
    migration = import_module("gns3server.db_migrations.versions.9a5292aa4389_add_mac_address_field_in_docker_")
    with sa.create_engine("sqlite://").connect() as connection:
        Base.metadata.create_all(connection)
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
