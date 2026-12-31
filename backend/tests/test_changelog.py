"""Änderungsprotokoll: Laden, Prüfen und Versionsnummern im Gleichschritt."""

from __future__ import annotations

import json
import logging
import re
import shutil
import tomllib
from pathlib import Path

import pytest
from nodvard_deck import __version__, changelog
from nodvard_deck.changelog import ChangelogError

REPO_ROOT = Path(__file__).resolve().parents[2]

ENTRY = '[[entries]]\nkind = "neu"\ntext = "Etwas ist neu."\n'


def _version_file(root: Path, version: str, body: str = ENTRY, *, date: str = "2026-10-01", extra: str = "") -> Path:
    path = root / "versions" / f"{version}.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'version = "{version}"\ndate = "{date}"\n{extra}\n{body}', encoding="utf-8")
    return path


def _fragment(root: Path, name: str, body: str = ENTRY) -> Path:
    path = root / "unreleased" / f"{name}.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _entries(edition="deck"):
    loaded = changelog.load_changelog(edition=edition)
    return [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]


@pytest.fixture(params=[False, True], ids=["unreleased", "released"])
def changelog_state(request, tmp_path, monkeypatch):
    for folder in ("versions", "unreleased"):
        shutil.copytree(changelog.CHANGELOG_DIR / folder, tmp_path / folder)
    if request.param:
        fragments = sorted((tmp_path / "unreleased").glob("*.toml"))
        if fragments:
            body = "\n".join(path.read_text(encoding="utf-8") for path in fragments)
            _version_file(tmp_path, "1000.0.0", body)
            for path in fragments:
                path.unlink()
    monkeypatch.setattr(changelog, "CHANGELOG_DIR", tmp_path)


# --- Die mitgelieferten Daten ---------------------------------------------------------


def test_shipped_files_are_all_valid():
    """Streng geprueft (das Laden selbst waere nachsichtig): ein Tippfehler in einer
    Datei faellt hier in der CI auf statt erst als stiller Eintrag, der im Dashboard fehlt."""
    for path in sorted((changelog.CHANGELOG_DIR / "versions").glob("*.toml")):
        changelog.read_release(path)
    for path in sorted((changelog.CHANGELOG_DIR / "unreleased").glob("*.toml")):
        changelog.read_fragment(path)
    loaded = changelog.load_changelog()
    assert loaded.versions, "es muss mindestens eine Version geben"
    assert len(loaded.versions) == len(list((changelog.CHANGELOG_DIR / "versions").glob("*.toml")))


def test_shield_hardening_rollback_is_described_as_an_attempt(changelog_state):
    entry, = (entry for entry in _entries() if entry.text.startswith("Shield erkennt root-Zugänge und Container"))
    assert entry.bereich == "shield"
    assert "versucht Deck, die SSH-Härtung zurückzunehmen" in entry.text
    assert "nimmt Deck die SSH-Härtung sofort zurück" not in entry.text


def test_shield_awk_independence_is_limited_to_the_uid_check(changelog_state):
    entry, = (entry for entry in _entries() if entry.text.startswith("Nach dem Entfernen einer Ordnerausnahme"))
    assert entry.bereich == "shield"
    assert "Die UID-Prüfung funktioniert auch auf Servern ohne awk." in entry.text
    assert "Die SSH-Härtung benötigt weiterhin awk." in entry.text
    assert "Root-Aktionen funktionieren auch auf Servern ohne awk" not in entry.text


@pytest.mark.parametrize("edition", ["deck", "dock"])
def test_settings_labels_are_listed_for_both_editions(edition):
    assert any("Farbschema" in entry.text and "Prioritäten" in entry.text for entry in _entries(edition))


@pytest.mark.parametrize(("bereich", "words"), [
    ("docker", ("Container-Liste", "Karten", "Aktionen")),
    ("kern", ("Einstellungsleiste", "Statusabzeichen im Protokoll")),
])
def test_narrow_window_fixes_are_listed_in_dock(bereich, words):
    matches = [
        entry for entry in _entries("dock")
        if entry.kind == "behoben" and all(word in entry.text for word in words)
    ]
    assert matches, f"Dock-Eintrag fehlt: {', '.join(words)}"
    entry, = matches
    assert entry.bereich == bereich


def test_ntfy_qr_code_fix_is_documented():
    assert any(
        entry.kind == "behoben" and entry.bereich == "ntfy"
        and all(word in entry.text for word in ("QR-Code", "Themenadresse", "iPhone-Kamera", "#28"))
        for entry in _entries()
    )


def test_short_setup_command_is_listed_as_a_core_fix():
    entries = _entries()
    lines, = (
        entry for entry in entries
        if entry.text.startswith("Der Einrichtungsbefehl verwendet kurze Zeilen")
    )
    short, = (entry for entry in entries if entry != lines and "#23" in entry.text)
    for entry in (lines, short):
        assert entry.kind == "behoben" and entry.bereich == "kern"
    assert all(text in lines.text for text in ("Proxmox", "PuTTY", "#23"))
    assert all(text in short.text for text in ("kurze Zeile", "Prüfsumme", "Ohne Verbindung zu Nodvard Deck", "gemeldet von Fantasenf"))


@pytest.mark.parametrize(("edition", "listed"), [("deck", True), ("dock", False)])
def test_update_grant_lifetime_is_listed_as_a_security_change(changelog_state, edition, listed):
    assert any(
        entry.kind == "sicherheit"
        and all(word in entry.text for word in ("Deck-Updates", "90 Tage", "365 Tagen", "Ablauf gültig"))
        for entry in _entries(edition)
    ) is listed


