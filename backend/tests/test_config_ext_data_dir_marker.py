from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from nodvard_deck import boot, config
from nodvard_deck.config import EXT_PLACE_MARKER, Settings
from nodvard_deck.core.backup import restore
from nodvard_deck.migrate import known_revisions
from restore_helpers import REPO_ROOT, make_backup, make_db, stage


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    for name in ("NODVARD_DECK_DATA_DIR", "NODVARD_DECK_EXT_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _settings(daten: Path) -> Settings:
    return Settings(
        _env_file=None, env="dev", data_dir=daten, database_url=f"sqlite+aiosqlite:///{daten / 'lattice.db'}",
        master_key_path=daten / "master.key", vault_keyring_path=daten / "vault_keyring.json",
        jwt_secret_path=daten / "jwt_secret.key", extensions_dir=daten.parent / "extensions",
    )


def _fill(path: Path, name: str = "docker") -> None:
    (path / name).mkdir(parents=True)
    (path / name / "stand.json").write_text("{}")


def _mark(daten: Path, text: str) -> None:
    daten.mkdir(parents=True, exist_ok=True)
    (daten / EXT_PLACE_MARKER).write_text(text)


def test_empty_restore_does_not_bring_back_the_old_place(workdir, monkeypatch):
    legacy = workdir / "data" / "ext"
    daten = workdir / "daten"
    _fill(legacy, "veraltet")
    _fill(daten / "ext", "aktuell")
    _mark(daten, "neu")
    make_db(daten / "lattice.db")
    settings = _settings(daten)
    assert settings.ext_data_dir == daten / "ext"

    layout = restore.Layout.from_settings(settings)
    restore.make_private_dir(layout.restore_dir)
    backup = make_backup(workdir / "ohne-ext.ndbak", db=make_db(workdir / "quelle.db"), files={"master.key": b"NEU"})
    rid, staged = stage(layout, backup)
    restore.write_pending(
        layout, restore_id=rid, source="owner", actor={"type": "user", "id": "u1", "label": "anna"}, sign_out_all=True,
        staged=staged,
    )
    monkeypatch.setattr(boot, "get_settings", lambda: settings)
    monkeypatch.setattr(boot.migrate, "known_revisions", lambda: known_revisions(REPO_ROOT))
    monkeypatch.setattr(boot.migrate, "main", lambda: None)
    assert boot.main() == 0
    assert restore.read_result(layout)["ok"] is True
    assert not (daten / "restore" / "journal.json").exists()
    assert not any((daten / "ext").iterdir())

    after = _settings(daten)
    assert after.ext_data_dir == daten / "ext"
    assert after.ext_data_dir_moved_to() is None


def test_boot_remembers_the_place_before_the_restore(workdir, monkeypatch):
    daten = workdir / "daten"
    _fill(workdir / "data" / "ext")
    settings = _settings(daten)
    seen = []
    monkeypatch.setattr(boot, "get_settings", lambda: settings)
    monkeypatch.setattr(boot, "_boot", lambda s: seen.append((daten / EXT_PLACE_MARKER).read_text()))
    assert boot.main() == 0
    assert seen == ["alt\n"]


@pytest.mark.parametrize(("text", "expected"), [("alt\n", "legacy"), ("neu", "new")])
def test_marker_wins_over_the_content(workdir, text, expected):
    daten = workdir / "daten"
    if expected == "legacy":
        _fill(daten / "ext")
    else:
        _fill(workdir / "data" / "ext")
    _mark(daten, text)
    settings = Settings(_env_file=None, data_dir=daten)
    if expected == "legacy":
        assert settings.ext_data_dir == Path("./data/ext")
        assert settings.ext_data_dir_moved_to() == daten / "ext"
    else:
        assert settings.ext_data_dir == daten / "ext"
        assert settings.ext_data_dir_moved_to() is None


def test_marker_wins_over_an_open_journal(workdir):
    daten = workdir / "daten"
    (daten / "restore").mkdir(parents=True)
    plan = [{"name": "ext", "target": os.path.abspath(workdir / "data" / "ext")}]
    (daten / "restore" / "journal.json").write_text(json.dumps({"version": 1, "plan": plan}))
    _mark(daten, "neu")
    assert Settings(_env_file=None, data_dir=daten).ext_data_dir == daten / "ext"


@pytest.mark.parametrize("text", ["", "Alt", "../etc", "alt neu", "x" * 40])
def test_invalid_marker_falls_back_to_the_content_and_is_replaced(workdir, text):
    daten = workdir / "daten"
    _fill(workdir / "data" / "ext")
    _mark(daten, text)
    settings = Settings(_env_file=None, data_dir=daten)
    assert settings.ext_data_dir == Path("./data/ext")
    settings.remember_ext_data_dir()
    assert (daten / EXT_PLACE_MARKER).read_text() == "alt\n"


def test_remember_writes_the_choice_once(workdir):
    daten = workdir / "daten"
    daten.mkdir()
    settings = Settings(_env_file=None, data_dir=daten)
    assert not (daten / EXT_PLACE_MARKER).exists()
    settings.remember_ext_data_dir()
    assert (daten / EXT_PLACE_MARKER).read_text() == "neu\n"

    _fill(workdir / "data" / "ext")
    Settings(_env_file=None, data_dir=daten).remember_ext_data_dir()
    assert (daten / EXT_PLACE_MARKER).read_text() == "neu\n"
    assert sorted(p.name for p in daten.iterdir()) == [EXT_PLACE_MARKER]


def test_remember_keeps_a_valid_marker(workdir):
    daten = workdir / "daten"
    _mark(daten, "alt")
    Settings(_env_file=None, data_dir=daten).remember_ext_data_dir()
    assert (daten / EXT_PLACE_MARKER).read_text() == "alt"


def test_an_own_ext_data_dir_writes_and_reads_no_marker(workdir):
    daten = workdir / "daten"
    _mark(daten, "alt")
    settings = Settings(_env_file=None, data_dir=daten, ext_data_dir=workdir / "eigen")
    assert settings.ext_data_dir == workdir / "eigen"
    assert settings.ext_data_dir_moved_to() is None
    (daten / EXT_PLACE_MARKER).unlink()
    settings.remember_ext_data_dir()
    assert not (daten / EXT_PLACE_MARKER).exists()


def test_marker_alt_on_the_default_data_dir_changes_nothing(workdir):
    _fill(workdir / "data" / "ext")
    _mark(workdir / "data", "alt")
    settings = Settings(_env_file=None)
    assert settings.ext_data_dir == Path("./data/ext")
    assert settings.ext_data_dir_moved_to() is None


def test_startup_hint_names_the_marker(workdir, caplog):
    from nodvard_deck.main import _log_legacy_ext_data_dir

    _fill(workdir / "data" / "ext")
    with caplog.at_level("WARNING", logger="nodvard_deck.boot"):
        _log_legacy_ext_data_dir(Settings(_env_file=None, data_dir=workdir / "daten"))
    [record] = caplog.records
    assert str(workdir / "daten" / EXT_PLACE_MARKER) in record.getMessage()


def test_startup_survives_an_unwritable_data_dir(workdir, caplog, monkeypatch):
    from nodvard_deck import main

    settings = Settings(_env_file=None, data_dir=workdir / "fehlt")

    def fail(self):
        raise PermissionError

    monkeypatch.setattr(config.Settings, "remember_ext_data_dir", fail)
    with caplog.at_level("WARNING", logger="nodvard_deck.boot"):
        main._remember_ext_data_dir(settings)
    assert "festhalten" in caplog.text


def test_failed_write_leaves_no_half_marker(workdir, monkeypatch):
    daten = workdir / "daten"
    daten.mkdir()
    settings = Settings(_env_file=None, data_dir=daten)

    def full(src, dst):
        raise OSError(28, "voll")

    monkeypatch.setattr(config.os, "replace", full)
    with pytest.raises(OSError):
        settings.remember_ext_data_dir()
    assert list(daten.iterdir()) == []
