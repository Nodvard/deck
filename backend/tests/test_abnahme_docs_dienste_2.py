"""Prüft die Abnahmelisten für Jellyfin, qBittorrent und Vaultwarden."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ABNAHME_DIR = ROOT / "docs" / "abnahme"
EN_README = ROOT / "docs" / "en" / "abnahme" / "README.md"

MODULES = [
    ("jellyfin", "ABNAHME-JELLYFIN.md"),
    ("qbittorrent", "ABNAHME-QBITTORRENT.md"),
    ("vaultwarden", "ABNAHME-VAULTWARDEN.md"),
]

TOPICS = (
    ("leere Einrichtung", r"nicht eingerichtet"),
    ("falscher Zugang", r"falscher zugang|abgelehnt"),
    ("nicht erreichbar", r"nicht erreichbar"),
    ("Zeitüberschreitung", r"zeitüberschreitung"),
    ("Neustart", r"neustart"),
    ("Recht", r"leserecht"),
)


def _sections(text: str) -> list[tuple[int, str]]:
    matches = list(re.finditer(r"^###\s+(\d+)\.\s+.*$", text, re.MULTILINE))
    sections: list[tuple[int, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append((int(match.group(1)), text[match.end():end]))
    return sections


def _module_source(module: str) -> str:
    ext_dir = ROOT / "extensions" / module
    parts: list[str] = []
    for base in (ext_dir / "src", ext_dir / "frontend" / "src"):
        if not base.is_dir():
            continue
        for file in sorted(base.rglob("*")):
            if not file.is_file():
                continue
            if file.name.endswith((".test.tsx", ".test.ts")):
                continue
            if file.suffix not in {".py", ".ts", ".tsx"}:
                continue
            parts.append(file.read_text(encoding="utf-8"))
    return "\n".join(parts)


@pytest.mark.parametrize(("module", "filename"), MODULES)
def test_checklist_exists(module: str, filename: str) -> None:
    path = ABNAHME_DIR / filename
    assert path.is_file(), f"Abnahmeliste für {module} fehlt: {path}"


@pytest.mark.parametrize(("module", "filename"), MODULES)
def test_checklist_steps_numbered_and_structured(module: str, filename: str) -> None:
    text = (ABNAHME_DIR / filename).read_text(encoding="utf-8")
    sections = _sections(text)
    numbers = [num for num, _ in sections]
    assert len(numbers) >= 8, f"{filename} hat weniger als 8 Schritte"
    assert numbers == list(range(1, len(numbers) + 1)), f"{filename}: Nummerierung nicht lückenlos ({numbers})"
    for num, body in sections:
        assert "**Schritt:**" in body, f"{filename} Schritt {num}: Schritt fehlt"
        assert "**Erwartetes Verhalten:**" in body, f"{filename} Schritt {num}: Erwartetes Verhalten fehlt"
        assert "**Fehlerfall:**" in body, f"{filename} Schritt {num}: Fehlerfall fehlt"


@pytest.mark.parametrize(("module", "filename"), MODULES)
def test_checklist_covers_required_topics(module: str, filename: str) -> None:
    raw = (ABNAHME_DIR / filename).read_text(encoding="utf-8")
    normalized = " ".join(raw.lower().split())
    for topic, pattern in TOPICS:
        assert re.search(pattern, normalized), f"{filename}: Thema {topic} fehlt"


@pytest.mark.parametrize(("module", "filename"), MODULES)
def test_backtick_ui_texts_exist_in_module_source(module: str, filename: str) -> None:
    raw = (ABNAHME_DIR / filename).read_text(encoding="utf-8")
    without_fences = re.sub(r"```.*?```", "", raw, flags=re.DOTALL)
    tokens = re.findall(r"`([^`\n]+)`", without_fences)
    assert tokens, f"{filename}: keine Texte in Backticks gefunden"
    source = _module_source(module)
    missing = [token for token in dict.fromkeys(tokens) if token not in source]
    assert not missing, f"{filename}: Texte nicht im Quelltext von {module}: {missing}"


def test_english_readme_lists_all_three_checklists() -> None:
    readme = EN_README.read_text(encoding="utf-8")
    for _, filename in MODULES:
        assert filename in readme, f"{filename} fehlt in docs/en/abnahme/README.md"


def test_english_readme_lists_twelve_jellyfin_titles() -> None:
    readme = EN_README.read_text(encoding="utf-8")
    entry = re.search(r"^\* .*ABNAHME-JELLYFIN\.md\):\n([^\n]+)", readme, re.MULTILINE)
    assert entry is not None
    assert "up to twelve recently added titles" in entry[1]


def test_jellyfin_checklist_documents_the_latest_routes_in_order() -> None:
    text = (ABNAHME_DIR / "ABNAHME-JELLYFIN.md").read_text(encoding="utf-8")
    latest = dict(_sections(text))[6]
    expected = next(line for line in latest.splitlines() if "**Erwartetes Verhalten:**" in line)
    routes = re.findall(r"GET (/[\w/{}]+)", expected)
    assert routes == ["/Users", "/Library/MediaFolders", "/Items/Latest", "/Users/{userId}/Items/Latest", "/Items"]


def test_english_readme_keeps_all_service_checklists() -> None:
    readme = EN_README.read_text(encoding="utf-8")
    assert not re.search(r"^(<{7}|={7}|>{7})", readme, re.MULTILINE)
    links = re.findall(r"^\* \[[^\]]+\]\(../../abnahme/([^)]+)\):$", readme, re.MULTILINE)
    for filename in (
        "ABNAHME-JELLYFIN.md",
        "ABNAHME-QBITTORRENT.md",
        "ABNAHME-VAULTWARDEN.md",
        "ABNAHME-HOME-ASSISTANT.md",
        "ABNAHME-NPM.md",
        "ABNAHME-UPTIME-KUMA.md",
    ):
        assert links.count(filename) == 1, f"{filename} muss genau einmal verlinkt sein"