def test_docker_stack_backup_and_port_lookups_are_documented(changelog_state):
    entries = [entry.text for entry in _entries("dock") if entry.bereich == "docker" and entry.kind == "behoben"]
    assert any("Images holen" in text and "Sicherung" in text for text in entries)
    assert any(
        all(part in text for part in ("Portabfragen", "Übersicht", "nicht abrufbar", "Docker-Seite"))
        for text in entries
    )


def test_docker_oci_manifest_hint_is_documented(changelog_state):
    entries = _entries()
    assert any(
        entry.kind == "behoben"
        and all(word in entry.text for word in ("Image-Updates", "OCI", "Docker-CLI", "Buildx"))
        for entry in entries
    )


def test_shield_original_path_locale_fix_is_documented(changelog_state):
    entries = _entries()
    assert any(
        entry.kind == "behoben"
        and all(word in entry.text for word in ("Shield-Helfer", "Originaldateien", "Serversprache", "Version 38"))
        for entry in entries
    )


def test_release_0153_has_one_shield_helper_setup_instruction():
    release = changelog.read_release(changelog.CHANGELOG_DIR / "versions" / "0.15.3.toml")
    shield = [entry.text for entry in release.entries if entry.bereich == "shield"]
    assert re.findall(r"Shield-Helfer (\d+)", "\n".join(shield)) == ["44"]
    instruction, = (text for text in shield if "Einrichtungsbefehl" in text and "nur sudo" in text)
    assert "Shield-Helfer 44" in instruction and "erneut" in instruction and "Prüfsumme" in instruction


@pytest.mark.parametrize("published_detail", [
    "Programme unter Debian auch bei unterschiedlichen Pfaden",
    "Eine unvollständige Prüfung ohne Funde meldet Shield als Fehler",
    "Der Paketabgleich blockiert andere Ubuntu-Prüfungen nicht mehr",
    "Bei Root-Anmeldung erkennt Deck fehlende oder veraltete Shield-Hilfsskripte auch bei farbiger Ausgabe",
], ids=["paketpfade", "cve-teilabdeckung", "ubuntu-cve", "ssh-haertung"])
def test_release_0153_shield_fixes_are_no_longer_unreleased(published_detail):
    loaded = changelog.load_changelog()
    release = next(release for release in loaded.versions if release.version == "0.15.3")
    assert any(published_detail in entry.text for entry in release.entries)
    assert all(published_detail not in entry.text for entry in loaded.unreleased)


def test_shield_ubuntu_archive_note_names_the_fallback_conditions(changelog_state):
    entry, = (entry for entry in _entries() if "älteren Archiv mit geprüfter Integrität" in entry.text)
    assert entry.bereich == "shield"
    fallback = entry.text.split("älteren Archiv mit geprüfter Integrität", 1)[0]
    assert "Scheitert ein Neuabruf" in fallback
    assert "Integrität des neuen Archivs wegen eines Archivlimits nicht vollständig prüfen" in fallback


def test_shield_quarantine_helper_version_is_documented():
    manifest = tomllib.loads((REPO_ROOT / "extensions/shield/extension.toml").read_text(encoding="utf-8"))
    version = manifest["extension"]["root_helper"]["version"]
    assert any(
        entry.kind == "behoben" and entry.bereich == "shield" and f"Shield-Helfer {version}" in entry.text
        for entry in _entries()
    )


@pytest.mark.parametrize("version", [42, 44])
def test_shield_helper_setup_note_covers_sudo_only_accounts(changelog_state, version):
    entry, = (entry for entry in _entries() if entry.text.startswith(f"Für den Shield-Helfer {version} "))
    assert entry.kind == "behoben" and entry.bereich == "shield"
    assert all(word in entry.text for word in ("Einrichtungsbefehl", "erneut", "nur sudo für den Shield-Helfer"))
    assert "laufenden Update-Abfragen" in entry.text and "Prüfsumme des mitgelieferten Helfers" in entry.text


def test_setup_note_uses_the_bundled_helper_version_once(changelog_state):
    manifest = tomllib.loads((REPO_ROOT / "extensions/shield/extension.toml").read_text(encoding="utf-8"))
    version = manifest["extension"]["root_helper"]["version"]
    [entry] = [entry for entry in _entries() if entry.bereich == "shield"
               and f"Shield-Helfer {version} " in entry.text and "nur sudo für den Shield-Helfer" in entry.text]
    assert entry.kind == "behoben"
    assert all(word in entry.text for word in ("Einrichtungsbefehl", "erneut"))


def test_folder_exclusion_notes_are_patch_fixes_only_for_shield():
    prefixes = (
        "Bei manuell gestarteten Scan-Jobs prüft Shield",
        "Bei „Ordner ausnehmen“",
        "Der Shield-Helfer 40 legt ausgetauschte und zurückgebliebene Ordner getrennt ab",
    )
    notes = _entries()
    entries = []
    for prefix in prefixes:
        entry, = (entry for entry in notes if entry.text.startswith(prefix))
        entries.append(entry)
    assert all(entry.kind in {"behoben", "sicherheit"} and entry.bereich == "shield" for entry in entries)
    assert any(entry.kind == "behoben" and "Pfad" in entry.text and "ändern" in entry.text for entry in entries)
    assert not any("Backup-Jobs" in entry.text for entry in entries)
    assert changelog.filter_entries(tuple(entries), "dock") == ()


