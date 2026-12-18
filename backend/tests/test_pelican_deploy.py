import json
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
PELICAN = ROOT / "deploy" / "pelican"
ENTRYPOINT = PELICAN / "entrypoint.sh"
PELICAN_BASE_IMAGE = "nodvard-deck:pelican-base"
PELICAN_IMAGE = "nodvard-deck-pelican:local"
BUILD_BASE = f"docker build -f deploy/Dockerfile -t {PELICAN_BASE_IMAGE} ."
BUILD_PELICAN = f"docker build -f deploy/pelican/Dockerfile --build-arg BASIS={PELICAN_BASE_IMAGE} -t {PELICAN_IMAGE} ."


def test_entrypoint_has_lf_bytes():
    assert ENTRYPOINT.read_bytes().startswith(b"#!/bin/sh\n")
    assert b"\r" not in ENTRYPOINT.read_bytes()


def test_entrypoint_keeps_lf_with_windows_checkout():
    path = ENTRYPOINT.relative_to(ROOT).as_posix()
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=true", "cat-file", "--filters", f"--path={path}", f":{path}"],
        cwd=ROOT, capture_output=True, timeout=10, check=True,
    )
    assert result.stdout.startswith(b"#!/bin/sh\n")
    assert b"\r" not in result.stdout


def _image_start_helper() -> Path:
    for line in (PELICAN / "Dockerfile").read_text(encoding="utf-8").splitlines():
        if line.startswith("COPY "):
            arguments = shlex.split(line)
            if arguments[-1] == "/usr/local/bin/nodvard-deck-start":
                assert "--chmod=755" in arguments
                return ROOT / arguments[-2]
    raise FileNotFoundError("Das Pelican-Abbild liefert nodvard-deck-start nicht mit.")


def test_image_supplies_start_helper():
    helper = _image_start_helper()
    assert helper == ROOT / "deploy" / "start.sh"
    assert helper.is_file()


def test_image_pins_data_directories(tmp_path):
    environment, _ = _image_environment(tmp_path)
    assert Path(environment["NODVARD_DECK_DATA_DIR"]) == tmp_path / "data"
    assert Path(environment["NODVARD_DECK_EXT_DATA_DIR"]) == tmp_path / "data" / "ext"


