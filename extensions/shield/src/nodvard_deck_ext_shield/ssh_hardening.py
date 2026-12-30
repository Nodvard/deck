from __future__ import annotations

import asyncio
import logging
import re
import secrets
from http import HTTPStatus
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from nodvard_sdk import ActionRequest, ActionResult, ActionSpec, Actor, DryRunReport, Risk, strip_terminal_control_sequences
from pydantic import BaseModel

from . import antivirus as av
from .ids import LOGGER

log = logging.getLogger(f"{LOGGER}.ssh_hardening")

ACTION = "shield.ssh_hardening"
VERSION = 49
NO_KEY = "Der Deck-Zugang nutzt nur ein Passwort. Bitte zuerst einen SSH-Schlüssel hinterlegen."
ROOT_WARNING = "Deck meldet sich als root an. Root bleibt mit Schlüssel erlaubt (PermitRootLogin prohibit-password)."
ROOT_KEYS_NOTE = ("Für root sind Schlüssel eingetragen. Damit niemand ausgesperrt wird, bleibt root mit Schlüssel erlaubt "
                  "(PermitRootLogin prohibit-password); gesperrt wird nur die Anmeldung mit Passwort.")
LOCKOUT_NOTE = ("Du kommst danach nur noch mit einem SSH-Schlüssel auf den Server. Halte einen eigenen Schlüssel "
                "oder einen Konsolenzugang (zum Beispiel über Proxmox) bereit.")
RELOAD_NOTE = "SSH wird dafür neu geladen oder neu gestartet, offene Sitzungen bleiben bestehen."
PASSWORD_LOGIN = ("Deck meldet sich an diesem Server noch mit Passwort an und würde sich selbst aussperren. "
                  "Bitte unter Einstellungen → Server & Zugänge zuerst den Schlüssel als Standard setzen.")
TWO_FACTOR = ("Dieser Server verlangt beim SSH-Login einen zweiten Faktor (PAM oder AuthenticationMethods). "
              "Die Härtung würde Schlüssel plus Code brechen und wird deshalb nicht angeboten.")
NEEDS_SYSTEMD = "SSH-Härtung ist nur mit systemd verfügbar."
UNCONFIRMED = "Das SSH-Hilfsskript konnte den Schritt nicht bestätigen."
IN_LOG = "Einzelheiten stehen im Container-Protokoll von Nodvard Deck."
STATE_FAILED = f"Der SSH-Zustand ließ sich nicht prüfen. {IN_LOG}"
RESTORED_NOT_RELOADED = ("Die ursprüngliche SSH-Konfiguration wurde auf dem Server wiederhergestellt. Die Prüfung ist "
                        "fehlgeschlagen und SSH wurde nicht neu geladen. Die Härtung kann weiterhin aktiv sein. "
                        "Bitte „SSH-Zustand prüfen“ ausführen.")
HARDENING_RESTORED = ("Shield hat die Härtungsdatei wiederhergestellt, weil die SSH-Konfiguration ohne sie die Prüfung "
                     "nicht bestanden hat. Die Härtung kann weiterhin aktiv sein. Bitte „SSH-Zustand prüfen“ ausführen.")
SOCKET_INACTIVE = "@@socket=inactive"
SOCKET_DOWN = ("Der SSH-Socket ist ausgefallen, SSH läuft gerade ohne ihn. Prüfe vor dem nächsten Neustart des Servers mit "
               "„systemctl is-enabled ssh.service“, ob SSH von selbst startet.")
KILL_MODE_LEFT = ("Für den SSH-Dienst gilt noch KillMode=process statt der Einstellung des Servers. "
                  "Das endet mit dem nächsten Neustart des Servers.")
