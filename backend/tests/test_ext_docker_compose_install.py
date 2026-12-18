from __future__ import annotations

import asyncio
import shlex
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from docker_stack_fakes import EXT_DIR, FakeSettings, login
from docker_stack_fakes import docker_on as docker_fixture
from nodvard_sdk.actions import ActionRequest
from nodvard_sdk.types import Actor, ExecResult, Risk

SSH_IDENTITY = "test-ssh-identity"
APT_INSTALL = [
    "apt-get", "-y", "--no-remove",
    "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold", "install",
]
APT_RULE_ARGS = r"-y --no-remove -o Dpkg\:\:Options\:\:\=--force-confdef -o Dpkg\:\:Options\:\:\=--force-confold install"
docker_on = docker_fixture


def result(stdout="", stderr="", code=0, *, connection_lost=False):
    return ExecResult(exit_code=code, stdout=stdout, stderr=stderr, duration_ms=3, connection_lost=connection_lost)


@pytest.fixture(autouse=True, scope="module")
def _ext_docker_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_DIR / "src"))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_docker"):
            del sys.modules[name]


class Ctx:
    def __init__(self, manager="apt", package="docker-compose-plugin", uid="1000", tags=("docker",)):
        self.manager, self.package, self.uid = manager, package, uid
        self.calls = []
        self.install_result = result()
        self.before_install_result = result(code=1)
        self.verify_result = result("v2.29.1\n")
        self.compose_installed = False
        self.install_inputs = []
        self.host = SimpleNamespace(id="h1", name="pi", display_name=None, tags=list(tags), credential_username="deck")
        self.hosts = SimpleNamespace(get=self.get_host)
        self.settings = FakeSettings()
        self.exec = SimpleNamespace(run=self.run, run_argv=self.run_argv, read_access=lambda host, **kwargs: nullcontext())

    async def get_host(self, ref):
        return self.host if ref == self.host.id else None

    async def run(self, host, command, timeout_s=60, *, expected_ssh_identity=None):
        from nodvard_deck_ext_docker.compose_install import DETECT_COMMAND

        assert command == DETECT_COMMAND
        self.calls.append(command)
        return result(self.manager + "\n")

    async def run_argv(self, host, argv, *, stdin=None, timeout_s=60, expected_ssh_identity=None):
        self.calls.append(argv)
        if argv == ["id", "-u"]:
            return result(self.uid + "\n")
        if argv[:2] == ["env", "LC_ALL=C"]:
            if argv[-1] != self.package:
                return result("  Candidate: (none)\n") if self.manager == "apt" else result(code=1)
            return result("  Candidate: 2.29.1-1\n" if self.manager == "apt" else self.package + " 2.29.1\n")
        if argv == ["docker", "compose", "version", "--short"]:
            return self.verify_result if self.compose_installed else self.before_install_result
        self.install_inputs.append((stdin, timeout_s))
        if self.install_result.exit_code == 0:
            self.compose_installed = True
        return self.install_result


def request(command, **changes):
    from nodvard_deck_ext_docker.compose_install import ACTION_TYPE

    return ActionRequest(**{
        "action_type": ACTION_TYPE, "host_ref": "h1", "risk": Risk.HIGH,
        "proposed_by": Actor.user("u1"), "reason": "Compose installieren",
        "payload": {"command": command, "ssh_identity": SSH_IDENTITY}, **changes,
    })


@pytest.mark.parametrize(("manager", "package", "argv"), [
    ("apt", "docker-compose-plugin", [*APT_INSTALL, "docker-compose-plugin"]),
    ("apt", "docker-compose-v2", [*APT_INSTALL, "docker-compose-v2"]),
    ("dnf", "docker-compose-plugin", ["dnf", "-y", "install", "docker-compose-plugin"]),
    ("apk", "docker-cli-compose", ["apk", "add", "docker-cli-compose"]),
    ("pacman", "docker-compose", ["pacman", "-S", "--needed", "--noconfirm", "docker-compose"]),
])
@pytest.mark.parametrize("uid", ["0", "1000"])
async def test_commands_and_verification(manager, package, argv, uid, monkeypatch):
    from nodvard_deck_ext_docker import commands
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx(manager, package, uid)
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    install = ([] if uid == "0" else ["sudo", "-n"]) + argv
    assert plan.command == shlex.join(install)
    assert plan.sudo is (uid != "0")
    assert all(call[:2] == ["env", "LC_ALL=C"] or call == ["id", "-u"] for call in ctx.calls if isinstance(call, list))
    ctx.calls.clear()
    build = commands.compose_install
    built = []

    def compose_install(manager, package, *, sudo):
        command = build(manager, package, sudo=sudo)
        built.append((manager, package, sudo, command))
        return command

    monkeypatch.setattr(commands, "compose_install", compose_install)
    done = await executor.execute(request(plan.command))
    assert built == [(manager, package, uid != "0", install)] * 2
    assert ctx.calls[-2] is built[-1][3]
    assert done.success and "Update erneut starten" in done.output
    assert ctx.calls[-2:] == [install, ["docker", "compose", "version", "--short"]]
    assert ctx.install_inputs == [(b"", 600)], "Eingabe geschlossen, damit kein Paketmanager auf Antwort wartet"


@pytest.mark.parametrize("manager", ["", "yum", "apt; touch /tmp/falsch", "apt\ndnf"])
async def test_unknown_manager_changes_nothing(manager):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx(manager)
    with pytest.raises(ValueError, match="Docker-Doku"):
        await ComposeInstallExecutor(ctx).plan(ctx.host)
    assert len(ctx.calls) == 1


