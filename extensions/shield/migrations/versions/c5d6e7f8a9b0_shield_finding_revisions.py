"""Legt die Revisionszähler für die Fundliste an."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None

TABLE = "ext_shield_finding_revisions"


def upgrade() -> None:
    columns = (
        sa.Column("host_key", sa.String(64), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("active_revision", sa.Integer(), nullable=False),
    )
    if not op.get_context().as_sql:
        connection = op.get_bind()
        inspector = sa.inspect(connection)
        if inspector.has_table(TABLE):
            expected = {col.name: (col.type.compile(dialect=connection.dialect), col.nullable) for col in columns}
            actual = {
                col["name"]: (col["type"].compile(dialect=connection.dialect), col["nullable"])
                for col in inspector.get_columns(TABLE)
            }
            if actual != expected or inspector.get_pk_constraint(TABLE)["constrained_columns"] != ["host_key"]:
                raise RuntimeError(f"Tabelle {TABLE} hat ein unerwartetes Schema.")
            return
    op.create_table(TABLE, *columns)


def downgrade() -> None:
    op.drop_table(TABLE)
