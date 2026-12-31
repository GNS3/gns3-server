"""Remove the templates of the VMware and VirtualBox emulators, which are no longer supported."""

import logging

import sqlalchemy as sa
from alembic import op

revision = "a7c3e5f9b214"
down_revision = "d3f8a1c6e492"
branch_labels = None
depends_on = None

log = logging.getLogger(__name__)


def upgrade():
    bind = op.get_bind()
    if "templates" not in sa.inspect(bind).get_table_names():
        return
    templates = sa.table("templates", sa.column("name"), sa.column("template_type"))
    removed = templates.c.template_type.in_(("vmware", "virtualbox"))
    for name, template_type in bind.execute(sa.select(templates).where(removed)).all():
        log.warning(f"Removing template '{name}': {template_type} is no longer supported")
    op.execute(templates.delete().where(removed))


def downgrade():
    pass