@pytest.mark.parametrize(("manager", "queries"), [
    ("apt", [["apt-cache", "policy", "docker-compose-plugin"], ["apt-cache", "policy", "docker-compose-v2"]]),
    ("dnf", [["dnf", "list", "--available", "docker-compose-plugin"]]),
    ("apk", [["apk", "search", "--exact", "docker-cli-compose"]]),
    ("pacman", [["pacman", "-Si", "docker-compose"]]),
])
async def test_missing_package_changes_nothing(manager, queries):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx(manager, package=None)
    with pytest.raises(ValueError, match="Kein Compose-v2-Paket.*Docker-Doku"):
        await ComposeInstallExecutor(ctx).plan(ctx.host)
    assert [call for call in ctx.calls if isinstance(call, list)] == [["env", "LC_ALL=C", *query] for query in queries]


async def test_only_the_package_manager_runs_behind_sudo():
    """Nur der Paketmanager läuft mit sudo, mit geschlossener Eingabe. Ob echtes sudo die Regel für genau diesen Befehl
    annimmt, prüft `test_ext_docker_compose_install_sudo.py`."""
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    install = ["sudo", "-n", *APT_INSTALL, "docker-compose-plugin"]
    allowed = [
        ["env", "LC_ALL=C", "apt-cache", "policy", "docker-compose-plugin"],
        ["id", "-u"],
        ["docker", "compose", "version", "--short"],
        install,
    ]

    async def run_argv(host, argv, **kwargs):
        assert argv in allowed
        return await ctx.run_argv(host, argv, **kwargs)

    ctx.exec.run_argv = run_argv
    plan = await executor.plan(ctx.host)
    done = await executor.execute(request(plan.command))
    assert done.success
    assert ctx.calls.count(install) == 1
    assert ctx.install_inputs == [(b"", 600)]


@pytest.mark.parametrize("stderr", [
    # Mit echtem sudo 1.9.13 belegt: ohne Regel, Regel ohne NOPASSWD und Regel für ein anderes Programm.
    "sudo: a password is required",
    "Sorry, user deck is not allowed to execute '/usr/bin/apt-get -y install x' as root on pi.",
    "sudo: a terminal is required to read the password; either use the -S option to read from standard input",
])
@pytest.mark.parametrize(("manager", "package", "program", "args"), [
    ("apt", "docker-compose-plugin", "/usr/bin/apt-get", APT_RULE_ARGS + " docker-compose-plugin"),
    ("apt", "docker-compose-v2", "/usr/bin/apt-get", APT_RULE_ARGS + " docker-compose-v2"),
    ("dnf", "docker-compose-plugin", "/usr/bin/dnf", "-y install docker-compose-plugin"),
    ("apk", "docker-cli-compose", "/sbin/apk", "add docker-cli-compose"),
    ("pacman", "docker-compose", "/usr/bin/pacman", "-S --needed --noconfirm docker-compose"),
])
async def test_install_reports_sudo_denial_with_the_exact_rule_first(stderr, manager, package, program, args):
    """Zuerst die Regel für genau den Installationsbefehl; die breite Regel nur mit dem Hinweis „praktisch root“."""
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx(manager, package)
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.install_result = result(stderr=stderr, code=1)
    done = await executor.execute(request(plan.command))
    assert not done.success and done.error == (
        "Root-Rechte fehlen für diesen Installationsbefehl. Erlaube dem SSH-Benutzer passwortloses sudo genau für den "
        f"Installationsbefehl dieser Aktion, mit der Zeile „deck ALL=(root) NOPASSWD: {program} {args}“ in einer Datei "
        f"unter /etc/sudoers.d/. Eine Regel nur auf {program} ohne Argumente reicht auch, erlaubt aber jeden Aufruf des "
        "Paketmanagers und ist damit praktisch root."
    )
    assert ctx.calls[-1] == list(plan.argv)
    assert stderr in done.output


@pytest.mark.parametrize(("stderr", "code", "error"), [
    # Mit echtem sudo und echten Shells belegt (Debian 12): sudo fehlt, dann meldet die Shell mit Code 127.
    ("sh: 1: sudo: not found\n", 127,
     "sudo ist auf dem Server nicht installiert. Installiere sudo oder nutze für diesen Server einen Zugang als root."),
    ("bash: line 1: sudo: command not found\n", 127,
     "sudo ist auf dem Server nicht installiert. Installiere sudo oder nutze für diesen Server einen Zugang als root."),
    # `Defaults requiretty`: eine NOPASSWD-Regel hilft nicht, `Defaults:deck !requiretty` schon.
    ("sudo: sorry, you must have a tty to run sudo\n", 1,
     "sudo verlangt auf dem Server ein Terminal (requiretty), Deck arbeitet ohne. Schalte das für den SSH-Benutzer ab, "
     "mit der Zeile „Defaults:deck !requiretty“ in einer Datei unter /etc/sudoers.d/."),
])
async def test_install_reports_the_sudo_cause_without_a_useless_rule(stderr, code, error):
    """Fehlt sudo oder verlangt es ein Terminal, führt eine sudoers-Zeile für den Befehl ins Leere."""
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.install_result = result(stderr=stderr, code=code)
    done = await executor.execute(request(plan.command))
    assert not done.success and done.error == error
    assert "NOPASSWD" not in done.error
    assert done.output == stderr and done.exit_code == code


async def test_sudo_hint_without_a_known_user_name():
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    ctx.host.credential_username = None
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.install_result = result(stderr="sudo: a password is required", code=1)
    done = await executor.execute(request(plan.command))
    assert f"„<Benutzer> ALL=(root) NOPASSWD: /usr/bin/apt-get {APT_RULE_ARGS} docker-compose-plugin“" in done.error


