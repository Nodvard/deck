"""Speichert die Ursache eines Update-Fehlers unabhängig von der Serverausgabe."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "62dae7015fb8"
down_revision = "8e2c6a9d104b"
branch_labels = None
depends_on = None

TABLE = "ext_nexus_soc_update_runs"


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "error_kind" not in columns:
        op.add_column(TABLE, sa.Column("error_kind", sa.String(16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("error_kind")
