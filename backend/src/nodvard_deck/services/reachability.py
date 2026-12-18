"""Regelmäßige Port- und Ping-Prüfung mit Meldungen bei Wechseln."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from nodvard_sdk.capabilities import HostReachabilityProvider
from nodvard_sdk.types import Event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import demo_seed
from ..db import utcnow
from ..db.session import release_connection, session_scope
from ..ext.runtime import get_extension_runtime
from ..models import Host, Notification
from . import icmp, notification_types
from . import jobs as jobs_service
from . import notifications as notifications_service
from . import settings as settings_service
from .hosts import host_to_sdk

logger = logging.getLogger("nodvard_deck.reachability")

JOB_KEY = "host-reachability"
JOB_NAME = "Erreichbarkeit der Server"

KEY_ENABLED = "hosts.reachability.enabled"
KEY_INTERVAL = "hosts.reachability.interval_minutes"
KEY_STATE = "hosts.reachability.state"
"""Interner Merker (Host-ID -> {"muted": bool}), damit ein Neustart weder eine Meldungsflut noch eine verlorene
Entwarnung bringt."""

DEFAULT_ENABLED = True
KEY_PING_ENABLED = "hosts.reachability.ping_enabled"
KEY_LOSS_PERCENT = "hosts.reachability.loss_percent"
KEY_PING_STATE = "hosts.reachability.ping_state"
DEFAULT_LOSS_PERCENT = 25
DEFAULT_INTERVAL_MINUTES = 2
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 60

CONNECT_TIMEOUT_S = 3.0
MAX_PARALLEL = 10
# "Nicht erreichbar" gilt erst nach so vielen Fehlschlägen hintereinander, "erreichbar" sofort.
FAILS_BEFORE_DOWN = 2
KEEP_RUNS = timedelta(hours=24)
"""So lange bleiben die Läufe dieses Jobs im Protokoll (er läuft bis zu 1440-mal am Tag)."""

DEFAULT_SSH_PORT = 22
EVENT_NAME = "host.status_changed"

DOWN_TITLE = "Server {name} ist nicht erreichbar"
DOWN_BODY = "{address}:{port} antwortet nicht (zwei Prüfungen hintereinander)."
DOWN_AFTER_WINDOW = " (seit dem Wartungsfenster)"
DOWN_AFTER_WINDOW_BODY = (
    "{address}:{port} antwortet nicht. Das begann im Wartungsfenster (dort nur im Verlauf, ohne Push) "
    "und hält noch an."
)
UP_TITLE = "Server {name} ist wieder erreichbar"
UP_BODY = "{address}:{port} antwortet wieder."

_run_lock = asyncio.Lock()
_streaks: dict[str, tuple[tuple[str, int | None], int]] = {}
"""Host-ID -> (Ziel, Fehlschläge in Folge); ein neues Ziel beginnt neu, ein Neustart kostet höchstens eine
Prüfrunde."""


def reset_state() -> None:
    """Nur für Tests: Zähler und Lock verwerfen (jeder Test hat seinen eigenen Event-Loop)."""
    global _run_lock
    _streaks.clear()
    _run_lock = asyncio.Lock()


@dataclass(frozen=True)
class Target:
    host_id: str
    name: str
    address: str
    port: int | None
    provider_ext_id: str | None = None
    provider_ref: str | None = None
    endpoint: str | None = None

    @property
    def key(self) -> tuple[str, int | None]:
        return (self.address, self.port)


@dataclass(frozen=True)
class Config:
    enabled: bool
    interval_minutes: int
    ping_enabled: bool = True
    loss_percent: int = DEFAULT_LOSS_PERCENT


def cron_for(interval_minutes: int) -> str:
    """Zeitplan für das Intervall: alle N Minuten ab voller Stunde (60 = stündlich)."""
    if interval_minutes >= 60:
        return "0 * * * *"
    return f"*/{interval_minutes} * * * *"


def _valid_interval(value: Any) -> bool:
    return (
        isinstance(value, int) and not isinstance(value, bool)
        and MIN_INTERVAL_MINUTES <= value <= MAX_INTERVAL_MINUTES
    )


async def load_config(session: AsyncSession) -> Config:
    """Schalter und Intervall; ein unbrauchbarer gespeicherter Wert zählt als nicht gesetzt."""
    enabled = await settings_service.get_global(session, KEY_ENABLED)
    minutes = await settings_service.get_global(session, KEY_INTERVAL)
    ping_enabled = await settings_service.get_global(session, KEY_PING_ENABLED)
    loss_percent = await settings_service.get_global(session, KEY_LOSS_PERCENT)
    return Config(
        enabled=enabled if isinstance(enabled, bool) else DEFAULT_ENABLED,
        interval_minutes=minutes if _valid_interval(minutes) else DEFAULT_INTERVAL_MINUTES,
        ping_enabled=ping_enabled if isinstance(ping_enabled, bool) else True,
        loss_percent=loss_percent if type(loss_percent) is int and 1 <= loss_percent <= 99 else DEFAULT_LOSS_PERCENT,
    )


async def probe_tcp(address: str, port: int, timeout_s: float = CONNECT_TIMEOUT_S) -> bool:
    """Prüft, ob der Port eine Verbindung annimmt."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(address, port), timeout=timeout_s)
    except (OSError, TimeoutError, UnicodeError, ValueError):
        # OSError: abgelehnt, kein Weg, Name unbekannt; UnicodeError/ValueError: unbrauchbarer Name.
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
    return True


