"""deploy/nodvard-dock: Compose-Datei und README von Nodvard Dock, dem Image nur mit dem Modul Docker."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from nodvard_deck.version import __version__

ROOT = Path(__file__).resolve().parents[2]
FOLDER = ROOT / "deploy" / "nodvard-dock"
COMPOSE = FOLDER / "compose.yml"
README = FOLDER / "README.md"
README_EN = FOLDER / "README.en.md"
STANDALONE = ROOT / "deploy" / "compose.standalone.yml"
CI = ROOT / ".github" / "workflows" / "ci.yml"
RAW_URL = "https://raw.githubusercontent.com/nodvard/dock/main/compose.yml"
RELEASE_URL = "https://github.com/nodvard/deck/releases/latest/download/compose.nodvard-dock.yml"


def _load(path: Path) -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _service() -> dict:
    return _load(COMPOSE)["services"]["nodvard-dock"]


def test_one_service_from_the_published_image():
    data = _load(COMPOSE)
    assert list(data["services"]) == ["nodvard-dock"]
    service = _service()
    assert service["image"] == f"ghcr.io/nodvard/dock:${{NODVARD_DOCK_VERSION:-{__version__}}}"
    assert "build" not in service
    assert service["restart"] == "unless-stopped"


def test_fixed_project_and_data_volume():
    # Der Name des Datenspeichers bleibt für immer: Der spätere Wechsel zum Deck-Image nimmt genau diesen.
    data = _load(COMPOSE)
    assert data["name"] == "nodvard-dock"
    assert _service()["volumes"] == ["nodvard_dock_data:/app/data"]
    assert data["volumes"] == {"nodvard_dock_data": {"name": "nodvard-dock-data"}}


def test_no_docker_socket_and_no_extra_rights():
    service = _service()
    assert not any("docker.sock" in str(volume) for volume in service["volumes"])
    for key in ("privileged", "cap_add", "devices", "network_mode", "pid"):
        assert key not in service, key
    # Gehärtet, nicht mit Zusatzrechten: genau diese Werte, damit keiner still gelockert wird.
    assert service["user"] == "1000:1000"
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["cap_drop"] == ["ALL"]
    assert service["read_only"] is True
    assert service["tmpfs"] == ["/tmp:rw,noexec,nosuid,nodev,mode=1777"]
    assert "docker.sock" not in COMPOSE.read_text(encoding="utf-8").split("services:")[1]


def test_port_is_configurable():
    assert _service()["ports"] == ["${NODVARD_DOCK_PORT:-8080}:8080"]


def test_logging_and_healthcheck_as_in_the_deck_file():
    deck = _load(STANDALONE)["services"]["nodvard-deck"]
    service = _service()
    assert service["logging"] == deck["logging"]
    assert service["healthcheck"] == deck["healthcheck"]


def test_header_explains_the_three_steps():
    head = COMPOSE.read_text(encoding="utf-8").split("\nname:", 1)[0]
    assert head.startswith("# Nodvard Dock")
    tagged_url = f"https://raw.githubusercontent.com/nodvard/deck/v{__version__}/deploy/nodvard-dock/compose.yml"
    assert any(f"curl -fsSL -o compose.yml {url}" in head for url in (RAW_URL, tagged_url))
    assert "docker compose up -d" in head
    assert "docker compose logs nodvard-dock" in head
    assert "NODVARD_DOCK_PORT" in head


@pytest.mark.parametrize(("readme", "heading"), [(README, "Loslegen"), (README_EN, "Getting started")])
def test_header_links_to_the_readme_quickstart(readme, heading):
    head = COMPOSE.read_text(encoding="utf-8").split("\nname:", 1)[0]
    assert head.startswith("# Nodvard Dock")
    anchor = heading.lower().replace(" ", "-")
    assert f"https://github.com/nodvard/dock/blob/main/{readme.name}#{anchor}" in head
    assert f"\n## {heading}\n" in readme.read_text(encoding="utf-8")
    assert RELEASE_URL not in head
    assert "NODVARD_DOCK_PORT" in head


@pytest.mark.parametrize("readme", [README, README_EN], ids=["deutsch", "englisch"])
def test_readme_uses_the_same_commands_and_names(readme):
    text = readme.read_text(encoding="utf-8")
    assert f'curl -fsSL -o "$tmp" {RELEASE_URL}' in text
    assert "docker compose logs nodvard-dock" in text
    assert "NODVARD_DOCK_PORT=8081" in text
    assert "--build-arg NODVARD_DECK_EXTENSIONS=docker --build-arg EDITION=dock" in text
    assert "PolyForm Noncommercial License 1.0.0" in text
    assert "](../../LICENSE)" in text
    assert (FOLDER / "../../LICENSE").resolve().is_file()


@pytest.mark.parametrize("readme, obsolete", [
    (README, "Einige Hilfetexte nennen noch Nodvard Deck."),
    (README_EN, "Some help texts still mention Nodvard Deck."),
], ids=["deutsch", "englisch"])
def test_readme_does_not_list_resolved_help_errors(readme, obsolete):
    assert obsolete not in readme.read_text(encoding="utf-8")


def _source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _constant(path: str, name: str) -> str:
    match = re.search(rf'^(?:export const )?{name} = "([^"]+)"', _source(path), re.MULTILINE)
    assert match, f"{name} fehlt in {path}"
    return match[1]


def test_readme_names_backups_and_screens_as_the_code_does():
    german, english = README.read_text(encoding="utf-8"), README_EN.read_text(encoding="utf-8")
    root = _constant("extensions/docker/src/nodvard_deck_ext_docker/stack_backup.py", "BACKUP_ROOT")
    user = _constant("frontend/src/routes/settings/hosts/AccessPanel.tsx", "DEFAULT_KEY_USER")
    assert f"(Vorgabe `{user}`) unter `{root}/<Stack>/<Zeit>/`" in german
    assert f"(default `{user}`) under `{root}/<stack>/<time>/`" in english
    assert "# - ./sicherungen:/backups" in COMPOSE.read_text(encoding="utf-8")
    assert '{ path: "system", label: "System"' in _source("frontend/src/routes/settings/SettingsLayout.tsx")
    assert '<Card title="Sicherung">' in _source("frontend/src/routes/settings/BackupCard.tsx")
    assert '<Card title="Wiederherstellen"' in _source("frontend/src/routes/settings/RestoreCard.tsx")
    assert re.search(r">\s*Sicherung einspielen\s*</Button>", _source("frontend/src/routes/SetupPage.tsx"))
    for text in (german, english):
        assert text.count("`- ./sicherungen:/backups`") == 1
        for screen in ("Sicherung", "Wiederherstellen"):
            assert text.count(f"**Einstellungen → System → {screen}**") == 1, screen
        assert text.count("**Sicherung einspielen**") == 1


@pytest.mark.parametrize("readme", [README, README_EN], ids=["deutsch", "englisch"])
def test_readme_anchors_have_a_heading(readme):
    text = readme.read_text(encoding="utf-8")
    titles = re.findall(r"^#+ (.+)$", text, re.MULTILINE)
    headings = {re.sub(r"[^\w\- ]", "", t.strip().lower()).replace(" ", "-") for t in titles}
    for anchor in re.findall(r"\]\(#([^)]+)\)", text):
        assert anchor in headings, anchor


def test_both_languages_link_to_each_other():
    assert "[English](README.en.md)" in README.read_text(encoding="utf-8")
    assert "[Deutsch](README.md)" in README_EN.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("readme", "intro", "quickstart", "update", "backup", "limits", "header"),
    [
        (README, "Was Dock ist", "Schnellstart",
         "Dock aktualisieren", "Sicherung und Wiederherstellung", "Grenzen",
         "Self-hosted, Quelltext einsehbar (PolyForm Noncommercial), kostenlos für private Nutzung"),
        (README_EN, "What Dock is", "Quick start",
         "Updating Dock", "Backup and restore", "Limits",
         "Self-hosted, source available (PolyForm Noncommercial), free for personal use"),
    ],
    ids=["deutsch", "englisch"],
)
def test_readme_explains_scope_setup_and_recovery(readme, intro, quickstart, update, backup, limits, header):
    text = readme.read_text(encoding="utf-8")
    assert header in text.split("</div>", 1)[0]
    paragraph = re.search(rf"^## {re.escape(intro)}\n\n(.+?)(?:\n\n|\Z)", text, re.MULTILINE | re.DOTALL)
    assert paragraph is not None, intro
    assert len(re.split(r"(?<=[.!?])\s+", paragraph[1])) == 7
    assert "https://github.com/nodvard/deck" in paragraph[1]
    scope = "Docker-Container, Images, Volumes, Netze und Compose-Stacks" if readme == README else "containers, images, volumes, networks and Compose stacks"
    server_status = "Server-Zustand" if readme == README else "Server Status"
    for fact in (scope, "EDITION=dock", "NODVARD_DECK_EXTENSIONS=docker", "SSH", "Proxmox", server_status, "Nodvard Shield"):
        assert fact in paragraph[1], fact
    setup = text.split(f"### {quickstart}\n", 1)[1].split("\n## ", 1)[0]
    assert re.findall(r"^### ([1-4])\. ", setup, re.MULTILINE) == ["1", "2", "3", "4"]
    for step in (
        "docker compose up -d", "docker compose logs nodvard-dock", "Einrichtungscode",
        "**Einstellungen → Server & Zugänge**", "`docker`", "`localhost`",
        "Neuer Stack", "**Anlegen**", "**Aus Git**", "**Branch oder Tag**",
        "**Eintragen und holen**", "**Anwenden**", "**Einspielen**", "**Aktionen**", "Git-Zugänge",
    ):
        assert step in setup, step
    updating = text.split(f"## {update}\n", 1)[1].split("\n## ", 1)[0]
    for command in ("docker compose pull", "docker compose up -d", "docker compose ps", "docker compose logs --tail=100 nodvard-dock"):
        assert command in updating
    assert "`NODVARD_DOCK_VERSION`" in updating and "`.env`" in updating
    assert "`image: ghcr.io/nodvard/dock:latest`" in updating
    assert "`image:`" in updating and "`scripts/deploy_pi.sh`" not in updating
    restoring = text.split(f"## {backup}\n", 1)[1].split("\n## ", 1)[0]
    assert "Sicherungspasswort" in restoring or "backup password" in restoring
    assert "Wiederherstellungsschlüssel" in restoring or "recovery key" in restoring
    assert "Einmal-Passwort" in restoring or "one-time password" in restoring
    assert "Bind-Mounts" in restoring or "bind mounts" in restoring
    assert "## " + limits in text
    assert not re.search(r"open[\s-]+source", text, re.IGNORECASE)


@pytest.mark.parametrize("readme", [README, README_EN], ids=["deutsch", "englisch"])
def test_readme_explains_optional_scheduled_git_connections(readme):
    text = " ".join(readme.read_text(encoding="utf-8").split())
    source = _source("extensions/docker/src/nodvard_deck_ext_docker/git_watch.py")
    assert 'settings.get("git_watch_enabled", False)' in source
    assert "Git-Prüfung nach Zeitplan" in text or "scheduled Git check" in text
    assert "standardmäßig aus" in text or "off by default" in text
    assert "Standardmäßig nach außen" in text or "By default, the only automatic outgoing connection" in text
    assert "versucht Dock automatisch" in text or "Dock attempts automatic rollback" in text
    assert "nur, wenn du es auslöst" not in text
    assert "only when you trigger it" not in text


@pytest.mark.parametrize("readme", [README, README_EN], ids=["deutsch", "englisch"])
def test_relative_links_of_the_readme_have_a_target(readme):
    for link in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", readme.read_text(encoding="utf-8")):
        if not link.startswith(("http://", "https://", "mailto:")):
            assert (FOLDER / link).resolve().exists(), link


def _check_issue_templates_and_security_policy(root, repo):
    folder = root / ".github" / "ISSUE_TEMPLATE"
    templates = sorted(folder.glob("*.yml"))
    assert [t.name for t in templates] == ["bug_report.yml", "config.yml", "feature_request.yml"]
    for template in templates:
        data = _load(template)
        ids = [field["id"] for field in data.get("body", []) if "id" in field]
        assert len(ids) == len(set(ids)), template.name
    assert _load(folder / "config.yml")["blank_issues_enabled"] is False
    policy = (root / "SECURITY.md").read_text(encoding="utf-8")
    assert f"https://github.com/nodvard/{repo}/security/advisories/new" in policy and "kontakt@nodvard.com" in policy


def test_dock_issue_templates_and_security_policy():
    _check_issue_templates_and_security_policy(FOLDER, "dock")


def test_shared_issue_templates_and_security_policy():
    _check_issue_templates_and_security_policy(ROOT, "deck")


def test_ci_job_starts_the_image_of_this_file():
    job = _load(CI)["jobs"]["dock-image"]
    build, = [step for step in job["steps"] if "docker build " in step.get("run", "")]
    compose_path = COMPOSE.relative_to(ROOT).as_posix()
    assert f'image="$(docker compose -f {compose_path} config --images)"' in build["run"]
    assert '--build-arg NODVARD_DECK_EXTENSIONS=docker --build-arg EDITION=dock -t "$image" .' in build["run"]
    command, = [line for line in build["run"].splitlines() if line.startswith("docker build ")]
    args = shlex.split(command)
    assert "NODVARD_DECK_EXTENSIONS=docker" in args and "EDITION=dock" in args
    tag = job["env"]["NODVARD_DOCK_VERSION"]
    compose_image = re.sub(r"\$\{NODVARD_DOCK_VERSION:-[^}]+\}", tag, _service()["image"])
    assert args[args.index("-t") + 1] == "$image"
    assert compose_image == "ghcr.io/nodvard/dock:ci"
    assert 'echo "DOCK_IMAGE=$image" >> "$GITHUB_ENV"' in build["run"]
    checks = [line for step in job["steps"] for line in step.get("run", "").splitlines() if "docker run " in line]
    assert len(checks) == 3 and all('"$DOCK_IMAGE"' in line and "--pull=never" in line for line in checks)
    start, = [step for step in job["steps"] if "docker compose up " in step.get("run", "")]
    assert start["working-directory"] == "deploy/nodvard-dock"
    assert "docker compose up -d --pull never" in start["run"].splitlines()


def test_ci_runs_the_edition_smoke_test_against_its_image():
    steps = _load(CI)["jobs"]["dock-image"]["steps"]
    smoke, = [step for step in steps if step.get("name") == "EDITION-Rauchtest"]
    assert smoke["working-directory"] == "frontend"
    assert smoke["env"] == {"DOCK_SMOKE_URL": "http://127.0.0.1:8080"}
    assert smoke["run"] == "npm test -- smoke/dock.test.tsx"
    setup, = [step for step in steps if "DOCK_SMOKE_TOKEN=" in step.get("run", "")]
    assert steps.index(setup) < steps.index(smoke)
    assert 'echo "DOCK_SMOKE_TOKEN=$token" >> "$GITHUB_ENV"' in setup["run"]
    assert any(step.get("run") == "npm ci" and step.get("working-directory") == "frontend" for step in steps[:steps.index(smoke)])


def _config(tmp_path, env=None):
    if subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode != 0:
        pytest.skip("docker compose fehlt")
    target = tmp_path / "irgendein-ordner"
    target.mkdir(exist_ok=True)
    shutil.copy(COMPOSE, target / "compose.yml")
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "NODVARD_", "LATTICE_"))}
    clean.update(env or {})
    result = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=target, env=clean, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker wird gebraucht")
@pytest.mark.parametrize(("env", "port"), [
    ({}, "8080"),
    ({"NODVARD_DOCK_PORT": "9100", "NODVARD_DOCK_VERSION": "ci"}, "9100"),
])
def test_docker_compose_accepts_the_file_alone(tmp_path, env, port):
    from nodvard_deck.version import __version__

    config = _config(tmp_path, env)
    service = config["services"]["nodvard-dock"]
    assert service["image"] == f"ghcr.io/nodvard/dock:{env.get('NODVARD_DOCK_VERSION', __version__)}"
    assert service["ports"][0]["published"] == port and service["ports"][0]["target"] == 8080
    assert config["volumes"]["nodvard_dock_data"]["name"] == "nodvard-dock-data"
