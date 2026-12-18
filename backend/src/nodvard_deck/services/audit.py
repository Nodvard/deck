"""Protokoll-Abfragen, Aufbewahrungsfrist und NDJSON-Export.

`core.audit.write_entry` bleibt der einzige Schreibweg; gelöscht wird nur jenseits der Frist (docs/03-DATA-MODEL.md §4).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import audit as core_audit
from ..core.audit import write_entry
from ..db import utcnow
from ..models import AuditEntry, HostMerge, User
from .notifications import ACCOUNT_TITLE_PREFIXES, is_foreign_account_notice
from .secret_expiry import legacy_notice_message

__all__ = [
    "RETENTION_KEY", "RETENTION_MAX_DAYS", "RETENTION_MIN_DAYS",
    "effective_retention_days", "hide_typed_names", "log", "list_entries", "purge_expired", "to_ndjson", "write_entry",
]

RETENTION_KEY = "audit.retention_days"
RETENTION_MIN_DAYS = 7
RETENTION_MAX_DAYS = 3650


async def log(session: AsyncSession, **kwargs) -> AuditEntry:  # noqa: ANN003
    """Dünner Alias auf `core.audit.write_entry`, damit Dienste nicht direkt gegen `core/` programmieren."""
    return await core_audit.write_entry(session, **kwargs)


async def list_entries(
    session: AsyncSession,
    *,
    actor_type: str | None = None,
    action: str | None = None,
    outcome: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    correlation_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    exclude_actions: list[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[AuditEntry]:
    stmt = select(AuditEntry).order_by(AuditEntry.ts.desc(), AuditEntry.id.desc())
    if actor_type is not None:
        stmt = stmt.where(AuditEntry.actor_type == actor_type)
    if action is not None:
        stmt = stmt.where(AuditEntry.action == action)
    if exclude_actions:
        stmt = stmt.where(AuditEntry.action.not_in(exclude_actions))
    if outcome is not None:
        stmt = stmt.where(AuditEntry.outcome == outcome)
    if target_type is not None:
        stmt = stmt.where(AuditEntry.target_type == target_type)
    if target_id is not None:
        if target_type == "host":
            source_ids = select(HostMerge.source_id).where(HostMerge.host_id == target_id)
            stmt = stmt.where((AuditEntry.target_id == target_id) | AuditEntry.target_id.in_(source_ids))
        else:
            stmt = stmt.where(AuditEntry.target_id == target_id)
    if correlation_id is not None:
        stmt = stmt.where(AuditEntry.correlation_id == correlation_id)
    if since is not None:
        stmt = stmt.where(AuditEntry.ts >= since)
    if until is not None:
        stmt = stmt.where(AuditEntry.ts <= until)
    stmt = stmt.limit(min(limit, 1000)).offset(max(offset, 0))

    result = await session.execute(stmt)
    return list(result.scalars().all())


LEGACY_UNKNOWN_NAME_REASONS = ("Unbekannter Benutzername.", "Eingabe zu lang.")
"""Gründe, mit denen ältere `login.failed`-Einträge den eingetippten Text als Akteur trugen."""


TYPED_NAME_TRACES = ("username_ref", "username_length")
"""Was neue Einträge über einen unbekannten Namen festhalten (`services.auth.unknown_login_audit`)."""


async def hide_typed_names(
    session: AsyncSession, entries: list[AuditEntry], *, keep_traces: bool = False
) -> list[AuditEntry]:
    """Schwärzt in Kopien der Einträge die Namen, die jemand bei einer Anmeldung eingetippt hat.

    Kennung und Länge bleiben nur mit `keep_traces` (Owner), sonst ließe sich ein Name erraten."""
    # Ältere Einträge trugen den Text selbst. Die Migration entfernt ihn; das Schwärzen bleibt als zweite Sicherung,
    # auch für den Owner.
    candidates = [
        e for e in entries
        if e.action in ("login.failed", "login.locked") and (
            (e.actor_type == "user" and (
                (e.action == "login.failed" and e.reason in LEGACY_UNKNOWN_NAME_REASONS)
                or (e.action == "login.locked" and "username" in (e.detail or {}))
            ))
            or (not keep_traces and any(k in (e.detail or {}) for k in TYPED_NAME_TRACES))
        )
    ]
    if not candidates:
        return entries
    ids = {e.actor_id for e in candidates if e.actor_type == "user"}
    known = set((await session.execute(select(User.id).where(User.id.in_(ids)))).scalars().all()) if ids else set()
    hidden: dict[str, SimpleNamespace] = {}
    for e in candidates:
        copy = SimpleNamespace(**{c.name: getattr(e, c.name) for c in AuditEntry.__table__.columns})
        copy.detail = {
            k: v for k, v in (e.detail or {}).items()
            if k != "username" and (keep_traces or k not in TYPED_NAME_TRACES)
        }
        if e.actor_type == "user" and e.actor_id not in known:
            copy.actor_type, copy.actor_id = "anonymous", "unbekannt"
        hidden[e.id] = copy
    return [hidden.get(e.id, e) for e in entries]  # type: ignore[misc]


# Felder in `user.*`-Einträgen, die ein Konto benennen oder seine Rollen zeigen.
ACCOUNT_DETAIL_KEYS = ("username", "roles")


def _hidden_keys(e: AuditEntry, viewer_id: str) -> tuple[str, ...]:
    detail = e.detail or {}
    if e.action.startswith("user.") and e.target_id != viewer_id:
        return tuple(k for k in ACCOUNT_DETAIL_KEYS if k in detail)
    # Titel gelöschter Kontomeldungen nennen das Konto; alte Einträge ohne Art erkennt man am Titel.
    if e.action == "notifications.deleted" and "title" in detail:
        if "notification_type" in detail:
            foreign = is_foreign_account_notice(detail, viewer_id)
        else:
            foreign = str(detail["title"]).startswith(ACCOUNT_TITLE_PREFIXES)
        if foreign:
            return ("title",)
    return ()


def hide_other_accounts(entries: list[AuditEntry], viewer_id: str) -> list[AuditEntry]:
    """Entfernt in Kopien der Einträge Namen, Rollen und Meldungstitel fremder Konten; eigene bleiben vollständig."""
    out: list[AuditEntry] = []
    for e in entries:
        hidden = _hidden_keys(e, viewer_id)
        if hidden:
            copy = SimpleNamespace(**{c.name: getattr(e, c.name) for c in AuditEntry.__table__.columns})
            copy.detail = {k: v for k, v in (e.detail or {}).items() if k not in hidden}
            e = copy  # type: ignore[assignment]
        out.append(e)
    return out


def hide_legacy_expiry_titles(entries: list[AuditEntry]) -> list[AuditEntry]:
    """Neutralisiert Titel gelöschter Ablauf-Erinnerungen im Protokoll und Export."""
    out: list[AuditEntry] = []
    for entry in entries:
        detail = entry.detail or {}
        title = detail.get("title")
        if entry.action == "notifications.deleted" and isinstance(title, str):
            message = legacy_notice_message(title)
            if message is not None:
                copy = SimpleNamespace(**{c.name: getattr(entry, c.name) for c in AuditEntry.__table__.columns})
                copy.detail = {**detail, "title": message[0]}
                entry = copy  # type: ignore[assignment]
        out.append(entry)
    return out


async def effective_retention_days(session: AsyncSession, *, fallback: int) -> int:
    """Aufbewahrungsdauer des Protokolls in Tagen: `audit.retention_days`, sonst `fallback`.

    Ein Wert außerhalb von 7 bis 3650 zählt als nicht gesetzt, damit nicht versehentlich fast alles gelöscht wird."""
    from . import settings as settings_service

    stored = await settings_service.get_global(session, RETENTION_KEY)
    if isinstance(stored, int) and not isinstance(stored, bool) and RETENTION_MIN_DAYS <= stored <= RETENTION_MAX_DAYS:
        return stored
    return fallback


async def purge_expired(session: AsyncSession, *, retention_days: int) -> int:
    """Löscht Einträge jenseits von `retention_days` (einzige Ausnahme vom Append-only) und gibt deren Zahl zurück."""
    cutoff = utcnow() - timedelta(days=retention_days)
    result = await session.execute(delete(AuditEntry).where(AuditEntry.ts < cutoff))
    await session.flush()
    return result.rowcount or 0


def to_ndjson(entries: list[AuditEntry], *, hide_output: bool = False) -> str:
    if not entries:
        return ""
    return "\n".join(core_audit.to_ndjson_line(e, hide_output=hide_output) for e in entries) + "\n"
