"""Meldungen, wenn die Messwerte eines Servers ausbleiben."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import demo_seed
from ..db.session import release_connection
from ..models import Host, Notification
from . import notification_types, notifications, settings

logger = logging.getLogger(__name__)

KEY_ENABLED = "hosts.metrics_alerts.enabled"
KEY_MINUTES = "hosts.metrics_alerts.timeout_minutes"
KEY_STATE = "hosts.metrics_alerts.state"
KEY_DELIVERIES = "hosts.metrics_alerts.pending_deliveries"
DEFAULT_ENABLED = True
DEFAULT_MINUTES = 5
MIN_MINUTES = 1
MAX_MINUTES = 60
_POWER_STATES = ("running", "stopped", "paused")
_ALERT_KINDS = ("host.metrics_missing", "host.metrics_recovered")
_REBOOT_KIND = "host.reboot"


def _valid_timestamp(value: object) -> bool:
    return type(value) in (int, float) and float("-inf") < value < float("inf")


async def _load_state(session: AsyncSession) -> dict[str, dict[str, Any]]:
    stored = await settings.get_global(session, KEY_STATE, {})
    if not isinstance(stored, dict):
        logger.warning("Ungültiger gespeicherter Messwertalarmzustand")
        return {}
    state = {}
    for key, entry in stored.items():
        if (
            not isinstance(entry, dict)
            or ("since" not in entry and "power_state" not in entry)
            or any(type(entry[k]) is not int for k in ("since", "last_success") if k in entry)
            or any(type(entry[k]) is not bool for k in ("alerting", "muted", "heard", "ok_pending") if k in entry)
            or ("notification_id" in entry and not isinstance(entry["notification_id"], str))
            or (("power_state" in entry or "power_observed_at" in entry) and (
                entry.get("power_state") not in _POWER_STATES or not _valid_timestamp(entry.get("power_observed_at"))
            ))
        ):
            logger.warning("Ungültiger gespeicherter Eintrag im Messwertalarmzustand")
            continue
        state[key] = dict(entry)
    return state


def _power_state(
    entry: dict[str, Any], metadata: dict[str, Any], observed: tuple[str, float] | None,
) -> str | None:
    if observed is not None:
        power, observed_at = observed
        if power in _POWER_STATES and _valid_timestamp(observed_at) and observed_at >= entry.get(
            "power_observed_at", float("-inf"),
        ):
            entry.update(power_state=power, power_observed_at=observed_at)
    discovered_at = metadata.get("guest_state_observed_at")
    discovered = metadata.get("power_state")
    if "power_state" not in entry or (
        discovered in _POWER_STATES and _valid_timestamp(discovered_at) and discovered_at > entry["power_observed_at"]
    ):
        return discovered
    return entry["power_state"]


async def check(
    session: AsyncSession, host_ids: set[str], successes: dict[str, int], now: int, *,
    power_states: dict[str, tuple[str, float]] | None = None,
) -> bool:
    enabled = await settings.get_global(session, KEY_ENABLED, DEFAULT_ENABLED)
    minutes = await settings.get_global(session, KEY_MINUTES, DEFAULT_MINUTES)
    if not isinstance(minutes, int) or isinstance(minutes, bool) or not MIN_MINUTES <= minutes <= MAX_MINUTES:
        minutes = DEFAULT_MINUTES
    state = await _load_state(session)
    hosts = (await session.execute(select(Host))).scalars().all()
    known = {host.id for host in hosts}
    state = {key: value for key, value in state.items() if key in known}
    demo_ids = await demo_seed.still_demo_host_ids(session)
    power_states = power_states or {}
    deliveries = []
    for host in hosts:
        metadata = host.host_metadata or {}
        entry = state.get(host.id, {})
        power_state = _power_state(entry, metadata, power_states.get(host.id))
        if (
            host.id not in host_ids or not host.enabled or host.status == "maintenance" or host.id in demo_ids
            or metadata.get("gone_since")
        ):
            if not (entry.get("alerting") or entry.get("ok_pending") or entry.get("notification_id")):
                state.pop(host.id, None)
            continue
        if power_state in ("stopped", "paused"):
            if not (entry.get("alerting") or entry.get("ok_pending") or entry.get("notification_id")):
                entry.pop("since", None)
                entry.pop("last_success", None)
            if "since" in entry or "power_state" in entry:
                state[host.id] = entry
            else:
                state.pop(host.id, None)
            continue
        state[host.id] = entry
        entry.setdefault("since", now)
        success = host.id in successes
        if success:
            entry["last_success"] = successes[host.id]
        overdue = not success and now - entry.get("last_success", entry["since"]) > minutes * 60
        payload = {"host_id": host.id, "path": f"/hosts/{host.id}"}
        muted = await notifications.would_suppress(session, payload)
        if success and not muted and (entry.get("alerting") or entry.get("ok_pending")):
            sampled_at = datetime.fromtimestamp(successes[host.id], UTC)
            muted = await notifications.would_suppress(session, payload, at=sampled_at)
        if entry.get("alerting") and success:
            entry.update(alerting=False, muted=False)
            delivery = await _prepare(session, host, payload, muted=muted, recovered=True)
        elif (
            entry.get("ok_pending") and not entry.get("alerting") and not entry.get("notification_id")
            and success and not muted
        ):
            delivery = await _prepare(session, host, payload, muted=False, recovered=True, late=True)
        elif enabled is not False and overdue and (
            not entry.get("alerting") or (entry.get("muted") and not muted and not entry.get("notification_id"))
        ):
            late = bool(entry.get("alerting"))
            entry.update(alerting=True, muted=muted)
            delivery = await _prepare(session, host, payload, muted=muted, recovered=False, late=late, minutes=minutes)
        else:
            if enabled is False and not entry.get("alerting") and not entry.get("ok_pending"):
                entry["since"] = now
                entry.pop("last_success", None)
            continue
        entry["notification_id"] = delivery.row.id
        deliveries.append(delivery)
    await settings.set_global(session, KEY_STATE, state)
    return await enqueue_deliveries(session, deliveries)


async def enqueue_deliveries(session: AsyncSession, deliveries: list[notifications.PreparedDelivery]) -> bool:
    if not deliveries:
        return False
    pending = await settings.get_global(session, KEY_DELIVERIES, [])
    if not isinstance(pending, list):
        pending = [pending]
    jobs = [{
        "id": delivery.row.id, "host_id": delivery.row.payload["host_id"], "suppressed": delivery.suppressed,
        "message": _snapshot(delivery.row), "reused": delivery.reused,
    } for delivery in deliveries]
    await settings.set_global(session, KEY_DELIVERIES, pending + jobs)
    return True


def _valid_message(message: Any, host_id: str) -> bool:
    return (
        isinstance(message, dict)
        and all(isinstance(message.get(key), str) for key in ("title", "body"))
        and message.get("severity") in ("info", "warning", "critical")
        and (message.get("correlation_id") is None or isinstance(message["correlation_id"], str))
        and isinstance(message.get("payload"), dict)
        and message["payload"].get("host_id") == host_id
        and message["payload"].get("notification_type") in (*_ALERT_KINDS, _REBOOT_KIND)
    )


def _valid_job(job: Any) -> bool:
    return (
        isinstance(job, dict)
        and isinstance(job.get("id"), str) and bool(job["id"])
        and isinstance(job.get("host_id"), str) and bool(job["host_id"])
        and type(job.get("suppressed")) is bool
        and ("message" not in job or _valid_message(job["message"], job["host_id"]))
    )


def _completed(job: dict[str, Any]) -> dict[str, notifications.DeliveryOutcome]:
    stored = job.get("completed", {})
    if not isinstance(stored, dict):
        logger.warning("Ungültige gespeicherte Zustellbestätigungen für Messwertmeldungen")
        return {}
    completed = {}
    for key, outcome in stored.items():
        if (
            not isinstance(outcome, (list, tuple)) or len(outcome) != 3 or not isinstance(outcome[0], str)
            or outcome[1] not in ("sent", "skipped", "failed", "suppressed")
            or (outcome[2] is not None and not isinstance(outcome[2], str))
        ):
            logger.warning("Ungültige gespeicherte Zustellbestätigung für eine Messwertmeldung")
            continue
        completed[key] = (outcome[0], outcome[1], outcome[2])
    return completed


async def _load_pending(session: AsyncSession) -> list[dict[str, Any]]:
    stored = await settings.get_global(session, KEY_DELIVERIES, [])
    pending = [job for job in stored if _valid_job(job)] if isinstance(stored, list) else []
    if pending != stored:
        logger.warning("Ungültige Versandaufträge für Messwertmeldungen übersprungen")
        await settings.set_global(session, KEY_DELIVERIES, pending)
        state = await _load_state(session)
        waiting = {job["id"] for job in pending}
        for entry in state.values():
            if entry.get("notification_id") and entry["notification_id"] not in waiting:
                entry.pop("notification_id")
                if entry.get("alerting"):
                    entry["muted"] = True
                elif entry.get("heard"):
                    entry["ok_pending"] = True
        await settings.set_global(session, KEY_STATE, state)
    return pending


async def deliver_next(session: AsyncSession, lock: asyncio.Lock) -> bool:
    """Stellt den ältesten offenen Auftrag zu und entfernt ihn mit dem Zustellprotokoll."""
    from . import reboots

    async with lock:
        pending = await _load_pending(session)
        if not pending:
            await release_connection(session)
            return False
        job = pending[0]
        if "message" in job:
            message = job["message"]
            row = Notification(
                id=job["id"], title=message["title"], body=message["body"], severity=message["severity"],
                correlation_id=message.get("correlation_id"), payload=message["payload"],
            )
        else:
            row = await session.get(Notification, job["id"])
            if row is not None and _valid_message(_snapshot(row), job["host_id"]):
                job = {**job, "message": _snapshot(row)}
                await settings.set_global(session, KEY_DELIVERIES, [job, *pending[1:]])
            else:
                row = None
        await release_connection(session)

    completed = _completed(job)
    reboot = row is not None and row.payload.get("notification_type") == _REBOOT_KIND
    # Ältere Aufträge haben die Entscheidung für die Entwarnung bereits im Auftrag gespeichert.
    heard = reboot and "recovered" not in row.payload and not job["suppressed"]

    async def current_policy() -> tuple[bool, dict[str, Any]]:
        async with lock:
            suppressed = job["suppressed"] or await notifications.would_suppress(session, row.payload)
            if reboot and not suppressed:
                suppressed = await reboots.suppress_recovery(session, row, heard=heard)
            preferences = await settings.get_global(session, notification_types.SETTING_KEY, {})
            await release_connection(session)
        return suppressed, preferences if isinstance(preferences, dict) else {}

    async def checkpoint(channel_key: str, outcome: notifications.DeliveryOutcome) -> None:
        async with lock:
            pending = await settings.get_global(session, KEY_DELIVERIES, [])
            updated = {**completed, channel_key: outcome}
            head = {**pending[0], "completed": updated}
            await settings.set_global(session, KEY_DELIVERIES, [head, *pending[1:]])
            await session.commit()
            completed[channel_key] = outcome

    @asynccontextmanager
    async def finalize(suppressed: bool) -> AsyncIterator[None]:
        # Auftrag, Alarmzustand und Zustellprotokoll werden gemeinsam abgeschlossen.
        async with lock:
            if reboot:
                await reboots.record_delivery(session, row, suppressed=suppressed, heard=heard)
            else:
                state = await _load_state(session)
                host_id = job["host_id"]
                if host_id in state:
                    entry = dict(state[host_id])
                    _record_decision(entry, job["id"], row, suppressed)
                    await settings.set_global(session, KEY_STATE, {**state, host_id: entry})
            pending = await settings.get_global(session, KEY_DELIVERIES, [])
            await settings.set_global(session, KEY_DELIVERIES, pending[1:])
            yield

    if row is None:
        async with finalize(job["suppressed"]):
            await session.commit()
    else:
        delivery = notifications.PreparedDelivery(row, job["suppressed"], {}, reused=job.get("reused") is True)
        await notifications.dispatch(
            session, delivery, finalize=finalize, completed=completed, checkpoint=checkpoint, current_policy=current_policy,
        )
    return True


def _snapshot(row: Notification) -> dict[str, Any]:
    return {
        "title": row.title, "body": row.body, "severity": row.severity,
        "correlation_id": row.correlation_id, "payload": row.payload,
    }


def _record_decision(entry: dict[str, Any], notification_id: str, row: Notification | None, suppressed: bool) -> None:
    # Ob ein Alarm hörbar war, ergibt sich aus der Reihenfolge der Zustellentscheidungen.
    latest = entry.get("notification_id") == notification_id
    if latest:
        entry.pop("notification_id")
    if row is None:
        return
    if row.payload["notification_type"] == "host.metrics_missing":
        if latest:
            entry["muted"] = suppressed
        entry["heard"] = not suppressed or entry.get("heard", False)
    elif suppressed:
        entry["ok_pending"] = entry.get("ok_pending", False) or entry.get("heard", False)
    else:
        entry.update(heard=False, ok_pending=False)


async def _prepare(
    session: AsyncSession, host: Host, payload: dict[str, Any], *,
    muted: bool, recovered: bool, late: bool = False, minutes: int = DEFAULT_MINUTES,
) -> notifications.PreparedDelivery:
    name = host.display_name or host.name
    if recovered:
        title = f"Server {name}: Messwerte kommen wieder"
        body = "Deck erhält wieder Messwerte von diesem Server."
    else:
        title = f"Server {name}: keine Messwerte"
        duration = "einer Minute" if minutes == 1 else f"{minutes} Minuten"
        body = (
            f"Seit mehr als {duration} erhält Deck keine Messwerte von diesem Server. "
            "Prüfe den Zugang und die Messung. Auch ein offener SSH-Port reicht dafür nicht aus."
        )
    if late:
        body += " Die Meldung wird nach dem Wartungsfenster nachgeholt."
    return await notifications.prepare_delivery(
        session, title=title, body=body, severity="info" if recovered else "warning",
        correlation_id=f"host-metrics:{host.id}", suppressed=muted,
        payload={**payload, "notification_type": "host.metrics_recovered" if recovered else "host.metrics_missing"},
    )
