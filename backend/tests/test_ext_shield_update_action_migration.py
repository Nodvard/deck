"""Die Zuordnung eines Update-Laufs hängt am Shield-Zweig und lässt vorhandene Läufe stehen."""

from __future__ import annotations

import logging
import sqlite3
import warnings
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from nodvard_deck import config
from nodvard_deck.migrate import alembic_config

ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = "e1f2a3b4c5d6"
REVISION = "f2a3b4c5d6e7"
WATCH_WINDOW_REVISION = "a3b4c5d6e7f8"
REOPENED_FINDINGS_REVISION = "24a91c739e62"
SCAN_START_REVISION = "b4c5d6e7f8a9"
FINDINGS_REVISION = "c5d6e7f8a9b0"
PATH_BYTES_REVISION = "f3c7b8d029a1"
FINDINGS_REPAIR_REVISION = "8e2c6a9d104b"
ERROR_KIND_REVISION = "62dae7015fb8"
WATCH_PROGRESS_REVISION = "35c82f7d1a64"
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


def test_shield_revisions_form_one_chain():
    cfg, _ = alembic_config(repo_root=ROOT)
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        script = ScriptDirectory.from_config(cfg)
        heads = [script.get_revision(head) for head in script.get_heads()]
        [head] = [head.revision for head in heads if "nexus-soc" in head.branch_labels]
        assert head == WATCH_PROGRESS_REVISION
        assert [rev.revision for rev in script.iterate_revisions(head, PREVIOUS)] == [
            WATCH_PROGRESS_REVISION, ERROR_KIND_REVISION, FINDINGS_REPAIR_REVISION, PATH_BYTES_REVISION,
            FINDINGS_REVISION, SCAN_START_REVISION, REOPENED_FINDINGS_REVISION, WATCH_WINDOW_REVISION, REVISION,
        ]


@pytest.mark.parametrize(
    "previous", [PREVIOUS, REVISION, WATCH_WINDOW_REVISION, REOPENED_FINDINGS_REVISION, SCAN_START_REVISION],
    ids=["0.14.4-und-0.15.0", "aktionen", "wächter", "funde", "main"],
)
def test_upgrade_to_shield_head_keeps_existing_data(tmp_path, monkeypatch, previous):
    db_path = tmp_path / "upgrade.db"
    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{db_path}",
        master_key_path=tmp_path / "master.key", vault_keyring_path=tmp_path / "keyring.json",
        ext_data_dir=tmp_path / "ext-data",
    )
    monkeypatch.setattr(config, "_settings", settings)
    cfg, _ = alembic_config(settings.database_url, repo_root=ROOT)
    command.upgrade(cfg, previous)
    action_id = "act_alt" if previous != PREVIOUS else None
    action_result = '{"ok": true}' if action_id else None
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            f"INSERT INTO {TABLE} (id, host_id, host_name, mode, trigger, status, upgraded, started_at, remote_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("upd_alt", "h1", "eins", "all", "manual", "success", 2, "2026-11-02 08:00:00", "upd_alt"),
        )
        if action_id:
            db.execute(f"UPDATE {TABLE} SET action_id = ?, action_result = ?", (action_id, action_result))
        db.execute(
            "INSERT INTO ext_nexus_soc_findings (id, host_id, host_name, path, signature, status, detected_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("old", "pi", "Pi", "/tmp/test", "Test.Signature", "detected", "2026-11-01 12:00:00"),
        )
        if previous in {REOPENED_FINDINGS_REVISION, SCAN_START_REVISION}:
            db.execute("UPDATE ext_nexus_soc_findings SET reopened_while_excluded = 1 WHERE id = 'old'")
        findings = db.execute("SELECT * FROM ext_nexus_soc_findings").fetchall()
        runs = db.execute(f"SELECT id, host_id, remote_id, late_until FROM {TABLE}").fetchall()

    command.upgrade(cfg, "nexus-soc@head")
    with closing(sqlite3.connect(db_path)) as db, db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(ext_shield_finding_revisions)")}
        assert columns == {"host_key", "revision", "active_revision"}
        assert {"watch_window_min", "start_failed"} <= {row[1] for row in db.execute("PRAGMA table_info(ext_nexus_soc_scans)")}
        db.execute("INSERT INTO ext_shield_finding_revisions VALUES (?, ?, ?)", ("pi", 4, 2))

    command.upgrade(cfg, "nexus-soc@head")
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(WATCH_PROGRESS_REVISION,)]
        assert db.execute(f"SELECT error_kind FROM {TABLE}").fetchall() == [(None,)]
        expected = findings if previous in {REOPENED_FINDINGS_REVISION, SCAN_START_REVISION} else [(*row, 0) for row in findings]
        assert db.execute("SELECT * FROM ext_nexus_soc_findings").fetchall() == [(*row, None) for row in expected]
        assert db.execute(f"SELECT id, host_id, remote_id, late_until FROM {TABLE}").fetchall() == runs
        assert db.execute(f"SELECT action_id, action_result FROM {TABLE}").fetchall() == [(action_id, action_result)]
        assert "ix_ext_nexus_soc_update_runs_action_id" in {row[1] for row in db.execute(f"PRAGMA index_list({TABLE})")}
        assert db.execute("SELECT host_key, revision, active_revision FROM ext_shield_finding_revisions").fetchall() == [
            ("pi", 4, 2),
        ]