async def test_failure_as_root_does_not_blame_sudo():
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx(uid="0")
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.install_result = result(stderr="Sorry, user deck is not allowed to execute", code=1)
    done = await executor.execute(request(plan.command))
    assert done.error == "Compose konnte nicht installiert werden. Prüfe die Ausgabe unter „Aktionen“."


@pytest.mark.parametrize("concurrent", [False, True])
async def test_two_approvals_only_install_once(concurrent):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    first = ComposeInstallExecutor(ctx)
    second = ComposeInstallExecutor(ctx)
    plan = await first.plan(ctx.host)
    install = list(plan.argv)

    async def run_argv(host, argv, **kwargs):
        if argv == install:
            await asyncio.sleep(0)
        return await ctx.run_argv(host, argv, **kwargs)

    ctx.exec.run_argv = run_argv
    if concurrent:
        outcomes = await asyncio.gather(first.execute(request(plan.command)), second.execute(request(plan.command)))
    else:
        outcomes = [await first.execute(request(plan.command)), await second.execute(request(plan.command))]

    assert all(outcome.success for outcome in outcomes)
    assert ctx.calls.count(install) == 1


async def test_already_installed_without_a_package_candidate():
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.compose_installed = True
    ctx.package = None
    ctx.calls.clear()

    done = await executor.execute(request(plan.command))

    assert done.success
    assert ctx.calls == [["docker", "compose", "version", "--short"]]


@pytest.mark.parametrize(("version", "valid"), [
    ("1.29.2\n", False), ("v1.29.2\n", False), ("\n", False), ("unbekannt\n", False),
    ("2.29.1\n", True), ("v2.29.1\n", True), ("v5.0.0\n", True),
])
async def test_verification_requires_a_supported_compose_version(version, valid):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.verify_result = result(version)
    done = await executor.execute(request(plan.command))
    assert done.success is valid
    if not valid:
        assert "Compose v2" in done.error
        assert done.output == "\n" + version


@pytest.mark.parametrize("failure", ["install", "verify", "connection"])
async def test_no_success_when_install_or_verification_fails(failure):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    if failure == "install":
        ctx.install_result = result(stderr="Paketinstallation fehlgeschlagen", code=1)
    elif failure == "verify":
        ctx.verify_result = result(stderr="compose fehlt", code=1)
    else:
        async def disconnected(host, argv, **kwargs):
            raise ConnectionResetError()
        ctx.exec.run_argv = disconnected
    done = await executor.execute(request(plan.command))
    assert not done.success and done.error
    if failure == "install":
        assert "Paketinstallation fehlgeschlagen" in done.output
        assert ctx.calls.count(["docker", "compose", "version", "--short"]) == 1
        assert ctx.calls[-1] == list(plan.argv)
    if failure == "verify":
        assert "Paket installiert" in done.error and "docker compose version" in done.error
        assert "compose fehlt" in done.output


@pytest.mark.parametrize("tags", [("docker-bedienen",), ("nas",)])
async def test_restricted_hosts_are_refused(tags):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx(tags=tags)
    done = await ComposeInstallExecutor(ctx).execute(request("falsch"))
    assert not done.success and ctx.calls == []


@pytest.mark.parametrize(("tags", "message"), [
    (["docker-bedienen"], "Nur bedienen"),
    ([], "fehlt die Markierung"),
])
async def test_removed_full_tag_stops_approved_installation(tags, message, monkeypatch):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx(tags=("docker", "docker-bedienen"))
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.calls.clear()

    async def run_argv(host, argv, **kwargs):
        reply = await ctx.run_argv(host, argv, **kwargs)
        if argv == ["id", "-u"]:
            ctx.host = SimpleNamespace(id=host.id, name=host.name, display_name=host.display_name, tags=tags)
        return reply

    monkeypatch.setattr(ctx.exec, "run_argv", run_argv)
    done = await executor.execute(request(plan.command))

    assert not done.success and message in done.error
    assert ctx.calls[-1] == ["id", "-u"]
    assert list(plan.argv) not in ctx.calls


@pytest.mark.parametrize("step", ["install", "verify", "verify-exception"])
async def test_install_disconnect_keeps_package_output(step, monkeypatch):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    stdout, stderr = "Paket wird entpackt\n", "Hinweis des Paketmanagers\n"
    expected = stdout + stderr
    if step == "install":
        ctx.install_result = result(stdout, stderr, code=-1, connection_lost=True)
    else:
        ctx.install_result = result(stdout, stderr)
        if step == "verify":
            ctx.verify_result = result("Teil der Nachprüfung", "\nSSH getrennt", code=-1, connection_lost=True)
            expected += "\nTeil der Nachprüfung\nSSH getrennt"
        else:
            async def run_argv(host, argv, **kwargs):
                if ctx.compose_installed and argv == ["docker", "compose", "version", "--short"]:
                    raise ConnectionResetError
                return await ctx.run_argv(host, argv, **kwargs)

            monkeypatch.setattr(ctx.exec, "run_argv", run_argv)

    done = await executor.execute(request(plan.command))

    assert not done.success and "SSH-Verbindung" in done.error
    assert done.output == expected


