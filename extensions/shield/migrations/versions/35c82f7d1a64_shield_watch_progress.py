"""Speichert Abschluss und bestätigten Dateistapel des Wächters."""

import sqlalchemy as sa
from alembic import op

revision = "35c82f7d1a64"
down_revision = "62dae7015fb8"
branch_labels = None
depends_on = None

TABLE = "ext_nexus_soc_scans"


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "watch_complete" not in columns:
        op.add_column(TABLE, sa.Column("watch_complete", sa.Boolean()))
    if "watch_batch" not in columns:
        op.add_column(TABLE, sa.Column("watch_batch", sa.String(16)))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("watch_batch")
        batch.drop_column("watch_complete")