async def _targets_for(session: AsyncSession, hosts: list[Host]) -> dict[str, Target]:
    from ..ext.context import GONE_KEY
    from .extensions import get_records

    eligible = []
    by_provider: dict[str, list[Host]] = {}
    for host in hosts:
        metadata = host.host_metadata or {}
        if (
            not (host.address or "").strip() or not host.enabled
            or host.status == "maintenance" or metadata.get(GONE_KEY)
        ):
            continue
        if host.provider_ext_id is not None:
            if metadata.get("power_state") == "stopped":
                continue
            by_provider.setdefault(host.provider_ext_id, []).append(host)
        eligible.append(host)

    capabilities = get_extension_runtime().capabilities
    approved: dict[str, str | None] = {}
    for ext_id, record in (await get_records(session, by_provider)).items():
        provider = capabilities.provided_by(HostReachabilityProvider, ext_id)
        if provider is not None and record.state == "enabled":
            group = by_provider[ext_id]
            targets = provider.reachability_targets([host_to_sdk(h) for h in group], record.settings)
            approved.update((host.id, targets[host.id]) for host in group if host.id in targets)

    return {
        host.id: target for host in eligible
        if (host.provider_ext_id is None or host.id in approved)
        and (target := _target_for(host, approved.get(host.id))) is not None
    }


def _target_for(host: Host, endpoint: str | None) -> Target | None:
    credential = next((c for c in host.credentials if c.is_default), None)
    if credential is not None and not credential.kind.startswith("ssh"):
        return None  # Der Port eines API-Zugangs ist kein SSH-Port.
    port = DEFAULT_SSH_PORT if host.provider_ext_id is None else None
    if credential is not None:
        port = credential.port
    if port is not None and not 1 <= port <= 65535:
        return None
    return Target(
        host_id=host.id, name=host.display_name or host.name, address=host.address.strip(), port=port,
        provider_ext_id=host.provider_ext_id, provider_ref=host.provider_ref,
        endpoint=endpoint,
    )


async def select_targets(session: AsyncSession) -> list[Target]:
    """Eigene Server und vom Anbieter freigegebene Adressen, ohne Beispiele und Wartung."""
    hosts = (
        await session.execute(select(Host).where(Host.enabled.is_(True)).order_by(Host.name))
    ).scalars().unique().all()
    demo_ids = await demo_seed.still_demo_host_ids(session)
    return list((await _targets_for(session, [host for host in hosts if host.id not in demo_ids])).values())


