"""Merkt manuell wieder geöffnete Funde unter einem Ordnerausschluss."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "24a91c739e62"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None

TABLE = "ext_nexus_soc_findings"


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "reopened_while_excluded" not in columns:
        op.add_column(TABLE, sa.Column("reopened_while_excluded", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("reopened_while_excluded")
