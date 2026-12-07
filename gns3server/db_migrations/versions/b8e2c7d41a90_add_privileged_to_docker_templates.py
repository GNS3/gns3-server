"""Add privileged to Docker templates."""

import sqlalchemy as sa
from alembic import op

revision = "b8e2c7d41a90"
down_revision = "a4d1f6b83c52"
branch_labels = None
depends_on = None


def upgrade():
    # Idempotent: databases touched by earlier builds may already have the column.
    # Backfilled to True: containers ran privileged unconditionally before the
    # setting existed, so every legacy template keeps that behavior.
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("docker_templates")}
    if "privileged" not in existing:
        op.add_column(
            "docker_templates",
            sa.Column("privileged", sa.Boolean(), nullable=False, server_default=sa.true()),
        )


def downgrade():
    op.drop_column("docker_templates", "privileged")