async def _probe_all(targets: list[Target], budget_s: float) -> dict[str, bool]:
    semaphore = asyncio.Semaphore(MAX_PARALLEL)

    async def _one(address: str, port: int) -> bool:
        async with semaphore:
            return await probe_tcp(address, port)

    tasks = {asyncio.ensure_future(_one(t.address, t.port)): t for t in targets if t.port is not None}
    if not tasks:
        return {}
    done, pending = await asyncio.wait(tasks, timeout=budget_s)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    results: dict[str, bool] = {}
    for task in done:
        if task.cancelled() or task.exception() is not None:
            continue
        results[tasks[task].host_id] = task.result()
    return results


async def _probe_pings(targets: list[Target], budget_s: float) -> dict[str, icmp.ProbeResult]:
    semaphore = asyncio.Semaphore(MAX_PARALLEL)

    async def one(target: Target) -> icmp.ProbeResult:
        async with semaphore:
            return await icmp.probe(target.address)

    tasks = {asyncio.create_task(one(target)): target for target in targets}
    if not tasks:
        return {}
    done: set[asyncio.Task[icmp.ProbeResult]] = set()
    try:
        done, _ = await asyncio.wait(tasks, timeout=budget_s)
    finally:
        pending = tasks.keys() - done
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    return {
        tasks[task].host_id: task.result() for task in done
        if not task.cancelled() and task.exception() is None
    }


async def _apply_pings(
    targets: list[Target], results: dict[str, icmp.ProbeResult], ports: dict[str, bool], config: Config,
    *, port_messages: list[_Message] | None = None,
) -> None:
    deliveries: list[notifications_service.PreparedDelivery] = []
    try:
        for message in port_messages or ():
            delivery = await _prepare_port_message(message)
            if delivery is not None:
                deliveries.append(delivery)
        await _record_pings(targets, results, ports, config, deliveries)
    finally:
        for delivery in deliveries:
            try:
                await _dispatch_probe_notification(delivery)
            except Exception:
                logger.exception("reachability_notify_failed notification=%s", delivery.row.id)


async def _dispatch_probe_notification(delivery: notifications_service.PreparedDelivery) -> None:
    row = delivery.row
    host_id = row.payload["host_id"]
    correlation = row.correlation_id or ""
    signal = correlation.rsplit(":", 1)[1] if correlation.startswith("host-ping:") else None
    policy_lock = asyncio.Lock()
    async with session_scope() as session:
        async def current_policy() -> tuple[bool, dict[str, Any]]:
            async with policy_lock:
                muted = delivery.suppressed or await notifications_service.would_suppress(session, row.payload)
                preferences = await settings_service.get_global(session, notification_types.SETTING_KEY, {})
                await release_connection(session)
                return muted, preferences if isinstance(preferences, dict) else {}

        async def ping_state() -> tuple[dict[str, Any], dict[str, Any]]:
            state = dict(await settings_service.get_global(session, KEY_PING_STATE, {}) or {})
            entry = dict(state.get(host_id, {}))
            alarm = dict(entry.get(signal, {}))
            entry[signal] = alarm
            state[host_id] = entry
            return state, alarm

        async def checkpoint(key: str, outcome: notifications_service.DeliveryOutcome) -> None:
            async with policy_lock:
                state, alarm = await ping_state()
                if alarm.get("pending_id") == row.id:
                    alarm["completed"] = {**alarm.get("completed", {}), key: outcome}
                    await settings_service.set_global(session, KEY_PING_STATE, state)
                await session.commit()

        @contextlib.asynccontextmanager
        async def finalize(suppressed: bool):
            if signal is not None:
                state, alarm = await ping_state()
                if alarm.get("pending_id") == row.id:
                    alarm.pop("pending_id")
                    alarm.pop("completed", None)
                    alarm["muted"] = suppressed
                    await settings_service.set_global(session, KEY_PING_STATE, state)
            elif suppressed and row.payload["notification_type"] == "host.down":
                state = dict(await settings_service.get_global(session, KEY_STATE, {}) or {})
                if host_id in state and not state[host_id].get("muted"):
                    state[host_id] = {"muted": True}
                    await settings_service.set_global(session, KEY_STATE, state)
            yield

        completed = None
        if signal is not None:
            _, alarm = await ping_state()
            completed = alarm.get("completed", {})
            await release_connection(session)
        await notifications_service.dispatch_delivery(
            session, delivery, current_policy=current_policy, finalize=finalize,
            completed=completed, checkpoint=checkpoint if signal is not None else None,
        )