@pytest.mark.parametrize(("step", "error", "installed"), [
    ("check", "Die Vorprüfung hat das Zeitlimit überschritten. Es wurde nichts installiert.", False),
    ("query", "Die Vorprüfung hat das Zeitlimit überschritten. Es wurde nichts installiert.", False),
    ("install", "Die Installation hat das Zeitlimit von 10 Minuten überschritten. Der Paketmanager kann auf dem Server "
                "noch laufen oder mittendrin abgebrochen sein. Prüfe den Server vor einem neuen Versuch.", True),
    ("verify", "Die Installation ist durchgelaufen, aber die Nachprüfung hat das Zeitlimit überschritten. "
               "Prüfe den Server vor einem neuen Versuch.", True),
])
async def test_timeout_names_the_step_and_keeps_the_output_so_far(step, error, installed, monkeypatch):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.install_result = result("Paket wird entpackt\n", "Hinweis des Paketmanagers\n")
    ctx.calls.clear()
    version = ["docker", "compose", "version", "--short"]

    async def run_argv(host, argv, **kwargs):
        if (
            (step == "check" and argv == version and not ctx.compose_installed)
            or (step == "query" and argv[0] == "env")
            or (step == "install" and argv == list(plan.argv))
            or (step == "verify" and argv == version and ctx.compose_installed)
        ):
            ctx.calls.append(argv)
            raise TimeoutError
        return await ctx.run_argv(host, argv, **kwargs)

    monkeypatch.setattr(ctx.exec, "run_argv", run_argv)
    done = await executor.execute(request(plan.command))

    assert not done.success and done.error == error
    assert (list(plan.argv) in ctx.calls) is installed
    # Bei einem Zeitlimit im Befehl selbst gibt SSH keine Teilausgabe zurück; die Ausgabe der Installation bleibt.
    assert done.output == ("Paket wird entpackt\nHinweis des Paketmanagers\n" if step == "verify" else None)


NOTHING = "Es wurde nichts installiert."
NOT_VERIFIED = "Die Installation ist durchgelaufen, aber die Nachprüfung kam nicht zustande."
TARGET_CHANGED = "Das SSH-Ziel hat sich geändert. Bitte prüfe den Zugang und schlage die Installation erneut vor."
# Die Tabelle aus docs/04-API.md: was nach einem Abbruch feststeht, je Schritt. „nichts installiert“ nur, wo der
# Installationsbefehl nachweislich nicht gesendet war.
FIXED = {
    "target": {
        "check": f"{NOTHING} {TARGET_CHANGED}",
        "install": f"{NOTHING} {TARGET_CHANGED}",
        "verify": "Die Installation ist durchgelaufen, aber die Nachprüfung wurde gestoppt, weil sich das SSH-Ziel geändert "
                  "hat. Prüfe den Server und den Zugang vor einem neuen Versuch.",
    },
    "timeout": {
        "check": "Die Vorprüfung hat das Zeitlimit überschritten. Es wurde nichts installiert.",
        "install": "Die Installation hat das Zeitlimit von 10 Minuten überschritten. Der Paketmanager kann auf dem Server "
                   "noch laufen oder mittendrin abgebrochen sein. Prüfe den Server vor einem neuen Versuch.",
        "verify": "Die Installation ist durchgelaufen, aber die Nachprüfung hat das Zeitlimit überschritten. "
                  "Prüfe den Server vor einem neuen Versuch.",
    },
    "broken": {
        "check": f"{NOTHING} Die SSH-Verbindung wurde unterbrochen.",
        "install": "Die SSH-Verbindung ist während der Installation abgebrochen. Ob der Paketmanager gelaufen ist oder noch "
                   "läuft, ist offen. Prüfe den Server vor einem neuen Versuch.",
        "verify": f"{NOT_VERIFIED} Die SSH-Verbindung wurde unterbrochen.",
    },
    "other": {
        "check": f"{NOTHING} Die Vorprüfung ist unerwartet abgebrochen.",
        "install": "Die Installation ist unerwartet abgebrochen. Ob der Paketmanager gelaufen ist, ist offen. "
                   "Prüfe den Server vor einem neuen Versuch.",
        "verify": "Die Installation ist durchgelaufen, aber die Nachprüfung ist unerwartet abgebrochen.",
    },
}
CONNECT_TIMEOUT = "Server antwortet nicht (Zeitüberschreitung bei 192.0.2.1:22). Ist er eingeschaltet und im Netz?"
CHANNELS = "Zu viele SSH-Kanäle warten auf Bestätigung. Bitte später erneut versuchen."


def _failure_case(kind):
    """(Ausnahme oder Ablehnung des Modus, Grund oder Kategorie). Die echten Klassen von Kern, SDK und asyncssh, mit
    Texten, wie sie dort entstehen."""
    import asyncssh
    from nodvard_deck.core import ssh
    from nodvard_deck_ext_docker.operate import refused
    from nodvard_sdk.errors import ActionBlocked, HostUnreachable, PermissionDenied

    refused_text = "Der Server ist auf „Nur bedienen“ gestellt."
    unknown = ssh.HostKeyUnknown("h1", "ssh-ed25519", "SHA256:x")
    mismatch = ssh.HostKeyMismatch("h1", "ssh-ed25519", "SHA256:a", "SHA256:b")
    permission = PermissionDenied("docker", "hosts.execute")
    cases = {
        # SSH-Fehler des Kerns, alle vor dem Senden: der Satz des Kerns, kein eigenes „nicht erreichbar“.
        "ssh-timeout": (ssh.SshTimeout(CONNECT_TIMEOUT), CONNECT_TIMEOUT),
        "ssh-refused": (ssh.SshUnreachable("Der Server lehnt die Verbindung ab. Läuft dort der Dienst?"),
                        "Der Server lehnt die Verbindung ab. Läuft dort der Dienst?"),
        "channels": (ssh.SshTimeout(CHANNELS), CHANNELS),
        "auth": (ssh.SshAuthError(ssh.AUTH_DENIED), ssh.AUTH_DENIED),
        "key-unknown": (unknown, str(unknown)),
        "key-changed": (mismatch, str(mismatch)),
        "pool-target": (ssh.SshTargetChanged("Die Verbindungsdaten haben sich geändert. Bitte erneut versuchen."),
                        "Die Verbindungsdaten haben sich geändert. Bitte erneut versuchen."),
        "too-long": (ssh.CommandTooLong(9000), str(ssh.CommandTooLong(9000))),
        # SDK und Kontext: Server weg, Berechtigung, Sperrmuster, Modus „Nur bedienen“, verweigerter Kanal.
        "host-gone": (HostUnreachable("Host 'h1' existiert nicht (mehr)."), "Host 'h1' existiert nicht (mehr)."),
        "permission": (permission, str(permission)),
        "deny-pattern": (ActionBlocked("deny_pattern:custom", "Der Befehl trifft ein Sperrmuster."),
                         "Der Befehl trifft ein Sperrmuster."),
        "operate": (refused(refused_text), refused_text),
        "channel-refused": (asyncssh.ChannelOpenError(asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED, "prohibited"),
                            "Der Server hat keinen SSH-Kanal für den Befehl geöffnet."),
        # Kategorien mit festem Text je Schritt.
        "target": (ActionBlocked("ssh_target_changed", "Das SSH-Ziel hat sich geändert."), "target"),
        "timeout": (TimeoutError(), "timeout"),
        "reset": (ConnectionResetError(), "broken"),
        "lost": (asyncssh.ConnectionLost("Connection lost"), "broken"),
        "other": (RuntimeError("kaputt"), "other"),
        "value": (ValueError("Kein passendes Paket."), "value"),
    }
    return cases[kind]


