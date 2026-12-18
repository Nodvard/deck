from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "docker"
APT_INSTALL = [
    "apt-get", "-y", "--no-remove",
    "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold", "install",
]


@pytest.fixture(autouse=True, scope="module")
def _ext_docker_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_DIR / "src"))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_docker"):
            del sys.modules[name]


@pytest.mark.parametrize(("manager", "package", "query", "install"), [
    ("apt", "docker-compose-plugin", ["apt-cache", "policy", "docker-compose-plugin"],
     [*APT_INSTALL, "docker-compose-plugin"]),
    ("apt", "docker-compose-v2", ["apt-cache", "policy", "docker-compose-v2"],
     [*APT_INSTALL, "docker-compose-v2"]),
    ("dnf", "docker-compose-plugin", ["dnf", "list", "--available", "docker-compose-plugin"],
     ["dnf", "-y", "install", "docker-compose-plugin"]),
    ("apk", "docker-cli-compose", ["apk", "search", "--exact", "docker-cli-compose"],
     ["apk", "add", "docker-cli-compose"]),
    ("pacman", "docker-compose", ["pacman", "-Si", "docker-compose"],
     ["pacman", "-S", "--needed", "--noconfirm", "docker-compose"]),
])
@pytest.mark.parametrize("sudo", [False, True])
def test_compose_package_commands(manager, package, query, install, sudo):
    from nodvard_deck_ext_docker import commands

    assert commands.compose_install_query(manager, package) == ["env", "LC_ALL=C", *query]
    assert commands.compose_install(manager, package, sudo=sudo) == (["sudo", "-n"] if sudo else []) + install


APT_RULE_ARGS = (
    r"-y --no-remove -o Dpkg\:\:Options\:\:\=--force-confdef -o Dpkg\:\:Options\:\:\=--force-confold install"
)


@pytest.mark.parametrize(("manager", "package", "program", "exact"), [
    ("apt", "docker-compose-plugin", "/usr/bin/apt-get", f"{APT_RULE_ARGS} docker-compose-plugin"),
    ("apt", "docker-compose-v2", "/usr/bin/apt-get", f"{APT_RULE_ARGS} docker-compose-v2"),
    ("dnf", "docker-compose-plugin", "/usr/bin/dnf", "-y install docker-compose-plugin"),
    ("apk", "docker-cli-compose", "/sbin/apk", "add docker-cli-compose"),
    ("pacman", "docker-compose", "/usr/bin/pacman", "-S --needed --noconfirm docker-compose"),
])
def test_package_manager_follows_sudo_directly(manager, package, program, exact):
    """Hinter `sudo -n` steht weder `env` noch eine Shell. Die empfohlene Regel nennt genau diesen Befehl, die breite
    Regel nur den Paketmanager."""
    from nodvard_deck_ext_docker import commands

    argv = commands.compose_install(manager, package, sudo=True)
    assert argv[:3] == ["sudo", "-n", program.rsplit("/", 1)[1]]
    assert not {"env", "sh", "bash", "-c"} & set(argv)
    assert not any(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word) for word in argv), "keine Umgebungsvariable"
    assert commands.compose_install_sudo_rule(manager, package, "deck") == f"deck ALL=(root) NOPASSWD: {program} {exact}"
    assert commands.package_manager_sudo_rule(manager, "deck") == f"deck ALL=(root) NOPASSWD: {program}"


def test_compose_checks():
    from nodvard_deck_ext_docker import commands

    assert commands.compose_install_detect() == (
        "if command -v apt-get >/dev/null 2>&1; then echo apt; "
        "elif command -v dnf >/dev/null 2>&1; then echo dnf; "
        "elif command -v apk >/dev/null 2>&1; then echo apk; "
        "elif command -v pacman >/dev/null 2>&1; then echo pacman; fi"
    )
    assert commands.compose_install_uid() == ["id", "-u"]
    assert commands.compose_version() == ["docker", "compose", "version", "--short"]


@pytest.mark.parametrize(("manager", "package"), [
    ("yum", "docker-compose-plugin"),
    ("apt; id", "docker-compose-plugin"),
    ("apt", "docker-compose-plugin; id"),
    ("apt", "--allow-remove-essential"),
    ("dnf", "docker-compose-v2"),
    ("apk", "docker-compose-plugin"),
    ("pacman", "docker-cli-compose"),
])
def test_compose_package_commands_reject_unknown_values(manager, package):
    from nodvard_deck_ext_docker import commands

    with pytest.raises(ValueError):
        commands.compose_install_query(manager, package)
    with pytest.raises(ValueError):
        commands.compose_install(manager, package, sudo=True)


def test_api_docs_name_the_sudo_rules_that_match_the_commands():
    """Die Zeilen in docs/04-API.md folgen aus den echten Befehlen; ob sudo sie annimmt, prüft
    `test_ext_docker_compose_install_sudo.py` mit echtem sudo."""
    from nodvard_deck_ext_docker import commands

    doc = (Path(__file__).resolve().parents[2] / "docs" / "04-API.md").read_text(encoding="utf-8")
    section = doc.partition("### Compose nachinstallieren")[2].split("\n### ", 1)[0]
    exact = [
        commands.compose_install_sudo_rule(manager, package, "deck")
        for manager, packages in commands.COMPOSE_PACKAGES.items() for package in packages
    ]
    # Zuerst und als Empfehlung die Regeln für genau den Installationsbefehl, als eigener Block.
    assert f"```\n{chr(10).join(exact)}\n```" in section
    assert "Empfohlen ist eine Regel für genau den Installationsbefehl" in section
    # Ehrlich, wo der Befehl steht: im Vorschlag unter „Aktionen“, nicht im Update-Fenster.
    assert "Den Befehl zeigt der Vorschlag unter „Aktionen“, das Update-Fenster zeigt ihn nicht." in section
    assert "bei der Freigabe angezeigt" not in section
    # Danach die breite Regel, ausdrücklich als praktisch root.
    broad = section.index(f"`{commands.package_manager_sudo_rule('apt', 'deck')}`")
    assert broad > section.index(exact[-1])
    assert "praktisch root" in section[broad:broad + 400]
    for program in commands.COMPOSE_INSTALL_PROGRAMS.values():
        assert program in section[broad:broad + 400]
