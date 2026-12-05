"""Ordnet einen entkoppelten Update-Lauf seiner freigegebenen Aktion zu."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f2a3b4c5d6e7"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None

TABLE = "ext_nexus_soc_update_runs"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    if "action_id" not in columns:
        op.add_column(TABLE, sa.Column("action_id", sa.String(length=64), nullable=True))
    if "action_result" not in columns:
        op.add_column(TABLE, sa.Column("action_result", sa.JSON(none_as_null=True), nullable=True))
    if "ix_ext_nexus_soc_update_runs_action_id" not in {index["name"] for index in inspector.get_indexes(TABLE)}:
        op.create_index("ix_ext_nexus_soc_update_runs_action_id", TABLE, ["action_id"])


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_index("ix_ext_nexus_soc_update_runs_action_id")
        batch.drop_column("action_id")
        batch.drop_column("action_result")
