"""Erhält Pfadbytes, die im Anzeigenamen verloren gehen."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f3c7b8d029a1"
down_revision = "c5d6e7f8a9b0"
branch_labels = None
depends_on = None

TABLE = "ext_nexus_soc_findings"


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "path_bytes" not in columns:
        op.add_column(TABLE, sa.Column("path_bytes", sa.LargeBinary(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("path_bytes")
