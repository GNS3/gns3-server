"""add mac_address field in Docker templates table

Revision ID: 9a5292aa4389
Revises: 7ceeddd9c9a8
Create Date: 2024-09-18 17:52:53.429522

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "9a5292aa4389"
down_revision = "7ceeddd9c9a8"
branch_labels = None
depends_on = None


def upgrade() -> None:

    # GNS3 3.0 does not save the revision of a new database, which already has this column
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("docker_templates")}
    if "mac_address" not in columns:
        op.add_column("docker_templates", sa.Column("mac_address", sa.String()))


def downgrade() -> None:

    op.drop_column("docker_templates", "mac_address")