FAILURE_KINDS = [
    "ssh-timeout", "ssh-refused", "channels", "auth", "key-unknown", "key-changed", "pool-target", "too-long",
    "host-gone", "permission", "deny-pattern", "operate", "channel-refused", "target", "timeout", "reset", "lost", "other",
    "value",
]


def _expected_failure(cause, step):
    if cause in FIXED:
        return FIXED[cause][step]
    if cause == "value":
        # Ein ValueError ohne bekannten Ursprung: nur in der Vorprüfung steht fest, dass nichts installiert wurde.
        return f"{NOTHING} Kein passendes Paket." if step == "check" else FIXED["other"][step]
    cause = cause if cause.endswith((".", "!", "?")) else f"{cause}."
    return f"{NOT_VERIFIED if step == 'verify' else NOTHING} {cause}"


@pytest.mark.parametrize("kind", FAILURE_KINDS)
@pytest.mark.parametrize("where", ["check", "query", "install", "verify"])
async def test_every_failure_gets_the_true_text_for_its_step(where, kind, monkeypatch):
    """Jede Ausnahme, die `ctx.exec` werfen kann, in jedem Schritt: der wahre Text aus der Tabelle in docs/04-API.md."""
    from nodvard_deck.core.ssh import SshTimeout
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor
    from nodvard_deck_ext_docker.operate import OperateRefusal

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.install_result = result("Paket wird entpackt\n", "Hinweis des Paketmanagers\n")
    ctx.calls.clear()
    version = ["docker", "compose", "version", "--short"]
    failure, cause = _failure_case(kind)

    async def run_argv(host, argv, **kwargs):
        if (
            (where == "check" and argv == version and not ctx.compose_installed)
            or (where == "query" and argv[0] == "env")
            or (where == "install" and argv == list(plan.argv))
            or (where == "verify" and argv == version and ctx.compose_installed)
        ):
            ctx.calls.append(argv)
            if isinstance(failure, OperateRefusal):
                return failure
            raise failure
        return await ctx.run_argv(host, argv, **kwargs)

    monkeypatch.setattr(ctx.exec, "run_argv", run_argv)
    done = await executor.execute(request(plan.command))

    step = "check" if where == "query" else where
    assert not done.success
    assert done.error == _expected_failure(cause, step)
    if isinstance(failure, SshTimeout):
        assert "10 Minuten" not in done.error and "Paketmanager kann" not in done.error
    assert (list(plan.argv) in ctx.calls) is (where in ("install", "verify"))
    installed = "Paket wird entpackt\nHinweis des Paketmanagers\n"
    if isinstance(failure, OperateRefusal):
        # Die Ablehnung kommt als Ergebnis zurück, ihr Text steht in der Ausgabe.
        expected_output = {"install": cause, "verify": f"{installed}\n{cause}"}.get(where)
    else:
        expected_output = installed if where == "verify" else None
    assert done.output == expected_output


async def test_changed_command_and_lower_risk_are_refused():
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    await executor.plan(ctx.host)
    preflight = ctx.calls.copy()
    ctx.calls.clear()
    done = await executor.execute(request("apt-get install fremdes-paket"))
    assert not done.success and "geändert" in done.error
    assert ctx.calls == [["docker", "compose", "version", "--short"], *preflight]
    ctx.calls.clear()
    for changes in ({"risk": Risk.MEDIUM}, {"proposed_by": Actor.extension("docker")}):
        done = await executor.execute(request("falsch", **changes))
        assert not done.success and "HIGH-Freigabe" in done.error and ctx.calls == []


async def test_proposal_without_ssh_identity_requires_resubmission():
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()
    executor = ComposeInstallExecutor(ctx)
    plan = await executor.plan(ctx.host)
    ctx.calls.clear()
    done = await executor.execute(request(plan.command, payload={"command": plan.command}))

    assert not done.success and "erneut vorschlagen" in done.error
    assert ctx.calls == []


