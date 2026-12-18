"""`nodvard_deck.migrate` -- ersetzt seit der inventory-Extension das rohe
`alembic -c backend/alembic.ini upgrade head` (Einzahl) in `deploy/entrypoint.sh`
UND im README-Dev-Setup durch `python -m nodvard_deck.migrate` ("upgrade heads",
Mehrzahl -- docs/02-EXTENSION-API.md §7: "eigener Alembic-Branch" pro Extension).
Seit der documents-Extension (zweite mit eigenen Tabellen) drei unabhaengige
Koepfe statt zwei -- die Kopf-ANZAHL selbst ist deshalb nicht mehr das
interessante Signal (waechst mit jeder weiteren Extension mit eigenem Schema),
die einzelnen erwarteten Revisionen sind es.

Bewusst gegen eine ECHTE Datei-DB (nicht die schnelle In-Memory-Fixture aus
conftest.py) -- Alembic selbst braucht eine echte, dateibasierte SQLite-Verbindung
fuer einen realistischen End-zu-Ende-Beweis (dieselbe Haltung wie
`test_vault_use_audit_survives_caller_session_rollback`)."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from nodvard_deck import config


@pytest.fixture(autouse=True)
def _keep_logging_setup():
    """`migrations/env.py` laedt die Logging-Einstellung der `alembic.ini` und schaltet dabei alle
    schon vorhandenen Logger ab. Das darf nicht in Tests durchsickern, die danach Logmeldungen
    pruefen (`caplog`). Vorlage: `test_audit_names_migration.py`."""
    loggers = [logging.getLogger(), *(lg for lg in logging.root.manager.loggerDict.values() if isinstance(lg, logging.Logger))]
    saved = [(lg, lg.disabled, lg.level, lg.propagate, list(lg.handlers)) for lg in loggers]
    yield
    for lg, disabled, level, propagate, handlers in saved:
        lg.disabled, lg.propagate = disabled, propagate
        lg.setLevel(level)
        lg.handlers[:] = handlers


def test_upgrade_heads_migrates_core_and_inventory_branches_together(tmp_path: Path, monkeypatch):
    from nodvard_deck.migrate import known_revisions, upgrade_heads

    settings = config.Settings(
        env="dev",
        data_dir=tmp_path,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        master_key_path=tmp_path / "master.key",
        vault_keyring_path=tmp_path / "vault_keyring.json",
        jwt_secret_path=tmp_path / "jwt_secret.key",
        extensions_dir=tmp_path / "extensions",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    # Echter chdir in den Repo-Root -- deckt genau die Klasse Bug ab, die live beim
    # ersten Docker-Deploy auftrat: `upgrade_heads()` haengt an `Path.cwd()`, nicht an
    # `Path(__file__)` (das im Container nach site-packages zeigt, siehe migrate.py).
    monkeypatch.chdir(Path(__file__).resolve().parents[2])  # backend/tests -> backend -> repo root

    locations = upgrade_heads()
    location_names = {str(loc).replace("\\", "/") for loc in locations}
    assert any(name.endswith("extensions/inventory/migrations/versions") for name in location_names)
    assert any(name.endswith("extensions/documents/migrations/versions") for name in location_names)
    assert any(name.endswith("extensions/shield/migrations/versions") for name in location_names)

    db = sqlite3.connect(str(tmp_path / "test.db"))
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        # Kern-Tabelle UND alle inventory- UND documents-Tabellen in EINEM Lauf.
        assert "users" in tables
        assert "roles" in tables
        # Wiederherstellungs-Codes (Kern-Branch): Tabelle mit Hash-Spalte und Benutzt-Zeitpunkt,
        # Fremdschluessel auf users mit ON DELETE CASCADE.
        assert "recovery_codes" in tables
        recovery_cols = {r[1] for r in db.execute("PRAGMA table_info(recovery_codes)").fetchall()}
        assert {"id", "user_id", "code_hash", "used_at", "created_at"} <= recovery_cols
        (fk,) = db.execute("PRAGMA foreign_key_list(recovery_codes)").fetchall()
        assert (fk[2], fk[3], fk[6]) == ("users", "user_id", "CASCADE")
        assert {
            "ext_inventory_categories", "ext_inventory_locations",
            "ext_inventory_items", "ext_inventory_item_images",
            "ext_inventory_projects", "ext_inventory_racks",
        } <= tables
        assert {
            "ext_documents_tags", "ext_documents_documents", "ext_documents_document_tags", "ext_documents_item_links",
            "ext_documents_inbox_files",
        } <= tables
        # Vorfalls-Historie: Nodvard Shield hat jetzt ebenfalls einen eigenen Branch (Label bleibt `nexus-soc`, Tabellen `ext_nexus_soc_*`).
        assert "ext_nexus_soc_incidents" in tables
        # Virenschutz: zweite Shield-Revision auf demselben Branch.
        assert {"ext_nexus_soc_scans", "ext_nexus_soc_findings", "ext_nexus_soc_audits"} <= tables
        scan_cols = {r[1] for r in db.execute("PRAGMA table_info(ext_nexus_soc_scans)").fetchall()}
        assert {"watch_window_min", "start_failed", "watch_complete", "watch_batch"} <= scan_cols
        assert {"ext_nexus_soc_update_runs", "ext_nexus_soc_baselines", "ext_nexus_soc_events"} <= tables
        cols = {r[1] for r in db.execute("PRAGMA table_info(ext_nexus_soc_update_runs)").fetchall()}
        assert {"remote_id", "action_id", "action_result", "error_kind"} <= cols
        # Vorfaelle des Sammelfensters ueberleben einen Neustart (b8c9d0e1f2a3).
        assert "ext_nexus_soc_incident_queue" in tables
        queue_cols = {r[1] for r in db.execute("PRAGMA table_info(ext_nexus_soc_incident_queue)").fetchall()}
        assert {"id", "host_id", "host_name", "target", "message", "details", "status", "created_at", "processed_at",
                "attempts", "action_id", "ai_summary", "proposal_started"} <= queue_cols
        assert "ext_shield_weekly_reports" in tables
        assert "ext_shield_finding_revisions" in tables
        finding_cols = {r[1] for r in db.execute("PRAGMA table_info(ext_nexus_soc_findings)")}
        assert {"reopened_while_excluded", "path_bytes"} <= finding_cols

        heads = {r[0] for r in db.execute("SELECT version_num FROM alembic_version").fetchall()}
        revisions, expected_heads = known_revisions()
        assert heads == expected_heads
        assert {"c7d8e9f0a1b2", "a7b8c9d0e1f4", "35c82f7d1a64"} <= heads
        assert "62dae7015fb8" in revisions - heads
        assert "8f1b3d5a7c92" not in heads
    finally:
        db.close()


@pytest.mark.parametrize(
    "previous", ["f2a3b4c5d6e7", "a3b4c5d6e7f8", "24a91c739e62", "b4c5d6e7f8a9"],
    ids=["aktionen", "wächter", "funde", "main"],
)
def test_shield_revision_counters_upgrade_and_downgrade_preserve_findings(tmp_path, monkeypatch, previous):
    from alembic import command
    from nodvard_deck.migrate import alembic_config

    db_path = tmp_path / "legacy-findings.db"
    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{db_path}",
        master_key_path=tmp_path / "master.key", vault_keyring_path=tmp_path / "keyring.json",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    cfg, _ = alembic_config(settings.database_url, repo_root=Path(__file__).resolve().parents[2])
    revision = "c5d6e7f8a9b0"
    command.upgrade(cfg, previous)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO ext_nexus_soc_findings (id, host_id, host_name, path, signature, status, detected_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("old", "pi", "Pi", "/tmp/test", "Test.Signature", "detected", "2026-11-01 12:00:00"),
        )
        if previous in {"24a91c739e62", "b4c5d6e7f8a9"}:
            db.execute("UPDATE ext_nexus_soc_findings SET reopened_while_excluded = 1 WHERE id = 'old'")
        before = db.execute("SELECT * FROM ext_nexus_soc_findings").fetchall()
        if previous in {"a3b4c5d6e7f8", "24a91c739e62", "b4c5d6e7f8a9"}:
            db.execute(
                "INSERT INTO ext_nexus_soc_scans "
                "(id, host_id, host_name, kind, paths, trigger, status, infected, started_at, watch_window_min) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("watch", "pi", "Pi", "watch", '["/tmp"]', "schedule", "clean", 0, "2026-11-01 12:00:00", 20),
            )
        if previous == "b4c5d6e7f8a9":
            db.execute("UPDATE ext_nexus_soc_scans SET start_failed = 1 WHERE id = 'watch'")
        scans = db.execute("SELECT * FROM ext_nexus_soc_scans").fetchall()
    command.upgrade(cfg, revision)
    with closing(sqlite3.connect(db_path)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(ext_shield_finding_revisions)")}
        assert columns == {"host_key", "revision", "active_revision"}
        expected = before if previous in {"24a91c739e62", "b4c5d6e7f8a9"} else [(*row, 0) for row in before]
        assert db.execute("SELECT * FROM ext_nexus_soc_findings").fetchall() == expected
        expected_scans = scans if previous == "b4c5d6e7f8a9" else [(*row, 0) for row in scans]
        assert db.execute("SELECT * FROM ext_nexus_soc_scans").fetchall() == expected_scans
    command.downgrade(cfg, previous)
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("PRAGMA table_info(ext_shield_finding_revisions)").fetchall() == []
        assert db.execute("SELECT * FROM ext_nexus_soc_findings").fetchall() == before
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(previous,)]
        assert db.execute("SELECT * FROM ext_nexus_soc_scans").fetchall() == scans
        columns = {row[1] for row in db.execute("PRAGMA table_info(ext_nexus_soc_update_runs)")}
        assert {"action_id", "action_result"} <= columns


@pytest.mark.parametrize("valid_schema", [True, False], ids=["passend", "abweichend"])
def test_shield_revision_counters_resume_after_interrupted_upgrade(tmp_path, monkeypatch, valid_schema):
    from alembic import command
    from alembic.operations import Operations
    from nodvard_deck.migrate import alembic_config

    db_path = tmp_path / "interrupted-findings.db"
    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{db_path}",
        master_key_path=tmp_path / "master.key", vault_keyring_path=tmp_path / "keyring.json",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    cfg, _ = alembic_config(settings.database_url, repo_root=Path(__file__).resolve().parents[2])
    previous, revision = "b4c5d6e7f8a9", "c5d6e7f8a9b0"
    table = "ext_shield_finding_revisions"
    command.upgrade(cfg, previous)
    create_table = Operations.create_table

    def interrupt_after_create(operations, name, *columns, **kwargs):
        create_table(operations, name, *columns, **kwargs)
        if name == table:
            # Stellt die Unterbrechung wie bei einem alten Deck ohne atomare Migration nach (wie der legacy-Modus in test_migrate_interrupted).
            operations.get_bind().exec_driver_sql("COMMIT")
            raise RuntimeError("Unterbrechung nach CREATE TABLE")

    with monkeypatch.context() as patch:
        patch.setattr(Operations, "create_table", interrupt_after_create)
        with pytest.raises(RuntimeError, match="Unterbrechung nach CREATE TABLE"):
            command.upgrade(cfg, revision)

    with closing(sqlite3.connect(db_path)) as db, db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(previous,)]
        db.execute("INSERT INTO ext_shield_finding_revisions VALUES ('pi', 3, 2)")
        if not valid_schema:
            db.execute("ALTER TABLE ext_shield_finding_revisions RENAME COLUMN active_revision TO other_revision")

    if valid_schema:
        command.upgrade(cfg, revision)
    else:
        with pytest.raises(RuntimeError, match=table):
            command.upgrade(cfg, revision)

    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(revision if valid_schema else previous,)]
        assert db.execute("SELECT * FROM ext_shield_finding_revisions").fetchall() == [("pi", 3, 2)]


def test_upgrade_heads_is_idempotent(tmp_path: Path, monkeypatch):
    """Ein zweiter Lauf gegen dieselbe DB darf nicht scheitern -- exakt das, was
    `entrypoint.sh` bei jedem Container-Neustart tatsaechlich tut."""
    from nodvard_deck.migrate import upgrade_heads

    settings = config.Settings(
        env="dev",
        data_dir=tmp_path,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        master_key_path=tmp_path / "master.key",
        vault_keyring_path=tmp_path / "vault_keyring.json",
        jwt_secret_path=tmp_path / "jwt_secret.key",
        extensions_dir=tmp_path / "extensions",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    monkeypatch.chdir(Path(__file__).resolve().parents[2])

    upgrade_heads()
    upgrade_heads()  # darf nicht werfen


def test_upgrade_heads_backfills_shield_guest_runs(tmp_path: Path, monkeypatch):
    from nodvard_deck.ext.tables import TABLE_OWNERS_KEY
    from nodvard_deck.migrate import upgrade_heads

    db_path = tmp_path / "test.db"
    settings = config.Settings(env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setattr(config, "_settings", settings)
    monkeypatch.chdir(Path(__file__).resolve().parents[2])

    upgrade_heads()
    db = sqlite3.connect(db_path)
    try:
        with db:
            assert db.execute("SELECT count(*) FROM ext_shield_guest_runs").fetchone() == (0,)
            db.execute("DELETE FROM settings WHERE key = ?", (TABLE_OWNERS_KEY,))

        upgrade_heads()

        assert db.execute(
            "SELECT json_extract(value, '$.value.ext_shield_guest_runs') FROM settings WHERE key = ?",
            (TABLE_OWNERS_KEY,),
        ).fetchone() == ("ext_shield_",)
    finally:
        db.close()


class ArchiveExtension:
    async def setup(self, ctx):
        pass

    async def on_start(self, ctx):
        pass

    async def on_stop(self, ctx):
        pass


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("fts5", [None, "internal", "contentless", "columnsize", "columnsize_reenabled"])
def test_scan_accepts_tables_created_by_nested_extension(tmp_path, monkeypatch, legacy, fts5):
    from fastapi import FastAPI
    from nodvard_deck.db.session import reset_engine_cache, set_engine_for_testing
    from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
    from nodvard_deck.migrate import upgrade_heads
    from nodvard_deck.services.extensions import discover_and_sync, enable_extension
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    repo_backend = Path(__file__).resolve().parents[1]
    shutil.copytree(repo_backend / "migrations", tmp_path / "backend" / "migrations")
    shutil.copyfile(repo_backend / "alembic.ini", tmp_path / "backend" / "alembic.ini")
    monkeypatch.chdir(tmp_path)
    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        extensions_dir=tmp_path / "extensions", ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)

    def install(ext_id, revision, ddl):
        ext = settings.extensions_dir / ext_id
        versions = ext / "migrations" / "versions"
        versions.mkdir(parents=True)
        (ext / "extension.toml").write_text(
            f'[extension]\nid = "{ext_id}"\nname = "{ext_id}"\nversion = "1"\napi_version = "0.1"\n'
            f'entrypoint = "{__name__}:ArchiveExtension"\n',
            encoding="utf-8",
        )
        (versions / "0001_tables.py").write_text(
            f'from alembic import op\nimport sqlalchemy as sa\n'
            f'revision = "{revision}"\ndown_revision = None\nbranch_labels = ("{ext_id}",)\n'
            f'def upgrade():\n{ddl}\n',
            encoding="utf-8",
        )

    regular = {"contentless": "content", "columnsize": "docsize"}.get(fts5)
    regular_table = f"ext_sample_archive_batches_{regular}"

    async def scan(*, unresolved=False):
        reset_extension_runtime()
        engine = create_async_engine(settings.database_url)
        set_engine_for_testing(engine)
        try:
            app = FastAPI()
            runtime = get_extension_runtime()
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                found = await discover_and_sync(session, settings)
                await session.commit()
                for ext_id in found:
                    await enable_extension(app, session, settings, ext_id)
            assert set(runtime.loaded) == set(found)
            sample = runtime.loaded["sample"].ctx.db
            if "sample-archive" in found:
                archive = runtime.loaded["sample-archive"].ctx.db
                query = text(
                    "SELECT count(*) FROM ext_sample_archive_batches WHERE ext_sample_archive_batches MATCH 'Archiv'"
                    if fts5 else "SELECT count(*) FROM ext_sample_archive_batches"
                )
                async with archive.session() as db:
                    assert await db.scalar(query) == (1 if fts5 else 0)
                    if fts5 and unresolved:
                        await db.execute(text("INSERT INTO ext_sample_archive_batches VALUES ('Nachtrag')"))
                        assert await db.scalar(text(
                            "SELECT count(*) FROM ext_sample_archive_batches WHERE ext_sample_archive_batches MATCH 'Nachtrag'"
                        )) == 1
                with pytest.raises(DBAPIError, match="not authorized|prohibited"):
                    async with sample.session() as db:
                        await db.scalar(query)
                if unresolved:
                    query = text("SELECT count(*) FROM ext_sample_archive_untracked")
                    for handle in (sample, archive):
                        with pytest.raises(DBAPIError, match="not authorized|prohibited"):
                            async with handle.session() as db:
                                await db.scalar(query)
            if regular:
                assert runtime.table_owners[regular_table] == "ext_sample_"
                query = text(f"SELECT count(*) FROM {regular_table}")
                async with sample.session() as db:
                    assert await db.scalar(query) == 0
                if "sample-archive" in found:
                    with pytest.raises(DBAPIError, match="not authorized|prohibited"):
                        async with archive.session() as db:
                            await db.scalar(query)
            return set(found)
        finally:
            reset_extension_runtime()
            reset_engine_cache()
            await engine.dispose()

    ddl = '    op.create_table("ext_sample_items", sa.Column("id", sa.Integer))'
    if regular:
        ddl += f'\n    op.create_table("{regular_table}", sa.Column("id", sa.Integer))'
    install("sample", "aaaa11112222", ddl)
    upgrade_heads()
    assert asyncio.run(scan()) == {"sample"}

    if fts5:
        with sqlite3.connect(":memory:") as db:
            if not db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
                pytest.skip("SQLite ohne FTS5")
        options = {
            "contentless": ", content = ''",
            "columnsize": ", columnsize = 0",
            "columnsize_reenabled": ", columnsize = 0, columnsize = 1",
        }.get(fts5, "")
        create = f'create virtual table "ext_sample_archive_batches" using fts5(body{options})'
        ddl = (
            f"    op.execute({create!r})\n"
            '    op.execute("INSERT INTO ext_sample_archive_batches VALUES (\'Altes Archiv\')")'
        )
    else:
        ddl = '    op.create_table("ext_sample_archive_batches", sa.Column("id", sa.Integer, primary_key=True))'
    install("sample-archive", "bbbb33334444", ddl)
    upgrade_heads()
    expected = {"sample", "sample-archive"}
    assert asyncio.run(scan()) == expected
    if legacy:
        with sqlite3.connect(tmp_path / "test.db") as db:
            db.execute("DELETE FROM settings WHERE key = 'extension.migrated_table_owners'")
            db.execute("CREATE TABLE ext_sample_archive_untracked (id INTEGER PRIMARY KEY)")
    upgrade_heads()
    assert asyncio.run(scan(unresolved=legacy)) == expected


@pytest.mark.parametrize("future_revision", [False, True])
def test_boot_with_retired_proxmox_revision(tmp_path, monkeypatch, future_revision):
    from alembic import command
    from nodvard_deck import boot, migrate
    from nodvard_deck.core import bootstate
    from nodvard_deck.core.backup import premigrate

    path = tmp_path / "test.db"
    url = f"sqlite+aiosqlite:///{path}"
    settings = config.Settings(data_dir=tmp_path, database_url=url, skip_pre_migrate_backup=sys.platform == "win32")
    monkeypatch.setattr(config, "_settings", settings)
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    cfg, _ = migrate.alembic_config(url)
    command.upgrade(cfg, "7a42e6f1b903")
    command.upgrade(cfg, "inventory@head")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO alembic_version VALUES ('8f1b3d5a7c92')")
        if future_revision:
            db.execute("INSERT INTO alembic_version VALUES ('ffffffffffff')")
    before = premigrate.read_live(path).heads
    bootstate.update_state(tmp_path, started_ok=True)

    result = boot.main()

    if future_revision:
        assert result == boot.EXIT_FAILED
        assert bootstate.read_state(tmp_path)["failure"]["kind"] == "newer_data"
        assert premigrate.read_live(path).heads == before
    else:
        assert result == boot.EXIT_OK
        assert set(premigrate.read_live(path).heads) == migrate.known_revisions()[1]
        if not settings.skip_pre_migrate_backup:
            (backup,) = premigrate.copies_dir(tmp_path).glob("*.db")
            assert premigrate.read_heads(backup) == before
        assert boot.main() == boot.EXIT_OK


def test_upgrade_preserves_guest_approval_before_a_hostname_case_change(tmp_path, monkeypatch):
    import sqlalchemy as sa
    from alembic import command
    from nodvard_deck.migrate import alembic_config, upgrade_heads
    from nodvard_deck.models import ExtensionRecord, Host

    path = tmp_path / "test.db"
    unavailable_data_dir = tmp_path / "unavailable"
    unavailable_data_dir.touch()
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", str(unavailable_data_dir))
    monkeypatch.setattr(config, "_settings", config.Settings(data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{path}"))
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    cfg, _ = alembic_config(f"sqlite+aiosqlite:///{path}")
    command.upgrade(cfg, "7a42e6f1b903")
    old_url = "https://Pve.Example.Test:8006/Proxy/"
    legacy = sha256(old_url.rstrip("/").encode()).hexdigest()
    canonical = sha256(b"https://pve.example.test:8006/Proxy").hexdigest()
    other_endpoint = sha256(b"https://Pve.Example.Test:8006/Other").hexdigest()
    engine = sa.create_engine(f"sqlite:///{path}")
    hosts = Host.__table__
    connections = {"connections": [
        {"name": "invalid", "base_url": "https://[broken", "token_id": "test"},
        {"name": "pve", "base_url": old_url, "token_id": "test"},
    ]}
    try:
        with engine.begin() as db:
            db.execute(ExtensionRecord.__table__.insert().values(
                id="proxmox", version="1", api_version="1", state="enabled", settings=connections,
            ))
            for name, saved in (("matching", legacy), ("other", other_endpoint)):
                db.execute(hosts.insert().values(
                    id=name, name=name, display_name=name, address="192.0.2.10", kind="vm", provider_ext_id="proxmox",
                    provider_ref=f"pve/qemu/node/{name}", metadata={
                        "connection": "pve", "reachability_endpoint": saved, "reachability_address": "192.0.2.10",
                        "manual_reachability_address": "192.0.2.10",
                    },
                ))
        upgrade_heads()
        upgrade_heads()
        with engine.connect() as db:
            metadata = dict(db.execute(sa.select(hosts.c.id, hosts.c.metadata)).tuples().all())
        assert metadata["matching"]["reachability_endpoint"] == legacy
        assert metadata["matching"].get("reachability_endpoint_canonical") == canonical
        assert "reachability_endpoint_canonical" not in metadata["other"]
    finally:
        engine.dispose()


def test_upgrade_heads_resumes_after_daily_notification_table_creation(tmp_path: Path, monkeypatch):
    from alembic import command
    from alembic.operations import Operations
    from nodvard_deck.migrate import alembic_config, known_revisions, upgrade_heads

    database = tmp_path / "test.db"
    settings = config.Settings(env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{database}")
    monkeypatch.setattr(config, "_settings", settings)
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    cfg, _ = alembic_config(settings.database_url)
    previous_revision = "4de8a27cd639"
    command.upgrade(cfg, previous_revision)
    create_table = Operations.create_table

    def interrupt_after_create(self, table_name, *args, **kwargs):
        table = create_table(self, table_name, *args, **kwargs)
        if table_name == "daily_notification_markers":
            # Stellt die Unterbrechung wie bei einem alten Deck ohne atomare Migration nach (wie der legacy-Modus in test_migrate_interrupted).
            self.get_bind().exec_driver_sql("COMMIT")
            raise RuntimeError("Migration unterbrochen")
        return table

    with monkeypatch.context() as patch:
        patch.setattr(Operations, "create_table", interrupt_after_create)
        with pytest.raises(RuntimeError, match="Migration unterbrochen"):
            command.upgrade(cfg, "91f2d074c6ba")

    with sqlite3.connect(database) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(previous_revision,)]
        db.execute("INSERT INTO daily_notification_markers VALUES ('npm', '2026-12-10', '13')")

    upgrade_heads()
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT source_ext_id, day, key, pending_notification_id, completed_deliveries, pending_message "
            "FROM daily_notification_markers"
        ).fetchall() == [
            ("npm", "2026-12-10", "13", None, None, None),
        ]
        assert {row[0] for row in db.execute("SELECT version_num FROM alembic_version")} == known_revisions()[1]


def _repo_with_extensions(root: Path, folders: dict[str, str]) -> Path:
    """Ein kleiner Repo-Baum: `extensions/<ordner>/migrations/versions/0001_x.py` mit je einer Revision."""
    (root / "backend" / "migrations" / "versions").mkdir(parents=True)
    for folder, revision in folders.items():
        versions = root / "extensions" / folder / "migrations" / "versions"
        versions.mkdir(parents=True)
        (versions / "0001_x.py").write_text(
            f'revision = "{revision}"\ndown_revision = None\nbranch_labels = ("{folder}",)\n', encoding="utf-8"
        )
    return root


def test_same_revision_in_two_extension_folders_gives_a_clear_message(tmp_path: Path):
    """Liegt nach einer Umbenennung der alte Ordner noch neben dem neuen, stehen dieselben Migrationen
    zweimal da. Statt der unverstaendlichen Alembic-Meldung nennt der Start beide Ordner und sagt, was zu tun ist."""
    from nodvard_deck import migrate

    root = _repo_with_extensions(tmp_path, {"old-ext": "aaaa11112222", "renamed-ext": "aaaa11112222", "other": "bbbb3333"})

    with pytest.raises(migrate.DuplicateRevisions) as raised:
        migrate.known_revisions(root)
    message = str(raised.value)
    assert "„old-ext“ und „renamed-ext“" in message and "alten Ordner" in message
    assert str(tmp_path) not in message, "die Meldung kommt auf die Notseite: ohne Pfade"
    with pytest.raises(migrate.DuplicateRevisions):
        migrate.alembic_config("sqlite:///x.db", repo_root=root)


def test_distinct_revisions_in_extension_folders_are_fine(tmp_path: Path):
    from nodvard_deck import migrate

    root = _repo_with_extensions(tmp_path, {"old-ext": "aaaa11112222", "other": "bbbb3333"})
    _cfg, locations = migrate.alembic_config(repo_root=root)
    assert [p.parent.parent.name for p in locations[1:]] == ["old-ext", "other"]
