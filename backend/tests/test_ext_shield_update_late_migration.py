"""Die Frist für das späte Nachfragen hängt am Shield-Zweig und lässt vorhandene Läufe stehen."""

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
PREVIOUS = "d0e1f2a3b4c5"
REVISION = "e1f2a3b4c5d6"
ACTION_REVISION = "f2a3b4c5d6e7"
WATCH_WINDOW_REVISION = "a3b4c5d6e7f8"
SCAN_START_REVISION = "b4c5d6e7f8a9"
FINDINGS_REVISION = "c5d6e7f8a9b0"
PATH_BYTES_REVISION = "f3c7b8d029a1"
FINDINGS_REPAIR_REVISION = "8e2c6a9d104b"
ERROR_KIND_REVISION = "62dae7015fb8"
WATCH_PROGRESS_REVISION = "35c82f7d1a64"
REOPENED_FINDINGS_REVISION = "24a91c739e62"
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


def test_reopened_findings_follow_the_watch_window_on_the_shield_branch():
    cfg, _ = alembic_config(repo_root=ROOT)
    script = ScriptDirectory.from_config(cfg)
    revision = script.get_revision(REVISION)
    assert revision.down_revision == PREVIOUS
    labels = script.get_revision(PREVIOUS).branch_labels
    assert revision.branch_labels == labels
    assert script.get_revision(ACTION_REVISION).down_revision == REVISION
    assert script.get_revision(WATCH_WINDOW_REVISION).down_revision == ACTION_REVISION
    assert script.get_revision(REOPENED_FINDINGS_REVISION).down_revision == WATCH_WINDOW_REVISION
    assert script.get_revision(SCAN_START_REVISION).down_revision == REOPENED_FINDINGS_REVISION
    assert script.get_revision(FINDINGS_REVISION).down_revision == SCAN_START_REVISION
    assert script.get_revision(PATH_BYTES_REVISION).down_revision == FINDINGS_REVISION
    assert script.get_revision(FINDINGS_REPAIR_REVISION).down_revision == PATH_BYTES_REVISION
    assert script.get_revision(ERROR_KIND_REVISION).down_revision == FINDINGS_REPAIR_REVISION
    assert script.get_revision(WATCH_PROGRESS_REVISION).down_revision == ERROR_KIND_REVISION
    heads = [script.get_revision(head) for head in script.get_heads()]
    [head] = [head.revision for head in heads if labels & head.branch_labels]
    assert head == WATCH_PROGRESS_REVISION
    assert SCAN_START_REVISION in {rev.revision for rev in script.iterate_revisions(head, REOPENED_FINDINGS_REVISION)}
    assert REVISION in {rev.revision for rev in script.iterate_revisions(head, PREVIOUS)}


def test_column_matches_the_model_and_keeps_runs(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "extensions" / "shield" / "src"))
    from nodvard_deck_ext_shield.models import UpdateRunRecord

    db_path = tmp_path / "late.db"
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
                f"INSERT INTO {TABLE} (id, host_id, host_name, mode, trigger, status, upgraded, started_at, remote_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("upd_alt", "h1", "eins", "all", "manual", "error", 2, "2026-11-02 08:00:00", "upd_alt"),
            )
            before = db.execute(f"SELECT * FROM {TABLE}").fetchall()

        command.upgrade(cfg, REVISION)
        with sqlite3.connect(db_path) as db:
            columns = {row[1]: bool(row[3]) for row in db.execute(f"PRAGMA table_info({TABLE})")}
            expected = {
                column.name: not column.nullable
                for column in UpdateRunRecord.__table__.columns if column.name not in {"action_id", "action_result", "error_kind"}
            }
            assert columns == expected
            assert db.execute(f"SELECT * FROM {TABLE}").fetchall() == [(*before[0], None)]

        command.upgrade(cfg, WATCH_WINDOW_REVISION)
        with sqlite3.connect(db_path) as db:
            assert {"action_id", "action_result"} <= {row[1] for row in db.execute(f"PRAGMA table_info({TABLE})")}
            assert "watch_window_min" in {row[1] for row in db.execute("PRAGMA table_info(ext_nexus_soc_scans)")}
            assert db.execute(f"SELECT * FROM {TABLE}").fetchall() == [(*before[0], None, None, None)]
            findings_table = "ext_nexus_soc_findings"
            db.execute(
                f"INSERT INTO {findings_table} (id, host_id, host_name, path, signature, status, detected_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("f_alt", "h1", "eins", "/srv/datei", "X", "detected", "2026-11-02 08:00:00"),
            )
            findings_before = db.execute(f"SELECT * FROM {findings_table}").fetchall()

        command.upgrade(cfg, REOPENED_FINDINGS_REVISION)
        with sqlite3.connect(db_path) as db:
            assert db.execute(f"SELECT * FROM {findings_table}").fetchall() == [(*findings_before[0], 0)]

        command.downgrade(cfg, REVISION)
        with sqlite3.connect(db_path) as db:
            assert db.execute(f"SELECT * FROM {findings_table}").fetchall() == findings_before
            assert "watch_window_min" not in {row[1] for row in db.execute("PRAGMA table_info(ext_nexus_soc_scans)")}
            assert {row[1]: bool(row[3]) for row in db.execute(f"PRAGMA table_info({TABLE})")} == expected
            assert db.execute(f"SELECT * FROM {TABLE}").fetchall() == [(*before[0], None)]

        command.downgrade(cfg, PREVIOUS)
        with sqlite3.connect(db_path) as db:
            assert "late_until" not in {row[1] for row in db.execute(f"PRAGMA table_info({TABLE})")}
            assert db.execute(f"SELECT * FROM {TABLE}").fetchall() == before
    finally:
        for name in list(sys.modules):
            if name.startswith("nodvard_deck_ext_shield"):
                del sys.modules[name]
