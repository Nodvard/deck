from __future__ import annotations

from pathlib import Path

import pytest
from nodvard_deck.config import Settings


def test_ext_data_dir_follows_the_data_dir(tmp_path):
    assert Settings(_env_file=None, data_dir=tmp_path / "daten").ext_data_dir == tmp_path / "daten" / "ext"


def test_ext_data_dir_follows_the_data_dir_from_env_and_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("NODVARD_DECK_EXT_DATA_DIR", raising=False)
    monkeypatch.setenv("NODVARD_DECK_DATA_DIR", str(tmp_path / "aus-env"))
    assert Settings(_env_file=None).ext_data_dir == tmp_path / "aus-env" / "ext"

    monkeypatch.delenv("NODVARD_DECK_DATA_DIR")
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"NODVARD_DECK_DATA_DIR={tmp_path / 'aus-datei'}\n")
    assert Settings(_env_file=dotenv).ext_data_dir == tmp_path / "aus-datei" / "ext"


def test_an_own_ext_data_dir_stays(tmp_path, monkeypatch):
    assert Settings(_env_file=None, data_dir=tmp_path, ext_data_dir=tmp_path / "x").ext_data_dir == tmp_path / "x"
    monkeypatch.setenv("NODVARD_DECK_EXT_DATA_DIR", str(tmp_path / "y"))
    assert Settings(_env_file=None, data_dir=tmp_path).ext_data_dir == tmp_path / "y"


def test_default_stays_data_ext(monkeypatch):
    monkeypatch.delenv("NODVARD_DECK_DATA_DIR", raising=False)
    monkeypatch.delenv("NODVARD_DECK_EXT_DATA_DIR", raising=False)
    assert Settings(_env_file=None).ext_data_dir == Path("./data/ext")


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.delenv("NODVARD_DECK_DATA_DIR", raising=False)
    monkeypatch.delenv("NODVARD_DECK_EXT_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _fill(path: Path) -> None:
    (path / "docker").mkdir(parents=True)
    (path / "docker" / "stand.json").write_text("{}")


def test_default_data_dir_with_filled_ext_needs_no_hint(workdir):
    _fill(workdir / "data" / "ext")
    settings = Settings(_env_file=None)
    assert settings.ext_data_dir == Path("./data/ext")
    assert settings.ext_data_dir_moved_to() is None


@pytest.mark.parametrize("new_entry", ["leer", "abweichend.json"])
def test_old_place_wins_without_an_explicit_choice(workdir, new_entry):
    _fill(workdir / "data" / "ext")
    new = workdir / "daten" / "ext"
    new.mkdir(parents=True)
    if "." in new_entry:
        (new / new_entry).write_text("anders")
    else:
        (new / new_entry).mkdir()
    settings = Settings(_env_file=None, data_dir=workdir / "daten")
    assert settings.ext_data_dir == Path("./data/ext")
    assert settings.ext_data_dir_moved_to() == workdir / "daten" / "ext"


@pytest.mark.parametrize("new_exists", [False, True])
def test_only_the_old_place_has_data(workdir, new_exists):
    _fill(workdir / "data" / "ext")
    if new_exists:
        (workdir / "daten" / "ext").mkdir(parents=True)
    settings = Settings(_env_file=None, data_dir=workdir / "daten")
    assert settings.ext_data_dir == Path("./data/ext")
    assert settings.ext_data_dir_moved_to() == workdir / "daten" / "ext"


def test_an_empty_old_place_is_not_used(workdir):
    (workdir / "data" / "ext").mkdir(parents=True)
    settings = Settings(_env_file=None, data_dir=workdir / "daten")
    assert settings.ext_data_dir == workdir / "daten" / "ext"
    assert settings.ext_data_dir_moved_to() is None


def test_an_own_ext_data_dir_ignores_the_old_place(workdir):
    _fill(workdir / "data" / "ext")
    settings = Settings(_env_file=None, data_dir=workdir / "daten", ext_data_dir=Path("./data/ext"))
    assert settings.ext_data_dir_moved_to() is None


def test_startup_names_old_and_new_place(workdir, caplog):
    from nodvard_deck.main import _log_legacy_ext_data_dir

    _fill(workdir / "data" / "ext")
    settings = Settings(_env_file=None, data_dir=workdir / "daten")
    with caplog.at_level("WARNING", logger="nodvard_deck.boot"):
        _log_legacy_ext_data_dir(settings)
        _log_legacy_ext_data_dir(Settings(_env_file=None, data_dir=workdir / "daten2", ext_data_dir=workdir / "x"))
    [record] = caplog.records
    text = record.getMessage()
    assert str(workdir / "data" / "ext") in text
    assert str(workdir / "daten" / "ext") in text
    assert f"NODVARD_DECK_EXT_DATA_DIR={workdir / 'data' / 'ext'}" in text
    assert not (workdir / "daten" / "ext").exists()
