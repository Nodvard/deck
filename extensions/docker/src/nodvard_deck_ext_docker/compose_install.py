from __future__ import annotations

import asyncio
import re
import shlex
from dataclasses import dataclass
from typing import Any
from weakref import WeakValueDictionary

from nodvard_sdk.actions import ActionRequest, ActionResult, ActionSpec, DryRunReport
from nodvard_sdk.errors import ActionBlocked, HostUnreachable, PermissionDenied
from nodvard_sdk.types import ExecResult, Risk

from . import commands
from .commands import COMPOSE_PACKAGES as PACKAGES
from .commands import DETECT_COMMAND as DETECT_COMMAND
from .operate import OperateRefusal, still_full

ACTION_TYPE = "docker.compose_install"
CONFIRM_TEXT = "Compose v2 über den Paketmanager aus den Paketquellen deines Servers installieren?"
DOCS_HINT = "Schau in die Docker-Doku: https://docs.docker.com/compose/install/linux/"
SSH_TARGET_CHANGED = "Das SSH-Ziel hat sich geändert. Bitte prüfe den Zugang und schlage die Installation erneut vor."
INSTALL_TIMEOUT_S = 600
TIMEOUT_ERRORS = {
    "check": "Die Vorprüfung hat das Zeitlimit überschritten. Es wurde nichts installiert.",
    "install": (
        "Die Installation hat das Zeitlimit von 10 Minuten überschritten. Der Paketmanager kann auf dem Server noch laufen "
        "oder mittendrin abgebrochen sein. Prüfe den Server vor einem neuen Versuch."
    ),
    "verify": (
        "Die Installation ist durchgelaufen, aber die Nachprüfung hat das Zeitlimit überschritten. "
        "Prüfe den Server vor einem neuen Versuch."
    ),
}
SSH_TARGET_CHANGED_AFTER_INSTALL = (
    "Die Installation ist durchgelaufen, aber die Nachprüfung wurde gestoppt, weil sich das SSH-Ziel geändert hat. "
    "Prüfe den Server und den Zugang vor einem neuen Versuch."
)
NOTHING_INSTALLED = "Es wurde nichts installiert."
NOT_VERIFIED = "Die Installation ist durchgelaufen, aber die Nachprüfung kam nicht zustande."
BROKEN_ERRORS = {
    "check": "Es wurde nichts installiert. Die SSH-Verbindung wurde unterbrochen.",
    "install": (
        "Die SSH-Verbindung ist während der Installation abgebrochen. Ob der Paketmanager gelaufen ist oder noch läuft, "
        "ist offen. Prüfe den Server vor einem neuen Versuch."
    ),
    "verify": "Die Installation ist durchgelaufen, aber die Nachprüfung kam nicht zustande. Die SSH-Verbindung wurde unterbrochen.",
}
UNEXPECTED_ERRORS = {
    "check": "Es wurde nichts installiert. Die Vorprüfung ist unerwartet abgebrochen.",
    "install": (
        "Die Installation ist unerwartet abgebrochen. Ob der Paketmanager gelaufen ist, ist offen. "
        "Prüfe den Server vor einem neuen Versuch."
    ),
    "verify": "Die Installation ist durchgelaufen, aber die Nachprüfung ist unerwartet abgebrochen.",
}
PREFLIGHT_FAILED = "Die Vorprüfung für die Compose-Installation kam nicht zustande."
PREFLIGHT_TIMEOUT = "Die Vorprüfung für die Compose-Installation hat das Zeitlimit überschritten."
PREFLIGHT_BROKEN = "Die SSH-Verbindung wurde bei der Vorprüfung für die Compose-Installation unterbrochen."
SPEC = ActionSpec(
    action_type=ACTION_TYPE, label="Compose nachinstallieren", default_risk=Risk.HIGH,
    permissions=["hosts.execute"], host_bound=False, command_field="command", confirm_text=CONFIRM_TEXT,
    require_confirmation=True,
)
_install_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = WeakValueDictionary()
# Meldungen der Shell bzw. von sudo -n: sudo fehlt (dash, bash), `Defaults requiretty`, keine passende NOPASSWD-Regel.
_SUDO_MISSING = ("sudo: not found", "sudo: command not found")
_SUDO_NEEDS_TTY = "you must have a tty to run sudo"
_SUDO_NEEDS_RULE = (
    "a password is required", "a terminal is required", "is not allowed to execute", "may not run sudo",
    "is not in the sudoers file",
)


