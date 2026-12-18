"""Meldungsinhalt für offene Tageszustellungen speichern."""

import sqlalchemy as sa
from alembic import op

revision = "35c68fe92a17"
down_revision = "0f39acb6d521"
branch_labels = None
depends_on = None

_TABLE = "daily_notification_markers"


def upgrade() -> None:
    if not op.get_context().as_sql:
        columns = sa.inspect(op.get_bind()).get_columns(_TABLE)
        if any(column["name"] == "pending_message" for column in columns):
            return
    op.add_column(_TABLE, sa.Column("pending_message", sa.JSON(none_as_null=True)))


def downgrade() -> None:
    op.drop_column(_TABLE, "pending_message")