def test_image_serves_pelican_setup():
    docker = _pelican_docker()
    probe = r"""
import re
from fastapi.testclient import TestClient
from nodvard_deck.main import app

with TestClient(app) as client:
    status = client.get("/api/v1/auth/bootstrap").raise_for_status().json()
    assert status["needed"] is True and status["hosting"] == "pelican"
    page = client.get("/setup").raise_for_status().text
    scripts = re.findall(r'<script[^>]+src="(/assets/[^"]+\.js)"', page)
    assert scripts, "Kein Startskript auf /setup"
    bundle = "".join(client.get(src).raise_for_status().text for src in scripts)
    assert "data/setup_code.txt" in bundle and "19-PELICAN.md" in bundle
"""
    environment = {**_egg_environment(), "SERVER_PORT": "30001", "STARTUP": shlex.join(["python", "-c", probe])}
    result = subprocess.run(
        [docker, "run", "--rm", "--pull=never", "--network=none",
         *(arg for key, value in environment.items() for arg in ("-e", f"{key}={value}")), PELICAN_IMAGE],
        # Der Einrichtungscode wird beim Start auf stdout ausgegeben.
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90, check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


@pytest.mark.parametrize("guide", ["docs/19-PELICAN.md", "docs/en/PELICAN.md"])
def test_pelican_guide_builds_both_images_from_checkout(guide):
    from nodvard_deck.version import __version__

    instructions = (ROOT / guide).read_text(encoding="utf-8")
    build_pelican = BUILD_PELICAN.replace(PELICAN_IMAGE, f"registry.example/nodvard-deck-pelican:{__version__}")
    assert BUILD_BASE in instructions and build_pelican in instructions
    assert instructions.index(BUILD_BASE) < instructions.index(build_pelican)


def test_pelican_dockerfile_defaults_to_the_published_deck_image():
    from nodvard_deck.version import __version__

    dockerfile = (PELICAN / "Dockerfile").read_text(encoding="utf-8")
    assert re.findall(r"(?m)^ARG BASIS=(.+)$", dockerfile) == [f"ghcr.io/nodvard/deck:{__version__}"]
    assert f"--build-arg BASIS={PELICAN_BASE_IMAGE} " in BUILD_PELICAN


@pytest.mark.parametrize("guide", ["docs/04-API.md", "docs/en/API.md"])
def test_bootstrap_docs_include_pelican_hosting(guide):
    instructions = (ROOT / guide).read_text(encoding="utf-8")
    status = instructions.split("GET  /api/v1/auth/bootstrap", 1)[1].split("POST /api/v1/auth/bootstrap", 1)[0]
    assert 'hosting: "pelican"' in status
    assert "insecure_connection" in status


@pytest.mark.parametrize(("guide", "automatic", "default_dir"), [
    ("docs/19-PELICAN.md", "automatisch erzeugt", "Standard-Datenordner"),
    ("docs/en/PELICAN.md", "automatically generated", "default data directory"),
])
def test_pelican_guide_step_four_limits_setup_code_file_to_generated_codes(guide, automatic, default_dir):
    instructions = (ROOT / guide).read_text(encoding="utf-8")
    step = instructions.split("\n4. ", 1)[1].split("\n\n", 1)[0]
    assert "`data/setup_code.txt`" in step
    assert automatic in step and default_dir in step
    assert "NODVARD_DECK_SETUP_CODE" in step and "NODVARD_DECK_DATA_DIR" in step


def _image_environment(home: Path) -> tuple[dict[str, str], Path]:
    dockerfile = (PELICAN / "Dockerfile").read_text(encoding="utf-8")
    flat = re.sub(r"\\\n\s*", " ", dockerfile)

    def local_path(value: str) -> str:
        return value.replace("/home/container", str(home)).replace("/app", str(ROOT))

    environment = {}
    for line in flat.splitlines():
        if line.startswith("ENV "):
            for assignment in shlex.split(line[4:]):
                name, value = assignment.split("=", 1)
                environment[name] = local_path(value)
    workdir = re.findall(r"^WORKDIR (.+)$", flat, re.MULTILINE)[-1]
    return environment, Path(local_path(workdir))


def _egg_environment() -> dict[str, str]:
    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    return {item["env_variable"]: item["default_value"] for item in egg["variables"]}


@pytest.mark.parametrize(
    ("guide", "security_link", "edge_rule", "chain_rule", "protocol_rule"),
    [
        (
            "docs/19-PELICAN.md",
            "12-REVERSE-PROXY.md#6-sicherheit-was-du-beachten-solltest",
            "überschreibt `X-Forwarded-For` mit der IP-Adresse des Clients",
            "hängt die IP-Adresse seiner direkten Gegenstelle",
            "nur von seinem vertrauenswürdigen Vorgänger",
        ),
        (
            "docs/en/PELICAN.md",
            "REVERSE-PROXY.md#6-security-what-to-keep-in-mind",
            "overwrites `X-Forwarded-For` with the client's IP address",
            "appends the IP address of its immediate peer",
            "only from its trusted upstream proxy",
        ),
    ],
    ids=["de", "en"],
)
def test_pelican_guide_documents_forwarded_headers(guide, security_link, edge_rule, chain_rule, protocol_rule):
    guide_path = ROOT / guide
    instructions = guide_path.read_text(encoding="utf-8")
    assert "`X-Forwarded-For`" in instructions
    assert "`X-Forwarded-Proto`" in instructions
    assert f"]({security_link})" in instructions
    proxy_guide = guide_path.with_name(security_link.split("#")[0]).read_text(encoding="utf-8")
    security_section = proxy_guide.split("\n## 6. ", 1)[1].split("\n## ", 1)[0]
    guidance = " ".join(security_section.split())
    assert edge_rule in guidance
    assert chain_rule in guidance
    assert protocol_rule in guidance


@pytest.mark.parametrize(("guide", "obsolete_cookie", "obsolete_proxy"), [
    ("docs/19-PELICAN.md", "übertrage die bisherige Einstellung", "Übertrage alte Vorgaben aus"),
    ("docs/en/PELICAN.md", "copy its setting", "move any value from"),
])
def test_pelican_guide_keeps_effective_panel_values(guide, obsolete_cookie, obsolete_proxy, monkeypatch):
    from nodvard_deck import config

    instructions = (ROOT / guide).read_text(encoding="utf-8")
    guidance = " ".join(instructions.split())
    assert obsolete_cookie not in guidance
    assert obsolete_proxy not in guidance
    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    fields = {item["env_variable"]: item["name"] for item in egg["variables"]}
    monkeypatch.setattr(config, "_warned_legacy", set())
    monkeypatch.setattr(config, "_shadowed_legacy", set())
    migrated = {}
    for key, current, legacy in [("COOKIE_SECURE", "1", "0"), ("TRUSTED_PROXIES", "192.0.2.10", "192.0.2.0/24")]:
        name = f"NODVARD_DECK_{key}"
        rows = [line for line in instructions.splitlines() if line.startswith(f"| **{fields[name]}** |")]
        assert len(rows) == 1
        new, old, keep = re.findall(r"`([^`]+)`", rows[0])
        assert (new, old) == (f"{name}={current}", f"LATTICE_{key}={legacy}")
        monkeypatch.setenv(name, current)
        monkeypatch.setenv(f"LATTICE_{key}", legacy)
        migrated[key] = keep

    conflict = config.Settings(_env_file=None)
    for key, value in migrated.items():
        monkeypatch.delenv(f"LATTICE_{key}")
        monkeypatch.setenv(f"NODVARD_DECK_{key}", value)
    updated = config.Settings(_env_file=None)
    assert updated.cookie_secure is conflict.cookie_secure is True
    assert updated.trusted_proxies == conflict.trusted_proxies == "192.0.2.10"


@pytest.mark.parametrize(("guide", "section", "remove", "anchor", "empty_rule"), [
    ("docs/19-PELICAN.md", "Alte Einstellungen übernehmen", "entferne", "alte-einstellungen-umbenennen",
     "War der Wert unter `NODVARD_DECK_…` leer, galt der alte Wert aus derselben Quelle."),
    ("docs/en/PELICAN.md", "Keep old settings", "remove", "rename-old-settings",
     "If the value under `NODVARD_DECK_…` was empty, the old value from the same source was in effect."),
])
def test_pelican_guide_migrates_legacy_cookie_before_update(guide, section, remove, anchor, empty_rule):
    instructions = (ROOT / guide).read_text(encoding="utf-8")
    update = instructions.split(f"\n### {section}\n", 1)[1].strip().split("\n\n", 1)[0]
    assert empty_rule in " ".join(update.split())
    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    field = next(item for item in egg["variables"] if item["env_variable"] == "NODVARD_DECK_COOKIE_SECURE")
    assert "`LATTICE_COOKIE_SECURE`" in update
    assert f'**{field["name"]}**' in update and remove in update.lower()
    assert "`0`" in update and "`1`" in update
    assert f"](release-notes/0.15.0.md#{anchor})" in update


@pytest.mark.parametrize("key", ["COOKIE_SECURE", "TRUSTED_PROXIES"])
def test_egg_keeps_effective_panel_value(key):
    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    field = next(item for item in egg["variables"] if item["env_variable"] == f"NODVARD_DECK_{key}")
    description = field["description"]
    assert "Übertrage alte Vorgaben aus" not in description
    assert "Behalte den bisher wirksamen Wert" in description
    assert f"Entferne danach LATTICE_{key}" in description


def test_egg_names_the_public_contact():
    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    assert egg["author"] == "kontakt@nodvard.com"


def test_english_guide_uses_the_panel_field_name():
    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    field = next(item for item in egg["variables"] if item["env_variable"] == "NODVARD_DECK_TRUSTED_PROXIES")
    assert f'**{field["name"]}**' in (ROOT / "docs/en/PELICAN.md").read_text(encoding="utf-8")


def test_ci_supplies_the_pelican_image_before_running_backend_tests():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    setup, tests, config = workflow.partition("- run: pytest sdk/python/tests backend/tests\n")
    assert tests and BUILD_BASE in setup and BUILD_PELICAN in setup
    assert setup.index(BUILD_BASE) < setup.index(BUILD_PELICAN)
    assert config.startswith('        env:\n          NODVARD_REQUIRE_PELICAN_IMAGE: "1"\n')


@pytest.mark.parametrize("docker_available", [False, True])
def test_missing_pelican_image_fails_when_required(monkeypatch, docker_available):
    monkeypatch.setenv("NODVARD_REQUIRE_PELICAN_IMAGE", "1")
    monkeypatch.setattr(shutil, "which", lambda _: "docker" if docker_available else None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **_: subprocess.CompletedProcess(a[0], 1))

    with pytest.raises(pytest.fail.Exception, match="Pelican-Abbild|Docker fehlt"):
        _pelican_docker()


def _pelican_docker() -> str:
    missing = pytest.fail if os.environ.get("NODVARD_REQUIRE_PELICAN_IMAGE") == "1" else pytest.skip
    docker = shutil.which("docker")
    if docker is None:
        missing("Docker fehlt")
    image = subprocess.run(
        [docker, "image", "inspect", PELICAN_IMAGE], capture_output=True, timeout=10, check=False,
    )
    if image.returncode != 0:
        missing("Das Pelican-Abbild ist lokal nicht verfügbar")
    return docker


def test_egg_image_blocks_unmigrated_legacy_proxy_override():
    docker = _pelican_docker()

    egg_value = _egg_environment()["NODVARD_DECK_TRUSTED_PROXIES"]
    assert egg_value == ""
    probe = """
from nodvard_deck.config import Settings, legacy_env_blocking

Settings(_env_file=None)
assert "LATTICE_TRUSTED_PROXIES" in legacy_env_blocking()
"""
    result = subprocess.run(
        [docker, "run", "--rm", "--pull=never", "--network=none", "--entrypoint", "python",
         "-e", f"NODVARD_DECK_TRUSTED_PROXIES={egg_value}", "-e", "LATTICE_TRUSTED_PROXIES=192.0.2.2",
         PELICAN_IMAGE, "-c", probe],
        text=True, capture_output=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("override", "stored", "entries", "source"),
    [
        (None, [], (), "setting"),
        (None, ["192.0.2.1"], ("192.0.2.1",), "setting"),
        ("172.18.0.1", ["192.0.2.1"], ("172.18.0.1",), "env"),
    ],
    ids=["egg-default", "saved-proxy", "explicit-proxy"],
)
async def test_egg_trusted_proxy_configuration(db_session, monkeypatch, override, stored, entries, source):
    from nodvard_deck.config import Settings
    from nodvard_deck.core import trusted_proxies
    from nodvard_deck.services import settings as settings_service

    name = trusted_proxies.ENV_NAME
    value = _egg_environment()[name] if override is None else override
    monkeypatch.setenv(name, value)
    monkeypatch.delenv("LATTICE_TRUSTED_PROXIES", raising=False)
    if stored:
        await settings_service.set_global(db_session, trusted_proxies.SETTING_KEY, stored)
    configured = await trusted_proxies.load(db_session, Settings(_env_file=None))
    assert configured.entries == entries
    assert configured.source == source
    assert configured.contains(trusted_proxies.parse_address("172.18.0.1")) is (override is not None)
    assert not configured.contains(trusted_proxies.parse_address("127.0.0.1"))


def _expand_startup(monkeypatch, data: Path) -> list[str]:
    source = ENTRYPOINT.read_text(encoding="utf-8").split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    captured = []
    monkeypatch.setenv("NODVARD_DECK_PELICAN", "")
    monkeypatch.setattr("sys.argv", ["-", str(data)])
    monkeypatch.setattr(os, "execvp", lambda executable, arguments: captured.extend(arguments))
    exec(compile(source, str(ENTRYPOINT), "exec"), {})  # noqa: S102 – echter Code aus dem Entrypoint
    return captured


def test_image_workdir_finds_the_real_migrations(tmp_path, monkeypatch):
    from nodvard_deck.migrate import known_revisions

    home = tmp_path / "home" / "container"
    home.mkdir(parents=True)
    _, workdir = _image_environment(home)
    monkeypatch.chdir(workdir)
    revisions, heads = known_revisions()
    assert heads and heads <= revisions


@pytest.mark.parametrize(("cookie", "expected"), [("", None), ("0", False), ("1", True)])
def test_egg_environment_loads_real_settings(tmp_path, monkeypatch, cookie, expected):
    from nodvard_deck.config import Settings

    for name in list(os.environ):
        if name.startswith(("NODVARD_DECK_", "LATTICE_")):
            monkeypatch.delenv(name)
    home = tmp_path / "home" / "container"
    home.mkdir(parents=True)
    environment, workdir = _image_environment(home)
    environment.update(_egg_environment())
    environment.update(SERVER_PORT="30001", NODVARD_DECK_COOKIE_SECURE=cookie)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(workdir)
    arguments = _expand_startup(monkeypatch, home / "data")
    assert arguments[0] == "nodvard-deck-start"
    assert arguments[arguments.index("--port") + 1] == "30001"
    settings = Settings(_env_file=None)
    assert settings.hosting == "pelican"
    assert settings.cookie_secure is expected
    assert settings.data_dir == home / "data"
    assert settings.ext_data_dir == home / "data" / "ext"
    from sqlalchemy.engine import make_url

    assert Path(make_url(settings.database_url).database).resolve() == home / "data" / "lattice.db"
    for field, filename in (
        ("master_key_path", "master.key"),
        ("vault_keyring_path", "vault_keyring.json"),
        ("jwt_secret_path", "jwt_secret.key"),
    ):
        assert getattr(settings, field).resolve() == home / "data" / filename


def test_helper_skips_without_root_before_changing_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/setpriv")
    monkeypatch.setattr(Path, "chmod", lambda *args: pytest.fail("chmod ohne root"))
    with pytest.raises(pytest.skip.Exception):
        _run(tmp_path, startup="server {{SERVER_PORT}}")


def _prepare_run(tmp_path: Path, *, startup: str, port: str = "30001", data_writable: bool = True,
                 extra_env: dict[str, str] | None = None, real_start: bool = False):
    if getattr(os, "geteuid", lambda: -1)() != 0:
        pytest.skip("braucht root")
    if shutil.which("setpriv") is None:
        pytest.skip("setpriv fehlt")
    data = tmp_path / "data"
    data.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    output = tmp_path / "args"
    starter = fake_bin / "nodvard-deck-start"
    if real_start:
        shutil.copyfile(_image_start_helper(), starter)
    else:
        starter.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >"$OUTPUT"\n', encoding="utf-8")
    starter.chmod(0o755)
    entrypoint = fake_bin / "pelican-entrypoint"
    # Das feste Image-Verzeichnis wird im Test auf den Checkout abgebildet.
    entrypoint.write_text(
        ENTRYPOINT.read_text(encoding="utf-8").replace("cd /app\n", f"cd {shlex.quote(str(ROOT))}\n"),
        encoding="utf-8",
    )
    entrypoint.chmod(0o755)
    uid = 65534
    for parent in tmp_path.parents:
        if parent == Path("/tmp"):
            break
        parent.chmod(parent.stat().st_mode | 0o011)
    os.chown(tmp_path, uid, uid)
    os.chown(data, uid, uid)
    os.chown(fake_bin, uid, uid)
    os.chown(starter, uid, uid)
    if not data_writable:
        data.chmod(0o500)
    env = {
        "PATH": f"{fake_bin}:{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin",
        "OUTPUT": str(output),
        "SERVER_PORT": port,
        "STARTUP": startup,
        "NODVARD_DECK_DATA_DIR": str(data),
    }
    if real_start:
        env.update(PYTHONPATH=os.pathsep.join([str(ROOT / "backend" / "src"), str(ROOT / "sdk" / "python")]),
                   PYTHONDONTWRITEBYTECODE="1")
    env.update(extra_env or {})
    command = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", str(entrypoint)]
    return command, env, output


def _run(tmp_path: Path, *, cwd: Path | None = None, **kwargs):
    command, env, output = _prepare_run(tmp_path, **kwargs)
    result = subprocess.run(
        command,
        text=True, capture_output=True, env=env, cwd=cwd, timeout=60, check=False,
    )
    return result, output


@pytest.mark.needs_root
def test_entrypoint_expands_placeholder_without_shell_execution(tmp_path):
    marker = tmp_path / "executed"
    payload = f"$(touch {shlex.quote(str(marker))})"
    startup = f'server --port {{{{SERVER_PORT}}}} "{payload}"'
    result, output = _run(tmp_path, startup=startup)
    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8").splitlines() == [
        str(tmp_path / "data"), "server", "--port", "30001", payload,
    ]
    assert not marker.exists()


