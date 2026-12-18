"""Echtes sudo statt Attrappe: Die Compose-Installation läuft mit einer Regel für genau den Installationsbefehl.
Die breite Regel auf den Paketmanager reicht auch, lässt aber jeden Aufruf zu.

Die Regel gilt für `nobody` und liegt in einem leeren Ordner, den ein eigener Mount-Namensraum über `/etc/sudoers.d`
legt. Am System ändert sich nichts. Braucht root, sudo, runuser und unshare; in einem Container ohne Mount-Recht wird
übersprungen.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "docker"
USER = "nobody"
real_sudo = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() != 0
    or not all(shutil.which(program) for program in ("sudo", "visudo", "runuser", "unshare", "mount")),
    reason="braucht root, sudo, visudo, runuser und unshare",
)
# In einem frischen Namensraum gilt nur die eigene Regel; danach prüft sudo als `nobody`, ob es den Befehl ohne Passwort
# ausführen dürfte (`-l` führt nichts aus).
CHECK = 'mount --bind "$1" /etc/sudoers.d || exit 90; shift; exec runuser -u nobody -- sudo -n -l "$@"'


@pytest.fixture(autouse=True, scope="module")
def _ext_docker_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_DIR / "src"))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_docker"):
            del sys.modules[name]


@pytest.fixture
def sudo_allows(tmp_path):
    rules = tmp_path / "sudoers.d"
    rules.mkdir(mode=0o750)

    def allows(rule: str, argv: list[str]) -> bool:
        file = rules / "nodvard-test"
        file.write_text(rule + "\n", encoding="utf-8")
        file.chmod(0o440)
        syntax = subprocess.run(["visudo", "-c", "-q", "-f", str(file)], capture_output=True, text=True, check=False)
        assert syntax.returncode == 0, syntax.stderr
        done = subprocess.run(
            ["unshare", "--mount", "--propagation", "private", "sh", "-c", CHECK, "sh", str(rules), *argv],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False,
        )
        if done.returncode == 90 or "unshare failed" in done.stderr:
            pytest.skip(f"kein eigener Mount-Namensraum möglich: {done.stderr.strip()[:200]}")
        return done.returncode == 0

    return allows


PACKAGES = [
    ("apt", "docker-compose-plugin"), ("apt", "docker-compose-v2"),
    ("dnf", "docker-compose-plugin"), ("apk", "docker-cli-compose"), ("pacman", "docker-compose"),
]


def _install_argv(manager: str, package: str) -> list[str]:
    from nodvard_deck_ext_docker import commands

    program = commands.COMPOSE_INSTALL_PROGRAMS[manager]
    if not os.path.exists(program):
        pytest.skip(f"{program} fehlt auf diesem Rechner")
    argv = commands.compose_install(manager, package, sudo=True)
    assert argv[:2] == ["sudo", "-n"]
    return argv[2:]


def _foreign_call(argv: list[str]) -> list[str]:
    """Ein anderer Aufruf desselben Programms; bei apt-get der bekannte Weg zu einer root-Shell."""
    if argv[0] == "apt-get":
        return ["apt-get", "-o", "APT::Update::Pre-Invoke::=/bin/sh", "update"]
    return [argv[0], "--beliebige-option", *argv[1:]]


@pytest.mark.needs_root
@real_sudo
@pytest.mark.parametrize(("manager", "package"), PACKAGES)
def test_the_rule_for_exactly_the_install_command_is_enough(sudo_allows, manager, package):
    """Die empfohlene Regel aus Fehlermeldung und docs/04-API.md lässt genau den Installationsbefehl zu, sonst nichts."""
    from nodvard_deck_ext_docker import commands

    argv = _install_argv(manager, package)
    rule = commands.compose_install_sudo_rule(manager, package, USER)

    assert sudo_allows(rule, argv), f"„{rule}“ erlaubt {argv} nicht"
    assert not sudo_allows(rule, [*argv[:-1], "anderes-paket"])
    assert not sudo_allows(rule, _foreign_call(argv))
    # Gegenprobe: so sah der Befehl vorher aus. Mit `env` davor greift die Regel nicht.
    assert not sudo_allows(rule, ["env", "DEBIAN_FRONTEND=noninteractive", *argv])


@pytest.mark.needs_root
@real_sudo
@pytest.mark.parametrize(("manager", "package"), PACKAGES)
def test_the_broad_rule_is_enough_but_allows_any_call(sudo_allows, manager, package):
    """Die Alternative auf den Paketmanager reicht auch, lässt aber jeden Aufruf zu. Darum heißt sie in Fehlermeldung
    und Doku „praktisch root“."""
    from nodvard_deck_ext_docker import commands

    argv = _install_argv(manager, package)
    rule = commands.package_manager_sudo_rule(manager, USER)

    assert sudo_allows(rule, argv), f"„{rule}“ erlaubt {argv} nicht"
    assert sudo_allows(rule, _foreign_call(argv))
    assert not sudo_allows(rule, ["env", "DEBIAN_FRONTEND=noninteractive", *argv])
