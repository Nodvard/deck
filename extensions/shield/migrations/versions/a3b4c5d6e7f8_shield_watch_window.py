"""Speichert das Suchfenster des Minuten-Wächters."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a3b4c5d6e7f8"
down_revision = "f2a3b4c5d6e7"
branch_labels = None
depends_on = None

TABLE = "ext_nexus_soc_scans"


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "watch_window_min" not in columns:
        op.add_column(TABLE, sa.Column("watch_window_min", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("watch_window_min")