@pytest.mark.parametrize("template", ["$(touch {marker})", "`touch {marker}`"])
def test_startup_parser_preserves_shell_payload(tmp_path, monkeypatch, template):
    marker = tmp_path / "executed"
    payload = template.format(marker=shlex.quote(marker.as_posix()))
    monkeypatch.setenv("SERVER_PORT", "30001")
    monkeypatch.setenv("STARTUP", f'server --port {{{{SERVER_PORT}}}} "{payload}"')
    assert _expand_startup(monkeypatch, tmp_path / "data") == [
        "nodvard-deck-start", str(tmp_path / "data"), "server", "--port", "30001", payload,
    ]
    assert not marker.exists()


def test_startup_parser_rejects_missing_variable(tmp_path, monkeypatch):
    monkeypatch.delenv("VALUE", raising=False)
    monkeypatch.setenv("STARTUP", "server ${VALUE}")
    with pytest.raises(SystemExit, match="fehlende Variable VALUE"):
        _expand_startup(monkeypatch, tmp_path / "data")


@pytest.mark.needs_root
def test_entrypoint_keeps_variable_value_in_one_argument(tmp_path):
    marker = tmp_path / "executed"
    startup = "server --port {{SERVER_PORT}} ${VALUE}"
    result, output = _run(tmp_path, startup=startup, extra_env={"VALUE": f"value; touch {marker}"})
    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8").splitlines() == [
        str(tmp_path / "data"), "server", "--port", "30001", f"value; touch {marker}",
    ]
    assert not marker.exists()


