"""Gast-Läufe der Update-Zentrale: Snapshot vor dem Update eines Proxmox-Gasts und der Rückweg auf diesen Snapshot.

Ein Lauf ist eine Freigabe für genau einen Gast. Die Schritte bei Proxmox laufen über `GuestOps`, das Einspielen über die
Update-Zentrale. Schlägt etwas fehl, bleibt der Snapshot stehen; zurückgesetzt wird nur über die eigene Aktion.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from nodvard_sdk import REQUEST_WAIT_S, ActionRequest, ActionResult, ActionSpec, Actor, DryRunReport, Risk
from nodvard_sdk.capabilities import GuestOps
from nodvard_sdk.types import GuestReadError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, not_, select

from . import updates as up
from .defender_api import STALE_MESSAGE, ActionCommands, _granted, blocked_reason
from .guests import choose_way, is_guest
from .ids import ACTION_GUEST_DISCARD, ACTION_GUEST_ROLLBACK, ACTION_GUEST_UPGRADE, ACTION_UPGRADE, EXT_ID, LOGGER
from .models import GuestRunRecord, UpdateRunRecord
from .patching import BUSY_MESSAGE, DASHBOARD_HOST_TAGS, UpdateCenter

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext, Host

_log = logging.getLogger(f"{LOGGER}.guest_runs")

SNAPSHOT_RE = re.compile(r"nodvard-upd-\d{8}-\d{4}(\d{2})?")
# Unter diesem Namen belegt ein Gast-Lauf den Server in der Update-Zentrale.
HOLD = "guest"
SNAPSHOT_TIMEOUT_S = 600.0
SNAPSHOT_KEEP = 1
MIN_FREE_PERCENT = 15.0
# So lange wartet ein Lauf, bis ein anderer Gast-Lauf auf demselben Knoten fertig ist.
QUEUE_WAIT_S = 20 * 60.0
FOLLOW_INTERVAL_S = 15.0
FOLLOW_MAX_S = 3 * 3600 + 30 * 60
RUNS_LIMIT = 50

ACTIVE = ("queued", "snapshotting", "starting", "updating", "checking", "stopping")
MODES = ("all", "security")

NO_PROXMOX = "Das Modul Proxmox ist nicht aktiv. Ohne es kann Deck keinen Snapshot anlegen."
NOT_A_GUEST = "Dieser Server ist kein Proxmox-Gast."
NO_DIRECT_ACCESS = "Für diesen Gast gibt es keinen direkten Zugang. Deck aktualisiert vorerst nur Gäste mit eigenem SSH-Zugang."
CRASHED = "Der Lauf ist mit einem Fehler abgebrochen. Prüfe den Gast, bevor du es noch einmal versuchst."
UNREADABLE = "Der Zustand des Gasts ist bei Proxmox gerade nicht lesbar. Nichts wurde verändert."
LOCKED = "Für diesen Gast läuft gerade eine Sicherung oder ein Snapshot. Nichts wurde verändert."
NODE_BUSY = "Auf dem Knoten läuft gerade eine Sicherung oder eine andere Aufgabe für Gäste. Nichts wurde verändert."
NOT_RUNNING = "Der Gast ist ausgeschaltet. Deck startet ihn für ein Update noch nicht von selbst."
LOW_SPACE = "Auf dem Speicher des Gasts sind weniger als 15 % frei. Für den Snapshot ist das zu wenig, nichts wurde verändert."
RUN_ACTIVE = "Für diesen Gast läuft schon ein Update mit Snapshot."
QUEUE_TIMEOUT = "Auf dem Knoten lief zu lange ein anderes Gast-Update. Nichts wurde verändert."
SNAPSHOT_FAILED = "Der Snapshot ist fehlgeschlagen oder nicht rechtzeitig fertig geworden. Updates wurden nicht eingespielt."
# Nur wenn der Name zu keinem Lauf gehört, den Deck kennt: Sonst wäre das ein Rat, den Rückweg zu löschen.
SNAPSHOT_STRAY = " Liegt bei Proxmox doch ein Snapshot {snapshot}, kannst du ihn dort löschen."
SNAPSHOT_LEFT = " Bei Proxmox liegt trotzdem ein Snapshot {snapshot}. Verwirf ihn hier, bevor du es noch einmal versuchst."
PENDING = (
    "Das letzte Update dieses Gasts ist fehlgeschlagen und sein Snapshot {snapshot} steht noch. "
    "Setze den Gast zuerst zurück oder verwirf den Snapshot, dann geht ein neues Update."
)
RISK_TOO_LOW = "Die Freigabe hat eine zu niedrige Risikostufe für diese Aktion. Bitte neu vorschlagen."
NO_DISCARD = "Zu diesem Lauf gibt es keinen Snapshot, den Deck verwerfen kann."
DISCARD_FAILED = "Der Snapshot ließ sich nicht löschen. Prüfe den Gast in Proxmox."
DISCARD_CONFIRM = (
    "Der Snapshot vor dem fehlgeschlagenen Update wird gelöscht. Danach kann Deck den Gast nicht mehr auf diesen Stand zurücksetzen."
)
CANCELLED = "Der Lauf wurde abgebrochen, bevor er fertig war. Prüfe den Gast, bevor du es noch einmal versuchst."
_FOLLOW_GAVE_UP_REASON = "Das Update hat sich nicht mehr gemeldet, der Ausgang ist unklar."
FOLLOW_GAVE_UP = f"{_FOLLOW_GAVE_UP_REASON} Der Snapshot {{snapshot}} bleibt stehen."
UPDATE_FAILED = "Das Update ist fehlgeschlagen. Der Snapshot {snapshot} bleibt stehen, zurückgesetzt wird nur auf deinen Klick."
_STOPPED_AFTER_REASON = "Nach dem Update läuft der Gast nicht mehr."
STOPPED_AFTER = f"{_STOPPED_AFTER_REASON} Der Snapshot {{snapshot}} bleibt stehen, zurückgesetzt wird nur auf deinen Klick."
_UNKNOWN_AFTER_REASON = "Nach dem Update ist der Zustand des Gasts unbekannt."
UNKNOWN_AFTER = f"{_UNKNOWN_AFTER_REASON} Der Snapshot {{snapshot}} bleibt stehen. Prüfe den Gast in Proxmox."
RESTARTED = "Das Dashboard wurde währenddessen neu gestartet. Updates wurden nicht eingespielt."
RISK_ORDER = (Risk.LOW, Risk.MEDIUM, Risk.HIGH, Risk.CRITICAL)
RESTARTED_UNKNOWN = "Das Dashboard wurde währenddessen neu gestartet, der Ausgang des Updates ist unklar."
NO_ROLLBACK = "Zu diesem Lauf gibt es keinen Snapshot, auf den Deck zurücksetzen kann."
NOT_LATEST = "Zurücksetzen geht nur auf den Snapshot des neuesten Laufs für diesen Gast."
SNAPSHOT_GONE = "Den Snapshot gibt es bei Proxmox nicht mehr. Nichts wurde verändert."
OWN_GUEST = "In diesem Gast läuft Deck selbst. Setze ihn direkt in Proxmox zurück, nicht aus Deck heraus."
OWN_UNKNOWN = (
    "Deck kann nicht sicher feststellen, ob es selbst in diesem Gast läuft: Dort gibt es Docker oder etwas Ähnliches, "
    "in das Deck nicht hineinsehen kann, oder die Prüfung ist fehlgeschlagen. "
    "Setze ihn direkt in Proxmox zurück, nicht aus Deck heraus."
)
ROLLBACK_FAILED = "Das Zurücksetzen ist fehlgeschlagen oder nicht bestätigt. Prüfe den Gast in Proxmox."
CHAIN = (
    "Deck legt zuerst bei Proxmox den Snapshot an und spielt danach die Pakete im Gast ein. "
    "Schlägt etwas fehl, wird der Gast nicht von selbst zurückgesetzt."
)
ROLLBACK_CONFIRM = (
    "Der Gast wird auf den Stand vor dem Update zurückgesetzt. Alles, was seitdem im Gast gespeichert wurde, geht verloren. "
    "Läuft Deck selbst in diesem Gast, wird sein eigener Stand mit zurückgesetzt."
)

ACTION_SPECS = [
    ActionSpec(action_type=ACTION_GUEST_UPGRADE, label="Proxmox-Gast mit Snapshot aktualisieren", description=CHAIN,
               default_risk=Risk.MEDIUM, permissions=["hosts.execute"], host_bound=False, command_field="command"),
    ActionSpec(action_type=ACTION_GUEST_ROLLBACK, label="Proxmox-Gast auf den Snapshot vor dem Update zurücksetzen",
               default_risk=Risk.HIGH, permissions=["hosts.execute"], host_bound=False, confirm_text=ROLLBACK_CONFIRM),
    ActionSpec(action_type=ACTION_GUEST_DISCARD, label="Snapshot vor einem fehlgeschlagenen Gast-Update verwerfen",
               default_risk=Risk.MEDIUM, permissions=["hosts.execute"], host_bound=False, confirm_text=DISCARD_CONFIRM),
]


def snapshot_name(now: datetime) -> str:
    return now.strftime("nodvard-upd-%Y%m%d-%H%M%S")


def target_problem(host: Host) -> str | None:
    if not is_guest(host):
        return NOT_A_GUEST
    if choose_way(host, None)[0] != "ssh":
        return NO_DIRECT_ACCESS
    return None


def below(risk: Risk, needed: Risk) -> bool:
    return RISK_ORDER.index(risk) < RISK_ORDER.index(needed)


def same_guest(row: GuestRunRecord, host: Host) -> bool:
    """Zeigt der Server noch auf den Gast, für den der Lauf angelegt wurde?"""
    meta = host.metadata
    now = tuple(str(meta.get(key) or "") for key in ("connection", "node", "vmid"))
    return row.host_id == host.id and is_guest(host) and (row.connection, row.node, row.vmid) == now


def untouched(row: GuestRunRecord) -> bool:
    """Abgebrochen, bevor etwas eingespielt wurde, und ohne eigenen Snapshot: Für den Rückweg zählt der Lauf nicht."""
    return row.status == "error" and row.snapshot is None and row.update_run_id is None


# Dieselbe Bedingung wie `untouched` für Abfragen.
TOUCHED = not_(and_(
    GuestRunRecord.status == "error", GuestRunRecord.snapshot.is_(None), GuestRunRecord.update_run_id.is_(None),
))


_RUN_SUMMARIES = {
    "queued": "Gast-Update wartet.",
    "snapshotting": "Snapshot wird angelegt.",
    "starting": "Gast wird gestartet.",
    "updating": "Gast-Update läuft.",
    "checking": "Gast wird geprüft.",
    "stopping": "Gast wird angehalten.",
    "ok": "Gast-Update abgeschlossen.",
    "error": "Gast-Update fehlgeschlagen.",
    "rolled_back": "Gast wurde zurückgesetzt.",
}


def _hidden_run_summary(row: GuestRunRecord) -> str:
    if row.status == "error" and row.summary:
        if row.summary.startswith(_FOLLOW_GAVE_UP_REASON):
            return ("Das Gast-Update hat keine Rückmeldung geliefert. Der Ausgang ist unklar. "
                    "Prüfe den Gast und den Snapshot in Proxmox.")
        if row.summary == RESTARTED_UNKNOWN:
            return ("Nodvard Deck wurde während des Gast-Updates neu gestartet. Der Ausgang ist unklar. "
                    "Prüfe den Gast und den Snapshot in Proxmox.")
        if row.summary.startswith(RESTARTED):
            return ("Gast-Update nach einem Neustart von Nodvard Deck abgebrochen. "
                    "Prüfe in Proxmox, ob ein Snapshot vorhanden ist.")
        if row.summary.startswith(CANCELLED):
            return "Gast-Update abgebrochen. Prüfe den Gast und einen vorhandenen Snapshot, bevor du es erneut versuchst."
        for reason in (_STOPPED_AFTER_REASON, _UNKNOWN_AFTER_REASON):
            if row.summary.startswith(reason):
                return f"{reason} Prüfe den Gast und den Snapshot in Proxmox."
    return _RUN_SUMMARIES.get(row.status, "Gast-Update-Status unbekannt.")


def run_out(row: GuestRunRecord, *, show_output: bool, can_rollback: bool = False, can_discard: bool = False) -> dict[str, Any]:
    from .defender import _ts

    return {
        "id": row.id, "host_id": row.host_id, "host_name": row.host_name, "node": row.node, "kind": row.kind,
        "vmid": row.vmid, "way": row.way, "status": row.status, "snapshot": row.snapshot, "upgraded": row.upgraded,
        "summary": row.summary if show_output else _hidden_run_summary(row),
        "output_hidden": not show_output, "update_run_id": row.update_run_id, "started_at": _ts(row.started_at),
        "finished_at": _ts(row.finished_at), "can_rollback": can_rollback, "can_discard": can_discard,
    }


class GuestRuns:
    def __init__(self, ctx: ExtensionContext, updates: UpdateCenter, commands: ActionCommands) -> None:
        self._ctx = ctx
        self._updates = updates
        self._commands = commands
        self._turns: dict[tuple[str, str], asyncio.Lock] = {}
        # Gäste, für die gerade ein Lauf oder ein Zurücksetzen arbeitet; belegt wird vor dem ersten Warten.
        self._claimed: set[str] = set()
        self._follows: set[asyncio.Task[None]] = set()
        # Gast-Läufe, die ihren Knoten belegen; die Belegung fällt erst mit dem Ende des Einspielens.
        self._nodes: dict[str, asyncio.Lock] = {}
        self._following: set[str] = set()

    async def ops(self) -> GuestOps | None:
        found = await self._ctx.capabilities.query(GuestOps)
        return found[0] if found else None

    async def precheck(self, ops: GuestOps, host: Host) -> str | None:
        """Nur lesend: ein Satz, wenn der Gast gerade keinen Snapshot und kein Update verträgt."""
        try:
            info = await ops.guest_info(host)
            if info is None:
                return UNREADABLE
            if info.locked:
                return LOCKED
            if info.power != "running":
                return NOT_RUNNING
            busy = await ops.busy(host)
            if isinstance(busy, GuestReadError):
                return UNREADABLE
            if busy:
                return NODE_BUSY
            free = await ops.storage_free(host)
        except Exception:  # noqa: BLE001 - der Anbieter ist fremder Code, sein Fehlertext gehört nicht in die Antwort
            _log.exception("shield_guest_precheck_failed host=%s", host.id)
            return UNREADABLE
        if free is not None and free.free_percent < MIN_FREE_PERCENT:
            return LOW_SPACE
        return None

    async def active_run(self, host_id: str) -> bool:
        async with self._ctx.db.session() as session:
            return (await session.execute(
                select(GuestRunRecord.id).where(GuestRunRecord.host_id == host_id, GuestRunRecord.status.in_(ACTIVE)).limit(1)
            )).first() is not None

    async def latest(self, host_id: str) -> GuestRunRecord | None:
        """Der neueste Lauf des Gasts, der etwas verändert hat oder noch läuft."""
        async with self._ctx.db.session() as session:
            return (await session.execute(
                select(GuestRunRecord).where(GuestRunRecord.host_id == host_id, TOUCHED)
                .order_by(GuestRunRecord.started_at.desc(), GuestRunRecord.id.desc()).limit(1)
            )).scalars().first()

    async def pending(self, host_id: str) -> str | None:
        """Ein Satz, solange der neueste Lauf des Gasts fehlgeschlagen ist und sein Snapshot noch steht."""
        row = await self.latest(host_id)
        if row is not None and row.status == "error" and row.snapshot and SNAPSHOT_RE.fullmatch(row.snapshot):
            return PENDING.format(snapshot=row.snapshot)
        return None

    async def discard_problem(self, row: GuestRunRecord, host: Host) -> str | None:
        if not same_guest(row, host):
            return NOT_A_GUEST
        if row.status != "error" or not row.snapshot or not SNAPSHOT_RE.fullmatch(row.snapshot):
            return NO_DISCARD
        latest = await self.latest(host.id)
        if latest is None or latest.id != row.id:
            return NO_DISCARD
        return None

    async def get(self, run_id: str) -> GuestRunRecord | None:
        async with self._ctx.db.session() as session:
            return await session.get(GuestRunRecord, run_id)

    async def rollback_problem(self, row: GuestRunRecord, host: Host) -> str | None:
        """Ein Satz, wenn dieser Lauf (noch) nicht zurückgesetzt werden darf; ohne Zugriff auf Proxmox."""
        if not same_guest(row, host):
            return NOT_A_GUEST
        if row.status not in ("ok", "error") or not row.snapshot or not SNAPSHOT_RE.fullmatch(row.snapshot):
            return NO_ROLLBACK
        latest = await self.latest(host.id)
        if latest is None or latest.id != row.id:
            return NOT_LATEST
        if any(tag in DASHBOARD_HOST_TAGS for tag in (host.tags or [])):
            return OWN_GUEST
        return None

    async def list(self, *, show_output: bool) -> list[dict[str, Any]]:
        """Die jüngsten Läufe und, unabhängig von dieser Grenze, der neueste Lauf jedes Gasts, der etwas verändert hat."""
        last = (
            select(GuestRunRecord.host_id, func.max(GuestRunRecord.started_at).label("at"))
            .where(TOUCHED).group_by(GuestRunRecord.host_id).subquery()
        )
        async with self._ctx.db.session() as session:
            recent = list((await session.execute(
                select(GuestRunRecord).order_by(GuestRunRecord.started_at.desc(), GuestRunRecord.id.desc()).limit(RUNS_LIMIT)
            )).scalars())
            per_host = list((await session.execute(
                select(GuestRunRecord).join(
                    last, (GuestRunRecord.host_id == last.c.host_id) & (GuestRunRecord.started_at == last.c.at),
                ).where(TOUCHED)
            )).scalars())
        rows = sorted({row.id: row for row in (*recent, *per_host)}.values(),
                      key=lambda row: (row.started_at, row.id), reverse=True)
        newest: set[str] = set()
        out = []
        for row in rows:
            first = row.host_id not in newest and not untouched(row)
            if first:
                newest.add(row.host_id)
            kept = first and bool(row.snapshot)
            out.append(run_out(row, show_output=show_output, can_rollback=kept and row.status in ("ok", "error"),
                               can_discard=kept and row.status == "error"))
        return out

    # --- Update mit Snapshot ---------------------------------------------------

    async def upgrade(self, host: Host, req: ActionRequest) -> ActionResult:
        if host.id in self._claimed:
            return ActionResult(success=False, error=RUN_ACTIVE)
        self._claimed.add(host.id)
        try:
            return await self._upgrade(host, req)
        finally:
            self._updates.release(host.id, HOLD)
            self._claimed.discard(host.id)

    async def _upgrade(self, host: Host, req: ActionRequest) -> ActionResult:
        payload = req.payload
        problem = target_problem(host)
        if problem is not None:
            return ActionResult(success=False, error=problem)
        try:
            command = await self._commands.build(ACTION_UPGRADE, host, payload)
        except ValueError as exc:
            return ActionResult(success=False, error=str(exc))
        if payload.get("mode") not in MODES or payload.get("command") != command:
            return ActionResult(success=False, error=STALE_MESSAGE)
        if below(req.risk, Risk.HIGH if payload.get("dist_upgrade") else Risk.MEDIUM):
            return ActionResult(success=False, error=RISK_TOO_LOW)
        ops = await self.ops()
        if ops is None:
            return ActionResult(success=False, error=NO_PROXMOX)
        if await self.active_run(host.id):
            return ActionResult(success=False, error=RUN_ACTIVE)
        pending = await self.pending(host.id)
        if pending is not None:
            return ActionResult(success=False, error=pending)
        blocked = await blocked_reason(self._updates, host, payload)
        if blocked is not None:
            return ActionResult(success=False, error=blocked)
        # Ab hier gehört der Server diesem Lauf: Ein gewöhnliches Update oder ein Neustart startet nicht mehr dazwischen.
        if not self._updates.hold(host.id, HOLD):
            return ActionResult(success=False, error=BUSY_MESSAGE)

        from .defender import _new_id, _now

        run_id = _new_id("gst")
        meta = host.metadata
        async with self._ctx.db.session() as session:
            session.add(GuestRunRecord(
                id=run_id, host_id=host.id, host_name=host.display_name or host.name,
                connection=str(meta.get("connection") or ""), node=str(meta.get("node") or ""),
                kind="lxc" if host.kind == "lxc" else "qemu", vmid=str(meta.get("vmid")), way="ssh", was_running=True,
                status="queued", upgraded=0, proposed_by=(req.proposed_by.label or req.proposed_by.id)[:128],
                started_at=_now(),
            ))
        turn = self._turn(str(meta.get("connection") or ""), str(meta.get("node") or ""))
        try:
            await self._broadcast(run_id, "queued")
            try:
                async with asyncio.timeout(QUEUE_WAIT_S):
                    await turn.acquire()
            except TimeoutError:
                return await self._fail(run_id, host, QUEUE_TIMEOUT)
            self._nodes[run_id] = turn
            return await self._run(run_id, host, ops, payload, command)
        except asyncio.CancelledError:
            # Das Gate bricht nach seiner Zeitgrenze ab: Die Zeile darf den Gast danach nicht gesperrt halten.
            await asyncio.shield(self._abandon(run_id))
            raise
        except Exception:
            _log.exception("shield_guest_run_failed run_id=%s", run_id)
            row = await self.get(run_id)
            snapshot = row.snapshot if row else None
            text = UPDATE_FAILED.format(snapshot=snapshot) if snapshot else CRASHED
            return await self._fail(run_id, host, text)
        finally:
            # Läuft das Einspielen weiter, gibt erst dessen Nachverfolgung den Knoten frei.
            if run_id not in self._following:
                self._free_node(run_id)

    def _turn(self, connection: str, node: str) -> asyncio.Lock:
        return self._turns.setdefault((connection, node), asyncio.Lock())

    def _free_node(self, run_id: str) -> None:
        turn = self._nodes.pop(run_id, None)
        if turn is not None:
            turn.release()

    async def _abandon(self, run_id: str) -> None:
        row = await self.get(run_id)
        if row is None or row.status not in ACTIVE:
            return
        if row.status == "updating" and row.update_run_id:
            self._follow(run_id)
        elif row.status == "snapshotting":
            await self._close_snapshotting(run_id, CANCELLED)
        else:
            await self._close(run_id, "error", CANCELLED)

    async def _run(self, run_id: str, host: Host, ops: GuestOps, payload: dict[str, Any], command: str) -> ActionResult:
        from .defender import _new_id, _now

        problem = await self.precheck(ops, host)
        if problem is not None:
            return await self._fail(run_id, host, problem)
        # Ein Lauf, der erst nach der Wartezeit fertig wurde, hat keine Freigabe mehr zum Aufräumen; das macht dieser.
        await self._cleanup(ops, host, run_id)

        name = snapshot_name(_now())
        # Der Name steht schon jetzt in der Zeile: Nach einem Neustart lässt sich ein doch fertiger Snapshot zuordnen.
        await self._set(run_id, status="snapshotting", snapshot=name)
        made = await ops.snapshot_and_wait(host, name, SNAPSHOT_TIMEOUT_S)
        await self._audit(host, run_id, "snapshot", made.success, f"Snapshot {name}")
        if not made.success:
            listed = await self._listed(ops, host, name)
            hint = SNAPSHOT_LEFT if listed else SNAPSHOT_STRAY
            return await self._fail(run_id, host, SNAPSHOT_FAILED + hint.format(snapshot=name),
                                    snapshot=name if listed else None)

        mode = str(payload["mode"])
        update_run_id = _new_id("upd")
        await self._set(run_id, status="updating", update_run_id=update_run_id)
        plan = up.upgrade_args(payload["manager"], mode, payload["packages"], dist_upgrade=payload.get("dist_upgrade", False))
        result, output, exit_code = await self._updates.execute_run(
            update_run_id, host, mode, command=command, plan=plan, held=HOLD,
        )
        if result.timed_out:
            self._follow(run_id)
            return ActionResult(success=False, exit_code=exit_code, error=result.public)
        if not result.ok:
            return await self._fail(run_id, host, UPDATE_FAILED.format(snapshot=name), upgraded=result.upgraded,
                                    exit_code=exit_code)

        await self._set(run_id, status="checking", upgraded=result.upgraded)
        problem = await self._post_update_problem(ops, host)
        if problem:
            return await self._fail(run_id, host, problem.format(snapshot=name), upgraded=result.upgraded)

        summary = f"{result.public} Snapshot vorher: {name}."
        await self._set(run_id, status="ok", summary=summary, finished_at=_now())
        await self._audit(host, run_id, "done", True, summary)
        await self._cleanup(ops, host, run_id)
        await self._broadcast(run_id, "ok")
        return ActionResult(success=True, exit_code=exit_code, output=output[-20000:] or summary,
                            detail={"run_id": run_id, "snapshot": name})

    async def _listed(self, ops: GuestOps, host: Host, name: str) -> bool:
        try:
            present = await ops.snapshots(host)
        except Exception:  # noqa: BLE001 - nicht lesbar heißt: nicht bestätigt
            _log.exception("shield_guest_snapshots_failed host=%s", host.id)
            return False
        return not isinstance(present, GuestReadError) and name in {snap.name for snap in present}

    async def _post_update_problem(self, ops: GuestOps | None, host: Host | None) -> str | None:
        if host is None or ops is None:
            return UNKNOWN_AFTER
        try:
            info = await ops.guest_info(host)
        except Exception:  # noqa: BLE001 - nicht lesbar heißt: nicht bestätigt
            _log.exception("shield_guest_check_failed host=%s", host.id)
            return UNKNOWN_AFTER
        if info is None or info.power not in ("running", "stopped", "paused"):
            return UNKNOWN_AFTER
        return None if info.power == "running" else STOPPED_AFTER

    async def _cleanup(self, ops: GuestOps, host: Host, run_id: str) -> None:
        """Löscht ältere Snapshots abgeschlossener Läufe dieses Gasts; Snapshots fehlgeschlagener Läufe bleiben."""
        try:
            async with self._ctx.db.session() as session:
                old = [
                    (row.id, row.snapshot) for row in (await session.execute(
                        select(GuestRunRecord).where(
                            GuestRunRecord.host_id == host.id, GuestRunRecord.status.in_(("ok", "rolled_back")),
                            GuestRunRecord.snapshot.is_not(None),
                        ).order_by(GuestRunRecord.started_at.desc(), GuestRunRecord.id.desc())
                    )).scalars()
                ][SNAPSHOT_KEEP:]
            if not old:
                return
            present = await ops.snapshots(host)
            if isinstance(present, GuestReadError):
                return
            names = {snap.name for snap in present}
            for old_id, name in old:
                if old_id == run_id or not name or not SNAPSHOT_RE.fullmatch(name):
                    continue
                if name in names:
                    gone = await ops.delete_snapshot(host, name)
                    await self._audit(host, run_id, "cleanup", gone.success, f"Alter Snapshot {name} gelöscht")
                    if not gone.success:
                        continue
                await self._set(old_id, snapshot=None)
        except Exception:  # noqa: BLE001 - das Update ist fertig, liegen gebliebene Snapshots räumt der nächste Lauf weg
            _log.exception("shield_guest_cleanup_failed run_id=%s", run_id)

    # --- Rückweg ---------------------------------------------------------------

    async def rollback(self, host: Host, req: ActionRequest) -> ActionResult:
        if host.id in self._claimed:
            return ActionResult(success=False, error=BUSY_MESSAGE)
        self._claimed.add(host.id)
        try:
            if not self._updates.hold(host.id, HOLD):
                return ActionResult(success=False, error=BUSY_MESSAGE)
            return await self._rollback(host, req)
        finally:
            self._updates.release(host.id, HOLD)
            self._claimed.discard(host.id)

    async def _rollback(self, host: Host, req: ActionRequest) -> ActionResult:
        from .defender import _now

        payload = req.payload
        run_id = payload.get("run_id")
        row = await self.get(run_id) if isinstance(run_id, str) else None
        if row is None:
            return ActionResult(success=False, error=STALE_MESSAGE)
        problem = await self.rollback_problem(row, host)
        if problem is not None:
            return ActionResult(success=False, error=problem)
        restore = "running" if row.was_running else "stopped"
        if payload.get("snapshot") != row.snapshot or payload.get("restore_power") != restore:
            return ActionResult(success=False, error=STALE_MESSAGE)
        if req.risk != Risk.HIGH:
            return ActionResult(success=False, error=RISK_TOO_LOW)
        if await self.active_run(host.id):
            return ActionResult(success=False, error=BUSY_MESSAGE)
        own = await self._updates.may_run_dashboard(host)
        if own is not False:
            return ActionResult(success=False, error=OWN_GUEST if own else OWN_UNKNOWN)
        ops = await self.ops()
        if ops is None:
            return ActionResult(success=False, error=NO_PROXMOX)
        name = str(row.snapshot)
        try:
            present = await ops.snapshots(host)
        except Exception:  # noqa: BLE001 - siehe `precheck`
            _log.exception("shield_guest_snapshots_failed host=%s", host.id)
            return ActionResult(success=False, error=UNREADABLE)
        if isinstance(present, GuestReadError):
            return ActionResult(success=False, error=UNREADABLE)
        if name not in {snap.name for snap in present}:
            return ActionResult(success=False, error=SNAPSHOT_GONE)
        done = await ops.rollback_and_restore(host, name, restore)
        await self._audit(host, row.id, "rollback", done.success, f"Zurückgesetzt auf Snapshot {name}")
        if done.success or done.rolled_back:
            try:
                await self._updates.forget_status(host, recheck=done.success and restore == "running")
            except Exception:  # noqa: BLE001 - der Gast ist zurückgesetzt, das bleibt das Ergebnis
                _log.exception("shield_guest_forget_status_failed host=%s", host.id)
        if not done.success:
            return ActionResult(success=False, error=ROLLBACK_FAILED)
        summary = f"Zurückgesetzt auf den Stand vor dem Update (Snapshot {name})."
        await self._set(row.id, status="rolled_back", summary=summary, finished_at=_now())
        await self._broadcast(row.id, "rolled_back")
        return ActionResult(success=True, output=summary, detail={"run_id": row.id, "snapshot": name})

    async def discard(self, host: Host, req: ActionRequest) -> ActionResult:
        if host.id in self._claimed:
            return ActionResult(success=False, error=BUSY_MESSAGE)
        self._claimed.add(host.id)
        try:
            if not self._updates.hold(host.id, HOLD):
                return ActionResult(success=False, error=BUSY_MESSAGE)
            return await self._discard(host, req)
        finally:
            self._updates.release(host.id, HOLD)
            self._claimed.discard(host.id)

    async def _discard(self, host: Host, req: ActionRequest) -> ActionResult:
        payload = req.payload
        run_id = payload.get("run_id")
        row = await self.get(run_id) if isinstance(run_id, str) else None
        if row is None:
            return ActionResult(success=False, error=STALE_MESSAGE)
        problem = await self.discard_problem(row, host)
        if problem is not None:
            return ActionResult(success=False, error=problem)
        if payload.get("snapshot") != row.snapshot:
            return ActionResult(success=False, error=STALE_MESSAGE)
        if below(req.risk, Risk.MEDIUM):
            return ActionResult(success=False, error=RISK_TOO_LOW)
        if await self.active_run(host.id):
            return ActionResult(success=False, error=BUSY_MESSAGE)
        ops = await self.ops()
        if ops is None:
            return ActionResult(success=False, error=NO_PROXMOX)
        name = str(row.snapshot)
        try:
            present = await ops.snapshots(host)
        except Exception:  # noqa: BLE001 - siehe `precheck`
            _log.exception("shield_guest_snapshots_failed host=%s", host.id)
            return ActionResult(success=False, error=UNREADABLE)
        if isinstance(present, GuestReadError):
            return ActionResult(success=False, error=UNREADABLE)
        if name in {snap.name for snap in present}:
            gone = await ops.delete_snapshot(host, name)
            await self._audit(host, row.id, "discard", gone.success, f"Snapshot {name} verworfen")
            if not gone.success:
                return ActionResult(success=False, error=DISCARD_FAILED)
        summary = f"Snapshot {name} verworfen. Zurücksetzen auf den Stand vor diesem Update geht nicht mehr."
        await self._set(row.id, snapshot=None, summary=summary)
        await self._broadcast(row.id, row.status)
        return ActionResult(success=True, output=summary, detail={"run_id": row.id})

    # --- Nach einem Neustart ---------------------------------------------------

    async def resume_interrupted(self) -> int:
        """Beim Start: offene Läufe abschließen. Lief das Einspielen schon, zählt dessen Ergebnis."""
        async with self._ctx.db.session() as session:
            rows = [(row.id, row.status, row.update_run_id, row.connection, row.node) for row in (await session.execute(
                select(GuestRunRecord).where(GuestRunRecord.status.in_(ACTIVE))
            )).scalars()]
        for run_id, state, update_run_id, connection, node in rows:
            if state == "updating" and update_run_id:
                # Das Einspielen kann noch laufen: Der Knoten bleibt belegt, bis sein Ergebnis da ist.
                turn = self._turn(connection, node)
                if not turn.locked():
                    await turn.acquire()
                    self._nodes[run_id] = turn
                self._follow(run_id)
            elif state == "checking":
                await self._close(run_id, "error", RESTARTED_UNKNOWN)
            elif state == "snapshotting":
                await self._close_snapshotting(run_id, RESTARTED)
            else:
                await self._close(run_id, "error", RESTARTED, snapshot=None)
        return len(rows)

    async def _close_snapshotting(self, run_id: str, text: str) -> None:
        """Ein angefangener Snapshot bleibt dem Lauf zugeordnet, wenn er bei Proxmox liegt."""
        row = await self.get(run_id)
        name = row.snapshot if row else None
        host = await self._ctx.hosts.get(row.host_id) if row else None
        ops = await self.ops()
        listed = bool(name and host is not None and ops is not None and await self._listed(ops, host, name))
        hint = SNAPSHOT_LEFT.format(snapshot=name) if listed else SNAPSHOT_STRAY.format(snapshot=name) if name else ""
        await self._close(run_id, "error", text + hint, snapshot=name if listed else None)

    def _follow(self, run_id: str) -> None:
        self._following.add(run_id)
        task = asyncio.ensure_future(self._follow_update(run_id))
        self._follows.add(task)

        def done(task: asyncio.Task[None]) -> None:
            self._follows.discard(task)
            self._following.discard(run_id)
            self._free_node(run_id)

        task.add_done_callback(done)

    async def _follow_update(self, run_id: str) -> None:
        """Wartet auf das Ergebnis des Einspiel-Laufs, den die Update-Zentrale selbst weiter abfragt.

        Fragt sie nach ihrer Wartezeit noch nach (`late_until`, auch über einen Neustart), ist ein Fehler nur vorläufig."""
        from .defender import _now

        row = None
        try:
            row = await self.get(run_id)
            if row is None or not row.update_run_id:
                return
            deadline = asyncio.get_running_loop().time() + FOLLOW_MAX_S
            while True:
                async with self._ctx.db.session() as session:
                    update = await session.get(UpdateRunRecord, row.update_run_id)
                    state = (update.status, update.upgraded) if update is not None else None
                    late = update is not None and update.late_until is not None and update.late_until > _now()
                    no_reply = update is not None and (update.error_kind == "no_reply" or update.late_until is not None)
                if state is None or (state[0] != "running" and not late and not self._updates.provisional(row.update_run_id)):
                    break
                if asyncio.get_running_loop().time() >= deadline:
                    await self._close(run_id, "error", FOLLOW_GAVE_UP.format(snapshot=row.snapshot))
                    return
                await asyncio.sleep(FOLLOW_INTERVAL_S)
            if state is None or state[0] != "ok":
                message = FOLLOW_GAVE_UP if no_reply else UPDATE_FAILED
                await self._close(run_id, "error", message.format(snapshot=row.snapshot),
                                  upgraded=state[1] if state else 0)
                return
            host = await self._ctx.hosts.get(row.host_id)
            ops = await self.ops()
            problem = await self._post_update_problem(ops, host)
            if problem:
                await self._close(run_id, "error", problem.format(snapshot=row.snapshot), upgraded=state[1])
                return
            await self._close(run_id, "ok", f"Updates eingespielt. Snapshot vorher: {row.snapshot}.", upgraded=state[1])
        except Exception:
            _log.exception("shield_guest_follow_failed run_id=%s", run_id)
            await self._close(run_id, "error", FOLLOW_GAVE_UP.format(snapshot=row.snapshot if row else "-"))

    # --- Helfer ----------------------------------------------------------------

    async def _set(self, run_id: str, **values: Any) -> None:
        async with self._ctx.db.session() as session:
            row = await session.get(GuestRunRecord, run_id)
            if row is not None:
                for key, value in values.items():
                    setattr(row, key, value)
        if "status" in values:
            await self._broadcast(run_id, values["status"])

    async def _close(self, run_id: str, state: str, summary: str, **values: Any) -> None:
        from .defender import _now

        await self._set(run_id, status=state, summary=summary, finished_at=_now(), **values)

    async def _fail(self, run_id: str, host: Host, summary: str, *, upgraded: int = 0,
                    exit_code: int | None = None, **values: Any) -> ActionResult:
        await self._close(run_id, "error", summary, upgraded=upgraded, **values)
        await self._audit(host, run_id, "done", False, summary)
        return ActionResult(success=False, exit_code=exit_code, error=summary, detail={"run_id": run_id})

    async def _audit(self, host: Host, run_id: str, step: str, ok: bool, text: str) -> None:
        try:
            await self._ctx.audit.log(
                action=(f"{EXT_ID}.guest_rollback" if step == "rollback" else f"{EXT_ID}.guest_discard" if step == "discard"
                        else f"{EXT_ID}.guest_update"),
                outcome="success" if ok else "failure", target_type="host", target_id=host.id,
                reason=f"{host.display_name or host.name}: {text}", detail={"run_id": run_id, "step": step},
                correlation_id=run_id,
            )
        except Exception:  # noqa: BLE001 - das Protokoll darf den Lauf nicht kippen
            _log.exception("shield_guest_audit_failed run_id=%s", run_id)

    async def _broadcast(self, run_id: str, state: str) -> None:
        try:
            await self._ctx.ws.broadcast("defender", {"guest_run": run_id, "status": state})
        except Exception:  # noqa: BLE001
            _log.exception("shield_guest_broadcast_failed run_id=%s", run_id)


class GuestRunExecutor:
    action_types = frozenset({ACTION_GUEST_UPGRADE, ACTION_GUEST_ROLLBACK, ACTION_GUEST_DISCARD})

    def __init__(self, ctx: ExtensionContext, runs: GuestRuns) -> None:
        self._ctx = ctx
        self._runs = runs

    async def execute(self, req: ActionRequest) -> ActionResult:
        host = await self._ctx.hosts.get(req.host_ref) if req.host_ref else None
        if host is None:
            return ActionResult(success=False, error="Server nicht gefunden.")
        if req.action_type == ACTION_GUEST_ROLLBACK:
            return await self._runs.rollback(host, req)
        if req.action_type == ACTION_GUEST_DISCARD:
            return await self._runs.discard(host, req)
        return await self._runs.upgrade(host, req)

    async def dry_run(self, req: ActionRequest) -> DryRunReport | None:
        return DryRunReport(would_change=True, summary=req.reason or "Gast-Update")


class _GuestUpgradeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["all", "security"] = "all"


def build_routers(ctx: ExtensionContext, runs: GuestRuns, updates: UpdateCenter, commands: ActionCommands) -> tuple[APIRouter, APIRouter]:
    read = APIRouter(prefix="/defender/guests")
    manage = APIRouter(prefix="/defender/guests")
    errors = {code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}} for code in (404, 409)}
    execute = [Depends(ctx.api.require_permission("hosts.execute"))]
    may_execute = _granted(ctx.api.require_permission("hosts.execute"))

    def _conflict(text: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=text)

    async def _guest(host_id: str) -> Any:
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Server.")
        return host

    @read.get("/runs")
    async def guest_runs(show_output: bool = Depends(may_execute)) -> dict:
        return {"runs": await runs.list(show_output=show_output)}

    @manage.post("/{host_id}/upgrade", dependencies=execute, responses=errors)
    async def guest_upgrade(host_id: str, payload: _GuestUpgradeIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        """Schlägt für genau diesen Gast ein Update mit Snapshot vorher vor."""
        host = await _guest(host_id)
        problem = target_problem(host)
        if problem is not None:
            raise _conflict(problem)
        ops = await runs.ops()
        if ops is None:
            raise _conflict(NO_PROXMOX)
        if updates.busy(host.id) or await runs.active_run(host.id):
            raise _conflict(RUN_ACTIVE)
        problem = await runs.pending(host.id)
        if problem is not None:
            raise _conflict(problem)
        problem = await runs.precheck(ops, host)
        if problem is not None:
            raise _conflict(problem)
        try:
            manager, packages = await updates.plan(host, payload.mode)
            fields: dict[str, Any] = {"mode": payload.mode, "manager": manager, "packages": packages}
            risk = Risk.MEDIUM
            if up.wants_dist_upgrade(await ctx.settings.get(), manager, payload.mode):
                fields["dist_upgrade"] = True
                risk = Risk.HIGH
            command = await commands.build(ACTION_UPGRADE, host, fields)
        except ValueError as exc:
            raise _conflict(str(exc)) from exc
        name = host.display_name or host.name
        reason = f"{up.MODE_LABEL[payload.mode]} auf dem Gast {name} mit Snapshot vorher. {CHAIN}"
        if fields.get("dist_upgrade"):
            reason += " Auf Proxmox läuft das als dist-upgrade."
        decision = await ctx.actions.propose(ActionRequest(
            action_type=ACTION_GUEST_UPGRADE, host_ref=host.id, payload={**fields, "command": command}, risk=risk,
            proposed_by=actor, reason=reason,
        ), wait_s=REQUEST_WAIT_S)
        return {"action_id": decision.action_id, "status": decision.status.value, "risk": risk.value}

    @manage.post("/runs/{run_id}/rollback", dependencies=execute, responses=errors)
    async def guest_rollback(run_id: str, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        """Schlägt vor, den Gast auf den Snapshot dieses Laufs zurückzusetzen."""
        row = await runs.get(run_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Lauf.")
        host = await _guest(row.host_id)
        problem = await runs.rollback_problem(row, host)
        if problem is not None:
            raise _conflict(problem)
        if await runs.ops() is None:
            raise _conflict(NO_PROXMOX)
        decision = await ctx.actions.propose(ActionRequest(
            action_type=ACTION_GUEST_ROLLBACK, host_ref=host.id,
            payload={"run_id": row.id, "snapshot": row.snapshot, "restore_power": "running" if row.was_running else "stopped"},
            risk=Risk.HIGH, proposed_by=actor,
            reason=f"Gast {host.display_name or host.name} auf den Snapshot {row.snapshot} zurücksetzen. {ROLLBACK_CONFIRM}",
        ), wait_s=REQUEST_WAIT_S)
        return {"action_id": decision.action_id, "status": decision.status.value, "risk": Risk.HIGH.value}

    @manage.post("/runs/{run_id}/discard", dependencies=execute, responses=errors)
    async def guest_discard(run_id: str, actor: Actor = Depends(ctx.api.current_actor)) -> dict:
        """Schlägt vor, den Snapshot eines fehlgeschlagenen Laufs zu löschen, statt den Gast zurückzusetzen."""
        row = await runs.get(run_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Lauf.")
        host = await _guest(row.host_id)
        problem = await runs.discard_problem(row, host)
        if problem is not None:
            raise _conflict(problem)
        if await runs.ops() is None:
            raise _conflict(NO_PROXMOX)
        decision = await ctx.actions.propose(ActionRequest(
            action_type=ACTION_GUEST_DISCARD, host_ref=host.id, payload={"run_id": row.id, "snapshot": row.snapshot},
            risk=Risk.MEDIUM, proposed_by=actor,
            reason=f"Snapshot {row.snapshot} des Gasts {host.display_name or host.name} verwerfen. {DISCARD_CONFIRM}",
        ), wait_s=REQUEST_WAIT_S)
        return {"action_id": decision.action_id, "status": decision.status.value, "risk": Risk.MEDIUM.value}

    return read, manage
