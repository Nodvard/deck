"""Ergänzt fehlende Revisionszähler für die Fundliste."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "8e2c6a9d104b"
down_revision = "f3c7b8d029a1"
branch_labels = None
depends_on = None

TABLE = "ext_shield_finding_revisions"
SCHEMA_ERROR = f"Tabelle {TABLE} hat ein unerwartetes Schema."

# SQLite führt CHECK-Bedingungen nur im gespeicherten CREATE TABLE auf.
SQLITE_SCHEMA_OK = f"""
    EXISTS (
        SELECT 1 FROM main.sqlite_master
        WHERE type = 'table' AND name = '{TABLE}' AND instr(upper(sql), 'CHECK') = 0
    )
    AND NOT EXISTS (SELECT 1 FROM pragma_foreign_key_list('{TABLE}'))
    AND NOT EXISTS (SELECT 1 FROM pragma_index_list('{TABLE}') WHERE "unique" AND origin <> 'pk')
    AND (
        SELECT count(*) = 3 AND min(
            "notnull" = 1 AND hidden = 0 AND (name, upper(type), pk) IN (
                VALUES ('host_key', 'VARCHAR(64)', 1), ('revision', 'INTEGER', 0), ('active_revision', 'INTEGER', 0)
            )
        )
        FROM pragma_table_xinfo('{TABLE}')
    )
"""


def upgrade() -> None:
    columns = (
        sa.Column("host_key", sa.String(64), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("active_revision", sa.Integer(), nullable=False),
    )
    context = op.get_context()
    if context.as_sql:
        table = sa.Table(TABLE, sa.MetaData(), *columns)
        op.execute(sa.schema.CreateTable(table, if_not_exists=True))
        if context.dialect.name == "sqlite":
            # Auch wenn der SQL-Client nach Fehlern fortfährt, darf er die Revision nicht setzen.
            op.execute(f"""
                CREATE TEMP TRIGGER IF NOT EXISTS check_shield_{revision}
                BEFORE UPDATE OF version_num ON main.alembic_version
                WHEN NEW.version_num = '{revision}' AND NOT ({SQLITE_SCHEMA_OK})
                BEGIN
                    SELECT RAISE(ABORT, '{SCHEMA_ERROR}');
                END
            """)
        return

    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if not inspector.has_table(TABLE):
        op.create_table(TABLE, *columns)
        return

    if context.dialect.name == "sqlite":
        if not connection.scalar(sa.select(sa.literal_column(SQLITE_SCHEMA_OK))):
            raise RuntimeError(SCHEMA_ERROR)
        return

    expected = {col.name: (col.type.compile(dialect=connection.dialect), col.nullable) for col in columns}
    actual = {
        col["name"]: (col["type"].compile(dialect=connection.dialect), col["nullable"])
        for col in inspector.get_columns(TABLE)
    }
    if (
        actual != expected
        or inspector.get_pk_constraint(TABLE)["constrained_columns"] != ["host_key"]
        or inspector.get_check_constraints(TABLE)
        or inspector.get_unique_constraints(TABLE)
        or inspector.get_foreign_keys(TABLE)
    ):
        raise RuntimeError(SCHEMA_ERROR)


def downgrade() -> None:
    # Die Tabelle gehört zur Vorgängermigration c5d6e7f8a9b0.
    pass