def _sudo_problem(stderr: str, manager: str, package: str, host: Any) -> str | None:
    """Der Rat zur Meldung von sudo; `None`, wenn sudo nicht der Grund ist. Die Meldungen sind mit echtem sudo belegt."""
    user = getattr(host, "credential_username", None) or "<Benutzer>"
    if any(text in stderr for text in _SUDO_MISSING):
        return "sudo ist auf dem Server nicht installiert. Installiere sudo oder nutze für diesen Server einen Zugang als root."
    if _SUDO_NEEDS_TTY in stderr:
        return (
            "sudo verlangt auf dem Server ein Terminal (requiretty), Deck arbeitet ohne. Schalte das für den SSH-Benutzer "
            f"ab, mit der Zeile „Defaults:{user} !requiretty“ in einer Datei unter /etc/sudoers.d/."
        )
    if not any(text in stderr for text in _SUDO_NEEDS_RULE):
        return None
    # Zuerst die Regel für genau diesen Befehl; die breite Regel nur mit dem Hinweis, dass sie praktisch root ist.
    rule = commands.compose_install_sudo_rule(manager, package, user)
    return (
        "Root-Rechte fehlen für diesen Installationsbefehl. Erlaube dem SSH-Benutzer passwortloses sudo genau für den "
        f"Installationsbefehl dieser Aktion, mit der Zeile „{rule}“ in einer Datei unter /etc/sudoers.d/. Eine Regel nur auf "
        f"{commands.COMPOSE_INSTALL_PROGRAMS[manager]} ohne Argumente reicht auch, erlaubt aber jeden Aufruf des "
        "Paketmanagers und ist damit praktisch root."
    )


class _Refused(ValueError):
    """Der Modus „Nur bedienen“ hat den Befehl abgelehnt, bevor er gesendet war."""


def _raised_by(exc: BaseException, module: str, name: str) -> bool:
    """Ausnahmen des Kerns und von asyncssh, am Klassennamen erkannt, ohne sie zu importieren."""
    return any(
        cls.__name__ == name and (cls.__module__ == module or cls.__module__.startswith(f"{module}."))
        for cls in type(exc).__mro__
    )


def _sentence(text: str) -> str:
    text = text.strip() or "Die SSH-Verbindung kam nicht zustande."
    return text if text.endswith((".", "!", "?")) else f"{text}."


def _unsent_cause(exc: BaseException) -> str | None:
    """Der Grund, wenn der Befehl nachweislich nicht gesendet war, sonst `None`. Jede `SshError` des Kerns entsteht vor
    dem Senden (Aufbau, Anmeldung, Server-Schlüssel, Kanalstau, Befehlslänge), ebenso die Prüfungen von Kontext und Modus."""
    if isinstance(exc, ActionBlocked):
        return SSH_TARGET_CHANGED if exc.rule == "ssh_target_changed" else _sentence(exc.detail or str(exc))
    if isinstance(exc, (HostUnreachable, PermissionDenied, _Refused)) or _raised_by(exc, "nodvard_deck.core.ssh", "SshError"):
        return _sentence(str(exc))
    if _raised_by(exc, "asyncssh", "ChannelOpenError"):
        return "Der Server hat keinen SSH-Kanal für den Befehl geöffnet."
    return None


def _failure(step: str, exc: BaseException) -> str:
    """Der Text zu einem Abbruch je Schritt und Ursache, wie in der Tabelle in docs/04-API.md: „nichts installiert“ nur,
    wenn das feststeht; den fertigen Satz des Kerns reicht er durch."""
    if step == "verify" and isinstance(exc, ActionBlocked) and exc.rule == "ssh_target_changed":
        return SSH_TARGET_CHANGED_AFTER_INSTALL
    cause = _unsent_cause(exc)
    if cause is None and step == "check" and isinstance(exc, ValueError):
        cause = _sentence(str(exc))  # Gründe der Vorprüfung, etwa kein passendes Paket
    if cause is not None:
        return f"{NOT_VERIFIED if step == 'verify' else NOTHING_INSTALLED} {cause}"
    if isinstance(exc, TimeoutError):
        return TIMEOUT_ERRORS[step]
    if isinstance(exc, ConnectionError) or _raised_by(exc, "asyncssh", "Error"):
        return BROKEN_ERRORS[step]
    return UNEXPECTED_ERRORS[step]


