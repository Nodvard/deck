"""Benachrichtigungen: Liste, Zähler, Als-gelesen-Markieren und Löschen.

Geschrieben wird nur über `services.notifications.send()`; kein Endpunkt hier legt selbst eine Zeile an.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import Notification, User
from ...services import audit as audit_service
from ...services import notifications as notifications_service
from ...services.actor_labels import may_see_other_users
from ..deps import CurrentUser, SessionDep, require_permission
from ..models import RequestModel
from ..responses import error_responses

log = logging.getLogger("nodvard_deck.notifications")

# Lesestatus (`read_at`) und Löschen gelten für alle Nutzer gemeinsam; wer nur lesen darf, soll Meldungen anderer nicht
# ausblenden. Darum brauchen Markieren und Löschen `notifications.write`, und beides steht im Protokoll.
router = APIRouter(
    prefix="/notifications",
    tags=["notifications"],
    dependencies=[Depends(require_permission("notifications.read"))],
)


class NotificationOut(BaseModel):
    id: str
    ts: datetime
    severity: str
    title: str
    body: str
    source_ext_id: str | None
    correlation_id: str | None
    read_at: datetime | None
    payload: dict[str, Any]

    @classmethod
    def from_model(cls, n: Notification, viewer_id: str | None = None) -> "NotificationOut":
        body = notifications_service.body_for(n, viewer_id)
        payload = n.payload
        # Tresor-Erinnerungen ohne Typ sind am Titel und den Schlüssel-Tags erkennbar.
        legacy_secret_notice = (
            "notification_type" not in payload
            and n.title.startswith(("Zugang läuft bald ab: ", "Zugang abgelaufen: "))
            and payload.get("tags") in (["key"], ["warning", "key"])
        )
        if (
            n.source_ext_id is None
            and (
                payload.get("notification_type") in ("secret.soon", "secret.due", "secret.expired")
                or legacy_secret_notice
            )
            and payload.get("path") != "/settings/vault"
        ):
            body = "Bitte den Ablauf dieses Zugangs im Tresor prüfen und den Zugang bei Bedarf ersetzen."
            payload = {**payload, "path": "/settings/vault"}
        return cls(
            id=n.id, ts=n.ts, severity=n.severity, title=n.title, body=body,
            source_ext_id=n.source_ext_id, correlation_id=n.correlation_id,
            read_at=n.read_at, payload=payload,
        )


async def _audit_deleted(session: AsyncSession, user: User, *, target_id: str | None, detail: dict[str, Any]) -> None:
    await audit_service.log(
        session, actor_type="user", actor_id=user.id, action="notifications.deleted", outcome="success",
        target_type="notification", target_id=target_id, detail=detail,
    )


async def _audit_interrupted_delete(session: AsyncSession, actor_id: str, deleted: int) -> None:
    """Hält ein gescheitertes Sammel-Löschen (nach `deleted` Meldungen) im Protokoll fest, ohne den Fehler zu überdecken.

    `actor_id` kommt als Text, weil die Felder eines geladenen Nutzers nach `rollback()` verfallen wären."""
    try:
        await session.rollback()  # das gescheiterte Häppchen verwerfen, die gelöschten sind schon committet
        await audit_service.log(
            session, actor_type="user", actor_id=actor_id, action="notifications.deleted", outcome="failure",
            target_type="notification", target_id=None, detail={"count": deleted, "interrupted": True},
        )
        await session.commit()
    except Exception:  # nie den ursprünglichen Fehler überdecken
        log.exception("Protokolleintrag fuer das unterbrochene Loeschen gelesener Meldungen ging nicht")


def _viewer_id(user: User) -> str | None:
    """Wer andere Konten nicht sehen darf, bekommt keine Kontomeldungen zu ihnen."""
    return None if may_see_other_users(user) else user.id


class MarkReadIn(RequestModel):
    ids: list[str] = Field(min_length=1)


@router.get("", responses=error_responses(401, 403, 507))
async def list_notifications(
    session: SessionDep,
    user: CurrentUser,
    response: Response,
    unread: bool | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=9223372036854775807),
    before_ts: datetime | None = Query(None, description="Zeitstempel der letzten Meldung; zusammen mit before_id."),
    before_id: str | None = Query(
        None, min_length=1, max_length=36, description="ID der letzten Meldung; zusammen mit before_ts, ohne offset.",
    ),
) -> list[NotificationOut]:
    if (before_ts is None) != (before_id is None) or (before_ts is not None and offset != 0):
        raise HTTPException(status_code=422, detail="before_ts und before_id gemeinsam und ohne offset angeben.")
    before = None
    if before_ts is not None and before_id is not None:
        before = (before_ts.replace(tzinfo=UTC) if before_ts.tzinfo is None else before_ts.astimezone(UTC), before_id)
    viewer_id = _viewer_id(user)
    total = await notifications_service.notification_count(session, unread=unread, viewer_id=viewer_id)
    rows = await notifications_service.list_notifications(
        session, unread=unread, limit=limit, offset=offset, viewer_id=viewer_id, before=before, include_next=True,
    )
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Has-More"] = "true" if len(rows) > limit else "false"
    return [NotificationOut.from_model(n, viewer_id) for n in rows[:limit]]


# Muss vor `/{notification_id}` stehen, sonst fängt jene Route "unread-count" als ID ab.
@router.get("/unread-count", responses=error_responses(401, 403, 507))
async def get_unread_count(session: SessionDep, user: CurrentUser) -> dict[str, int]:
    """Zahl der ungelesenen Meldungen für den Zähler im Menü, ohne die Liste zu laden."""
    return {"unread": await notifications_service.unread_count(session, viewer_id=_viewer_id(user))}


@router.post(
    "/read-all",
    dependencies=[Depends(require_permission("notifications.write"))],
    responses=error_responses(401, 403, 507),
)
async def mark_all_read(session: SessionDep, user: CurrentUser) -> dict[str, int]:
    return {"marked": await notifications_service.mark_all_read(session, viewer_id=_viewer_id(user))}


@router.post(
    "/delete-read",
    dependencies=[Depends(require_permission("notifications.write"))],
    responses=error_responses(401, 403, 507),
)
async def delete_read_notifications(session: SessionDep, user: CurrentUser) -> dict[str, int]:
    """Löscht alle gelesenen Meldungen (ungelesene bleiben) und meldet die Anzahl. Gelöscht wird in Häppchen mit Commit
    dazwischen; scheitert eines, steht der Stand bis dahin als `failure` mit `interrupted` im Protokoll."""
    progress = notifications_service.DeleteProgress()
    try:
        deleted = await notifications_service.delete_read(session, progress=progress, viewer_id=_viewer_id(user))
    except (Exception, asyncio.CancelledError):
        if progress.deleted:
            await _audit_interrupted_delete(session, user.id, progress.deleted)
        raise
    if deleted:
        await _audit_deleted(session, user, target_id=None, detail={"count": deleted})
    return {"deleted": deleted}


@router.get("/{notification_id}", responses=error_responses(401, 403, 404, 507))
async def get_notification(notification_id: str, session: SessionDep, user: CurrentUser) -> NotificationOut:
    viewer_id = _viewer_id(user)
    row = await notifications_service.get_notification(session, notification_id, viewer_id=viewer_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannte Benachrichtigung.")
    return NotificationOut.from_model(row, viewer_id)


@router.post(
    "/read",
    dependencies=[Depends(require_permission("notifications.write"))],
    responses=error_responses(401, 403, 507),
)
async def mark_read(payload: MarkReadIn, session: SessionDep, user: CurrentUser) -> dict[str, int]:
    count = await notifications_service.mark_read(session, payload.ids, viewer_id=_viewer_id(user))
    return {"marked": count}


@router.delete(
    "/{notification_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_permission("notifications.write"))],
    responses=error_responses(401, 403, 404, 507),
)
async def delete_notification(notification_id: str, session: SessionDep, user: CurrentUser) -> Response:
    detail = await notifications_service.delete_for_log(session, notification_id, viewer_id=_viewer_id(user))
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannte Benachrichtigung.")
    await _audit_deleted(session, user, target_id=notification_id, detail=detail)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
