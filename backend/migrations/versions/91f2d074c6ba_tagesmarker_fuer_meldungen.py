"""Tagesmarker für Benachrichtigungen speichern."""

import sqlalchemy as sa
from alembic import op

revision = "91f2d074c6ba"
down_revision = "4de8a27cd639"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not op.get_context().as_sql:
        connection = op.get_bind()
        inspector = sa.inspect(connection)
        if inspector.has_table("daily_notification_markers"):
            columns = {
                column["name"]: (column["type"].compile(dialect=connection.dialect), column["nullable"])
                for column in inspector.get_columns("daily_notification_markers")
            }
            primary_key = inspector.get_pk_constraint("daily_notification_markers")["constrained_columns"]
            if (
                columns != {"source_ext_id": ("VARCHAR(64)", False), "day": ("DATE", False), "key": ("TEXT", False)}
                or primary_key != ["source_ext_id", "day", "key"]
            ):
                raise RuntimeError("Die Tabelle daily_notification_markers hat einen unerwarteten Aufbau.")
            return
    op.create_table(
        "daily_notification_markers",
        sa.Column("source_ext_id", sa.String(64), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("daily_notification_markers")