def test_backup_job_permission_fix_has_its_own_notes():
    entry, = (entry for entry in _entries() if entry.text.startswith("Backup-Jobs lassen sich"))
    assert entry.kind == "behoben" and entry.bereich == "backups"
    assert "Backup-Jobs" in entry.text and "Einstellungen" in entry.text
    assert changelog.filter_entries((entry,), "dock") == ()


def test_action_caller_permission_fix_is_documented():
    entry, = (entry for entry in _entries() if entry.text.startswith("Aktionsvorschläge prüfen die Rechte"))
    assert entry.kind == "behoben" and entry.bereich == "kern"
    assert "aktuell angemeldeten Kontos" in entry.text and "Rechte der Erweiterung" in entry.text


def test_unreleased_fragments_have_no_audit_numbers():
    for path in (changelog.CHANGELOG_DIR / "unreleased").glob("*.toml"):
        content = path.name + "\n" + path.read_text(encoding="utf-8")
        assert not re.search(r"\bbefund[-_ ]*\d+\b", content, re.IGNORECASE), path.name


def test_unreleased_fragments_have_one_to_three_entries():
    for path in (changelog.CHANGELOG_DIR / "unreleased").glob("*.toml"):
        assert 1 <= len(changelog.read_fragment(path)) <= 3, path.name


@pytest.mark.parametrize("kind,words", [
    ("behoben", ("Shield ordnet bestätigte Paket-Updates", "Neustartbefehl")),
    ("behoben", ("Ein bereits laufender Detailabruf", "Token-Erneuerungen", "Statusfilter")),
    ("sicherheit", ("Nach einem Kontowechsel", "ursprüngliche Anmeldung", "Sammelverwerfen")),
    ("sicherheit", ("fortgesetzter Shield-Updates", "Fehlerkennung", "Vertrauliche Serverausgaben")),
    ("behoben", ("Nach Fristablauf fragt Shield", "zweiten Abfrage", "Datenbanksperre")),
    ("behoben", ("Nach einer verlorenen Freigabeantwort", "30 Sekunden", "übrigen Freigaben")),
    ("behoben", ("Paketnachprüfung ins Zeitlimit", "zwei aufeinanderfolgende Meldungen")),
])
def test_shield_update_notes_keep_recovery_and_approval_details(kind, words, changelog_state):
    entries = _entries()
    assert any(entry.kind == kind and all(word in entry.text for word in words) for entry in entries)


def test_ubuntu_cve_cache_is_listed_as_an_improvement():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    matches = [entry for entry in entries if "Ubuntu-Sicherheitsdaten" in entry.text and "einmal" in entry.text]
    assert len(matches) == 1
    assert matches[0].kind == "verbessert"


def test_shield_scan_abort_notes_are_only_listed_in_deck():
    prefixes = (
        "Scan-Abbrüche nennen einen bestätigten",
        "Der Echtzeit-Wächter berücksichtigt nach einem Update weiterhin ältere Neustart-Abbrüche",
        "Updates und Härtungs-Audits erhalten nach einem Deck-Neustart",
    )
    for edition, expected_count in (("deck", 3), ("dock", 0)):
        loaded = changelog.load_changelog(edition=edition)
        entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
        assert sum(entry.text.startswith(prefixes) for entry in entries) == expected_count


def _repeated_entries(root: Path) -> list[str]:
    published = {(e.kind, e.text): r.version for r in map(changelog.read_release, sorted((root / "versions").glob("*.toml")))
                 for e in r.entries}
    return [
        f"{path.name} (schon in {published[(e.kind, e.text)]})"
        for path in sorted((root / "unreleased").glob("*.toml"))
        for e in changelog.read_fragment(path)
        if (e.kind, e.text) in published
    ]


def test_no_unreleased_entry_repeats_a_published_one():
    assert _repeated_entries(changelog.CHANGELOG_DIR) == []


def test_sudo_setup_note_describes_the_connection_check():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    assert any("Prüfsumme" in entry.text and "sudo" in entry.text for entry in entries)
    assert not any("ohne ausdrückliche Auswahl" in entry.text and "sudo" in entry.text for entry in entries)


def test_repeated_entry_is_found(tmp_path):
    _version_file(tmp_path, "0.14.3")
    _fragment(tmp_path, "patch-vom-release-zweig")
    _fragment(tmp_path, "anderer-eintrag", ENTRY.replace("Etwas ist neu.", "Etwas anderes."))
    assert _repeated_entries(tmp_path) == ["patch-vom-release-zweig.toml (schon in 0.14.3)"]


def test_fragment_names_have_no_review_labels():
    for path in (changelog.CHANGELOG_DIR / "unreleased").glob("*.toml"):
        assert "befund" not in path.stem.lower(), path.name


def test_all_versions_are_strictly_descending_and_unique():
    versions = [r.version for r in changelog.load_changelog().versions]
    keys = [changelog.parse_version(v) for v in versions]
    assert keys == sorted(set(keys), reverse=True)


def test_git_network_policy_is_documented_once():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    texts = [entry.text for entry in entries if entry.kind == "sicherheit" and "Git" in entry.text
             and ("Adresse" in entry.text or "Proxy" in entry.text)]
    assert texts == [
        (
            "Stacks aus Git: Nodvard Deck prüft vor dem Holen, wohin der Name des Git-Servers wirklich zeigt, "
            "und verbindet sich nur mit genau dieser Adresse. Deck selbst und die internen Dienste von Cloud-Anbietern "
            "sind immer gesperrt."
        ),
        (
            "Läuft Nodvard Deck über einen Proxy (HTTPS_PROXY), holt es aus Git nur noch von Adressen aus Zahlen, "
            "weil der Proxy einen Namen selbst nachschlägt. Einen Git-Server mit Namen trägst du unter NO_PROXY ein, "
            "dann verbindet sich Deck direkt."
        ),
    ]


