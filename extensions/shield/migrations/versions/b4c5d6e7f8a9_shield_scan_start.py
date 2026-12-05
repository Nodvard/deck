"""Speichert fehlgeschlagene Scanstarts unabhängig vom Fehlertext."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b4c5d6e7f8a9"
down_revision = "24a91c739e62"
branch_labels = None
depends_on = None

TABLE = "ext_nexus_soc_scans"


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "start_failed" not in columns:
        op.add_column(TABLE, sa.Column("start_failed", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("start_failed")