def preflight_failure(exc: BaseException) -> str | None:
    """Der 502-Text der Vorschlagsroute; `None` reicht die Ausnahme an ihren eigenen Handler weiter."""
    if isinstance(exc, HostUnreachable) or _raised_by(exc, "nodvard_deck.core.ssh", "SshError") or _raised_by(
        exc, "asyncssh", "ChannelOpenError",
    ):
        return f"{PREFLIGHT_FAILED} {_unsent_cause(exc)}"
    if isinstance(exc, TimeoutError):
        return PREFLIGHT_TIMEOUT
    if isinstance(exc, ConnectionError) or _raised_by(exc, "asyncssh", "Error"):
        return PREFLIGHT_BROKEN
    return None


def _connected(result: ExecResult) -> ExecResult:
    if isinstance(result, OperateRefusal):
        raise _Refused(result.stderr)  # noqa: TRY004 - Der Modus verbietet den Befehl.
    if result.connection_lost:
        raise ConnectionError("Die SSH-Verbindung wurde unterbrochen.")
    return result


@dataclass(frozen=True)
class Plan:
    manager: str
    package: str
    argv: tuple[str, ...]
    sudo: bool

    @property
    def command(self) -> str:
        return shlex.join(self.argv)


class ComposeInstallExecutor:
    action_types = frozenset({ACTION_TYPE})

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx

    async def plan(self, host: Any, *, expected_ssh_identity: str | None = None) -> Plan:
        if why := await still_full(self._ctx, host):
            raise ValueError(why)
        return await self._package_plan(host, expected_ssh_identity)

    async def _package_plan(self, host: Any, identity: str | None) -> Plan:
        with self._ctx.exec.read_access(host):
            detected = _connected(await self._ctx.exec.run(
                host, commands.compose_install_detect(), timeout_s=20, expected_ssh_identity=identity,
            ))
        manager = (detected.stdout or "").strip()
        if detected.exit_code != 0 or manager not in PACKAGES:
            raise ValueError(f"Kein unterstützter Paketmanager gefunden (apt, dnf, apk, pacman). {DOCS_HINT}")
        for package in PACKAGES[manager]:
            query = commands.compose_install_query(manager, package)
            with self._ctx.exec.read_access(host, timeout_s=60):
                found = _connected(await self._ctx.exec.run_argv(
                    host, query, timeout_s=60, expected_ssh_identity=identity,
                ))
            output = found.stdout or ""
            available = bool(output.strip())
            if manager == "apt":
                available = re.search(r"^[ \t]*Candidate:[ \t]*(?!\(none\))\S+", output, re.MULTILINE) is not None
            if found.exit_code == 0 and available:
                break
        else:
            raise ValueError(f"Kein Compose-v2-Paket in den Paketquellen deines Servers gefunden. {DOCS_HINT}")
        with self._ctx.exec.read_access(host):
            uid = _connected(await self._ctx.exec.run_argv(
                host, commands.compose_install_uid(), timeout_s=20, expected_ssh_identity=identity,
            ))
        user_id = (uid.stdout or "").strip()
        if uid.exit_code != 0 or re.fullmatch(r"[0-9]+", user_id) is None:
            raise ValueError("Server-Rechte konnten nicht geprüft werden.")
        sudo = user_id != "0"
        return Plan(manager, package, tuple(commands.compose_install(manager, package, sudo=sudo)), sudo)

    async def propose(self, host: Any, actor: Any) -> dict[str, Any]:
        identity = await self._ctx.hosts.ssh_identity(host.id)
        if not identity:
            raise ValueError("Bestätige zuerst den SSH-Schlüssel des Servers unter „Server & Zugänge“.")
        try:
            plan = await self.plan(host, expected_ssh_identity=identity)
        except ActionBlocked as exc:
            # Gestoppt vor dem Senden: ein Konflikt (409) mit dem Grund, kein Programmfehler.
            raise ValueError(_unsent_cause(exc)) from exc
        decision = await self._ctx.actions.propose(ActionRequest(
            action_type=ACTION_TYPE, host_ref=host.id, risk=Risk.HIGH, proposed_by=actor,
            reason=f"Compose v2 auf {host.display_name or host.name} aus den Paketquellen installieren ({plan.manager}, {plan.package}).",
            payload={"command": plan.command, "ssh_identity": identity},
        ))
        return {"action_id": decision.action_id, "status": decision.status.value, "risk": "high", "detail": decision.detail}

    async def execute(self, req: ActionRequest) -> ActionResult:
        if req.risk != Risk.HIGH or getattr(req.proposed_by.type, "value", req.proposed_by.type) != "user":
            return ActionResult(success=False, error="Compose installieren braucht eine HIGH-Freigabe durch einen Nutzer.")
        if not req.host_ref:
            return ActionResult(success=False, error="Server nicht gefunden.")
        key = (asyncio.get_running_loop(), req.host_ref)
        output: str | None = None
        step = "check"
        try:
            async with _install_locks.setdefault(key, asyncio.Lock()):
                host = await self._ctx.hosts.get(req.host_ref)
                if host is None:
                    return ActionResult(success=False, error="Server nicht gefunden.")
                if why := await still_full(self._ctx, host):
                    return ActionResult(success=False, error=why)
                identity = req.payload.get("ssh_identity")
                if not isinstance(identity, str) or not identity:
                    return ActionResult(success=False, error="Im Vorschlag fehlt das SSH-Ziel. Bitte erneut vorschlagen.")
                with self._ctx.exec.read_access(host):
                    checked = _connected(await self._ctx.exec.run_argv(
                        host, commands.compose_version(), timeout_s=20, expected_ssh_identity=identity,
                    ))
                if checked.exit_code == 0 and commands.has_compose_v2(checked.stdout or ""):
                    return ActionResult(success=True, exit_code=0,
                                        output="Compose ist bereits installiert. Du kannst das Update erneut starten.")

                plan = await self._package_plan(host, identity)
                if req.payload.get("command") != plan.command:
                    return ActionResult(success=False, error="Der Installationsbefehl hat sich geändert. Bitte erneut vorschlagen.")
                host = await self._ctx.hosts.get(req.host_ref)
                if host is None:
                    return ActionResult(success=False, error="Server nicht gefunden.")
                if why := await still_full(self._ctx, host):
                    return ActionResult(success=False, error=why)
                step = "install"
                # Leere Eingabe heißt sofort EOF: kein Paketmanager wartet auf eine Antwort.
                installed = await self._ctx.exec.run_argv(
                    host, commands.compose_install(plan.manager, plan.package, sudo=plan.sudo),
                    stdin=b"", timeout_s=INSTALL_TIMEOUT_S, expected_ssh_identity=identity,
                )
                stderr = installed.stderr or ""
                output = ((installed.stdout or "") + stderr)[-20000:]
                _connected(installed)
                if installed.exit_code != 0:
                    error = _sudo_problem(stderr, plan.manager, plan.package, host) if plan.sudo else None
                    return ActionResult(success=False, exit_code=installed.exit_code, output=output,
                                        error=error or "Compose konnte nicht installiert werden. Prüfe die Ausgabe unter „Aktionen“.")
                step = "verify"
                checked = await self._ctx.exec.run_argv(
                    host, commands.compose_version(), timeout_s=20, expected_ssh_identity=identity,
                )
                output = (output + "\n" + (checked.stdout or "") + (checked.stderr or ""))[-20000:]
                _connected(checked)
                if checked.exit_code != 0 or not commands.has_compose_v2(checked.stdout or ""):
                    return ActionResult(success=False, exit_code=checked.exit_code, output=output,
                                        error="Paket installiert, aber „docker compose version“ konnte Compose v2 nicht bestätigen. " + DOCS_HINT)
                return ActionResult(success=True, exit_code=0,
                                    output="Compose ist installiert. Du kannst das Update erneut starten.")
        except Exception as exc:  # noqa: BLE001
            # Die Ausgabe früherer Schritte bleibt; bei einem Zeitlimit im Befehl selbst liefert SSH keine Teilausgabe.
            return ActionResult(success=False, output=output, error=_failure(step, exc))

    async def dry_run(self, req: ActionRequest) -> DryRunReport:
        return DryRunReport(would_change=True, summary=req.reason)