@pytest.mark.parametrize("change_during_preflight", [False, True])
async def test_approval_is_bound_to_the_proposed_ssh_target(
    client, docker_on, db_session, test_settings, monkeypatch, change_during_preflight,
):
    from nodvard_deck.core import ssh
    from nodvard_deck.db import session_scope
    from nodvard_deck.models import Host, KnownHostKey
    from nodvard_deck.services import hosts
    from nodvard_deck_ext_docker.compose_install import DETECT_COMMAND

    await hosts.add_credential(
        db_session, test_settings, host_id=docker_on.host, kind="ssh_password",
        username="deck", port=22, secret_value="test-password",
    )
    db_session.add(KnownHostKey(host_id=docker_on.host, key_type="ssh-ed25519", fingerprint="SHA256:test-key"))
    await db_session.commit()

    async def change_address():
        async with session_scope() as session:
            row = await session.get(Host, docker_on.host)
            row.address = "192.0.2.2"

    exec_type = type(docker_on.handle)
    monkeypatch.setattr(docker_on.handle, "run", exec_type.run.__get__(docker_on.handle))
    monkeypatch.setattr(docker_on.handle, "run_argv", exec_type.run_argv.__get__(docker_on.handle))

    async def connect(session, target, **kwargs):
        return target

    commands_sent = []
    approving = False
    installed = False

    async def run(target, command, **kwargs):
        nonlocal installed
        commands_sent.append(command)
        if command == DETECT_COMMAND:
            return 0, "apt\n", ""
        if command == "env LC_ALL=C apt-cache policy docker-compose-plugin":
            return 0, "  Candidate: 2.29.1-1\n", ""
        if command == "id -u":
            if approving and change_during_preflight:
                await change_address()
            return 0, "1000\n", ""
        if command == "docker compose version --short":
            return (0, "v2.29.1\n", "") if installed else (1, "", "")
        installed = True
        return 0, "", ""

    monkeypatch.setattr(ssh.get_ssh_pool(), "get", connect)
    monkeypatch.setattr(ssh, "run", run)
    proposed = await client.post(f"/api/v1/ext/docker/hosts/{docker_on.host}/compose-install", headers=docker_on.owner)
    assert proposed.status_code == 202, proposed.text
    commands_sent.clear()
    if not change_during_preflight:
        await change_address()
    approving = True
    action_id = proposed.json()["action_id"]
    response = await client.post(f"/api/v1/actions/{action_id}/approve", headers=docker_on.owner)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed"
    assert "SSH-Ziel" in response.json()["result"]["error"]
    assert not installed
    if change_during_preflight:
        assert commands_sent[-1] == "id -u"
    else:
        assert commands_sent == []


@pytest.mark.parametrize("failure", ["connect", "channels"])
async def test_ssh_failure_at_install_through_the_real_context(
    client, docker_on, db_session, test_settings, monkeypatch, failure,
):
    """Durch den echten `ctx.exec`: Scheitert beim Installieren der Verbindungsaufbau (`SshTimeout` aus dem Pool) oder
    warten zu viele Kanäle, ist nichts gesendet, und die Meldung sagt das statt „Zeitlimit von 10 Minuten“."""
    from nodvard_deck.core import ssh
    from nodvard_deck.models import KnownHostKey
    from nodvard_deck.services import hosts
    from nodvard_deck_ext_docker.compose_install import DETECT_COMMAND

    await hosts.add_credential(
        db_session, test_settings, host_id=docker_on.host, kind="ssh_password",
        username="deck", port=22, secret_value="test-password",
    )
    db_session.add(KnownHostKey(host_id=docker_on.host, key_type="ssh-ed25519", fingerprint="SHA256:test-key"))
    await db_session.commit()
    exec_type = type(docker_on.handle)
    monkeypatch.setattr(docker_on.handle, "run", exec_type.run.__get__(docker_on.handle))
    monkeypatch.setattr(docker_on.handle, "run_argv", exec_type.run_argv.__get__(docker_on.handle))
    approving = False
    preflight_done = False
    sent = []
    reason = {
        "connect": "Server antwortet nicht (Zeitüberschreitung bei 192.0.2.1:22). Ist er eingeschaltet und im Netz?",
        "channels": "Zu viele SSH-Kanäle warten auf Bestätigung. Bitte später erneut versuchen.",
    }[failure]

    async def connect(session, target, **kwargs):
        if failure == "connect" and preflight_done:
            raise ssh.SshTimeout(reason)
        return target

    async def run(target, command, **kwargs):
        nonlocal preflight_done
        if failure == "channels" and preflight_done:
            raise ssh.SshTimeout(reason)
        sent.append(command)
        if command == DETECT_COMMAND:
            return 0, "apt\n", ""
        if command == "env LC_ALL=C apt-cache policy docker-compose-plugin":
            return 0, "  Candidate: 2.29.1-1\n", ""
        if command == "id -u":
            preflight_done = approving
            return 0, "1000\n", ""
        if command == "docker compose version --short":
            return 1, "", ""
        return 0, "", ""

    monkeypatch.setattr(ssh.get_ssh_pool(), "get", connect)
    monkeypatch.setattr(ssh, "run", run)
    proposed = await client.post(f"/api/v1/ext/docker/hosts/{docker_on.host}/compose-install", headers=docker_on.owner)
    assert proposed.status_code == 202, proposed.text
    sent.clear()
    approving = True
    response = await client.post(f"/api/v1/actions/{proposed.json()['action_id']}/approve", headers=docker_on.owner)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed"
    assert response.json()["result"]["error"] == f"Es wurde nichts installiert. {reason}"
    assert sent[-1] == "id -u" and not any(command.startswith("sudo") for command in sent)


@pytest.fixture
def known_ssh_target(docker_on, monkeypatch):
    from nodvard_deck.ext.runtime import get_extension_runtime

    async def identity(host_id):
        assert host_id == docker_on.host
        return SSH_IDENTITY

    monkeypatch.setattr(get_extension_runtime().loaded["docker"].ctx.hosts, "ssh_identity", identity)


