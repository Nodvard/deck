"""Abnahmelisten für Nginx Proxy Manager, Uptime Kuma und Home Assistant."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = REPO_ROOT / "docs" / "abnahme"
EN_README = REPO_ROOT / "docs" / "en" / "abnahme" / "README.md"

CHECKLISTS = (
    ("ABNAHME-NPM.md", "npm"),
    ("ABNAHME-UPTIME-KUMA.md", "uptime-kuma"),
    ("ABNAHME-HOME-ASSISTANT.md", "home-assistant"),
)

CORE_TEXT_SOURCES = {
    ("home-assistant", "Verbindung funktioniert."): REPO_ROOT / "backend/src/nodvard_deck/services/extension_test.py",
}

TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "leere Einrichtung": ("nicht eingerichtet", "Jetzt einrichten"),
    "falscher Zugang": ("Anmeldung fehlgeschlagen",),
    "nicht erreichbar": ("nicht erreichbar",),
    "Zeitüberschreitung": ("Zeitüberschreitung",),
    "selbstsigniertes Zertifikat": ("Selbstsigniertes Zertifikat erlauben", "net.outbound.insecure_tls"),
    "Neustart": ("Neustart",),
    "Recht": ("hosts.read", "extensions.manage"),
}

_STEP_RE = re.compile(r"^### (\d+)\.\s+\S", re.MULTILINE)
_STEP_PARTS = (
    ("Schritt", re.compile(r"^\*\s+\*\*Schritt:\*\*", re.MULTILINE)),
    ("Erwartetes Verhalten", re.compile(r"^\*\s+\*\*Erwartetes Verhalten:\*\*", re.MULTILINE)),
    ("Fehlerfall", re.compile(r"^\*\s+\*\*Fehlerfall:\*\*", re.MULTILINE)),
)
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_SOURCE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx"})
_FILENAME_RE = re.compile(r"^[\w.-]+\.(?:ya?ml|json|toml|md|py|tsx?|sh|conf|log)$")
_NUMBER_RE = re.compile(r"^[\d.,:/\s%°C+-]+(?:ms|MB|GB|TB|Std\.|Min\.|Tage?n?)?$")
_PLACEHOLDER_RE = re.compile(r"<[^>\s]+>|\.\.\.|example\.(?:com|org|net|invalid)")


def _module_source(ext: str) -> str:
    base = REPO_ROOT / "extensions" / ext
    chunks: list[str] = []
    for folder in (base / "src", base / "frontend" / "src"):
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*")):
            if not path.is_file() or path.suffix not in _SOURCE_SUFFIXES:
                continue
            if path.name.endswith(".test.tsx") or path.name.endswith(".test.ts"):
                continue
            chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


def _is_non_ui_token(token: str) -> bool:
    stripped = token.strip()
    return bool(
        _FILENAME_RE.fullmatch(stripped)
        or _NUMBER_RE.fullmatch(stripped)
        or _PLACEHOLDER_RE.search(stripped)
    )


@pytest.mark.parametrize(("filename", "_ext"), CHECKLISTS)
def test_checklist_exists(filename: str, _ext: str) -> None:
    path = DOCS_DIR / filename
    assert path.is_file(), f"Abnahmeliste fehlt: {path}"


@pytest.mark.parametrize(("filename", "_ext"), CHECKLISTS)
def test_checklist_has_numbered_steps_with_all_three_lines(filename: str, _ext: str) -> None:
    text = (DOCS_DIR / filename).read_text(encoding="utf-8")
    matches = list(_STEP_RE.finditer(text))
    assert len(matches) >= 8, f"{filename}: mindestens 8 Schritte erwartet, gefunden: {len(matches)}"
    numbers = [int(match.group(1)) for match in matches]
    assert numbers == list(range(1, len(matches) + 1)), f"{filename}: Nummerierung lückenhaft: {numbers}"
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end() : end]
        for label, pattern in _STEP_PARTS:
            assert pattern.search(body), f"{filename}, Schritt {numbers[index]}: Zeile '{label}' fehlt"


@pytest.mark.parametrize(("filename", "_ext"), CHECKLISTS)
def test_checklist_covers_required_topics(filename: str, _ext: str) -> None:
    normalized = " ".join((DOCS_DIR / filename).read_text(encoding="utf-8").split())
    for topic, keywords in TOPIC_KEYWORDS.items():
        for word in keywords:
            assert word in normalized, f"{filename}: Thema '{topic}' fehlt (Stichwort '{word}')"


def test_npm_checklist_covers_actions_address_check_and_certwatch() -> None:
    normalized = " ".join((DOCS_DIR / "ABNAHME-NPM.md").read_text(encoding="utf-8").split())
    for word in ("hosts.execute", "Adress-Check", "cert-watch"):
        assert word in normalized, f"ABNAHME-NPM.md: Stichwort '{word}' fehlt"


@pytest.mark.parametrize(("filename", "ext"), CHECKLISTS)
def test_backticked_ui_texts_exist_in_module_source(filename: str, ext: str) -> None:
    text = (DOCS_DIR / filename).read_text(encoding="utf-8")
    source = _module_source(ext)
    assert source, f"Kein Quelltext für Erweiterung '{ext}' gefunden"
    missing = []
    for token in dict.fromkeys(_BACKTICK_RE.findall(text)):
        if _is_non_ui_token(token) or token in source:
            continue
        core_source = CORE_TEXT_SOURCES.get((ext, token))
        if core_source is None or token not in core_source.read_text(encoding="utf-8"):
            missing.append(token)
    assert not missing, f"{filename}: Backtick-Texte für '{ext}' fehlen im Quelltext: {missing}"


def test_english_readme_lists_all_three_checklists() -> None:
    text = EN_README.read_text(encoding="utf-8")
    for filename, _ext in CHECKLISTS:
        assert filename in text, f"{filename} fehlt in {EN_README}"
