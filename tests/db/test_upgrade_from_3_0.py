"""Upgrade of a database created by GNS3 3.0."""

from importlib import import_module

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.orm import Session

from gns3server.db.models import Base
from gns3server.db.models.privileges import Privilege
from gns3server.db.models.roles import Role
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


def test_administrators_get_usable_llm_config_privileges():
    versions = "gns3server.db_migrations.versions."
    added = import_module(versions + "a8829e6c069b_add_llm_config_privileges")
    fixed = import_module(versions + "c4f9d2a7e831_fix_llm_config_privileges")
    with sa.create_engine("sqlite://").connect() as connection, Session(connection) as session:
        connection.execute(sa.text("PRAGMA foreign_keys=ON"))
        Base.metadata.create_all(connection)
        connection.execute(sa.text("DELETE FROM privileges WHERE name LIKE 'LLMConfig.%'"))
        with Operations.context(MigrationContext.configure(connection)):
            added.upgrade()
            fixed.upgrade()
        administrator = session.scalars(sa.select(Role).where(Role.name == "Administrator")).one()
        ids = [p.privilege_id for p in administrator.privileges if p.name.startswith("LLMConfig.")]
        assert len(session.scalars(sa.select(Privilege).where(Privilege.privilege_id.in_(ids))).all()) == 3