async def _record_pings(
    targets: list[Target], results: dict[str, icmp.ProbeResult], ports: dict[str, bool], config: Config,
    deliveries: list[notifications_service.PreparedDelivery],
) -> None:
    from ..core.metrics_history import get_metrics_collector

    samples: list[tuple[str, dict[str, float]]] = []
    now = utcnow()
    try:
        prepared = await _save_ping_round(targets, results, ports, config, samples)
    except Exception:
        logger.exception("ping_state_write_failed")
    else:
        deliveries.extend(prepared)
    try:
        collector = get_metrics_collector()
        timestamp = int(now.timestamp())
        for host_id, values in samples:
            await asyncio.to_thread(collector.store.insert, host_id, timestamp, values)
        if collector.interval_s <= 0:
            await collector.maintain_if_due(timestamp)
    except Exception:
        logger.exception("ping_history_failed")


async def _save_ping_round(
    targets: list[Target], results: dict[str, icmp.ProbeResult], ports: dict[str, bool], config: Config,
    samples: list[tuple[str, dict[str, float]]],
) -> list[notifications_service.PreparedDelivery]:
    prepared = []
    async with session_scope() as session:
        state = dict(await settings_service.get_global(session, KEY_PING_STATE, {}) or {})
        measured = results.keys() | ports.keys()
        hosts = (await session.scalars(select(Host).where(Host.id.in_(measured)))).unique().all()
        current_targets = await _targets_for(session, list(hosts))
        for target in targets:
            host_id = target.host_id
            if current_targets.get(host_id) != target:
                continue
            result = results.get(host_id)
            if isinstance(result, icmp.PingError):
                loss, error = None, result
            else:
                loss, error = result, None
            port_reached = ports.get(host_id)
            values = {}
            if port_reached is not None:
                values["port_down_percent"] = 0.0 if port_reached else 100.0
            if host_id in results:
                values["ping_available"] = float(loss is not None) if config.ping_enabled else -1.0
                values["ping_error"] = error.value if error else 0.0
            if loss is not None:
                values.update(ping_loss_percent=loss, ping_down_percent=100.0 if loss == 100 else 0.0)
            samples.append((host_id, values))
            entry = dict(state.get(host_id, {}))
            old_endpoint = entry.pop("proxmox_endpoint", None)
            if entry.get("address") != target.address or entry.get("endpoint", old_endpoint) != target.endpoint:
                entry = {"address": target.address}
            if target.endpoint is not None:
                entry["endpoint"] = target.endpoint
            if entry.get("port") != target.port:
                entry.pop("port_down", None)
                entry["port"] = target.port
            # Einen Port-Ausfall nur im Ersatzbetrieb eröffnen, danach mit Port-Messungen weiterverfolgen.
            fallback = (
                target.provider_ext_id is not None and target.port is not None and host_id in results and loss is None
            )
            port_alarm = entry.get("port_down", {})
            confirm_port_recovery = port_reached is True and "pending_id" in port_alarm
            monitor_port = fallback or port_alarm.get("active") or confirm_port_recovery
            ping_down = loss == 100 if loss is not None else None
            if target.provider_ext_id is None and ping_down:
                ping_down = None  # Bei eigenen Servern meldet die Port-Prüfung den Ausfall.
            conditions = {
                "ping_down": ping_down,
                "loss": loss >= config.loss_percent if loss is not None and loss < 100 else None,
                "port_down": not port_reached if monitor_port and port_reached is not None else None,
            }
            for signal, bad in conditions.items():
                alarm = dict(entry.get(signal, {}))
                if bad is None:
                    if alarm.get("streak"):
                        entry[signal] = {**alarm, "streak": 0}
                    continue
                streak = alarm.get("streak", 0) + 1 if bad else 0
                active = alarm.get("active", False)
                muted = await notifications_service.would_suppress(session, {"host_id": host_id})
                kind = None
                if bad and streak >= FAILS_BEFORE_DOWN and not active:
                    active = True
                    kind = signal
                elif not bad and active:
                    active = False
                    kind = f"{signal}_up"
                elif bad == active and (pending_id := alarm.get("pending_id")):
                    # Eine im Wartungsfenster gespeicherte Entwarnung bleibt stumm.
                    muted = muted or (not active and alarm.get("muted", False))
                    row = await session.get(Notification, pending_id)
                    if row is not None:
                        prepared.append(notifications_service.PreparedDelivery(row, muted, {}))
                    else:
                        kind = signal if active else f"{signal}_up"
                elif bad and active and alarm.get("muted") and not muted:
                    kind = signal
                if kind:
                    delivery = await _prepare_ping_message(
                        session, target, kind, loss, config.ping_enabled, error, suppressed=muted,
                    )
                    prepared.append(delivery)
                    alarm = {"pending_id": delivery.row.id, "muted": muted}
                alarm.update(active=active, streak=min(streak, FAILS_BEFORE_DOWN))
                entry[signal] = alarm
            state[host_id] = entry
        power_state = Host.host_metadata["power_state"].as_string()
        existing_hosts = await session.execute(select(Host.id, Host.enabled, Host.provider_ext_id, power_state))
        existing = {}
        for host_id, enabled, provider, power in existing_hosts:
            if host_id not in state:
                continue
            entry = dict(state[host_id])
            if not enabled or (provider is not None and power == "stopped"):
                for signal in ("ping_down", "loss", "port_down"):
                    if entry.get(signal, {}).get("streak"):
                        entry[signal] = {**entry[signal], "streak": 0}
            existing[host_id] = entry
        await settings_service.set_global(session, KEY_PING_STATE, existing)
    return prepared


