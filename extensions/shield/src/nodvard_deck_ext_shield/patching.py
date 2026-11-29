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
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from nodvard_sdk import Notification, Severity
from sqlalchemy import select, update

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
from .ids import EXT_ID, LOGGER, SOC_PATH
from .models import BaselineRecord, UpdateRunRecord

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext, Host

    from .defender import Defender

CHECK_TIMEOUT = 2 * 60
# Längste Wartezeit auf einen entkoppelten Lauf; der Lauf selbst wird nie beendet und kann auf dem Server weiterlaufen.
UPGRADE_TIMEOUT = 45 * 60
LAUNCH_TIMEOUT_S = 90  # Start: Ordner anlegen, Lauf abkoppeln, bis 5 s auf die pid warten
POLL_INTERVAL_S = 10
# Nach der Wartezeit wird gedrosselt weiter nachgefragt, damit ein später fertiger Lauf nicht als Fehler stehen bleibt.
LATE_POLL_INTERVAL_S = 60
LATE_FOLLOW_S = 2 * 3600 + 15 * 60  # zusammen mit der Wartezeit rund 3 Stunden
POLL_TIMEOUT_S = 30
UNKNOWN_GRACE_S = 60  # so lange darf ein gerade gestarteter Lauf noch "unbekannt" sein
# Nach einem gescheiterten Start muss sich der Server in dieser Zeit einmal melden, sonst gilt er als nicht erreichbar.
REACH_GRACE_S = 3 * 60
START_FAILED_PREFIX = "Start fehlgeschlagen:"  # steht schon während des Wartens an der Lauf-Zeile (siehe `_resume`)
RESUME_DELAY_S = 5  # nach dem Start kurz warten, bis Netz und SSH wieder da sind
RESUME_MIN_WAIT_S = 5 * 60  # nach einem Neustart mindestens so lange nachfragen
BUSY_MESSAGE = "Auf diesem Server läuft schon ein Update-Lauf."
AUTO_UPDATES_OFF = "Automatische Updates sind ausgeschaltet, es wurde nichts eingespielt."
LOST_MESSAGE = ("Der Update-Lauf wurde auf dem Server abgebrochen (Neustart oder Absturz?). "
                "Bitte dort „sudo dpkg --configure -a“ ausführen und neu prüfen.")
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
# So lange gilt ein ausgelöster Neustart als „unterwegs“, solange die Laufzeit des Servers noch nicht zurückgesetzt ist.
REBOOT_PENDING_MAX_S = 30 * 60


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