@pytest.mark.parametrize("full_autonomy", [False, True])
async def test_route_permissions_confirmation_and_audit(
    client, docker_on, db_session, monkeypatch, full_autonomy, known_ssh_target,
):
    from nodvard_deck.db import session_scope
    from nodvard_deck.models import AuditEntry
    from nodvard_deck.services import settings as settings_service
    from nodvard_deck_ext_docker.compose_install import DETECT_COMMAND, SPEC
    from sqlalchemy import select

    assert SPEC.permissions == ["hosts.execute"] and SPEC.default_risk == Risk.HIGH
    assert not SPEC.host_bound and SPEC.require_confirmation
    assert SPEC.command_field == "command" and "Paketquellen" in SPEC.confirm_text
    fake = Ctx()
    monkeypatch.setattr(docker_on.handle, "run", fake.run)
    monkeypatch.setattr(docker_on.handle, "run_argv", fake.run_argv)
    operator = await login(client, db_session, "bediener", "operator")
    if full_autonomy:
        await settings_service.set_global(db_session, "autonomy.mode", "full")
        await settings_service.set_global(db_session, "autonomy.max_risk", "high")
        await db_session.commit()
    url = f"/api/v1/ext/docker/hosts/{docker_on.host}/compose-install"
    assert (await client.post(url, headers=docker_on.viewer)).status_code == 403
    assert fake.calls == []
    assert (await client.post(f"/api/v1/ext/docker/hosts/{docker_on.other}/compose-install", headers=docker_on.owner)).status_code == 404
    proposed = await client.post(url, headers=operator if full_autonomy else docker_on.owner)
    assert proposed.status_code == 202, proposed.text
    body = proposed.json()
    assert body["status"] == "proposed" and body["risk"] == "high"
    preflight = [DETECT_COMMAND, ["env", "LC_ALL=C", "apt-cache", "policy", "docker-compose-plugin"], ["id", "-u"]]
    assert fake.calls == preflight
    action_url = f"/api/v1/actions/{body['action_id']}"
    pending = await client.get(action_url, headers=operator)
    assert pending.status_code == 200 and pending.json()["status"] == "proposed"
    assert (await client.post(f"{action_url}/approve", headers=operator)).status_code == 403
    assert fake.calls == preflight
    done = await client.post(f"{action_url}/approve", headers=docker_on.owner)
    assert done.json()["status"] == "succeeded", done.text
    assert fake.calls[-1] == ["docker", "compose", "version", "--short"]
    async with session_scope() as session:
        rows = (await session.execute(select(AuditEntry).where(AuditEntry.target_id == body["action_id"]))).scalars().all()
    assert {row.action for row in rows} >= {"action.proposed", "action.approved", "action.executed"}


async def test_unknown_manager_returns_documentation_without_a_proposal(client, docker_on, monkeypatch, known_ssh_target):
    fake = Ctx("yum")
    monkeypatch.setattr(docker_on.handle, "run", fake.run)
    response = await client.post(f"/api/v1/ext/docker/hosts/{docker_on.host}/compose-install", headers=docker_on.owner)
    assert response.status_code == 409 and "Docker-Doku" in response.json()["detail"]
    assert len(fake.calls) == 1


@pytest.mark.parametrize("change_after", ["detect", "query"])
async def test_preflight_switch_to_operate_returns_409(
    client, docker_on, monkeypatch, known_ssh_target, change_after,
):
    from nodvard_deck.db import session_scope
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.services import hosts

    async with session_scope() as session:
        await hosts.update_host(session, docker_on.host, tags=["docker", "docker-bedienen"])
    settings = get_extension_runtime().loaded["docker"].ctx.settings
    fake = Ctx()

    async def run(host, command, **kwargs):
        reply = await fake.run(host, command, **kwargs)
        if change_after == "detect":
            await settings.set({"docker_host_tag": "docker-voll"})
        return reply

    async def run_argv(host, argv, **kwargs):
        reply = await fake.run_argv(host, argv, **kwargs)
        if change_after == "query" and argv[0] == "env":
            await settings.set({"docker_host_tag": "docker-voll"})
        return reply

    monkeypatch.setattr(docker_on.handle, "run", run)
    monkeypatch.setattr(docker_on.handle, "run_argv", run_argv)
    response = await client.post(f"/api/v1/ext/docker/hosts/{docker_on.host}/compose-install", headers=docker_on.owner)

    assert response.status_code == 409, response.text
    assert "Nur bedienen" in response.json()["detail"]
    assert "docker-voll" in response.json()["detail"]
    assert len(fake.calls) == (1 if change_after == "detect" else 2)
    actions = await client.get("/api/v1/actions", headers=docker_on.owner, params={"action_type": "docker.compose_install"})
    assert actions.status_code == 200 and actions.json() == []


@pytest.mark.parametrize("step", ["detect", "query", "uid"])
async def test_preflight_timeout_returns_502_without_a_proposal(client, docker_on, monkeypatch, step, known_ssh_target):
    fake = Ctx()

    async def run(host, command, **kwargs):
        if step == "detect":
            raise TimeoutError
        return await fake.run(host, command, **kwargs)

    async def run_argv(host, argv, **kwargs):
        if (step == "query" and argv[0] == "env") or (step == "uid" and argv == ["id", "-u"]):
            raise TimeoutError
        return await fake.run_argv(host, argv, **kwargs)

    monkeypatch.setattr(docker_on.handle, "run", run)
    monkeypatch.setattr(docker_on.handle, "run_argv", run_argv)
    response = await client.post(f"/api/v1/ext/docker/hosts/{docker_on.host}/compose-install", headers=docker_on.owner)
    assert response.status_code == 502
    assert "Zeitlimit" in response.json()["detail"]
    actions = await client.get("/api/v1/actions", headers=docker_on.owner, params={"action_type": "docker.compose_install"})
    assert actions.status_code == 200 and actions.json() == []