SERVER_NOTES = {SOCKET_INACTIVE: SOCKET_DOWN, "@@kill-mode=process": KILL_MODE_LEFT}
LABELS = {"on": "SSH härten", "off": "Härtung zurücknehmen", "add-key": "Deck-Schlüssel eintragen"}
SPEC = ActionSpec(action_type=ACTION, label="SSH-Härtung", default_risk=Risk.HIGH,
                  permissions=["hosts.execute"], host_bound=False, command_field="command",
                  fingerprint_exclude_fields=["token", "command"])


class _Change(BaseModel):
    mode: Literal["on", "off", "add-key"]
    credential_id: str | None = None
    key_credential_id: str | None = None


def command(operation: str, username: str, *args: str) -> str:
    return av.via_helper(["ssh-hardening", operation, username, *args], None, version=VERSION, helper_only=True)


def build(payload: dict) -> str:
    mode, username = payload.get("mode"), payload.get("username")
    key, token = payload.get("public_key"), payload.get("token")
    if mode not in LABELS or not isinstance(username, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", username):
        raise ValueError("Ungültige SSH-Aktion.")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Ungültige SSH-Aktion.")
    if mode != "off" and (not isinstance(key, str) or not re.fullmatch(
        r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/=]{1,16384}", key,
    )):
        raise ValueError(NO_KEY)
    if mode == "on":
        return command("apply", username, token)
    if mode == "add-key":
        return command(mode, username, *key.split())
    return command(mode, username)


class HelperProblem(ValueError):
    """Das Hilfsskript hat abgelehnt; `shown` ist der Text für die Oberfläche, ohne Ausgabe des Servers.
    `notes`: Hinweise zum Zustand des Servers, wenn es dabei schon zurückgenommen hat."""

    def __init__(self, message: str, *, shown: str, notes: str = "") -> None:
        super().__init__(message)
        self.shown = shown
        self.notes = notes


class RootRequired(HelperProblem):
    pass


class UnsafeKillMode(HelperProblem):
    pass


class RestoreProblem(HelperProblem):
    pass


def log_helper_problem(host_ref: str | None, exc: HelperProblem) -> None:
    log.warning("ssh_hardening_helper_failed host=%r error=%r", host_ref, str(exc))


def server_notes(out: str) -> str:
    lines = out.splitlines()
    return "".join(f" {text}" for marker, text in SERVER_NOTES.items() if marker in lines)


async def checked(deck_ssh, cmd: str, marker: str | None = None, *, use: av.HelperUse | None = None,
                  read: tuple[str, ...] | None = None) -> str:
    async def run(*args, **kwargs):
        return await deck_ssh.run(*args, terminal_controls=True, **kwargs)

    result = await run(cmd) if use is None else await use.call(run, cmd, read)
    out = strip_terminal_control_sequences(result.stdout or "")
    lines = out.splitlines()
    no_root = av.NO_ROOT in lines
    if no_root and result.exit_code == 126 and marker not in lines:
        message = av.no_root_message(out)
        raise RootRequired(message, shown=message)
    if no_root or result.exit_code != 0 or (marker and marker not in lines):
        if "@@unsafe-kill-mode=yes" in lines:
            message = ("Shield kann SSH nicht härten, weil der Neustart offene Sitzungen beenden könnte. "
                       "Für den SSH-Dienst muss KillMode=process eingestellt sein.")
            raise UnsafeKillMode(message, shown=message)
        message = UNCONFIRMED
        if "@@reload=skipped" in lines:
            if "@@restored=hardening" in lines:
                message = HARDENING_RESTORED
            elif "@@restored=yes" in lines:
                message = RESTORED_NOT_RELOADED
        diagnostics = av.strip_terminal_control_sequences(result.stderr or out).strip()[-1000:]
        problem = RestoreProblem if message != UNCONFIRMED else HelperProblem
        raise problem(f"{message} {diagnostics}", shown=f"{message} {IN_LOG}", notes=server_notes(out))
    return out


