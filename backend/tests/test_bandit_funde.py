"""Funde von Bandit (mittel und hoch): behoben oder an der Stelle als Fehlalarm begründet."""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCES = [ROOT / "backend" / "src", ROOT / "sdk" / "python" / "nodvard_sdk", ROOT / "deploy" / "updater"]
SOURCES += sorted((ROOT / "extensions").glob("*/src"))
SCRIPTS_SRC = ROOT / "extensions" / "scripts" / "src"
COMPOSE_LOADER_FILE = "extensions/docker/src/nodvard_deck_ext_docker/git_fetch.py"


@pytest.fixture
def scripts_ext(monkeypatch):
    """Die Erweiterung ist kein installiertes Paket: Pfad nur für diesen Test setzen und die Module danach vergessen."""
    monkeypatch.syspath_prepend(str(SCRIPTS_SRC))
    import nodvard_deck_ext_scripts

    yield nodvard_deck_ext_scripts
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_scripts"):
            del sys.modules[name]


def _nosec_lines() -> list[tuple[str, int, str]]:
    found = []
    for base in SOURCES:
        for path in base.rglob("*.py"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"#\s*nosec\b", line):
                    found.append((path.relative_to(ROOT).as_posix(), number, line))
    return found


def _allowed_codes(path: str, line: str) -> set[str]:
    allowed = {"B104", "B108"}
    if path == COMPOSE_LOADER_FILE and "Loader=_ComposeLoader" in line:
        allowed |= {"B506"}  # genau diese Stelle, siehe test_compose_loader_is_a_safe_loader
    return allowed


def test_every_nosec_names_the_check_and_only_the_known_false_alarms():
    # Ein `# nosec` ohne Kennung schaltet alle Prüfungen der Zeile ab; erlaubt sind nur die begründeten Fehlalarme.
    found = _nosec_lines()
    assert found, "die Fehlalarme sind markiert"
    for path, number, line in found:
        codes = re.findall(r"#\s*nosec\s+(B\d{3}(?:\s*,\s*B\d{3})*)", line)
        assert codes, f"{path}:{number}: nosec ohne Kennung"
        assert set(re.findall(r"B\d{3}", codes[0])) <= _allowed_codes(path, line), f"{path}:{number}: {line.strip()}"


def test_b506_exception_applies_only_to_the_full_path_of_the_compose_loader():
    line = "return yaml.load(text.decode(), Loader=_ComposeLoader)  # nosec B506 - SafeLoader"
    assert "B506" in _allowed_codes(COMPOSE_LOADER_FILE, line)
    assert "B506" not in _allowed_codes("extensions/other/src/pkg/git_fetch.py", line)
    assert "B506" not in _allowed_codes(COMPOSE_LOADER_FILE, "return yaml.load(text)  # nosec B506")


@pytest.mark.parametrize(
    "filename, marker, code",
    [
        ("container_to_stack.py", "if host_ip in (", "B104"),
        ("new_stack.py", "_SHARED_ROOTS =", "B108"),
        ("git_fetch.py", "return yaml.load(text.decode", "B506"),
    ],
)
def test_docker_comparison_values_have_documented_bandit_exceptions(filename, marker, code):
    path = ROOT / "extensions" / "docker" / "src" / "nodvard_deck_ext_docker" / filename
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip().startswith(marker)]
    assert len(lines) == 1
    assert re.search(rf"#\s*nosec\s+{code}\s+-\s+\S", lines[0]), f"{path}: begründete Ausnahme fehlt"


@pytest.mark.parametrize(
    "path, marker",
    [
        ("extensions/shield/src/nodvard_deck_ext_shield/antivirus.py", '"/tmp", "/var/tmp", "/dev/shm", "/run",'),
        ("extensions/terminal/src/nodvard_deck_ext_terminal/__init__.py", 'places = ["/tmp"]'),
    ],
)
def test_tmp_paths_have_documented_bandit_exceptions(path, marker):
    lines = [line for line in (ROOT / path).read_text(encoding="utf-8").splitlines() if line.strip().startswith(marker)]
    assert len(lines) == 1
    assert re.search(r"#\s*nosec\s+B108\s+-\s+\S", lines[0]), f"{path}: begründete Ausnahme fehlt"


def test_compose_loader_is_a_safe_loader(monkeypatch):
    # Begründung der Ausnahme B506 in git_fetch.py: Der Loader baut nur Daten, keine Objekte.
    import yaml

    monkeypatch.syspath_prepend(str(ROOT / "extensions" / "docker" / "src"))
    from nodvard_deck_ext_docker.git_fetch import _ComposeLoader

    assert issubclass(_ComposeLoader, yaml.SafeLoader)


def test_the_rescue_page_listens_only_locally_without_an_address():
    from nodvard_deck import rescue

    assert rescue.build_parser().parse_args([]).host == "127.0.0.1"
    assert rescue.build_parser().parse_args(["--host", "0.0.0.0"]).host == "0.0.0.0"


def test_draft_ids_of_scripts_stay_the_same(scripts_ext):
    # `usedforsecurity=False` ändert nichts am Wert: vorhandene Entwürfe behalten ihre Kennung.
    fingerprint = "host-a|apt upgrade"
    expected = "auto-" + hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:10]
    assert scripts_ext._draft_id_for(fingerprint) == expected
