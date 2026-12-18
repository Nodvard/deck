import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FOLDER = ROOT / "deploy/nodvard-dock"
LANGUAGES = (
    ("README.md", (
        "Loslegen", "Unterschied zu Deck", "Sicherheit und Datenschutz auf einen Blick", "Grenzen",
        "Selbst bauen", "Mitmachen", "Support", "Lizenz",
    )),
    ("README.en.md", (
        "Getting started", "Difference from Deck", "Security and privacy at a glance", "Limits",
        "Build it yourself", "Contributing", "Support", "License",
    )),
)


def _source(path):
    return (ROOT / path).read_text(encoding="utf-8")


def _section(text, heading):
    return text.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]


@pytest.mark.parametrize("download_status", [0, 22], ids=["öffentlich", "fehlt"])
def test_publication_checks_the_public_compose_download_before_export(download_status):
    path = ROOT / "docs" / "VEROEFFENTLICHEN.md"
    if not path.exists():
        pytest.skip("Die Anleitung fehlt im öffentlichen Export.")
    publication = path.read_text(encoding="utf-8").split("### Dock-Repository veröffentlichen\n", 1)[1]
    publication = publication.split("\n## ", 1)[0]
    commands = re.search(r"```bash\n(.*?)\n```", publication, re.DOTALL)[1]
    command = re.search(r"^curl -fsSL -o /dev/null (https://\S+) &&$", commands, re.MULTILINE)
    assert command, "Der Download muss öffentlich funktionieren, bevor der Dock-Export veröffentlicht wird."
    for name, headings in LANGUAGES:
        quickstart = _section((FOLDER / name).read_text(encoding="utf-8"), headings[0])
        assert f'curl -fsSL -o "$tmp" {command[1]}' in quickstart
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("braucht bash für die Veröffentlichungsanleitung")
    stubs = '''\
curl() { printf 'Download\\n'; return "$download_status"; }
deck-tools/scripts/export_dock.sh() {
    [ "$NODVARD_DECK_EXPORT_SOURCE" = deck-release ] &&
        [ "$*" = 'deck-release/../nodvard-dock-public --for-main' ] &&
        [ "$(cat)" = tags ] || exit 1
    printf 'Export\\n'
}
cd() { printf 'Ordner\\n'; }
git() {
    if [ "$*" = 'ls-remote --tags --refs https://github.com/nodvard/deck.git v*' ]; then
        printf 'tags\\n'
    else
        printf '%s\\n' "$*"
    fi
}
'''
    commands = commands.replace("/absoluter/pfad/zur/deck-main-arbeitskopie", "deck-tools")
    commands = commands.replace("/absoluter/pfad/zur/deck-release-arbeitskopie", "deck-release")
    result = subprocess.run(
        [bash, "-c", 'download_status="$1"\n' + stubs + commands, "publication", str(download_status)],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == download_status, result.stderr
    log = ["Download"]
    if download_status == 0:
        log += ["Export", "Ordner", "remote add origin https://github.com/nodvard/dock.git", "push -u origin main"]
    assert result.stdout.splitlines() == log


@pytest.mark.parametrize("name,headings", LANGUAGES)
def test_dock_readme_structure_and_setup_steps(name, headings):
    text = (FOLDER / name).read_text(encoding="utf-8")
    positions = [text.index(f"## {heading}\n") for heading in headings]
    assert positions == sorted(positions)
    quick = _section(text, headings[0])
    assert re.findall(r"^### ([1-4])\. ", quick, re.MULTILINE) == list("1234")
    for label in ("Einrichtungscode", "Server & Zugänge", "Mit Passwort einrichten"):
        assert label in quick
    for token in ("docker compose logs nodvard-dock", "NODVARD_DOCK_PORT=8081", "docker compose up -d"):
        assert token in quick


@pytest.mark.parametrize("name,headings", LANGUAGES)
@pytest.mark.parametrize("scenario", ["release", "fallback", "partial", "installed"])
def test_dock_quickstart_downloads_only_for_a_new_installation(tmp_path, name, headings, scenario):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("braucht bash für den Schnellstart")
    compose = tmp_path / "nodvard-dock" / "compose.yml"
    custom_compose = b"services:\n  nodvard-dock:\n    volumes: [./meine-daten:/app/data]\n"
    if scenario == "installed":
        compose.parent.mkdir()
        compose.write_bytes(custom_compose)
    quick = _section((FOLDER / name).read_text(encoding="utf-8"), headings[0])
    commands = re.search(r"```bash\n(.*?)\n```", quick, re.DOTALL)[1]
    commands = commands.replace("~/nodvard-dock", "./nodvard-dock")
    stubs = '''\
curl() {
    case "$4" in
        https://github.com/nodvard/deck/releases/latest/download/compose.nodvard-dock.yml) source=release ;;
        https://raw.githubusercontent.com/nodvard/deck/v0.15.2/deploy/nodvard-dock/compose.yml) source=fallback ;;
        *) return 2 ;;
    esac
    printf 'Download: %s\\n' "$source"
    if [ "$available" = partial ]; then
        printf 'incomplete\\n' > "$3"
        return 18
    fi
    [ "$source" = "$available" ] || return 22
    printf '%s\\n' "$source" > "$3"
}
docker() {
    printf 'Docker: %s\\n' "$*"
    [ -s compose.yml ] && printf 'Compose: %s\\n' "$(<compose.yml)"
}
'''
    def run(available):
        return subprocess.run(
            [bash, "-c", 'available="$1"\n' + stubs + commands, "quickstart", available],
            cwd=tmp_path, capture_output=True, text=True, timeout=15, check=False,
        )

    result = run(scenario)
    if scenario == "installed":
        assert compose.read_bytes() == custom_compose
        assert result.stdout == ""
        assert result.returncode == 1
        update = "Dock aktualisieren" if name == "README.md" else "Updating Dock"
        assert update in result.stderr
        return
    if scenario == "fallback":
        assert result.returncode == 22, result.stdout
        assert result.stdout.splitlines() == ["Download: release"]
        assert not compose.exists()
        return
    if scenario == "partial":
        assert result.returncode == 18, result.stderr
        assert not list(compose.parent.iterdir())
        assert result.stdout.splitlines() == ["Download: release"]
        result = run("release")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["Download: release", "Docker: compose up -d", "Compose: release"]
    assert list(compose.parent.iterdir()) == [compose]


@pytest.mark.parametrize("name,headings", LANGUAGES)
def test_dock_readme_limits_match_image_update_code(name, headings):
    text = (FOLDER / name).read_text(encoding="utf-8")
    features = _section(text, headings[3])
    settings = json.loads(_source("extensions/docker/settings.schema.json"))["properties"]
    image_updates = _source("extensions/docker/src/nodvard_deck_ext_docker/image_updates.py")
    applier = _source("extensions/docker/src/nodvard_deck_ext_docker/applier.py")
    assert settings["image_update_auto_rollback"]["default"] is True
    assert settings["image_updates_enabled"]["default"] is False
    assert settings["git_watch_enabled"]["default"] is False
    assert "not ia.is_data_store(t.image, t.service)" in applier
    assert "and snap.rollback_image_id == t.image_id" in applier
    assert "Digests" in image_updates
    for pattern in (r"Digest", r"Tag", r"unhealthy", r"Redis", r"MinIO", r"5000", r"20"):
        assert re.search(pattern, features, re.IGNORECASE), pattern
    limits = {
        "README.md": ("Bind-Mounts", "Automatische Image-Rückkehr"),
        "README.en.md": ("Bind mounts", "Automatic image rollback"),
    }
    for phrase in limits[name]:
        assert phrase in features
    history = _source("extensions/docker/src/nodvard_deck_ext_docker/editor.py")
    logs = _source("extensions/docker/frontend/src/Logs.tsx")
    assert "HISTORY_KEEP = 20" in history
    assert "MAX_LINES = 5000" in logs


@pytest.mark.parametrize("name,headings", LANGUAGES)
def test_dock_readme_separates_edition_from_module_selection(name, headings):
    text = (FOLDER / name).read_text(encoding="utf-8")
    build = _section(text, headings[4])
    for token in ("NODVARD_DECK_EXTENSIONS=docker", "EDITION=dock"):
        assert token in build
    labels = ("Ausgabe", "Modulauswahl") if name == "README.md" else ("edition", "module selection")
    for label in labels:
        assert label in build
    assert "choose_modules=False, repo_tools=False" in _source("backend/src/nodvard_deck/edition.py")
    assert "select_extensions.sh" in _source("deploy/Dockerfile")
    assert "nodvard-dock-data" in text and "nodvard-deck-data" in text


@pytest.mark.parametrize("name,headings", LANGUAGES)
def test_dock_readme_license_feedback_and_images(name, headings):
    text = (FOLDER / name).read_text(encoding="utf-8")
    license_text = _section(text, headings[7])
    assert "PolyForm Noncommercial License 1.0.0" in license_text
    assert "kontakt@nodvard.com" in license_text
    assert "LICENSE" in license_text
    assert not re.search(r"open[ -]source", text, re.IGNORECASE)
    assert not re.search(r"!\[[^\]]*\]\((?!https://img\.shields\.io/)", text)
    feedback = _section(text, headings[5])
    assert "https://github.com/nodvard/dock/issues" in feedback
    assert "Pull Requests" in feedback or "pull requests" in feedback
    assert "patches" in feedback.lower()
    assert "https://discord.gg/gTTs7qMabt" in _section(text, headings[6])


@pytest.mark.parametrize("name,headings", LANGUAGES)
def test_dock_readme_links_work_before_and_after_export(name, headings):
    text = (FOLDER / name).read_text(encoding="utf-8")
    release_compose = "https://github.com/nodvard/deck/releases/latest/download/compose.nodvard-dock.yml"
    assert release_compose in text
    for target in re.findall(r"\]\(([^)]+)\)", text):
        if not target.startswith(("https://", "http://", "#", "mailto:")):
            assert (FOLDER / target.split("#", 1)[0]).is_file(), target
    exported = text.replace("](../../LICENSE)", "](LICENSE)")
    exported = exported.replace("](../../LICENSE-ZUSATZ.md)", "](LICENSE-ZUSATZ.md)")
    exported = exported.replace("](../../SECURITY.md)", "](SECURITY.md)")
    exported = exported.replace("](../../", "](https://github.com/nodvard/deck/blob/main/")
    assert "](LICENSE)" in exported and release_compose in exported
    assert "](LICENSE-ZUSATZ.md)" in exported
    assert "[SECURITY.md](SECURITY.md)" in exported
    assert "../../" not in exported
    local_files = {"README.md", "README.en.md", "compose.yml", "SECURITY.md", "CONTRIBUTING.md", "LICENSE", "LICENSE-ZUSATZ.md"}
    for target in re.findall(r"\]\(([^)]+)\)", exported):
        if not target.startswith(("https://", "http://", "#", "mailto:")):
            assert target.split("#", 1)[0] in local_files, target


@pytest.mark.parametrize("name,headings", LANGUAGES)
def test_dock_readme_has_no_conflict_markers_or_dashes(name, headings):
    text = (FOLDER / name).read_text(encoding="utf-8")
    assert not re.search(r"^(?:<{7}|={7}|>{7})", text, re.MULTILINE)
    assert not re.search(r"[\u2013\u2014\ufffd]", text)
