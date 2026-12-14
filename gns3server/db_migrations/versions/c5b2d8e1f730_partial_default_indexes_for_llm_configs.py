"""Make the LLM model config default indexes partial on SQLite."""

import sqlalchemy as sa
from alembic import op

revision = "c5b2d8e1f730"
down_revision = "a4d1f6b83c52"
branch_labels = None
depends_on = None

_INDEXES = {
    "unique_user_default": ("user_id", "is_default = 1 AND user_id IS NOT NULL"),
    "unique_group_default": ("group_id", "is_default = 1 AND group_id IS NOT NULL"),
}


def upgrade():
    # PostgreSQL already has the partial indexes. SQLite databases created from the
    # models got them without the WHERE clause, which allowed only one config per owner.
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    inspector = sa.inspect(bind)
    if "llm_model_configs" not in inspector.get_table_names():
        return
    existing = {index["name"]: index for index in inspector.get_indexes("llm_model_configs")}
    for name, (column, where) in _INDEXES.items():
        if name in existing:
            if existing[name].get("dialect_options", {}).get("sqlite_where") is not None:
                continue
            op.drop_index(name, table_name="llm_model_configs")
        op.execute(f"CREATE UNIQUE INDEX {name} ON llm_model_configs ({column}) WHERE {where}")


def downgrade():
    pass
