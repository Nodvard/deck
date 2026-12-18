"""Offene Zustellungen von Tagesmeldungen speichern."""

import sqlalchemy as sa
from alembic import op

revision = "0f39acb6d521"
down_revision = "91f2d074c6ba"
branch_labels = None
depends_on = None

_TABLE = "daily_notification_markers"


def upgrade() -> None:
    columns = set()
    if not op.get_context().as_sql:
        columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if "pending_notification_id" not in columns:
        op.add_column(_TABLE, sa.Column("pending_notification_id", sa.String(36)))
    if "completed_deliveries" not in columns:
        op.add_column(_TABLE, sa.Column("completed_deliveries", sa.JSON(none_as_null=True)))


def downgrade() -> None:
    op.drop_column(_TABLE, "completed_deliveries")
    op.drop_column(_TABLE, "pending_notification_id")