@pytest.mark.needs_root
@pytest.mark.parametrize("port", ["", "abc", "0", "65536", "30000;id"])
def test_entrypoint_rejects_invalid_server_port(tmp_path, port):
    result, _ = _run(tmp_path, startup="server {{SERVER_PORT}}", port=port)
    assert result.returncode == 2
    assert "SERVER_PORT muss eine Zahl zwischen 1 und 65535 sein" in result.stderr


@pytest.mark.needs_root
def test_entrypoint_rejects_unwritable_data_directory(tmp_path):
    result, _ = _run(tmp_path, startup="server {{SERVER_PORT}}", data_writable=False)
    assert result.returncode == 1
    assert "Datenordner" in result.stderr and "nicht beschreibbar" in result.stderr


@pytest.mark.needs_root
@pytest.mark.skipif(getattr(os, "geteuid", lambda: -1)() != 0, reason="braucht root")
def test_entrypoint_rejects_root():
    result = subprocess.run([str(ENTRYPOINT)], text=True, capture_output=True,
                            env={"PATH": "/usr/bin:/bin"}, timeout=30, check=False)
    assert result.returncode == 1
    assert "nicht als root" in result.stderr


@pytest.mark.needs_root
@pytest.mark.parametrize("runtime_workdir", ["image", "home"])
def test_egg_starts_with_real_boot_and_persistent_database(tmp_path, runtime_workdir):
    """Prüft den Bootlauf aus dem Checkout; ersetzt keinen Start des gebauten Abbilds."""
    environment, workdir = _image_environment(tmp_path)
    environment.update(_egg_environment())
    environment.pop("STARTUP")
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from nodvard_deck.config import get_settings\n"
        "settings = get_settings()\n"
        "Path(os.environ['OUTPUT']).write_text(json.dumps({\n"
        "    'cookie_secure': settings.cookie_secure,\n"
        "    'database_url': settings.database_url,\n"
        "    'cwd': str(Path.cwd()),\n"
        "}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    probe.chmod(0o644)
    home = tmp_path / "home" / "container"
    home.mkdir(parents=True)
    home.parent.chmod(0o755)
    home.chmod(0o755)
    result, output = _run(
        tmp_path, startup=f"{shlex.quote(sys.executable)} {shlex.quote(str(probe))}",
        extra_env=environment, real_start=True, cwd=home if runtime_workdir == "home" else workdir,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "cookie_secure": None,
        "database_url": environment["NODVARD_DECK_DATABASE_URL"],
        "cwd": str(workdir),
    }
    with sqlite3.connect(f"file:{tmp_path / 'data' / 'lattice.db'}?mode=ro", uri=True) as database:
        tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"users", "roles", "alembic_version"} <= tables
        from nodvard_deck.migrate import known_revisions

        _, heads = known_revisions(repo_root=ROOT)
        assert {row[0] for row in database.execute("SELECT version_num FROM alembic_version")} == heads


