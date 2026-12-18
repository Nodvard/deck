"""Upgrades ergänzen fehlende Fundzähler ohne Datenverlust."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
from contextlib import closing
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic import command
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_deck import config
from nodvard_deck.migrate import alembic_config
from nodvard_sdk import Host
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = "f3c7b8d029a1"
REVISION = "8e2c6a9d104b"
ERROR_KIND_REVISION = "62dae7015fb8"
WATCH_PROGRESS_REVISION = "35c82f7d1a64"
TABLE = "ext_shield_finding_revisions"


@pytest.fixture(autouse=True)
def _keep_logging_setup():
    loggers = [logging.getLogger(), *(lg for lg in logging.root.manager.loggerDict.values() if isinstance(lg, logging.Logger))]
    saved = [(lg, lg.disabled, lg.level, lg.propagate, list(lg.handlers)) for lg in loggers]
    yield
    for lg, disabled, level, propagate, handlers in saved:
        lg.disabled, lg.propagate = disabled, propagate
        lg.setLevel(level)
        lg.handlers[:] = handlers


@pytest.fixture
def shield(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "extensions" / "shield" / "src"))
    from nodvard_deck_ext_shield import defender, defender_api

    yield SimpleNamespace(defender=defender, defender_api=defender_api)
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.fixture
def database(tmp_path, monkeypatch):
    db_path = tmp_path / "findings.db"
    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{db_path}",
        master_key_path=tmp_path / "master.key", vault_keyring_path=tmp_path / "keyring.json",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    cfg, _ = alembic_config(settings.database_url, repo_root=ROOT)
    return db_path, cfg


async def _read_findings(db_path, shield):
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        ctx = SimpleNamespace(
            db=SimpleNamespace(session=async_sessionmaker(engine)),
            hosts=SimpleNamespace(list=AsyncMock(return_value=[
                Host(id="pi", name="pi", display_name="Pi", address="192.0.2.10"),
            ])),
            api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None),
        )
        read, _ = shield.defender_api.build_routers(ctx, shield.defender.Defender(ctx))
        app = FastAPI()
        app.include_router(read)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            for active, expected in (("true", ["a", "b"]), ("false", ["a", "b", "c"])):
                params = {"active": active, "host": "pi", "limit": 1}
                revision = None
                for position, finding_id in enumerate(expected):
                    response = await api.get("/defender/findings-page", params=params)
                    assert response.status_code == 200, response.text
                    page = response.json()
                    assert [row["id"] for row in page["items"]] == [finding_id]
                    assert page["total"] == len(expected)
                    assert page["revision"]
                    if revision is not None:
                        assert page["revision"] == revision
                    revision = page["revision"]
                    if position < len(expected) - 1:
                        assert page["next_cursor"]
                        params["cursor"] = page["next_cursor"]
                    else:
                        assert page["next_cursor"] is None
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "core,previous,missing",
    [
        pytest.param("c8e42a91d6b3", "e1f2a3b4c5d6", False, id="0.15.0"),
        pytest.param("7a42e6f1b903", "b4c5d6e7f8a9", False, id="0.15.1"),
        pytest.param("7a42e6f1b903", "b4c5d6e7f8a9", False, id="0.15.2"),
        pytest.param("4de8a27cd639", "b4c5d6e7f8a9", False, id="0.15.3"),
        pytest.param("4de8a27cd639", PREVIOUS, True, id="pfadbytes-ohne-zähler"),
    ],
)
def test_upgrade_preserves_findings_and_reads_pages(database, shield, core, previous, missing):
    db_path, cfg = database
    for target in (core, "c7d8e9f0a1b2", "a7b8c9d0e1f4", previous):
        command.upgrade(cfg, target)
    with closing(sqlite3.connect(db_path)) as db, db:
        if missing:
            db.execute(f"DROP TABLE {TABLE}")
        assert db.execute("SELECT name FROM sqlite_master WHERE name = ?", (TABLE,)).fetchall() == []
        for finding_id, status in (("a", "detected"), ("b", "quarantined"), ("c", "deleted")):
            db.execute(
                "INSERT INTO ext_nexus_soc_findings (id, host_id, host_name, path, signature, status, detected_at) "
                "VALUES (?, 'pi', 'Pi', ?, 'Test.Signature', ?, '2026-11-01 12:00:00.000000')",
                (finding_id, f"/tmp/{finding_id}", status),
            )
        if missing:
            db.execute("UPDATE ext_nexus_soc_findings SET path_bytes = ? WHERE id = 'a'", (b"/tmp/a\xff",))
        columns = ", ".join(row[1] for row in db.execute("PRAGMA table_info(ext_nexus_soc_findings)"))
        query = f"SELECT {columns} FROM ext_nexus_soc_findings ORDER BY id"
        before = db.execute(query).fetchall()

    command.upgrade(cfg, "heads")
    with closing(sqlite3.connect(db_path)) as db:
        script = ScriptDirectory.from_config(cfg)
        heads = {row[0] for row in db.execute("SELECT version_num FROM alembic_version")}
        assert heads == set(script.get_heads())
        assert WATCH_PROGRESS_REVISION in heads
        assert script.get_revision(WATCH_PROGRESS_REVISION).down_revision == ERROR_KIND_REVISION
        assert script.get_revision(ERROR_KIND_REVISION).down_revision == REVISION
        assert REVISION in {rev.revision for rev in script.iterate_revisions(WATCH_PROGRESS_REVISION, "base")}
        assert {row[1]: (row[2], row[3], row[5]) for row in db.execute(f"PRAGMA table_info({TABLE})")} == {
            "host_key": ("VARCHAR(64)", 1, 1), "revision": ("INTEGER", 1, 0), "active_revision": ("INTEGER", 1, 0),
        }
        assert db.execute(query).fetchall() == before
        finished = list(db.iterdump())
    asyncio.run(_read_findings(db_path, shield))
    command.upgrade(cfg, "heads")
    with closing(sqlite3.connect(db_path)) as db:
        assert list(db.iterdump()) == finished


@pytest.mark.parametrize(
    "missing,legacy",
    [(False, False), (True, False), (True, True)],
    ids=["vorhanden", "nach-rollback", "nach-abbruch"],
)
def test_repair_keeps_existing_counters(database, monkeypatch, missing, legacy):
    db_path, cfg = database
    command.upgrade(cfg, PREVIOUS)
    if missing:
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute(f"DROP TABLE {TABLE}")
        create_table = Operations.create_table

        def interrupt_after_create(operations, name, *columns, **kwargs):
            table = create_table(operations, name, *columns, **kwargs)
            if name == TABLE:
                if legacy:
                    operations.get_bind().exec_driver_sql("COMMIT")
                raise RuntimeError("Unterbrechung nach CREATE TABLE")
            return table

        with monkeypatch.context() as patch:
            patch.setattr(Operations, "create_table", interrupt_after_create)
            with pytest.raises(RuntimeError, match="Unterbrechung nach CREATE TABLE"):
                command.upgrade(cfg, REVISION)
        with closing(sqlite3.connect(db_path)) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(PREVIOUS,)]
            assert bool(db.execute("SELECT name FROM sqlite_master WHERE name = ?", (TABLE,)).fetchall()) == legacy
        if not legacy:
            command.upgrade(cfg, REVISION)

    with closing(sqlite3.connect(db_path)) as db, db:
        db.executemany(f"INSERT INTO {TABLE} VALUES (?, ?, ?)", [("pi", 9, 4), ("removed", 7, 2)])
    for target in (REVISION, PREVIOUS, REVISION):
        if target == PREVIOUS:
            command.downgrade(cfg, target)
        else:
            command.upgrade(cfg, target)
        with closing(sqlite3.connect(db_path)) as db:
            assert db.execute(f"SELECT * FROM {TABLE} ORDER BY host_key").fetchall() == [
                ("pi", 9, 4), ("removed", 7, 2),
            ]


@pytest.mark.parametrize("missing", [False, True], ids=["vorhanden", "fehlt"])
def test_offline_repair_preserves_or_creates_counters(database, missing):
    db_path, cfg = database
    command.upgrade(cfg, PREVIOUS)
    with closing(sqlite3.connect(db_path)) as db, db:
        if missing:
            db.execute(f"DROP TABLE {TABLE}")
        else:
            db.execute(f"INSERT INTO {TABLE} VALUES ('pi', 9, 4)")

    cfg.output_buffer = StringIO()
    command.upgrade(cfg, f"{PREVIOUS}:{REVISION}", sql=True)
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript(cfg.output_buffer.getvalue())
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(REVISION,)]
        expected = [] if missing else [("pi", 9, 4)]
        assert db.execute(f"SELECT host_key, revision, active_revision FROM {TABLE}").fetchall() == expected


@pytest.mark.parametrize("offline", [False, True], ids=["online", "offline"])
@pytest.mark.parametrize("defect", ["renamed", "check", "unique", "foreign_key", "wrong_pk"])
def test_repair_rejects_an_unexpected_schema_without_changing_data(database, offline, defect):
    db_path, cfg = database
    command.upgrade(cfg, PREVIOUS)
    with closing(sqlite3.connect(db_path)) as db, db:
        if defect == "renamed":
            db.execute(f"ALTER TABLE {TABLE} RENAME COLUMN active_revision TO other_revision")
            db.execute(f"INSERT INTO {TABLE} VALUES ('pi', 9, 4)")
        elif defect == "unique":
            db.execute(f"CREATE UNIQUE INDEX unique_revision ON {TABLE} (revision)")
        else:
            constraints = {
                "check": "PRIMARY KEY (host_key), CHECK (revision > 1)",
                "foreign_key": "PRIMARY KEY (host_key), FOREIGN KEY (host_key) REFERENCES ext_nexus_soc_findings(id)",
                "wrong_pk": "PRIMARY KEY (host_key, revision)",
            }
            db.execute(f"DROP TABLE {TABLE}")
            db.execute(
                f"CREATE TABLE {TABLE} (host_key VARCHAR(64) NOT NULL, "
                f"revision INTEGER NOT NULL, active_revision INTEGER NOT NULL, {constraints[defect]})"
            )
        if defect == "check":
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute(f"INSERT INTO {TABLE} VALUES ('pi', 1, 1)")
        before = list(db.iterdump())
    if offline:
        cfg.output_buffer = StringIO()
        command.upgrade(cfg, f"{PREVIOUS}:{REVISION}", sql=True)
        with closing(sqlite3.connect(db_path)) as db, pytest.raises(sqlite3.IntegrityError, match=TABLE):
            db.executescript(cfg.output_buffer.getvalue())
    else:
        with pytest.raises(RuntimeError, match=TABLE):
            command.upgrade(cfg, REVISION)
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(PREVIOUS,)]
        assert list(db.iterdump()) == before
