"""Migration für fehlgeschlagene Scanstarts."""

from pathlib import Path
from runpy import run_path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

MIGRATION = (
    Path(__file__).resolve().parents[2] / "extensions" / "shield" / "migrations" / "versions"
    / "b4c5d6e7f8a9_shield_scan_start.py"
)


def test_watch_progress_migration_keeps_legacy_rows():
    migration = run_path(str(MIGRATION.with_name("35c82f7d1a64_shield_watch_progress.py")))
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE ext_nexus_soc_scans (id TEXT PRIMARY KEY, error TEXT)"))
            conn.execute(text("INSERT INTO ext_nexus_soc_scans VALUES ('old', 'Lesefehler')"))
            with Operations.context(MigrationContext.configure(conn)):
                migration["upgrade"]()
                assert conn.execute(text("SELECT error, watch_complete, watch_batch FROM ext_nexus_soc_scans")).one() == (
                    "Lesefehler", None, None,
                )
                migration["downgrade"]()
            assert {column["name"] for column in inspect(conn).get_columns("ext_nexus_soc_scans")} == {"id", "error"}
            assert conn.scalar(text("SELECT error FROM ext_nexus_soc_scans WHERE id = 'old'")) == "Lesefehler"
    finally:
        engine.dispose()


def test_scan_start_migration_keeps_existing_errors():
    migration = run_path(str(MIGRATION))
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE ext_nexus_soc_scans (id TEXT PRIMARY KEY, error TEXT)"))
            conn.execute(text("INSERT INTO ext_nexus_soc_scans VALUES ('old', 'Der Server antwortet nicht.')"))
            with Operations.context(MigrationContext.configure(conn)):
                migration["upgrade"]()
                assert conn.execute(text("SELECT error, start_failed FROM ext_nexus_soc_scans")).one() == (
                    "Der Server antwortet nicht.", 0,
                )
                conn.execute(text("INSERT INTO ext_nexus_soc_scans (id) VALUES ('new')"))
                assert conn.scalar(text("SELECT start_failed FROM ext_nexus_soc_scans WHERE id = 'new'")) == 0
                migration["downgrade"]()
            assert {column["name"] for column in inspect(conn).get_columns("ext_nexus_soc_scans")} == {"id", "error"}
            assert conn.scalar(text("SELECT error FROM ext_nexus_soc_scans WHERE id = 'old'")) == "Der Server antwortet nicht."
    finally:
        engine.dispose()