@pytest.mark.needs_root
def test_egg_start_path_shuts_down_on_sigint(tmp_path):
    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    assert egg["config"]["stop"] == "^C"
    environment, _ = _image_environment(tmp_path)
    environment.update(_egg_environment())
    environment.pop("STARTUP")
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = str(reservation.getsockname()[1])
    command, env, _ = _prepare_run(
        tmp_path, startup=egg["startup"].replace("0.0.0.0", "127.0.0.1"), port=port,
        extra_env=environment, real_start=True,
    )
    log_path = tmp_path / "server.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command, env=env, stdout=log, stderr=log, start_new_session=True)
        try:
            deadline = time.monotonic() + 60
            while "Uvicorn running on" not in log_path.read_text(encoding="utf-8"):
                assert process.poll() is None, "Der Startweg endete vor uvicorn."
                assert time.monotonic() < deadline, "uvicorn wurde nicht rechtzeitig bereit."
                time.sleep(0.05)
            started = log_path.read_text(encoding="utf-8")
            assert f"Started server process [{process.pid}]" in started
            process.send_signal(signal.SIGINT)
            # uvicorn kann das Signal nach dem vollständigen Shutdown erneut auslösen.
            assert process.wait(timeout=20) in (0, -signal.SIGINT)
            stopped = log_path.read_text(encoding="utf-8")
            assert "Application shutdown complete." in stopped
            assert f"Finished server process [{process.pid}]" in stopped
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)


