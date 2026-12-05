"""Die Zuordnung eines Update-Laufs hängt am Shield-Zweig und lässt vorhandene Läufe stehen."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from nodvard_deck import config
from nodvard_deck.migrate import alembic_config

ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = "e1f2a3b4c5d6"
REVISION = "f2a3b4c5d6e7"
TABLE = "ext_nexus_soc_update_runs"


@pytest.fixture(autouse=True)
def _keep_logging_setup():
    loggers = [logging.getLogger(), *(lg for lg in logging.root.manager.loggerDict.values() if isinstance(lg, logging.Logger))]
    saved = [(lg, lg.disabled, lg.level, lg.propagate, list(lg.handlers)) for lg in loggers]
    yield
    for lg, disabled, level, propagate, handlers in saved:
        lg.disabled, lg.propagate = disabled, propagate
        lg.setLevel(level)
        lg.handlers[:] = handlers


def test_action_column_keeps_existing_runs(tmp_path, monkeypatch):
    db_path = tmp_path / "action.db"
    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{db_path}",
        master_key_path=tmp_path / "master.key", vault_keyring_path=tmp_path / "keyring.json",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    cfg, _ = alembic_config(settings.database_url, repo_root=ROOT)
    command.upgrade(cfg, PREVIOUS)
    with sqlite3.connect(db_path) as db:
        db.execute(
            f"INSERT INTO {TABLE} (id, host_id, host_name, mode, trigger, status, upgraded, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("upd_alt", "h1", "eins", "all", "manual", "running", 0, "2026-11-02 08:00:00"),
        )
    command.upgrade(cfg, REVISION)
    with sqlite3.connect(db_path) as db:
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({TABLE})")}
        assert {"action_id", "action_result"} <= columns
        assert db.execute(f"SELECT id, action_id, action_result FROM {TABLE}").fetchall() == [("upd_alt", None, None)]
    command.downgrade(cfg, PREVIOUS)
    with sqlite3.connect(db_path) as db:
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({TABLE})")}
        assert not {"action_id", "action_result"} & columns
        assert db.execute(f"SELECT id FROM {TABLE}").fetchall() == [("upd_alt",)]
