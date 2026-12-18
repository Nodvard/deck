"""Ungeplante Neustarts anhand der Startzeit aus den Laufzeit-Messwerten."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..core import demo_seed, maintenance
from ..db.session import session_scope
from ..models import Action, AuditEntry, Host, HostMerge, Notification
from . import metrics_alerts, notifications, settings

logger = logging.getLogger("nodvard_deck.reboots")

KEY_ENABLED = "hosts.reboots.enabled"
KEY_SEVERITY = "hosts.reboots.severity"
KEY_STATE = "hosts.reboots.state"
DEFAULT_ENABLED = True
DEFAULT_SEVERITY = "warning"
START_TOLERANCE_S = 30
STABLE_S = 120
ACTION_WAIT_S = 15 * 60
PLANNED_REBOOT_AT = "planned_reboot_at"
POWER_ACTIONS = {
    "vm.start", "vm.reboot", "vm.reset", "vm.snapshot_rollback",
    "node.reboot", "nexus_soc.reboot", "nexus_soc.guest_rollback",
}


async def _expected(
    session: AsyncSession, host: Host, boot: datetime, used: dict[str, float],
) -> tuple[str, float] | None:
    aliases = await session.scalars(select(HostMerge.source_id).where(HostMerge.host_id == host.id))
    own_ids = [host.id, *aliases]
    target = Action.host_id.in_(own_ids)
    parent_ref = (host.host_metadata or {}).get("parent_ref")
    if host.provider_ext_id and isinstance(parent_ref, str) and parent_ref:
        parent = await session.scalar(select(Host.id).where(
            Host.provider_ext_id == host.provider_ext_id, Host.provider_ref == parent_ref,
        ))
        if parent is not None:
            parent_aliases = select(HostMerge.source_id).where(HostMerge.host_id == parent)
            # Über die Server-Seite ausgelöst legt der Kern die Aktion an (ext_id "core"); ausgeführt hat sie der Anbieter.
            by_provider = or_(Action.ext_id == host.provider_ext_id, (
                (Action.ext_id == "core")
                & (Action.gate_decision["executor_ext_id"].as_string() == host.provider_ext_id)
            ))
            target = or_(target, (
                (Action.action_type == "node.reboot") & by_provider
                & or_(Action.host_id == parent, Action.host_id.in_(parent_aliases))
            ))
    earliest = boot - timedelta(seconds=ACTION_WAIT_S)
    latest = boot + timedelta(seconds=START_TOLERANCE_S)
    actions = (await session.execute(select(Action).where(
        target, Action.action_type.in_(POWER_ACTIONS),
        Action.executed_at.between(earliest, latest),
        Action.status.in_(["executing", "succeeded", "failed"]),
    ).order_by(Action.executed_at.desc()))).scalars()
    match = None
    for action in actions:
        pending = ((action.result or {}).get("detail") or {}).get("outcome_pending") is True
        if action.id not in used and (action.status != "failed" or pending):
            when = action.executed_at.timestamp()
            if match is None:
                match = (action.id, when)
            # Ein Knoten-Neustart ist mit dem ersten passenden Start dieses Gasts abgegolten.
            if action.host_id not in own_ids and action.executed_at <= boot:
                used[action.id] = when
    confirmed_at = AuditEntry.detail[PLANNED_REBOOT_AT].as_float()
    confirmation = (await session.execute(select(AuditEntry.id, confirmed_at).where(
        AuditEntry.actor_type == "extension", AuditEntry.outcome == "success", AuditEntry.target_type == "host",
        AuditEntry.target_id.in_(own_ids), AuditEntry.ts >= earliest,
        confirmed_at.between(match[1] if match else earliest.timestamp(), latest.timestamp()),
    ).order_by(confirmed_at.desc()))).all()
    for audit_id, when in confirmation:
        key = f"audit:{audit_id}"
        if key not in used:
            return key, when
    return match


async def _prepare(
    session: AsyncSession, host: Host, *, recover: bool, severity: str, muted: bool,
) -> notifications.PreparedDelivery:
    name = host.display_name or host.name
    title = f"{name} läuft nach dem Neustart stabil" if recover else f"Ungeplanter Neustart von {name}"
    body = (
        "Die Laufzeit ist seit mindestens zwei Minuten ohne weiteren Neustart gestiegen."
        if recover else
        "Die Startzeit hat sich geändert. Für diesen Neustart gab es kein Wartungsfenster und keine passende Aktion von Deck. "
        "Prüfe die Systemprotokolle des Servers, um den Grund zu finden."
    )
    return await notifications.prepare_delivery(
        session, title=title, body=body, severity="info" if recover else severity,
        correlation_id=f"host-reboot:{host.id}",
        payload={"notification_type": "host.reboot", "host_id": host.id, "path": f"/hosts/{host.id}", "recovered": recover},
        suppressed=muted,
    )


def _valid_time(value: object, now: int) -> bool:
    return type(value) in (int, float) and 0 < value <= now


def _boot_changed(entry: dict, now: int, started: float, uptime: float | None, *, exact: bool, host_uptime: bool) -> bool:
    was_exact = entry.get("exact", False)
    if not host_uptime and exact != was_exact:
        return False
    previous_uptime = entry.get("uptime")
    if uptime is None:
        return started > entry["started"] and started >= entry["seen"]
    uptime_dropped = previous_uptime is not None and uptime < previous_uptime - 2
    boot_since_sample = uptime <= now - entry["seen"] - 2
    if exact and was_exact:
        # Bei einer Uhrkorrektur kann btime springen, während die Laufzeit weiter steigt.
        return started != entry["started"] and (uptime_dropped or boot_since_sample)
    if exact or was_exact:
        return uptime_dropped or boot_since_sample
    return started > entry["started"] + START_TOLERANCE_S or uptime_dropped or (host_uptime and boot_since_sample)


def _recovery(row: Notification) -> bool:
    return row.payload.get("recovered", row.title.endswith(" läuft nach dem Neustart stabil"))


def _stable(entry: dict) -> bool:
    return entry["seen"] - entry["stable_since"] >= STABLE_S


async def suppress_recovery(session: AsyncSession, row: Notification, *, heard: bool = False) -> bool:
    if not _recovery(row):
        return False
    state = await settings.get_global(session, KEY_STATE, {}) or {}
    entry = state.get(row.payload["host_id"], {})
    return (
        not entry
        or not (heard or entry.get("heard") or entry.get("ok_pending"))
        or not _stable(entry)
        or ("recovered" in row.payload and entry.get("recovery_id") != row.id)
    )


async def record_delivery(session: AsyncSession, row: Notification, *, suppressed: bool, heard: bool = False) -> None:
    state = await settings.get_global(session, KEY_STATE, {}) or {}
    host_id = row.payload["host_id"]
    if host_id not in state:
        return
    entry = dict(state[host_id])
    if not _recovery(row):
        entry["heard"] = entry.get("heard", False) or not suppressed
    elif entry.get("recovery_id") == row.id or "recovered" not in row.payload:
        if suppressed and (heard or entry.get("heard") or entry.get("ok_pending")):
            entry.update(ok_pending=True, recovery_id=row.id)
        else:
            entry.update(heard=False, ok_pending=False)
            entry.pop("recovery_id", None)
    await settings.set_global(session, KEY_STATE, {**state, host_id: entry})


async def _pending_recovery(session: AsyncSession, host_id: str, entry: dict) -> Notification | None:
    if notice_id := entry.get("recovery_id"):
        return await session.get(Notification, notice_id)
    # Gespeicherte Entwarnungen ohne ID im Überwachungszustand.
    return await session.scalar(select(Notification).where(
        Notification.correlation_id == f"host-reboot:{host_id}",
        Notification.title.endswith(" läuft nach dem Neustart stabil"),
    ).order_by(Notification.ts.desc(), Notification.id.desc()).limit(1))


async def observe(
    samples: dict[str, tuple[int, float | None]], *, boot_times: dict[str, float] | None = None,
    interval_s: int | None = None, ssh_samples: set[str] | None = None,
) -> bool:
    if not samples:
        return False
    boot_times = boot_times or {}
    ssh_samples = ssh_samples or set()
    # Wie bei Messwertwarnungen sind kurze Lücken zwischen gültigen Stichproben möglich.
    max_gap = 4 * (interval_s if interval_s is not None else get_settings().metrics_interval_s)
    async with session_scope() as session:
        enabled = await settings.get_global(session, KEY_ENABLED, DEFAULT_ENABLED) is not False
        severity = await settings.get_global(session, KEY_SEVERITY, DEFAULT_SEVERITY)
        if severity not in {"info", "warning", "critical"}:
            severity = DEFAULT_SEVERITY
        state = dict(await settings.get_global(session, KEY_STATE, {}) or {})
        hosts = list((await session.execute(select(Host).where(Host.enabled.is_(True)))).scalars())
        known = {h.id for h in hosts}
        state = {key: value for key, value in state.items() if key in known}
        demo_ids = await demo_seed.still_demo_host_ids(session)
        deliveries = []
        for host in hosts:
            if host.id not in samples or host.id in demo_ids or (host.os_family != "linux" and not host.provider_ext_id):
                continue
            now, uptime = samples[host.id]
            uptime = uptime if _valid_time(uptime, now) else None
            started = boot_times.get(host.id)
            exact = _valid_time(started, now)
            if not exact:
                if uptime is None:
                    continue
                started = now - uptime
            if not _valid_time(started, now):
                continue
            try:
                boot = datetime.fromtimestamp(started, UTC)
            except (OverflowError, OSError, ValueError):
                continue
            entry = dict(state.get(host.id) or {})
            if entry and now <= entry["seen"]:
                continue
            if entry and not _valid_time(entry.get("started"), entry["seen"]):
                entry = {}
            ssh = host.id in ssh_samples
            was_exact = entry.get("exact", False)
            same_source = ssh == entry.get("ssh", ssh and was_exact)
            # Auf dem Hypervisor beziehen sich SSH und Anbieter auf denselben Systemstart.
            node_switch = not same_source and host.kind == "hypervisor"
            changed = bool(entry) and (same_source or node_switch) and _boot_changed(
                entry, now, started, uptime, exact=exact, host_uptime=ssh or node_switch,
            )
            notice = None
            if changed:
                used = dict(entry.get("actions") or {})
                if previous := entry.pop("action", None):
                    used[previous] = entry["started"] + START_TOLERANCE_S
                used = {key: when for key, when in used.items() if when >= started - ACTION_WAIT_S}
                action = await _expected(session, host, boot, used)
                if action:
                    used[action[0]] = action[1]
                in_window = host.status == "maintenance" or await maintenance.is_in_window(
                    session, host_id=host.id, at=boot,
                )
                if enabled and not action and not in_window:
                    notice = False
                    entry.update(alerting=True, ok_pending=False)
                    entry.pop("recovery_id", None)
                entry.update(started=started, stable_since=now, actions=used)
            elif not entry:
                entry = {"started": started, "stable_since": now}
            elif now - entry["seen"] > max_gap:
                entry["stable_since"] = now
            elif entry.get("alerting") and now - entry["stable_since"] >= STABLE_S:
                notice = True
                entry["alerting"] = False
            if exact or not same_source or was_exact:
                entry["started"] = started
            entry.update(seen=now, uptime=uptime, exact=exact, ssh=ssh)
            state[host.id] = entry
            if notice is not None:
                muted = await notifications.would_suppress(session, {"host_id": host.id})
                delivery = await _prepare(session, host, recover=notice, severity=severity, muted=muted)
                if notice:
                    entry["recovery_id"] = delivery.row.id
                deliveries.append(delivery)
            elif entry.get("ok_pending") and _stable(entry) and not await notifications.would_suppress(
                session, {"host_id": host.id},
            ):
                row = await _pending_recovery(session, host.id, entry)
                entry["ok_pending"] = False
                if row is not None:
                    entry.update(recovery_id=row.id, heard=True)
                    deliveries.append(notifications.PreparedDelivery(row, False, {}, reused=True))
                else:
                    entry.pop("recovery_id", None)
                    entry["heard"] = False
        await settings.set_global(session, KEY_STATE, state)
        return await metrics_alerts.enqueue_deliveries(session, deliveries)


async def check(
    samples: dict[str, tuple[int, float | None]], *, boot_times: dict[str, float] | None = None,
    interval_s: int | None = None, ssh_samples: set[str] | None = None,
) -> bool:
    try:
        return await observe(samples, boot_times=boot_times, interval_s=interval_s, ssh_samples=ssh_samples)
    except Exception:
        logger.exception("reboot_check_failed")
        return False
