from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from nodvard_deck import config
from nodvard_deck.config import Settings
from nodvard_deck.core.backup import restore
from nodvard_deck.migrate import known_revisions
from restore_helpers import (
    REPO_ROOT,
    fill_live,
    make_backup,
    make_db,
    snapshot_tree,
    stage,
)


class Killed(BaseException):
    pass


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


def _journal(daten: Path, target: str) -> None:
    (daten / "restore").mkdir(parents=True)
    plan = [{"name": "lattice.db", "target": str(daten / "lattice.db")}, {"name": "ext", "target": target}]
    (daten / "restore" / "journal.json").write_text(json.dumps({"version": 1, "state": "applying", "plan": plan}))


def _fill(path: Path) -> None:
    (path / "docker").mkdir(parents=True)
    (path / "docker" / "stand.json").write_text("{}")


def test_interrupted_restore_keeps_the_old_place_and_rolls_back(workdir, monkeypatch):
    legacy = workdir / "data" / "ext"
    daten = workdir / "daten"
    _fill(legacy)
    daten.mkdir()
    layout = restore.Layout.from_settings(_settings(daten))
    assert layout.ext_dir == Path(os.path.abspath(legacy))
    restore.make_private_dir(layout.restore_dir)
    fill_live(layout, "alt", sidecars=False)
    before = {"daten": snapshot_tree(daten), "ext": snapshot_tree(legacy)}

    backup = make_backup(workdir / "gut.ndbak", db=make_db(workdir / "quelle.db"), files={"ext/beispiel/dokument.txt": b"ext-neu"})
    rid, staged = stage(layout, backup)
    restore.write_pending(
        layout, restore_id=rid, source="owner", actor={"type": "user", "id": "u1", "label": "anna"}, sign_out_all=True,
        staged=staged,
    )
    real = restore._move

    def move(src, dst):
        real(src, dst)
        if Path(src) == layout.ext_dir:
            raise Killed

    monkeypatch.setattr(restore, "_move", move)
    with pytest.raises(Killed):
        restore.apply_pending(layout, known=known_revisions(REPO_ROOT)[0], current_version="0.5.0")
    monkeypatch.setattr(restore, "_move", real)
    assert not legacy.exists()

    settings = _settings(daten)
    assert settings.ext_data_dir == Path("./data/ext")
    result = restore.recover_interrupted(restore.Layout.from_settings(settings))
    assert result["ok"] is False and result["rolled_back"] is True
    assert {"daten": snapshot_tree(daten), "ext": snapshot_tree(legacy)} == before


def test_journal_for_the_new_place_wins_over_old_data(workdir):
    _fill(workdir / "data" / "ext")
    _journal(workdir / "daten", os.path.abspath(workdir / "daten" / "ext"))
    settings = Settings(_env_file=None, data_dir=workdir / "daten")
    assert settings.ext_data_dir == workdir / "daten" / "ext"
    assert settings.ext_data_dir_moved_to() is None


def test_journal_for_the_old_place_keeps_it_while_it_is_empty(workdir):
    (workdir / "data" / "ext").mkdir(parents=True)
    _journal(workdir / "daten", os.path.abspath(workdir / "data" / "ext"))
    settings = Settings(_env_file=None, data_dir=workdir / "daten")
    assert settings.ext_data_dir == Path("./data/ext")
    assert settings.ext_data_dir_moved_to() == workdir / "daten" / "ext"


@pytest.mark.parametrize("target", ["/etc", "relativ/ext", None, 7])
def test_journal_with_a_foreign_target_is_ignored(workdir, target):
    _journal(workdir / "daten", target)
    assert Settings(_env_file=None, data_dir=workdir / "daten").ext_data_dir == workdir / "daten" / "ext"
    _fill(workdir / "data" / "ext")
    assert Settings(_env_file=None, data_dir=workdir / "daten").ext_data_dir == Path("./data/ext")


@pytest.mark.parametrize("text", ["{kaputt", "[]", '{"plan": {}}'])
def test_unreadable_journal_falls_back_to_the_content(workdir, text):
    (workdir / "daten" / "restore").mkdir(parents=True)
    (workdir / "daten" / "restore" / "journal.json").write_text(text)
    _fill(workdir / "data" / "ext")
    assert Settings(_env_file=None, data_dir=workdir / "daten").ext_data_dir == Path("./data/ext")


def test_oversized_journal_is_ignored(workdir):
    _journal(workdir / "daten", os.path.abspath(workdir / "daten" / "ext"))
    path = workdir / "daten" / "restore" / "journal.json"
    path.write_text(path.read_text() + " " * config._RESTORE_JOURNAL_MAX_BYTES)
    _fill(workdir / "data" / "ext")
    assert Settings(_env_file=None, data_dir=workdir / "daten").ext_data_dir == Path("./data/ext")


def test_journal_place_matches_the_restore_module():
    assert config._RESTORE_JOURNAL == Path(restore.RESTORE_DIR) / restore.JOURNAL_NAME
    assert "ext" in {t.name for t in restore.targets(restore.Layout(*(Path(f"/x/{i}") for i in range(8))))}
