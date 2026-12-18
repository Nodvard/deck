"""Fehlersuche (deutsch und englisch) deckt die sieben Dienste-Module mit belegten Meldungen ab."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS = REPO_ROOT / "docs"
EXTENSIONS = REPO_ROOT / "extensions"

SERVICE_MODULES = (
    (28, "pihole", "Pi-hole"),
    (29, "plex", "Plex"),
    (30, "jellyfin", "Jellyfin"),
    (31, "qbittorrent", "qBittorrent"),
    (32, "uptime-kuma", "Uptime Kuma"),
    (33, "home-assistant", "Home Assistant"),
    (34, "vaultwarden", "Vaultwarden"),
)


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _sections(path: Path) -> dict[int, tuple[str, str]]:
    text = path.read_text(encoding="utf-8")
    matches = list(re.finditer(r"^## (\d+)\. (.+)$", text, flags=re.MULTILINE))
    sections: dict[int, tuple[str, str]] = {}
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections[int(match.group(1))] = (match.group(2).strip(), text[start:end].strip())
    return sections


def _source_strings(slug: str) -> list[str]:
    src_dir = EXTENSIONS / slug / "src"
    assert src_dir.is_dir(), f"Quellordner fehlt: {src_dir}"
    strings: list[str] = []
    for py_file in sorted(src_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                strings.append(_collapse(node.value))
            elif isinstance(node, ast.JoinedStr):
                chunk: list[str] = []
                for part in node.values:
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        chunk.append(part.value)
                    elif chunk:
                        strings.append(_collapse("".join(chunk)))
                        chunk.clear()
                if chunk:
                    strings.append(_collapse("".join(chunk)))
    return strings


@pytest.mark.parametrize(
    ("guide", "fields"),
    [
        ("FEHLERSUCHE.md", ("Symptom", "Ursache", "Lösung")),
        ("en/TROUBLESHOOTING.md", ("Symptom", "Cause", "Solution")),
    ],
    ids=["deutsch", "englisch"],
)
@pytest.mark.parametrize(("number", "slug", "name"), SERVICE_MODULES, ids=[m[1] for m in SERVICE_MODULES])
def test_service_module_has_troubleshooting_entry(
    guide: str, fields: tuple[str, str, str], number: int, slug: str, name: str
):
    sections = _sections(DOCS / guide)
    assert number in sections, f"{guide}: Eintrag {number} für {name} fehlt"
    heading, body = sections[number]
    assert name in heading, f"{guide}: Überschrift {number} nennt {name} nicht: {heading}"
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    assert len(lines) == 3, f"{guide}: Eintrag {number} ({slug}) erwartet 3 Zeilen, hat {len(lines)}"
    for line, field in zip(lines, fields, strict=True):
        prefix = f"* **{field}:** "
        assert line.startswith(prefix), f"{guide}: Eintrag {number} erwartet {prefix!r}, hat {line[:40]!r}"
        assert line.removeprefix(prefix).strip()


@pytest.mark.parametrize(("number", "slug", "name"), SERVICE_MODULES, ids=[m[1] for m in SERVICE_MODULES])
def test_german_quoted_messages_exist_in_module_source(number: int, slug: str, name: str):
    sections = _sections(DOCS / "FEHLERSUCHE.md")
    assert number in sections, f"FEHLERSUCHE.md: Eintrag {number} für {name} fehlt"
    _, body = sections[number]
    quotes = [_collapse(quote) for quote in re.findall(r"„([^“]+)“", body)]
    assert quotes, f"FEHLERSUCHE.md: Eintrag {number} ({name}) zitiert keine Meldung in „…“"
    sources = _source_strings(slug)
    for quote in quotes:
        assert any(quote in source for source in sources), (
            f"FEHLERSUCHE.md: Eintrag {number} ({name}) zitiert „{quote}“, im Quelltext von {slug} nicht gefunden"
        )
