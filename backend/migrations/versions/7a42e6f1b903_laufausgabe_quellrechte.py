"""Quellrechte für Lauftexte von Dateiübertragungen speichern."""

import sqlalchemy as sa
from alembic import op

revision = "7a42e6f1b903"
down_revision = "c8e42a91d6b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("job_runs")}
    if "output_permissions" not in columns:
        op.add_column("job_runs", sa.Column("output_permissions", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("job_runs", "output_permissions")
