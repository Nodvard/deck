"""Anbindung des Virenschutzes an den Kern: Zeitpläne, API-Routen und die Aktionen, die durchs Gate laufen."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from nodvard_sdk import (
    REQUEST_WAIT_S,
    ActionRequest,
    ActionResult,
    ActionSpec,
    Actor,
    DryRunReport,
    GateDecision,
    Notification,
    Risk,
    Severity,
    current_job_actor,
)
from nodvard_sdk.errors import ActionBlocked, NodvardError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from . import antivirus as av
from . import fail2ban as f2b
from . import intrusion as ix
from . import realtime as rt
from . import updates as up
from .defender import (
    DEFAULT_CRONS,
    STATUS_CHECK_FAILED,
    STATUS_TIMEOUT,
    Defender,
    ExcludeRefused,
    _describe,
    max_filesize_mb,
    watch_interval_min,
    watcher_matches_ssh_target,
)
from .guard import Guard, GuardUnavailable, guard_interval_min
from .guests import Guests
from .ids import (
    ACTION_BAN,
    ACTION_DELETE,
    ACTION_FAIL2BAN_CONFIG,
    ACTION_INSTALL,
    ACTION_REALTIME,
    ACTION_REBOOT,
    ACTION_RESTORE,
    ACTION_UPGRADE,
    EXT_ID,
    LOGGER,
    SOC_PATH,
)
from .patching import (
    DEFAULT_UPDATE_CRONS,
    UpdateCenter,
    load_baseline,
    load_baselines,
    save_baseline,
)

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext


class _FindingsPage(BaseModel):
    items: list[dict[str, Any]]
    total: int
    next_cursor: str | None


_INSTALL_SUCCESS = {
    "clamav": "ClamAV wurde installiert.",
    "lynis": "Lynis wurde installiert.",
    "fail2ban": "Fail2ban wurde eingerichtet.",
    "unattended": "Automatische Systemupdates wurden eingerichtet.",
    "signatures": "Die Virensignaturen wurden aktualisiert.",
}
_CHECKED_AFTER_INSTALL = ("clamav", "lynis")
_INSTALL_NOT_FOUND = {
    "clamav": "Die Installation lief ohne Fehler, Shield findet ClamAV danach aber nicht. Bitte den Status neu prüfen.",
    "lynis": "Die Installation lief ohne Fehler, Shield findet Lynis danach aber nicht. Bitte den Status neu prüfen.",
}
_INSTALL_UNCHECKED = {
    "clamav": "Die Installation lief ohne Fehler, ob ClamAV danach vorhanden ist, ließ sich aber nicht prüfen. "
              "Bitte den Status neu prüfen.",
    "lynis": "Die Installation lief ohne Fehler, ob Lynis danach vorhanden ist, ließ sich aber nicht prüfen. "
             "Bitte den Status neu prüfen.",
}
_INSTALL_DIAGNOSTICS = {
    "clamav": (av.RPM_OSTREE_MESSAGE, av.NO_PACKAGE_MANAGER, av.CLAMAV_NOT_INSTALLED),
    "lynis": (av.RPM_OSTREE_MESSAGE, av.NO_PACKAGE_MANAGER, av.LYNIS_NOT_INSTALLED),
    "fail2ban": (av.RPM_OSTREE_MESSAGE, av.NO_PACKAGE_MANAGER),
    "unattended": (av.ONLY_APT,),
    "signatures": (av.FRESHCLAM_NO_INIT, av.FRESHCLAM_NOT_STARTED),
}


_NEVER = "0 0 31 2 *"  # 31. Februar: der Job existiert, läuft aber nie


class _JobSpec:
    def __init__(
        self,
        job_id: str,
        name: str,
        schedule: str,
        enabled: bool,
        handler: Any,
        *,
        fallback: str | None = None,
        manual_permission: str,
        manual_permissions: tuple[str, ...] = (),
    ) -> None:
        self.id = job_id
        self.name = name
        self.schedule = schedule if enabled else _NEVER
        self.enabled = enabled
        self.params: dict[str, Any] = {}
        self._handler = handler
        self.manual_permission = manual_permission
        self.manual_permissions = manual_permissions
        # Standard-Zeitplan, falls der aus den Einstellungen kaputt ist (`_register_job`); None: fester Zeitplan.
        self.fallback = fallback

    async def handler(self, **_: Any) -> Any:
        return await self._handler()


async def register_jobs(ctx: ExtensionContext, defender: Defender, updates: UpdateCenter, guard: Guard | None = None) -> None:
    """Registriert die Jobs bei jedem Start und nach jeder Einstellungsänderung (Upsert über die Job-ID)."""
    s = await ctx.settings.get()

    async def quick() -> dict:
        await ctx.actions.check_permissions(["hosts.execute"])
        return {"scans": await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="schedule", wait=True)}

    async def deep() -> dict:
        await ctx.actions.check_permissions(["hosts.execute"])
        return {"scans": await defender.start_scans(await defender.target_hosts(), "deep", paths=None, trigger="schedule", wait=True)}

    async def watch() -> dict:
        await ctx.actions.check_permissions(["hosts.execute"])
        return {"scans": await defender.start_scans(await defender.target_hosts(), "watch", paths=None, trigger="schedule", wait=True)}

    async def briefing() -> dict:
        return await defender.send_briefing(await updates.overview(show_output=False), await guard.summary_line() if guard else None)

    async def guard_run() -> dict:
        return await guard.inspect_all() if guard else {}

    async def audit() -> dict:
        hosts = await defender.target_hosts()
        # Wartet, bis die Audits fertig sind (sie laufen entkoppelt auf den Servern, siehe `Defender.run_audits`).
        results = await defender.run_audits(hosts, trigger="schedule")
        return {"hosts": len(hosts), "finished": len(results)}

    async def updates_check() -> dict:
        return await updates.scheduled_check()

    async def updates_auto() -> dict:
        actor = current_job_actor() or Actor.extension(EXT_ID)
        commands = ActionCommands(defender)

        async def propose(host: Any, mode: str) -> GateDecision | None:
            try:
                result = await commands.propose_available_upgrade(ctx, updates, host, mode, actor, wait_s=None, from_job=True)
            except HTTPException as exc:
                raise NodvardError(str(exc.detail)) from exc
            return None if isinstance(result, str) else result[0]

        return await updates.auto_update(propose=propose)

    interval = watch_interval_min(s)
    guard_interval = guard_interval_min(s)
    jobs = [
        _JobSpec("defender-quick", "Virenschutz: Schnellscan", s.get("quick_scan_cron") or DEFAULT_CRONS["quick"],
                 s.get("quick_scan_enabled", True), quick, fallback=DEFAULT_CRONS["quick"],
                 manual_permission="soc.manage", manual_permissions=("hosts.execute",)),
        _JobSpec("defender-deep", "Virenschutz: Tiefenscan", s.get("deep_scan_cron") or DEFAULT_CRONS["deep"],
                 s.get("deep_scan_enabled", True), deep, fallback=DEFAULT_CRONS["deep"],
                 manual_permission="soc.manage", manual_permissions=("hosts.execute",)),
        _JobSpec("defender-watch", "Virenschutz: Echtzeit-Wächter", f"*/{interval} * * * *", s.get("realtime_enabled", True),
                 watch, manual_permission="soc.manage", manual_permissions=("hosts.execute",)),
        _JobSpec("defender-briefing", "Morgen-Briefing", s.get("briefing_cron") or DEFAULT_CRONS["briefing"],
                 s.get("briefing_enabled", True), briefing, fallback=DEFAULT_CRONS["briefing"],
                 manual_permission="soc.manage"),
        _JobSpec("defender-audit", "Virenschutz: Härtungs-Audit (Lynis)", s.get("audit_cron") or DEFAULT_CRONS["audit"], s.get("audit_enabled", True), audit, fallback=DEFAULT_CRONS["audit"], manual_permission="soc.manage"),
        _JobSpec("defender-updates-check", "Updates prüfen", s.get("updates_check_cron") or DEFAULT_UPDATE_CRONS["check"],
                 s.get("updates_check_enabled", True), updates_check, fallback=DEFAULT_UPDATE_CRONS["check"],
                 manual_permission="soc.manage"),
        _JobSpec("defender-updates-auto", "Automatische Updates", s.get("auto_updates_cron") or DEFAULT_UPDATE_CRONS["auto"],
                 s.get("auto_updates_enabled", False), updates_auto, fallback=DEFAULT_UPDATE_CRONS["auto"],
                 manual_permission="soc.manage", manual_permissions=("hosts.execute",)),
    ]
    if guard is not None:
        jobs.append(_JobSpec("defender-guard", "Einbruchschutz & Datei-Wächter", f"*/{guard_interval} * * * *",
                             s.get("guard_enabled", True), guard_run, manual_permission="soc.manage"))
    for job in jobs:
        await _register_job(ctx, job)
    # Der Zeitplaner holt einen verpassten Lauf nicht nach; die Update-Prüfung holt ausgebliebene Server selbst.
    updates.schedule_catch_up()


async def _register_job(ctx: ExtensionContext, job: _JobSpec) -> None:
    """Registriert einen Job; ein kaputter Zeitplan fällt mit Warnung und Meldung auf den Standard zurück."""
    # Sonst bräche `register_job()` das `setup()` ab und die ganze Erweiterung stünde. Die Warnung bekommt bewusst
    # keinen Traceback: Die Deploy-Prüfung sucht im Container-Log danach.
    if job.enabled and job.fallback is not None:
        try:
            ctx.scheduler.validate_schedule(job.schedule)
        except ValueError as exc:
            logging.getLogger(LOGGER).warning(
                "shield_job_schedule_invalid job=%s schedule=%r error=%s", job.id, job.schedule, exc
            )
            bad, job.schedule = job.schedule, job.fallback
            try:
                await ctx.notify.send(Notification(
                    title=f"Zeitplan „{job.name}“ ist ungültig",
                    body=(
                        f"Der Zeitplan „{bad}“ für „{job.name}“ lässt sich nicht planen ({exc}). Bis du ihn in den "
                        f"Einstellungen von Nodvard Shield korrigierst, gilt der Standard „{job.fallback}“."
                    ),
                    severity=Severity.WARNING,
                    correlation_id=f"shield-schedule:{job.id}",
                    payload={"notification_type": "shield.schedule", "path": SOC_PATH, "tags": ["shield"]},
                ))
            except Exception:  # noqa: BLE001 - eine ausgefallene Meldung darf den Start nicht stoppen
                logging.getLogger(LOGGER).warning("shield_schedule_notice_failed job=%s", job.id)
    await ctx.scheduler.register_job(job)


OLD_VERSION_MESSAGE = "Vorschlag stammt von einer älteren Version – bitte neu auslösen."
STALE_MESSAGE = "Der Vorschlag passt nicht (mehr) zum erwarteten Befehl – bitte neu auslösen."

# Diese Felder schreiben die /defender-Routen in den Payload; nur daraus entsteht der Befehl.
# Fehlen sie, stammt der Vorschlag aus einer älteren Version.
_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    ACTION_FAIL2BAN_CONFIG: f2b.FIELDS,
    ACTION_BAN: ("ip", "jail", "unban"),
    ACTION_INSTALL: ("package",),
    ACTION_UPGRADE: ("mode", "manager", "packages"),
    ACTION_REBOOT: (),
    ACTION_RESTORE: ("finding_id",),
    ACTION_DELETE: ("finding_id",),
    ACTION_REALTIME: ("enable", "watch", "exclude", "max_mb"),
}


class ActionCommands:
    """Baut den Befehl einer Shield-Aktion nur aus geprüften Feldern, nie aus einem frei eingetippten Befehl.

    Die Routen (für `payload.command`) und der Executor (baut vor dem Ausführen neu und vergleicht) teilen sich das."""

    def __init__(self, defender: Defender) -> None:
        self._defender = defender

    async def submit(
        self, ctx: ExtensionContext, host: Any, action_type: str, fields: dict, reason: str, actor: Actor, risk: Risk,
        *, error_status: int = status.HTTP_400_BAD_REQUEST, wait_s: float | None = REQUEST_WAIT_S,
    ) -> GateDecision:
        spec = next(spec for spec in ACTION_SPECS if spec.action_type == action_type)
        await ctx.actions.check_permissions(spec.permissions)
        try:
            command = await self.build(action_type, host, fields)
        except ValueError as exc:
            raise HTTPException(status_code=error_status, detail=str(exc)) from exc
        return await ctx.actions.propose(ActionRequest(
            action_type=action_type, host_ref=host.id, payload={**fields, "command": command}, risk=risk,
            proposed_by=actor, reason=reason,
        ), wait_s=wait_s)

    async def propose_upgrade(
        self, ctx: ExtensionContext, updates: UpdateCenter, host: Any, mode: str, actor: Actor,
        *, wait_s: float | None, from_job: bool = False,
    ) -> tuple[GateDecision, Risk]:
        try:
            manager, packages = await updates.plan(host, mode)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        fields: dict[str, Any] = {"mode": mode, "manager": manager, "packages": packages}
        reason = f"{up.MODE_LABEL[mode]} auf {host.display_name or host.name}"
        risk = Risk.MEDIUM
        if from_job:
            fields["defer_reboot"] = True
        elif up.wants_dist_upgrade(await ctx.settings.get(), manager, mode):
            # dist-upgrade darf Pakete entfernen und braucht deshalb eine Freigabe mit hohem Risiko.
            fields["dist_upgrade"] = True
            reason += " (dist-upgrade, falls der Server Proxmox ist)"
            risk = Risk.HIGH
        decision = await self.submit(ctx, host, ACTION_UPGRADE, fields, reason, actor, risk,
                                     error_status=status.HTTP_409_CONFLICT, wait_s=wait_s)
        return decision, risk

    async def propose_available_upgrade(
        self, ctx: ExtensionContext, updates: UpdateCenter, host: Any, mode: str, actor: Actor,
        *, wait_s: float | None, from_job: bool = False,
    ) -> tuple[GateDecision, Risk] | str:
        """Verhindert doppelte offene Update-Vorschläge je Server."""
        if host.id in updates.proposing_upgrades:
            return "Für diesen Server wird schon eine Update-Aktion angelegt oder ausgeführt."
        updates.proposing_upgrades.add(host.id)
        try:
            opened = await _open_upgrade(ctx, host.id)
            if opened is not None:
                return _already_open_reason(opened)
            return await self.propose_upgrade(ctx, updates, host, mode, actor, wait_s=wait_s, from_job=from_job)
        finally:
            updates.proposing_upgrades.remove(host.id)

    async def build(self, action_type: str, host: Any, payload: dict[str, Any]) -> str:
        """ValueError mit lesbarem deutschem Grund, wenn die Angaben nicht passen."""
        required = _REQUIRED_FIELDS.get(action_type)
        if required is None:
            raise ValueError(f"Unbekannte Aktion '{action_type}'.")
        if any(field not in payload for field in required):
            raise ValueError(OLD_VERSION_MESSAGE)
        if action_type == ACTION_FAIL2BAN_CONFIG:
            return f2b.command(payload)
        if action_type == ACTION_BAN:
            ip, jail, unban = payload["ip"], payload["jail"], payload["unban"]
            if not isinstance(ip, str):
                raise ValueError("Ungültige IP-Adresse.")
            if not isinstance(jail, str):
                raise ValueError("Ungültiger Jail-Name.")
            if not isinstance(unban, bool):
                raise ValueError("Ungültige Angabe zum Entsperren.")
            return ix.ban_command(ip, jail, unban=unban)
        if action_type == ACTION_INSTALL:
            package = payload["package"]
            if not isinstance(package, str) or package not in av.INSTALL_COMMANDS:
                raise ValueError("Unbekanntes Paket.")
            return av.INSTALL_COMMANDS[package]
        if action_type == ACTION_REBOOT:
            return up.REBOOT_COMMAND
        if action_type == ACTION_REALTIME:
            enable, watch, exclude, max_mb = _realtime_fields(payload)
            if not enable:
                return rt.disable_command()
            return rt.enable_command(watch, exclude, max_filesize_mb=max_mb)
        if action_type == ACTION_UPGRADE:
            mode, manager, packages = payload["mode"], payload["manager"], payload["packages"]
            if mode not in ("all", "security", "cleanup"):
                raise ValueError("Unbekannte Update-Art.")
            if not isinstance(manager, str) or not isinstance(packages, list) or not all(isinstance(p, str) for p in packages):
                raise ValueError("Ungültige Update-Angaben.")
            # Ob dist-upgrade gilt, steht im Plan (Payload), nicht in der heutigen Einstellung, damit Vorschlag und
            # Ausführung denselben Befehl bauen. Fehlt die Angabe, gilt der normale Befehl.
            dist_upgrade = payload.get("dist_upgrade", False)
            if not isinstance(dist_upgrade, bool):
                raise ValueError("Ungültige Update-Angaben.")
            # upgrade_command prüft den Paketmanager und filtert und quotet die Paketnamen.
            return up.upgrade_command(manager, mode, packages, dist_upgrade=dist_upgrade)
        # restore / delete: alles Wesentliche kommt aus der Fund-Zeile, nicht aus dem Payload.
        finding_id = payload["finding_id"]
        row = await self._defender.finding_record(finding_id) if isinstance(finding_id, str) else None
        if row is None:
            raise ValueError("Unbekannter Fund.")
        if row.host_id != host.id:
            raise ValueError("Der Fund gehört zu einem anderen Server.")
        if row.status != "quarantined" or not row.quarantine_path:
            raise ValueError("Die Datei liegt nicht (mehr) in der Quarantäne.")
        if action_type == ACTION_RESTORE:
            return av.restore_command(row.quarantine_path)
        return av.delete_command(row.quarantine_path)

    async def helper_args(self, action_type: str, host: Any, payload: dict[str, Any]) -> list[str] | None:
        """Derselbe Auftrag als Aufruf des Hilfsskripts, oder `None` (dann läuft der Befehl aus `build` direkt).
        Erst beim Ausführen gefragt: `payload.command` und damit freigegebene Aktionen bleiben unverändert."""
        if action_type == ACTION_BAN:
            return ix.ban_args(payload["ip"], payload["jail"], unban=payload["unban"])
        if action_type == ACTION_INSTALL:
            return ["install", payload["package"]]
        if action_type == ACTION_REALTIME:
            enable, watch, exclude, max_mb = _realtime_fields(payload)
            return rt.helper_args(enable, watch, exclude, max_filesize_mb=max_mb)
        if action_type in (ACTION_RESTORE, ACTION_DELETE):
            row = await self._defender.finding_record(payload["finding_id"])
            if row is None or not row.quarantine_path:
                return None
            if action_type == ACTION_RESTORE:
                return av.restore_args(row.quarantine_path)
            return av.delete_args(row.quarantine_path)
        return None


def _realtime_fields(payload: dict[str, Any]) -> tuple[bool, list[str], list[str], int]:
    """Die Angaben zum Umstellen des Wächters; ValueError, wenn eine nicht stimmt (wie bei allen Feldern in `build`)."""
    enable, watch, exclude, max_mb = payload["enable"], payload["watch"], payload["exclude"], payload["max_mb"]
    if not isinstance(enable, bool):
        raise ValueError("Ungültige Angabe zum Einschalten.")  # noqa: TRY004 - Route und Executor fangen ValueError
    for folders in (watch, exclude):
        if not isinstance(folders, list) or not all(isinstance(f, str) for f in folders):
            raise ValueError("Ungültige Ordnerliste.")
    if isinstance(max_mb, bool) or not isinstance(max_mb, int) or not 1 <= max_mb <= rt.MAX_FILESIZE_MB:
        raise ValueError("Ungültige Dateigröße.")
    return enable, watch, exclude, max_mb


class DefenderExecutor:
    """Führt die Aktionen aus, die nicht automatisch laufen dürfen: durchs Gate mit Freigabe, Sperrliste und Audit."""

    action_types = frozenset({
        ACTION_RESTORE, ACTION_DELETE, ACTION_INSTALL, ACTION_UPGRADE, ACTION_REBOOT, ACTION_BAN, ACTION_REALTIME,
        ACTION_FAIL2BAN_CONFIG,
    })

    def __init__(self, ctx: ExtensionContext, defender: Defender, updates: UpdateCenter | None = None) -> None:
        self._ctx = ctx
        self._defender = defender
        self._updates = updates
        self._commands = ActionCommands(defender)

    async def execute(self, req: ActionRequest) -> ActionResult:
        host = await self._ctx.hosts.get(req.host_ref) if req.host_ref else None
        if host is None:
            return ActionResult(success=False, error="Server nicht gefunden.")
        if req.action_type == ACTION_REALTIME:
            try:
                with self._defender.protection_change(host.id):
                    return await self._execute_on_host(req, host)
            except ExcludeRefused as exc:
                return ActionResult(success=False, error=str(exc))
        return await self._execute_on_host(req, host)

    async def _execute_on_host(self, req: ActionRequest, host: Any) -> ActionResult:
        # Der Befehl entsteht hier neu aus den Feldern; `payload.command` wird nur verglichen, denn Gate und
        # Freigebender haben genau ihn gesehen.
        try:
            command = await self._commands.build(req.action_type, host, req.payload)
        except ValueError as exc:
            return ActionResult(success=False, error=str(exc))
        matches = (av.helper_command_matches(req.payload.get("command"), command)
                   if req.action_type == ACTION_FAIL2BAN_CONFIG else req.payload.get("command") == command)
        if not matches:
            return ActionResult(success=False, error=STALE_MESSAGE)
        realtime_identity = None
        if req.action_type == ACTION_REALTIME:
            realtime_identity = await self._ctx.hosts.ssh_identity(host.id)
            if req.payload["enable"]:
                expected = req.payload.get("ssh_identity")
                if not isinstance(expected, str) or not expected:
                    return ActionResult(success=False, error=OLD_VERSION_MESSAGE)
                if expected != realtime_identity:
                    return ActionResult(
                        success=False, error="Das geprüfte SSH-Ziel hat sich geändert. Bitte neu vorschlagen.",
                    )
                settings = await self._ctx.settings.get()
                tool_folders = await self._defender.pentest_tool_folders(host.id, ssh_identity=expected)
                exclude = [*(settings.get("exclude_paths") or []), *tool_folders]
                if req.payload["exclude"] != exclude:
                    return ActionResult(success=False, error="Die Werkzeug- oder Ordner-Ausnahmen haben sich geändert. Bitte neu vorschlagen.")
            state = await load_baseline(self._ctx, host.id, rt.STATE_KIND) or {}
            if state.get("enabled") and not watcher_matches_ssh_target(state, realtime_identity):
                return ActionResult(
                    success=False,
                    error="Das SSH-Ziel des gespeicherten Echtzeit-Wächters lässt sich nicht bestätigen. "
                          "Verbinde Deck wieder mit dem ursprünglichen SSH-Ziel oder lass nach der Außerbetriebnahme "
                          "die Wächter-Bindung durch einen Admin lösen.",
                )
        if req.action_type == ACTION_FAIL2BAN_CONFIG:
            use = av.HelperUse(root=getattr(host, "credential_username", None) == "root", install=True)

            async def audit(ok: bool, detail: dict) -> None:
                await self._ctx.audit.log(
                    action=f"{EXT_ID}.fail2ban_config", outcome="success" if ok else "failure",
                    actor=req.proposed_by, target_type="host", target_id=host.id, reason=req.reason,
                    detail={**detail, **({"helper_installed": True} if use.installed else {})},
                )

            try:
                current = await f2b.read(self._ctx, host, use)
                wanted = f2b.settings(req.payload, strict=True)
                if current["deck_address"] != wanted["deck_address"] or current["available_jails"] != wanted["available_jails"]:
                    raise ValueError("SSH-Quelladresse oder erkannte Jails haben sich geändert. Bitte neu vorschlagen.")
            except ValueError as exc:
                if use.installed:
                    await audit(False, {})
                return ActionResult(success=False, error=str(exc))
            result = await self._ctx.exec.run(host, command, timeout_s=120)
            output = av.helper_text((result.stdout or "") + (result.stderr or ""))
            ok = result.exit_code == 0
            await audit(ok, {key: wanted[key] for key in f2b.FIELDS})
            return ActionResult(success=ok, exit_code=result.exit_code, output=output, duration_ms=result.duration_ms,
                                error=None if ok else av.no_root_message(output) if av.NO_ROOT in output else output)
        if req.action_type in (ACTION_UPGRADE, ACTION_REBOOT):
            if self._updates is None:
                return ActionResult(success=False, error="Die Update-Zentrale ist nicht aktiv.")
            if req.action_type == ACTION_UPGRADE:
                blocked = await blocked_reason(self._updates, host, req.payload)
                if blocked is not None:
                    return ActionResult(success=False, error=blocked)
            mode = "reboot" if req.action_type == ACTION_REBOOT else str(req.payload["mode"])
            # `build` hat die Angaben schon geprüft. Der Plan ist derselbe Lauf für das Hilfsskript (`upgrade_args`).
            plan = None if req.action_type == ACTION_REBOOT else up.upgrade_args(
                req.payload["manager"], mode, req.payload["packages"], dist_upgrade=req.payload.get("dist_upgrade", False),
            )
            options = {}
            if req.action_type == ACTION_UPGRADE and req.payload.get("defer_reboot") is True:
                options["defer_reboot"] = True
            return await self._updates.execute_action(
                host, mode, command=command, plan=plan, action_id=self._ctx.actions.execution_id(),
                **options,
            )
        timeout = {ACTION_INSTALL: 30 * 60, ACTION_REALTIME: 5 * 60}.get(req.action_type, 120)
        # `build` hat die Angaben schon geprüft; das Hilfsskript bekommt dieselben, sonst bleibt es beim alten Weg.
        args = await self._commands.helper_args(req.action_type, host, req.payload)
        version = {
            ACTION_INSTALL: av.HELPER_INSTALL_VERIFY_VERSION,
            ACTION_REALTIME: av.HELPER_REALTIME_VERSION,
            ACTION_RESTORE: av.HELPER_QUARANTINE_VERSION,
            ACTION_DELETE: av.HELPER_QUARANTINE_VERSION,
        }.get(req.action_type, av.HELPER_ACTION_VERSION)
        wrapped = av.via_helper(args, command, version=version) if args else av.as_root(command)
        if req.action_type == ACTION_INSTALL and req.payload["package"] in ("clamav", "lynis", "fail2ban"):
            wrapped = av.RPM_OSTREE_GUARD + wrapped
        if req.action_type == ACTION_BAN and not req.payload["unban"]:
            # Der Server prüft selbst vor sudo: Deck kann seit dem Vorschlag über eine andere Adresse verbunden sein.
            wrapped = ix.deck_address_guard(req.payload["ip"]) + wrapped
        if realtime_identity is None:
            result = await self._ctx.exec.run(host, wrapped, timeout_s=timeout)
        else:
            try:
                result = await self._ctx.exec.run(host, wrapped, timeout_s=timeout, expected_ssh_identity=realtime_identity)
            except ActionBlocked as exc:
                if exc.rule != "ssh_target_changed":
                    raise
                return ActionResult(success=False, error=exc.detail)
        stdout = av.helper_text(result.stdout) if result.stdout is not None else None
        ok = result.exit_code == 0
        if req.action_type == ACTION_INSTALL:
            # Sonst bote die Seite mit dem gemerkten Stand (bis 10 Minuten) das gerade Installierte erneut an.
            self._defender.forget_status(host.id)
        if req.action_type == ACTION_REALTIME:
            # Auch nach einem Fehlschlag: clamd kann schon laufen, die gemerkte Eignung stimmt dann nicht mehr.
            self._defender.forget_readiness(host.id)
        # Nur bei einem Fehlschlag: Seit `restore` den Ort ausgibt, kann der Marker auch in einem Dateinamen stehen.
        diagnostics = f"{stdout or ''}\n{result.stderr or ''}"
        if not ok and any(
            re.fullmatch(r"(?:\ufffd(?:[0-?]*[ -/]*[@-~])?)*" + re.escape(av.NO_ROOT), line.strip())
            for line in av.strip_terminal_control_sequences(diagnostics).splitlines()
        ):
            return ActionResult(
                success=False, exit_code=result.exit_code, error=av.no_root_message(diagnostics),
                duration_ms=result.duration_ms if req.action_type == ACTION_INSTALL else None,
            )
        if req.action_type == ACTION_INSTALL:
            package = req.payload["package"]
            if ok:
                return await self._confirm_install(host, package, result)
            # Die Aktionshistorie darf keine freien Ausgaben vom Server speichern.
            lines = {av.strip_terminal_control_sequences(line) for line in (stdout or "").splitlines()}
            fallback = (
                "Die Aktualisierung der Virensignaturen ist fehlgeschlagen."
                if package == "signatures" else "Die Installation ist fehlgeschlagen."
            )
            error = next((msg for msg in _INSTALL_DIAGNOSTICS[package] if msg in lines), None)
            if error is None and package in av.INSTALL_FACTS_COMMANDS:
                error = await self._unavailable_reason(host, package)
            return ActionResult(
                success=False, exit_code=result.exit_code, error=error or fallback, duration_ms=result.duration_ms,
            )
        if req.action_type == ACTION_REALTIME:
            return await self._finish_realtime(host.id, req.payload, realtime_identity, result, stdout or "")
        if req.action_type == ACTION_BAN and req.payload["unban"] and ix.was_not_banned(
            result.exit_code, (stdout or "") + (result.stderr or ""),
        ):
            return ActionResult(success=True, exit_code=result.exit_code, output=stdout,
                                detail={"note": ix.NOT_BANNED_NOTE}, duration_ms=result.duration_ms)
        if req.action_type in (ACTION_RESTORE, ACTION_DELETE):
            action = "restore" if req.action_type == ACTION_RESTORE else "delete"
            # Aus der rohen Ausgabe: `helper_text` würde Zeilen eines Pfads mit Zeilenumbrüchen umschreiben.
            restored_to = av.parse_restored_to(result.stdout or "") if ok and action == "restore" else None
            await self._defender.apply_action_result(
                req.payload["finding_id"], action, ok, (stdout or "") + (result.stderr or ""), restored_to=restored_to,
            )
            if restored_to is not None:
                note = f"Zurückgelegt nach {restored_to}."
                return ActionResult(success=True, exit_code=result.exit_code, output=note,
                                    detail={"note": note, "restored_to": restored_to}, duration_ms=result.duration_ms)
        return ActionResult(
            success=ok, exit_code=result.exit_code, output=stdout, error=result.stderr or None, duration_ms=result.duration_ms,
        )

    async def _confirm_install(self, host: Any, package: str, result: Any) -> ActionResult:
        """Meldet ClamAV und Lynis erst als installiert, wenn die Statusabfrage sie danach auch findet."""
        if package in _CHECKED_AFTER_INSTALL:
            message = await self._missing_after_install(host, package)
            if message is not None:
                return ActionResult(
                    success=False, exit_code=result.exit_code, error=message, duration_ms=result.duration_ms,
                )
        return ActionResult(success=True, exit_code=result.exit_code, output=_INSTALL_SUCCESS[package],
                            duration_ms=result.duration_ms)

    async def _missing_after_install(self, host: Any, package: str) -> str | None:
        """Feste Meldung, wenn die Statusabfrage das gerade installierte Programm nicht findet oder nicht antwortet."""
        try:
            res = await self._ctx.exec.run(host, av.STATUS_COMMAND, timeout_s=STATUS_TIMEOUT, terminal_controls=True)
        except Exception:  # noqa: BLE001 - die Installation lief durch, nur die Nachprüfung scheiterte
            return _INSTALL_UNCHECKED[package]
        status = av.parse_status(res.stdout or "")
        if res.exit_code != 0 or not status.complete:
            return _INSTALL_UNCHECKED[package]
        found = status.clamav_installed if package == "clamav" else status.lynis_installed
        return None if found else _INSTALL_NOT_FOUND[package]

    async def _unavailable_reason(self, host: Any, package: str) -> str | None:
        """Fester Grund aus den Paketquellen des Servers, warum sich `package` dort nicht installieren lässt."""
        try:
            res = await self._ctx.exec.run(
                host, av.INSTALL_FACTS_COMMANDS[package], timeout_s=STATUS_TIMEOUT, terminal_controls=True,
            )
        except Exception:  # noqa: BLE001 - ohne Antwort bleibt es bei der allgemeinen Meldung
            return None
        return av.install_failure_reason(package, res.stdout or "") if res.exit_code == 0 else None

    async def _finish_realtime(
        self, host_id: str, payload: dict, identity: str | None, result: Any, stdout: str,
    ) -> ActionResult:
        """Gemerkt wird der neue Stand nur, wenn der Server die Marke des Umstellens gemeldet hat. Startete clamonacc nicht,
        hat der Server schon wieder aufgeräumt (wie beim Ausschalten): dann gilt „aus“."""
        enable = payload["enable"]
        ok = result.exit_code == 0 and rt.switched(stdout, enable)
        undone = enable and not ok and av.REALTIME_NOT_STARTED in stdout
        if ok or undone:
            state = {"enabled": enable and ok, "changed_at": datetime.now(UTC).isoformat()}
            if identity is not None:
                state["ssh_identity"] = identity
            if enable and ok and payload["exclude"]:
                state["exclude"] = rt.clean_paths(payload["exclude"])
            await save_baseline(self._ctx, host_id, rt.STATE_KIND, state)
        # Die Sätze des Befehls (etwa das fehlende Paket) stehen auf stdout, nicht auf stderr.
        error = None if ok else (result.stderr or stdout).strip()[-2000:] or "Das Umstellen ist fehlgeschlagen."
        return ActionResult(success=ok, exit_code=result.exit_code, output=stdout, error=error, duration_ms=result.duration_ms)

    async def dry_run(self, req: ActionRequest) -> DryRunReport | None:
        return DryRunReport(would_change=True, summary=req.reason or "Virenschutz-Aktion")


# host_bound=False: Den Befehl bauen immer die /defender-Routen. Sonst erschienen die Aktionen auf der Server-Seite
# als Formular mit freiem Feld "command" (läuft als root); POST /hosts/{id}/actions lehnt sie deshalb ab.
# `ctx.actions.propose` prüft host_bound nicht. command_field bleibt, damit die Sperrliste den Befehl prüft.
ACTION_SPECS = [
    ActionSpec(action_type=ACTION_FAIL2BAN_CONFIG, label="Fail2ban-Einstellungen ändern", default_risk=Risk.MEDIUM,
               permissions=["hosts.execute"], host_bound=False, command_field="command"),
    ActionSpec(action_type=ACTION_RESTORE, label="Datei aus Quarantäne wiederherstellen", default_risk=Risk.MEDIUM,
               permissions=["hosts.execute"], host_bound=False, command_field="command"),
    ActionSpec(action_type=ACTION_DELETE, label="Datei in Quarantäne endgültig löschen", default_risk=Risk.MEDIUM,
               permissions=["hosts.execute"], host_bound=False, command_field="command"),
    ActionSpec(action_type=ACTION_INSTALL, label="Virenschutz-Werkzeuge installieren/aktualisieren", default_risk=Risk.MEDIUM,
               permissions=["hosts.execute"], host_bound=False, command_field="command"),
    ActionSpec(action_type=ACTION_UPGRADE, label="System-Updates einspielen", default_risk=Risk.MEDIUM,
               permissions=["hosts.execute"], host_bound=False, command_field="command",
               fingerprint_exclude_fields=["defer_reboot"]),
    ActionSpec(action_type=ACTION_REBOOT, label="Server neu starten", default_risk=Risk.HIGH,
               permissions=["hosts.execute"], host_bound=False, command_field="command"),
    ActionSpec(action_type=ACTION_BAN, label="IP-Adresse per Fail2ban sperren/entsperren", default_risk=Risk.LOW,
               permissions=["hosts.execute"], host_bound=False, command_field="command"),
    ActionSpec(action_type=ACTION_REALTIME, label="Viren-Wächter: Echtzeit ein- oder ausschalten", default_risk=Risk.MEDIUM,
               permissions=["hosts.execute"], host_bound=False, command_field="command"),
]


class _ScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["quick", "deep", "custom"] = "quick"
    host_ids: list[str] | Literal["all"] = "all"
    paths: list[str] | None = Field(default=None, max_length=20)


class _AuditIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    host_ids: list[str] | Literal["all"] = "all"


class _AcknowledgeAllIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_ids: list[str] = Field(max_length=200)


class _InstallIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    package: Literal["clamav", "lynis", "signatures", "fail2ban", "unattended"]


class _BanIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ip: str
    jail: str = "sshd"
    unban: bool = False


class _Fail2banIn(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    bantime: int = Field(ge=1, le=31536000)
    findtime: int = Field(ge=1, le=31536000)
    maxretry: int = Field(ge=1, le=1000)
    ignoreip: list[str] = Field(max_length=256)
    jails: list[str] = Field(max_length=256)


class _ExcludeFolderIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    host_id: str = Field(max_length=64)
    folder: str = Field(max_length=1024)
    all_servers: bool = False


class _ReopenFolderIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    host_id: str = Field(max_length=64)
    folder: str = Field(max_length=1024)


class _PentestFoldersIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    host_id: str = Field(max_length=64)
    os_id: str = Field(max_length=32)
    enabled: bool


class _RealtimeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enable: bool


class _RealtimeResetIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    confirm_stopped: bool
    changed_at: str | None = Field(max_length=64)


class _UpgradeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["all", "security", "cleanup", "reboot"]


class _ProposeAllIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    """Sammel-Vorschlag: nur Einspielen (alle oder nur Sicherheitsupdates); Aufräumen und Neustart bleiben je Server."""

    mode: Literal["all", "security"]
    host_ids: list[str] | None = Field(default=None, max_length=200)
    """Nur diese Server; ohne Angabe alle, bei denen für `mode` etwas offen ist."""


PROPOSE_ALL_WAIT_S = 0.0
"""Der Sammel-Vorschlag wartet nicht auf sofort freigegebene Aktionen (`wait_s` des Gates), anders als der Einzelweg.
Mit 20 s je Server dauerte die Anfrage bei zehn Servern drei Minuten und liefe in die Zeitgrenze eines Proxys;
die Aktionen laufen im Hintergrund trotzdem an."""

_INSTALL_LABEL = {
    "clamav": "ClamAV installieren", "lynis": "Lynis installieren", "signatures": "Virensignaturen aktualisieren (Auto-Update an)",
    "fail2ban": "Fail2ban installieren", "unattended": "Automatische Sicherheitsupdates (unattended-upgrades) einrichten",
}


def _nothing_to_do(row: dict[str, Any], mode: str) -> str | None:
    """Grund, warum der gespeicherte Update-Stand keinen Sammelvorschlag erlaubt, sonst None."""
    st = row.get("status")
    if not st:
        return "Noch nicht geprüft."
    if st.get("unsupported"):
        return "Kein Paketmanager, den die Update-Zentrale kennt."
    if st.get("error"):
        return st["error"]
    if not st.get("manager"):
        return "Update-Stand unbekannt."
    if mode == "security" and not st.get("security_count"):
        return "Keine Sicherheitsupdates offen."
    if mode == "all" and not st.get("count"):
        return "Keine Updates offen."
    if mode == "security" and not up.security_known(st):
        return up.SECURITY_UNKNOWN_MESSAGE
    if not up.runnable(st, mode, full_upgrade=bool(row.get("full_upgrade"))):
        return up.held_back_message(st, mode, full_upgrade=bool(row.get("full_upgrade")))
    return None


SECURITY_BLOCKED_MESSAGE = (
    "Inzwischen nicht mehr gezielt einspielbar: {packages}. Nichts wurde eingespielt. "
    "Bitte in der Update-Zentrale neu vorschlagen."
)


def _unchecked_message(exc: Exception) -> str:
    reason = str(exc).strip()
    if not reason.endswith((".", "!", "?")):
        reason += "."
    return (f"Der Update-Stand ließ sich vor dem Einspielen nicht prüfen: {reason} Nichts wurde eingespielt. "
            "Bitte später erneut versuchen.")


async def blocked_reason(updates: UpdateCenter, host: Any, payload: dict[str, Any]) -> str | None:
    """Ein Satz, wenn ein gezielter Sicherheitslauf nicht mehr zu dem passt, was die Seite gezeigt hat."""
    # Nur apt bekommt Paketnamen: Nur dort kann ein gezielter Lauf etwas anderes tun, als die Seite zeigt.
    if payload["mode"] != "security" or payload["manager"] != "apt":
        return None
    try:
        blocked = await updates.blocked_packages(host)
    except ValueError as exc:
        return _unchecked_message(exc)
    hits = sorted(set(blocked) & set(payload["packages"]))
    if not hits:
        return None
    return SECURITY_BLOCKED_MESSAGE.format(packages=", ".join(f"{name} ({blocked[name]})" for name in hits))


NOT_PROPOSED_MESSAGE = "Der Vorschlag konnte nicht angelegt werden (Einzelheiten im Protokoll)."
"""Was der Sammel-Vorschlag bei einer unerwarteten Ausnahme meldet. Der Ausnahmetext bleibt im Protokoll,
bei einem Datenbankfehler stünden SQL und Parameter darin."""


def _client_reason(exc: BaseException) -> str:
    """Grund für die Antwort des Sammel-Vorschlags bei einer unerwarteten Ausnahme.

    Im Wortlaut kommen nur lesbare Fehler (`readable`) und Zeitüberschreitungen durch, sonst `NOT_PROPOSED_MESSAGE`."""
    if (getattr(exc, "readable", False) and str(exc).strip()) or isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return _describe(exc)
    return NOT_PROPOSED_MESSAGE


def _already_open_reason(action: Any) -> str:
    """Satz dazu, dass für den Server schon ein Update-Vorschlag offen ist (`action`: Zeile aus `ctx.actions.list`)."""
    label = up.MODE_LABEL.get(str((action.payload or {}).get("mode")), "Updates")
    if action.status == "proposed":
        return f"Vorschlag „{label}“ wartet schon auf Freigabe."
    return f"„{label}“ ist schon freigegeben und läuft."


def _realtime_state(state: dict[str, Any], down: dict[str, Any], readiness: dict[str, Any]) -> dict[str, Any]:
    """Wie der Wächter auf einem Server läuft: `realtime_requested` heißt eingeschaltet, `realtime_on` auch wirklich
    in Echtzeit (clamonacc nicht als gestoppt gemeldet, kein Rückfall auf den Minuten-Takt; `realtime_down_since` ist
    der Zeitpunkt des Rückfalls). Ein Rückfall (`down`, Zeile `rt.DOWN_KIND`) gilt nur für dieses Einschalten."""
    requested = bool(state.get("enabled", False))
    since = down.get("since")
    current = down.get("changed_at") == state.get("changed_at")
    down_since = since if requested and current and isinstance(since, str) else None
    running = readiness.get("clamonacc_active")
    return {
        "realtime_on": requested and running is not False and down_since is None,
        "realtime_requested": requested,
        "realtime_down_since": down_since,
    }


def _threats(n: int) -> str:
    """"1 Bedrohung", "3 Bedrohungen" statt "Bedrohung(en)"."""
    return "1 Bedrohung" if n == 1 else f"{n} Bedrohungen"


SCAN_WITHOUT_QUARANTINE = (
    "Der Scan läuft. Funde werden nicht automatisch in die Quarantäne verschoben, weil du keine Befehle auf Servern "
    "ausführen darfst. Sie bleiben offen, bis jemand mit diesem Recht sie prüft."
)


def _granted(check: Any) -> Any:
    """Dependency mit denselben Parametern wie `check`, die statt 403 `False` ergibt."""

    async def granted(*args: Any, **kwargs: Any) -> bool:
        try:
            result = check(*args, **kwargs)
            if inspect.isawaitable(result):
                await result
        except HTTPException as exc:
            if exc.status_code != status.HTTP_403_FORBIDDEN:
                raise
            return False
        return True

    granted.__signature__ = inspect.signature(check, eval_str=True).replace(return_annotation=bool)  # type: ignore[attr-defined]
    return granted


async def _open_upgrade(ctx: ExtensionContext, host_id: str) -> Any | None:
    """Neueste offene Update-Aktion für den Server, auch unter früheren Erweiterungskennungen."""
    rows = await ctx.actions.list(host_id=host_id, action_type=ACTION_UPGRADE, open_only=True, limit=1)
    return rows[0] if rows else None


def build_routers(
    ctx: ExtensionContext, defender: Defender, updates: UpdateCenter | None = None, guard: Guard | None = None,
) -> tuple[APIRouter, APIRouter]:
    read = APIRouter(prefix="/defender")
    manage = APIRouter(prefix="/defender")
    # Vorschläge laufen als root auf dem Server, bei voller Autonomie ohne Freigabe: dafür braucht es das Recht dazu.
    execute = [Depends(ctx.api.require_permission("hosts.execute"))]
    may_execute = _granted(ctx.api.require_permission("hosts.execute"))
    current_actor = Depends(ctx.api.current_actor)

    async def _hosts(host_ids: list[str] | str) -> list:
        targets = await defender.target_hosts()
        if host_ids == "all":
            return targets
        wanted = set(host_ids)
        chosen = [h for h in targets if h.id in wanted]
        if not chosen:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Keiner der gewählten Server ist für den Virenschutz verfügbar.")
        return chosen

    commands = ActionCommands(defender)

    def _proposal(decision: GateDecision, risk: Risk) -> dict:
        # `risk`: Die Seite prüft damit, ob der Nutzer selbst freigeben darf (`actions.approve:<risiko>`); sie soll
        # die Stufe nicht raten (dist-upgrade ist "hoch").
        return {"action_id": decision.action_id, "status": decision.status.value, "risk": risk.value}

    async def _propose(host: Any, action_type: str, fields: dict, reason: str, actor: Actor, risk: Risk,
                       *, error_status: int = status.HTTP_400_BAD_REQUEST) -> dict:
        decision = await commands.submit(ctx, host, action_type, fields, reason, actor, risk, error_status=error_status)
        return _proposal(decision, risk)

    @read.get("/overview")
    async def overview(refresh: bool = False, show_output: bool = Depends(may_execute)) -> dict:
        return await defender.overview(refresh=refresh, show_output=show_output)

    @read.get("/realtime/readiness")
    async def realtime_readiness(refresh: bool = False, show_output: bool = Depends(may_execute)) -> dict:
        """Je Server: Könnte der Viren-Wächter dort in Echtzeit laufen, und läuft er schon so? Nur eine Abfrage."""
        hosts = await defender.target_hosts()
        rows = await asyncio.gather(*(defender.realtime_readiness(h, refresh=refresh) for h in hosts))
        states, downs = await load_baselines(ctx, rt.STATE_KIND), await load_baselines(ctx, rt.DOWN_KIND)
        result = []
        for h, row in zip(hosts, rows, strict=True):
            state = states.get(h.id) or {}
            mode = _realtime_state(state, downs.get(h.id) or {}, row)
            notice = await defender.realtime_reconfigure_note(h.id, state)
            if notice:
                mode["realtime_on"] = False
                row = {**row, "notes": [*(row.get("notes") or []), notice]}
            if not show_output and row.get("error"):
                row = {**row, "error": STATUS_CHECK_FAILED}
            result.append({
                "host_id": h.id, "host_name": h.display_name or h.name, **row,
                **mode,
            })
        return {"hosts": result}

    @read.get("/widgets/protection")
    async def protection_widget() -> dict:
        """Kachel für die Übersicht: erste Zeile Gesamtlage, danach je Server."""
        o = await defender.overview(show_output=False)
        sm = o["summary"]
        if sm["hosts"] == 0:
            # Ohne prüfbaren Server wäre "Schutzwert 0 / 100, keine Bedrohung" irreführend. Entweder gibt es gar keinen
            # Server oder keinen prüfbaren (Linux, verwaltet, mit SSH-Zugang, ggf. mit der eingestellten Markierung).
            if sm.get("hosts_known", 0) > 0:
                title = "Noch kein Server prüfbar"
                subtitle = ("Nodvard Shield prüft Linux-Server mit SSH-Zugang (und, falls eingestellt, der passenden Markierung). "
                            "Einstellungen → Server & Zugänge → Zugang einrichten.")
            else:
                title = "Noch kein Server"
                subtitle = "Füge zuerst einen Server hinzu (Einstellungen → Server & Zugänge)."
            # Offene Funde aus älteren Scans bleiben auch ohne Server offen und stehen in der Kachel.
            threats = sm.get("open_threats", 0)
            label, tone = (_threats(threats), "danger") if threats else ("nichts zu bewerten", "neutral")
            return {"data": [{"title": title, "subtitle": subtitle, "label": label, "tone": tone}], "meta": {}}
        rows = [{
            "title": f"Schutzwert {sm['score']} / 100",
            "subtitle": f"{sm['protected']}/{sm['hosts']} Server geschützt · {sm['quarantined']} in Quarantäne",
            "label": _threats(sm["open_threats"]) if sm["open_threats"] else "keine Bedrohung",
            "tone": "danger" if sm["open_threats"] else ("good" if sm["score"] >= 80 else "warn"),
        }]
        for h in o["hosts"]:
            scan = h.get("last_scan") or {}
            status = scan.get("status")
            # Offene Funde und das Ergebnis des letzten Scans kommen aus derselben Quelle wie die Kopfzeile (`overview`):
            # Nach Quarantäne oder Löschen steht hier nicht mehr "Bedrohung", ein offener Fund des Wächters dagegen
            # auch bei sauberem Scan.
            open_findings = int(h.get("open_findings") or 0)
            outcome = h.get("last_scan_outcome")
            done = status == "infected" and outcome in ("quarantined", "excluded", "accepted", "cleaned")
            if open_findings:
                label, tone = _threats(open_findings), "danger"
            elif not h.get("clamav_installed"):
                label, tone = "ohne Virenschutz", "warn"
            elif status == "infected" and not done:
                label, tone = "Bedrohung", "danger"
            elif (status == "clean" or done) and h.get("signature_stale") is True:
                label, tone = "Signaturen veraltet", "warn"
            elif done:
                label, tone = {
                    "quarantined": ("in Quarantäne", "warn"),
                    "excluded": ("Funde per Ordnerausschluss ausgeblendet", "neutral"),
                    "accepted": ("als harmlos markiert", "neutral"),
                }.get(outcome, ("bereinigt", "good"))
            elif status == "clean":
                label, tone = "sauber", "good"
            elif status == "running" or h.get("scanning"):
                label, tone = "Scan läuft", "accent"
            else:
                label, tone = "noch nicht gescannt", "neutral"
            audit = h.get("last_ok_audit") or h.get("last_audit") or {}
            hardening = f" · Härtung {audit['hardening_index']}" if audit.get("hardening_index") is not None else ""
            rows.append({"title": h["host_name"], "subtitle": f"ClamAV {h.get('clamav_version') or '–'}{hardening}", "label": label, "tone": tone})
        return {"data": rows, "meta": {}}

    @read.get("/updates")
    async def updates_overview(show_output: bool = Depends(may_execute)) -> dict:
        assert updates is not None
        return await updates.overview(show_output=show_output)

    @read.get("/guests")
    async def guests_overview() -> dict:
        return await Guests(ctx).overview(await load_baselines(ctx, "updates"))

    @read.get("/guard")
    async def guard_overview() -> dict:
        assert guard is not None
        return await guard.overview()

    @read.get(
        "/events",
        responses={400: {"description": HTTPStatus.BAD_REQUEST.phrase, "content": {"application/json": {}}}},
    )
    async def events(
        all: bool = False, host: str | None = None,  # noqa: A002 - Query-Parameter heißt so
        before: AwareDatetime | None = None, before_id: str | None = Query(None, max_length=64),
    ) -> list[dict]:
        assert guard is not None
        if (before is None) != (before_id is None):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Für ältere Ereignisse werden Zeitpunkt und Ereignis-ID benötigt.")
        cursor = (before, before_id) if before is not None and before_id is not None else None
        return await guard.list_events(include_acknowledged=all, host_id=host, before=cursor)

    @read.get("/widgets/security")
    async def security_widget() -> dict:
        """Kachel "Sicherheitslage": Updates, Einbruchschutz und die offenen Ereignisse."""
        rows: list[dict[str, Any]] = []
        if updates is not None:
            us = (await updates.overview(show_output=False))["summary"]
            errors = us.get("errors", 0)
            if us["checked"] or errors:
                if us["security"]:
                    label, tone = f"{us['security']} Sicherheit", "danger"
                elif us["packages"]:
                    label, tone = f"{us['packages']} offen", "warn"
                elif errors:
                    label, tone = "Prüfung fehlgeschlagen", "warn"
                else:
                    label, tone = "aktuell", "warn" if us["reboot"] else "good"
                subtitle = f"{us['up_to_date']}/{us['hosts']} Server aktuell"
                if us["reboot"]:
                    subtitle += f" · Neustart nötig: {us['reboot']}"
                if errors:
                    checks = "Prüfung" if errors == 1 else "Prüfungen"
                    subtitle += f" · {errors} {checks} fehlgeschlagen. Unter Updates erneut prüfen."
                rows.append({"title": "Updates", "label": label, "tone": tone, "subtitle": subtitle})
        if guard is not None:
            go = await guard.overview()
            gs = go["summary"]
            if go["hosts"]:
                window_status = gs.get("ssh_window_status")
                if window_status == "unavailable":
                    ssh = "Anzahl der SSH-Fehlversuche unbekannt"
                else:
                    minimum = "mindestens " if window_status == "partial" else ""
                    ssh = f"{minimum}{gs['failed_24h']} SSH-Fehlversuche (24 Std.)"
                port_errors = gs.get("ports_unavailable", 0)
                label, tone = "ruhig", "good"
                if gs["open_events"]:
                    label, tone = f"{gs['open_events']} Ereignis(se)", "danger"
                elif port_errors:
                    label, tone = "Prüfung fehlgeschlagen", "warn"
                elif window_status in {"partial", "unavailable"}:
                    label, tone = "SSH-Zählung unvollständig", "warn"
                rows.append({
                    "title": "Einbruchschutz", "label": label, "tone": tone,
                    "subtitle": f"{ssh} · {gs['banned']} gesperrt · Fail2ban {gs['fail2ban_running']}/{gs['hosts']}"
                    + (f" ({gs['fail2ban_unreadable']} nicht lesbar)" if gs.get("fail2ban_unreadable") else "")
                    + (f" · Portprüfung fehlgeschlagen ({port_errors} Server)" if port_errors else ""),
                })
                tone_by = {"critical": "danger", "warning": "warn", "info": "accent"}
                for ev in (await guard.list_events(limit=4)):
                    rows.append({"title": ev["title"], "subtitle": ev["host_name"], "label": ev["kind_label"], "tone": tone_by.get(ev["severity"], "neutral")})
        return {"data": rows, "meta": {}}

    @read.get("/scans")
    async def scans(
        host: str | None = None, limit: int = Query(100, ge=1, le=1000), include_watch: bool = False,
        show_output: bool = Depends(may_execute),
    ) -> list[dict]:
        return await defender.list_scans(
            host=host, limit=max(1, min(limit, 500)), include_watch=include_watch, show_output=show_output,
        )

    @read.get("/findings")
    async def findings(status_filter: str | None = None, host: str | None = None) -> list[dict]:
        return await defender.list_findings(host=host, status=status_filter)

    @read.get(
        "/findings/page", response_model=_FindingsPage,
        responses={400: {"description": HTTPStatus.BAD_REQUEST.phrase, "content": {"application/json": {}}}},
    )
    async def findings_page(
        status_filter: str | None = None, host: str | None = None, active_only: bool = False,
        cursor: str | None = Query(None, max_length=100),
        limit: int = Query(1000, ge=1, le=1000),
    ) -> dict[str, Any]:
        before = None
        if cursor is not None:
            stamp, _, finding_id = cursor.partition("|")
            try:
                detected_at = datetime.fromisoformat(stamp)
                if detected_at.tzinfo != UTC or not 1 <= len(finding_id) <= 64:
                    raise ValueError
            except ValueError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ungültiger Cursor für die Fundliste.") from exc
            before = (detected_at, finding_id)
        return await defender.findings_page(host=host, status=status_filter, active_only=active_only, before=before, limit=limit)

    @read.get("/findings-page")
    async def findings_page_with_offset(
        active: bool = True, host: str | None = None, offset: int = Query(0, ge=0, le=9223372036854775807),
        limit: int = Query(200, ge=1, le=500),
        cursor: str | None = Query(None, max_length=256),
    ) -> dict:
        try:
            return await defender.findings_page(active=active, host=host, offset=offset, limit=limit, cursor=cursor)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @read.get("/audits")
    async def audits(show_output: bool = Depends(may_execute)) -> list[dict]:
        return await defender.latest_audits(show_output=show_output)

    @manage.post(
        "/scans",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400,)},
    )
    async def start_scan(payload: _ScanIn, allowed: bool = Depends(may_execute)) -> dict:
        given = [p.strip() for p in payload.paths or [] if p.strip()]
        if payload.kind == "custom" and not given:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Für einen eigenen Scan bitte mindestens einen Ordner angeben.")
        relative = [p for p in given if not p.startswith("/")]
        if relative:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Ordner bitte mit vollem Pfad ab „/“ angeben, zum Beispiel /var/www. Nicht so: {', '.join(relative[:3])}.",
            )
        paths = given or None
        # Die Quarantäne läuft als root: Ohne dieses Recht bleiben Funde dieses Scans liegen.
        ids = await defender.start_scans(
            await _hosts(payload.host_ids), payload.kind, paths=paths, trigger="manual", auto_quarantine=allowed,
        )
        # Nur wenn der Schalter an ist, liegt es am fehlenden Recht; sonst bleiben Funde ohnehin offen.
        if not (await ctx.settings.get()).get("auto_quarantine", False):
            return {"scans": ids, "auto_quarantine": False}
        if allowed:
            return {"scans": ids}
        return {"scans": ids, "auto_quarantine": False, "hint": SCAN_WITHOUT_QUARANTINE}

    @manage.post(
        "/updates/check",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400,)},
    )
    async def updates_check(payload: _AuditIn) -> dict:
        assert updates is not None
        return {"hosts": updates.start_check(await _hosts(payload.host_ids))}

    @manage.post(
        "/guard/check",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400,)},
    )
    async def guard_check(payload: _AuditIn) -> dict:
        assert guard is not None
        return {"hosts": guard.start(await _hosts(payload.host_ids))}

    @manage.get("/events/acknowledge-all/snapshot")
    async def acknowledge_snapshot() -> dict:
        assert guard is not None
        return {"through": await guard.event_cutoff()}

    @manage.post("/events/acknowledge-all")
    async def acknowledge_all(payload: _AcknowledgeAllIn | None = None, host: str | None = None,
                              through: AwareDatetime | None = None,
                              actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        assert guard is not None
        done, kept = await guard.acknowledge_all(actor, host_id=host, event_ids=set(payload.event_ids) if payload else None, through=through)
        return {"acknowledged": done, "kept_open": kept}

    @manage.post(
        "/events/{event_id}/acknowledge",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (409, 503)},
    )
    async def acknowledge(event_id: str, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        assert guard is not None
        try:
            done = await guard.acknowledge(event_id, actor)
        except GuardUnavailable as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
        if not done:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Ereignis unbekannt oder schon erledigt.")
        return {"ok": True}

    def _browser_addresses(request: Request) -> list[str]:
        """Die Adresse des Browsers; kamen Weiterleitungs-Kopfzeilen von einem nicht eingetragenen Proxy, auch die aus
        `X-Forwarded-For` (die Gegenstelle ist dann nur der Proxy)."""
        found = [request.client.host] if request.client else []
        forwarding = request.scope.get("nodvard_deck.forwarding")
        if forwarding is not None and not forwarding.trusted and forwarding.forwarded_headers:
            found += ix.forwarded_hosts(request.headers.getlist("x-forwarded-for"))
        return found

    async def _refuse_lockout(host: Any, ip: str, jail: str, browsers: list[str]) -> None:
        """409 statt eines Vorschlags, der jemanden aussperrt: unbekannter Jail, die Adresse des Browsers oder die,
        über die Deck den Server erreicht."""
        def refuse(detail: str) -> HTTPException:
            return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

        if any(ix.same_address(browser, ip) for browser in browsers):
            raise refuse(ix.BROWSER_SELF_REFUSED)
        guard = await load_baseline(ctx, host.id, "guard") or {}
        jails = guard.get("jails")
        if not isinstance(jails, dict) or not jails:
            raise refuse(ix.JAILS_NONE if guard.get("fail2ban") == "running" and jails == {} else ix.JAILS_UNKNOWN)
        if jail not in jails:
            # Die Namen kommen vom Server.
            known = ", ".join(sorted(name for name in jails if ix.valid_jail(name)))
            raise refuse(f"Den Jail „{jail}“ gibt es auf diesem Server nicht (laut letzter Prüfung: {known}).")
        try:
            with ctx.exec.read_access(host):
                seen = await ctx.exec.run(host, ix.DECK_ADDRESS_COMMAND, timeout_s=15)
        except Exception:  # noqa: BLE001 - beim Ausführen prüft der Server selbst noch einmal
            return
        if not (seen.stdout or "").strip():
            raise refuse(ix.DECK_ADDRESS_UNKNOWN)
        if ix.is_deck_address(ip, seen.stdout or ""):
            raise refuse(ix.DECK_SELF_REFUSED)

    @read.get(
        "/hosts/{host_id}/fail2ban",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (404, 409)},
    )
    async def fail2ban_settings(host_id: str) -> dict:
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Server.")
        try:
            return await f2b.read(ctx, host)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @manage.post(
        "/hosts/{host_id}/fail2ban", dependencies=execute,
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400, 404, 409)},
    )
    async def fail2ban_propose(host_id: str, payload: _Fail2banIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Server.")
        try:
            current = await f2b.read(ctx, host)
            fields = f2b.settings({**payload.model_dump(), "deck_address": current["deck_address"],
                                   "available_jails": current["available_jails"], "sshd_backend": current["sshd_backend"]},
                                  strict=True)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        reason = f"Fail2ban-Einstellungen auf {host.display_name or host.name} ändern"
        if getattr(host, "credential_username", None) == "root":
            reason += ". " + av.HELPER_INSTALL_NOTE
        return await _propose(host, ACTION_FAIL2BAN_CONFIG, fields, reason, actor, Risk.MEDIUM)

    @manage.post(
        "/hosts/{host_id}/ban", dependencies=execute,
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400, 404, 409)},
    )
    async def ban(
        host_id: str, payload: _BanIn, request: Request, actor: Actor = Depends(ctx.api.current_actor),
    ) -> dict:
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Server.")
        try:
            ip = ix.canonical_ip(payload.ip)
            ix.ban_command(ip, payload.jail, unban=payload.unban)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        if not payload.unban:
            await _refuse_lockout(host, ip, payload.jail, _browser_addresses(request))
        verb = "entsperren" if payload.unban else "sperren"
        return await _propose(host, ACTION_BAN, {"ip": ip, "jail": payload.jail, "unban": payload.unban},
                              f"{ip} auf {host.display_name or host.name} {verb} (Fail2ban)", actor, Risk.LOW)

    @manage.post(
        "/hosts/{host_id}/upgrade", dependencies=execute,
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (404, 409)},
    )
    async def upgrade(host_id: str, payload: _UpgradeIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        assert updates is not None
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Server.")
        if payload.mode == "reboot":
            return await _propose(host, ACTION_REBOOT, {}, f"Neustart von {host.display_name or host.name}", actor, Risk.HIGH)
        result = await commands.propose_available_upgrade(ctx, updates, host, payload.mode, actor, wait_s=REQUEST_WAIT_S)
        if isinstance(result, str):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=result)
        decision, risk = result
        return _proposal(decision, risk)

    propose_all_running = False

    @manage.post(
        "/updates/propose-all", dependencies=execute,
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (409,)},
    )
    async def propose_all(payload: _ProposeAllIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        """Legt für viele Server je einen Update-Vorschlag an; freigegeben wird wie sonst unter "Aktionen".

        Ohne SSH und ohne Warten (`PROPOSE_ALL_WAIT_S`); Server ohne gespeicherten Stand werden übersprungen."""
        nonlocal propose_all_running
        assert updates is not None
        mode = payload.mode
        if propose_all_running:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="Es werden gerade schon Vorschläge angelegt – bitte einen Moment warten.")
        propose_all_running = True
        try:
            rows = {r["host_id"]: r for r in (await updates.overview(show_output=True))["hosts"]}
            if payload.host_ids is None:
                chosen: list[str] = [hid for hid, r in rows.items() if _nothing_to_do(r, mode) is None]
            else:
                chosen = list(dict.fromkeys(payload.host_ids))
            results: list[dict[str, Any]] = []

            for host_id in chosen:
                row = rows.get(host_id)
                if row is None:
                    results.append({"host_id": host_id, "name": host_id, "result": "skipped",
                                    "reason": "Unbekannter Server oder nicht für die Update-Zentrale verfügbar."})
                    continue
                name = row["host_name"]
                out: dict[str, Any] = {"host_id": host_id, "name": name}
                results.append(out)
                skip = _nothing_to_do(row, mode)
                if skip is None and row.get("busy"):
                    skip = "Es läuft gerade ein Einspiel-Lauf."
                if skip is not None:
                    out.update(result="skipped", reason=skip)
                    continue
                try:
                    host = await ctx.hosts.get(host_id)
                    if host is None:
                        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server nicht mehr bekannt.")
                    result = await commands.propose_available_upgrade(ctx, updates, host, mode, actor, wait_s=PROPOSE_ALL_WAIT_S)
                except HTTPException as exc:
                    out.update(result="failed", reason=str(exc.detail))
                    continue
                except Exception as exc:  # noqa: BLE001 - ein Server darf die Vorschläge der anderen nicht abbrechen
                    logging.getLogger(LOGGER).exception("shield_propose_all_failed host=%s", host_id)
                    out.update(result="failed", reason=_client_reason(exc))
                    continue
                if isinstance(result, str):
                    out.update(result="skipped", reason=result)
                    continue
                decision, risk = result
                if decision.status.value == "denied":
                    # Sperrliste oder Anti-Flapping des Gates: ein Eintrag steht trotzdem unter "Aktionen".
                    out.update(result="failed", reason=decision.detail or "Das Gate hat den Vorschlag abgelehnt.",
                               action_id=decision.action_id, status=decision.status.value, risk=risk.value)
                    continue
                out.update(result="proposed", **_proposal(decision, risk))

            counts = {kind: sum(1 for r in results if r["result"] == kind) for kind in ("proposed", "skipped", "failed")}
            counts["total"] = len(results)
            try:
                await ctx.audit.log(
                    action=f"{EXT_ID}.updates_proposed_all",
                    outcome="failure" if counts["failed"] and not counts["proposed"] else "success",
                    reason=f"{up.MODE_LABEL[mode]}: {counts['proposed']} vorgeschlagen, {counts['skipped']} übersprungen, "
                           f"{counts['failed']} fehlgeschlagen",
                    detail={"mode": mode, **counts, "host_ids": [r["host_id"] for r in results if r["result"] == "proposed"]},
                    actor=actor,
                )
            except Exception:  # noqa: BLE001 - Vorschläge stehen schon unter "Aktionen", das Protokoll darf nichts kippen
                logging.getLogger(LOGGER).exception("shield_propose_all_audit_failed")
            return {"mode": mode, "results": results, "counts": counts}
        finally:
            propose_all_running = False

    briefing_running = False

    @manage.post(
        "/briefing",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (409,)},
    )
    async def briefing_now() -> dict:
        """Lagebericht jetzt. Dauert bei einem nicht erreichbaren Server bis ~20 s;
        ein zweiter Klick (auch aus einem anderen Tab) legt kein zweites Briefing an."""
        nonlocal briefing_running
        if briefing_running:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Der Lagebericht wird gerade schon erstellt – bitte einen Moment warten.")
        briefing_running = True
        try:
            return await defender.send_briefing(
                await updates.overview(show_output=False) if updates is not None else None, await guard.summary_line() if guard is not None else None,
            )
        finally:
            briefing_running = False

    @manage.post(
        "/audits",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400,)},
    )
    async def start_audit(payload: _AuditIn) -> dict:
        """Startet je Server ein Audit und antwortet sofort: `started` (neu), `running` (lief schon, es startet kein
        zweites) und `audits` (je Server seit wann, für "läuft seit ...")."""
        hosts = await _hosts(payload.host_ids)
        return {"hosts": len(hosts), **await defender.start_audits(hosts, trigger="manual")}

    @manage.post(
        "/findings/{finding_id}/quarantine", dependencies=execute,
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (409,)},
    )
    async def quarantine(finding_id: str, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        ok, message = await defender.quarantine(finding_id, actor=actor)
        if not ok:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)
        return {"ok": True}

    @manage.post(
        "/findings/{finding_id}/ignore",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (409,)},
    )
    async def ignore(finding_id: str, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        if not await defender.ignore(finding_id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Dieser Fund ist nicht (mehr) offen.")
        await ctx.audit.log(action=f"{EXT_ID}.finding_ignored", outcome="success", reason=finding_id, actor=actor)
        return {"ok": True}

    @manage.post(
        "/findings/{finding_id}/reopen",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (409,)},
    )
    async def reopen(finding_id: str, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        ok, message = await defender.reopen(finding_id)
        if not ok:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)
        await ctx.audit.log(action=f"{EXT_ID}.finding_reopened", outcome="success", reason=finding_id, actor=actor)
        return {"ok": True}

    @manage.post(
        "/findings/exclude-folder", dependencies=[*execute, Depends(ctx.api.require_permission("extensions.manage"))],
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (409,)},
    )
    async def exclude_folder(payload: _ExcludeFolderIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        """Nimmt einen Ordner mit offenen Funden aus den Scans aus und schließt die Funde darin.

        Die Ausnahme gilt für alle Server, darum braucht es wie auf der Einstellungsseite `extensions.manage`."""
        if not payload.all_servers:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Die Ausnahme gilt für alle Server. Das muss ausdrücklich bestätigt werden.",
            )
        try:
            folder, closed, unchecked = await defender.exclude_folder_for_findings(payload.host_id, payload.folder, actor=actor)
        except ExcludeRefused as err:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Dieser Ordner lässt sich nicht ausnehmen: {err}") from err
        return {"ok": True, "folder": folder, "closed": closed, "unchecked": unchecked}

    @manage.post(
        "/findings/pentest-folders", dependencies=[*execute, Depends(ctx.api.require_permission("extensions.manage"))],
        responses={409: {"description": HTTPStatus(409).phrase, "content": {"application/json": {}}}},
    )
    async def pentest_folders(payload: _PentestFoldersIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        try:
            folders, changed = await defender.set_pentest_tool_excludes(
                payload.host_id, payload.os_id, enabled=payload.enabled,
            )
        except ExcludeRefused as err:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err)) from err
        await ctx.audit.log(
            action=f"{EXT_ID}.pentest_folders_{'excluded' if payload.enabled else 'restored'}", outcome="success",
            reason=f"{payload.host_id} ({changed} Funde)", actor=actor,
        )
        return {"ok": True, "folders": folders, "changed": changed}

    @manage.post(
        "/findings/reopen-folder",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (409,)},
    )
    async def reopen_folder(payload: _ReopenFolderIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        """Öffnet die Funde wieder, die das Ausnehmen eines Ordners geschlossen hat. Die Ausnahme selbst bleibt."""
        try:
            reopened = await defender.reopen_folder(payload.host_id, payload.folder)
        except ExcludeRefused as err:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err)) from err
        await ctx.audit.log(
            action=f"{EXT_ID}.folder_findings_reopened", outcome="success",
            reason=f"{payload.host_id}:{payload.folder} ({reopened} Funde)", actor=actor,
        )
        return {"ok": True, "reopened": reopened}

    @manage.post(
        "/findings/{finding_id}/{action}", dependencies=execute,
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (404, 409)},
    )
    async def restore_or_delete(finding_id: str, action: Literal["restore", "delete"], actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        f = await defender.finding(finding_id)
        if f is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Fund.")
        if f["status"] != "quarantined" or not f["quarantine_path"]:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Die Datei liegt nicht in der Quarantäne.")
        host = await ctx.hosts.get(f["host_id"])
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server nicht mehr bekannt.")
        if action == "restore":
            # Das Ziel steht nur in der Ablage auf dem Server; der Pfad aus der Datenbank ist nur der laut Fund.
            reason = f"Wiederherstellen an den hinterlegten Ort (laut Fund: {f['path']}; {f['signature']})"
            return await _propose(host, ACTION_RESTORE, {"finding_id": finding_id}, reason, actor, Risk.MEDIUM,
                                  error_status=status.HTTP_409_CONFLICT)
        return await _propose(host, ACTION_DELETE, {"finding_id": finding_id},
                              f"Endgültig löschen: {f['path']} ({f['signature']})", actor, Risk.MEDIUM,
                              error_status=status.HTTP_409_CONFLICT)

    @manage.post(
        "/realtime/{host_id}", dependencies=execute,
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400, 404, 409)},
    )
    async def realtime_switch(host_id: str, payload: _RealtimeIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        """Schlägt vor, den Wächter auf dem Server in Echtzeit laufen zu lassen oder zurück auf den Minuten-Takt."""
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Server.")
        name = host.display_name or host.name
        identity = None
        if payload.enable:
            identity = await ctx.hosts.ssh_identity(host.id)
            if identity is None:
                # Der SSH-Erstkontakt kann den Server-Schlüssel übernehmen, wenn Deck das erlaubt.
                await defender.realtime_readiness(host, refresh=True)
                defender.forget_readiness(host.id)
                identity = await ctx.hosts.ssh_identity(host.id)
            if identity is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Prüfe zuerst den SSH-Zugang und bestätige den Server-Schlüssel.",
                )
            ready = await defender.realtime_readiness(host, refresh=True, expected_ssh_identity=identity)
            if not ready.get("possible"):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=" ".join(ready.get("reasons") or []))
            if not ready.get("clamd_installed"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"{av.REALTIME_NO_PACKAGE} Bitte zuerst installieren; Nodvard Deck installiert es nicht selbst.",
                )
        settings = await ctx.settings.get()
        fields: dict[str, Any] = {
            "enable": payload.enable,
            "watch": settings.get("watch_paths") or av.WATCH_PATHS,
            "exclude": [
                *(settings.get("exclude_paths") or []), *await defender.pentest_tool_folders(host.id, ssh_identity=identity),
            ],
            "max_mb": max_filesize_mb(settings),
        }
        if identity is not None:
            fields["ssh_identity"] = identity
        reason = f"Viren-Wächter auf {name} in Echtzeit" if payload.enable else f"Viren-Wächter auf {name} zurück auf Intervall"
        return await _propose(host, ACTION_REALTIME, fields, reason, actor, Risk.MEDIUM)

    @manage.post(
        "/realtime/{host_id}/reset-binding", dependencies=[*execute, Depends(ctx.api.require_permission("extensions.manage"))],
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400, 404, 409)},
    )
    async def realtime_reset_binding(
        host_id: str, payload: _RealtimeResetIn, actor: Actor = current_actor,
    ) -> dict:
        """Löst nach bestätigter Außerbetriebnahme die in Deck gespeicherte Wächter-Bindung."""
        if not payload.confirm_stopped:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Bestätige die Außerbetriebnahme des bisherigen Wächters.")
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Server.")
        try:
            await defender.reset_realtime_binding(host.id, payload.changed_at)
        except ExcludeRefused as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        await ctx.audit.log(
            action="shield.realtime_binding_reset", outcome="success", actor=actor, target_type="host", target_id=host.id,
            reason="Außerbetriebnahme des bisherigen Echtzeit-Wächters bestätigt.",
        )
        return {"ok": True}

    @manage.post(
        "/hosts/{host_id}/install", dependencies=execute,
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (404,)},
    )
    async def install(host_id: str, payload: _InstallIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Server.")
        risk = Risk.LOW if payload.package == "signatures" else Risk.MEDIUM
        return await _propose(host, ACTION_INSTALL, {"package": payload.package},
                              f"{_INSTALL_LABEL[payload.package]} auf {host.display_name or host.name}", actor, risk)

    return read, manage