async def _prepare_ping_message(
    session: AsyncSession, target: Target, kind: str, loss: float | None, ping_enabled: bool,
    error: icmp.PingError | None, *, suppressed: bool | None = None,
) -> notifications_service.PreparedDelivery:
    recovered = kind.endswith("_up")
    signal = kind.removesuffix("_up")
    if signal == "loss":
        title = f"Paketverlust bei {target.name}" + (" beendet" if recovered else "")
        body = (
            f"{target.address}: Der Paketverlust liegt wieder unter der eingestellten Grenze." if recovered
            else f"{target.address}: {loss:g} % der Ping-Pakete fehlen, bei zwei Prüfungen hintereinander."
        )
        notification_type = "host.packet_loss_up" if recovered else "host.packet_loss"
    else:
        port_check = signal == "port_down"
        method = "Port-Prüfung" if port_check else "Ping-Prüfung"
        address = f"{target.address}:{target.port}" if port_check else target.address
        if recovered:
            title = f"{target.name} ist über die {method} wieder erreichbar"
            body = f"{address} antwortet wieder."
        else:
            title = f"{target.name} antwortet nicht auf die {method}"
            body = f"{address} antwortet bei zwei Prüfungen hintereinander nicht."
            if port_check and loss is None:
                if not ping_enabled:
                    reason = "Ping ist ausgeschaltet."
                elif error == icmp.PingError.UNRESOLVED:
                    reason = "Die Adresse für die Ping-Prüfung konnte nicht aufgelöst werden."
                elif error == icmp.PingError.TIMEOUT:
                    reason = "Die Ping-Prüfung hat zu lange gedauert."
                else:
                    reason = "Ping ist hier nicht möglich oder wurde blockiert."
                body = f"{reason} {body}"
        notification_type = "host.ping_up" if recovered else "host.ping_down"
    return await notifications_service.prepare_delivery(
        session, title=title, body=body, commit=False, suppressed=suppressed,
        severity="info" if recovered else "warning" if signal == "loss" else "critical",
        correlation_id=f"host-ping:{target.host_id}:{signal}",
        payload={"host_id": target.host_id, "path": f"/hosts/{target.host_id}",
                 "notification_type": notification_type},
    )


@dataclass
class _Message:
    kind: str  # "down" | "up" | "late_down"
    target: Target


