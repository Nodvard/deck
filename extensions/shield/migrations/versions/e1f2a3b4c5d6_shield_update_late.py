"""Merkt sich, bis wann ein Einspiel-Lauf nach der Wartezeit noch nachgefragt wird."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e1f2a3b4c5d6"
down_revision = "d0e1f2a3b4c5"
branch_labels = None
depends_on = None

TABLE = "ext_nexus_soc_update_runs"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("late_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("late_until")