def run_out(r: UpdateRunRecord) -> dict[str, Any]:
    from .defender import _ts

    return {
        "id": r.id, "host_id": r.host_id, "host_name": r.host_name, "mode": r.mode, "mode_label": up.MODE_LABEL.get(r.mode, r.mode),
        "trigger": r.trigger, "status": r.status, "upgraded": r.upgraded, "summary": r.summary, "output_tail": r.output_tail,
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


class UpdateCenter:
    def __init__(self, ctx: ExtensionContext, defender: Defender) -> None:
        self._ctx = ctx
        self._defender = defender
        self._checking: set[str] = set()
        self._busy: dict[str, str] = {}  # host_id -> mode, solange ein Einspiel-Lauf läuft
        self._rechecks: set[asyncio.Task[None]] = set()  # Nachprüfungen nach einem Neustart
        self._late: set[asyncio.Task[None]] = set()  # Nachfragen nach Ablauf der Wartezeit
        # Läufe, deren Zeile nach der Wartezeit vorläufig auf Fehler steht, solange noch nachgefragt wird.
        self._provisional: set[str] = set()
        # Einspiel-Läufe für einen anderen Ablauf (`execute_run`); sie laufen weiter, wenn dessen Aufrufer abbricht.
        self._running: set[asyncio.Task[tuple[up.UpgradeResult, str, int | None]]] = set()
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
                .where(UpdateRunRecord.status == "running", UpdateRunRecord.remote_id.is_(None))
                .values(status="error", summary=ABORTED_BY_RESTART, finished_at=_now())
            )
            return result.rowcount or 0

    async def resume_interrupted(self) -> int:
        """Beim Start (Hintergrund-Aufgabe): Läufe, die beim letzten Beenden noch liefen oder nach der Wartezeit noch
        nachgefragt wurden, weiter abfragen und abschließen."""
        from .defender import _now

        async with self._ctx.db.session() as session:
            rows = [
                (r.id, r.host_id, r.host_name, r.mode, r.trigger, r.started_at, r.remote_id, r.summary)
                for r in (await session.execute(
                    select(UpdateRunRecord).where(UpdateRunRecord.status == "running", UpdateRunRecord.remote_id.is_not(None))
                )).scalars()
            ]
            late = [
                (r.id, r.host_id, r.mode, r.trigger, r.late_until)
                for r in (await session.execute(
                    select(UpdateRunRecord).where(
                        UpdateRunRecord.status == "error", UpdateRunRecord.remote_id.is_not(None),
                        UpdateRunRecord.late_until > _now(),
                    )
                )).scalars()
            ]
        # Sofort belegen, nur das Abfragen wartet kurz: sonst könnte in der Zwischenzeit ein zweiter Lauf starten.
        claimed = []
        for row in rows:
            # Ein Server, der schon belegt ist (oder zweimal vorkommt): nicht doppelt abfragen.
            owned = row[1] not in self._busy
            if owned:
                self._busy[row[1]] = row[3]
            claimed.append((row, owned))
        late_claimed = []
        for late_row in late:
            owned = late_row[1] not in self._busy
            if owned:
                self._busy[late_row[1]] = late_row[2]
                self._provisional.add(late_row[0])
            late_claimed.append((late_row, owned))
        await asyncio.sleep(RESUME_DELAY_S)
        await asyncio.gather(
            *(self._resume(*row, owned=owned) for row, owned in claimed),
            *(self._resume_late(*late_row, owned=owned) for late_row, owned in late_claimed),
        )
        return len(rows) + len(late)

    async def _resume_late(self, run_id: str, host_id: str, mode: str, trigger: str, late_until: datetime, *,
                           owned: bool) -> None:
        """Nach einem Neustart weiter nachfragen, solange die Frist an der Zeile noch läuft."""
        from .defender import _now

        try:
            host = await self._ctx.hosts.get(host_id) if owned else None
        except Exception:  # noqa: BLE001 - dann bleibt es beim Fehler an der Zeile
            logging.getLogger(LOGGER).exception("shield_update_late_resume_failed run_id=%s", run_id)
            host = None
        if host is None:
            if owned:
                self._busy.pop(host_id, None)
                self._provisional.discard(run_id)
            await self._end_late(run_id)
            return
        await self._follow_late(host, run_id, mode, trigger, follow_s=(late_until - _now()).total_seconds())

    async def _resume(self, run_id: str, host_id: str, host_name: str, mode: str, trigger: str, started_at: Any, remote_id: str,
                      summary: str | None = None, *, owned: bool = True) -> None:
        from .defender import ABORTED_BY_RESTART, _describe, _now

        held = owned  # wir halten die Belegung des Servers, bis sie freigegeben ist
        try:
            host = await self._ctx.hosts.get(host_id)
            if host is None or not owned:
                await self._close_run(run_id, up.UpgradeResult(ok=False, summary=ABORTED_BY_RESTART), "")
                await self._ctx.ws.broadcast("defender", {"update_run": run_id, "status": "error"})
                return
            await self._ctx.ws.broadcast("defender", {"update_run": run_id, "status": "running"})
            output = ""
            try:
                started = started_at if started_at.tzinfo else started_at.replace(tzinfo=UTC)
                left = started.timestamp() + UPGRADE_TIMEOUT - _now().timestamp()
                # Der Start war schon gescheitert (`_run_detached` vermerkt es an der Zeile): kurze Schonfrist,
                # sonst hinge der Lauf 45 Minuten und sperrte den Server danach noch 2 h 15 min.
                start_failed = summary if summary and summary.startswith(START_FAILED_PREFIX) else None
                result, output, _rc = await self._wait_detached(
                    host, remote_id, deadline=time.monotonic() + max(left, RESUME_MIN_WAIT_S),
                    # Nichts auf dem Server: der Lauf wurde nie gestartet.
                    unknown_grace_s=0, unknown_summary=start_failed or ABORTED_BY_RESTART,
                    reach_grace_s=REACH_GRACE_S if start_failed else None,
                )
            except Exception as exc:  # noqa: BLE001 - Fehler landet sichtbar am Lauf
                result = up.UpgradeResult(ok=False, summary=_describe(exc))
            if not result.timed_out:
                self._busy.pop(host.id, None)
                held = False
            elif held:
                held = False  # die Nachfrage (`_settle`) übernimmt die Belegung
            await self._settle(host, run_id, mode, trigger, result, output)
            name = host.display_name or host.name or host_name
            # Der Auslöser hat die Antwort nie bekommen, darum geht das Ergebnis als Push raus.
            await self._ctx.notify.send(Notification(
                title=f"{up.MODE_LABEL.get(mode, mode)} auf {name}: " + ("fertig" if result.ok else "fehlgeschlagen"),
                body=f"{result.public}\nDas Dashboard wurde währenddessen neu gestartet.",
                severity=Severity.INFO if result.ok else Severity.WARNING,
                payload={"notification_type": "shield.update_result", "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope([host.id])},
            ))
        except Exception:
            logging.getLogger(LOGGER).exception("shield_update_resume_failed run_id=%s", run_id)
        finally:
            if held:
                self._busy.pop(host_id, None)

    async def _settle(self, host: Host, run_id: str, mode: str, trigger: str, result: up.UpgradeResult, output: str) -> None:
        """Lauf abschließen (`_finish`); wartete das Dashboard nur nicht mehr, bleibt der Server belegt (`_follow_late`)."""
        if not result.timed_out:
            await self._finish(host, run_id, mode, trigger, result, output)
            return
        self._provisional.add(run_id)
        following = False
        try:
            try:
                await self._finish(host, run_id, mode, trigger, result, output)
            except Exception:  # das Update läuft auf dem Server weiter, also wird trotzdem nachgefragt
                logging.getLogger(LOGGER).exception("shield_update_settle_failed run_id=%s", run_id)
            task = asyncio.ensure_future(self._follow_late(host, run_id, mode, trigger))
            self._late.add(task)  # Referenz halten, sonst räumt der GC den Task weg
            task.add_done_callback(self._late.discard)
            following = True
        finally:
            if not following:  # abgebrochen: den Server nicht dauerhaft belegt lassen
                self._busy.pop(host.id, None)
                self._provisional.discard(run_id)

    async def _follow_late(self, host: Host, run_id: str, mode: str, trigger: str, *, follow_s: float | None = None) -> None:
        """Nach der Wartezeit gedrosselt nachfragen; wird der Lauf noch fertig, wird der Eintrag berichtigt und gemeldet."""
        held = True
        try:
            result, output, _rc = await self._wait_detached(
                host, run_id, deadline=time.monotonic() + (LATE_FOLLOW_S if follow_s is None else follow_s),
                interval_s=LATE_POLL_INTERVAL_S, unknown_grace_s=float("inf"), unknown_summary="",
            )
            self._busy.pop(host.id, None)
            held = False
            if result.timed_out:
                await self._end_late(run_id)
                return  # weiter nichts zu berichten: der Eintrag nennt schon das Protokoll
            await self._finish(host, run_id, mode, trigger, result, output)
            name = host.display_name or host.name
            await self._ctx.notify.send(Notification(
                title=f"{up.MODE_LABEL.get(mode, mode)} auf {name}: " + ("fertig" if result.ok else "fehlgeschlagen"),
                body=f"{result.public}\nDer Lauf hat länger gedauert, als das Dashboard gewartet hat.",
                severity=Severity.INFO if result.ok else Severity.WARNING,
                payload={"notification_type": "shield.update_result", "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope([host.id])},
            ))
        except Exception:
            logging.getLogger(LOGGER).exception("shield_update_follow_failed run_id=%s", run_id)
            await self._end_late(run_id)
        finally:
            self._provisional.discard(run_id)
            if held:
                self._busy.pop(host.id, None)

    async def _end_late(self, run_id: str) -> None:
        """Der Fehler an der Zeile gilt ab jetzt; ein Abbruch beim Beenden lässt die Frist für den nächsten Start stehen."""
        try:
            async with self._ctx.db.session() as session:
                await session.execute(update(UpdateRunRecord).where(UpdateRunRecord.id == run_id).values(late_until=None))
        except Exception:  # noqa: BLE001 - dann läuft die Frist von selbst ab
            logging.getLogger(LOGGER).exception("shield_update_late_end_failed run_id=%s", run_id)

    # --- Prüfen ----------------------------------------------------------------

    async def check_host(self, host: Host, *, refresh: bool = True) -> dict[str, Any]:
        from .defender import _describe, _now

        self._checking.add(host.id)
        try:
            try:
                async with asyncio.timeout(CHECK_TIMEOUT):
                    with self._ctx.exec.read_access(host):
                        res = await self._ctx.exec.run(host, up.status_command(refresh=refresh), timeout_s=CHECK_TIMEOUT)
                status = up.parse_status((res.stdout or "") + "\n" + (res.stderr or ""), exit_code=res.exit_code)
            except Exception as exc:  # noqa: BLE001 - Fehler landet sichtbar am Server
                kind = ("timeout" if isinstance(exc, TimeoutError) else "permission" if isinstance(exc, PermissionError)
                        else up.status_error_kind(str(exc)))
                status = up.UpdateStatus(manager=None, error=up.STATUS_ERRORS[kind] if kind else _describe(exc), error_kind=kind)
            now = _now().timestamp()
            old = await load_baseline(self._ctx, host.id, "updates")
            if status.error and not status.unsupported:
                # Den letzten guten Stand samt `checked_at` behalten und Fehler und Zeitpunkt des Versuchs
                # (`attempted_at`) ergänzen; ohne guten Stand gibt es keine erfolgreiche Prüfung.
                if old and old.get("manager"):
                    data = {**old, "error": status.error, "error_kind": status.error_kind, "unsupported": False,
                            "attempted_at": now}
                else:
                    data = {**status.as_dict(), "checked_at": None, "attempted_at": now}
            else:
                # "Kein Paketmanager" (`unsupported`) ist ein gültiges Ergebnis: geprüft, nur nichts zu tun.
                data = {**status.as_dict(), "checked_at": now, "attempted_at": now}
                # Neustart gerade ausgelöst, der Server läuft aber noch (Laufzeit länger als seit dem Auslösen):
                # den Hinweis behalten, sonst stünde sofort wieder „Neustart nötig“ samt Knopf da.
                since = (old or {}).get("reboot_pending_since")
                if (since and status.reboot_required and now - since < REBOOT_PENDING_MAX_S
                        and status.uptime_s is not None and status.uptime_s > now - since):
                    data["reboot_pending_since"] = since
                # Docker-Pakete dabei: Läuft hier Nodvard Deck, ist es nach dem Einspielen kurz weg (Hinweis vor dem
                # Einspielen). Nur dann wird nachgesehen, das kostet eine zweite kurze Abfrage.
                docker = up.docker_packages(data.get("packages") or [])
                if docker["all"]:
                    data["docker_packages"] = docker
                    data["deck_host"] = await self._is_dashboard_host(host)
            await save_baseline(self._ctx, host.id, "updates", data)
            return data
        finally:
            self._checking.discard(host.id)

    async def check(self, hosts: list[Host], *, refresh: bool = True) -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(MAX_PARALLEL)

        async def one(h: Host) -> dict[str, Any]:
            from .defender import _describe, _now

            async with sem:
                try:
                    return await self.check_host(h, refresh=refresh)
                except Exception as exc:  # noqa: BLE001 - ein Server darf die Prüfung der anderen nicht abbrechen
                    logging.getLogger(LOGGER).exception("shield_update_check_failed host=%s", h.id)
                    now = _now().timestamp()
                    return {**up.UpdateStatus(manager=None, error=_describe(exc)).as_dict(), "checked_at": None, "attempted_at": now}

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

    async def forget_status(self, host: Host, *, recheck: bool) -> None:
        """Den gespeicherten Paketstand verwerfen, etwa nach dem Zurücksetzen auf einen Snapshot, und neu prüfen."""
        await drop_baseline(self._ctx, host.id, "updates")
        await self._ctx.ws.broadcast("defender", {"updates": 1})
        if recheck:
            # Die Paketlisten im Gast stehen mit auf dem alten Stand, deshalb neu laden.
            self._recheck_later(host, RECHECK_AFTER_ROLLBACK_S, refresh=True)

    def _recheck_later(self, host: Host, delay_s: float, *, refresh: bool) -> None:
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

    async def overview(self) -> dict[str, Any]:
        from .defender import _now

        hosts = await self._defender.target_hosts()
        states = await load_baselines(self._ctx, "updates")
        async with self._ctx.db.session() as session:
            runs = [run_out(r) for r in (await session.execute(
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
            st = states.get(h.id)
            rows.append({
                "host_id": h.id, "host_name": h.display_name or h.name, "host_status": h.status.value,
                "status": st, "checking": h.id in self._checking, "busy": self._busy.get(h.id),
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

    async def plan(self, host: Host, mode: str) -> tuple[str, list[str]]:
        """Paketmanager und (nur für "security") die Sicherheitspakete aus dem gespeicherten Stand; ohne Stand wird geprüft.

        Beides landet im Payload der Aktion, der Befehl wird daraus gebaut (`defender_api.ActionCommands`)."""
        st = await load_baseline(self._ctx, host.id, "updates")
        # Ein Stand ohne Einteilung (ältere Version) kennt keine zurückgehaltenen Pakete; die dürfen nie in den Sicherheitslauf.
        if not st or st.get("error") or not st.get("manager") or (mode == "security" and "installable_count" not in st):
            st = await self.check_host(host, refresh=True)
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
                      plan: list[str] | None = None) -> tuple[bool, str, str, int | None]:
        """Führt einen Einspiel-Lauf aus, protokolliert ihn und prüft neu: (ok, Zusammenfassung, Ausgabe, Rückgabecode).
        Zusammenfassung und Ausgabe können Zeilen vom Server enthalten und gehören nicht in Meldungen (dafür
        `_execute`, `UpgradeResult.public`). `plan`: derselbe Lauf als `updates.upgrade_args` fürs Hilfsskript."""
        result, output, exit_code = await self._execute(host, mode, command=command, trigger=trigger, plan=plan)
        return result.ok, result.summary, output, exit_code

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
        return await asyncio.shield(task)

    def _ran(self, task: asyncio.Task[tuple[up.UpgradeResult, str, int | None]]) -> None:
        self._running.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logging.getLogger(LOGGER).error("shield_update_run_failed", exc_info=task.exception())

    async def may_run_dashboard(self, host: Host) -> bool | None:
        """Wie `_is_dashboard_host`; zusätzlich ein sicheres Nein, wenn der Server keine Spur einer Container-Umgebung zeigt."""
        known = await self._is_dashboard_host(host)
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
                       run_id: str | None = None, held: str | None = None) -> tuple[up.UpgradeResult, str, int | None]:
        """Wie `execute`, mit dem ganzen Ergebnis statt der Zusammenfassung.

        Updates laufen entkoppelt (`_run_detached`), nur der kurze Neustart (`shutdown -r +1`) läuft direkt im SSH-Kanal."""
        from .defender import _describe, _new_id, _now

        if self._busy.get(host.id, held) != held:
            return up.UpgradeResult(ok=False, summary=BUSY_MESSAGE), "", None
        # Sofort belegen, noch vor dem ersten await: zwei gleichzeitige Aufrufe (Aktion und
        # Zeitplan) dürfen nicht beide durch die Prüfung kommen.
        self._busy[host.id] = mode
        name = host.display_name or host.name
        run_id = run_id or _new_id("upd")
        detached = mode != "reboot"
        output, exit_code = "", None
        late = False
        try:
            try:
                async with self._ctx.db.session() as session:
                    session.add(UpdateRunRecord(id=run_id, host_id=host.id, host_name=name, mode=mode, trigger=trigger,
                                                status="running", upgraded=0, started_at=_now(),
                                                remote_id=run_id if detached else None))
                await self._ctx.ws.broadcast("defender", {"update_run": run_id, "status": "running"})
                if detached:
                    result, output, exit_code = await self._run_detached(host, run_id, command, plan)
                else:
                    res = await self._ctx.exec.run(host, reboot_as_root(command), timeout_s=60)
                    output = (res.stdout or "") + (res.stderr or "")
                    exit_code = res.exit_code
                    if NO_ROOT in output:
                        result = up.UpgradeResult(ok=False, summary=no_root_message(output))
                    else:
                        if exit_code == 0:
                            result = up.UpgradeResult(ok=True, summary="Neustart in einer Minute.")
                        else:
                            result = up.UpgradeResult(
                                ok=False, summary=output.strip()[-200:] or "Neustart fehlgeschlagen",
                                public_summary=f"Neustart fehlgeschlagen. {up.DETAILS_HINT}",
                            )
            except Exception as exc:  # noqa: BLE001
                result = up.UpgradeResult(ok=False, summary=_describe(exc))
            late = result.timed_out
        finally:
            if not late:
                self._busy.pop(host.id, None)
        await self._settle(host, run_id, mode, trigger, result, output)
        return result, output, exit_code

    async def _run_detached(self, host: Host, run_id: str, command: str,
                            plan: list[str] | None = None) -> tuple[up.UpgradeResult, str, int | None]:
        """Startet den Lauf entkoppelt auf dem Server und wartet per kurzen Abfragen auf das Ergebnis (`detached.py`)."""
        from .defender import _describe

        launch = launch_as_root(run_id, command, plan)
        unknown = "Der Update-Lauf wurde auf dem Server nicht gefunden – er ist wohl nicht gestartet."
        reach_grace_s = None  # nur nach einem gescheiterten Start begrenzt (siehe unten)
        try:
            res = await self._ctx.exec.run(host, launch, timeout_s=LAUNCH_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001
            # Der Start kann trotzdem geklappt haben (Verbindung erst danach weg): nachsehen, statt einen laufenden
            # Lauf als gescheitert zu melden. Meldet sich der Server gar nicht mehr, nicht 45 Minuten „läuft“ zeigen.
            unknown = f"{START_FAILED_PREFIX} {_describe(exc)}"
            reach_grace_s = REACH_GRACE_S
            # Festhalten, falls das Dashboard in der Wartezeit neu startet (`_resume`).
            try:
                async with self._ctx.db.session() as session:
                    row = await session.get(UpdateRunRecord, run_id)
                    if row is not None and row.status == "running":
                        row.summary = unknown[:400]
            except Exception:  # noqa: BLE001 - nur ein Vermerk, der Lauf geht normal weiter
                logging.getLogger(LOGGER).exception("shield_update_start_mark_failed run_id=%s", run_id)
        else:
            out = (res.stdout or "") + (res.stderr or "")
            if NO_ROOT in out:
                return up.UpgradeResult(ok=False, summary=no_root_message(out)), out, res.exit_code
            info = dt.parse_launch(out)
            if not info.started:
                if info.method is None:  # schon der Ordner scheiterte (oder gar keine Antwort): nichts gestartet
                    lines = [ln for ln in out.strip().splitlines() if not ln.startswith("@@")]
                    reason = lines[-1][:200] if lines else "keine Rückmeldung"
                    return up.UpgradeResult(
                        ok=False, summary=f"Update-Lauf konnte nicht gestartet werden: {reason}",
                        public_summary=f"Update-Lauf konnte nicht gestartet werden. {up.DETAILS_HINT}",
                    ), out, res.exit_code
                # Gestartet, aber die pid-Datei kam nicht innerhalb von 5 s (langsamer Pi): nachsehen wie im Ausnahmefall.
                unknown = "Der Update-Lauf wurde auf dem Server nicht gefunden – er ist wohl nicht gestartet."
        return await self._wait_detached(host, run_id, deadline=time.monotonic() + UPGRADE_TIMEOUT,
                                         unknown_grace_s=UNKNOWN_GRACE_S, unknown_summary=unknown,
                                         reach_grace_s=reach_grace_s)

    async def _wait_detached(self, host: Host, remote_id: str, *, deadline: float, unknown_grace_s: float,
                             unknown_summary: str, interval_s: float | None = None,
                             reach_grace_s: float | None = None) -> tuple[up.UpgradeResult, str, int | None]:
        """Fragt alle POLL_INTERVAL_S Sekunden nach, bis der Lauf fertig ist oder `deadline` (time.monotonic) erreicht ist.

        Mit `reach_grace_s` (Start gescheitert): ohne Antwort nicht erreichbar, also `unknown_summary` statt `timed_out`."""
        from .defender import _describe

        command = poll_as_root(remote_id)  # ValueError bei ungültiger ID: sofort
        unknown_until = time.monotonic() + unknown_grace_s
        reach_until = None if reach_grace_s is None else time.monotonic() + reach_grace_s
        reached = False
        lost = 0
        last_error: str | None = None
        output = ""
        while True:
            try:
                with self._ctx.exec.read_access(host):
                    res = await self._ctx.exec.run(host, command, timeout_s=POLL_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - Verbindung weg (z. B. während Docker neu startet): weiter nachfragen
                last_error = _describe(exc)
            else:
                out = (res.stdout or "") + (res.stderr or "")
                if NO_ROOT in out:
                    return up.UpgradeResult(ok=False, summary=no_root_message(out)), out, res.exit_code
                poll = dt.parse_poll(out)
                if poll.state == "noreply":
                    # Kanal mitten im Aufruf verloren (leere Ausgabe): wie ein Verbindungsfehler,
                    # nicht als "Lauf unbekannt" zählen.
                    last_error = f"keine Antwort vom Server (Rückgabecode {res.exit_code})"
                else:
                    last_error = None
                    reached = True
                    output = poll.output or output
                    if poll.state == "done":
                        return up.parse_upgrade_output(poll.output, poll.rc), poll.output, poll.rc
                    lost = lost + 1 if poll.state == "lost" else 0
                    if lost >= 2:  # zweimal hintereinander: kein Zufall beim Nachsehen
                        return up.UpgradeResult(ok=False, summary=LOST_MESSAGE), poll.output, None
                    if poll.state == "unknown" and time.monotonic() >= unknown_until:
                        return up.UpgradeResult(ok=False, summary=unknown_summary), "", None
            if reach_until is not None and not reached and time.monotonic() >= reach_until:
                return up.UpgradeResult(ok=False, summary=unknown_summary), output, None
            if time.monotonic() >= deadline:
                summary = (f"Keine Rückmeldung mehr – der Lauf kann auf dem Server noch weiterlaufen "
                           f"(Protokoll: {dt.paths(remote_id)['log']}). Das Dashboard schaut noch eine Weile nach und meldet das Ergebnis.")
                if last_error:
                    summary += f" Letzter Fehler: {last_error}"
                return up.UpgradeResult(ok=False, summary=summary[:400], timed_out=True), output, None
            await asyncio.sleep(POLL_INTERVAL_S if interval_s is None else interval_s)

    async def _close_run(self, run_id: str, result: up.UpgradeResult, output: str) -> None:
        from .defender import _now

        async with self._ctx.db.session() as session:
            row = await session.get(UpdateRunRecord, run_id)
            if row is not None:
                row.status = "ok" if result.ok else "error"
                row.upgraded = result.upgraded
                row.summary = result.summary
                row.output_tail = output[-6000:] if output else None
                row.finished_at = _now()
                row.late_until = _now() + timedelta(seconds=LATE_FOLLOW_S) if result.timed_out else None

    async def _finish(self, host: Host, run_id: str, mode: str, trigger: str, result: up.UpgradeResult, output: str) -> None:
        """Lauf abschließen: speichern, Audit, Neustart-Merker bzw. neu prüfen, melden."""
        from .defender import _now

        name = host.display_name or host.name
        await self._close_run(run_id, result, output)
        await self._ctx.audit.log(
            action=f"{EXT_ID}.updates_{mode}", outcome="success" if result.ok else "failure", target_type="host",
            target_id=host.id, reason=f"{up.MODE_LABEL.get(mode, mode)} auf {name}: {result.public}",
            detail={"run_id": run_id, "trigger": trigger, "upgraded": result.upgraded}, correlation_id=run_id,
        )
        if mode == "reboot":
            st = await load_baseline(self._ctx, host.id, "updates")
            if st and result.ok:
                st["reboot_pending_since"] = _now().timestamp()
                await save_baseline(self._ctx, host.id, "updates", st)
            if result.ok:
                self._recheck_after_reboot(host)
        else:
            await self.check_host(host, refresh=False)
        await self._ctx.ws.broadcast("defender", {"update_run": run_id, "status": "ok" if result.ok else "error"})

    # --- Zeitpläne -----------------------------------------------------------------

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
        title, body, level = build_update_report(pairs, zone=await schedule_zone(self._ctx), settings=settings)
        if settings.get("updates_notify", True) and level != "none":
            sev = Severity.WARNING if level == "warning" else Severity.INFO
            await self._ctx.notify.send(Notification(
                title=title, body=body, severity=sev,
                payload={
                    "notification_type": update_report_type(pairs),
                    "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope(h.id for h, _ in pairs),
                },
            ))
        return {"hosts": len(pairs), "title": title}

    async def auto_update(self) -> dict[str, Any]:
        from nodvard_deck.core.gate import authorized_ssh

        settings = await self._ctx.settings.get()
        # Auch ein Lauf von Hand (Job-Liste der API) spielt nichts ein, solange die Automatik aus ist.
        if not settings.get("auto_updates_enabled", False):
            return {"hosts": 0, "failed": 0, "skipped": AUTO_UPDATES_OFF}
        mode = settings.get("auto_updates_mode") or "security"
        hosts = auto_update_hosts(await self._defender.target_hosts(), settings)
        # Der Server mit dem Dashboard kommt zuletzt, sein Neustart erst nach der Zusammenfassung: Ein Neustart oder ein
        # Docker-Update dort bräche die Schleife sonst ab, und die übrigen Server und die Zusammenfassung blieben aus.
        # Als gewöhnlicher Server gilt nur, wo Docker antwortet und den Container nicht kennt; ist das nicht
        # feststellbar, gilt er vorsichtshalber als Dashboard-Server, der Neustart verschiebt sich dann nur.
        states = {h.id: await self._is_dashboard_host(h) for h in hosts}
        own_ids = {hid for hid, state in states.items() if state is not False}
        sure_ids = {hid for hid, state in states.items() if state is True}
        # Der sichere Dashboard-Server ganz am Ende, auch hinter den unklaren: Sein Neustart beendet die Schleife.
        rank = {hid: (hid in own_ids) + (hid in sure_ids) for hid in states}
        hosts = sorted(hosts, key=lambda h: rank[h.id])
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
            todo = up.runnable(st, mode)
            update_ok = True
            if mode == "security" and not up.security_known(st) and st.get("security_count"):
                lines.append(f"- {name}: nichts eingespielt, apt konnte die Probe-Installation nicht durchrechnen "
                             "(siehe Update-Zentrale)")
                failed += 1
                continue
            if todo:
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
                    run, _out, _rc = await self._execute(host, mode, command=command, trigger="schedule", plan=plan)
                update_ok = run.ok
                failed += 0 if run.ok else 1
                lines.append(f"- {name}: {run.public}" if run.ok else f"- {name}: FEHLGESCHLAGEN – {run.public}")
                st = await load_baseline(self._ctx, host.id, "updates") or st
            else:
                reasons = up.reasons_text(up.not_installable(st, mode))
                lines.append(f"- {name}: {reasons}, nichts eingespielt (siehe Update-Zentrale)" if reasons
                             else f"- {name}: aktuell")
                # Ein abgebrochener Lauf von gestern kann Pakete halb eingerichtet haben, ohne dass die Prüfung noch
                # etwas zu tun findet.
                update_ok = await last_run_ok(self._ctx, host.id)
            if settings.get("auto_reboot", False) and st.get("reboot_required") and not st.get("reboot_pending_since"):
                # Ein gescheiterter, verlorener oder noch laufender Lauf kann die Paketverwaltung halb fertig
                # hinterlassen; ein Neustart darauf macht es schlimmer.
                if no_auto_reboot(host, settings):
                    lines.append("  ↳ Neustart nötig, für diesen Server aber ausgeschaltet – bitte selbst neu starten.")
                elif not update_ok:
                    lines.append("  ↳ Neustart nötig, aber ausgelassen, weil das letzte Update nicht sauber durchgelaufen ist "
                                 "oder noch läuft – bitte erst in der Update-Zentrale nachsehen und dann selbst neu starten.")
                    # Als Warnung nur einmal je Lauf; danach steht es in der Zusammenfassung und unter „Braucht Aufmerksamkeit“.
                    run_id = (await last_run(self._ctx, host.id) or (None, None))[0]
                    if (await load_baseline(self._ctx, host.id, "reboot_held") or {}).get("run_id") != run_id:
                        held += 1
                        await save_baseline(self._ctx, host.id, "reboot_held", {"run_id": run_id})
                elif host.id in own_ids:
                    reboot_last.append(host)
                    lines.append(
                        "  ↳ Neustart folgt nach dieser Meldung (hier läuft das Dashboard)." if host.id in sure_ids
                        else "  ↳ Neustart folgt nach dieser Meldung (ob hier das Dashboard läuft, ließ sich nicht prüfen)."
                    )
                else:
                    with authorized_ssh(host.id, operations=frozenset({"command"}), ext_id=EXT_ID, timeout_s=60):
                        run, _out, _rc = await self._execute(host, "reboot", command=up.REBOOT_COMMAND, trigger="schedule")
                    lines.append(f"  ↳ Neustart: {run.public}")
        if lines:
            title = f"Automatische Updates: {len(hosts) - skipped} Server" + (f", {failed} Fehler" if failed else "")
            await self._ctx.notify.send(Notification(
                title=title, body="\n".join(lines), severity=Severity.WARNING if failed or held else Severity.INFO,
                payload={"notification_type": "shield.auto_updates", "path": f"{SOC_PATH}?tab=updates", "tags": ["package"], **host_scope(h.id for h in hosts)},
            ))
        for host in reboot_last:
            # Erst jetzt: Die Zusammenfassung ist raus, die anderen Server sind durch.
            with authorized_ssh(host.id, operations=frozenset({"command"}), ext_id=EXT_ID, timeout_s=60):
                run, _out, _rc = await self._execute(host, "reboot", command=up.REBOOT_COMMAND, trigger="schedule")
            failed += 0 if run.ok else 1
            name = host.display_name or host.name
            here = (
                "Hier läuft das Dashboard – es ist dabei kurz nicht erreichbar." if host.id in sure_ids
                else "Ob hier das Dashboard läuft, ließ sich nicht prüfen – wenn ja, ist es dabei kurz nicht erreichbar."
            )
            await self._ctx.notify.send(Notification(
                title=f"Automatische Updates: Neustart von {name}",
                body=f"- {name}: {run.public}\n{here}",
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
                        settings: dict[str, Any] | None = None) -> tuple[str, str, str]:
    """Kurzbericht nach der täglichen Prüfung; Stufe "none" = nichts zu melden.

    Ein Server mit fehlgeschlagener Prüfung steht als Fehler da, auch mit älterem Stand (dessen Zahlen zählen nicht)."""
    lines: list[str] = []
    security = total = reboot = errors = 0
    for host, st in pairs:
        name = host.display_name or host.name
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
    else:
        title = f"Update-Prüfung: {errors} Fehler"
    level = "warning" if (security or errors) else "info"
    return title, "\n".join(lines), level