def _payload(host_id: str, *, down: bool) -> dict[str, Any]:
    return {
        "host_id": host_id, "path": f"/hosts/{host_id}",
        "tags": ["rotating_light"] if down else ["white_check_mark"],
    }


async def _apply(
    targets: list[Target], results: dict[str, bool]
) -> tuple[list[_Message], list[tuple[str, str, str]], dict[str, int]]:
    messages: list[_Message] = []
    changes: list[tuple[str, str, str]] = []
    counts = {"up": 0, "down": 0, "unknown": 0}
    now = utcnow()
    async with session_scope() as session:
        state: dict[str, Any] = dict(await settings_service.get_global(session, KEY_STATE, {}) or {})
        state_before = {k: dict(v) if isinstance(v, dict) else v for k, v in state.items()}
        wanted = [t for t in targets if t.host_id in results]
        rows = (
            await session.execute(select(Host).where(Host.id.in_([t.host_id for t in wanted])))
        ).scalars().unique().all() if wanted else []
        hosts = {h.id: h for h in rows}

        # Meldungen nur bei Wechseln. Ein Server, der noch nie "up" war (`last_seen_at` leer, z. B. Tippfehler in der
        # Adresse), bekommt den Zustand, aber keine Meldung; "wieder erreichbar" kommt nur, wenn der Ausfall gemeldet
        # wurde.
        for target in wanted:
            host = hosts.get(target.host_id)
            if host is None or host.provider_ext_id is not None or host.status == "maintenance":
                continue  # inzwischen gelöscht, von einem Modul übernommen oder in Wartung
            if (host.address or "").strip() != target.address:
                continue  # während der Prüfung geändert: das Ergebnis gilt dem alten Ziel
            previous = host.status
            reached = results[target.host_id]
            # `payload.host_id` lässt `deliver()` die Meldung im Wartungsfenster stumm stellen (nur Verlauf).
            payload = _payload(host.id, down=not reached)

            if reached:
                _streaks.pop(host.id, None)
                host.last_seen_at = now
                if previous != "up":
                    host.status = "up"
                    changes.append((host.id, previous, "up"))
                if host.id in state:
                    state.pop(host.id, None)
                    messages.append(_Message("up", target))
                counts["up"] += 1
                continue

            known_target, streak = _streaks.get(host.id, (target.key, 0))
            streak = streak + 1 if known_target == target.key else 1
            _streaks[host.id] = (target.key, streak)
            if streak < FAILS_BEFORE_DOWN and previous != "down":
                counts["up" if previous == "up" else "unknown"] += 1
                continue  # noch kein gesicherter Ausfall: Zustand bleibt, wie er ist

            counts["down"] += 1
            if previous != "down":
                host.status = "down"
                changes.append((host.id, previous, "down"))
                if previous == "up" or host.last_seen_at is not None:
                    muted = await notifications_service.would_suppress(session, payload)
                    state[host.id] = {"muted": muted}
                    messages.append(_Message("down", target))
            elif isinstance(state.get(host.id), dict) and state[host.id].get("muted"):
                # Im Wartungsfenster still gemeldet: Ist es vorbei und der Server noch weg, einmal hörbar nachholen.
                if not await notifications_service.would_suppress(session, payload):
                    state[host.id] = {"muted": False}
                    messages.append(_Message("late_down", target))

        if state:
            existing = set((await session.execute(select(Host.id).where(Host.id.in_(list(state))))).scalars())
            for host_id in [h for h in state if h not in existing]:
                state.pop(host_id)
        if state != state_before:
            await settings_service.set_global(session, KEY_STATE, state)
    return messages, changes, counts


async def _prepare_port_message(message: _Message) -> notifications_service.PreparedDelivery | None:
    target = message.target
    fields = {"name": target.name, "address": target.address, "port": target.port}
    if message.kind == "up":
        title, body, severity = UP_TITLE.format(**fields), UP_BODY.format(**fields), "info"
    elif message.kind == "late_down":
        title = DOWN_TITLE.format(**fields) + DOWN_AFTER_WINDOW
        body, severity = DOWN_AFTER_WINDOW_BODY.format(**fields), "critical"
    else:
        title, body, severity = DOWN_TITLE.format(**fields), DOWN_BODY.format(**fields), "critical"
    return await _prepare_notification(
        title=title, body=body, severity=severity,
        correlation_id=f"host-reachability:{target.host_id}",
        payload={"notification_type": "host.up" if message.kind == "up" else "host.down",
                 **_payload(target.host_id, down=message.kind != "up")},
    )