@pytest.mark.parametrize("text,name", [
    ("SFTP-Lesezugriffe erlauben", "deck-ssh-freigaben.toml"),
    ("Deck und die Notseite verlangen beim Einbinden", "fix-fremde-inhalte.toml"),
])
def test_unreleased_security_fragments_have_descriptive_names(text, name):
    for path in (changelog.CHANGELOG_DIR / "unreleased").glob("*.toml"):
        if text in path.read_text(encoding="utf-8"):
            assert path.name == name


def test_ssh_release_notes_explain_the_approval_limit():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    entry = next(entry for entry in entries if "SFTP-Lesezugriffe erlauben" in entry.text)
    assert "keine Sicherheitsgrenze" in entry.text
    assert "geplante Jobs" in entry.text
    assert any("Für Erweiterungsautoren:" in entry.text and "Freigabekontext" in entry.text for entry in entries)


def test_files_view_improvements_are_documented():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    assert any(
        entry.kind == "verbessert"
        and 695 in entry.prs
        and all(word in entry.text for word in ("Dateiansicht", "Link", "Ordnersymbole"))
        for entry in entries
    )


def test_unreleased_fragments_have_no_review_numbers():
    for path in (changelog.CHANGELOG_DIR / "unreleased").glob("*.toml"):
        assert not re.search(r"befund[\s-]*\d+", path.stem, re.IGNORECASE), path.name
        for entry in changelog.read_fragment(path):
            assert not re.search(r"befund[\s-]*\d+", entry.text, re.IGNORECASE), path.name


def test_documentation_fragments_do_not_replace_each_other(tmp_path):
    texts = ("Dock erklärt den ersten Start.", "Dock erklärt das Sichern.")
    for name, text in zip(("a-start", "b-sicherung"), texts, strict=True):
        _fragment(tmp_path, name, f'[[entries]]\nkind = "dokumentation"\ntext = "{text}"\n')
    entries = changelog.load_changelog(tmp_path).unreleased
    assert entries == tuple(changelog.Entry("dokumentation", text, ()) for text in texts)


def test_security_notice_retry_is_limited_to_missing_delivery():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    texts = [entry.text for entry in entries if 589 in entry.prs and entry.text.startswith("Sicherheitsupdates werden")]
    assert texts == [
        (
            "Sicherheitsupdates werden bei der nächsten Suche erneut gemeldet, wenn weder eine In-App-Meldung gespeichert "
            "noch eine Meldung erfolgreich über einen Meldungskanal zugestellt wurde."
        )
    ]


def test_extension_permissions_note_describes_changes_to_the_own_list():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    assert [(entry.kind, entry.text) for entry in entries if 692 in entry.prs] == [
        (
            "sicherheit",
            (
                "Ändert eine Erweiterung nach dem Laden ihre eigene Liste erlaubter Rechte, erhält sie dadurch "
                "keine zusätzlichen Rechte oder Hinweise auf fremde Geheimnisse."
            ),
        )
    ]


def test_git_queries_explain_waiting_across_stacks_and_servers():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    texts = [entry.text for entry in entries if 688 in entry.prs and entry.text.startswith("Git-Abfragen")]
    assert texts == [
        (
            "Git-Abfragen für Stacks laufen nacheinander. Antwortet ein Git-Server langsam, "
            "warten auch Abfragen für andere Stacks und Server."
        )
    ]


def test_pagination_errors_are_listed_as_bug_fix():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    fixes = [entry for entry in entries if 685 in entry.prs]
    assert len(fixes) == 1
    assert fixes[0].kind == "behoben"


