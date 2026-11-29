"""Herkunft des Images aus einer Datei im Image (`nodvard_deck.image_info`) statt aus einer Umgebungsvariable.

Vorrang fuer `Settings.image`/`Settings.build`: nicht leere Variable `NODVARD_DECK_*` (Rueckfall `LATTICE_*`) >
Datei > nichts (`None`, nie `""`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from nodvard_deck import config, image_info
from nodvard_deck.config import Settings


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for key in list(os.environ):
        if key.upper().startswith(("NODVARD_DECK_", "LATTICE_")):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_warned_legacy", set())
    monkeypatch.delenv("EDITION", raising=False)


def _info(tmp_path: Path, content: object) -> Path:
    path = tmp_path / "image-info.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


def _settings(path: Path, **kwargs: object) -> Settings:
    return Settings(image_info_path=path, **kwargs)


# --- Lesen ----------------------------------------------------------------------------


def test_file_fills_image_and_build(tmp_path):
    path = _info(tmp_path, {"image": "ghcr.io/nodvard/deck", "version": "0.6.0-rc1"})
    s = _settings(path)
    assert s.image == "ghcr.io/nodvard/deck" and s.build == "0.6.0-rc1"


def test_without_file_and_variables_both_stay_none(tmp_path):
    s = _settings(tmp_path / "gibt-es-nicht.json")
    assert s.image is None and s.build is None and s.edition is None


def test_file_names_the_edition(tmp_path, monkeypatch):
    path = _info(tmp_path, {"image": "ghcr.io/nodvard/dock", "version": "0.12.1", "edition": "dock"})
    assert _settings(path).edition == "dock"
    monkeypatch.setenv("NODVARD_DECK_EDITION", "deck")
    assert _settings(path).edition == "deck"


def test_default_path_is_in_the_app_folder():
    assert Settings.model_fields["image_info_path"].default == image_info.PATH == Path("/app/image-info.json")


@pytest.mark.parametrize(
    "content",
    [
        "{kaputt",
        "[]",
        json.dumps({"image": 5, "version": None}),
        json.dumps({"image": "   ", "version": ""}),
        json.dumps({"image": "a\nb", "version": "0.6.0\x00"}),
        json.dumps({"image": "x" * 500}),
        json.dumps({"image": "ghcr.io/nodvard/deck", "pad": "x" * 5000}),
    ],
)
def test_broken_file_counts_as_missing(tmp_path, content):
    s = _settings(_info(tmp_path, content))
    assert s.image is None and s.build is None


def test_only_known_fields_are_read(tmp_path):
    assert image_info.read(_info(tmp_path, {"version": " 0.6.0 ", "image": "ghcr.io/nodvard/deck", "other": "x"})) == {
        "image": "ghcr.io/nodvard/deck", "version": "0.6.0",
    }


# --- Vorrang --------------------------------------------------------------------------


def test_variable_beats_the_file(tmp_path, monkeypatch):
    path = _info(tmp_path, {"image": "ghcr.io/nodvard/deck", "version": "0.6.0"})
    monkeypatch.setenv("NODVARD_DECK_BUILD", "abc123")
    s = _settings(path)
    assert s.build == "abc123" and s.image == "ghcr.io/nodvard/deck"


def test_old_variable_does_not_beat_the_file(tmp_path, monkeypatch):
    path = _info(tmp_path, {"image": "ghcr.io/nodvard/deck", "version": "0.6.0"})
    monkeypatch.setenv("LATTICE_IMAGE", "eigenes/image")
    assert _settings(path).image == "ghcr.io/nodvard/deck"


@pytest.mark.parametrize("empty", ["", "   "])
def test_empty_variable_counts_as_unset(tmp_path, monkeypatch, empty):
    path = _info(tmp_path, {"image": "ghcr.io/nodvard/deck", "version": "0.6.0"})
    monkeypatch.setenv("NODVARD_DECK_BUILD", empty)
    monkeypatch.setenv("NODVARD_DECK_IMAGE", empty)
    s = _settings(path)
    assert s.build == "0.6.0" and s.image == "ghcr.io/nodvard/deck"


def test_empty_new_variable_does_not_bring_back_the_old_one(tmp_path, monkeypatch):
    monkeypatch.setenv("NODVARD_DECK_BUILD", "")
    monkeypatch.setenv("LATTICE_BUILD", "a156da5")
    assert _settings(tmp_path / "fehlt.json").build is None


def test_empty_variable_in_dotenv_counts_as_unset(tmp_path):
    env_file = tmp_path / "test.env"
    env_file.write_text("NODVARD_DECK_BUILD=\nLATTICE_BUILD=\n", encoding="utf-8")
    path = _info(tmp_path, {"version": "0.6.0"})
    assert Settings(_env_file=str(env_file), image_info_path=path).build == "0.6.0"


def test_empty_values_never_come_out_as_empty_text(tmp_path, monkeypatch):
    monkeypatch.setenv("NODVARD_DECK_BUILD", "")
    s = _settings(tmp_path / "fehlt.json", image="  ")
    assert s.build is None and s.image is None


# --- Schreiben beim Bauen des Images ---------------------------------------------------


def test_main_writes_the_build_arguments_as_json(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE", "ghcr.io/nodvard/deck")
    monkeypatch.setenv("VERSION", '0.6.0-rc1"}, "x": "y')  # Anfuehrungszeichen bleiben Text, kein JSON-Einschub
    target = tmp_path / "image-info.json"
    assert image_info.main([str(target)]) == 0
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data == {"image": "ghcr.io/nodvard/deck", "version": '0.6.0-rc1"}, "x": "y'}
    assert image_info.read(target) == data


def test_main_without_build_arguments_writes_no_file(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE", "")
    monkeypatch.delenv("VERSION", raising=False)
    target = tmp_path / "image-info.json"
    assert image_info.main([str(target)]) == 0
    assert not target.exists()


def test_main_writes_the_edition(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE", "ghcr.io/nodvard/dock")
    monkeypatch.setenv("VERSION", "0.12.1")
    monkeypatch.setenv("EDITION", "dock")
    target = tmp_path / "image-info.json"
    assert image_info.main([str(target)]) == 0
    assert image_info.read(target) == {"image": "ghcr.io/nodvard/dock", "version": "0.12.1", "edition": "dock"}


def test_main_refuses_an_unknown_edition(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE", "ghcr.io/nodvard/dock")
    monkeypatch.setenv("EDITION", "Dock")
    target = tmp_path / "image-info.json"
    assert image_info.main([str(target)]) == 1
    assert not target.exists()


def test_main_refuses_unusable_values(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE", "ghcr.io/nodvard/deck")
    monkeypatch.setenv("VERSION", "0.6.0\n0.7.0")
    target = tmp_path / "image-info.json"
    assert image_info.main([str(target)]) == 1
    assert not target.exists()


def test_module_runs_with_python_dash_m_like_in_the_dockerfile(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("IMAGE", "VERSION", "EDITION")}
    env.update(IMAGE="ghcr.io/nodvard/deck", VERSION="0.6.0")
    target = tmp_path / "image-info.json"
    done = subprocess.run(
        [sys.executable, "-m", "nodvard_deck.image_info", str(target)], env=env, capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert image_info.read(target) == {"image": "ghcr.io/nodvard/deck", "version": "0.6.0"}


# --- Art der Installation und Ort der Datei ------------------------------------------------


def test_kind_comes_from_the_file_and_defaults_to_image(tmp_path):
    assert _settings(_info(tmp_path, {"version": "0.13.0", "kind": "native"})).install_kind == "native"
    assert _settings(_info(tmp_path, {"version": "0.13.0"})).install_kind == "image"
    assert _settings(tmp_path / "fehlt.json").install_kind == "image"


@pytest.mark.parametrize("kind", ["Native", "docker", "", 5, None])
def test_unknown_kind_in_the_file_counts_as_image(tmp_path, kind):
    path = _info(tmp_path, {"version": "0.13.0", "kind": kind})
    assert "kind" not in image_info.read(path)
    assert _settings(path).install_kind == "image"


def test_kind_variable_beats_the_file(tmp_path, monkeypatch):
    path = _info(tmp_path, {"kind": "native"})
    monkeypatch.setenv("NODVARD_DECK_INSTALL_KIND", "image")
    assert _settings(path).install_kind == "image"
    monkeypatch.setenv("NODVARD_DECK_INSTALL_KIND", " ")
    assert _settings(path).install_kind == "native"


def test_unknown_kind_variable_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("NODVARD_DECK_INSTALL_KIND", "systemd")
    with pytest.raises(ValueError):
        _settings(tmp_path / "fehlt.json")


def test_path_of_the_file_comes_from_the_variable(tmp_path, monkeypatch):
    path = _info(tmp_path, {"image": "ghcr.io/nodvard/deck", "version": "0.13.0", "kind": "native"})
    monkeypatch.setenv("NODVARD_DECK_IMAGE_INFO_PATH", str(path))
    s = Settings()
    assert s.image_info_path == path and s.install_kind == "native" and s.build == "0.13.0"


def test_path_of_the_file_comes_from_the_dotenv_file(tmp_path):
    path = _info(tmp_path, {"version": "0.13.0", "kind": "native"})
    env_file = tmp_path / "deck.env"
    env_file.write_text(f"NODVARD_DECK_IMAGE_INFO_PATH={path}\n", encoding="utf-8")
    s = Settings(_env_file=str(env_file))
    assert s.image_info_path == path and s.install_kind == "native" and s.build == "0.13.0"


@pytest.mark.parametrize("value", ["install-info.json", "./install-info.json", "opt/install-info.json"])
def test_relative_path_of_the_file_is_refused(monkeypatch, value):
    monkeypatch.setenv("NODVARD_DECK_IMAGE_INFO_PATH", value)
    with pytest.raises(ValueError, match="absoluter Pfad"):
        Settings()


def test_empty_path_variable_keeps_the_default(monkeypatch):
    monkeypatch.setenv("NODVARD_DECK_IMAGE_INFO_PATH", "")
    assert Settings().image_info_path == image_info.PATH


def test_write_stores_the_kind(tmp_path):
    target = tmp_path / "install-info.json"
    assert image_info.write(target, image=None, version="0.13.0", kind="native")
    assert image_info.read(target) == {"version": "0.13.0", "kind": "native"}
    with pytest.raises(ValueError):
        image_info.write(target, image=None, version="0.13.0", kind="docker")


def test_main_never_writes_a_kind(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE", "ghcr.io/nodvard/deck")
    monkeypatch.setenv("KIND", "nat\nive")
    target = tmp_path / "image-info.json"
    assert image_info.main([str(target)]) == 0
    assert image_info.read(target) == {"image": "ghcr.io/nodvard/deck"}


@pytest.mark.skipif(sys.platform != "win32", reason="Laufwerkspfade gibt es nur unter Windows")
def test_absolute_windows_path_is_accepted(tmp_path):
    assert Settings(image_info_path=tmp_path / "image-info.json").image_info_path == tmp_path / "image-info.json"
    assert Settings(image_info_path=str(tmp_path / "image-info.json")).image_info_path == tmp_path / "image-info.json"


def test_drive_path_counts_as_absolute_where_the_system_says_so(monkeypatch):
    from pathlib import PureWindowsPath

    monkeypatch.setattr(config, "Path", PureWindowsPath)
    assert str(Settings(image_info_path="C:\\deck\\image-info.json").image_info_path).endswith("image-info.json")
    with pytest.raises(ValueError, match="absoluter Pfad"):
        Settings(image_info_path="deck\\image-info.json")
