"""Abgebrochene Migrationen ab 0.15.0 lassen sich fortsetzen."""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command
from nodvard_deck import config
from nodvard_deck.migrate import alembic_config

ROOT = Path(__file__).resolve().parents[2]
HEADS_0150 = ("c8e42a91d6b3", "c7d8e9f0a1b2", "a7b8c9d0e1f4", "e1f2a3b4c5d6")
MIGRATIONS = (
    ("c8e42a91d6b3", "7a42e6f1b903", "job_runs", ("output_permissions",), None),
    ("91f2d074c6ba", "0f39acb6d521", "daily_notification_markers",
     ("pending_notification_id", "completed_deliveries"), None),
    ("0f39acb6d521", "35c68fe92a17", "daily_notification_markers", ("pending_message",), None),
    ("e1f2a3b4c5d6", "f2a3b4c5d6e7", "ext_nexus_soc_update_runs", ("action_id", "action_result"),
     "ix_ext_nexus_soc_update_runs_action_id"),
    ("f2a3b4c5d6e7", "a3b4c5d6e7f8", "ext_nexus_soc_scans", ("watch_window_min",), None),
    ("a3b4c5d6e7f8", "24a91c739e62", "ext_nexus_soc_findings", ("reopened_while_excluded",), None),
    ("24a91c739e62", "b4c5d6e7f8a9", "ext_nexus_soc_scans", ("start_failed",), None),
    ("c5d6e7f8a9b0", "f3c7b8d029a1", "ext_nexus_soc_findings", ("path_bytes",), None),
    ("8e2c6a9d104b", "62dae7015fb8", "ext_nexus_soc_update_runs", ("error_kind",), None),
    ("62dae7015fb8", "35c82f7d1a64", "ext_nexus_soc_scans", ("watch_complete", "watch_batch"), None),
)
KILL_AFTER_DDL = """
import os
import sys
from pathlib import Path
from alembic import command
from sqlalchemy import event
from sqlalchemy.engine import Engine
from nodvard_deck import config
from nodvard_deck.migrate import alembic_config

db_path = Path(sys.argv[1])
settings = config.Settings(
    env="dev", data_dir=db_path.parent, database_url=f"sqlite+aiosqlite:///{db_path}",
    master_key_path=db_path.parent / "master.key", vault_keyring_path=db_path.parent / "keyring.json",
    ext_data_dir=db_path.parent / "ext-data",
)
config._settings = settings

@event.listens_for(Engine, "after_cursor_execute")
def stop(connection, cursor, statement, parameters, context, executemany):
    if statement.startswith(sys.argv[3]):
        if sys.argv[4] == "legacy":
            connection.exec_driver_sql("COMMIT")
        os._exit(137)

cfg, _ = alembic_config(settings.database_url)
command.upgrade(cfg, sys.argv[2])
"""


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
def database(tmp_path, monkeypatch):
    db_path = tmp_path / "migration.db"
    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{db_path}",
        master_key_path=tmp_path / "master.key", vault_keyring_path=tmp_path / "keyring.json",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    cfg, _ = alembic_config(settings.database_url, repo_root=ROOT)
    for head in HEADS_0150:
        command.upgrade(cfg, head)
    with sqlite3.connect(db_path) as db:
        assert {row[0] for row in db.execute("SELECT version_num FROM alembic_version")} == set(HEADS_0150)
        db.execute(
            "INSERT INTO job_runs (id, trigger, status, actor, started_at) "
            "VALUES ('job_alt', 'manual', 'error', '{}', '2026-11-02 08:00:00')"
        )
        db.execute(
            "INSERT INTO ext_nexus_soc_update_runs "
            "(id, host_id, host_name, mode, trigger, status, upgraded, started_at) "
            "VALUES ('upd_alt', 'h1', 'eins', 'all', 'manual', 'running', 0, '2026-11-02 08:00:00')"
        )
        db.execute(
            "INSERT INTO ext_nexus_soc_scans "
            "(id, host_id, host_name, kind, paths, trigger, status, infected, started_at) "
            "VALUES ('scan_alt', 'h1', 'eins', 'quick', '[]', 'manual', 'error', 0, '2026-11-02 08:00:00')"
        )
        db.execute(
            "INSERT INTO ext_nexus_soc_findings (id, host_id, host_name, path, signature, status, detected_at) "
            "VALUES ('fund_alt', 'h1', 'eins', '/srv/datei', 'X', 'detected', '2026-11-02 08:00:00')"
        )
    return db_path, cfg


@pytest.mark.parametrize(
    "previous,revision,table,columns,index,step",
    [
        pytest.param(*migration, step, id=f"{migration[1]}-{step}")
        for migration in MIGRATIONS
        for step in range(1, len(migration[3]) + (1 if migration[4] else 0) + 1)
    ],
)
@pytest.mark.parametrize("mode", ["atomic", "legacy"])
def test_upgrade_recovers_after_interruption(database, previous, revision, table, columns, index, step, mode):
    db_path, cfg = database
    command.upgrade(cfg, previous)
    with sqlite3.connect(db_path) as db:
        before_columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
        before_rows = db.execute(f"SELECT * FROM {table}").fetchall()
        before_heads = {row[0] for row in db.execute("SELECT version_num FROM alembic_version")}

    statement = (
        f"ALTER TABLE {table} ADD COLUMN {columns[step - 1]} "
        if step <= len(columns) else f"CREATE INDEX {index} "
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(str(path) for path in sys.path)}
    killed = subprocess.run(
        [sys.executable, "-c", KILL_AFTER_DDL, str(db_path), revision, statement, mode],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert killed.returncode == 137, killed.stdout + killed.stderr
    with sqlite3.connect(db_path) as db:
        assert {row[0] for row in db.execute("SELECT version_num FROM alembic_version")} == before_heads
        interrupted_columns = before_columns if mode == "atomic" else [*before_columns, *columns[:step]]
        assert [row[1] for row in db.execute(f"PRAGMA table_info({table})")] == interrupted_columns
        assert [row[:len(before_columns)] for row in db.execute(f"SELECT * FROM {table}")] == before_rows
        if step > len(columns):
            assert (index in {row[1] for row in db.execute(f"PRAGMA index_list({table})")}) == (mode == "legacy")

    command.upgrade(cfg, revision)
    with sqlite3.connect(db_path) as db:
        assert [row[1] for row in db.execute(f"PRAGMA table_info({table})")] == [*before_columns, *columns]
        assert [row[:len(before_columns)] for row in db.execute(f"SELECT * FROM {table}")] == before_rows
        assert {row[0] for row in db.execute("SELECT version_num FROM alembic_version")} == before_heads - {previous} | {revision}
        if index:
            assert [row[2] for row in db.execute(f"PRAGMA index_info({index})")] == ["action_id"]
        finished = list(db.iterdump())
    command.upgrade(cfg, revision)
    with sqlite3.connect(db_path) as db:
        assert list(db.iterdump()) == finished
    command.downgrade(cfg, previous)
    with sqlite3.connect(db_path) as db:
        assert [row[1] for row in db.execute(f"PRAGMA table_info({table})")] == before_columns
        assert db.execute(f"SELECT * FROM {table}").fetchall() == before_rows
