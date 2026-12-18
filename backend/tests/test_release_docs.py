"""Changelog, Doku-Übersicht und englische Versionshinweise passen zur aktuellen Version."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from nodvard_deck import changelog
from nodvard_deck.version import __version__

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS = REPO_ROOT / "docs"
NOTES_DE = DOCS / "release-notes" / f"{__version__}.md"
NOTES_EN = DOCS / "en" / "release-notes" / f"{__version__}.md"


def _read(path: Path) -> str:
    assert path.is_file(), f"Datei fehlt: {path.relative_to(REPO_ROOT)}"
    return path.read_text(encoding="utf-8")


def _german_part(text: str) -> str:
    # Die deutsche Datei darf am Ende eine eingeklappte englische Kurzfassung tragen.
    return text.split("<details>", 1)[0]


def _points(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("- ")]


def _sections(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("### ")]


def test_changelog_has_section_for_current_version():
    text = _read(REPO_ROOT / "CHANGELOG.md")
    parts = re.split(r"^## \[", text, flags=re.MULTILINE)
    section = next((part for part in parts if part.startswith(f"{__version__}]")), None)
    assert section is not None, f"CHANGELOG.md hat keinen Abschnitt [{__version__}]"
    released = tomllib.loads(_read(changelog.CHANGELOG_DIR / "versions" / f"{__version__}.toml"))["date"]
    assert str(released) in section.splitlines()[0], f"Abschnitt [{__version__}] nennt nicht das Datum {released}"
    assert _points(section), f"Abschnitt [{__version__}] ist leer"
    assert parts[1].startswith("Unreleased]") and parts[2].startswith(f"{__version__}]")


def test_docs_index_links_current_release_notes():
    rows = [line for line in _read(DOCS / "README.md").splitlines() if "release-notes/" in line]
    assert len(rows) == 1
    current = [
        row for row in rows
        if row.startswith(f"| [en/release-notes/{__version__}.md](en/release-notes/{__version__}.md)")
    ]
    assert len(current) == 1, f"docs/README.md führt die Versionshinweise {__version__} nicht als aktuelle Zeile"
    assert f"](release-notes/{__version__}.md)" in current[0]
    assert f"Release notes {__version__}" in current[0]


def test_english_release_notes_cover_the_german_ones():
    german = _german_part(_read(NOTES_DE))
    english = _read(NOTES_EN)
    assert english.startswith(f"# Nodvard Deck {__version__}")
    assert len(_sections(english)) == len(_sections(german))
    assert len(_points(english)) >= 0.8 * len(_points(german)), (
        f"Englische Hinweise {__version__}: {len(_points(english))} Punkte, deutsche {len(_points(german))}"
    )
    assert len(english) >= 0.6 * len(german)
    assert "–" not in english and "—" not in english


@pytest.mark.parametrize(
    ("guide", "intro", "row"),
    [
        ("FEHLERSUCHE.md", r"Nachfolgend sind (\d+) häufige Probleme", r"Die (\d+) häufigsten Probleme"),
        ("en/TROUBLESHOOTING.md", r"Below are (\d+) frequent issues", r"Troubleshooting: (\d+) frequent problems"),
    ],
    ids=["deutsch", "englisch"],
)
def test_troubleshooting_counts_match_and_name_no_phone_app(guide, intro, row):
    text = _read(DOCS / guide)
    numbers = [int(number) for number in re.findall(r"^## (\d+)\. ", text, flags=re.MULTILINE)]
    assert numbers == list(range(1, len(numbers) + 1))
    assert int(re.search(intro, text).group(1)) == len(numbers)
    assert re.findall(row, _read(DOCS / "README.md")) == [str(len(numbers))]
    # Eine eigene Handy-App ist nicht veröffentlicht, die Fehlersuche darf kein App-Update empfehlen.
    assert not re.search(r"Smartphone-App|App-Fassung|mobilen App|mobile application|app builds", text, flags=re.IGNORECASE)


@pytest.mark.parametrize(
    ("path", "heading", "origin"),
    [
        ("18-SHIELD.md", "## CVE-Abgleich und", "aus dem Heimnetz"),
        ("en/SHIELD.md", "## CVE matching and", "from the home network"),
    ],
    ids=["deutsch", "englisch"],
)
def test_shield_guide_says_where_the_external_check_runs(path, heading, origin):
    text = _read(DOCS / path)
    line = next(line for line in text.splitlines() if line.startswith(heading))
    assert origin in line
    assert "Prüfung von außen" not in text


def test_release_notes_do_not_announce_a_check_from_outside():
    for path in (NOTES_DE, NOTES_EN):
        for line in _read(path).splitlines():
            if re.search(r"Außenprüfung|Prüfung von außen|Externe Prüfung|external check", line, flags=re.IGNORECASE):
                assert re.search(r"Heimnetz|home network", line), f"{path.name}: {line[:80]}"


@pytest.mark.parametrize(("path", "marker", "startup", "mounts"), [
    ("docs/release-notes/0.15.0.md", "Eigener Docker-Datenordner", "Datenordner beim Start", "Pfade und Einhängepunkte"),
    ("docs/en/release-notes/0.15.0.md", "Custom Docker data directory", "startup data directory", "existing mount points"),
    ("docs/release-notes/dock-0.15.0.md", "Dock verwendet", "Datenordner beim Start", "Pfade und Einhängepunkte"),
    ("CHANGELOG.md", "Docker uses", "startup data directory", "existing mount points"),
    (None, "`NODVARD_DECK_DATA_DIR`", "Datenordner beim Start", "Pfade und Einhängepunkte"),
], ids=["deck-de", "deck-en", "dock", "changelog", "in-app"])
def test_release_0150_explains_separate_docker_data_paths(path, marker, startup, mounts):
    if path is None:
        release = changelog.read_release(changelog.CHANGELOG_DIR / "versions" / "0.15.0.toml")
        points = [entry.text for entry in release.entries]
    else:
        text = _read(REPO_ROOT / path)
        if path == "CHANGELOG.md":
            text = text.split("## [0.15.0]", 1)[1].split("## [", 1)[0]
        points = _points(text)
    point, = (line for line in points if marker in line)
    for setting in ("DATA_DIR", "DATABASE_URL", "MASTER_KEY_PATH", "VAULT_KEYRING_PATH", "JWT_SECRET_PATH"):
        assert f"`NODVARD_DECK_{setting}`" in point
    assert startup in point
    assert "`/app/data`" in point
    assert mounts in point


def test_release_0150_limits_legacy_env_refusal_to_missing_effective_replacements():
    release = changelog.read_release(changelog.CHANGELOG_DIR / "versions" / "0.15.0.toml")
    entry, = (entry for entry in release.entries if "Notseite" in entry.text and "Anmeldegeheimnis" in entry.text)
    assert "ohne wirksamen Ersatz" in entry.text
    assert "automatisch gesetzte Pfade" in entry.text


@pytest.mark.parametrize(("path", "topic"), [
    ("docs/release-notes/0.15.0.md", "**Proxmox-Gäste in Shield.**"),
    ("docs/en/release-notes/0.15.0.md", "**Proxmox guests in Shield.**"),
    ("CHANGELOG.md", "Shield lists Proxmox guests"),
    (None, "Proxmox-Gasts mit eigenem SSH-Zugang"),
], ids=["deck-de", "deck-en", "changelog", "in-app"])
def test_release_0150_names_the_snapshot_update_action(path, topic):
    if path is None:
        release = changelog.read_release(changelog.CHANGELOG_DIR / "versions" / "0.15.0.toml")
        points = [entry.text for entry in release.entries]
    else:
        points = _points(_read(REPO_ROOT / path))
    point, = (line for line in points if topic in line)
    assert "Mit Snapshot aktualisieren" in point


@pytest.mark.parametrize(("language", "topic", "condition"), [
    ("", "Proxmox-Gäste in Shield", "der jüngste relevante Lauf fehlgeschlagen ist und einen gespeicherten Snapshot-Eintrag hat"),
    ("en", "Proxmox guests in Shield", "the latest relevant run failed and has a saved snapshot entry"),
], ids=["deutsch", "englisch"])
def test_release_0150_explains_when_shield_offers_snapshot_discard(language, topic, condition):
    text = _read(DOCS / language / "release-notes" / "0.15.0.md")
    point, = (line for line in _points(text) if line.startswith(f"- **{topic}.**"))
    assert condition in point


def test_dock_release_0150_only_shows_its_features():
    deck, dock = (
        next(release for release in changelog.load_changelog(edition=edition).versions if release.version == "0.15.0")
        for edition in ("deck", "dock")
    )
    deck_text = "\n".join(entry.text for entry in deck.entries)
    dock_text = "\n".join(entry.text for entry in dock.entries)
    dock_notes = _read(DOCS / "release-notes" / "dock-0.15.0.md")
    for marker in (
        "Ollama", "Beispieldaten für Proxmox", "echter Backup-Jobs", "Proxmox-Auslastungskachel",
        "Shield-Verlauf", "Freshclam", "Shield-Wochenbericht", "Node.js-Botvorlagen", "Nextcloud-Kachel",
        "Pelican-Abbild", "Voraussetzungenliste", "Server-Kennzahl", "Module mit freiem Netzzugang",
    ):
        assert marker in deck_text
        assert marker not in dock_text
        assert marker not in dock_notes
    for marker in ("Neustart-Regel", "Portainer", "NODVARD_DECK_DATA_DIR", "Tabellen"):
        assert marker in dock_text
        assert marker in dock_notes
    for text in (deck_text, dock_text):
        assert "Die alten Namen der Einstellungen aus der Zeit vor Nodvard Deck werden nicht mehr gelesen." in text
    for text in (deck_text, dock_text, dock_notes):
        assert "Protokollexporte und Wiederherstellungscodes" in text
    assert "Testversion der Handy-App" in deck_text
    assert "Testversion der Handy-App" not in dock_text
    assert "Testversion der Handy-App" not in dock_notes
    assert "Die Startseite zeigt" in deck_text
    assert "Die Startseite zeigt" not in dock_text


def test_dock_release_0152_excludes_replacing_proxmox_credentials():
    deck, dock = (
        next(release for release in changelog.load_changelog(edition=edition).versions if release.version == "0.15.2")
        for edition in ("deck", "dock")
    )
    prefix = "Wer Proxmox VE mit Passwort verbindet"
    entry, = (entry for entry in deck.entries if entry.text.startswith(prefix))
    assert entry.bereich == "proxmox"
    assert not any(entry.text.startswith(prefix) for entry in dock.entries)
    assert prefix not in _read(DOCS / "release-notes" / "dock-0.15.2.md")


def test_dock_release_0152_notes_use_a_dock_title():
    release = changelog.read_release(changelog.CHANGELOG_DIR / "versions" / "0.15.2.toml")
    paragraphs = _read(DOCS / "release-notes" / "dock-0.15.2.md").split("\n\n")
    assert paragraphs[2] == "Korrekturen für Dock-Oberfläche und Sicherheit"
    assert release.title not in paragraphs


@pytest.mark.parametrize(("language", "heading", "proposal", "action"), [
    ("", "Was du tun musst", "Offene Git-Einspielvorschläge", "erstelle sie nach dem Update erneut"),
    ("en", "What you need to do", "Open Git apply proposals", "recreate them after updating"),
], ids=["deutsch", "englisch"])
def test_release_0153_explains_how_to_continue_open_git_proposals(language, heading, proposal, action):
    notes = _read(DOCS / language / "release-notes" / "0.15.3.md")
    steps = notes.split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]
    point, = (line for line in _points(steps) if proposal in line)
    assert action in point


def _release_0153_notes(path):
    text = _read(REPO_ROOT / path)
    if path == "CHANGELOG.md":
        return text.split("## [0.15.3]", 1)[1].split("## [", 1)[0]
    return text


@pytest.mark.parametrize(("path", "skipped", "findings", "error"), [
    ("docs/release-notes/0.15.3.md", "überspringt übergroße", "verwertbare Funde", "ohne Funde meldet Shield als Fehler"),
    ("docs/en/release-notes/0.15.3.md", "skips oversized", "keeps usable findings", "reports an error if an incomplete check has no findings"),
    ("CHANGELOG.md", "skips oversized", "keeps usable findings", "reports an error if an incomplete check has no findings"),
], ids=["deck-de", "deck-en", "changelog"])
def test_release_0153_explains_partial_ubuntu_cve_checks(path, skipped, findings, error):
    points = _points(_release_0153_notes(path))
    point, = (line for line in points if "Shield" in line and "CVE" in line)
    assert all(detail in point for detail in (skipped, findings, error))


@pytest.mark.parametrize(("path", "linewise", "controls", "cut"), [
    ("docs/release-notes/0.15.3.md", "zeilenweise", "Steuerzeichen", "gekürzten Zeilen"),
    ("docs/en/release-notes/0.15.3.md", "one line at a time", "control characters", "truncated lines"),
    ("CHANGELOG.md", "one line at a time", "control characters", "truncated lines"),
], ids=["deck-de", "deck-en", "changelog"])
def test_release_0153_explains_the_scope_of_bot_log_redaction(path, linewise, controls, cut):
    points = _points(_release_0153_notes(path))
    point, = (line for line in points if "Bot" in line or "bot live log" in line)
    assert all(detail in point for detail in (linewise, controls, cut))


@pytest.mark.parametrize("path,topic,server,ssh", [
    ("docs/release-notes/0.15.2.md", "**Shield-Schnellscans.**",
     "vom Server gemeldeten Zeitlimit bleiben die mitgelieferten Funde",
     "Bleibt die SSH-Antwort aus, bleiben nur Ergebnisse und Hinweise aus vorherigen Scanabschnitten erhalten"),
    ("docs/en/release-notes/0.15.2.md", "**Shield quick scans.**",
     "If the server reports a scan timeout, Shield shows the returned findings",
     "If no SSH response arrives, only results and warnings from earlier scan sections are kept"),
    ("CHANGELOG.md", "Shield quick scans get more time",
     "If the server reports a scan timeout, Shield shows the returned findings",
     "If no SSH response arrives, only results and warnings from earlier scan sections are kept"),
    (None, "Shield-Schnellscans haben mehr Zeit",
     "vom Server gemeldeten Zeitlimit bleiben die mitgelieferten Funde",
     "Bleibt die SSH-Antwort aus, bleiben nur Ergebnisse und Hinweise aus vorherigen Scanabschnitten erhalten"),
], ids=["deck-de", "deck-en", "changelog", "in-app"])
def test_release_0152_describes_which_quick_scan_results_survive_a_timeout(path, topic, server, ssh):
    if path is None:
        release = changelog.read_release(changelog.CHANGELOG_DIR / "versions" / "0.15.2.toml")
        points = [entry.text for entry in release.entries]
    else:
        text = _read(REPO_ROOT / path)
        if path == "CHANGELOG.md":
            text = text.split("## [0.15.2]", 1)[1].split("## [", 1)[0]
        points = [line.removeprefix("- ") for line in _points(text)]
    point, = (point for point in points if point.startswith(topic))
    assert server in point and ssh in point


@pytest.mark.parametrize("language", ["", "en"])
def test_full_sudo_removal_guide_accepts_both_checksum_details(language):
    text = _read(DOCS / language / "release-notes" / "0.12.0.md")
    assert "Eigene sudo-Regel … vorhanden" in text