def test_egg_has_one_dynamic_port_and_expected_format():
    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    assert egg["meta"]["version"] == "PTDL_v2"
    assert egg["config"]["stop"].startswith("^")
    assert egg["config"]["stop"] == "^C"
    assert egg["config"]["startup"] == '{"done": "Application startup complete."}'
    assert egg["startup"].count("{{SERVER_PORT}}") == 1
    assert "0.0.0.0" in egg["startup"]
    assert "8080" not in json.dumps(egg)
    assert {item["env_variable"] for item in egg["variables"]} == {
        "NODVARD_DECK_TIMEZONE", "NODVARD_DECK_TRUSTED_PROXIES", "NODVARD_DECK_COOKIE_SECURE",
    }


def test_pelican_image_is_non_root_and_uses_persistent_home():
    from nodvard_deck.version import __version__

    dockerfile = (PELICAN / "Dockerfile").read_text(encoding="utf-8")
    assert f"ARG BASIS=ghcr.io/nodvard/deck:{__version__}\n" in dockerfile
    assert "WORKDIR /app" in dockerfile
    assert "NODVARD_DECK_DATA_DIR=/home/container/data" in dockerfile
    assert "chmod 1777 /home/container /home/container/data" in dockerfile
    assert "USER container:container" in dockerfile
    assert "HEALTHCHECK NONE" in dockerfile
    assert "ENTRYPOINT [\"/pelican-entrypoint.sh\"]" in dockerfile


