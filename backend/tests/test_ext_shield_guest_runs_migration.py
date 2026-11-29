"""Die Tabelle der Gast-Läufe hängt am Shield-Zweig und lässt vorhandene Daten in Ruhe."""

from __future__ import annotations

import logging
import sqlite3
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from nodvard_deck import config
from nodvard_deck.migrate import alembic_config

ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = "c9d0e1f2a3b4"
REVISION = "d0e1f2a3b4c5"
TABLE = "ext_shield_guest_runs"


@pytest.fixture(autouse=True)
def _keep_logging_setup():
    loggers = [logging.getLogger(), *(lg for lg in logging.root.manager.loggerDict.values() if isinstance(lg, logging.Logger))]
    saved = [(lg, lg.disabled, lg.level, lg.propagate, list(lg.handlers)) for lg in loggers]
    yield
    for lg, disabled, level, propagate, handlers in saved:
        lg.disabled, lg.propagate = disabled, propagate
        lg.setLevel(level)
        lg.handlers[:] = handlers


def test_guest_runs_continue_the_shield_head():
    cfg, _ = alembic_config(repo_root=ROOT)
    script = ScriptDirectory.from_config(cfg)
    revision = script.get_revision(REVISION)
    assert revision.down_revision == PREVIOUS
    labels = script.get_revision(PREVIOUS).branch_labels
    assert revision.branch_labels == labels
    heads = [script.get_revision(head) for head in script.get_heads()]
    [head] = [head.revision for head in heads if labels & head.branch_labels]
    assert REVISION in {rev.revision for rev in script.iterate_revisions(head, PREVIOUS)}


def test_table_matches_the_model(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "extensions" / "shield" / "src"))
    from nodvard_deck_ext_shield.models import GuestRunRecord

    db_path = tmp_path / "guests.db"
    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{db_path}",
        master_key_path=tmp_path / "master.key", vault_keyring_path=tmp_path / "keyring.json",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    cfg, _ = alembic_config(settings.database_url, repo_root=ROOT)
    try:
        command.upgrade(cfg, PREVIOUS)
        with sqlite3.connect(db_path) as db:
            db.execute(
                "INSERT INTO ext_nexus_soc_baselines (id, host_id, kind, data, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("host:updates", "host", "updates", '{"count": 4}', "2026-11-02 08:00:00"),
            )
            before = db.execute("SELECT * FROM ext_nexus_soc_baselines").fetchall()

        command.upgrade(cfg, REVISION)
        with sqlite3.connect(db_path) as db:
            columns = {row[1]: bool(row[3]) for row in db.execute(f"PRAGMA table_info({TABLE})")}
            model = {column.name: not column.nullable for column in GuestRunRecord.__table__.columns}
            assert columns == model
            indexes = {row[1] for row in db.execute(f"PRAGMA index_list({TABLE})")}
            assert {f"ix_{TABLE}_{name}" for name in ("batch_id", "host_id", "status", "started_at")} <= indexes
            assert db.execute("SELECT * FROM ext_nexus_soc_baselines").fetchall() == before

        command.downgrade(cfg, PREVIOUS)
        with sqlite3.connect(db_path) as db:
            assert db.execute("SELECT name FROM sqlite_master WHERE name = ?", (TABLE,)).fetchall() == []
            assert db.execute("SELECT * FROM ext_nexus_soc_baselines").fetchall() == before
    finally:
        for name in list(sys.modules):
            if name.startswith("nodvard_deck_ext_shield"):
                del sys.modules[name]
