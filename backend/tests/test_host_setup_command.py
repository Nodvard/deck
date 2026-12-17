"""Der kopierte Einrichtungsbefehl bleibt in kurzen Terminalzeilen ausführbar."""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from test_core_ssh_stdin import login_shell
from test_host_setup_helpers import USER, _helper_sandbox
from test_host_setup_script import KEY, NO_PROCESSES, _command_script, _stub, needs_sh

from nodvard_deck.ext import discovery
from nodvard_deck.ext.root_helpers import RootHelperFile, read_root_helper
from nodvard_deck.services import host_setup
from nodvard_deck.services.host_setup import build_setup_script

ROOT = Path(__file__).resolve().parents[2]


def _shield() -> RootHelperFile:
    found = next(ext for ext in discovery.scan_directory(ROOT / "extensions") if ext.id == "shield")
    helper = read_root_helper(found)
    assert helper is not None
    return helper


@pytest.mark.parametrize("with_shield", [False, True], ids=["ohne-shield", "mit-shield"])
def test_setup_command_fits_terminal_lines(with_shield):
    helpers = [_shield()] if with_shield else []
    script, command = build_setup_script("deck", KEY, sudo=True, helpers=helpers, full_sudo=True)
    legacy = 'S=; [ "$(id -u)" = 0 ] || S=sudo; $S sh -c ' + shlex.quote("; ".join(script.split("\n")))
    longest = max(len(line.encode("utf-8")) for line in command.splitlines())
    print(f"Shield={with_shield}: bisher {len(legacy)} Zeichen, {len(legacy.encode('utf-8'))} Byte; längste Zeile {longest} Byte")
    assert "\n" not in legacy
    assert len(legacy.encode("utf-8")) > 4095
    assert longest <= 1000
    assert _command_script(command) == "; ".join(script.split("\n"))


@pytest.mark.parametrize("user", ["deck", "root"])
@pytest.mark.parametrize("report_state", [False, True])
@pytest.mark.parametrize("full_sudo", [False, True])
def test_short_lines_preserve_long_keys_and_helper_data(user, report_state, full_sudo):
    script, command = build_setup_script(
        user, "ssh-rsa " + "A" * 8192 + " nodvard@server", groups=("docker", "video"),
        sudo=True, helpers=[_shield()], full_sudo=full_sudo, report_state=report_state,
        drop_full_rule=user != "root" and not full_sudo,
    )
    assert max(len(line.encode("utf-8")) for line in command.splitlines()) <= 1000
    assert _command_script(command) == "; ".join(script.split("\n"))


@needs_sh
@pytest.mark.parametrize("shell", ["bash", "dash"])
@pytest.mark.parametrize("as_root", [False, True], ids=["sudo", "root"])
@pytest.mark.parametrize("helper_state", ["ohne", "shield", "falsche-prüfsumme"])
def test_copied_setup_command_runs_in_shell(tmp_path, monkeypatch, shell, as_root, helper_state):
    argv, _ = login_shell(shell, tmp_path)
    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path)
    _stub(bin_dir / "id", f'case "$1" in -u) echo {0 if as_root else 1000};; -gn) echo {USER};; esac\n')
    sudo = bin_dir / "sudo"
    sudo_body = sudo.read_text().split("\n", 1)[1]
    _stub(sudo, '[ "$1" != sh ] || { shift; exec sh "$@"; }\n' + sudo_body)
    monkeypatch.setattr(host_setup, "_KEY_OPTIONS", host_setup._KEY_OPTIONS.replace(host_setup._PROC_COMMS, NO_PROCESSES))
    helpers = [] if helper_state == "ohne" else [_shield()]
    damaged = helper_state == "falsche-prüfsumme"
    if damaged:
        helpers = [replace(helpers[0], sha256="0" * 64)]
    _, command = build_setup_script(USER, KEY, sudo=bool(helpers), helpers=helpers, helper_dir=str(helper_dir))
    assert max(len(line.encode("utf-8")) for line in command.splitlines()) <= 1000
    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
    done = subprocess.run([*argv, "-c", command], capture_output=True, text=True, env=env, timeout=30)
    assert done.returncode == (1 if damaged else 0), done.stdout + done.stderr
    assert (tmp_path / "home/.ssh/authorized_keys").read_text() == f"restrict,pty {KEY}\n"
    installed = helper_dir / "shield-root"
    rule = captured / "nodvard_shield_deck"
    if helpers and not damaged:
        assert installed.read_bytes() == helpers[0].text.encode("ascii")
        assert rule.read_text() == host_setup.helper_rule(USER, helpers[0], str(helper_dir))
    else:
        assert not installed.exists() and not rule.exists()
    if damaged:
        assert "Die Datei ließ sich nicht prüfen oder nicht sicher ablegen." in done.stdout
        assert "Fertig." not in done.stdout
    else:
        assert "Fertig." in done.stdout
        again = subprocess.run([*argv, "-c", command], capture_output=True, text=True, env=env, timeout=30)
        assert again.returncode == 0, again.stdout + again.stderr
        assert (tmp_path / "home/.ssh/authorized_keys").read_text() == f"restrict,pty {KEY}\n"
        assert host_setup.KEY_ADDED not in again.stdout
    assert "NOPASSWD: ALL" not in "".join(path.read_text() for path in captured.iterdir())
    assert "useradd" not in log.read_text()


@pytest.mark.parametrize(
    ("doc", "heading", "short_lines", "own_account", "root_login"),
    [
        (
            "docs/11-ERST-EINRICHTUNG.md", "### 3.3 ", "höchstens 1000 Zeichen",
            "mit deinem eigenen Konto mit sudo", "musst du `PermitRootLogin` nicht freigeben",
        ),
        (
            "docs/en/FIRST-SETUP.md", "### 3.3 ", "at most 1000 characters",
            "with your own account with sudo", "does not require enabling `PermitRootLogin`",
        ),
    ],
    ids=["deutsch", "englisch"],
)
def test_setup_docs_explain_short_lines_and_own_account(doc, heading, short_lines, own_account, root_login):
    section = (ROOT / doc).read_text(encoding="utf-8").split(heading, 1)[1].split("### 3.4 ", 1)[0]
    assert short_lines in section
    assert own_account in section and root_login in section
    assert "`PermitRootLogin no`" in section and "`nodvard`" in section
    assert "Einzeiler" not in section and "one-liner" not in section