async def inspect(deck_ssh, use: av.HelperUse | None = None) -> dict:
    """Liest den Zustand. Ohne `use` legt das nie etwas auf dem Server ab."""
    key = deck_ssh.key_public_key
    use = use or av.HelperUse(root=deck_ssh.username == "root")
    args = ("ssh-hardening", "status", deck_ssh.username, *(key.split() if key else []))
    out = await checked(deck_ssh, command(*args[1:]), use=use, read=args)
    lines = out.splitlines()
    if not any(line in {"@@hardened=yes", "@@hardened=no", "@@hardened=unknown"} for line in lines):
        message = ("SSH-Prüfung „status“ fehlgeschlagen: Antwortmarke „@@hardened“ fehlt "
                   f"(Rückgabecode 0, {len(lines)} Ausgabezeilen, Inhalt ausgeblendet).")
        raise HelperProblem(message, shown=message)
    warning = ROOT_WARNING if deck_ssh.username == "root" else None
    if warning and use.missing and not use.installed:
        warning += " " + av.HELPER_LATER_NOTE
    unknown = "@@hardened=unknown" in lines or "@@reload=pending" in lines
    return {"has_key": bool(key), "authorized": "@@authorized=yes" in lines,
            "hardened": None if unknown else "@@hardened=yes" in lines, "managed": "@@managed=yes" in lines,
            "root": deck_ssh.username == "root", "warning": warning,
            "helper_missing": use.missing and not use.installed, "root_keys": "@@root_keys=yes" in lines,
            "two_factor": "@@two_factor=yes" in lines, "unconfirmed": "@@unconfirmed=yes" in lines,
            **({"apply_blocked": NEEDS_SYSTEMD} if "@@systemd=no" in lines else {}),
            "login_has_key": bool(deck_ssh.public_key), "credential_id": deck_ssh.credential_id,
            "key_credential_id": deck_ssh.key_credential_id}


def refuse_unsafe(deck_ssh, state: dict) -> None:
    """Härten nur, wenn Deck selbst mit dem Schlüssel hineinkommt und kein zweiter Faktor im Spiel ist."""
    if state.get("apply_blocked"):
        raise ValueError(state["apply_blocked"])
    if deck_ssh.public_key is None or deck_ssh.public_key != deck_ssh.key_public_key:
        raise ValueError(PASSWORD_LOGIN)
    if state["two_factor"]:
        raise ValueError(TWO_FACTOR)