async def _prepare_notification(
    *, title: str, body: str, severity: str, correlation_id: str, payload: dict[str, Any],
) -> notifications_service.PreparedDelivery | None:
    try:
        async with session_scope() as session:
            return await notifications_service.prepare_delivery(
                session, title=title, body=body, severity=severity, correlation_id=correlation_id, payload=payload,
            )
    except Exception:  # noqa: BLE001 - eine Meldung darf den Durchlauf nie abbrechen
        logger.exception("reachability_notify_failed host=%s", payload.get("host_id"))
        return None


async def _publish_changes(changes: list[tuple[str, str, str]]) -> None:
    from ..core.events import get_event_bus

    bus = get_event_bus()
    for host_id, previous, current in changes:
        try:
            await bus.publish(Event(name=EVENT_NAME, payload={"host_id": host_id, "status": current, "previous": previous}))
        except Exception:  # noqa: BLE001 - die Oberfläche holt den Stand sonst beim nächsten Abruf
            logger.exception("reachability_event_failed host=%s", host_id)


async def run_once() -> dict[str, Any]:
    """Ein Durchlauf; läuft noch einer, wird dieser übersprungen."""
    if _run_lock.locked():
        logger.info("reachability_skipped reason=previous_run_still_running")
        return {"skipped": True}
    async with _run_lock:
        async with session_scope() as session:
            config = await load_config(session)
            targets = await select_targets(session)
        # Ein Durchlauf wartet nie länger als das Intervall.
        budget_s = max(10.0, config.interval_minutes * 60 - 5.0)
        results, pings = await asyncio.gather(
            _probe_all(targets, budget_s),
            _probe_pings(targets, budget_s) if config.ping_enabled else asyncio.sleep(
                0, result={target.host_id: None for target in targets},
            ),
        )
        for host_id in [h for h in _streaks if h not in {t.host_id for t in targets}]:
            _streaks.pop(host_id)
        messages, changes, counts = await _apply(targets, results)
        await _apply_pings(targets, pings, results, config, port_messages=messages)
        await _publish_changes(changes)
        return {"checked": len(results), "of": len(targets), "changed": len(changes), **counts}


async def _prune_own_runs() -> None:
    from ..core.scheduler import get_scheduler_service

    runs_dir = get_scheduler_service().runs_dir
    async with session_scope() as session:
        job = await jobs_service.get_job_by_key(session, ext_id=None, ext_job_key=JOB_KEY)
        if job is None:
            return
        refs = await jobs_service.prune_runs(session, job_id=job.id, older_than=utcnow() - KEEP_RUNS)

    def _unlink() -> None:
        for ref in refs:
            jobs_service.remove_run_file(runs_dir, ref)

    if refs:
        await asyncio.to_thread(_unlink)


async def _job_handler(**_: Any) -> dict[str, Any]:
    result = await run_once()
    with contextlib.suppress(Exception):
        await _prune_own_runs()
    return result


async def sync_job() -> None:
    """Legt den Kern-Job an bzw. passt Zeitplan und Schalter an und plant ihn neu."""
    from ..core.scheduler import CORE_SCHEDULER_EXT_ID, get_scheduler_service
    from ..ext.runtime import get_extension_runtime

    async with session_scope() as session:
        config = await load_config(session)
        job = await jobs_service.upsert_job(
            session, ext_id=None, ext_job_key=JOB_KEY, name=JOB_NAME, kind="core",
            schedule=cron_for(config.interval_minutes), params={}, enabled=config.enabled,
        )
    get_extension_runtime().scheduler.register(CORE_SCHEDULER_EXT_ID, JOB_KEY, _job_handler)
    await get_scheduler_service().schedule(job, _job_handler)
