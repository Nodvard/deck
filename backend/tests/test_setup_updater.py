"""Einrichtung des Installationsschlüssels über Compose."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from nodvard_deck import changelog
from nodvard_deck.core import updater_signing

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/setup-updater.sh"
needs_bash = pytest.mark.skipif(os.name != "posix" or shutil.which("bash") is None, reason="braucht Bash unter POSIX")


@pytest.fixture
def setup_env(tmp_path):
    data = tmp_path / "data"
    state = tmp_path / "state"
    data.mkdir()
    state.mkdir()
    docker = tmp_path / "docker"
    docker.write_text(f"#!{sys.executable}\n" + '''
import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
with open("calls.jsonl", "a") as log:
    log.write(json.dumps(args) + "\\n")
if "nodvard_deck.core.updater_signing" in args:
    mode = os.environ.get("KEY_OUTPUT")
    if mode is not None:
        print(mode)
        sys.exit(int(os.environ.get("KEY_EXIT", "0")))
    user = args[args.index("--user") + 1] if "--user" in args else f"{os.getuid()}:{os.getgid()}"
    uid, gid = map(int, user.split(":"))
    def run_as_user():
        if os.geteuid() == 0:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
    command = args[args.index("python") + 1:]
    sys.exit(subprocess.run([sys.executable, *command], preexec_fn=run_as_user, check=False).returncode)
elif "sh" in args:
    print(os.environ.get("DECK_APP_USER", f"{os.getuid()}:{os.getgid()}"))
    sys.exit(int(os.environ.get("USER_EXIT", "0")))
else:
    if os.environ.get("INSTALL_EXIT"):
        sys.exit(int(os.environ["INSTALL_EXIT"]))
    args[args.index("-c") + 2] = str(Path.cwd() / "state")
    if os.environ.get("DENY_HELPER_KEY"):
        index = args.index("-c") + 1
        args[index] = "import os, errno\\n" + \
            "def deny(*args, **kwargs): raise PermissionError(errno.EACCES, 'Zugriff verweigert')\\n" + \
            "os.open = deny\\nexec(" + repr(args[index]) + ")"
args = args[args.index("python") + 1:]
sys.exit(subprocess.run([sys.executable, *args], check=False).returncode)
''', encoding="utf-8")
    docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
           "NODVARD_DECK_DATA_DIR": str(data)}
    return tmp_path, data, state, env


def run_setup(setup_env, *args, **extra):
    directory, _data, _state, env = setup_env
    return subprocess.run(["bash", str(SCRIPT), *args], cwd=directory, env={**env, **extra},
                          capture_output=True, text=True, check=False, timeout=30)


def calls(setup_env):
    return [json.loads(line) for line in (setup_env[0] / "calls.jsonl").read_text().splitlines()]


@needs_bash
def test_setup_creates_and_installs_the_key_once(setup_env):
    _directory, data, state, _env = setup_env
    for attempt in range(2):
        done = run_setup(setup_env)
        assert done.returncode == 0, done.stderr
        public = updater_signing.public_key(updater_signing.load_key(data)).hex()
        assert (state / "request-key.pub").read_text() == public + "\n"
        assert (state / "request-key.pub").stat().st_mode & 0o777 == 0o600
        if attempt == 0:
            first_key = (data / updater_signing.KEY_NAME).read_bytes()
    assert (data / updater_signing.KEY_NAME).read_bytes() == first_key
    assert sorted(p.name for p in setup_env[0].iterdir()) == ["calls.jsonl", "data", "docker", "state"]
    assert calls(setup_env)[1] == ["compose", "exec", "-T", "--user", f"{os.getuid()}:{os.getgid()}",
                                  "nodvard-deck", "python", "-m", "nodvard_deck.core.updater_signing"]
    assert calls(setup_env)[2][:7] == ["compose", "exec", "-T", "--user", "0:0", "updater", "python"]
    assert "bereit" not in done.stdout


@needs_bash
def test_setup_uses_the_configured_deck_user_and_service(setup_env):
    done = run_setup(setup_env, "mein-deck")
    assert done.returncode == 0, done.stderr
    assert calls(setup_env)[1][5] == "mein-deck"
    assert calls(setup_env)[1][4] == f"{os.getuid()}:{os.getgid()}"


@needs_bash
@pytest.mark.parametrize("uppercase", [False, True])
def test_an_existing_public_key_without_newline_is_kept(setup_env, uppercase):
    public = updater_signing.prepare_key(setup_env[1]).hex()
    if uppercase:
        public = public.upper()
    path = setup_env[2] / "request-key.pub"
    path.write_text(public)
    path.chmod(0o600)
    done = run_setup(setup_env)
    assert done.returncode == 0, done.stderr
    assert path.read_text() == public


@needs_bash
def test_extra_arguments_do_not_call_docker(setup_env):
    done = run_setup(setup_env, "deck", "updater")
    assert done.returncode == 2
    assert "Aufruf:" in done.stderr
    assert not (setup_env[0] / "calls.jsonl").exists()


@needs_bash
@pytest.mark.parametrize(("output", "exit_code"), [("", "0"), ("keine Schlüsselausgabe", "0"), ("ab" * 32, "1")])
def test_generation_errors_never_reach_the_helper(setup_env, output, exit_code):
    done = run_setup(setup_env, KEY_OUTPUT=output, KEY_EXIT=exit_code)
    assert done.returncode != 0
    assert len(calls(setup_env)) == 2
    assert not list(setup_env[2].iterdir())
    assert "hinterlegt" not in done.stdout
    assert "Protokolle" in done.stderr
    if exit_code != "0":
        assert "laufenden Deck-Container" in done.stderr


@needs_bash
def test_invalid_private_keys_are_preserved(setup_env):
    key = setup_env[1] / updater_signing.KEY_NAME
    key.write_bytes(b"kaputt")
    done = run_setup(setup_env)
    assert done.returncode != 0
    assert key.read_bytes() == b"kaputt"
    assert len(calls(setup_env)) == 2


@needs_bash
@pytest.mark.parametrize("original", ["ab" * 32 + "\n", "", "kaputt", "ab" * 33])
def test_a_different_or_invalid_helper_key_is_not_replaced(setup_env, original):
    path = setup_env[2] / "request-key.pub"
    path.write_text(original)
    path.chmod(0o600)
    done = run_setup(setup_env)
    assert done.returncode != 0
    if original == "ab" * 32 + "\n":
        assert "passt nicht zu Deck" in done.stderr
        assert "Schlüsselwechsel" in done.stderr
    else:
        assert "leer oder beschädigt" in done.stderr
        assert "Schlüsselwechsel" not in done.stderr
        assert "rm /state/request-key.pub" in done.stderr
    assert path.read_text() == original
    assert "hinterlegt" not in done.stdout


@needs_bash
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory", "mode"])
def test_unsafe_helper_keys_are_not_changed(setup_env, kind):
    state = setup_env[2]
    original = setup_env[0] / "original.pub"
    original.write_text("ab" * 32 + "\n")
    path = state / "request-key.pub"
    if kind == "symlink":
        path.symlink_to(original)
    elif kind == "hardlink":
        os.link(original, path)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_text(original.read_text())
        path.chmod(0o644)
    done = run_setup(setup_env)
    assert done.returncode != 0
    assert original.read_text() == "ab" * 32 + "\n"
    assert "hinterlegt" not in done.stdout
    assert "Traceback" not in done.stderr
    if kind == "symlink":
        assert "Verweis oder nicht lesbar" in done.stderr
        assert "rm /state/request-key.pub" in done.stderr
    else:
        assert "chmod 600" in done.stderr


@needs_bash
def test_installation_errors_are_not_reported_as_success(setup_env):
    done = run_setup(setup_env, INSTALL_EXIT="1")
    assert done.returncode != 0
    assert "hinterlegt" not in done.stdout
    assert "Update-Helfer ist nicht erreichbar" in done.stderr
    assert "docker compose logs updater" in done.stderr


@needs_bash
def test_unreadable_helper_key_has_a_repair_hint(setup_env):
    done = run_setup(setup_env, DENY_HELPER_KEY="1")
    assert done.returncode != 0
    assert "Verweis oder nicht lesbar" in done.stderr
    assert "rm /state/request-key.pub" in done.stderr
    assert "Traceback" not in done.stderr
    assert not list(setup_env[2].iterdir())


@needs_bash
def test_container_mode_errors_name_the_right_helper(setup_env):
    done = run_setup(setup_env, "--deck-container", "stack-deck-1", "--updater-container", "stack-updater-1",
                     INSTALL_EXIT="1")
    assert done.returncode != 0
    assert "docker logs stack-updater-1" in done.stderr
    assert "docker compose logs" not in done.stderr


@needs_bash
def test_setup_accepts_direct_container_names_without_compose(setup_env):
    done = run_setup(setup_env, "--deck-container", "stack-deck-1", "--updater-container", "stack-updater-1")
    assert done.returncode == 0, done.stderr
    public = updater_signing.public_key(updater_signing.load_key(setup_env[1])).hex()
    assert (setup_env[2] / "request-key.pub").read_text() == public + "\n"
    assert calls(setup_env)[1] == ["exec", "-i", "--user", f"{os.getuid()}:{os.getgid()}",
                                  "stack-deck-1", "python", "-m", "nodvard_deck.core.updater_signing"]
    assert calls(setup_env)[2][:6] == ["exec", "-i", "--user", "0:0", "stack-updater-1", "python"]


@needs_bash
@pytest.mark.parametrize("user,exit_code", [("", "0"), ("kein-benutzer", "0"), ("1000:1000", "1")])
def test_invalid_user_detection_never_generates_a_key(setup_env, user, exit_code):
    done = run_setup(setup_env, DECK_APP_USER=user, USER_EXIT=exit_code)
    assert done.returncode != 0
    assert len(calls(setup_env)) == 1
    assert not list(setup_env[1].iterdir())
    assert not list(setup_env[2].iterdir())


@needs_bash
@pytest.mark.needs_root
@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="braucht Benutzerwechsel als root")
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("container_mode", [False, True])
@pytest.mark.parametrize("user", ["1000:1000", "1234:2345"])
def test_private_key_can_be_loaded_by_the_application(setup_env, existing, container_mode, user):
    directory, data, _state, _env = setup_env
    uid, gid = map(int, user.split(":"))
    for parent in [directory.parent.parent, directory.parent, directory]:
        parent.chmod(parent.stat().st_mode | 0o111)
    os.chown(data, uid, gid)

    def run_as_user():
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)

    if existing:
        updater_signing.prepare_key(data)
        os.chown(data / updater_signing.KEY_NAME, uid, gid)
    before = (data / updater_signing.KEY_NAME).read_bytes() if existing else None
    args = ("--deck-container", "deck", "--updater-container", "updater") if container_mode else ()
    done = run_setup(setup_env, *args, DECK_APP_USER=user)
    assert done.returncode == 0, done.stderr
    key = data / updater_signing.KEY_NAME
    assert (key.stat().st_uid, key.stat().st_gid, key.stat().st_mode & 0o777) == (uid, gid, 0o600)
    check_key = (
        "import sys; from pathlib import Path; "
        "from nodvard_deck.core.updater_signing import load_key; load_key(Path(sys.argv[1]))"
    )
    loaded = subprocess.run(
        [sys.executable, "-c", check_key, str(data)],
        preexec_fn=run_as_user, capture_output=True, text=True, check=False, timeout=30,
    )
    assert loaded.returncode == 0, loaded.stderr
    if existing:
        assert key.read_bytes() == before


@pytest.mark.skipif(shutil.which("node") is None or shutil.which("bash") is None, reason="braucht Node und Bash")
def test_setup_docker_arguments_at_the_native_process_boundary():
    done = subprocess.run(["node", "--test", str(ROOT / "scripts/test_setup_updater.mjs")],
                          capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr


@needs_bash
@pytest.mark.parametrize("args", [
    ("--deck-container",), ("--deck-container", "deck"),
    ("--updater-container", "updater"), ("--unknown",),
    ("deck", "--deck-container", "deck", "--updater-container", "updater"),
])
def test_incomplete_container_arguments_do_not_call_docker(setup_env, args):
    done = run_setup(setup_env, *args)
    assert done.returncode == 2
    assert "Aufruf:" in done.stderr
    assert not (setup_env[0] / "calls.jsonl").exists()


def test_updater_setup_changelog_describes_the_instructions():
    loaded = changelog.load_changelog()
    entries = [*loaded.unreleased, *(entry for release in loaded.versions for entry in release.entries)]
    assert any(
        entry.kind == "dokumentation"
        and "Die Anleitung zum Update-Helfer" in entry.text
        and "Schlüssel für Updates" in entry.text
        for entry in entries
    )


def test_setup_instructions_explain_shell_containers_and_script_output():
    text = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
    setup = text.split("**Einrichten", 1)[1].split("**Selbsttest:**", 1)[0]
    assert "Git Bash" in setup and "WSL" in setup
    assert "--deck-container" in setup and "--updater-container" in setup
    assert "Die Meldung des Skripts" in setup
    assert "/vX.Y.Z/deploy/setup-updater.sh" in setup
    assert "404" in setup and "Handbefehle" in setup


def test_all_setup_paths_install_the_key_before_checking_readiness():
    text = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
    cli = text.split("**Einrichten", 1)[1].split("Rootless Docker:", 1)[0]
    assert cli.index("bash setup-updater.sh") < cli.index("„Update-Helfer: bereit“")
    gui = text.split("Portainer und Synology:**", 1)[1].split("**Selbsttest:**", 1)[0]
    assert "setup-updater.sh" in gui and "SSH" in gui
    compose = (ROOT / "deploy/compose.standalone-mit-helfer.yml").read_text(encoding="utf-8")
    assert "setup-updater.sh" in compose