def test_version_numbers_never_drift():
    """`version.py`, neueste Versionsdatei, `pyproject.toml` und `package.json` (samt
    Lockfile) nennen dieselbe Version. Das Release-Skript hebt alle zusammen an --
    von Hand vergessene Stellen fallen hier auf."""
    newest = changelog.load_changelog().latest
    pyproject = tomllib.loads((REPO_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8"))
    package = json.loads((REPO_ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((REPO_ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    assert newest is not None
    assert __version__ == newest
    assert pyproject["project"]["version"] == newest
    assert package["version"] == newest
    assert lock["version"] == newest
    assert lock["packages"][""]["version"] == newest


def test_changelog_files_are_declared_as_package_data():
    """Ohne diese Zeilen fehlen die Dateien im Wheel, und damit im Docker-Image
    (`pip install ./backend` ist nicht editierbar)."""
    pyproject = tomllib.loads((REPO_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = pyproject["tool"]["setuptools"]["package-data"]
    patterns = package_data["nodvard_deck.changelog"]
    assert "versions/*.toml" in patterns
    assert "unreleased/*.toml" in patterns
    assert (
        any(Path("editions.toml").match(pattern) for pattern in patterns)
        or any(Path("changelog/editions.toml").match(pattern) for pattern in package_data.get("nodvard_deck", ()))
    )


# --- Versionsnummern ------------------------------------------------------------------


def test_parse_version_is_numeric():
    assert changelog.parse_version("0.10.2") == (0, 10, 2)
    assert changelog.parse_version("0.10.0") > changelog.parse_version("0.9.0")
    for bad in ("1.2", "1.2.3.4", "01.2.3", "a.b.c", "v1.2.3", "1.2.3-rc1", "", None, 5):
        with pytest.raises(ChangelogError):
            changelog.parse_version(bad)


def test_versions_sorted_numerically_not_alphabetically(tmp_path):
    for version in ("0.9.0", "0.10.0", "0.2.0", "1.0.0"):
        _version_file(tmp_path, version)
    assert [r.version for r in changelog.load_changelog(tmp_path).versions] == ["1.0.0", "0.10.0", "0.9.0", "0.2.0"]
    assert changelog.load_changelog(tmp_path).latest == "1.0.0"


# --- Laden ----------------------------------------------------------------------------


def test_load_reads_release_fields(tmp_path):
    body = (
        '[[entries]]\nkind = "sicherheit"\ntext = "  Lücke geschlossen.  "\nprs = [17, 13]\n\n'
        '[[entries]]\nkind = "behoben"\ntext = "Zweiter Eintrag."\n'
    )
    _version_file(tmp_path, "0.5.0", body, extra='title = "Ein Titel"')
    release = changelog.load_changelog(tmp_path).versions[0]
    assert (release.version, release.date, release.title) == ("0.5.0", "2026-10-01", "Ein Titel")
    assert release.entries == (
        changelog.Entry("sicherheit", "Lücke geschlossen.", (17, 13)),
        changelog.Entry("behoben", "Zweiter Eintrag.", ()),
    )


def test_title_is_optional_and_toml_dates_are_accepted(tmp_path):
    path = tmp_path / "versions" / "0.5.0.toml"
    path.parent.mkdir(parents=True)
    path.write_text(f'version = "0.5.0"\ndate = 2026-10-01\n\n{ENTRY}', encoding="utf-8")
    release = changelog.load_changelog(tmp_path).versions[0]
    assert (release.date, release.title) == ("2026-10-01", None)


def test_unreleased_fragments_are_merged_in_file_name_order(tmp_path):
    _fragment(tmp_path, "b-zweiter", '[[entries]]\nkind = "behoben"\ntext = "B."\n')
    _fragment(tmp_path, "a-erster", '[[entries]]\nkind = "neu"\ntext = "A1."\n\n[[entries]]\nkind = "neu"\ntext = "A2."\n')
    (tmp_path / "unreleased" / "README.md").write_text("# kein Eintrag\n", encoding="utf-8")
    assert [e.text for e in changelog.load_changelog(tmp_path).unreleased] == ["A1.", "A2.", "B."]


def test_missing_folders_give_an_empty_changelog(tmp_path):
    loaded = changelog.load_changelog(tmp_path / "gibt-es-nicht")
    assert (loaded.versions, loaded.unreleased, loaded.latest) == ((), (), None)


@pytest.mark.parametrize("released", [False, True], ids=["unreleased", "released"])
def test_documentation_fragment_is_valid_and_loaded(tmp_path, released):
    body = '[[entries]]\nkind = "dokumentation"\ntext = "Dock-Anleitungen ergänzt."\n'
    path = _fragment(tmp_path, "dock-doku", body)
    expected = (changelog.Entry("dokumentation", "Dock-Anleitungen ergänzt.", ()),)
    assert changelog.read_fragment(path) == expected
    if released:
        _version_file(tmp_path, "0.1.0", body)
        path.unlink()
    loaded = changelog.load_changelog(tmp_path)
    if released:
        assert loaded.unreleased == ()
        assert loaded.versions[0].entries == expected
    else:
        assert loaded.unreleased == expected


@pytest.mark.parametrize(
    "content, reason",
    [
        ('version = "0.5.0"\ndate = "2026-10-01"\n', "es fehlen"),  # keine Eintraege
        ('version = "0.5"\ndate = "2026-10-01"\n' + ENTRY, "Versionsnummer"),
        ('version = "0.5.0"\ndate = "1.10.2026"\n' + ENTRY, "Datum"),
        ('version = "0.5.0"\ndate = "2026-13-45"\n' + ENTRY, "Datum"),
        ('version = "0.5.0"\ndate = 2026-10-01T12:00:00\n' + ENTRY, "Uhrzeit"),
        ('version = "0.5.0"\ndate = "2026-10-01"\ntitel = "x"\n' + ENTRY, "unbekannte Felder"),
        ('version = "0.5.0"\ndate = "2026-10-01"\ntitle = ""\n' + ENTRY, "title"),
        ('version = "0.5.0"\ndate = "2026-10-01"\n[[entries]]\nkind = "neuigkeit"\ntext = "x"\n', "kind"),
        ('version = "0.5.0"\ndate = "2026-10-01"\n[[entries]]\nkind = "neu"\ntext = "   "\n', "text"),
        ('version = "0.5.0"\ndate = "2026-10-01"\n[[entries]]\nkind = "neu"\ntext = "a\\nb"\n', "Zeilenumbr"),
        ('version = "0.5.0"\ndate = "2026-10-01"\n[[entries]]\nkind = "neu"\ntext = "x"\npr = [1]\n', "unbekannte Felder"),
        ('version = "0.5.0"\ndate = "2026-10-01"\n[[entries]]\nkind = "neu"\ntext = "x"\nprs = [true]\n', "prs"),
        ('version = "0.5.0"\ndate = "2026-10-01"\n[[entries]]\nkind = "neu"\ntext = "x"\nprs = ["45"]\n', "prs"),
        ('version = "0.5.0"\ndate = "2026-10-01"\n[[entries]]\nkind = "neu"\ntext = "x"\nprs = [0]\n', "prs"),
        ("das ist kein toml ][", "0.5.0.toml"),
    ],
)
def test_invalid_release_is_rejected_strictly_and_skipped_when_loading(tmp_path, caplog, content, reason):
    good = _version_file(tmp_path, "0.4.0")
    bad = tmp_path / "versions" / "0.5.0.toml"
    bad.write_text(content, encoding="utf-8")
    with pytest.raises(ChangelogError, match=reason):
        changelog.read_release(bad)
    with caplog.at_level(logging.WARNING, logger="nodvard_deck.changelog"):
        loaded = changelog.load_changelog(tmp_path)
    assert [r.version for r in loaded.versions] == ["0.4.0"]  # die gute Datei bleibt
    assert good.exists()
    assert "0.5.0.toml" in caplog.text


def test_file_name_must_match_version(tmp_path, caplog):
    path = _version_file(tmp_path, "0.5.0")
    path.rename(path.with_name("0.6.0.toml"))
    with pytest.raises(ChangelogError, match="Dateiname"):
        changelog.read_release(tmp_path / "versions" / "0.6.0.toml")
    with caplog.at_level(logging.WARNING, logger="nodvard_deck.changelog"):
        assert changelog.load_changelog(tmp_path).versions == ()


def test_unreadable_file_is_skipped(tmp_path, caplog):
    _version_file(tmp_path, "0.4.0")
    (tmp_path / "versions" / "0.5.0.toml").write_bytes(b"\xff\xfe\x00 kein utf-8")
    with caplog.at_level(logging.WARNING, logger="nodvard_deck.changelog"):
        assert [r.version for r in changelog.load_changelog(tmp_path).versions] == ["0.4.0"]


def test_invalid_fragment_is_skipped_but_others_stay(tmp_path, caplog):
    _fragment(tmp_path, "gut")
    _fragment(tmp_path, "kaputt", '[[entries]]\nkind = "kaputt"\ntext = "x"\n')
    _fragment(tmp_path, "mit-version", 'version = "0.5.0"\n' + ENTRY)
    with caplog.at_level(logging.WARNING, logger="nodvard_deck.changelog"):
        loaded = changelog.load_changelog(tmp_path)
    assert [e.text for e in loaded.unreleased] == ["Etwas ist neu."]
    assert "kaputt.toml" in caplog.text and "mit-version.toml" in caplog.text
    with pytest.raises(ChangelogError, match="nur \\[\\[entries\\]\\]"):
        changelog.read_fragment(tmp_path / "unreleased" / "mit-version.toml")


def test_get_changelog_is_cached_until_cleared(tmp_path, monkeypatch):
    monkeypatch.setattr(changelog, "CHANGELOG_DIR", tmp_path)
    changelog.clear_cache()
    try:
        _version_file(tmp_path, "0.1.0")
        assert changelog.get_changelog().latest == "0.1.0"
        _version_file(tmp_path, "0.2.0")
        assert changelog.get_changelog().latest == "0.1.0"  # gecacht
        changelog.clear_cache()
        assert changelog.get_changelog().latest == "0.2.0"
    finally:
        changelog.clear_cache()


@pytest.mark.parametrize("bereich", ["kern", "docker", "stacks-git", "image-updates", "proxmox", "home-assistant"])
def test_entry_accepts_an_optional_area(bereich):
    entry, = changelog.parse_entries([{"kind": "neu", "text": "Änderung.", "bereich": bereich}])
    assert entry.bereich == bereich


@pytest.mark.parametrize("bereich", [None, "", "Docker", " docker", "docker ", "a\nb", [], 42, True])
def test_invalid_area_is_rejected(bereich):
    with pytest.raises(ChangelogError, match="bereich"):
        changelog.parse_entries([{"kind": "neu", "text": "Änderung.", "bereich": bereich}])


def test_dock_filters_releases_and_fragments_and_keeps_unscoped_entries(tmp_path):
    body = ENTRY + "".join(
        f'[[entries]]\nkind = "verbessert"\ntext = "{bereich}."\nbereich = "{bereich}"\n'
        for bereich in ("kern", "docker", "stacks-git", "image-updates", "proxmox", "documents", "shield", "files")
    )
    _version_file(tmp_path, "0.5.0", body)
    _version_file(tmp_path, "0.6.0", ENTRY + 'bereich = "proxmox"\n')
    _fragment(tmp_path, "bereiche", body)
    deck = changelog.load_changelog(tmp_path)
    dock = changelog.load_changelog(tmp_path, edition="dock")
    expected = ["Etwas ist neu.", "kern.", "docker.", "stacks-git.", "image-updates."]
    assert [e.text for e in dock.unreleased] == expected
    assert [r.version for r in dock.versions] == ["0.5.0"]
    assert [e.text for e in dock.versions[0].entries] == expected
    assert len(deck.unreleased) == 9
    assert [r.version for r in deck.versions] == ["0.6.0", "0.5.0"]
    assert len(deck.versions[1].entries) == 9


def test_area_filter_uses_declared_editions(monkeypatch):
    monkeypatch.setattr(changelog, "EDITION_BEREICHE", {"test": frozenset({"kern"})})
    entries = (
        changelog.Entry("neu", "Allgemein."),
        changelog.Entry("neu", "Kern.", bereich="kern"),
        changelog.Entry("neu", "Modul.", bereich="docker"),
    )
    assert changelog.filter_entries(entries, "test") == entries[:2]
    assert changelog.filter_entries(entries, "deck") == entries


def test_dock_area_entries_are_visible_in_dock(tmp_path):
    _fragment(tmp_path, "dock-fix", '[[entries]]\nkind = "behoben"\nbereich = "dock"\ntext = "Dock-Text bereinigt."\n')
    dock = changelog.load_changelog(tmp_path, edition="dock")
    assert [entry.text for entry in dock.unreleased] == ["Dock-Text bereinigt."]


def test_cache_separates_editions(tmp_path, monkeypatch):
    _fragment(tmp_path, "module", ENTRY + 'bereich = "proxmox"\n')
    monkeypatch.setattr(changelog, "CHANGELOG_DIR", tmp_path)
    changelog.clear_cache()
    try:
        for edition in ("deck", "dock", "deck", "dock"):
            assert len(changelog.get_changelog(edition).unreleased) == (0 if edition == "dock" else 1)
    finally:
        changelog.clear_cache()


@pytest.mark.parametrize("prefix", [
    "Beim Umschalten mit `pi_switch.sh` gehen vorhandene Namensserver",
    "Die Anmeldung an NPMplus funktioniert auch dann",
    "Nodvard Deck erneuert kurz gültige NPMplus-Sitzungen nicht mehr vor jedem Abruf",
    "Unvollständige oder unlesbare Ergebnisse der Paketprüfung ersetzen nicht mehr",
    "Gegen Fehlalarme durch mitgelieferte Pentest-Werkzeuge",
])
def test_fix_notes_describe_the_corrected_behavior(prefix, changelog_state):
    entry, = [entry for entry in _entries() if entry.text.startswith(prefix)]
    assert entry.kind == "behoben"


def test_deep_scan_time_limit_is_listed_as_a_fix(changelog_state):
    """Lange Tiefenscans brachen nach 4 Stunden ab; das einstellbare Zeitlimit behebt das und darf deshalb in einen Patch."""
    entry, = [entry for entry in _entries() if entry.text.startswith("Lange Tiefenscans brachen nach 4 Stunden ab")]
    assert entry.kind == "behoben"
    assert entry.bereich == "shield"
    assert "1 bis 168 Stunden" in entry.text


def test_command_palette_app_selection_note_has_a_descriptive_name(changelog_state):
    entry, = [entry for entry in _entries() if entry.text.startswith("Bei mehrdeutigen App-Treffern")]
    names = [
        path.name
        for path in (changelog.CHANGELOG_DIR / "unreleased").glob("*.toml")
        if entry in changelog.read_fragment(path)
    ]
    assert names == (["befehlspalette-app-auswahl.toml"] if entry in changelog.load_changelog().unreleased else [])


def test_module_fixes_are_only_in_editions_with_the_modules(changelog_state):
    notes = ("Der Nginx Proxy Manager meldet", "Dienstwarnungen berücksichtigen")
    deck = _entries("deck")
    dock = _entries("dock")
    for text in notes:
        assert any(text in entry.text for entry in deck)
        assert all(text not in entry.text for entry in dock)


def test_shield_notes_are_not_shown_in_dock(changelog_state):
    def is_shield_note(entry):
        return entry.bereich == "shield" or "Shield" in entry.text or "ClamAV" in entry.text

    entries = [
        entry
        for path in (changelog.CHANGELOG_DIR / "unreleased").glob("*.toml")
        for entry in changelog.read_fragment(path)
        if is_shield_note(entry)
    ]
    releases = {release.version: release for release in changelog.load_changelog().versions}
    for version in ("0.15.1", "0.15.2"):
        shield = [entry for entry in releases[version].entries if is_shield_note(entry)]
        assert shield, version
        entries.extend(shield)
    dock = _entries("dock")
    for entry in entries:
        assert entry.bereich == "shield", entry.text
        assert entry not in dock, entry.text


def test_unplanned_restart_notes_are_only_listed_in_deck(changelog_state):
    deck, dock = _entries("deck"), _entries("dock")
    for text in ("meldet ungeplante Neustarts", "automatische Neustarts durch Shield"):
        assert any(text in entry.text for entry in deck), text
        assert not any(text in entry.text for entry in dock), text


def test_shield_restart_note_requires_a_saved_confirmation(changelog_state):
    entry, = [entry for entry in _entries() if "automatische neustarts durch shield" in entry.text.lower()]
    assert "sobald Shield die Bestätigung des Servers gespeichert hat" in entry.text


@pytest.mark.parametrize("prefix", [
    "Die Pfeiltasten",
    "Nach einer verlorenen oder unvollständigen Freigabeantwort",
    "Nach einem Kontowechsel",
    "Nach einer verlorenen Freigabeantwort",
    "Beim Wechsel des Statusfilters",
])
def test_general_notes_remain_visible_in_dock(prefix, changelog_state):
    entry, = [entry for entry in _entries() if entry.text.startswith(prefix)]
    assert entry.bereich is None
    assert entry in _entries("dock")


def test_readme_documentation_note_is_visible_in_dock(changelog_state):
    entry, = [entry for entry in _entries() if entry.text.startswith("README und Dokumentation")]
    assert entry.kind == "dokumentation"
    assert entry in _entries("dock")


def test_scan_output_permissions_are_scoped_separately_from_general_run_permissions(changelog_state):
    entries = _entries()
    scan, = [entry for entry in entries if "Rohausgabe von Virenscans" in entry.text]
    assert scan.kind == "sicherheit"
    assert scan.bereich == "shield"
    dock = _entries("dock")
    assert scan not in dock
    general, = [entry for entry in entries if entry.text.startswith("Fehlertexte und Ausgaben von Läufen")]
    assert general in dock
    assert "Dateiübertragungen" in general.text


def test_shield_helper_update_instruction_matches_the_bundled_helper(changelog_state):
    entries = _entries()
    helper = REPO_ROOT / "extensions" / "shield" / "root-helper" / "shield-root.sh"
    version = re.search(r"^HELPER_VERSION=(\d+)$", helper.read_text(encoding="utf-8"), re.MULTILINE).group(1)
    instruction, = [entry for entry in entries if "Server-Einrichtungsbefehl" in entry.text]
    assert instruction.kind == "behoben"
    assert instruction.bereich == "shield"
    named = re.search(r"mitgelieferten Hilfsskripts (\d+)", instruction.text).group(1)
    assert f"Version {named} zu aktualisieren" in instruction.text
    # Solange der Eintrag offen ist, nennt er den mitgelieferten Helfer; veröffentlicht bleibt er bei seiner Version.
    if instruction in changelog.load_changelog().unreleased:
        assert named == version
    else:
        assert int(named) <= int(version)
    assert "sudo" in instruction.text and "Prüfsumme" in instruction.text
    old_helper, = [entry for entry in entries if re.search(r"(?:Hilfsskript|Root-Helfer) 31\b", entry.text)]
    assert old_helper == instruction
    assert "auch zum Abfragen laufender Updates nicht mehr angenommen" in instruction.text
    assert not any("die Ausnahme für laufende Update-Abfragen bleibt erhalten" in entry.text for entry in entries)


def _shield_ssh_hardening_setup_note():
    entry, = (entry for entry in _entries()
              if entry.text.startswith("Für den Shield-Helfer ") and "ältere Version" in entry.text)
    return entry


def test_shield_helper_needs_setup_even_with_helper_44(changelog_state):
    entry = _shield_ssh_hardening_setup_note()
    assert int(re.match(r"Für den Shield-Helfer (\d+) ", entry.text).group(1)) > 44
    assert entry.kind == "behoben" and entry.bereich == "shield"
    assert all(word in entry.text for word in ("Einrichtungsbefehl", "erneut", "nur sudo für den Shield-Helfer"))
    assert "und eine ältere Version eingerichtet ist" in entry.text


def test_shield_ssh_hardening_note_names_the_bundled_helper(changelog_state):
    manifest = tomllib.loads((REPO_ROOT / "extensions/shield/extension.toml").read_text(encoding="utf-8"))
    entry = _shield_ssh_hardening_setup_note()
    helper = REPO_ROOT / "extensions" / "shield" / "root-helper" / "shield-root.sh"
    version = int(re.search(r"^HELPER_VERSION=(\d+)$", helper.read_text(encoding="utf-8"), re.MULTILINE).group(1))
    assert version == manifest["extension"]["root_helper"]["version"]
    named = int(re.match(r"Für den Shield-Helfer (\d+) ", entry.text).group(1))
    if entry in changelog.load_changelog().unreleased:
        assert named == version
        assert "ältere Version" in entry.text
        assert not re.search(r"\bVersion \d+\b", entry.text)
    else:
        assert named <= version
    assert entry.kind == "behoben"
    assert entry.bereich == "shield"
    assert all(word in entry.text for word in ("Einrichtungsbefehl", "erneut", "nur sudo für den Shield-Helfer"))
    assert "laufenden Update-Abfragen" in entry.text and "Prüfsumme des mitgelieferten Helfers" in entry.text


def test_shield_ssh_log_note_is_a_single_plain_sentence(changelog_state):
    entry, = [
        entry for entry in _entries()
        if entry.bereich == "shield" and entry.text.startswith("Shield ") and re.search(r"\bAnmeldungen\b", entry.text)
    ]
    assert re.fullmatch(r"[^.!?]+\.", entry.text)
    assert not re.search(r"SSH-Protokollquellen|sshd|Debian-LXC|rsyslog|gemeldet von|Issue #", entry.text)


def test_unreleased_shield_helper_notes_match_the_bundled_version(changelog_state):
    manifest = tomllib.loads((REPO_ROOT / "extensions/shield/extension.toml").read_text(encoding="utf-8"))
    version = manifest["extension"]["root_helper"]["version"]
    loaded = changelog.load_changelog()
    # Nach dem Release stehen die Hinweise in der neuesten Versionsdatei.
    groups = [loaded.unreleased, *(release.entries for release in loaded.versions)]
    entries = next(group for group in groups if any(re.search(r"Shield-Helfer \d+", entry.text) for entry in group))
    notes = [entry for entry in entries if re.search(r"Shield-Helfer \d+", entry.text)]
    assert notes
    for entry in notes:
        assert entry.bereich == "shield"
        assert {int(number) for number in re.findall(r"Shield-Helfer (\d+)", entry.text)} == {version}
    # Ein Patch-Release muss den Hinweis zu den Scans nicht wiederholen; steht er in der Gruppe, nennt er die Version.
    for scan in (entry for entry in entries if "enthält die Scans" in entry.text):
        assert scan.text.startswith(f"Shield-Helfer {version} enthält die Scans")
        assert "laufenden Virenschutzdienst" in scan.text
        assert "Update-Abfragen akzeptieren nur die Prüfsumme des mitgelieferten Helfers" in scan.text


def test_shield_helper_calls_check_the_bundled_checksum_for_update_polls(changelog_state):
    entry, = [entry for entry in _entries() if "auch bei laufenden Update-Abfragen die Prüfsumme" in entry.text]
    assert "auch bei laufenden Update-Abfragen die Prüfsumme des mitgelieferten Skripts" in entry.text


def test_alarm_rules_inventory_is_documented():
    entry, = [entry for entry in _entries() if entry.text.startswith("Das Großmengen-Inventar erfasst")]
    assert entry.kind == "dokumentation" and entry.bereich == "system"
    assert all(text in entry.text for text in ("allgemeinen", "serverbezogenen", "vier Regeln", "Einstellungsvererbung"))