class SshHardening:
    action_types = frozenset({ACTION})

    def __init__(self, ctx) -> None:
        self._ctx = ctx
        self._locks: dict[str, asyncio.Lock] = {}

    async def host(self, host_id):
        host = await self._ctx.hosts.get(host_id)
        if host is None or host.os_family != "linux" or not host.is_managed or not host.has_credential:
            raise ValueError("Kein verwalteter Linux-Server mit SSH-Zugang.")
        return host

    async def execute(self, req: ActionRequest) -> ActionResult:
        async with self._locks.setdefault(req.host_ref or "", asyncio.Lock()):
            use = av.HelperUse(install=True)
            try:
                result = await self._execute(req, use)
            except Exception:
                result = ActionResult(success=False, error="Der SSH-Zugang konnte nicht geprüft werden.")
            detail = {"mode": req.payload.get("mode"), **({"helper_installed": True} if use.installed else {})}
            await self._ctx.audit.log(action=ACTION, outcome="success" if result.success else "failure",
                                      target_type="host", target_id=req.host_ref, actor=req.proposed_by,
                                      reason=result.error or req.reason, detail=detail)
            return result

    async def _execute(self, req: ActionRequest, use: av.HelperUse) -> ActionResult:
        try:
            cmd = build(req.payload)
            if not av.helper_command_matches(req.payload.get("command"), cmd):
                raise ValueError("Der Vorschlag passt nicht mehr. Bitte neu auslösen.")
            host = await self.host(req.host_ref)
            mode = req.payload["mode"]
            access = {} if mode == "on" else {
                key: req.payload[key] for key in ("credential_id", "key_credential_id") if req.payload.get(key)
            }
            async with self._ctx.exec.ssh_session(host, **access) as deck_ssh:
                if (deck_ssh.username != req.payload["username"] or deck_ssh.key_public_key != req.payload["public_key"]
                    or any(key in req.payload and getattr(deck_ssh, key) != req.payload[key]
                           for key in ("credential_id", "key_credential_id"))
                    or ("login_public_key" in req.payload and deck_ssh.public_key != req.payload["login_public_key"])):
                    raise ValueError("Der SSH-Zugang hat sich geändert. Bitte neu auslösen.")
                use.root = deck_ssh.username == "root"
                notes = ""
                if mode == "off":
                    notes = server_notes(await checked(deck_ssh, cmd, "@@hardened=no", use=use))
                elif mode == "add-key":
                    await checked(deck_ssh, cmd, "@@authorized=yes", use=use)
                else:
                    state = await inspect(deck_ssh, use)
                    if not state["has_key"]:
                        raise ValueError(NO_KEY)
                    if not state["authorized"]:
                        raise ValueError("Bitte zuerst den Deck-Schlüssel in authorized_keys eintragen.")
                    if state["managed"]:
                        raise ValueError("Die Härtungsdatei ist bereits vorhanden. Bitte zuerst zurücknehmen.")
                    refuse_unsafe(deck_ssh, state)
                    token = req.payload["token"]
                    applied = False
                    try:
                        await checked(deck_ssh, cmd, "@@pending=yes")
                        applied = True
                        try:
                            await deck_ssh.verify_key()
                        except Exception as exc:
                            log.warning("ssh_hardening_verify_failed host=%r error=%r", req.host_ref, str(exc)[:1000])
                            raise
                        await checked(deck_ssh, command("confirm", deck_ssh.username, token), "@@hardened=yes")
                    except BaseException as exc:
                        if isinstance(exc, HelperProblem):
                            log_helper_problem(req.host_ref, exc)
                        if isinstance(exc, (RootRequired, UnsafeKillMode)) and not applied:
                            return ActionResult(success=False, error=exc.shown)
                        try:
                            out = await asyncio.shield(checked(deck_ssh, command("rollback", deck_ssh.username, token), "@@rollback=yes"))
                            error = "Die SSH-Härtung ist fehlgeschlagen und wurde zurückgenommen."
                            # Nur nach bestätigtem Rückweg steht fest, wie der Server jetzt läuft.
                            error += server_notes(out) or (exc.notes if isinstance(exc, HelperProblem) else "")
                        except RestoreProblem as rollback:
                            log_helper_problem(req.host_ref, rollback)
                            error = rollback.shown + rollback.notes
                        except Exception as rollback:
                            error = "Die SSH-Härtung ist fehlgeschlagen. Der Rückweg konnte nicht bestätigt werden. Bitte „SSH-Zustand prüfen“ ausführen."
                            if isinstance(rollback, HelperProblem):
                                log_helper_problem(req.host_ref, rollback)
                                error += rollback.notes
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        if isinstance(exc, RootRequired):
                            error = f"{exc.shown} {error}"
                        return ActionResult(success=False, error=error)
                return ActionResult(success=True, detail={"note": f"{LABELS[mode]}: erledigt." + notes})
        except HelperProblem as exc:
            log_helper_problem(req.host_ref, exc)
            return ActionResult(success=False, error=exc.shown + exc.notes)
        except ValueError as exc:
            return ActionResult(success=False, error=str(exc))

    async def dry_run(self, req: ActionRequest) -> DryRunReport:
        build(req.payload)
        return DryRunReport(would_change=True, summary=req.reason)

    def routers(self, manage_dependencies=()):
        read = APIRouter(prefix="/defender")
        manage = APIRouter(prefix="/defender", dependencies=list(manage_dependencies))

        @read.get(
            "/hosts/{host_id}/ssh-hardening",
            responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}} for code in (400,)},
        )
        async def state(host_id: str, credential_id: str | None = None, key_credential_id: str | None = None):
            try:
                host = await self.host(host_id)
                access = {key: value for key, value in {
                    "credential_id": credential_id, "key_credential_id": key_credential_id,
                }.items() if value is not None}
                async with self._ctx.exec.ssh_session(host, **access) as deck_ssh:
                    try:
                        return await inspect(deck_ssh)
                    except ValueError as exc:
                        log.warning("ssh_hardening_state_failed host=%r error=%r", host_id, str(exc)[:1000])
                        return {"has_key": bool(deck_ssh.key_public_key), "authorized": False, "hardened": None,
                                "managed": False, "root": deck_ssh.username == "root",
                                "warning": ROOT_WARNING if deck_ssh.username == "root" else None,
                                "error": exc.shown if isinstance(exc, HelperProblem) else STATE_FAILED,
                                "root_keys": False, "two_factor": False, "unconfirmed": False,
                                "login_has_key": bool(deck_ssh.public_key), "credential_id": deck_ssh.credential_id,
                                "key_credential_id": deck_ssh.key_credential_id}
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

        @manage.post(
            "/hosts/{host_id}/ssh-hardening",
            responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}} for code in (400,)},
        )
        async def propose(host_id: str, change: _Change, actor: Actor = Depends(self._ctx.api.current_actor)):
            try:
                host = await self.host(host_id)
                access = {} if change.mode == "on" else {
                    key: value for key, value in {
                        "credential_id": change.credential_id, "key_credential_id": change.key_credential_id,
                    }.items() if value is not None
                }
                async with self._ctx.exec.ssh_session(host, **access) as deck_ssh:
                    if change.mode != "off" and not deck_ssh.key_public_key:
                        raise ValueError(NO_KEY)
                    current = None
                    if change.mode == "on":
                        current = await inspect(deck_ssh)
                        if not current["authorized"]:
                            raise ValueError("Bitte zuerst den Deck-Schlüssel in authorized_keys eintragen.")
                        if current["managed"]:
                            raise ValueError("Die Härtungsdatei ist bereits vorhanden. Bitte zuerst zurücknehmen.")
                        refuse_unsafe(deck_ssh, current)
                    fields = {"mode": change.mode, "username": deck_ssh.username,
                              "public_key": deck_ssh.key_public_key, "token": secrets.token_hex(16),
                              "login_public_key": deck_ssh.public_key, "credential_id": deck_ssh.credential_id,
                              "key_credential_id": deck_ssh.key_credential_id}
                    fields["command"] = build(fields)
                    reason = f"{LABELS[change.mode]} auf {host.display_name}."
                    if change.mode == "add-key":
                        reason += f" Anmeldung mit Zugang {deck_ssh.credential_id}; Schlüssel {deck_ssh.key_credential_id} für {deck_ssh.username}."
                    else:
                        reason += " " + RELOAD_NOTE
                    if change.mode == "on":
                        reason += " " + LOCKOUT_NOTE
                    if change.mode == "on" and deck_ssh.username == "root":
                        reason += " " + ROOT_WARNING
                    elif current is not None and current["root_keys"]:
                        reason += " " + ROOT_KEYS_NOTE
                    if deck_ssh.username == "root":
                        reason += " " + av.HELPER_INSTALL_NOTE
                decision = await self._ctx.actions.propose(ActionRequest(
                    action_type=ACTION, host_ref=host.id, payload=fields, risk=Risk.HIGH, proposed_by=actor, reason=reason,
                ))
                return {"action_id": decision.action_id, "status": decision.status.value, "risk": "high"}
            except HelperProblem as exc:
                log_helper_problem(host_id, exc)
                raise HTTPException(400, exc.shown) from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

        return read, manage