def test_pelican_egg_image_matches_the_code_version():
    from nodvard_deck.version import __version__

    egg = json.loads((PELICAN / "egg-nodvard-deck.json").read_text(encoding="utf-8"))
    assert egg["docker_images"] == {
        "Nodvard Deck stable für Pelican": "ghcr.io/nodvard/deck-pelican:stable",
        f"Nodvard Deck {__version__} für Pelican": f"ghcr.io/nodvard/deck-pelican:{__version__}",
    }
    assert next(iter(egg["docker_images"].values())) == "ghcr.io/nodvard/deck-pelican:stable"


def test_entrypoint_marks_pelican_without_wings_variables(tmp_path, monkeypatch):
    monkeypatch.delenv("P_SERVER_UUID", raising=False)
    monkeypatch.delenv("NODVARD_DECK_PELICAN", raising=False)
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("STARTUP", "server")
        _expand_startup(environment, tmp_path / "data")
        assert os.environ["NODVARD_DECK_PELICAN"] == "1"
    assert "NODVARD_DECK_PELICAN" not in os.environ


@pytest.mark.parametrize("guide", ["docs/19-PELICAN.md", "docs/en/PELICAN.md"])
def test_pelican_guide_uses_the_code_version(guide):
    from nodvard_deck.version import __version__

    text = (ROOT / guide).read_text(encoding="utf-8")
    assert re.findall(r"registry\.example/nodvard-deck-pelican:([^ ]+)", text) == [__version__]


@pytest.mark.parametrize("guide", ["docs/19-PELICAN.md", "docs/en/PELICAN.md"])
def test_pelican_guides_explain_panel_updates_and_release_grants(guide):
    text = (ROOT / guide).read_text(encoding="utf-8")
    for required in (
        "## Updates", "ghcr.io/nodvard/deck-pelican:stable", "control.restart", "P_SERVER_UUID",
        "POST /api/client/servers/{uuid}/power", "freigabe-pelican.json.sig", "--pelican",
        "release_grant.py promote-pelican v<VERSION> --grant-dir .",
        "release_grant.py sync-keys",
        "pelican-dev/wings/blob/main/environment/docker/power.go",
        "pelican-dev/wings/blob/main/environment/docker/container.go",
    ):
        assert required in text
