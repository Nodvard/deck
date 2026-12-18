"""Das Notification-Center: legt Meldungen an und stellt sie an die Kanäle (`NotificationChannel`) zu.
Eine Meldung entsteht immer (sichtbar im In-App-Verlauf), auch wenn ein Wartungsfenster den Versand an externe Kanäle
unterdrückt: Das heißt, niemanden nachts per Push zu stören, nicht so zu tun, als wäre nichts passiert."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from weakref import WeakValueDictionary

from nodvard_sdk import Notification as SdkNotification
from nodvard_sdk import Severity
from nodvard_sdk.capabilities import NotificationChannel, NotificationTarget
from nodvard_sdk.errors import NotificationNotDelivered, NotificationSkipped
from sqlalchemy import ColumnElement, Text, and_, delete, func, insert, literal, or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import maintenance
from ..db import new_id
from ..models import DailyNotificationMarker, Notification, NotificationDelivery
from . import notification_types
from . import secret_expiry
from . import settings as settings_service

_DELETE_BATCH = 500
"""Zeilen je `DELETE ... IN (...)`: bleibt weit unter dem Variablen-Limit alter SQLite-Versionen (999)."""


def _payload_host_ids(payload: dict[str, Any]) -> list[str] | None:
    """`payload["host_ids"]` nur, wenn es eine nicht leere Liste (oder ein Tupel) aus Host-IDs ist. Ein unbrauchbarer
    Eintrag macht die ganze Liste ungültig (Meldung bleibt hörbar), denn eine still verkürzte Liste könnte einen fremden
    Server mit stumm schalten. Ein einzelner String ist keine Liste."""
    raw = payload.get("host_ids")
    if isinstance(raw, (list, tuple)) and raw and all(isinstance(h, str) and h for h in raw):
        return list(raw)
    return None


async def would_suppress(session: AsyncSession, payload: dict[str, Any] | None, *, at: datetime | None = None) -> bool:
    """Die eine Regel, nach der `deliver()` den Versand unterdrückt; auch einzeln abfragbar
    (`ctx.notify.would_suppress()`), damit ein Wächter eine im Fenster stumme Meldung später nachholt, ohne bei jeder
    Prüfung einen neuen Verlaufseintrag anzulegen."""
    payload = payload or {}
    return await maintenance.is_in_window(
        session, host_id=payload.get("host_id"), host_ids=_payload_host_ids(payload), at=at,
    )


async def send(session: AsyncSession, **kwargs: Any) -> Notification:
    """Wie `deliver()`, liefert nur den Datensatz (Kern-Aufrufer und Tests)."""
    row, _suppressed = await deliver(session, **kwargs)
    return row


async def deliver(session: AsyncSession, **kwargs: Any) -> tuple[Notification, bool]:
    """Liefert den Verlaufseintrag und ob der Versand unterdrückt wurde."""
    row, suppressed, _ = await _deliver_attempt(session, **kwargs)
    return row, suppressed


@dataclass(frozen=True)
class PreparedDelivery:
    row: Notification
    suppressed: bool
    preferences: dict[str, Any]
    reused: bool = False


DeliveryOutcome = tuple[str, str, str | None]

_daily_delivery_locks: WeakValueDictionary[tuple[str, date, str], asyncio.Lock] = WeakValueDictionary()


async def _claim_daily_marker(session: AsyncSession, *, source_ext_id: str, day: date, key: str) -> bool:
    """Reserviert den Tagesmarker in der Transaktion der Meldung."""
    marker = DailyNotificationMarker.__table__
    result = await session.execute(
        sqlite_insert(marker).values(source_ext_id=source_ext_id, day=day, key=key).on_conflict_do_nothing()
    )
    if result.rowcount == 0:
        return False
    # Den Vortag für Läufe behalten, die über Mitternacht laufen.
    await session.execute(
        delete(marker).where(marker.c.source_ext_id == source_ext_id, marker.c.day < day - timedelta(days=1))
    )
    return True


async def deliver_once_per_day(
    session: AsyncSession, notification: SdkNotification, *, source_ext_id: str, day: date, key: str,
) -> bool:
    """Legt eine Tagesmeldung an oder setzt die Zustellung der bestehenden Meldung fort."""
    identity = (source_ext_id, day, key)
    lock = _daily_delivery_locks.setdefault(identity, asyncio.Lock())
    async with lock:
        created = await _claim_daily_marker(session, source_ext_id=source_ext_id, day=day, key=key)
        marker = await session.get_one(DailyNotificationMarker, identity)
        if not created and marker.pending_notification_id is None:
            await session.commit()
            return False
        message = {
            "title": notification.title, "body": notification.body, "severity": notification.severity.value,
            "correlation_id": notification.correlation_id, "payload": notification.payload or {},
        }
        if created:
            delivery = await prepare_delivery(session, source_ext_id=source_ext_id, **message)
            marker.pending_notification_id = delivery.row.id
            marker.pending_message = message
        else:
            if marker.pending_message is None:
                # Ältere offene Zustellungen haben nur die ID des Verlaufseintrags.
                previous = await session.get(Notification, marker.pending_notification_id)
                if previous is not None:
                    message = {
                        "title": previous.title, "body": previous.body, "severity": previous.severity,
                        "correlation_id": previous.correlation_id, "payload": previous.payload,
                    }
                marker.pending_message = message
            row = Notification(id=marker.pending_notification_id, **marker.pending_message)
            suppressed = await would_suppress(session, row.payload)
            preferences = await settings_service.get_global(session, notification_types.SETTING_KEY, {})
            delivery = PreparedDelivery(row, suppressed, notification_types.preferences_or_empty(preferences))
        await session.commit()

        completed: dict[str, DeliveryOutcome] = {
            target: (channel_id, status, error)
            for target, (channel_id, status, error) in (marker.completed_deliveries or {}).items()
        }
        checkpoint_lock = asyncio.Lock()

        async def checkpoint(target: str, outcome: DeliveryOutcome) -> None:
            async with checkpoint_lock:
                completed[target] = outcome
                marker.completed_deliveries = dict(completed)
                await session.commit()

        @asynccontextmanager
        async def finalize(_suppressed: bool) -> AsyncIterator[None]:
            marker.pending_notification_id = None
            marker.pending_message = None
            marker.completed_deliveries = None
            yield

        await dispatch(session, delivery, finalize=finalize, completed=completed, checkpoint=checkpoint)
        return created


async def _deliver_attempt(
    session: AsyncSession,
    *,
    title: str,
    body: str,
    severity: str = Severity.INFO.value,
    source_ext_id: str | None = None,
    correlation_id: str | None = None,
    payload: dict[str, Any] | None = None,
    raise_on_failure: bool = False,
    retry_notification_id: str | None = None,
) -> tuple[Notification, bool, list[str]]:
    """Liefert den Verlaufseintrag, die Unterdrückung und die Ergebnisse dieses Versuchs."""
    delivery = await prepare_delivery(
        session, title=title, body=body, severity=severity, source_ext_id=source_ext_id,
        correlation_id=correlation_id, payload=payload, retry_notification_id=retry_notification_id,
        commit=True,
    )
    statuses = await dispatch(session, delivery, raise_on_failure=raise_on_failure)
    return delivery.row, delivery.suppressed, statuses


async def prepare_delivery(
    session: AsyncSession,
    *,
    title: str,
    body: str,
    severity: str = Severity.INFO.value,
    source_ext_id: str | None = None,
    correlation_id: str | None = None,
    payload: dict[str, Any] | None = None,
    suppressed: bool | None = None,
    commit: bool = False,
    retry_notification_id: str | None = None,
) -> PreparedDelivery:
    """Legt die Meldung an und merkt sich die Versandentscheidung. Standardmäßig committet der Aufrufer."""
    # `payload["host_id"]` markiert eine host-bezogene Meldung für die Wartungsfenster-Prüfung (Konvention statt
    # SDK-Feld, um den stabilen `Notification`-Vertrag nicht zu ändern); ohne `host_id` wird nie unterdrückt. Eine
    # Sammelmeldung trägt `payload["host_ids"]`: still nur, wenn alle in einem laufenden Fenster liegen.
    payload = payload or {}
    row = None
    if retry_notification_id is not None and source_ext_id is not None:
        row = await session.scalar(select(Notification).where(
            Notification.id == retry_notification_id, Notification.source_ext_id == source_ext_id,
        ))
    reused = row is not None
    if row is None:
        row = Notification(
            severity=severity, title=title, body=body, source_ext_id=source_ext_id,
            correlation_id=correlation_id, payload=payload,
        )
        session.add(row)
        await session.flush()
    else:
        payload = row.payload
    if suppressed is None:
        suppressed = await would_suppress(session, payload)
    preferences = await settings_service.get_global(session, notification_types.SETTING_KEY, {})
    # Der Kanal kann beim Versand selbst schreiben und braucht dafür eine freie SQLite-Schreibsperre.
    if commit:
        await session.commit()
    return PreparedDelivery(row, suppressed, notification_types.preferences_or_empty(preferences), reused)


async def dispatch(
    session: AsyncSession, delivery: PreparedDelivery, *, raise_on_failure: bool = False,
    finalize: Callable[[bool], AbstractAsyncContextManager[None]] | None = None,
    completed: Mapping[str, DeliveryOutcome] | None = None,
    checkpoint: Callable[[str, DeliveryOutcome], Awaitable[None]] | None = None,
    current_policy: Callable[[], Awaitable[tuple[bool, dict[str, Any]]]] | None = None,
    publish_notification: bool = True,
    target_timeout_s: float | None = None,
    defer_finalize: bool = False,
) -> list[str] | None:
    """Stellt eine gespeicherte Meldung zu, ohne beim Netzaufruf eine DB-Verbindung zu belegen."""
    from ..ext.runtime import get_extension_runtime

    row = delivery.row
    notification_id, title, body, severity = row.id, row.title, row.body, row.severity
    correlation_id, payload = row.correlation_id, row.payload
    suppressed, preferences = delivery.suppressed, delivery.preferences
    runtime = get_extension_runtime()
    # Ohne Beschränkung auf Extensions: Das Notification-Center ist Kern-Code.
    channels = runtime.capabilities.query_named(NotificationChannel)

    kind = payload.get("notification_type")
    sdk_notification = SdkNotification(
        title=title, body=body, severity=Severity(severity), correlation_id=correlation_id, payload=payload,
    )

    outcomes = list(completed.values()) if completed is not None else []
    test = payload.get("test") is True

    async def record(key: str, outcome: DeliveryOutcome) -> None:
        if checkpoint is not None:
            # Beim Herunterfahren eine bestätigte Zustellung noch speichern.
            task = asyncio.ensure_future(checkpoint(key, outcome))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
        outcomes.append(outcome)

    async def send_target(key: str, channel_id: str, send: NotificationTarget, uses_push_preferences: bool) -> None:
        nonlocal suppressed
        if completed is not None and key in completed:
            return
        muted, rules = await current_policy() if current_policy is not None else (delivery.suppressed, preferences)
        if muted:
            suppressed = True
            outcomes.append((channel_id, "suppressed", None))
            return
        message = sdk_notification
        if uses_push_preferences:
            preference = notification_types.preferences_or_empty(rules).get(kind, {}) if isinstance(kind, str) else {}
            if not isinstance(preference, dict):
                preference = {}
            if preference.get("enabled") is False and not test:
                outcomes.append((channel_id, "skipped", None))
                return
            push_payload = {k: v for k, v in payload.items() if k != "_push_priority"}
            if preference.get("priority") is not None and not test:
                push_payload["_push_priority"] = preference["priority"]
            message = SdkNotification(
                title=title, body=body, severity=Severity(severity), correlation_id=correlation_id, payload=push_payload,
            )
        deadline = asyncio.timeout(target_timeout_s)
        try:
            async with deadline:
                await send(message)
            outcome = (channel_id, "sent", None)
        except NotificationSkipped:
            outcome = (channel_id, "skipped", None)
        except Exception as exc:  # noqa: BLE001 - ein kaputter Kanal darf weder andere noch den Aufrufer stoppen
            error = "Keine Antwort (Zeitüberschreitung)." if deadline.expired() else str(exc)
            outcome = (channel_id, "failed", error)
        await record(key, outcome)

    registrations: dict[tuple[str, str], int] = {}
    for ext_id, channel in channels:
        channel_id = channel.channel_id
        identity = (ext_id, channel_id)
        position = registrations.get(identity, 0)
        registrations[identity] = position + 1
        channel_key = f"{ext_id}/{channel_id}/{position}"
        if completed is not None and channel_key in completed:
            continue
        uses_push_preferences = getattr(channel, "uses_push_preferences", False)
        targets = {channel_key: channel.send}
        if checkpoint is not None and not delivery.suppressed and hasattr(type(channel), "delivery_targets"):
            deadline = asyncio.timeout(target_timeout_s)
            try:
                async with deadline:
                    targets = {
                        f"{channel_key}/{target_id}": send
                        for target_id, send in (await channel.delivery_targets()).items()
                    }
            except Exception as exc:  # noqa: BLE001 - auch das Lesen der Ziele kann scheitern
                error = "Keine Antwort (Zeitüberschreitung)." if deadline.expired() else str(exc)
                await record(channel_key, (channel_id, "failed", error))
                continue
        if completed:
            # Ein entfallenes Sammelziel kann durch einzelne Ziele mit derselben Vorsilbe ersetzt sein.
            replaced = tuple(f"{saved}/" for saved in completed if saved not in targets)
            targets = {key: send for key, send in targets.items() if not key.startswith(replaced)}
        if len(targets) > 1:
            async with asyncio.TaskGroup() as group:
                for key, send in targets.items():
                    group.create_task(send_target(key, channel_id, send, uses_push_preferences))
        else:
            for key, send in targets.items():
                await send_target(key, channel_id, send, uses_push_preferences)
    if not channels and current_policy is not None:
        suppressed, _ = await current_policy()
    if defer_finalize:
        return None

    publish = True
    sent = any(status == "sent" for _, status, _ in outcomes)
    async with finalize(suppressed and not sent) if finalize is not None else nullcontext():
        await _log_deliveries(session, notification_id, outcomes)
        if finalize is not None:
            publish = await session.scalar(select(Notification.id).where(Notification.id == notification_id)) is not None
        await session.commit()
    statuses = [status for _, status, _ in outcomes]
    if not publish:
        return statuses

    if publish_notification and not delivery.reused:
        await _publish_notification(notification_id, severity, title, body, payload, suppressed and not sent)
    if raise_on_failure and not sent:
        failures = [(channel_id, error or "") for channel_id, status, error in outcomes if status == "failed"]
        if failures:
            raise NotificationNotDelivered(failures, notification_id=notification_id)
    return statuses


async def _publish_notification(
    notification_id: str, severity: str, title: str, body: str, payload: dict[str, Any], suppressed: bool,
) -> None:
    from ..core.rbac import sees_other_users
    from ..core.ws_hub import get_ws_hub

    account_id = payload.get("account_id")
    actor_id = payload.get("actor_id")
    kind = payload.get("notification_type")
    is_account_notice = isinstance(kind, str) and kind.startswith(ACCOUNT_PREFIX)

    def reaches(user_id: str, permissions: list[str]) -> bool:
        return not is_account_notice or (account_id is not None and user_id == account_id) or sees_other_users(
            permissions
        )

    def sees_actor(user_id: str, permissions: list[str]) -> bool:
        return actor_id is None or user_id == actor_id or sees_other_users(permissions)

    message = {
        "id": notification_id, "severity": severity, "title": title, "body": body, "suppressed": suppressed,
    }
    hub = get_ws_hub()
    await hub.publish(
        "notifications", message, required_permission="notifications.read",
        audience=lambda user_id, permissions: reaches(user_id, permissions) and sees_actor(user_id, permissions),
    )
    if actor_id is not None:
        await hub.publish(
            "notifications", {**message, "body": _neutral_body(payload)}, required_permission="notifications.read",
            audience=lambda user_id, permissions: reaches(user_id, permissions) and not sees_actor(user_id, permissions),
        )


dispatch_delivery = dispatch


async def _log_deliveries(
    session: AsyncSession, notification_id: str, outcomes: list[DeliveryOutcome]
) -> None:
    """Schreibt die Zustellprotokolle, nur solange die Meldung noch da ist (jemand kann sie während des Versands
    löschen). Ein `INSERT ... SELECT ... WHERE EXISTS` je Kanal: Prüfung und Schreiben laufen in derselben
    Schreibsperre, es bleibt keine verwaiste Zeile und der Versand scheitert nicht an einem Fremdschlüssel-Fehler."""
    still_there = select(Notification.id).where(Notification.id == notification_id).exists()
    for channel_id, status, error in outcomes:
        await session.execute(
            insert(NotificationDelivery).from_select(
                ["id", "notification_id", "channel_id", "status", "error"],
                select(
                    literal(new_id()), literal(notification_id), literal(channel_id), literal(status),
                    literal(error, type_=Text()),
                ).where(still_there),
            )
        )
    await session.flush()


# Meldungsarten zu einem einzelnen Konto beginnen so; `payload["account_id"]` nennt das Konto.
ACCOUNT_PREFIX = "account."

# Text für Leser ohne Blick auf andere Konten, wenn eine Meldung keinen eigenen neutralen Text mitbringt.
NEUTRAL_ACTOR_BODY = "Ein Konto mit Verwaltungsrechten hat den Zugang dieses Kontos geändert."

_AUDIT_FAILURE_TITLE = re.compile(r"Härtungs-Audit: [0-9]+ Warnung\(en\), [1-9][0-9]* Fehler")


def own_accounts_only(viewer_id: str) -> ColumnElement[bool]:
    """Bedingung ohne Kontomeldungen zu fremden Konten; alte Meldungen ohne `account_id` gelten als fremd."""
    kind = Notification.payload["notification_type"].as_string()
    return or_(
        kind.is_(None),
        kind.not_like(f"{ACCOUNT_PREFIX}%"),
        Notification.payload["account_id"].as_string() == viewer_id,
    )


# Titelanfänge von `account.changed`, den einzigen Meldungen, deren Titel ein Konto nennt.
ACCOUNT_TITLE_PREFIXES = ("Zugang von „", "Neues Konto mit Verwaltungsrechten: „", "Verwaltungsrechte für „")


def is_foreign_account_notice(payload: dict, viewer_id: str) -> bool:
    """Gehört eine Meldung mit diesem `payload` zu einem anderen Konto als `viewer_id` (oder ist das unklar)?"""
    kind = payload.get("notification_type")
    return isinstance(kind, str) and kind.startswith(ACCOUNT_PREFIX) and payload.get("account_id") != viewer_id


def body_for(row: Notification, viewer_id: str | None) -> str:
    """Text der Meldung; mit `viewer_id` ohne den Namen eines anderen Kontos, das sie ausgelöst hat."""
    payload = row.payload or {}
    # Gespeicherte Meldungen zu Skriptfehlern können geschützte Laufdetails enthalten.
    if row.source_ext_id == "scripts" and (
        payload.get("notification_type") == "scripts.failed"
        or (row.correlation_id or "").startswith("scripts-failed:")
    ):
        return (
            "Ein geplanter Skriptlauf ist fehlgeschlagen. Den Grund siehst du in den Laufdetails, "
            "wenn du Serverbefehle ausführen darfst."
        )
    # Im alten Format folgt auf „Fehler (“ die ungefilterte Diagnose, auch über mehrere Zeilen.
    if row.source_ext_id and _AUDIT_FAILURE_TITLE.fullmatch(row.title) and ": Fehler (" in row.body:
        return (
            "Ein Härtungs-Audit ist fehlgeschlagen. Den Grund siehst du in den Audit-Details, "
            "wenn du Serverbefehle ausführen darfst."
        )
    actor = payload.get("actor_id")
    if viewer_id is None or actor is None or actor == viewer_id:
        return row.body
    return _neutral_body(payload)


def _neutral_body(payload: dict) -> str:
    return payload.get("neutral_body") or NEUTRAL_ACTOR_BODY


def _before_cursor(before: tuple[datetime, str]) -> ColumnElement[bool]:
    ts, notification_id = before
    return or_(Notification.ts < ts, and_(Notification.ts == ts, Notification.id < notification_id))


async def list_notifications(
    session: AsyncSession,
    *,
    unread: bool | None = None,
    limit: int = 100,
    offset: int = 0,
    viewer_id: str | None = None,
    before: tuple[datetime, str] | None = None,
    include_next: bool = False,
) -> list[Notification]:
    """Mit `viewer_id` fehlen fremde Kontomeldungen; `include_next` lädt eine zusätzliche Zeile zur Seitenerkennung."""
    stmt = select(Notification).order_by(Notification.ts.desc(), Notification.id.desc())
    if viewer_id is not None:
        stmt = stmt.where(own_accounts_only(viewer_id))
    if unread is True:
        stmt = stmt.where(Notification.read_at.is_(None))
    elif unread is False:
        stmt = stmt.where(Notification.read_at.isnot(None))
    if before is not None:
        stmt = stmt.where(_before_cursor(before))
    stmt = stmt.limit(min(limit, 1000) + int(include_next)).offset(max(offset, 0))
    return list((await session.execute(stmt)).scalars().all())


async def notification_count(
    session: AsyncSession, *, unread: bool | None = None, viewer_id: str | None = None,
    before: tuple[datetime, str] | None = None,
) -> int:
    stmt = select(func.count()).select_from(Notification)
    if viewer_id is not None:
        stmt = stmt.where(own_accounts_only(viewer_id))
    if unread is True:
        stmt = stmt.where(Notification.read_at.is_(None))
    elif unread is False:
        stmt = stmt.where(Notification.read_at.isnot(None))
    if before is not None:
        stmt = stmt.where(_before_cursor(before))
    return int((await session.execute(stmt)).scalar_one())


async def get_notification(
    session: AsyncSession, notification_id: str, *, viewer_id: str | None = None
) -> Notification | None:
    stmt = select(Notification).where(Notification.id == notification_id)
    if viewer_id is not None:
        stmt = stmt.where(own_accounts_only(viewer_id))
    return (await session.execute(stmt)).scalar_one_or_none()


async def unread_count(session: AsyncSession, *, viewer_id: str | None = None) -> int:
    return await notification_count(session, unread=True, viewer_id=viewer_id)


async def mark_all_read(session: AsyncSession, *, viewer_id: str | None = None) -> int:
    """Für "Alle als gelesen": ein UPDATE statt einer ID-Liste, die der Client erst vollständig laden müsste."""
    from sqlalchemy import update

    from ..db import utcnow

    stmt = update(Notification).where(Notification.read_at.is_(None))
    if viewer_id is not None:
        stmt = stmt.where(own_accounts_only(viewer_id))
    result = await session.execute(stmt.values(read_at=utcnow()))
    await session.flush()
    return int(result.rowcount or 0)


async def mark_read(
    session: AsyncSession, notification_ids: list[str], *, viewer_id: str | None = None
) -> int:
    from ..db import utcnow

    count = 0
    for notification_id in notification_ids:
        stmt = select(Notification).where(Notification.id == notification_id)
        if viewer_id is not None:
            stmt = stmt.where(own_accounts_only(viewer_id))
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is not None and row.read_at is None:
            row.read_at = utcnow()
            count += 1
    await session.flush()
    return count


async def delete_notifications(session: AsyncSession, ids: list[str]) -> int:
    """Löscht die Meldungen `ids` samt Zustellprotokollen; gibt zurück, wie viele es gab, und schreibt nur (`flush`).
    Die Protokolle gehen ausdrücklich mit, nicht nur per `ON DELETE CASCADE`: Die Fremdschlüssel-Prüfung hängt an der
    Verbindung, und eine verwaiste Zeile würde nie wieder aufgeräumt."""
    removed = 0
    for start in range(0, len(ids), _DELETE_BATCH):
        batch = ids[start:start + _DELETE_BATCH]
        await session.execute(delete(NotificationDelivery).where(NotificationDelivery.notification_id.in_(batch)))
        result = await session.execute(delete(Notification).where(Notification.id.in_(batch)))
        removed += int(result.rowcount or 0)
    await session.flush()
    return removed


async def delete_notification(session: AsyncSession, notification_id: str) -> str | None:
    """Löscht eine Meldung und gibt ihren Titel zurück (fürs Protokoll); `None`, wenn es sie nicht gibt."""
    detail = await delete_for_log(session, notification_id)
    return None if detail is None else detail["title"]


async def delete_for_log(
    session: AsyncSession, notification_id: str, *, viewer_id: str | None = None
) -> dict[str, Any] | None:
    """Löscht eine Meldung und gibt das Detail fürs Protokoll zurück, bei Kontomeldungen mit Art und Konto."""
    stmt = select(Notification).where(Notification.id == notification_id)
    if viewer_id is not None:
        stmt = stmt.where(own_accounts_only(viewer_id))
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        return None
    payload = row.payload or {}
    expiry_message = secret_expiry.notice_message(row)
    detail: dict[str, Any] = {"title": expiry_message[0] if expiry_message is not None else row.title}
    kind = payload.get("notification_type")
    if isinstance(kind, str) and kind.startswith(ACCOUNT_PREFIX):
        detail |= {"notification_type": kind, "account_id": payload.get("account_id")}
    await delete_notifications(session, [notification_id])
    return detail


@dataclass
class DeleteProgress:
    """Wie viele Meldungen `delete_read` schon endgültig gelöscht (committet) hat; der Aufrufer liest es auch, wenn
    `delete_read` wirft."""

    deleted: int = 0


async def delete_read(
    session: AsyncSession, *, chunk_size: int = 5000, pause: float = 0.05, progress: DeleteProgress | None = None,
    viewer_id: str | None = None,
) -> int:
    """Löscht alle gelesenen Meldungen und gibt die Anzahl zurück, in Häppchen mit Commit dazwischen.
    In einer Transaktion hielte ein großer Bestand (100 000 Meldungen, rund 10 s) die Schreibsperre so lange, dass andere
    Schreiber nach 5 s scheitern. Wirft ein Häppchen, nennt `progress.deleted`, was schon weg ist."""
    total = 0
    while True:
        stmt = select(Notification.id).where(Notification.read_at.isnot(None))
        if viewer_id is not None:
            stmt = stmt.where(own_accounts_only(viewer_id))
        ids = list(
            (
                await session.execute(
                    stmt.order_by(Notification.id).limit(chunk_size)
                )
            ).scalars().all()
        )
        if not ids:
            return total
        removed = await delete_notifications(session, ids)
        await session.commit()
        total += removed
        if progress is not None:
            progress.deleted = total
        if removed == 0 or len(ids) < chunk_size:  # fertig (oder gleichzeitig gelöscht): nicht endlos wiederholen
            return total
        await asyncio.sleep(pause)  # anderen Schreibern eine Lücke lassen
