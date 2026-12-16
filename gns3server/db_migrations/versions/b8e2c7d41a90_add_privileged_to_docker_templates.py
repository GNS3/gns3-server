"""Add privileged to Docker templates."""

import sqlalchemy as sa
from alembic import op

revision = "b8e2c7d41a90"
down_revision = "c5b2d8e1f730"
branch_labels = None
depends_on = None


def upgrade():
    # Idempotent: databases touched by earlier builds may already have the column.
    # Nullable on purpose: NULL means "auto" — privileged only for containers
    # that skip GNS3 init.sh (systemd-based NOS images).
    # A bare database without docker_templates (created by create_all at first
    # startup, already with the column) needs no migration.
    inspector = sa.inspect(op.get_bind())
    if "docker_templates" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("docker_templates")}
    if "privileged" not in existing:
        op.add_column("docker_templates", sa.Column("privileged", sa.Boolean(), nullable=True))


def downgrade():
    op.drop_column("docker_templates", "privileged")
