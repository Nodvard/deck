"""Update-Zentrale: Update-Stand je Server prüfen, Updates einspielen (von Hand oder nach Zeitplan) und berichten.

Einspielen läuft entkoppelt vom SSH-Kanal (`detached.py`); nach einem Dashboard-Neustart setzt `resume_interrupted` fort.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import socket
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from nodvard_deck.core.ssh import SshError, SshTimeout
from nodvard_sdk import ActionResult, ActionStatus, Notification, Severity, current_job_trigger
from nodvard_sdk.errors import (
    ActionBlocked,
    HostUnreachable,
    NodvardError,
    PermissionDenied,
    error_message,
)
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import OperationalError

from . import detached as dt
from . import updates as up
from .antivirus import (
    HELPER_UPDATE_VERSION,
    NO_ROOT,
    as_root,
    no_root_message,
    via_helper,
)
from .hostscope import host_scope
from .ids import ACTION_UPGRADE, EXT_ID, LOGGER, SOC_PATH
from .models import BaselineRecord, UpdateRunRecord

if TYPE_CHECKING:
    from nodvard_sdk import Event, ExtensionContext, GateDecision, Host

    from .defender import Defender

CHECK_TIMEOUT = 2 * 60
CHECK_BUSY_MESSAGE = "Auf diesem Server läuft noch eine Paketprüfung. Bitte später erneut versuchen."
CHECK_CONNECTION_MESSAGE = "Server nicht erreichbar. Die SSH-Verbindung prüfen und anschließend erneut prüfen."
CHECK_FAILED_MESSAGE = "Die Update-Suche ist fehlgeschlagen. Bitte anschließend erneut prüfen."
# Längste Wartezeit auf einen entkoppelten Lauf; der Lauf selbst wird nie beendet und kann auf dem Server weiterlaufen.
UPGRADE_TIMEOUT = 45 * 60
LAUNCH_TIMEOUT_S = 90  # Start: Ordner anlegen, Lauf abkoppeln, bis 5 s auf die pid warten
POLL_INTERVAL_S = 10
# Nach der Wartezeit wird gedrosselt weiter nachgefragt, damit ein später fertiger Lauf nicht als Fehler stehen bleibt.
LATE_POLL_INTERVAL_S = 60
ACTION_RESULT_TRIES = 3
ACTION_SAVE_RETRY_DELAY_S = 1
LATE_FOLLOW_S = 2 * 3600 + 15 * 60  # zusammen mit der Wartezeit rund 3 Stunden
POLL_TIMEOUT_S = 30
UNKNOWN_GRACE_S = 60  # so lange darf ein gerade gestarteter Lauf noch "unbekannt" sein
# Fehlt nach dem Start so lange jede Antwort, wird im Hintergrund weiter nachgefragt.
REACH_GRACE_S = 3 * 60
START_FAILED_PREFIX = "Start fehlgeschlagen:"  # steht schon während des Wartens an der Lauf-Zeile (siehe `_resume`)
RESUME_DELAY_S = 5  # nach dem Start kurz warten, bis Netz und SSH wieder da sind
RESUME_MIN_WAIT_S = 5 * 60  # nach einem Neustart mindestens so lange nachfragen
BUSY_MESSAGE = "Auf diesem Server läuft schon ein Update-Lauf."
REBOOT_PENDING_MESSAGE = "Auf diesem Server wurde ein Neustart ausgelöst. Bitte danach erneut versuchen."
AUTO_UPDATES_OFF = "Automatische Updates sind ausgeschaltet, es wurde nichts eingespielt."
REBOOT_APPROVAL = "reboot_approval"
REBOOT_PENDING = "reboot_pending"
AUTO_REBOOT_HELD = "Neustart ausgelassen, weil das letzte Update fehlgeschlagen ist oder noch läuft."
REBOOT_ALREADY_PENDING = "Der Server hat bereits einen Neustart vorgemerkt."
LOST_MESSAGE = ("Der Update-Lauf wurde auf dem Server abgebrochen (Neustart oder Absturz?). "
                "Bitte dort „sudo dpkg --configure -a“ ausführen und neu prüfen.")
MISSING_RUN_MESSAGE = "Der Update-Lauf wurde auf dem Server nicht gefunden."
_NO_UPDATE_REPLY = "Der Update-Lauf hat keine Rückmeldung geliefert."
_UPDATE_REPLY_TIMEOUT = "Keine Rückmeldung mehr – der Lauf kann auf dem Server noch weiterlaufen."
MAX_PARALLEL = 4
# Der Zeitplaner überspringt einen Lauf, wenn das Dashboard dann nicht lief. Ausgeblieben ist eine Prüfung, wenn der
# letzte Versuch vor dem zuletzt fälligen Zeitpunkt (`last_due`) liegt.
CATCH_UP_DELAY_S = 2 * 60  # nach dem Start kurz warten, bis Netz und SSH da sind
# Der Hinweis erscheint erst so lange nach dem Zeitpunkt, weil die Tagesprüfung für mehrere Server einige Minuten braucht.
OVERDUE_HINT_GRACE_S = 15 * 60
DEFAULT_ZONE = "Europe/Berlin"  # wie im Kern, wenn weder eine Einstellung noch die Umgebung eine Zone nennt
# Nach „Neu starten“ (shutdown -r +1) wird der Stand nach 4 Minuten, bei Bedarf noch zweimal, selbst neu geprüft.
RECHECK_AFTER_REBOOT_S = 4 * 60
RECHECK_TRIES = 3
# Nach dem Zurücksetzen braucht der Gast einen Moment, bis SSH wieder antwortet.
RECHECK_AFTER_ROLLBACK_S = 60
# Ohne bestätigten Neustart bleibt die Sperre so lange bestehen.
REBOOT_PENDING_MAX_S = 30 * 60

type _ExecutionResult = tuple[up.UpgradeResult, str, int | None, dict[str, Any] | None]


def _check_error(host_id: str, exc: Exception) -> up.UpdateStatus:
    logging.getLogger(LOGGER).warning("shield_update_check_failed host=%s type=%s", host_id, type(exc).__name__)
    kind = ("timeout" if isinstance(exc, TimeoutError) else "permission" if isinstance(exc, PermissionError)
            else up.status_error_kind(str(exc)))
    connection = (isinstance(exc, (ConnectionError, SshError, HostUnreachable))
                  or any(cls.__module__.split(".")[0] == "asyncssh" for cls in type(exc).__mro__))
    message = up.STATUS_ERRORS[kind] if kind else CHECK_CONNECTION_MESSAGE if connection else CHECK_FAILED_MESSAGE
    if isinstance(exc, SshTimeout):
        message = str(exc)
    return up.UpdateStatus(manager=None, error=message, error_kind=kind)


def _cron_values(field: str, low: int, high: int) -> set[int] | None:
    """Werte eines Cron-Felds (Minute, Stunde): `*`, Zahlen, Bereiche, Listen, Schritte (`*/6`, `10-20/5`), sonst None."""
    values: set[int] = set()
    for part in field.split(","):
        base, slash, step_text = part.partition("/")
        step = 1
        if slash:
            if not (step_text.isascii() and step_text.isdigit()) or int(step_text) < 1:
                return None
            step = int(step_text)
        if base == "*":
            first, last = low, high
        elif "-" in base:
            a, _, b = base.partition("-")
            if not (a.isascii() and a.isdigit() and b.isascii() and b.isdigit()):
                return None
            first, last = int(a), int(b)
        elif base.isascii() and base.isdigit():
            first = int(base)
            last = high if slash else first
        else:
            return None
        if not low <= first <= last <= high:
            return None
        values.update(range(first, last + 1, step))
    return values


def last_due(cron: str, now: float, zone: tzinfo) -> float | None:
    """Der zuletzt fällige Zeitpunkt (Unix-Zeit, nicht nach `now`) eines mindestens täglichen Zeitplans in der Zeitplan-Zone.

    Nur Minute und Stunde zählen (Tag, Monat und Wochentag `*`); anderes oder Ungültiges: None."""
    fields = cron.split()
    if len(fields) != 5 or fields[2:] != ["*", "*", "*"]:
        return None
    minutes, hours = _cron_values(fields[0], 0, 59), _cron_values(fields[1], 0, 23)
    if not minutes or not hours:
        return None
    today = datetime.fromtimestamp(now, zone)
    for back in range(3):
        day = today - timedelta(days=back)
        due = [t for h in hours for m in minutes
               if (t := datetime(day.year, day.month, day.day, h, m, tzinfo=zone).timestamp()) <= now]
        if due:
            return max(due)
    return None


def check_overdue(state: dict[str, Any] | None, due: float | None) -> bool:
    """Liegt der letzte Prüfversuch (auch ein fehlgeschlagener) vor dem zuletzt fälligen Zeitpunkt (`last_due`)?

    Ohne gespeicherten Stand oder Zeitpunkt: nein, „noch nie geprüft“ ist etwas anderes."""
    if not state or due is None:
        return False
    stamps = [t for t in (state.get("attempted_at"), state.get("checked_at")) if isinstance(t, int | float)]
    return bool(stamps) and max(stamps) < due


def overdue_applies(settings: dict[str, Any]) -> bool:
    """Gilt `check_overdue` überhaupt: Tagesprüfung an und mindestens täglich?

    Bei wöchentlichem Zeitplan oder ausgeschalteter Prüfung ist ein alter Stand gewollt: kein Hinweis, kein Nachholen."""
    if not settings.get("updates_check_enabled", True):
        return False
    fields = str(settings.get("updates_check_cron") or DEFAULT_UPDATE_CRONS["check"]).split()
    return len(fields) == 5 and fields[2:] == ["*", "*", "*"]


def _zone(name: object) -> ZoneInfo | None:
    if not isinstance(name, str) or not name.strip():
        return None
    try:
        return ZoneInfo(name.strip())
    except Exception:  # noqa: BLE001 - unbekannter Name: nächste Quelle
        return None


async def schedule_zone(ctx: ExtensionContext) -> tzinfo:
    """Zone der Zeitpläne: `system.timezone`, sonst wie im Kern `NODVARD_DECK_TIMEZONE`, `TZ`, `Europe/Berlin`."""
    try:
        stored = await ctx.settings.core("system.timezone")
    except Exception:  # noqa: BLE001 - ältere Kerne kennen den Zugriff nicht
        stored = None
    if isinstance(stored, dict):
        stored = stored.get("value")  # der Kern speichert jede Einstellung als {"value": ...}
    env = os.environ
    for name in (stored, env.get("NODVARD_DECK_TIMEZONE"), env.get("TZ"), DEFAULT_ZONE):
        zone = _zone(name)
        if zone is not None:
            return zone
    return UTC


def _reboot_skip_names(settings: dict[str, Any]) -> set[str]:
    return {s.strip().lower() for s in settings.get("auto_reboot_skip_hosts") or [] if isinstance(s, str) and s.strip()}


def auto_update_hosts(hosts: list[Host], settings: dict[str, Any]) -> list[Host]:
    """Die Server, die die automatischen Updates bearbeiten: mit Markierung nur die markierten."""
    tag = (settings.get("auto_updates_host_tag") or "").strip()
    return [h for h in hosts if tag in (h.tags or [])] if tag else list(hosts)


def no_auto_reboot(host: Any, settings: dict[str, Any]) -> bool:
    """Steht der Server in „Diese Server nie automatisch neu starten“ (Name, Anzeigename oder Kennung)?

    Updates bekommt er trotzdem, nur der Neustart fällt weg."""
    names = _reboot_skip_names(settings)
    return bool(names & {host.id.lower(), host.name.lower(), (host.display_name or "").lower()})


def _sum_reasons(counts: Iterable[dict[str, int]]) -> dict[str, int]:
    total = {"phased": 0, "kept_back": 0, "held": 0, "unknown": 0}
    for c in counts:
        for key in total:
            total[key] += c.get(key, 0)
    return total


_RUN_SUMMARIES = {
    "running": "Update läuft.",
    "ok": "Update abgeschlossen.",
    "error": "Update fehlgeschlagen.",
}
_CHECK_UPDATE_OUTCOME = "Der Ausgang ist unklar. Prüfe den Update-Stand auf dem Server."
_HIDDEN_ERROR_SUMMARIES = {
    "no_reply": f"{_NO_UPDATE_REPLY} {_CHECK_UPDATE_OUTCOME}",
    "lost": f"Der Update-Lauf wurde auf dem Server abgebrochen. {_CHECK_UPDATE_OUTCOME}",
    "missing": f"{MISSING_RUN_MESSAGE} {_CHECK_UPDATE_OUTCOME}",
    "restart": "Update-Lauf nach einem Neustart von Nodvard Deck abgebrochen. Prüfe den Update-Stand auf dem Server.",
}


def run_out(r: UpdateRunRecord, *, show_output: bool) -> dict[str, Any]:
    from .defender import _ts

    summary = r.summary
    if not show_output and summary is not None:
        default = _RUN_SUMMARIES.get(r.status, "Update-Status unbekannt.")
        summary = _HIDDEN_ERROR_SUMMARIES.get(r.error_kind, default) if r.status == "error" else default
    return {
        "id": r.id, "host_id": r.host_id, "host_name": r.host_name, "mode": r.mode, "mode_label": up.MODE_LABEL.get(r.mode, r.mode),
        "trigger": r.trigger, "status": r.status, "upgraded": r.upgraded, "summary": summary,
        "output_tail": r.output_tail if show_output else None, "output_hidden": not show_output,
        "started_at": _ts(r.started_at), "finished_at": _ts(r.finished_at),
    }


async def save_baseline(ctx: ExtensionContext, host_id: str, kind: str, data: dict[str, Any]) -> None:
    from .defender import _now

    async with ctx.db.session() as session:
        row = await session.get(BaselineRecord, f"{host_id}:{kind}")
        if row is None:
            session.add(BaselineRecord(id=f"{host_id}:{kind}", host_id=host_id, kind=kind, data=data, updated_at=_now()))
        else:
            row.data = data
            row.updated_at = _now()


async def drop_baseline(ctx: ExtensionContext, host_id: str, kind: str) -> None:
    async with ctx.db.session() as session:
        row = await session.get(BaselineRecord, f"{host_id}:{kind}")
        if row is not None:
            await session.delete(row)


async def load_baselines(ctx: ExtensionContext, kind: str) -> dict[str, dict[str, Any]]:
    async with ctx.db.session() as session:
        rows = (await session.execute(select(BaselineRecord).where(BaselineRecord.kind == kind))).scalars()
        return {r.host_id: dict(r.data or {}) for r in rows}


def _active_reboot_marker(
    pending: dict[str, Any] | None, state: dict[str, Any], now: float,
) -> dict[str, Any] | None:
    # Ein alter Merker enthält nur den Beginn des Versuchs, keine Bestätigung.
    marker = pending if pending is not None else {"since": state.get("reboot_pending_since")}
    since = marker.get("since")
    return marker if isinstance(since, (int, float)) and now - since < REBOOT_PENDING_MAX_S else None


async def _load_update_state(ctx: ExtensionContext, host_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    async with ctx.db.session() as session:
        rows = (await session.execute(select(BaselineRecord).where(
            BaselineRecord.id.in_((f"{host_id}:updates", f"{host_id}:{REBOOT_PENDING}")),
        ))).scalars()
        states = {row.kind: dict(row.data or {}) for row in rows}
    return states.get("updates", {}), states.get(REBOOT_PENDING)


async def load_update_states(ctx: ExtensionContext) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
    from .defender import _now

    states, pending = {}, {}
    async with ctx.db.session() as session:
        rows = (await session.execute(select(BaselineRecord).where(
            BaselineRecord.kind.in_(("updates", REBOOT_PENDING)),
        ))).scalars()
        for row in rows:
            target = states if row.kind == "updates" else pending
            target[row.host_id] = dict(row.data or {})
    now = _now().timestamp()
    reboot_times = {}
    for host_id in states.keys() | pending.keys():
        state = states.get(host_id, {})
        marker = _active_reboot_marker(pending.get(host_id), state, now)
        if marker is not None:
            reboot_times[host_id] = marker["since"]
        state.pop("reboot_pending_since", None)
        if state and marker is not None:
            state["reboot_pending_since"] = marker["since"]
    return states, reboot_times


async def last_run(ctx: ExtensionContext, host_id: str) -> tuple[str, str] | None:
    """Kennung und Zustand des jüngsten Laufs auf dem Server ohne Neustarts; ohne Lauf `None`."""
    async with ctx.db.session() as session:
        row = (await session.execute(
            select(UpdateRunRecord.id, UpdateRunRecord.status)
            .where(UpdateRunRecord.host_id == host_id, UpdateRunRecord.mode != "reboot")
            .order_by(UpdateRunRecord.started_at.desc())
            .limit(1)
        )).first()
    return (row.id, row.status) if row else None


async def last_run_status(ctx: ExtensionContext, host_id: str) -> str | None:
    """Zustand des jüngsten Laufs auf dem Server ohne Neustarts (`running`, `ok`, `error`); ohne Lauf `None`."""
    run = await last_run(ctx, host_id)
    return run[1] if run else None


async def last_run_ok(ctx: ExtensionContext, host_id: str) -> bool:
    """Ob der jüngste Lauf sauber fertig wurde; ohne Lauf `True`, ein noch laufender zählt nicht als sauber."""
    return await last_run_status(ctx, host_id) in (None, "ok")


async def load_baseline(ctx: ExtensionContext, host_id: str, kind: str) -> dict[str, Any] | None:
    async with ctx.db.session() as session:
        row = await session.get(BaselineRecord, f"{host_id}:{kind}")
        return dict(row.data or {}) if row else None


def reboot_as_root(command: str) -> str:
    """Der Neustart als root: über das Hilfsskript (`reboot`, ab Version 4), wenn es der feste `REBOOT_COMMAND` ist."""
    if command != up.REBOOT_COMMAND:
        return as_root(command)
    return via_helper(["reboot"], command, version=HELPER_UPDATE_VERSION)


def _plan_matches(plan: list[str], command: str) -> bool:
    try:
        manager, mode, dist, *packages = plan
        return dist in ("dist", "plain") and up.upgrade_command(manager, mode, packages, dist_upgrade=dist == "dist") == command
    except ValueError:
        return False


def launch_as_root(run_id: str, command: str, plan: list[str] | None) -> str:
    """Start eines Einspiel-Laufs als root (`detached.launch_command`). Über das Hilfsskript (`upgrade-start`, ab
    Version 4) nur, wenn `plan` (`updates.upgrade_args`) genau `command` beschreibt: Freigegeben wurde der Befehl, das
    Skript baut ihn aus dem Plan selbst nach."""
    launch = dt.launch_command(run_id, command)  # ValueError bei ungültiger Lauf-ID
    if plan is None or not _plan_matches(plan, command):
        return as_root(launch)
    return via_helper(["upgrade-start", run_id, *plan], launch, version=HELPER_UPDATE_VERSION)


def poll_as_root(run_id: str) -> str:
    """Abfrage eines Laufs als root (`detached.poll_command`), über das Hilfsskript (`upgrade-poll`, ab Version 4).

    Das Skript liest dieselben Dateien, egal auf welchem Weg der Lauf gestartet wurde."""
    return via_helper(["upgrade-poll", run_id], dt.poll_command(run_id), version=HELPER_UPDATE_VERSION)


def _action_result(result: up.UpgradeResult, output: str, exit_code: int | None) -> ActionResult:
    return ActionResult(
        success=result.ok, exit_code=exit_code, output=output[-20000:] or result.summary,
        error=None if result.ok else result.summary,
        detail={"outcome_pending": True} if result.timed_out else {},
    )


@contextmanager
def _finish_step(run_id: str, step: str, *, confirmed: bool) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        if not confirmed:
            raise
        logging.getLogger(LOGGER).error(
            "shield_update_finish_step_failed run_id=%s step=%s error=%s", run_id, step, error_message(exc),
        )


class UpdateCenter:
    def __init__(self, ctx: ExtensionContext, defender: Defender) -> None:
        from .defender import _now

        self._ctx = ctx
        self._defender = defender
        self._started_at = _now()
        self._checking: set[str] = set()
        self._check_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._plan_checks: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._busy: dict[str, str] = {}  # host_id -> mode, solange ein Einspiel-Lauf läuft
        self._reboot_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._status_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.proposing_upgrades: set[str] = set()
        self._resuming: dict[str, dict[str, str]] = {}  # host_id -> run_id -> mode
        self._rechecks: set[asyncio.Task[None]] = set()  # aufgeschobene Paketprüfungen
        self._rechecks_stopped = False
        self._late: set[asyncio.Task[None]] = set()  # Nachfragen nach Ablauf der Wartezeit
        # Läufe, deren Zeile nach der Wartezeit vorläufig auf Fehler steht, solange noch nachgefragt wird.
        self._provisional: set[str] = set()
        # Einspiel-Läufe für einen anderen Ablauf (`execute_run`); sie laufen weiter, wenn dessen Aufrufer abbricht.
        self._running: set[asyncio.Task[_ExecutionResult]] = set()
        self._catch_up: asyncio.Task[None] | None = None
        # Läuft gerade die Tagesprüfung? Sie nimmt sich alle Server vor, auch die, die noch auf ihre
        # Reihe warten (`MAX_PARALLEL`) und deshalb nicht in `_checking` stehen.
        self._daily_running = 0

    async def abort_interrupted_runs(self) -> int:
        """Beim Start: Einspiel-Läufe, die beim letzten Beenden noch liefen, als abgebrochen markieren.

        Entkoppelte Läufe (`remote_id`) bleiben stehen, die nimmt `resume_interrupted` wieder auf."""
        from .defender import ABORTED_BY_RESTART, _now

        async with self._ctx.db.session() as session:
            result = await session.execute(
                update(UpdateRunRecord)
                .where(UpdateRunRecord.status == "running", UpdateRunRecord.remote_id.is_(None),
                       UpdateRunRecord.started_at < self._started_at)
                .values(status="error", error_kind="restart", summary=ABORTED_BY_RESTART, finished_at=_now())
            )
            return result.rowcount or 0

    async def resume_interrupted(self) -> int:
        """Beim Start offene Läufe fortsetzen und gespeicherte Ergebnisse ihren Aktionen zuordnen."""
        from .defender import _now

        started = _now()
        for attempt in range(ACTION_RESULT_TRIES):
            try:
                rows, late, completed = await self._interrupted_runs(started)
                break
            except Exception as exc:
                logging.getLogger(LOGGER).error("shield_update_resume_load_failed error=%s", error_message(exc))
                if attempt + 1 == ACTION_RESULT_TRIES:
                    raise
                await asyncio.sleep(ACTION_SAVE_RETRY_DELAY_S)
        # Die Abfragen teilen sich die Belegung, damit kein neuer Lauf dazwischen starten kann.
        claimed = [row for row in rows if self._claim_resumed(row[1], row[0], row[3])]
        late_claimed = [row for row in late if self._claim_resumed(row[1], row[0], row[2])]
        self._provisional.update(row[0] for row in late_claimed)
        for run_id, action_id, saved_result in completed:
            try:
                await self._retry_restore_action(run_id, action_id, ActionResult.model_validate(saved_result))
            except Exception as exc:
                logging.getLogger(LOGGER).error(
                    "shield_update_action_resume_failed run_id=%s error=%s", run_id, error_message(exc),
                )
        await asyncio.sleep(RESUME_DELAY_S)
        await asyncio.gather(
            *(self._resume(*row) for row in claimed),
            *(self._resume_late(*row) for row in late_claimed),
        )
        return len(rows) + len(late) + len(completed)

    async def _interrupted_runs(self, started: datetime) -> tuple[list[tuple], list[tuple], list[tuple]]:
        interrupted = select(UpdateRunRecord).where(
            UpdateRunRecord.started_at <= started, UpdateRunRecord.remote_id.is_not(None),
        )
        async with self._ctx.db.session() as session:
            rows = [
                (r.id, r.host_id, r.host_name, r.mode, r.trigger, r.started_at, r.remote_id, r.summary, r.action_id)
                for r in (await session.execute(
                    interrupted.where(UpdateRunRecord.status == "running")
                )).scalars()
            ]
            late = [
                (r.id, r.host_id, r.mode, r.trigger, r.remote_id, r.late_until, r.action_id)
                for r in (await session.execute(
                    interrupted.where(
                        UpdateRunRecord.status == "error", UpdateRunRecord.late_until.is_not(None),
                    ).order_by(UpdateRunRecord.late_until.desc())
                )).scalars()
            ]
            completed = (await session.execute(
                select(UpdateRunRecord.id, UpdateRunRecord.action_id, UpdateRunRecord.action_result).where(
                    UpdateRunRecord.action_id.is_not(None), UpdateRunRecord.action_result.is_not(None),
                    UpdateRunRecord.status.in_(("ok", "error")), UpdateRunRecord.late_until.is_(None),
                )
            )).all()
        return rows, late, completed

    def _claim_resumed(self, host_id: str, run_id: str, mode: str) -> bool:
        runs = self._resuming.get(host_id)
        if runs is None:
            if not self.hold(host_id, mode):
                return False
            runs = self._resuming[host_id] = {}
        if run_id in runs:
            return False
        runs[run_id] = mode
        return True

    def _release_run(self, host_id: str, run_id: str) -> None:
        runs = self._resuming.get(host_id)
        if runs is not None:
            del runs[run_id]
            if runs:
                self._busy[host_id] = next(iter(runs.values()))
                return
            del self._resuming[host_id]
        self._busy.pop(host_id, None)

    async def _restore_action(self, run_id: str, action_id: str, result: ActionResult) -> bool:
        """Versucht die Korrektur und gibt False zurück, solange die Aktion noch läuft."""
        if not await self._ctx.actions.finish_interrupted(action_id, result):
            action = await self._ctx.actions.result(action_id)
            if action is not None and action.status == "executing":
                return False
            if action is None or action.status not in ("succeeded", "failed"):
                return True
            # Auch ein bestätigter fehlender Lauf kann bereits zugeordnet worden sein.
            if action.result.get("exit_code") is None and action.result != result.model_dump(mode="json"):
                return True
        async with self._ctx.db.session() as session:
            await session.execute(
                update(UpdateRunRecord).where(UpdateRunRecord.id == run_id).values(action_result=None)
            )
        return True

    async def restore_action_after_execution(self, event: Event) -> None:
        """Übernimmt ein belegtes Update-Ergebnis, sobald das Gate den Ausgang offenlässt."""
        payload = event.payload
        action_id = payload.get("action_id")
        if (
            payload.get("action_type") != ACTION_UPGRADE
            or payload.get("outcome") != "failure"
            or not isinstance(action_id, str)
        ):
            return
        try:
            action = await self._ctx.actions.result(action_id)
            if action is None or (action.result.get("detail") or {}).get("outcome_pending") is not True:
                return
            async with self._ctx.db.session() as session:
                saved = (await session.execute(
                    select(UpdateRunRecord.id, UpdateRunRecord.action_result)
                    .where(UpdateRunRecord.action_id == action_id, UpdateRunRecord.action_result.is_not(None))
                    .order_by(UpdateRunRecord.started_at.desc())
                    .limit(1)
                )).first()
            if saved is not None:
                await self._retry_restore_action(
                    saved.id, action_id, ActionResult.model_validate(saved.action_result),
                    retry_delay_s=ACTION_SAVE_RETRY_DELAY_S,
                )
        except Exception as exc:  # noqa: BLE001 - Datenbankfehler können Serverausgaben enthalten
            logging.getLogger(LOGGER).error(
                "shield_update_action_restore_failed action_id=%s error=%s", action_id, error_message(exc),
            )

    async def _retry_restore_action(self, run_id: str, action_id: str, result: ActionResult, *,
                                    retry_delay_s: float | None = None) -> None:
        """Die Aktionskorrektur bei vorübergehenden Fehlern erneut versuchen."""
        for attempt in range(ACTION_RESULT_TRIES):
            try:
                if await self._restore_action(run_id, action_id, result):
                    break
            except Exception as exc:
                logging.getLogger(LOGGER).error(
                    "shield_update_action_finish_failed run_id=%s error=%s", run_id, error_message(exc),
                )
            if attempt + 1 < ACTION_RESULT_TRIES:
                await asyncio.sleep(LATE_POLL_INTERVAL_S if retry_delay_s is None else retry_delay_s)

    async def _save_action_result(self, run_id: str, result: up.UpgradeResult, output: str,
                                  action_result: ActionResult) -> bool:
        """Sichert das bestätigte Ergebnis auch bei einer vorübergehenden SQLite-Sperre."""
        for attempt in range(ACTION_RESULT_TRIES):
            try:
                return await self._close_run(run_id, result, output, action_result=action_result)
            except OperationalError as exc:
                if "locked" not in str(exc.orig).lower() or attempt + 1 == ACTION_RESULT_TRIES:
                    raise
                logging.getLogger(LOGGER).error(
                    "shield_update_action_save_failed run_id=%s error=%s", run_id, error_message(exc),
                )
                await asyncio.sleep(ACTION_SAVE_RETRY_DELAY_S)

    async def _resume_late(self, run_id: str, host_id: str, mode: str, trigger: str, remote_id: str,
                           late_until: datetime, action_id: str | None) -> None:
        """Nachfragen bis zur Frist oder bei ungeklärter Aktion einmal nach Fristablauf."""
        from .defender import _now

        follow_s = (late_until - _now()).total_seconds()
        final_probe = follow_s <= 0
        following = False
        try:
            if final_probe:
                action = await self._ctx.actions.result(action_id) if action_id else None
                if (
                    action is None or action.status not in ("executing", "failed")
                    or action.result.get("exit_code") is not None
                ):
                    await self._save_late(run_id, lambda: self._end_late(run_id))
                    return
            host = await self._ctx.hosts.get(host_id)
            if host is None:
                await self._save_late(run_id, lambda: self._end_late(run_id))
                return
            following = True
            await self._follow_late(
                host, run_id, mode, trigger, follow_s=follow_s, remote_id=remote_id, final_probe=final_probe,
            )
        except Exception as exc:
            logging.getLogger(LOGGER).error(
                "shield_update_late_resume_failed run_id=%s error=%s", run_id, error_message(exc),
            )
        finally:
            if not following:
                self._release_run(host_id, run_id)
                self._provisional.discard(run_id)

    async def _resume(self, run_id: str, host_id: str, host_name: str, mode: str, trigger: str, started_at: Any, remote_id: str,
                      summary: str | None = None, action_id: str | None = None) -> None:
        from .defender import ABORTED_BY_RESTART, _describe, _now

        held = True
        try:
            host = await self._ctx.hosts.get(host_id)
            if host is None:
                result = up.UpgradeResult(ok=False, summary=ABORTED_BY_RESTART, error_kind="restart")
                if await self._close_run(run_id, result, ""):
                    await self._ctx.ws.broadcast("defender", {"update_run": run_id, "status": "error"})
                return
            await self._ctx.ws.broadcast("defender", {"update_run": run_id, "status": "running"})
            output = ""
            exit_code = None
            try:
                started = started_at if started_at.tzinfo else started_at.replace(tzinfo=UTC)
                elapsed = max(0.0, (_now() - started).total_seconds())
                left = UPGRADE_TIMEOUT - elapsed
                # Der Start kann beim Neustart noch unterwegs sein, bevor der Prozess seine PID-Datei schreibt.
                unknown_grace = max(0.0, LAUNCH_TIMEOUT_S + UNKNOWN_GRACE_S - elapsed)
                # Ohne Startantwort nach kurzer Schonfrist im Hintergrund weiter nachfragen.
                start_failed = summary if summary and summary.startswith(START_FAILED_PREFIX) else None
                result, output, exit_code = await self._wait_detached(
                    host, remote_id, deadline=time.monotonic() + max(left, RESUME_MIN_WAIT_S),
                    unknown_grace_s=unknown_grace, unknown_summary=start_failed or MISSING_RUN_MESSAGE,
                    reach_grace_s=REACH_GRACE_S if start_failed else None, confirm_unknown=True,
                )
            except Exception as exc:  # noqa: BLE001 - Fehler landet sichtbar am Lauf
                result = up.UpgradeResult(ok=False, summary=_describe(exc))
            if not result.timed_out:
                self._release_run(host_id, run_id)
            held = False  # Bei Zeitablauf übernimmt `_settle` die Belegung.
            action_result = None
            if action_id and (exit_code is not None or result.aborted):
                action_result = _action_result(result, output, exit_code)
            saved, _ = await self._settle(host, run_id, mode, trigger, result, output,
                                          action_result=action_result, restore_action_id=action_id)
            if not saved:
                return
            name = host.display_name or host.name or host_name
            # Der Auslöser hat die Antwort nie bekommen, darum geht das Ergebnis als Push raus.
            status = "fertig" if result.ok else "fehlgeschlagen"
            if result.timed_out:
                status = "Ausgang unbekannt"
            await self._ctx.notify.send(Notification(
                title=f"{up.MODE_LABEL.get(mode, mode)} auf {name}: {status}",
                body=f"{result.public}\nDas Dashboard wurde währenddessen neu gestartet.",
                severity=Severity.INFO if result.ok else Severity.WARNING,
                payload={"notification_type": "shield.update_result", "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope([host.id])},
            ))
        except Exception as exc:  # noqa: BLE001 - Fehler beim Speichern können Serverausgaben enthalten
            logging.getLogger(LOGGER).error(
                "shield_update_resume_failed run_id=%s error=%s", run_id, error_message(exc),
            )
        finally:
            if held:
                self._release_run(host_id, run_id)

    async def _settle(self, host: Host, run_id: str, mode: str, trigger: str, result: up.UpgradeResult, output: str, *,
                      action_result: ActionResult | None = None, restore_action_id: str | None = None,
                      reboot_audited: bool = False) -> tuple[bool, dict[str, Any] | None]:
        """Schließt den Lauf ab und fragt nach einem Zeitablauf im Hintergrund weiter nach."""
        if not result.timed_out:
            return await self._finish(host, run_id, mode, trigger, result, output,
                                      action_result=action_result, restore_action_id=restore_action_id,
                                      reboot_audited=reboot_audited)
        self._provisional.add(run_id)
        following = False
        try:
            try:
                saved, _ = await self._finish(host, run_id, mode, trigger, result, output)
                if not saved:
                    return False, None
            except Exception as exc:
                logging.getLogger(LOGGER).error(
                    "shield_update_settle_failed run_id=%s error=%s", run_id, error_message(exc),
                )
            task = asyncio.ensure_future(self._follow_late(host, run_id, mode, trigger))
            self._late.add(task)
            task.add_done_callback(self._late.discard)
            following = True
            return True, None
        finally:
            if not following:
                self._release_run(host.id, run_id)
                self._provisional.discard(run_id)

    async def _follow_late(self, host: Host, run_id: str, mode: str, trigger: str, *,
                           follow_s: float | None = None, remote_id: str | None = None,
                           final_probe: bool = False) -> None:
        """Fragt nach Ablauf der Wartezeit weiter nach und meldet das gespeicherte Ergebnis."""
        held = True
        try:
            try:
                result, output, exit_code = await self._wait_detached(
                    host, run_id if remote_id is None else remote_id,
                    deadline=time.monotonic() + (LATE_FOLLOW_S if follow_s is None else follow_s),
                    interval_s=LATE_POLL_INTERVAL_S, unknown_grace_s=0,
                    unknown_summary=MISSING_RUN_MESSAGE,
                    retry_permission=True, confirm_unknown=True, final_probe=final_probe,
                )
            except Exception as exc:
                logging.getLogger(LOGGER).error(
                    "shield_update_follow_failed run_id=%s error=%s", run_id, error_message(exc),
                )
                await self._save_late(run_id, lambda: self._end_late(run_id, keep_for_restart=not final_probe))
                return
            if result.timed_out:
                await self._save_late(run_id, lambda: self._end_late(run_id, keep_for_restart=not final_probe))
                return
            action_id, action_result = None, None

            async def close() -> bool:
                nonlocal action_id, action_result
                async with self._ctx.db.session() as session:
                    row = await session.get(UpdateRunRecord, run_id)
                    action_id = row.action_id if row is not None else None
                action_result = _action_result(result, output, exit_code) if action_id else None
                return await self._close_run(run_id, result, output, following=True, action_result=action_result)

            saved = await self._save_late(run_id, close)
            self._release_run(host.id, run_id)
            held = False
            if not saved:
                return
            if action_id:
                await self._retry_restore_action(run_id, action_id, action_result)
            await self._report_finished(host, run_id, mode, trigger, result, confirmed=action_result is not None)
            name = host.display_name or host.name
            await self._ctx.notify.send(Notification(
                title=f"{up.MODE_LABEL.get(mode, mode)} auf {name}: " + ("fertig" if result.ok else "fehlgeschlagen"),
                body=f"{result.public}\nDer Lauf hat länger gedauert, als das Dashboard gewartet hat.",
                severity=Severity.INFO if result.ok else Severity.WARNING,
                payload={"notification_type": "shield.update_result", "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope([host.id])},
            ))
        except Exception as exc:
            logging.getLogger(LOGGER).error(
                "shield_update_follow_failed run_id=%s error=%s", run_id, error_message(exc),
            )
        finally:
            self._provisional.discard(run_id)
            if held:
                self._release_run(host.id, run_id)

    async def _save_late(self, run_id: str, save: Callable[[], Awaitable[bool]]) -> bool:
        """Speichert den Nachlauf mit begrenzten Wiederholungen."""
        for attempt in range(ACTION_RESULT_TRIES):
            try:
                return await save()
            except Exception as exc:
                logging.getLogger(LOGGER).error(
                    "shield_update_late_save_failed run_id=%s error=%s", run_id, error_message(exc),
                )
                if attempt + 1 == ACTION_RESULT_TRIES:
                    raise
                await asyncio.sleep(ACTION_SAVE_RETRY_DELAY_S)

    async def _end_late(self, run_id: str, *, keep_for_restart: bool = False) -> bool:
        from .defender import _now

        statement = update(UpdateRunRecord).where(UpdateRunRecord.id == run_id, self._open_run(following=True))
        if keep_for_restart:
            statement = statement.where(
                or_(UpdateRunRecord.action_id.is_(None), UpdateRunRecord.action_result.is_not(None)),
            )
        async with self._ctx.db.session() as session:
            saved = await session.execute(statement.values(
                late_until=None, finished_at=_now(), status="error", error_kind="no_reply",
                summary=func.coalesce(UpdateRunRecord.summary, _NO_UPDATE_REPLY),
            ))
        return bool(saved.rowcount)

    # --- Prüfen ----------------------------------------------------------------

    async def check_host(self, host: Host, *, refresh: bool = True, retry_lock: bool = False,
                         wait_for_lock: bool = False) -> dict[str, Any]:
        from .defender import _now

        # Auch die Docker-Abfrage gehört zu einem Paketstand und muss vor der nächsten Prüfung fertig sein.
        lock = self._check_locks.setdefault(host.id, asyncio.Lock())
        for _ in range(2 if retry_lock else 1):
            try:
                async with asyncio.timeout(None if wait_for_lock else CHECK_TIMEOUT):
                    await lock.acquire()
                break
            except TimeoutError:
                continue
        else:
            status = up.UpdateStatus(
                manager=None, error=CHECK_BUSY_MESSAGE, error_kind="timeout",
            )
            # Der laufenden Prüfung den gespeicherten Stand überlassen.
            return {**status.as_dict(), "checked_at": None, "attempted_at": _now().timestamp()}
        started = _now()
        started_while_busy = self.busy(host.id)
        self._checking.add(host.id)
        try:
            docker_data = {}
            try:
                async with asyncio.timeout(CHECK_TIMEOUT) as limit:
                    with self._ctx.exec.read_access(host, dedicated_connection=True, deadline=limit.when()):
                        res = await self._ctx.exec.run(
                            host, up.status_command(refresh=refresh), timeout_s=CHECK_TIMEOUT, terminal_controls=True,
                        )
                        status = up.parse_status(res.stdout or "", stderr=res.stderr or "", exit_code=res.exit_code)
                        if status.error_kind == "detection":
                            name = host.display_name or host.name or host.id
                            step = up.detection_step(res.stdout or "")
                            status.error = f"Server {name}, Schritt {step}: {status.error}"
                        if not status.error:
                            docker = up.docker_packages(status.as_dict().get("packages") or [])
                            if docker["all"]:
                                docker_data = {"docker_packages": docker, "deck_host": await self._is_dashboard_host(host)}
            except Exception as exc:  # noqa: BLE001 - Fehler landet sichtbar am Server
                status = _check_error(host.id, exc)
            now = _now().timestamp()
            failed = bool(status.error and not status.unsupported)
            data = {**status.as_dict(), **docker_data, "checked_at": None if failed else now, "attempted_at": now}
            async with self._status_locks[host.id]:
                old, pending = await _load_update_state(self._ctx, host.id)
                if failed and old.get("manager"):
                    data = {**old, "error": status.error, "error_kind": status.error_kind, "unsupported": False,
                            "attempted_at": now}
                data.pop("reboot_pending_since", None)
                marker = await self._preserve_reboot_marker(host.id, old, pending, now)
                await save_baseline(self._ctx, host.id, "updates", data)
                if marker is not None:
                    confirmed_at = marker.get("confirmed_at")
                    # Der Boot muss nach der Antwort auf den Neustartbefehl liegen.
                    if (confirmed_at is not None and not status.error and status.uptime_s is not None
                            and 0 <= status.uptime_s < started.timestamp() - confirmed_at):
                        await drop_baseline(self._ctx, host.id, REBOOT_PENDING)
                    else:
                        data = {**data, "reboot_pending_since": marker["since"]}
            if not started_while_busy and data.get("manager") and not data.get("error") and data.get("reboot_required") is False:
                await self._clear_reboot_approval(host.id, started)
            return data
        finally:
            self._checking.discard(host.id)
            lock.release()

    async def _clear_reboot_approval(self, host_id: str, checked_since: datetime) -> None:
        if self.busy(host_id):
            return
        # Der abgefragte Paketstand muss nach Ende aller überlappenden Läufe entstanden sein.
        overlapping_run = select(UpdateRunRecord.id).where(
            UpdateRunRecord.host_id == host_id,
            or_(UpdateRunRecord.status == "running", UpdateRunRecord.finished_at >= checked_since,
                UpdateRunRecord.late_until.is_not(None)),
        ).exists()
        async with self._ctx.db.session() as db:
            await db.execute(delete(BaselineRecord).where(
                BaselineRecord.id == f"{host_id}:{REBOOT_APPROVAL}",
                BaselineRecord.updated_at < checked_since,
                ~overlapping_run,
            ))

    async def check(self, hosts: list[Host], *, refresh: bool = True) -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(MAX_PARALLEL)

        async def one(h: Host) -> dict[str, Any]:
            from .defender import _now

            async with sem:
                try:
                    return await self.check_host(h, refresh=refresh)
                except Exception as exc:  # noqa: BLE001 - ein Server darf die Prüfung der anderen nicht abbrechen
                    now = _now().timestamp()
                    return {**_check_error(h.id, exc).as_dict(), "checked_at": None, "attempted_at": now}

        results = await asyncio.gather(*(one(h) for h in hosts if h.id not in self._checking))
        await self._ctx.ws.broadcast("defender", {"updates": len(results)})
        return list(results)

    def schedule_catch_up(self) -> None:
        """Beim Start und nach Einstellungsänderungen: ausgebliebene Tagesprüfungen kurz nach dem Start nachholen.

        Prüft nichts, solange die Tagesprüfung aus ist."""
        if self._catch_up is not None and not self._catch_up.done():
            return

        async def run() -> None:
            await asyncio.sleep(CATCH_UP_DELAY_S)
            from .defender import _now

            now = _now().timestamp()
            due = await self._last_due(await self._ctx.settings.get(), now)
            if due is None or self._daily_running:
                return  # läuft die Tagesprüfung gerade, kommt jeder Server dort dran
            states = await load_baselines(self._ctx, "updates")
            late = [h for h in await self._defender.target_hosts() if check_overdue(states.get(h.id), due) and h.id not in self._checking]
            if late:
                await self.check(late)

        def done(task: asyncio.Task[None]) -> None:
            if not task.cancelled() and task.exception() is not None:
                logging.getLogger(LOGGER).error("shield_update_catch_up_failed", exc_info=task.exception())

        self._catch_up = asyncio.ensure_future(run())
        self._catch_up.add_done_callback(done)

    async def _last_due(self, settings: dict[str, Any], now: float) -> float | None:
        """Wann die Tagesprüfung zuletzt fällig war.

        None, wenn „ausgeblieben“ nichts bedeutet (aus, wöchentlich, unlesbarer Zeitplan)."""
        if not overdue_applies(settings):
            return None
        return last_due(str(settings.get("updates_check_cron") or DEFAULT_UPDATE_CRONS["check"]), now, await schedule_zone(self._ctx))

    def cancel_catch_up(self) -> None:
        """Beim Beenden der Erweiterung: ein noch wartendes Nachholen nicht mehr starten."""
        if self._catch_up is not None and not self._catch_up.done():
            self._catch_up.cancel()

    def start_check(self, hosts: list[Host]) -> int:
        todo = [h for h in hosts if h.id not in self._checking]
        for h in todo:
            self._checking.add(h.id)  # sofort sichtbar "prüft ..."
        if todo:
            async def run() -> None:
                for h in todo:
                    self._checking.discard(h.id)
                await self.check(todo)

            asyncio.ensure_future(run())
        return len(todo)

    def _recheck_after_reboot(self, host: Host) -> None:
        self._recheck_later(host, RECHECK_AFTER_REBOOT_S, refresh=False)

    async def stop_rechecks(self) -> None:
        self._rechecks_stopped = True
        tasks = list(self._rechecks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _recheck_after_update(self, host: Host) -> None:
        if self._rechecks_stopped:
            return

        async def run() -> None:
            try:
                await self.check_host(host, refresh=False, wait_for_lock=True)
                await self._ctx.ws.broadcast("defender", {"updates": 1})
            except Exception as exc:  # noqa: BLE001 - bei Fehlern keine Serverausgaben protokollieren
                logging.getLogger(LOGGER).error(
                    "shield_update_recheck_failed host_id=%s error=%s", host.id, error_message(exc),
                )

        task = asyncio.create_task(run())
        self._rechecks.add(task)
        task.add_done_callback(self._rechecks.discard)

    async def forget_status(self, host: Host, *, recheck: bool) -> None:
        """Den gespeicherten Paketstand verwerfen, etwa nach dem Zurücksetzen auf einen Snapshot, und neu prüfen."""
        from .defender import _now

        async with self._status_locks[host.id]:
            old, pending = await _load_update_state(self._ctx, host.id)
            await self._preserve_reboot_marker(host.id, old, pending, _now().timestamp())
            await drop_baseline(self._ctx, host.id, "updates")
        await self._ctx.ws.broadcast("defender", {"updates": 1})
        if recheck:
            # Die Paketlisten im Gast stehen mit auf dem alten Stand, deshalb neu laden.
            self._recheck_later(host, RECHECK_AFTER_ROLLBACK_S, refresh=True)

    def _recheck_later(self, host: Host, delay_s: float, *, refresh: bool) -> None:
        if self._rechecks_stopped:
            return

        async def run() -> None:
            for _ in range(RECHECK_TRIES):
                await asyncio.sleep(delay_s)
                if host.id in self._checking or host.id in self._busy:
                    continue
                st = await self.check_host(host, refresh=refresh)
                await self._ctx.ws.broadcast("defender", {"updates": 1})
                if not st.get("error") and not st.get("reboot_pending_since"):
                    return  # wieder da und neu gestartet

        task = asyncio.ensure_future(run())
        self._rechecks.add(task)  # Referenz halten, sonst räumt der GC den Task weg
        task.add_done_callback(self._rechecks.discard)

    # --- Übersicht ---------------------------------------------------------------

    async def overview(self, *, show_output: bool) -> dict[str, Any]:
        from .defender import _now

        hosts = await self._defender.target_hosts()
        states, reboot_times = await load_update_states(self._ctx)
        async with self._ctx.db.session() as session:
            runs = [run_out(r, show_output=show_output) for r in (await session.execute(
                select(UpdateRunRecord).order_by(UpdateRunRecord.started_at.desc()).limit(30)
            )).scalars()]
        rows = []
        now = _now().timestamp()
        settings = await self._ctx.settings.get()
        due = await self._last_due(settings, now)
        # Gerade nach dem Zeitpunkt läuft die Tagesprüfung noch: erst nach einer Schonfrist melden,
        # und nie, solange sie läuft.
        hint = due is not None and now - due > OVERDUE_HINT_GRACE_S and not self._daily_running
        for h in hosts:
            st = states.get(h.id) or None
            # Bis zur ersten Paketprüfung bleibt der Paketstand leer.
            if st and st.keys() == {"reboot_pending_since"}:
                st = None
            if st and not show_output:
                st = st.copy()
                if st.get("error"):
                    kind = st.get("error_kind")
                    message = up.STATUS_ERRORS.get(kind) if isinstance(kind, str) else None
                    if st.get("unsupported"):
                        message = up.UNSUPPORTED_MESSAGE
                    elif st["error"] == CHECK_CONNECTION_MESSAGE:
                        message = CHECK_CONNECTION_MESSAGE
                    st["error"] = message or CHECK_FAILED_MESSAGE
                if st.get("refresh_error") and st["refresh_error"] not in (
                    up.REFRESH_PERMISSION_MESSAGE, up.REFRESH_ENTERPRISE_MESSAGE,
                ):
                    st["refresh_error"] = "Nicht alle Paketquellen erreichbar."
            rows.append({
                "host_id": h.id, "host_name": h.display_name or h.name, "host_status": h.status.value,
                "status": st, "checking": h.id in self._checking, "busy": self._busy.get(h.id),
                "reboot_pending_since": reboot_times.get(h.id),
                "full_upgrade": up.full_upgrade_here(settings, st),
                "check_overdue": hint and h.id not in self._checking and check_overdue(st, due),
                "last_run": next((r for r in runs if r["host_id"] == h.id), None),
            })
        checked_rows = [r for r in rows if r["status"] and not r["status"].get("error")]
        checked = [r["status"] for r in checked_rows]
        return {
            "hosts": rows,
            "summary": {
                "hosts": len(rows),
                "checked": len(checked),
                "up_to_date": sum(1 for s in checked if s.get("count") == 0),
                "packages": sum(int(s.get("count") or 0) for s in checked),
                "security": sum(int(s.get("security_count") or 0) for s in checked),
                # Was sich davon mit den Knöpfen einspielen lässt, und was nicht, je Grund.
                "installable": sum(up.runnable(r["status"], "all", full_upgrade=r["full_upgrade"]) for r in checked_rows),
                "installable_security": sum(up.runnable(r["status"], "security") for r in checked_rows),
                "not_installable": _sum_reasons(up.not_installable(r["status"], "all", full_upgrade=r["full_upgrade"])
                                                for r in checked_rows),
                "not_installable_security": _sum_reasons(up.not_installable(r["status"], "security") for r in checked_rows),
                # Server mit gerade ausgelöstem Neustart zählen nicht mehr mit.
                "reboot": sum(1 for s in checked if s.get("reboot_required") and not s.get("reboot_pending_since")),
                "errors": sum(1 for r in rows if r["status"] and r["status"].get("error") and not r["status"].get("unsupported")),
            },
            "runs": runs,
            "config": {
                "check_enabled": settings.get("updates_check_enabled", True),
                "check_cron": settings.get("updates_check_cron") or DEFAULT_UPDATE_CRONS["check"],
                "auto_enabled": settings.get("auto_updates_enabled", False),
                "auto_mode": settings.get("auto_updates_mode") or "security",
                "auto_cron": settings.get("auto_updates_cron") or DEFAULT_UPDATE_CRONS["auto"],
                "auto_reboot": settings.get("auto_reboot", False),
                "auto_reboot_skip": sorted(_reboot_skip_names(settings)),
                "auto_tag": (settings.get("auto_updates_host_tag") or "").strip() or None,
                # „Alle Updates“ von Hand läuft auf Proxmox als dist-upgrade: die Seite
                # sagt das in der Rückfrage, bevor sie freigibt.
                "proxmox_dist_upgrade": bool(settings.get("proxmox_dist_upgrade")),
            },
        }

    # --- Einspielen --------------------------------------------------------------

    async def _check_for_plan(self, host: Host) -> dict[str, Any]:
        task = self._plan_checks.get(host.id)
        if task is None:
            task = asyncio.create_task(self.check_host(host, refresh=True))
            self._plan_checks[host.id] = task

            def clear(finished: asyncio.Task[dict[str, Any]]) -> None:
                self._plan_checks.pop(host.id, None)
                if not finished.cancelled():
                    finished.exception()  # Auch wenn alle Aufrufer schon abgebrochen haben.

            task.add_done_callback(clear)
        return await asyncio.shield(task)

    async def plan(self, host: Host, mode: str) -> tuple[str, list[str]]:
        """Paketmanager und (nur für "security") die Sicherheitspakete aus dem gespeicherten Stand; ohne Stand wird geprüft.

        Beides landet im Payload der Aktion, der Befehl wird daraus gebaut (`defender_api.ActionCommands`)."""
        st = await load_baseline(self._ctx, host.id, "updates")
        # Ein Stand ohne Einteilung (ältere Version) kennt keine zurückgehaltenen Pakete; die dürfen nie in den Sicherheitslauf.
        if not st or st.get("error") or not st.get("manager") or (mode == "security" and "installable_count" not in st):
            st = await self._check_for_plan(host)
        if st.get("error") or not st.get("manager"):
            raise ValueError(st.get("error") or "Update-Stand unbekannt.")
        if mode == "security" and not up.security_known(st):
            raise ValueError(up.SECURITY_UNKNOWN_MESSAGE)
        security = up.security_names(st.get("packages", [])) if mode == "security" else []
        if mode == "security" and not security and st.get("security_count"):
            raise ValueError(up.held_back_message(st, "security"))
        return st["manager"], security

    async def blocked_packages(self, host: Host) -> dict[str, str]:
        """Pakete, die sich nach einer frischen Prüfung nicht gezielt einspielen lassen, mit Grund; ist das nicht
        feststellbar, ValueError mit dem Grund."""
        if host.id in self._busy:
            raise ValueError(BUSY_MESSAGE)
        st = await self.check_host(host, refresh=True)
        if st.get("error") or not st.get("manager"):
            raise ValueError(st.get("error") or "Update-Stand unbekannt.")
        if not up.security_known(st):
            raise ValueError("apt konnte die Probe-Installation nicht durchrechnen, ob ein Paket zurückgehalten ist, "
                             "bleibt deshalb offen.")
        # Der Parser vergibt je Paket höchstens eins der drei Merkmale.
        return {p["name"]: up.REASON_LABEL[flag] for p in st.get("packages", [])
                for flag in ("phased", "kept_back", "held") if p.get(flag)}

    async def command_for(self, host: Host, mode: str) -> str:
        """Der Befehl zum aktuellen Stand (siehe `plan`), immer ohne dist-upgrade.

        Der Weg der Oberfläche läuft über `defender_api.ActionCommands`, dort steht `dist_upgrade` im Plan."""
        if mode == "reboot":
            return up.REBOOT_COMMAND
        manager, packages = await self.plan(host, mode)
        return up.upgrade_command(manager, mode, packages)

    async def execute(self, host: Host, mode: str, *, command: str, trigger: str,
                      plan: list[str] | None = None, action_id: str | None = None,
                      defer_reboot: bool = False) -> tuple[bool, str, str, int | None]:
        """Führt einen Einspiel-Lauf aus, protokolliert ihn und prüft neu: (ok, Zusammenfassung, Ausgabe, Rückgabecode).
        Zusammenfassung und Ausgabe können Zeilen vom Server enthalten und gehören nicht in Meldungen (dafür
        `_execute`, `UpgradeResult.public`). `plan`: derselbe Lauf als `updates.upgrade_args` fürs Hilfsskript."""
        result, output, exit_code, _ = await self._execute(
            host, mode, command=command, trigger=trigger, plan=plan, action_id=action_id, defer_reboot=defer_reboot,
        )
        return result.ok, result.summary, output, exit_code

    async def execute_action(self, host: Host, mode: str, *, command: str,
                             plan: list[str] | None, action_id: str | None, defer_reboot: bool = False) -> ActionResult:
        result, output, exit_code, _ = await self._execute(
            host, mode, command=command, trigger="manual", plan=plan, action_id=action_id, defer_reboot=defer_reboot,
        )
        return _action_result(result, output, exit_code)

    def busy(self, host_id: str) -> bool:
        return host_id in self._busy

    def provisional(self, run_id: str) -> bool:
        """Steht die Zeile dieses Laufs nur vorläufig auf Fehler, weil nach der Wartezeit noch nachgefragt wird?"""
        return run_id in self._provisional

    def hold(self, host_id: str, label: str) -> bool:
        """Belegt den Server für einen Ablauf, der nicht nur aus einem Einspiel-Lauf besteht; False, wenn er belegt ist."""
        if host_id in self._busy:
            return False
        self._busy[host_id] = label
        return True

    def release(self, host_id: str, label: str) -> None:
        if self._busy.get(host_id) == label:
            del self._busy[host_id]

    async def execute_run(self, run_id: str, host: Host, mode: str, *, command: str, held: str,
                          plan: list[str] | None = None) -> tuple[up.UpgradeResult, str, int | None]:
        """Wie `execute` von Hand, aber unter einer vorgegebenen Lauf-Kennung, mit dem ganzen Ergebnis und auf einem
        Server, den der Aufrufer mit `hold(..., held)` belegt hat. Bricht der Aufrufer ab, fragt der Lauf samt
        Belegung weiter nach und schließt seine Zeile selbst ab."""
        task = asyncio.ensure_future(
            self._execute(host, mode, command=command, trigger="manual", plan=plan, run_id=run_id, held=held)
        )
        self._running.add(task)
        task.add_done_callback(self._ran)
        result, output, exit_code, _ = await asyncio.shield(task)
        return result, output, exit_code

    def _ran(self, task: asyncio.Task[_ExecutionResult]) -> None:
        self._running.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logging.getLogger(LOGGER).error("shield_update_run_failed error=%s", error_message(exc))

    async def may_run_dashboard(self, host: Host) -> bool | None:
        """Wie `_is_dashboard_host`; zusätzlich ein sicheres Nein, wenn der Server keine Spur einer Container-Umgebung zeigt."""
        try:
            known = await self._is_dashboard_host(host)
        except TimeoutError:
            known = None
        if known is not None:
            return known
        try:
            with self._ctx.exec.read_access(host):
                probe = container_runtime_probe(instance_file=deck_instance_file(self._ctx))
                res = await self._ctx.exec.run(host, probe, timeout_s=PROBE_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - nicht erreichbar heißt: unbekannt
            return None
        return False if no_container_runtime(res.stdout or "") else None

    async def _execute(self, host: Host, mode: str, *, command: str, trigger: str, plan: list[str] | None = None,
                       run_id: str | None = None, held: str | None = None,
                       action_id: str | None = None, defer_reboot: bool = False) -> _ExecutionResult:
        """Wie `execute`, mit dem ganzen Ergebnis statt der Zusammenfassung.

        Updates laufen entkoppelt (`_run_detached`), nur der kurze Neustart (`shutdown -r +1`) läuft direkt im SSH-Kanal."""
        from .defender import _describe, _new_id, _now

        if self._busy.get(host.id, held) != held:
            return up.UpgradeResult(ok=False, summary=BUSY_MESSAGE), "", None, None
        # Sofort belegen, noch vor dem ersten await: zwei gleichzeitige Aufrufe (Aktion und
        # Zeitplan) dürfen nicht beide durch die Prüfung kommen.
        self._busy[host.id] = mode
        name = host.display_name or host.name
        run_id = run_id or _new_id("upd")
        detached = mode != "reboot"
        output, exit_code = "", None
        late = False
        finishing_reboot = False
        reboot_audited = False
        try:
            try:
                if mode == "reboot" and trigger == "schedule" and not await last_run_ok(self._ctx, host.id):
                    return up.UpgradeResult(ok=False, summary=AUTO_REBOOT_HELD), "", None, None
                if await self._reboot_pending(host.id):
                    scheduled_reboot = mode == "reboot" and trigger == "schedule"
                    summary = REBOOT_ALREADY_PENDING if scheduled_reboot else REBOOT_PENDING_MESSAGE
                    return up.UpgradeResult(ok=scheduled_reboot, summary=summary), "", None, None
                async with self._ctx.db.session() as session:
                    session.add(UpdateRunRecord(id=run_id, host_id=host.id, host_name=name, mode=mode, trigger=trigger,
                                                status="running", upgraded=0, started_at=_now(),
                                                remote_id=run_id if detached else None, action_id=action_id))
                if defer_reboot:
                    await self._require_reboot_approval(host.id)
                await self._ctx.ws.broadcast("defender", {"update_run": run_id, "status": "running"})
                if detached:
                    result, output, exit_code = await self._run_detached(host, run_id, command, plan)
                else:
                    reboot = reboot_as_root(command)
                    since = _now().timestamp()
                    await self._mark_reboot_pending(host.id, since)
                    try:
                        res = await self._ctx.exec.run(host, reboot, timeout_s=60)
                    except (SshError, ActionBlocked, HostUnreachable, PermissionDenied):
                        await self._settle_reboot_marker(host.id, since)
                        raise
                    answered_at = _now().timestamp()
                    output = (res.stdout or "") + (res.stderr or "")
                    exit_code = res.exit_code
                    if exit_code == 0 and NO_ROOT not in output:
                        result = up.UpgradeResult(ok=True, summary="Neustart in einer Minute.")

                        async def confirm_planned_reboot() -> None:
                            nonlocal reboot_audited
                            await self._audit_run(host, run_id, mode, trigger, result, reboot_confirmed_at=answered_at)
                            reboot_audited = True

                        await self._settle_reboot_marker(
                            host.id, since, confirmed_at=answered_at,
                            before_confirm=confirm_planned_reboot if trigger == "schedule" else None,
                        )
                    elif NO_ROOT in output:
                        result = up.UpgradeResult(ok=False, summary=no_root_message(output))
                    else:
                        result = up.UpgradeResult(
                            ok=False, summary=output.strip()[-200:] or "Neustart fehlgeschlagen",
                            public_summary=f"Neustart fehlgeschlagen. {up.DETAILS_HINT}",
                        )
                    if NO_ROOT in output or exit_code > 0:
                        await self._settle_reboot_marker(host.id, since)
            except Exception as exc:  # noqa: BLE001
                result = up.UpgradeResult(ok=False, summary=_describe(exc))
            late = result.timed_out
            finishing_reboot = not detached
        finally:
            if not late and not finishing_reboot:
                self._busy.pop(host.id, None)
        action_result = None
        if detached and action_id and (exit_code is not None or result.aborted):
            action_result = _action_result(result, output, exit_code)
        try:
            _, checked = await self._settle(
                host, run_id, mode, trigger, result, output, action_result=action_result,
                reboot_audited=reboot_audited,
            )
        except OperationalError as exc:
            if action_result is None:
                raise
            # Der Lauf steht weiterhin offen. Beim nächsten Start kann Shield das Ergebnis erneut abrufen.
            logging.getLogger(LOGGER).error(
                "shield_update_action_save_failed run_id=%s error=%s", run_id, error_message(exc),
            )
            return up.UpgradeResult(
                ok=False, summary="Das Update-Ergebnis konnte noch nicht gespeichert werden.", timed_out=True,
            ), "", None, None
        finally:
            if finishing_reboot:
                # Erst nach dem Speichern des Neustartmerkers darf eine weitere Aktion übernehmen.
                self._busy.pop(host.id, None)
        return result, output, exit_code, checked

    async def _run_detached(self, host: Host, run_id: str, command: str,
                            plan: list[str] | None = None) -> tuple[up.UpgradeResult, str, int | None]:
        """Startet den Lauf entkoppelt auf dem Server und wartet per kurzen Abfragen auf das Ergebnis (`detached.py`)."""
        from .defender import _describe

        launch = launch_as_root(run_id, command, plan)
        unknown = "Der Update-Lauf wurde auf dem Server nicht gefunden – er ist wohl nicht gestartet."
        start_error = None
        try:
            res = await self._ctx.exec.run(host, launch, timeout_s=LAUNCH_TIMEOUT_S, terminal_controls=True)
        except Exception as exc:  # noqa: BLE001
            start_error = _describe(exc)
        else:
            out, err = dt.command_streams(res.stdout, res.stderr)
            diagnostics = "\n".join(filter(None, (out, err)))
            if NO_ROOT in out or NO_ROOT in err:
                return up.UpgradeResult(ok=False, summary=no_root_message(diagnostics)), diagnostics, res.exit_code
            info = dt.parse_launch(out)
            if not info.started and info.method is None:
                if res.exit_code >= 0:
                    lines = [ln for ln in diagnostics.strip().splitlines() if not ln.startswith("@@")]
                    reason = lines[-1][:200] if lines else "keine Rückmeldung"
                    return up.UpgradeResult(
                        ok=False, summary=f"Update-Lauf konnte nicht gestartet werden: {reason}",
                        public_summary=f"Update-Lauf konnte nicht gestartet werden. {up.DETAILS_HINT}",
                    ), diagnostics, res.exit_code
                start_error = "keine Rückmeldung"
        reach_grace_s = None
        if start_error is not None:
            # Nach einem Verbindungsabbruch kann der Lauf bereits gestartet sein.
            unknown = f"{START_FAILED_PREFIX} {start_error}"
            reach_grace_s = REACH_GRACE_S
            # Festhalten, falls das Dashboard in der Wartezeit neu startet (`_resume`).
            try:
                async with self._ctx.db.session() as session:
                    row = await session.get(UpdateRunRecord, run_id)
                    if row is not None and row.status == "running":
                        row.summary = unknown[:400]
            except Exception:  # noqa: BLE001 - nur ein Vermerk, der Lauf geht normal weiter
                logging.getLogger(LOGGER).exception("shield_update_start_mark_failed run_id=%s", run_id)
        return await self._wait_detached(host, run_id, deadline=time.monotonic() + UPGRADE_TIMEOUT,
                                         unknown_grace_s=UNKNOWN_GRACE_S, unknown_summary=unknown,
                                         reach_grace_s=reach_grace_s)

    async def _wait_detached(self, host: Host, remote_id: str, *, deadline: float, unknown_grace_s: float,
                             unknown_summary: str, interval_s: float | None = None,
                             reach_grace_s: float | None = None,
                             retry_permission: bool = False,
                             confirm_unknown: bool = False,
                             final_probe: bool = False) -> tuple[up.UpgradeResult, str, int | None]:
        """Fragt bis zur Frist oder bis zu einem bestätigten Ergebnis des Paketlaufs nach."""
        from .defender import _describe

        command = poll_as_root(remote_id)  # ValueError bei ungültiger ID: sofort
        unknown_until = time.monotonic() + unknown_grace_s
        reach_until = None if reach_grace_s is None else time.monotonic() + reach_grace_s
        reached = False
        previous_lost = False
        previous_unknown = False
        last_error: str | None = None
        output = ""
        while True:
            unknown = False
            lost = False
            try:
                with self._ctx.exec.read_access(host):
                    res = await self._ctx.exec.run(host, command, timeout_s=POLL_TIMEOUT_S, terminal_controls=True)
            except Exception as exc:  # noqa: BLE001 - Verbindung weg (z. B. während Docker neu startet): weiter nachfragen
                last_error = _describe(exc)
            else:
                stdout, stderr = dt.command_streams(res.stdout, res.stderr)
                out = "\n".join(filter(None, (stdout, stderr)))
                if any(stream.lstrip().partition("\n")[0].rstrip() == NO_ROOT for stream in (stdout, stderr)):
                    last_error = no_root_message(out)
                    if not retry_permission:
                        return up.UpgradeResult(ok=False, summary=last_error, timed_out=True), out, None
                else:
                    poll = dt.parse_poll(stdout)
                    if poll.state == "noreply":
                        # Eine leere Antwort sagt nichts über den Lauf aus.
                        last_error = f"keine Antwort vom Server (Rückgabecode {res.exit_code})"
                    else:
                        last_error = None
                        reached = True
                        output = poll.output or output
                        if poll.state == "done":
                            return up.parse_upgrade_output(poll.output, poll.rc), poll.output, poll.rc
                        # Installierte Hilfsskripte können bei fehlendem Protokoll den Exitcode von tail liefern.
                        lost = poll.state == "lost" and (
                            res.exit_code == 0 or (res.exit_code == 1 and "\n@@tail\n" in stdout)
                        )
                        if lost and previous_lost:
                            return up.UpgradeResult(ok=False, summary=LOST_MESSAGE, aborted=True, error_kind="lost"), poll.output, None
                        if poll.state == "unknown" and time.monotonic() >= unknown_until:
                            unknown = res.exit_code == 0
                            if not confirm_unknown or (unknown and previous_unknown):
                                return up.UpgradeResult(
                                    ok=False, summary=unknown_summary, aborted=confirm_unknown, error_kind="missing",
                                ), "", None
            previous_unknown = unknown
            previous_lost = lost
            now = time.monotonic()
            if (reach_until is not None and not reached and now >= reach_until) or now >= deadline:
                if final_probe and (unknown or lost):
                    final_probe = False
                    await asyncio.sleep(POLL_INTERVAL_S)
                    continue
                summary = (f"{_UPDATE_REPLY_TIMEOUT} "
                           f"Bei Bedarf den Stand auf dem Server prüfen (Protokoll: {dt.paths(remote_id)['log']}).")
                if last_error:
                    summary += f" Letzter Fehler: {last_error}"
                return up.UpgradeResult(ok=False, summary=summary[:400], timed_out=True), output, None
            await asyncio.sleep(POLL_INTERVAL_S if interval_s is None else interval_s)

    @staticmethod
    def _open_run(*, following: bool):
        running = UpdateRunRecord.status == "running"
        if not following:
            return running
        return or_(running, and_(UpdateRunRecord.status == "error", UpdateRunRecord.late_until.is_not(None)))

    async def _close_run(self, run_id: str, result: up.UpgradeResult, output: str, *, following: bool = False,
                         action_result: ActionResult | None = None) -> bool:
        from .defender import _now

        values = {
            "status": "ok" if result.ok else "error", "upgraded": result.upgraded, "summary": result.summary,
            "error_kind": "no_reply" if result.timed_out else result.error_kind,
            "output_tail": output[-6000:] if output else None, "finished_at": _now(),
            "late_until": _now() + timedelta(seconds=LATE_FOLLOW_S) if result.timed_out else None,
        }
        if action_result is not None:
            values["action_result"] = action_result.model_dump(mode="json")
        async with self._ctx.db.session() as session:
            saved = await session.execute(update(UpdateRunRecord).where(
                UpdateRunRecord.id == run_id, self._open_run(following=following),
            ).values(**values))
        return bool(saved.rowcount)

    async def _finish(self, host: Host, run_id: str, mode: str, trigger: str, result: up.UpgradeResult, output: str, *,
                      action_result: ActionResult | None = None, restore_action_id: str | None = None,
                      reboot_audited: bool = False) -> tuple[bool, dict[str, Any] | None]:
        if action_result is None:
            saved = await self._close_run(run_id, result, output)
        else:
            saved = await self._save_action_result(run_id, result, output, action_result)
        if not saved:
            return False, None
        if action_result is not None and restore_action_id:
            await self._retry_restore_action(run_id, restore_action_id, action_result)
        checked = await self._report_finished(host, run_id, mode, trigger, result, confirmed=action_result is not None,
                                              reboot_audited=reboot_audited)
        return True, checked

    async def _audit_run(self, host: Host, run_id: str, mode: str, trigger: str, result: up.UpgradeResult, *,
                         reboot_confirmed_at: float | None = None) -> None:
        from nodvard_deck.services.reboots import PLANNED_REBOOT_AT

        name = host.display_name or host.name
        detail = {"run_id": run_id, "trigger": trigger, "upgraded": result.upgraded}
        if reboot_confirmed_at is not None:
            detail[PLANNED_REBOOT_AT] = reboot_confirmed_at
        await self._ctx.audit.log(
            action=f"{EXT_ID}.updates_{mode}", outcome="success" if result.ok else "failure", target_type="host",
            target_id=host.id, reason=f"{up.MODE_LABEL.get(mode, mode)} auf {name}: {result.public}",
            detail=detail, correlation_id=run_id,
        )

    async def _report_finished(self, host: Host, run_id: str, mode: str, trigger: str, result: up.UpgradeResult, *,
                               confirmed: bool = False, reboot_audited: bool = False) -> dict[str, Any] | None:
        if not reboot_audited:
            with _finish_step(run_id, "audit", confirmed=confirmed):
                await self._audit_run(host, run_id, mode, trigger, result)
        checked = None
        if mode == "reboot":
            if result.ok:
                self._recheck_after_reboot(host)
        else:
            with _finish_step(run_id, "check", confirmed=confirmed):
                if trigger == "schedule" and result.ok:
                    checked = await self.check_host(host, refresh=False, retry_lock=True)
                else:
                    checked = await self.check_host(host, refresh=False)
                if result.ok and checked.get("error") == CHECK_BUSY_MESSAGE:
                    self._recheck_after_update(host)
        with _finish_step(run_id, "broadcast", confirmed=confirmed):
            await self._ctx.ws.broadcast("defender", {"update_run": run_id, "status": "ok" if result.ok else "error"})
        return checked

    # --- Zeitpläne -----------------------------------------------------------------

    async def _reboot_pending(self, host_id: str) -> bool:
        from .defender import _now

        async with self._status_locks[host_id]:
            old, pending = await _load_update_state(self._ctx, host_id)
            return _active_reboot_marker(pending, old, _now().timestamp()) is not None

    async def _mark_reboot_pending(self, host_id: str, since: float) -> None:
        async with self._status_locks[host_id]:
            await save_baseline(self._ctx, host_id, REBOOT_PENDING, {"since": since, "confirmed_at": None})

    async def _settle_reboot_marker(
        self, host_id: str, since: float, *, confirmed_at: float | None = None,
        before_confirm: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Speichert die bekannte SSH-Antwort erneut, solange der Merker noch gelten kann."""
        from .defender import _now

        while _now().timestamp() - since < REBOOT_PENDING_MAX_S:
            try:
                # Der Kern muss die Bestätigung auch nach einem Abbruch des direkten Laufs finden.
                if before_confirm is not None:
                    await before_confirm()
                    before_confirm = None
                async with self._status_locks[host_id], self._ctx.db.session() as session:
                    row = await session.get(BaselineRecord, f"{host_id}:{REBOOT_PENDING}")
                    if row is not None and row.data.get("since") == since:
                        if confirmed_at is None:
                            await session.delete(row)
                        elif row.data.get("confirmed_at") is None:
                            row.data = {**row.data, "confirmed_at": confirmed_at}
                            row.updated_at = _now()
                return
            except Exception:
                logging.getLogger(LOGGER).exception("shield_update_reboot_marker_save_failed host=%s", host_id)
                await asyncio.sleep(LATE_POLL_INTERVAL_S)

    async def _preserve_reboot_marker(
        self, host_id: str, old: dict[str, Any], pending: dict[str, Any] | None, now: float,
    ) -> dict[str, Any] | None:
        """Übernimmt einen aktiven alten Merker, bevor der Paketstand ersetzt oder verworfen wird."""
        marker = _active_reboot_marker(pending, old, now)
        if marker is not None and pending is None:
            await save_baseline(self._ctx, host_id, REBOOT_PENDING, marker)
        return marker

    async def _require_reboot_approval(self, host_id: str) -> None:
        async with self._reboot_locks[host_id]:
            await save_baseline(self._ctx, host_id, REBOOT_APPROVAL, {"required": True})

    async def _scheduled_reboot(self, host: Host) -> up.UpgradeResult | None:
        from nodvard_deck.core.gate import authorized_ssh

        # Zwischen der letzten Prüfung und dem Neustart darf kein manueller Job die Freigabepflicht speichern.
        async with self._reboot_locks[host.id]:
            if await load_baseline(self._ctx, host.id, REBOOT_APPROVAL) is not None:
                return None
            with authorized_ssh(host.id, operations=frozenset({"command"}), ext_id=EXT_ID, timeout_s=60):
                run, _out, _rc, _checked = await self._execute(host, "reboot", command=up.REBOOT_COMMAND, trigger="schedule")
            return run

    async def scheduled_check(self) -> dict[str, Any]:
        self._daily_running += 1
        try:
            return await self._scheduled_check()
        finally:
            self._daily_running -= 1

    async def _scheduled_check(self) -> dict[str, Any]:
        hosts = await self._defender.target_hosts()
        # Server, die gerade geprüft werden, überspringt check(); sie kommen mit dem gespeicherten Stand in den Bericht.
        todo = [h for h in hosts if h.id not in self._checking]
        results = await self.check(todo, refresh=True)
        fresh = dict(zip((h.id for h in todo), results, strict=True))
        pairs = [(h, fresh[h.id] if h.id in fresh else await load_baseline(self._ctx, h.id, "updates") or {}) for h in hosts]
        settings = await self._ctx.settings.get()
        title, body, level = build_update_report(
            pairs, zone=await schedule_zone(self._ctx), settings=settings, saved_hosts={h.id for h in hosts} - fresh.keys(),
        )
        if settings.get("updates_notify", True) and level != "none":
            sev = Severity.WARNING if level == "warning" else Severity.INFO
            await self._ctx.notify.send(Notification(
                title=title, body=body, severity=sev,
                payload={
                    "notification_type": update_report_type(pairs),
                    "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope(h.id for h, _ in pairs),
                },
            ))
        errors = [
            f"{h.display_name or h.name}: {st['error']}"
            for h in todo if (st := fresh[h.id]).get("error") and not st.get("unsupported")
        ]
        if errors:
            raise NodvardError("\n".join(errors))
        return {"hosts": len(pairs), "title": title}

    async def auto_update(
        self, *, propose: Callable[[Host, str], Awaitable[GateDecision | None]] | None = None,
    ) -> dict[str, Any]:
        from nodvard_deck.core.gate import authorized_ssh

        settings = await self._ctx.settings.get()
        # Auch ein Lauf von Hand (Job-Liste der API) spielt nichts ein, solange die Automatik aus ist.
        if not settings.get("auto_updates_enabled", False):
            return {"hosts": 0, "failed": 0, "skipped": AUTO_UPDATES_OFF}
        mode = settings.get("auto_updates_mode") or "security"
        auto_reboot = settings.get("auto_reboot", False)
        hosts = auto_update_hosts(await self._defender.target_hosts(), settings)
        trigger = current_job_trigger()
        scheduled = trigger == "schedule" or (trigger is None and propose is None)
        # Der Server mit dem Dashboard kommt zuletzt, sein Neustart erst nach der Zusammenfassung: Ein Neustart oder ein
        # Docker-Update dort bräche die Schleife sonst ab, und die übrigen Server und die Zusammenfassung blieben aus.
        # Als gewöhnlicher Server gilt nur, wo Docker antwortet und den Container nicht kennt; ist das nicht
        # feststellbar, gilt er vorsichtshalber als Dashboard-Server, der Neustart verschiebt sich dann nur.
        states = {}
        for host in hosts:
            try:
                states[host.id] = await self._is_dashboard_host(host)
            except TimeoutError:
                states[host.id] = None
        own_ids = {hid for hid, state in states.items() if state is not False}
        sure_ids = {hid for hid, state in states.items() if state is True}
        # Der sichere Dashboard-Server ganz am Ende, auch hinter den unklaren: Sein Neustart beendet die Schleife.
        rank = {hid: (hid in own_ids) + (hid in sure_ids) for hid in states}
        hosts = sorted(hosts, key=lambda h: rank.get(h.id, 0))
        lines: list[str] = []
        failed = 0
        skipped = 0
        held = 0
        reboot_last: list[Host] = []
        for host in hosts:  # nacheinander: nie alle Server gleichzeitig mitten im Update
            name = host.display_name or host.name
            st = await self.check_host(host, refresh=True)
            if st.get("unsupported"):
                skipped += 1
                continue  # kein bekannter Paketmanager: nichts zu tun und nichts zu melden
            if st.get("error") or not st.get("manager"):
                lines.append(f"- {name}: Prüfung fehlgeschlagen ({st.get('error')})")
                failed += 1
                continue
            can_reboot = settings.get("auto_reboot", False) and not no_auto_reboot(host, settings)
            reboot_pending = bool(st.get("reboot_pending_since"))
            if not scheduled and can_reboot and st.get("reboot_required") and not reboot_pending:
                await self._require_reboot_approval(host.id)
                reboot_pending = await self._reboot_pending(host.id)
            if reboot_pending:
                lines.append(f"- {name}: {REBOOT_PENDING_MESSAGE}")
                continue
            todo = up.runnable(st, mode)
            update_ok = True
            if mode == "security" and not up.security_known(st) and st.get("security_count"):
                lines.append(f"- {name}: nichts eingespielt, apt konnte die Probe-Installation nicht durchrechnen "
                             "(siehe Update-Zentrale)")
                failed += 1
                continue
            if todo and not scheduled:
                if propose is None:
                    raise NodvardError("Updates bitte über die Update-Zentrale vorschlagen.")
                try:
                    decision = await propose(host, mode)
                except NodvardError as exc:
                    lines.append(f"- {name}: {exc}")
                    failed += 1
                else:
                    if decision is None:
                        lines.append(f"- {name}: Eine Update-Aktion ist schon offen oder wird gerade angelegt.")
                    elif decision.status in (ActionStatus.DENIED, ActionStatus.FAILED):
                        lines.append(f"- {name}: Update-Aktion abgelehnt oder fehlgeschlagen (siehe Aktionen).")
                        failed += 1
                    elif decision.status == ActionStatus.PROPOSED:
                        lines.append(f"- {name}: Updates vorgeschlagen. Bitte unter Aktionen freigeben.")
                    else:
                        lines.append(f"- {name}: Update-Aktion freigegeben (siehe Aktionen).")
                update_ok = await last_run_ok(self._ctx, host.id)
            elif todo:
                try:
                    # Automatische Läufe nehmen nie dist-upgrade: das darf Pakete ersetzen oder entfernen
                    # und gehört nur in eine Aktion, die jemand freigibt.
                    security = up.security_names(st.get("packages", []))
                    command = up.upgrade_command(st["manager"], mode, security)
                    plan = up.upgrade_args(st["manager"], mode, security)
                except ValueError as exc:
                    lines.append(f"- {name}: {exc}")
                    continue
                # Die Meldung nennt nur `public`: eine Zeile vom Server steht nicht in der Push-Nachricht.
                with authorized_ssh(host.id, operations=frozenset({"command"}), ext_id=EXT_ID, timeout_s=LAUNCH_TIMEOUT_S):
                    run, _, _, checked = await self._execute(host, mode, command=command, trigger="schedule", plan=plan)
                update_ok = run.ok
                failed += 0 if run.ok else 1
                lines.append(f"- {name}: {run.public}" if run.ok else f"- {name}: FEHLGESCHLAGEN – {run.public}")
                if update_ok:
                    st = checked or {}
                    if st.get("error") or not st.get("manager"):
                        message = "  ↳ Nachprüfung fehlgeschlagen"
                        if auto_reboot and not no_auto_reboot(host, settings):
                            message += ", der automatische Neustart wurde ausgelassen"
                        lines.append(message + " (siehe Update-Zentrale).")
                        failed += 1
                        continue
                else:
                    st = await load_baseline(self._ctx, host.id, "updates") or st
            else:
                reasons = up.reasons_text(up.not_installable(st, mode))
                lines.append(f"- {name}: {reasons}, nichts eingespielt (siehe Update-Zentrale)" if reasons
                             else f"- {name}: aktuell")
                # Ein abgebrochener Lauf von gestern kann Pakete halb eingerichtet haben, ohne dass die Prüfung noch
                # etwas zu tun findet.
                update_ok = await last_run_ok(self._ctx, host.id)
            if settings.get("auto_reboot", False) and st.get("reboot_required") and not await self._reboot_pending(host.id):
                # Ein gescheiterter, verlorener oder noch laufender Lauf kann die Paketverwaltung halb fertig
                # hinterlassen; ein Neustart darauf macht es schlimmer.
                if no_auto_reboot(host, settings):
                    lines.append("  ↳ Neustart nötig, für diesen Server aber ausgeschaltet – bitte selbst neu starten.")
                elif not update_ok or not await last_run_ok(self._ctx, host.id):
                    lines.append("  ↳ Neustart nötig, aber ausgelassen, weil das letzte Update nicht sauber durchgelaufen ist "
                                 "oder noch läuft – bitte erst in der Update-Zentrale nachsehen und dann selbst neu starten.")
                    # Als Warnung nur einmal je Lauf; danach steht es in der Zusammenfassung und unter „Braucht Aufmerksamkeit“.
                    run_id = (await last_run(self._ctx, host.id) or (None, None))[0]
                    if (await load_baseline(self._ctx, host.id, "reboot_held") or {}).get("run_id") != run_id:
                        held += 1
                        await save_baseline(self._ctx, host.id, "reboot_held", {"run_id": run_id})
                elif not scheduled or await load_baseline(self._ctx, host.id, REBOOT_APPROVAL) is not None:
                    lines.append("  ↳ Bitte den nötigen Neustart über die Update-Zentrale freigeben.")
                elif host.id in own_ids:
                    reboot_last.append(host)
                    lines.append(
                        "  ↳ Neustart folgt nach dieser Meldung (hier läuft das Dashboard)." if host.id in sure_ids
                        else "  ↳ Neustart folgt nach dieser Meldung (ob hier das Dashboard läuft, ließ sich nicht prüfen)."
                    )
                else:
                    run = await self._scheduled_reboot(host)
                    lines.append("  ↳ Bitte den nötigen Neustart über die Update-Zentrale freigeben."
                                 if run is None else f"  ↳ Neustart: {run.public}")
        if lines:
            title = f"Automatische Updates: {len(hosts) - skipped} Server" + (f", {failed} Fehler" if failed else "")
            await self._ctx.notify.send(Notification(
                title=title, body="\n".join(lines), severity=Severity.WARNING if failed or held else Severity.INFO,
                payload={"notification_type": "shield.auto_updates", "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope(h.id for h in hosts)},
            ))
        for host in reboot_last:
            # Erst jetzt: Die Zusammenfassung ist raus, die anderen Server sind durch.
            run = await self._scheduled_reboot(host)
            if run is None:
                continue
            failed += 0 if run.ok else 1
            name = host.display_name or host.name
            here = (
                "Hier läuft das Dashboard – es ist dabei kurz nicht erreichbar." if host.id in sure_ids
                else "Ob hier das Dashboard läuft, ließ sich nicht prüfen – wenn ja, ist es dabei kurz nicht erreichbar."
            )
            await self._ctx.notify.send(Notification(
                title=f"Automatische Updates: Neustart von {name}",
                body=f"- {name}: {run.public}" + (f"\n{here}" if run.ok and run.summary != REBOOT_ALREADY_PENDING else ""),
                severity=Severity.INFO if run.ok else Severity.WARNING,
                payload={"notification_type": "shield.reboot", "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope([host.id])},
            ))
        return {"hosts": len(hosts), "failed": failed}

    async def _is_dashboard_host(self, host: Host) -> bool | None:
        """Läuft das Dashboard auf `host`? `True` oder `False`, `None` wenn nicht feststellbar (keine Docker-Rechte, kein
        Docker, nicht erreichbar, eine fremde Deck-Installation). „Unbekannt“ ist kein Nein: Aufrufer behandeln es
        vorsichtig wie ein Ja."""
        if any(tag in DASHBOARD_HOST_TAGS for tag in (host.tags or [])):
            return True
        own = socket.gethostname().strip()
        if not _HOSTNAME_RE.fullmatch(own):
            return None
        try:
            with self._ctx.exec.read_access(host):
                path = deck_instance_file(self._ctx)
                probe = own_container_probe(own, own_instance_id(path), path)
                res = await self._ctx.exec.run(host, probe, timeout_s=PROBE_TIMEOUT_S)
        except TimeoutError:
            raise
        except Exception:  # noqa: BLE001 - nicht erreichbar heißt: unbekannt, nicht "nein"
            return None
        out = res.stdout or ""
        if "@@own" in out:
            return True
        if "@@other" in out:
            return False
        return None


DEFAULT_UPDATE_CRONS = {"check": "0 6 * * *", "auto": "30 3 * * *"}

# Server mit dem Dashboard, erkannt wie in `actions.is_dashboard_host`: Markierung am Server, die Kennung einer
# Installation ohne Docker oder ein Container mit unserem Hostnamen (im Image ist der Hostname die kurze Container-ID).
DASHBOARD_HOST_TAGS = ("dashboard", "lattice", "nodvard-deck")
PROBE_TIMEOUT_S = 20
_HOSTNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")

# Vorgabe von `Settings.instance_file`; gelesen wird der Pfad aus `ctx.instance_file`.
INSTANCE_FILE = "/etc/nodvard-deck/instance"
DECK_SERVICE = "nodvard-deck.service"
_INSTANCE_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
# Zustände von `systemctl is-active`, in denen der Dienst läuft oder gerade startet bzw. endet.
_SERVICE_RUNNING = "active|activating|deactivating|reloading|refreshing"


def deck_instance_file(ctx: ExtensionContext) -> str:
    """Pfad der Kennungsdatei aus den Einstellungen des Kerns; ein Kontext ohne den Wert (Tests) nimmt die Vorgabe."""
    return str(getattr(ctx, "instance_file", None) or INSTANCE_FILE)


def own_instance_id(instance_file: str) -> str | None:
    """Kennung dieser Installation aus der Kennungsdatei, `None` ohne Datei (Image) oder bei unbrauchbarem Inhalt."""
    try:
        with open(instance_file, encoding="ascii") as fh:
            line = fh.readline(256).strip()
    except (OSError, UnicodeError):
        return None
    return line if _INSTANCE_RE.fullmatch(line) else None


def hidden_by_parents(path: str) -> str:
    """Shell-Text, der `d=1` setzt, wenn ein Ordner über `path` nicht durchsucht werden kann: Ob es die Datei gibt,
    bleibt dann offen, und offen ist nie ein Nein."""
    parents = [str(p) for p in reversed(PurePosixPath(path).parents) if str(p).startswith("/")]
    if not parents:
        return ""
    quoted = " ".join(shlex.quote(p) for p in parents)
    return (f'for a in {quoted}; do if [ -L "$a" ] && [ ! -e "$a" ]; then d=1; '
            'elif [ -d "$a" ] && [ ! -x "$a" ]; then d=1; fi; done; ')


def deck_traces(instance_file: str, instance_id: str | None = None, root: str = "") -> str:
    """Shell-Text, der `d=1` setzt, wenn Kennungsdatei oder laufender Dienst eine Deck-Installation zeigen oder sich die
    Datei nicht prüfen lässt, und `m=1`, wenn die Kennung zu `instance_id` passt; `root` ist nur für Tests da."""
    path = shlex.quote(root + instance_file)
    same = f'i=; {{ read -r i <{path}; }} 2>/dev/null; [ "$i" = {shlex.quote(instance_id)} ] && m=1; ' if instance_id else ""
    return (
        f"d=0; m=0; if [ -e {path} ] || [ -L {path} ]; then d=1; fi; {hidden_by_parents(root + instance_file)}{same}"
        f'case "$(systemctl is-active {DECK_SERVICE} 2>/dev/null)" in {_SERVICE_RUNNING}) d=1;; esac; '
    )


def own_container_probe(container_id: str, instance_id: str | None = None, instance_file: str = INSTANCE_FILE) -> str:
    """`@@own`: die Kennung dieser Installation oder ein Container mit unserer Kennung; `@@deck`: Spuren einer
    Deck-Installation, aber nicht sicher dieser; `@@other`: Docker antwortet, den Container gibt es dort nicht und keine
    Spur von Deck; `@@unknown`: keine Rechte, kein Docker, Docker antwortet nicht. Nur `@@other` heißt „ein anderer Server“."""
    # Bewusst ohne `sudo`-Rückweg: Die Abfrage läuft mit den Rechten des Dashboard-Kontos und nimmt sich keine fremden
    # dazu. Wer den Server sicher als Dashboard-Server erkennen lassen will, gibt ihm den Tag „dashboard“.
    quoted = shlex.quote(container_id)
    inspect = f"docker inspect --format '{{{{.Id}}}}' {quoted}"
    missing = "*'No such object'*|*'No such container'*|*'No such image, container'*"
    docker = f'o=$({inspect} 2>&1) && echo @@own || case "$o" in {missing}) echo @@other;; *) echo @@unknown;; esac'
    return (
        deck_traces(instance_file, instance_id)
        + f'if [ "$m" = 1 ]; then echo @@own; elif [ "$d" = 1 ]; then {inspect} >/dev/null 2>&1 && echo @@own || echo @@deck; '
        f"else {docker}; fi"
    )


RUNTIME_NAMES = ("docker", "dockerd", "podman", "nerdctl", "containerd", "k3s")
RUNTIME_BIN_DIRS = ("/usr/bin", "/usr/local/bin", "/usr/sbin", "/usr/local/sbin", "/bin", "/sbin", "/snap/bin", "/opt/bin")
RUNTIME_HOME_DIRS = ("bin", ".local/bin")
RUNTIME_PATHS = (
    "/var/run/docker.sock", "/run/docker.sock", "/run/docker", "/var/run/podman", "/run/podman", "/run/libpod",
    "/run/containers", "/run/containerd", "/run/runc", "/run/crun", "/run/k3s", "/var/lib/docker", "/var/lib/containerd",
    "/var/lib/containers", "/var/lib/rancher", "/snap/docker", "/var/snap/docker",
)
RUNTIME_GLOBS = (
    "/run/user/*/docker.sock", "/run/user/*/podman", "/run/user/*/containerd",
    "/home/*/.local/share/docker", "/home/*/.local/share/containers", "/root/.local/share/docker", "/root/.local/share/containers",
)
# Namen aus /proc/<pid>/comm, dort auf 15 Zeichen gekürzt.
RUNTIME_PROCESSES = "dockerd|docker-proxy|containerd*|podman*|conmon|k3s*|nerdctl|crio|runc*|crun|rootlesskit*"


def container_runtime_probe(root: str = "", instance_file: str = INSTANCE_FILE) -> str:
    """Sucht Spuren einer Container-Umgebung oder einer Deck-Installation: Programme im Suchpfad und an festen Orten,
    Sockets, Datenordner, laufende Prozesse, Kennungsdatei und Dienst von Deck. `@@none` nur, wenn alles fehlt und die
    Prozessliste lesbar war; `root` ist nur für Tests da."""
    def at(path: str) -> str:
        return shlex.quote(root + path)

    def pattern(path: str) -> str:
        return shlex.quote(root) + path if root else path

    names = " ".join(RUNTIME_NAMES)
    bin_dirs = " ".join(at(d) for d in RUNTIME_BIN_DIRS)
    homes = f'"${{HOME:-{at("/root")}}}" {at("/root")} {pattern("/home/*")}'
    paths = " ".join([at(p) for p in RUNTIME_PATHS] + [pattern(p) for p in RUNTIME_GLOBS])
    return (
        't=0; u=0; hit() { echo "@@trace=$1"; t=1; }; '
        + deck_traces(instance_file, root=root)
        + 'if [ "$d" = 1 ]; then hit deck; fi; '
        f"for n in {names}; do "
        'command -v "$n" >/dev/null 2>&1 && hit path; '
        f'for d in {bin_dirs}; do if [ -e "$d/$n" ] || [ -L "$d/$n" ]; then hit file; fi; done; '
        f"for h in {homes}; do for s in {' '.join(RUNTIME_HOME_DIRS)}; do "
        'if [ -e "$h/$s/$n" ] || [ -L "$h/$s/$n" ]; then hit home; fi; done; done; '
        "done; "
        f'for p in {paths}; do if [ -e "$p" ] || [ -L "$p" ]; then hit place; fi; done; '
        f"for c in {pattern('/proc/[0-9]*')}; do "
        'if { read -r name <"$c/comm"; } 2>/dev/null; then '
        f'case "$name" in {RUNTIME_PROCESSES}) hit process;; esac; '
        'elif [ -d "$c" ]; then u=1; fi; done; '
        # Ohne lesbaren Prozess 1 (hidepid) zeigt /proc nur die eigenen Prozesse.
        f'{{ read -r name <{at("/proc/1/comm")}; }} 2>/dev/null || u=1; '
        'if [ "$u" = 1 ]; then echo @@unclear; elif [ "$t" = 0 ]; then echo @@none; fi; echo @@end'
    )


def no_container_runtime(output: str) -> bool:
    """Wahr nur bei vollständiger Antwort ohne jede Spur; alles andere heißt „unklar“."""
    lines = [line.strip() for line in output.splitlines()]
    return "@@none" in lines and lines[-1:] == ["@@end"] and not any(
        line.startswith("@@trace") or line == "@@unclear" for line in lines)


def _stamp(ts: float, zone: tzinfo) -> str:
    text = datetime.fromtimestamp(ts, zone).strftime("%d.%m.%Y %H:%M")
    return text + " UTC" if zone is UTC else text


def update_report_type(pairs: list[tuple[Any, dict[str, Any]]]) -> str:
    readable = [st for _, st in pairs if not st.get("error") and not st.get("unsupported")]
    if any(int(st.get("security_count") or 0) for st in readable):
        return "shield.security_updates"
    if any(int(st.get("count") or 0) for st in readable):
        return "shield.updates_available"
    if any(st.get("reboot_required") for st in readable):
        return "shield.reboot_required"
    return "shield.update_check_failed"


def build_update_report(pairs: list[tuple[Any, dict[str, Any]]], zone: tzinfo = UTC, *,
                        settings: dict[str, Any] | None = None,
                        saved_hosts: set[str] | None = None) -> tuple[str, str, str]:
    """Kurzbericht nach der täglichen Prüfung; Stufe "none" = nichts zu melden.

    Ein Server mit fehlgeschlagener Prüfung steht als Fehler da, auch mit älterem Stand (dessen Zahlen zählen nicht)."""
    lines: list[str] = []
    security = total = reboot = errors = 0
    for host, st in pairs:
        name = host.display_name or host.name
        saved = saved_hosts is not None and host.id in saved_hosts
        if saved:
            name += " (gespeicherter Stand, in diesem Lauf nicht geprüft)" if st else " (in diesem Lauf nicht geprüft)"
        if st.get("unsupported"):
            continue  # z. B. ein NAS mit eigener Firmware: kein Fehler, der jeden Tag gemeldet werden müsste
        if st.get("error"):
            errors += 1
            checked = st.get("checked_at")
            since = f", Stand von {_stamp(checked, zone)}" if isinstance(checked, int | float) else ""
            lines.append(f"- {name}: Prüfung fehlgeschlagen ({st['error']}){since}")
            continue
        count, sec = int(st.get("count") or 0), int(st.get("security_count") or 0)
        reasons = up.reasons_text(up.not_installable(st, "all", full_upgrade=up.full_upgrade_here(settings or {}, st)))
        total += count
        security += sec
        parts = []
        if count:
            parts.append(f"{count} Update(s)" + (f", davon {sec} Sicherheit" if sec else "")
                         + (f", nicht einspielbar: {reasons}" if reasons else ""))
        if st.get("reboot_required"):
            reboot += 1
            parts.append("Neustart nötig")
        if saved and not parts:
            parts.append("keine Updates offen" if st else "kein gespeicherter Stand vorhanden")
        if parts:
            lines.append(f"- {name}: " + ", ".join(parts))
    if not lines:
        return "Alle Server aktuell", "Keine Updates offen.", "none"
    if security:
        title = f"{security} Sicherheitsupdate(s) offen"
    elif total:
        title = f"{total} Update(s) offen"
    elif reboot:
        title = f"{reboot} Server brauchen einen Neustart"
    elif errors:
        title = f"Update-Prüfung: {errors} Fehler"
    else:
        title = "Update-Prüfung: gespeicherte Stände"
    level = "warning" if (security or errors) else "info"
    return title, "\n".join(lines), level