@pytest.mark.parametrize("step", ["detect", "query", "uid"])
async def test_preflight_disconnect_returns_502_without_a_proposal(client, docker_on, monkeypatch, step, known_ssh_target):
    fake = Ctx()
    disconnected = ExecResult(exit_code=-1, stdout="", stderr="", duration_ms=3, connection_lost=True)

    async def run(host, command, **kwargs):
        return disconnected if step == "detect" else await fake.run(host, command, **kwargs)

    async def run_argv(host, argv, **kwargs):
        if (step == "query" and argv[0] == "env") or (step == "uid" and argv == ["id", "-u"]):
            return disconnected
        return await fake.run_argv(host, argv, **kwargs)

    monkeypatch.setattr(docker_on.handle, "run", run)
    monkeypatch.setattr(docker_on.handle, "run_argv", run_argv)
    response = await client.post(f"/api/v1/ext/docker/hosts/{docker_on.host}/compose-install", headers=docker_on.owner)

    assert response.status_code == 502
    assert "SSH-Verbindung" in response.json()["detail"]
    actions = await client.get("/api/v1/actions", headers=docker_on.owner, params={"action_type": "docker.compose_install"})
    assert actions.status_code == 200 and actions.json() == []


ROUTE_FAILED = "Die Vorprüfung für die Compose-Installation kam nicht zustande."


def _route_expectation(kind, cause):
    """(Status, Text) der Vorschlagsroute. SSH-Fehler des Kerns zuerst, auch `SshTimeout`: sonst hieße ein Verbindungs-
    Zeitlimit „Zeitlimit der Vorprüfung“."""
    if kind == "permission":
        return 500, f"Einer Erweiterung fehlt eine Berechtigung: {cause}"
    if kind == "other":
        return 500, None
    if kind in ("deny-pattern", "operate"):
        return 409, cause
    if kind == "target":
        return 409, TARGET_CHANGED
    if kind == "value":
        return 409, "Kein passendes Paket."
    if kind == "timeout":
        return 502, "Die Vorprüfung für die Compose-Installation hat das Zeitlimit überschritten."
    if kind in ("reset", "lost"):
        return 502, "Die SSH-Verbindung wurde bei der Vorprüfung für die Compose-Installation unterbrochen."
    return 502, f"{ROUTE_FAILED} {cause if cause.endswith(('.', '!', '?')) else cause + '.'}"


@pytest.mark.parametrize("kind", FAILURE_KINDS)
async def test_proposal_route_gives_the_true_text_for_every_failure(client, docker_on, monkeypatch, kind, known_ssh_target):
    from nodvard_deck_ext_docker.compose_install import DETECT_COMMAND
    from nodvard_deck_ext_docker.operate import OperateRefusal

    fake = Ctx()
    failure, cause = _failure_case(kind)

    async def run(host, command, **kwargs):
        assert command == DETECT_COMMAND
        fake.calls.append(command)
        if isinstance(failure, OperateRefusal):
            return failure
        raise failure

    monkeypatch.setattr(docker_on.handle, "run", run)
    monkeypatch.setattr(docker_on.handle, "run_argv", fake.run_argv)
    response = await client.post(f"/api/v1/ext/docker/hosts/{docker_on.host}/compose-install", headers=docker_on.owner)

    status_code, detail = _route_expectation(kind, cause)
    assert response.status_code == status_code, response.text
    if detail is not None:
        assert response.json()["detail"] == detail
    assert fake.calls == [DETECT_COMMAND]
    actions = await client.get("/api/v1/actions", headers=docker_on.owner, params={"action_type": "docker.compose_install"})
    assert actions.status_code == 200 and actions.json() == []


@pytest.mark.parametrize("step", ["detect", "query", "uid"])
async def test_preflight_stops_on_disconnect(monkeypatch, step):
    from nodvard_deck_ext_docker.compose_install import ComposeInstallExecutor

    ctx = Ctx()

    async def run(host, command, **kwargs):
        reply = await ctx.run(host, command, **kwargs)
        return result(code=-1, connection_lost=True) if step == "detect" else reply

    async def run_argv(host, argv, **kwargs):
        reply = await ctx.run_argv(host, argv, **kwargs)
        if (step == "query" and argv[0] == "env") or (step == "uid" and argv == ["id", "-u"]):
            return result(code=-1, connection_lost=True)
        return reply

    monkeypatch.setattr(ctx.exec, "run", run)
    monkeypatch.setattr(ctx.exec, "run_argv", run_argv)

    with pytest.raises(ConnectionError, match="SSH-Verbindung"):
        await ComposeInstallExecutor(ctx).plan(ctx.host)
    assert len(ctx.calls) == {"detect": 1, "query": 2, "uid": 3}[step]


def test_compose_api_docs_describe_the_status_deadline():
    doc = (Path(__file__).resolve().parents[2] / "docs" / "04-API.md").read_text(encoding="utf-8")
    _, _, compose = doc.partition("### Compose nachinstallieren")
    section = compose.split("\n### ", 1)[0]
    assert "60 Sekunden ab der Antwort auf den Vorschlag oder die eigene Freigabe" in section
    assert "unter „Aktionen“" in section


def test_compose_api_docs_list_the_failure_table():
    doc = (Path(__file__).resolve().parents[2] / "docs" / "04-API.md").read_text(encoding="utf-8")
    section = doc.partition("### Compose nachinstallieren")[2].split("\n### ", 1)[0]
    assert "| Ursache | Vorprüfung | Installation | Nachprüfung |" in section
    assert f"„{NOTHING}“ und der Grund" in section and f"„{NOT_VERIFIED}“ und der Grund" in section
    assert "nicht erreichbar" not in section
    assert ROUTE_FAILED in section.replace("\n", " ")
