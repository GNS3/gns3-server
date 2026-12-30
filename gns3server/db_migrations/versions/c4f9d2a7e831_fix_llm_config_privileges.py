"""
Fix the LLMConfig privileges added by a8829e6c069b: the Administrator role did not get them,
and on SQLite their IDs were saved with dashes, so they could not be found by ID.
"""

import sqlalchemy as sa
from alembic import op

revision = "c4f9d2a7e831"
down_revision = "a7c3e5f9b214"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if "privilege_role_map" not in sa.inspect(bind).get_table_names():
        return
    if bind.dialect.name == "sqlite":
        # copy, repoint, delete: a foreign key prevents changing the ID in place
        op.execute(
            "INSERT INTO privileges (privilege_id, name, description)"
            " SELECT REPLACE(privilege_id, '-', ''), name, description FROM privileges WHERE privilege_id LIKE '%-%'"
        )
        op.execute(
            "UPDATE privilege_role_map SET privilege_id = REPLACE(privilege_id, '-', '') WHERE privilege_id LIKE '%-%'"
        )
        op.execute("DELETE FROM privileges WHERE privilege_id LIKE '%-%'")
    op.execute(
        "INSERT INTO privilege_role_map (privilege_id, role_id)"
        " SELECT p.privilege_id, r.role_id FROM privileges p, roles r"
        " WHERE p.name IN ('LLMConfig.Allocate', 'LLMConfig.Audit', 'LLMConfig.Modify') AND r.name = 'Administrator'"
        " AND NOT EXISTS ("
        " SELECT 1 FROM privilege_role_map m WHERE m.privilege_id = p.privilege_id AND m.role_id = r.role_id)"
    )


def downgrade():
    pass
