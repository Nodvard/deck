"""Registry-Sync sowie Laden und Entladen von Extensions; jede Phase fängt ihre eigenen Fehler und setzt
`state=error` (docs/02 §1)."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import importlib
import logging
import os
import re
import sys
import unicodedata
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, FastAPI
from nodvard_sdk import AdoptSpec, ExtensionManifest, is_compatible
from nodvard_sdk.capabilities import NotificationChannel
from nodvard_sdk.errors import error_message
from nodvard_sdk.manifest import ID_RE, KNOWN_PERMISSIONS, permission_scope_error, validate_permission
from nodvard_sdk.version import API_VERSION as SDK_API_VERSION
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.routing import BaseRoute

from nodvard_sdk.types import Event

from ..config import Settings
from ..core import known_actors, rbac
from ..core.events import get_event_bus
from ..db import utcnow
from ..db.session import release_connection, session_scope
from ..edition import of as edition_of
from ..ext.context import build_context, is_local_scope, outbound_scope
from ..ext.discovery import LEGACY_BLOCKING_PERMISSIONS, DiscoveredExtension, discover_all, resolve_legacy
from ..ext.old_names import old_import_error
from ..ext.root_helpers import read_root_helper
from ..ext.runtime import ExtensionRuntime, LoadedExtension, get_extension_runtime
from ..ext.tables import TABLE_OWNERS_KEY, UNRESOLVED_TABLE_OWNER
from ..models import Action, AuditEntry, DashboardLayout, ExtensionRecord, Notification, Secret, Setting
from . import audit as audit_service
from . import settings as settings_service

if TYPE_CHECKING:
    from .notifications import PreparedDelivery

log = logging.getLogger(__name__)

# Globale Einstellung `extension.untouched.<Speicher-Kennung>`: neu entdeckt und seither von niemandem ein- oder
# ausgeschaltet. Nur dann darf der Kern die Erweiterung bei einem Anlass aus `enable_on` selbst einschalten; ältere
# Erweiterungen haben den Eintrag nie und bleiben, wie jemand sie hinterlassen hat.
UNTOUCHED_KEY_PREFIX = "extension.untouched."
# Globale Einstellung `extension.takeover_allowed.<Kennung>:<frühere Kennung>` mit `{source, permissions}`: Ein Admin
# hat erlaubt, dass die Erweiterung mit dieser Quelle und diesen Rechten die Daten unter der Kennung übernimmt (siehe
# `_takeovers_awaiting_consent`).
TAKEOVER_KEY_PREFIX = "extension.takeover_allowed."
REMOVAL_NOTIFIED_KEY_PREFIX = "extension.removal_notified."
REMOVAL_DELIVERY_KEY_PREFIX = "extension.removal_delivery."
CHANNEL_PROVIDER_KEY_PREFIX = "extension.notification_channel."
LAST_STORE_ID_KEY_PREFIX = "extension.last_store_id."
# Offene Rechte und Meldungs-ID je Speicher-Kennung, damit eine Bestätigung auch den Versand beendet.
PERMISSION_NOTICE_KEY_PREFIX = "extension.permission_notice."
# Globale Einstellung `extension.permission_review.<Speicher-Kennung>`: Die Zeile gehörte vor einem Start nicht genau
# diesem mitgelieferten Modul. Neue Rechte bestätigt dann erst der Admin, nicht das Update.
PERMISSION_REVIEW_KEY_PREFIX = "extension.permission_review."
# Rechte aus dem Manifest, die nichts freigeben, je Speicher-Kennung: Gewarnt wird nur, wenn sich die Liste ändert.
IGNORED_PERMISSIONS_KEY_PREFIX = "extension.ignored_permissions."
# Text aus einem fremden Manifest erscheint in Protokoll und Meldung nur begrenzt.
IGNORED_SHOWN_COUNT = 5
IGNORED_SHOWN_LENGTH = 80
_HIDDEN_CHARACTERS = frozenset({"Cc", "Cf", "Zl", "Zp"})  # Steuer-, Format- und Umbruchzeichen
BOOT_NOTICE_TYPES = ("deck.extension_removed", "deck.extension_permissions")
# Die Frist lässt dem Push-Kanal seine 18 Sekunden für Aliasauflösung und Versand bei Matrix.
REMOVAL_DELIVERY_TIMEOUT_S = 25.0


class ExtensionLoadError(Exception):
    pass


class PermissionConfirmationRequired(Exception):
    pass


async def get_record(session: AsyncSession, ext_id: str) -> ExtensionRecord | None:
    """Die Registry-Zeile zu einer Kennung (heutige oder alte), ein verwaister Zwilling kommt nie zurück."""
    # Einzelzugriffe auf die Registry laufen nur hierüber, ein Test verbietet sie sonst.
    return await session.get(ExtensionRecord, get_extension_runtime().store_id(ext_id))


async def get_record_updated_at(session: AsyncSession, store_id: str) -> datetime | None:
    """Liest den aktuellen Änderungszeitpunkt zur Speicher-Kennung aus der Datenbank."""
    return await session.scalar(select(ExtensionRecord.updated_at).where(ExtensionRecord.id == store_id))


async def _refresh_record(session: AsyncSession, ext_id: str) -> None:
    """Liest die Zeile neu, falls die Sitzung sie schon vor dem Warten auf die Modulsperre geladen hatte; eigene
    ungespeicherte Änderungen bleiben."""
    record = await get_record(session, ext_id)
    if record is not None and record not in session.dirty:
        await session.refresh(record)


async def get_records(session: AsyncSession, ext_ids: Iterable[str]) -> dict[str, ExtensionRecord]:
    """Die Registry-Zeilen zu mehreren Kennungen mit einer Abfrage; Kennungen ohne Zeile fehlen im Ergebnis."""
    runtime = get_extension_runtime()
    row_ids = {ext_id: runtime.store_id(ext_id) for ext_id in ext_ids}
    if not row_ids:
        return {}
    rows = (await session.execute(select(ExtensionRecord).where(ExtensionRecord.id.in_(set(row_ids.values()))))).scalars().all()
    by_row = {row.id: row for row in rows}
    return {ext_id: by_row[row_id] for ext_id, row_id in row_ids.items() if row_id in by_row}


async def is_stale_twin_address(session: AsyncSession, ext_id: str) -> bool:
    """Hat `ext_id` eine eigene Registry-Zeile, während ein anderer Eintrag für das Modul gilt?"""
    runtime = get_extension_runtime()
    if not runtime.is_stale_twin(ext_id) and ext_id not in runtime.missing_bundled_twins:
        return False
    return await session.get(ExtensionRecord, ext_id) is not None


def _display_name(record: ExtensionRecord, fallback: str) -> str:
    name = record.manifest.get("name") if isinstance(record.manifest, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else fallback


def is_missing_bundled(runtime: ExtensionRuntime, record: ExtensionRecord) -> bool:
    """Eine mitgelieferte Erweiterung ohne Fund, Ablehnungsgrund oder wartende Übernahme."""
    name = runtime.canonical(record.id)
    found = runtime.discovered.get(name)
    return (
        record.source == "bundled"
        and (found is None or not found.ok)
        and name not in runtime.refused
        and record.id not in runtime.refused_old
        and not takeover_requests(record)
    )


def is_gone_bundled(runtime: ExtensionRuntime, record: ExtensionRecord) -> bool:
    return runtime.bundled_scan_complete and is_missing_bundled(runtime, record)


async def removal_notified_ids(session: AsyncSession) -> set[str]:
    """Speicher-Kennungen, zu denen Deck eine Meldung über das Fehlen gespeichert hat."""
    rows = (await session.execute(select(Setting.key).where(
        Setting.scope == "global", Setting.user_id == "", Setting.key.startswith(REMOVAL_NOTIFIED_KEY_PREFIX),
    ))).scalars().all()
    return {key[len(REMOVAL_NOTIFIED_KEY_PREFIX):] for key in rows}


async def _clear_removal_notice(session: AsyncSession, record_id: str) -> None:
    row = await session.get(Setting, (REMOVAL_NOTIFIED_KEY_PREFIX + record_id, "global", ""))
    if row is not None:
        await session.delete(row)
        await session.flush()


async def _failed_channel_providers(session: AsyncSession, *, completed_providers: Iterable[str] = ()) -> set[str]:
    """Module mit Push-Kanal, die gerade nicht geladen sind und auf deren Rückkehr eine Meldung warten soll."""
    runtime = get_extension_runtime()
    delivered = {runtime.canonical(provider) for provider in completed_providers}
    providers = set()
    failed = await session.scalars(select(ExtensionRecord).where(
        ExtensionRecord.state.in_(("enabled", "error")), ExtensionRecord.last_error.is_not(None),
    ))
    for record in failed:
        if (runtime.is_stale_twin(record.id) or record.id in runtime.missing_bundled_twins
                or is_gone_bundled(runtime, record)):
            continue
        known = await settings_service.get_global(session, CHANNEL_PROVIDER_KEY_PREFIX + record.id)
        if known is None:
            # Vor dem ersten erfolgreichen Start nach dem Update zeigen nur bisherige Zustellungen und die gespeicherten
            # Push-Kanal-Rechte, ob das Modul einen Kanal anbietet.
            permissions = record.manifest.get("permissions") if isinstance(record.manifest, dict) else None
            known = runtime.canonical(record.id) in delivered or any(
                "secrets.read:push-kanal:*" in grants and (
                    "notify.send" in grants or (record.source == "bundled" and "net.outbound" in grants)
                )
                for grants in map(valid_grants, (permissions, record.granted_permissions))
            )
        if known is True:
            providers.add(runtime.canonical(record.id))
    return providers


async def _queue_boot_notice(session: AsyncSession, delivery: PreparedDelivery) -> None:
    """Merkt eine Meldung des Starts vor. Zugestellt wird sie erst nach dem Laden (`dispatch_removal_notices`)."""
    runtime = get_extension_runtime()
    providers = {ext_id for ext_id, _ in runtime.capabilities.query_named(NotificationChannel)}
    if not delivery.suppressed:
        providers.update(await _failed_channel_providers(session))
    await settings_service.set_global(
        session, REMOVAL_DELIVERY_KEY_PREFIX + delivery.row.id,
        {"suppressed": delivery.suppressed, "providers": sorted(providers)},
    )


async def _save_removal_notice(session: AsyncSession, record_id: str, name: str) -> None:
    from . import notifications as notifications_service

    key = REMOVAL_NOTIFIED_KEY_PREFIX + record_id
    try:
        if await session.get(Setting, (key, "global", "")) is not None:
            return
        delivery = await notifications_service.prepare_delivery(
            session,
            title=f"Erweiterung {name} beim Start nicht verfügbar",
            body=(
                f"Beim Start war die Erweiterung {name} in der installierten Version nicht enthalten. "
                "Ihre Daten bleiben erhalten."
            ),
            severity="info",
            payload={"notification_type": "deck.extension_removed", "path": "/settings/extensions"},
        )
        # Der eindeutige Schlüssel verhindert auch bei gleichzeitigen Starts eine doppelte Meldung.
        session.add(Setting(key=key, scope="global", user_id="", value={"value": True}))
        await _queue_boot_notice(session, delivery)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - eine fehlgeschlagene Meldung darf den Start nicht stoppen
        await session.rollback()
        log.warning("Meldung zur entfallenen Erweiterung '%s' fehlgeschlagen (%s)", record_id, type(exc).__name__)


async def _cancel_permission_delivery(session: AsyncSession, marker: object) -> None:
    if isinstance(marker, dict) and isinstance(marker.get("notification_id"), str):
        key = REMOVAL_DELIVERY_KEY_PREFIX + marker["notification_id"]
        pending = await session.get(Setting, (key, "global", ""))
        if pending is not None:
            await session.delete(pending)


async def _save_permission_notice(session: AsyncSession, record_id: str, name: str, missing: list[str]) -> None:
    """Meldet einmal je Rechteliste, dass ein selbst installiertes Modul auf die Bestätigung neuer Rechte wartet."""
    from . import notifications as notifications_service

    key = PERMISSION_NOTICE_KEY_PREFIX + record_id
    try:
        previous = await settings_service.get_global(session, key)
        previous_permissions = previous.get("permissions") if isinstance(previous, dict) else previous
        if previous_permissions == sorted(missing):
            return
        await _cancel_permission_delivery(session, previous)
        delivery = await notifications_service.prepare_delivery(
            session,
            title=f"Modul {name} wartet auf neue Rechte",
            body=(
                f"{name} fordert neue Rechte an und bleibt pausiert, bis du sie bestätigst: {', '.join(missing)}. "
                "Prüfe die Rechte unter Einstellungen → Erweiterungen und schalte das Modul dort erneut ein."
            ),
            severity="warning",
            payload={"notification_type": "deck.extension_permissions", "path": "/settings/extensions"},
        )
        await settings_service.set_global(session, key, {"permissions": sorted(missing), "notification_id": delivery.row.id})
        await _queue_boot_notice(session, delivery)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - eine fehlgeschlagene Meldung darf den Start nicht stoppen
        await session.rollback()
        log.warning("Meldung zu offenen Rechten von '%s' fehlgeschlagen (%s)", record_id, type(exc).__name__)


async def _clear_permission_notice(session: AsyncSession, record_id: str) -> None:
    row = await session.get(Setting, (PERMISSION_NOTICE_KEY_PREFIX + record_id, "global", ""))
    if row is not None:
        if isinstance(row.value, dict):
            await _cancel_permission_delivery(session, row.value.get("value"))
        await session.delete(row)
        await session.flush()


async def _permission_notice_action(session: AsyncSession, notification_id: str) -> Literal["send", "defer", "discard"]:
    runtime = get_extension_runtime()
    markers = await session.scalars(select(Setting).where(
        Setting.scope == "global", Setting.user_id == "",
        Setting.key.startswith(PERMISSION_NOTICE_KEY_PREFIX, autoescape=True),
    ))
    for row in markers:
        marker = row.value.get("value") if isinstance(row.value, dict) else None
        if not isinstance(marker, dict) or marker.get("notification_id") != notification_id:
            continue
        record_id = row.key[len(PERMISSION_NOTICE_KEY_PREFIX):]
        record = await get_record(session, record_id)
        if record is None or record.id != record_id or record.state != "enabled":
            return "discard"
        ext_id = runtime.canonical(record_id)
        if ext_id not in runtime.discovered:
            # Erst mit dem Manifest lässt sich prüfen, ob dieselben Rechte noch offen sind.
            return "defer"
        if ext_id in runtime.awaiting_permissions and (missing := pending_permissions(record)):
            if sorted(missing) == marker.get("permissions"):
                return "send"
        return "discard"
    return "discard"


async def _dispatch_removal_notice(session: AsyncSession, key: str) -> None:
    from . import notification_types
    from . import notifications as notifications_service

    pending = await session.get(Setting, (key, "global", ""))
    if pending is None:
        return
    row = await notifications_service.get_notification(session, key[len(REMOVAL_DELIVERY_KEY_PREFIX):])
    if (
        row is None
        or not isinstance(row.payload, dict)
        or row.payload.get("notification_type") not in BOOT_NOTICE_TYPES
    ):
        await session.delete(pending)
        return
    if row.payload["notification_type"] == "deck.extension_permissions":
        action = await _permission_notice_action(session, row.id)
        if action == "defer":
            return
        if action == "discard":
            await session.delete(pending)
            return

    value = pending.value.get("value") if isinstance(pending.value, dict) else None
    job = value if isinstance(value, dict) else {}
    saved = job.get("completed")
    completed: dict[str, notifications_service.DeliveryOutcome] = {}
    if isinstance(saved, dict):
        for target, outcome in saved.items():
            if (
                isinstance(outcome, list) and len(outcome) == 3 and isinstance(outcome[0], str)
                and outcome[1] in ("sent", "failed", "skipped")
                and (outcome[2] is None or isinstance(outcome[2], str))
            ):
                completed[target] = (outcome[0], outcome[1], outcome[2])
    preferences = await settings_service.get_global(session, notification_types.SETTING_KEY, {})
    delivery = notifications_service.PreparedDelivery(
        row, job.get("suppressed") is True, notification_types.preferences_or_empty(preferences),
    )
    runtime = get_extension_runtime()
    available = {ext_id for ext_id, _ in runtime.capabilities.query_named(NotificationChannel)}
    unavailable = set()
    if not delivery.suppressed:
        # Ältere Aufträge können Module ohne Kanal in ihrer Anbieterliste enthalten, deshalb zählt der heutige Stand.
        unavailable = await _failed_channel_providers(
            session, completed_providers=(target.partition("/")[0] for target in completed),
        ) - available
    providers = sorted(available | unavailable)
    if providers != job.get("providers"):
        job = {**job, "providers": providers}
        await settings_service.set_global(session, key, job)
    await release_connection(session)
    lock = asyncio.Lock()

    async def checkpoint(target: str, outcome: notifications_service.DeliveryOutcome) -> None:
        async with lock:
            updated = {**completed, target: outcome}
            await settings_service.set_global(session, key, {**job, "completed": updated})
            await session.commit()
            completed[target] = outcome

    @asynccontextmanager
    async def finalize(_suppressed: bool) -> AsyncIterator[None]:
        # Auftrag und Zustellprotokoll werden gemeinsam abgeschlossen.
        await session.delete(pending)
        yield

    await notifications_service.dispatch(
        session, delivery, finalize=finalize, completed=completed, checkpoint=checkpoint,
        target_timeout_s=REMOVAL_DELIVERY_TIMEOUT_S, defer_finalize=bool(unavailable),
    )


async def dispatch_removal_notices(notices: list[str]) -> None:
    for key in notices:
        try:
            async with session_scope() as session:
                await _dispatch_removal_notice(session, key)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "Versand der Wegfallmeldung '%s' fehlgeschlagen (%s)", key[len(REMOVAL_DELIVERY_KEY_PREFIX):],
                type(exc).__name__,
            )


async def _clear_untouched(session: AsyncSession, ext_id: str) -> None:
    row = await session.get(Setting, (UNTOUCHED_KEY_PREFIX + ext_id, "global", ""))
    if row is not None:
        await session.delete(row)
        await session.flush()


async def record_user_choice(session: AsyncSession, ext_id: str) -> None:
    """Jemand hat die Erweiterung bewusst ein- oder ausgeschaltet; der Kern schaltet sie nie mehr selbst ein."""
    await _clear_untouched(session, get_extension_runtime().store_id(ext_id))


def public_route_prefixes(ext_id: str) -> list[str]:
    """Adressen (`/api/v1/ext/<id>/...`), die die geladene Erweiterung ohne Anmeldung anbietet, samt alter Kennungen."""
    runtime = get_extension_runtime()
    ext_id = runtime.canonical(ext_id)
    loaded = runtime.loaded.get(ext_id)
    api = getattr(getattr(loaded, "ctx", None), "api", None)
    prefixes = list(getattr(api, "public_prefixes", None) or [])
    own = f"/api/v1/ext/{ext_id}"
    return prefixes + [
        f"/api/v1/ext/{old}{p[len(own):]}"
        for old in runtime.legacy_ids_of(ext_id)
        for p in prefixes
        if p == own or p.startswith(own + "/")
    ]


async def auto_enable_for(
    app: FastAPI, session: AsyncSession, settings: Settings, trigger: str, *, user_id: str | None = None
) -> list[str]:
    """Schaltet unberührte Erweiterungen mit bestätigten Rechten und `trigger` in `enable_on` ein."""
    enabled: list[str] = []
    runtime = get_extension_runtime()
    try:
        records = (await session.execute(select(ExtensionRecord).where(ExtensionRecord.state == "disabled"))).scalars().all()
        for record in list(records):
            if runtime.is_stale_twin(record.id):
                continue  # gehört zu einer umbenannten Erweiterung, die eine andere Zeile nutzt
            if trigger not in ((record.manifest or {}).get("enable_on") or []):
                continue
            if await session.get(Setting, (UNTOUCHED_KEY_PREFIX + record.id, "global", "")) is None:
                continue
            ext_id = runtime.canonical(record.id)
            if not _allowed_in_edition(runtime, settings, ext_id):
                continue
            found = runtime.discovered.get(ext_id)
            if found is None or not found.ok:
                # Fehlt gerade (etwa nach Rückweg aufs alte Image): nichts anfassen, der Anlass gilt später wieder.
                continue
            if not record.granted_permissions or _uncovered(found.manifest.permissions, record.granted_permissions):
                continue
            # Gilt auch bei Fehlschlag als entschieden: ein zweiter Versuch beim nächsten Zugang wäre nur Lärm.
            await _clear_untouched(session, record.id)
            # Wer die Modulsperre hält, muss noch schreiben können; offene Schreibvorgänge hier würden ihn aussperren.
            await release_connection(session)
            try:
                await enable_extension(app, session, settings, ext_id, at_boot=True)
                await _announce_current(session)
            except Exception:  # noqa: BLE001 - der Aufrufer darf daran nie scheitern
                log.exception("Automatisches Einschalten von '%s' fehlgeschlagen", ext_id)
                record.state = "error"
                record.last_error = "Automatisches Einschalten fehlgeschlagen."
                record.last_error_at = utcnow()
            ok = record.state == "enabled"
            if ok:
                enabled.append(ext_id)
            public_routes = public_route_prefixes(ext_id)
            await audit_service.log(
                session, actor_type="user" if user_id else "system", actor_id=user_id or "system",
                action="extension.auto_enabled", outcome="success" if ok else "failure",
                target_type="extension", target_id=ext_id,
                detail={
                    "trigger": trigger,
                    **({} if ok else {"error": (record.last_error or "")[:300]}),
                    **({"public_routes": public_routes} if public_routes else {}),
                },
            )
    except Exception:  # noqa: BLE001
        log.exception("Automatisches Einschalten (%s) fehlgeschlagen", trigger)
    return enabled


BROKEN_MANIFEST = "Die Beschreibungsdatei (extension.toml) dieser Erweiterung ist ungültig und wird nicht gelesen."


def _stored_manifest(manifest: ExtensionManifest) -> dict:
    # Leere Listen und die Vorgaben für Hilfsskripte bleiben in gespeicherten Manifesten weg.
    data = manifest.model_dump(mode="json", by_alias=True)
    for key in ("legacy_ids", "adopts"):
        if not data.get(key):
            data.pop(key, None)
    if data.get("root_helper") is None:
        data.pop("root_helper", None)
    else:
        if not data["root_helper"].get("calls_any_version"):
            data["root_helper"].pop("calls_any_version", None)
        if not data["root_helper"].get("features_since"):
            data["root_helper"].pop("features_since", None)
        if data["root_helper"].get("sudo_fallback", True):
            data["root_helper"].pop("sudo_fallback", None)
    return data


def _configured(section: dict, schema: dict | None) -> bool:
    properties = (schema or {}).get("properties") or {}
    defaults = {key: spec["default"] for key, spec in properties.items() if isinstance(spec, dict) and "default" in spec}
    return any(
        value not in (None, "", False, [], {}) and (key not in defaults or value != defaults[key])
        for key, value in section.items()
    )


async def _adopt_widgets(session: AsyncSession, source: str, target: str, widgets: dict[str, str]) -> int:
    if not widgets:
        return 0
    moved = 0
    for layout in (await session.execute(select(DashboardLayout))).scalars():
        items = list(layout.items or [])
        present = {(i.get("ext_id"), i.get("widget_id")) for i in items if isinstance(i, dict)}
        changed = False
        out = []
        for item in items:
            if isinstance(item, dict) and item.get("ext_id") == source and item.get("widget_id") in widgets:
                changed = True
                key = (target, widgets[item["widget_id"]])
                if key in present:
                    continue
                present.add(key)
                item = {**item, "ext_id": target, "widget_id": key[1]}
                moved += 1
            out.append(item)
        if changed:
            layout.items = out
    return moved


async def _adopt_secrets(session: AsyncSession, manifest: ExtensionManifest, source: str, labels: list[str]) -> int:
    moved = unreadable = 0
    for label in labels:
        if not rbac.has_permission(manifest.permissions, f"secrets.read:{label}"):
            unreadable += 1
            continue
        secret = (await session.execute(select(Secret).where(Secret.label == label))).scalar_one_or_none()
        if secret is not None and secret.owner_ext_id == source:
            secret.owner_ext_id = manifest.id
            moved += 1
    if unreadable:
        # Die Bezeichnungen stehen bewusst nicht im Protokoll: Es soll nichts aus dem Tresor nennen.
        log.warning(
            "Erweiterung '%s' übernimmt Tresor-Einträge von '%s' nicht, weil ihr das Recht secrets.read dafür fehlt "
            "(Anzahl: %d, siehe adopts im Manifest).", manifest.id, source, unreadable,
        )
    return moved


def valid_grants(granted: object) -> list[str]:
    """Eine beschädigte Freigabeliste zählt vollständig als unbestätigt. Rechte, deren Bereich nichts freigibt, fallen
    weg: Ältere Versionen haben sie aus dem Manifest in die Freigabe übernommen."""
    if not isinstance(granted, list) or not all(isinstance(p, str) for p in granted):
        return []
    usable = [p for p in granted if p.partition(":")[0] not in KNOWN_PERMISSIONS or permission_scope_error(p) is None]
    try:
        for permission in usable:
            validate_permission(permission)
    except ValueError:
        return []
    return usable


def _plain(value: str, limit: int) -> str:
    """Text aus einem fremden Manifest für Protokoll und Meldung: ohne Steuer- und Umbruchzeichen, gekürzt."""
    kept = "".join(ch for ch in value if unicodedata.category(ch) not in _HIDDEN_CHARACTERS)
    return kept if len(kept) <= limit else kept[:limit - 1] + "…"


async def _note_ignored_permissions(session: AsyncSession, record_id: str, manifest: ExtensionManifest) -> None:
    """Warnt einmal je Liste, wenn das Manifest Rechte nennt, die nichts freigeben. Das Modul läuft ohne sie."""
    key = IGNORED_PERMISSIONS_KEY_PREFIX + record_id
    entries = sorted({_plain(p, IGNORED_SHOWN_LENGTH) for p in manifest.ignored_permissions})
    shown = entries[:IGNORED_SHOWN_COUNT]
    if len(entries) > IGNORED_SHOWN_COUNT:
        shown.append(f"{len(entries) - IGNORED_SHOWN_COUNT} weitere")
    known = await settings_service.get_global(session, key)
    if known == shown or (known is None and not shown):
        return
    if not shown:
        row = await session.get(Setting, (key, "global", ""))
        if row is not None:
            await session.delete(row)
        return
    listing = ", ".join(shown)
    log.warning("Erweiterung '%s' nennt Rechte, die nichts freigeben, und läuft ohne sie: %s", manifest.id, listing)
    name = _plain(manifest.name, IGNORED_SHOWN_LENGTH)
    session.add(Notification(
        severity="warning", title=f"Modul {name}: Rechte ohne Wirkung",
        body=(
            f"{name} nennt Rechte, die nichts freigeben: {listing}. Das Modul läuft ohne sie. "
            "net.outbound braucht nach dem Doppelpunkt ein IP-Netz wie 192.168.1.0/24, und kein Bereich darf leer sein. "
            "Bitte den Anbieter, das Manifest zu korrigieren."
        ),
        payload={"path": "/settings/extensions"},
    ))
    await settings_service.set_global(session, key, shown)


def _uncovered(permissions: Iterable[str], granted: object) -> list[str]:
    have = valid_grants(granted)
    networks = [network for p in have if (network := outbound_scope(p)) is not None]
    missing = []
    for permission in permissions:
        requested = outbound_scope(permission)
        if requested is not None:
            local = is_local_scope(requested)
            if any(
                requested.version == network.version and requested.subnet_of(network)
                and (not local or is_local_scope(network))
                for network in networks
            ):
                continue
            if local:
                missing.append(permission)
                continue
        if not rbac.has_permission(have, permission):
            missing.append(permission)
    return missing


def pending_permissions(record: ExtensionRecord) -> list[str]:
    """Noch nicht bestätigte Rechte des installierten Moduls."""
    runtime = get_extension_runtime()
    found = runtime.discovered.get(runtime.canonical(record.id))
    if found is None or found.manifest is None or not is_compatible(found.manifest.api_version):
        return []
    return _uncovered(found.manifest.permissions, record.granted_permissions)


async def _adopt(
    session: AsyncSession, d: DiscoveredExtension, record: ExtensionRecord, existing: set[str], sources: dict[str, str],
) -> bool:
    # Übernommen wird nur aus Zeilen von vor diesem Start und nur unter mitgelieferten Modulen: Ein nachinstalliertes
    # Paket bekommt so nie Einstellungen, Kacheln oder Tresor-Einträge eines anderen Moduls. Eingeschaltet wird nur,
    # wenn die Quelle alle Rechte des neuen Moduls hatte.
    manifest = d.manifest
    assert manifest is not None  # nur für gültige Funde
    adopted = False
    for spec in manifest.adopts:
        source = await session.get(ExtensionRecord, spec.from_) if spec.from_ in existing else None
        if source is None:
            continue
        if d.source != "bundled" or sources.get(d.id) != "bundled" or sources.get(source.id, source.source) != "bundled":
            log.warning(
                "Erweiterung '%s' (%s) übernimmt nichts von '%s': nur mitgelieferte Module übernehmen voneinander.",
                record.id, d.source, spec.from_,
            )
            continue
        adopted = True
        section = (source.settings or {}).get(spec.settings) if spec.settings else None
        took_settings = isinstance(section, dict) and bool(section)
        if took_settings:
            record.settings = {**(record.settings or {}), **copy.deepcopy(section)}
        # Eingeschaltet nur, wo der Teil wirklich in Gebrauch war.
        configured = _configured(section, manifest.settings_schema) if isinstance(section, dict) else spec.settings is None
        # Mehr Rechte, als die Quelle hatte, gibt es nur durch bewusstes Einschalten.
        extra = _uncovered(manifest.permissions, source.granted_permissions)
        enabled = source.state == "enabled" and configured and not extra
        if extra and source.state == "enabled" and configured:
            log.warning("Erweiterung '%s' bleibt aus: '%s' hatte diese Rechte nicht: %s", record.id, spec.from_, extra)
        if enabled:
            record.state = "enabled"
            record.granted_permissions = list(manifest.permissions)
        widgets = await _adopt_widgets(session, spec.from_, record.id, spec.widgets)
        secrets = await _adopt_secrets(session, manifest, spec.from_, spec.secrets)
        log.info("Erweiterung '%s' übernimmt einen Teil von '%s'.", record.id, spec.from_)
        await audit_service.log(
            session, actor_type="system", actor_id="system", action="extension.adopted", outcome="success",
            target_type="extension", target_id=record.id,
            detail={
                "from": spec.from_, "settings": took_settings, "enabled": enabled, "widgets": widgets, "secrets": secrets,
                "extra_permissions": extra,
            },
        )
    return adopted


async def _find_record(session: AsyncSession, d: DiscoveredExtension) -> ExtensionRecord | None:
    # Jede weitere Zeile einer alten Kennung ist ein verwaister Zwilling und bleibt liegen.
    assert d.manifest is not None  # nur für gültige Funde
    chosen: ExtensionRecord | None = None
    for candidate in (d.id, *d.manifest.legacy_ids):
        record = await session.get(ExtensionRecord, candidate)
        if record is None:
            continue
        if chosen is None:
            chosen = record
            if candidate != d.id:
                log.info("Erweiterung '%s' nutzt den gespeicherten Stand von '%s'.", d.id, candidate)
        else:
            log.info(
                "Erweiterung '%s' nutzt die Zeile '%s'; die Zeile der alten Kennung '%s' bleibt unverändert "
                "liegen und wird nicht geladen.", d.id, chosen.id, candidate,
            )
    return chosen


def _takeover_key(ext_id: str, old: str) -> str:
    return f"{TAKEOVER_KEY_PREFIX}{ext_id}:{old}"


def stored_manifest_id(record: ExtensionRecord) -> str:
    """Kennung im zuletzt gespeicherten Manifest, ersatzweise die Kennung der Registry-Zeile."""
    stored = record.manifest.get("id") if isinstance(record.manifest, dict) else None
    return stored if isinstance(stored, str) and stored else record.id


def _stored_manifest_ids(record: ExtensionRecord) -> list[str]:
    legacy = record.manifest.get("legacy_ids") if isinstance(record.manifest, dict) else None
    names = [stored_manifest_id(record), *(legacy if isinstance(legacy, list) else [])]
    return [name for name in names if isinstance(name, str)]


def _ids_of(record: ExtensionRecord) -> set[str]:
    """Die Kennungen, unter denen die Zeile Daten hält: ihre `id` und die aus dem gespeicherten Manifest."""
    return {record.id, *_stored_manifest_ids(record)}


async def _missing_bundled_twins(
    session: AsyncSession, runtime: ExtensionRuntime, records: list[ExtensionRecord],
) -> dict[str, str]:
    absent = [r for r in records if r.source == "bundled" and runtime.canonical(r.id) not in runtime.discovered]
    absent_by_id = {r.id: r for r in absent}
    missing = {r.id for r in absent if is_gone_bundled(runtime, r)}
    related_ids: dict[str, set[str]] = {}
    for record in absent:
        related = _ids_of(record) & absent_by_id.keys()
        if len(related) > 1:
            for name in related:
                related_ids.setdefault(name, set()).update(related)

    manifests: dict[str, list[ExtensionRecord]] = {}
    for record in absent:
        if record.id in related_ids:
            manifests.setdefault(stored_manifest_id(record), []).append(record)

    selections: list[tuple[bool, datetime, ExtensionRecord]] = []
    markers: dict[str, Setting] = {}
    for ext_id, history in manifests.items():
        key = LAST_STORE_ID_KEY_PREFIX + ext_id
        selection = await session.get(Setting, (key, "global", ""))
        value = selection.value if selection is not None and isinstance(selection.value, dict) else {}
        last_store_id = value.get("value")
        chosen = None
        if isinstance(last_store_id, str) and any(last_store_id in related_ids[r.id] for r in history):
            chosen = absent_by_id[last_store_id]
        selected_at = selection.updated_at if selection is not None else None
        recorded = chosen is not None and selected_at is not None and value.get("inferred") is not True
        if chosen is None or selected_at is None:
            chosen = max(history, key=lambda r: (r.updated_at, r.id))
            selected_at = chosen.updated_at
            if selection is None:
                # Ladefehler können den Zeitstempel der Registry-Zeile schon bei einem unvollständigen Scan ändern.
                selection = Setting(
                    key=key, scope="global", user_id="", value={"value": chosen.id, "inferred": True},
                    updated_at=selected_at,
                )
                session.add(selection)
        markers[ext_id] = selection
        if chosen.id in missing:
            selections.append((recorded, selected_at, chosen))
        else:
            eligible = [r for r in history if r.id in missing]
            if eligible:
                fallback = max(eligible, key=lambda r: (r.updated_at, r.id))
                selections.append((False, fallback.updated_at, fallback))

    recorded_at: dict[str, datetime] = {}
    for recorded, at, chosen in selections:
        if recorded:
            recorded_at[chosen.id] = max(at, recorded_at.get(chosen.id, at))
    rollback_ids = {
        ext_id for ext_id, history in manifests.items()
        if ext_id in missing and absent_by_id[ext_id] in history and related_ids[ext_id] & recorded_at.keys()
    }
    if rollback_ids:
        last_enables = await session.execute(
            select(AuditEntry.target_id, func.max(AuditEntry.ts)).where(
                AuditEntry.target_id.in_(rollback_ids), AuditEntry.target_type == "extension",
                AuditEntry.action == "extension.enabled", AuditEntry.actor_type == "user",
                AuditEntry.outcome == "success", AuditEntry.detail["state"].as_string() == "enabled",
            ).group_by(AuditEntry.target_id),
        )
        for ext_id, enabled_at in last_enables:
            record = absent_by_id[ext_id]
            latest_selection = max(recorded_at[row_id] for row_id in related_ids[ext_id] & recorded_at.keys())
            if enabled_at > latest_selection and enabled_at >= record.created_at:
                # Auch ein Image ohne Auswahlmerker protokolliert das Einschalten unter seiner eigenen Kennung.
                marker = markers[ext_id]
                marker.value = {"value": record.id}
                marker.updated_at = enabled_at
                selections.append((True, enabled_at, record))

    # Auch ein Manifest unter einer inzwischen alten Kennung kann noch dieselben Zeilen nennen.
    twins: dict[str, str] = {}
    for _, _, chosen in sorted(selections, key=lambda item: (item[0], item[1], item[2].id), reverse=True):
        if chosen.id in missing:
            ids = related_ids[chosen.id] & missing
            twins.update((row_id, chosen.id) for row_id in ids - {chosen.id})
            missing.difference_update(ids)
    return twins


def _foreign(record: ExtensionRecord, d: DiscoveredExtension) -> bool:
    """Die Zeile gehört einer anderen Erweiterung als `d`, oder ein Paket will ein mitgeliefertes Modul ersetzen."""
    return stored_manifest_id(record) != d.id or (record.source == "bundled" and d.source != "bundled")


def _consent_holds(value: object, d: DiscoveredExtension) -> bool:
    # Erlaubt sind Kennung, Quelle und Rechte, kein bestimmtes Paket; eine andere Quelle oder mehr Rechte fragen neu.
    if not isinstance(value, dict) or value.get("source") != d.source:
        return False
    allowed = value.get("permissions")
    if not isinstance(allowed, list) or not all(isinstance(p, str) for p in allowed):
        return False
    assert d.manifest is not None  # nur für gültige Funde
    return not _uncovered(d.manifest.permissions, allowed)


async def _takeovers_awaiting_consent(
    session: AsyncSession, found: list[DiscoveredExtension]
) -> set[tuple[str, str]]:
    """Paare (Kennung, frühere Kennung) mit Daten einer anderen Erweiterung, deren Übernahme kein Admin erlaubt hat;
    eine Umbenennung unter mitgelieferten Modulen gilt ohne Rückfrage."""
    records = (await session.execute(select(ExtensionRecord))).scalars().all()
    consent_rows = (await session.execute(select(Setting).where(
        Setting.scope == "global", Setting.user_id == "", Setting.key.startswith(TAKEOVER_KEY_PREFIX),
    ))).scalars().all()
    consents = {row.key: row.value.get("value") if isinstance(row.value, dict) else None for row in consent_rows}
    # Aktionen und Tresor-Einträge tragen die Kennung auch ohne Zeile, etwa nach einer mehrfachen Umbenennung.
    rowless = set((await session.execute(select(Action.ext_id).distinct())).scalars()) | set(
        (await session.execute(select(Secret.owner_ext_id).distinct())).scalars()
    )
    ok_ids = {d.id for d in found if d.ok}
    for row in consent_rows:
        if row.key[len(TAKEOVER_KEY_PREFIX):].partition(":")[0] not in ok_ids:
            # Paket entfernt: Ein späteres mit derselben Kennung fragt wieder.
            await session.delete(row)
    waiting: set[tuple[str, str]] = set()
    for d in found:
        if not d.ok:
            continue
        assert d.manifest is not None  # `d.ok` garantiert das
        names = [d.id, *d.manifest.legacy_ids]
        if d.manifest.legacy_ids and any(
            p.split(":", 1)[0] in LEGACY_BLOCKING_PERMISSIONS for p in d.manifest.permissions
        ):
            names = [d.id]  # die Umbenennung lehnt `resolve_legacy` ohnehin ab, eine Erlaubnis änderte nichts
        # Auch wenn die frühere Erweiterung noch da ist: Wartet sie selbst, zählt sie in `resolve_legacy` nicht als da.
        for name in names:
            if _consent_holds(consents.get(_takeover_key(d.id, name)), d):
                continue
            holders = [record for record in records if name in _ids_of(record) and _foreign(record, d)]
            if not holders and (name == d.id or name not in rowless or any(name in _ids_of(r) for r in records)):
                continue
            if d.source == "bundled" and holders and all(record.source == "bundled" for record in holders):
                continue
            waiting.add((d.id, name))
    return waiting


def takeover_requests(record: ExtensionRecord) -> list[tuple[str, str, DiscoveredExtension, bool]]:
    """Die Übernahmen der Daten dieser Zeile bis zum nächsten Start: (Kennung, frühere Kennung, Fund, erlaubt)."""
    runtime = get_extension_runtime()
    names = _ids_of(record)
    pairs = [(pair, found, False) for pair, found in runtime.awaiting_consent.items()]
    pairs += [(pair, found, True) for pair, found in runtime.takeovers_allowed.items()]
    return [
        (ext_id, old, found, allowed)
        for (ext_id, old), found, allowed in sorted(pairs, key=lambda item: item[0])
        if old in names and old not in runtime.legacy_owner and _foreign(record, found)
    ]


class TakeoverError(Exception):
    pass


class TakeoverConflict(TakeoverError):
    pass


async def _inherited_row(session: AsyncSession, d: DiscoveredExtension) -> ExtensionRecord | None:
    # Dieselbe Wahl wie `_find_record`: Nur aus dieser Zeile erbt die Erweiterung Zustand und Einstellungen.
    assert d.manifest is not None  # nur für gültige Funde
    for candidate in (d.id, *d.manifest.legacy_ids):
        record = await session.get(ExtensionRecord, candidate)
        if record is not None:
            return record if _foreign(record, d) else None
    return None


async def allow_takeover(session: AsyncSession, ext_id: str, old: str, *, user_id: str) -> list[str]:
    """Erlaubt `ext_id`, die Daten unter `old` zu übernehmen, ab dem nächsten Start.

    Gibt die Rechte zurück, die die bisherige Erweiterung nicht hatte; dann ist ihre Zeile jetzt ausgeschaltet."""
    runtime = get_extension_runtime()
    owner = runtime.legacy_owner.get(old)
    if owner is not None and (ext_id, old) in runtime.awaiting_consent:
        raise TakeoverConflict(f"„{old}“ gehört schon zu „{owner}“.")
    other = next((new for new, taken in runtime.takeovers_allowed if taken == old and new != ext_id), None)
    if other is not None and (ext_id, old) in runtime.awaiting_consent:
        # Zwei Erlaubnisse für dieselben Daten: Beim Start lehnte Deck dann beide ab.
        raise TakeoverConflict(f"Die Daten von „{old}“ übernimmt schon „{other}“ (erlaubt, gilt nach dem Neustart).")
    # Vor dem ersten `await`: Eine zweite, gleichzeitige Erlaubnis für dasselbe Paar oder dieselben Daten scheitert
    # dann an den Prüfungen oben.
    found = runtime.awaiting_consent.pop((ext_id, old), None)
    if found is None:
        raise TakeoverError(f"„{ext_id}“ wartet nicht darauf, die Daten von „{old}“ zu übernehmen.")
    runtime.takeovers_allowed[(ext_id, old)] = found
    try:
        assert found.manifest is not None  # nur für gültige Funde
        await settings_service.set_global(
            session, _takeover_key(ext_id, old),
            {"source": found.source, "permissions": sorted(found.manifest.permissions)},
        )
        # Mehr Rechte, als die bisherige hatte, gibt es wie bei `adopts` nur durch bewusstes Einschalten.
        record = await _inherited_row(session, found)
        if record is None or old not in _ids_of(record):
            record = None
        extra = _uncovered(found.manifest.permissions, record.granted_permissions) if record is not None else []
        switched_off = record is not None and record.state in ("enabled", "error") and bool(extra)
        if record is not None and (record.state == "enabled" or switched_off):
            # Den Stand bis zum Neustart zeigt `takeover_requests`; der Grund „wartet auf Erlaubnis“ gilt nicht mehr.
            record.last_error = None
        if switched_off:
            record.state = "disabled"
        if record is not None and extra:
            # Sonst schaltete ein Anlass aus `enable_on` die Erweiterung mit den zusätzlichen Rechten selbst ein.
            await _clear_untouched(session, record.id)
        await audit_service.log(
            session, actor_type="user", actor_id=user_id, action="extension.takeover_allowed", outcome="success",
            target_type="extension", target_id=ext_id,
            detail={
                "from": old, "source": found.source, "permissions": sorted(found.manifest.permissions),
                "extra_permissions": extra, "switched_off": switched_off,
            },
        )
    except BaseException:
        runtime.takeovers_allowed.pop((ext_id, old), None)
        runtime.awaiting_consent[(ext_id, old)] = found
        raise
    return extra if switched_off else []


def _without_twins(found: list[DiscoveredExtension]) -> list[DiscoveredExtension]:
    # Es gilt der erste Fund (die mitgelieferten Module kommen vor den Paketen), sonst ersetzte ein nachinstalliertes
    # Paket ein mitgeliefertes Modul samt Einstellungen und Rechten.
    taken: dict[str, DiscoveredExtension] = {}
    kept: list[DiscoveredExtension] = []
    for d in found:
        first = taken.get(d.id)
        if first is not None:
            log.warning(
                "Erweiterung '%s' (%s, %s) wird nicht geladen: Die Kennung gibt es schon (%s, %s).",
                d.id, d.source, d.source_path, first.source, first.source_path,
            )
            continue
        if d.ok or d.source == "bundled":
            taken[d.id] = d
        kept.append(d)
    return kept


def _record_table_prefixes(records: Iterable[ExtensionRecord]) -> set[str]:
    return {f"ext_{ext_id.replace('-', '_')}_" for record in records for ext_id in _ids_of(record)}


async def _protect_existing_tables(
    session: AsyncSession, found: list[DiscoveredExtension], previous_records: Iterable[ExtensionRecord],
) -> dict[str, str]:
    """Bewahrt die Zuordnung vorhandener Tabellen aus der Registry vor dem Scan."""
    stored = await settings_service.get_global(session, TABLE_OWNERS_KEY)
    owners = {
        table: prefix for table, prefix in stored.items()
        if isinstance(table, str) and isinstance(prefix, str)
        and (prefix == UNRESOLVED_TABLE_OWNER or (prefix.startswith("ext_") and table.startswith(prefix)))
    } if isinstance(stored, dict) else {}

    previous_prefixes = _record_table_prefixes(
        record for record in previous_records
        if isinstance(record.manifest, dict)
        and isinstance(record.manifest.get("id"), str) and record.manifest["id"]
    )
    known = set(previous_prefixes)
    known.update(p for d in found if d.ok and d.manifest is not None for p in d.manifest.table_prefixes)
    overlapping = tuple(p for p in known if any(p != other and p.startswith(other) for other in known))
    if overlapping:
        connection = await session.connection()
        tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
        resolved = {}
        for table in sorted(tables):
            if table in owners or not table.startswith(overlapping):
                continue
            candidates = {p for p in previous_prefixes if table.startswith(p)}
            if len(candidates) == 1:
                resolved[table] = candidates.pop()
            else:
                owners[table] = UNRESOLVED_TABLE_OWNER
                log.warning("Herkunft der Tabelle „%s“ ist unklar. Der Modulzugriff bleibt gesperrt.", table)

        if resolved:
            # Beim nächsten Start enthält die Registry bereits die neuen, überlappenden Kennungen.
            await settings_service.set_global(session, TABLE_OWNERS_KEY, {
                **(stored if isinstance(stored, dict) else {}), **resolved,
            })
            owners.update(resolved)
    return owners


async def discover_and_sync(session: AsyncSession, settings: Settings) -> dict[str, DiscoveredExtension]:
    """Scannt, legt Zeilen für neue Funde an (`state=disabled`) und merkt sich das Ergebnis; die Zeile einer alten
    Kennung gilt weiter."""
    previous_records = (await session.execute(select(ExtensionRecord))).scalars().all()
    bundled_history = [
        (r.id, stored_manifest_id(r), _ids_of(r)) for r in previous_records if r.source == "bundled"
    ]
    known_bundled_ids = {name for _, _, names in bundled_history for name in names}
    bundled_names = {r.id: set(_stored_manifest_ids(r)) for r in previous_records if r.source == "bundled"}
    scanned = discover_all(settings.extensions_dir, known_bundled_ids=known_bundled_ids)
    bundled = [d for d in scanned if d.source == "bundled"]
    found = _without_twins(scanned)
    table_owners = await _protect_existing_tables(session, found, previous_records)
    resolution = resolve_legacy(found, await _takeovers_awaiting_consent(session, found))
    refused_all = [*resolution.refused, *(d for d in found if not d.ok and d not in resolution.refused)]
    for refused in refused_all:
        log.warning("Erweiterung '%s' wird nicht geladen: %s", refused.id, refused.error)
    by_id: dict[str, DiscoveredExtension] = {}
    store_ids: dict[str, str] = {}
    # Zeilen vor diesem Start: nur aus ihnen übernimmt ein neues Modul etwas (`adopts`).
    existing = {record.id for record in previous_records}
    sources = {d.id: d.source for d in resolution.found if d.ok}
    for d in resolution.found:
        if not d.ok:
            continue
        assert d.manifest is not None  # `d.ok` garantiert das
        by_id[d.id] = d
        record = await _find_record(session, d)
        if record is None:
            record = ExtensionRecord(
                id=d.manifest.id,
                version=d.manifest.version,
                api_version=d.manifest.api_version,
                state="disabled",
                source=d.source,
                manifest=_stored_manifest(d.manifest),
                settings={},
            )
            session.add(record)
            # Neu entdeckt und noch nie angefasst (siehe UNTOUCHED_KEY_PREFIX), außer es übernimmt den Teil eines
            # anderen Moduls (`adopts`): Dessen Ein/Aus war schon eine Wahl.
            if not await _adopt(session, d, record, existing, sources):
                await settings_service.set_global(session, UNTOUCHED_KEY_PREFIX + d.id, True)
            store_ids[d.id] = d.id
        else:
            record.version = d.manifest.version
            record.api_version = d.manifest.api_version
            if d.source == "bundled" and not bundled_names.get(record.id, set()) & {d.id, *d.manifest.legacy_ids}:
                # Gehörte die Zeile einem Paket oder einem anderen Modul, bestätigt ein Update ihre Rechte nicht.
                await settings_service.set_global(session, PERMISSION_REVIEW_KEY_PREFIX + record.id, True)
            record.source = d.source
            record.manifest = _stored_manifest(d.manifest)
            await _clear_removal_notice(session, record.id)
            store_ids[d.id] = record.id
        await _note_ignored_permissions(session, record.id, d.manifest)
        if d.source != "bundled":
            continue
        # Beim Rückweg kann die alte Kennung nur in einem gespeicherten Manifest verknüpft sein.
        history_ids = {
            manifest_id for row_id, manifest_id, names in bundled_history if row_id != record.id and d.id in names
        }
        if len(existing.intersection((d.id, *d.manifest.legacy_ids))) > 1:
            history_ids.add(d.id)
        for manifest_id in sorted(history_ids):
            await settings_service.set_global(session, LAST_STORE_ID_KEY_PREFIX + manifest_id, record.id)
    await session.flush()

    runtime = get_extension_runtime()
    records = (await session.execute(select(ExtensionRecord))).scalars().all()
    runtime.table_prefixes.clear()
    runtime.table_prefixes.update(_record_table_prefixes(records))
    runtime.table_prefixes.update(
        prefix for d in found if d.manifest is not None for prefix in d.manifest.table_prefixes
    )
    runtime.table_owners.clear()
    runtime.table_owners.update(table_owners)
    runtime.discovered = by_id
    runtime.legacy_owner = resolution.owner
    runtime.store_ids = store_ids
    runtime.refused = {d.id: (d.error or "") if d.refused or d in resolution.refused else BROKEN_MANIFEST for d in refused_all}
    runtime.refused_old = resolution.refused_old
    # Lesbare Kennungen aus defekten Manifesten ordnen nur Fehler zu, nie Daten oder Rechte.
    for d in found:
        if d.ok:
            continue
        for name in d.error_ids:
            if name not in by_id and name not in runtime.legacy_owner:
                runtime.refused.setdefault(name, BROKEN_MANIFEST)
    broken = {d.source_path: {d.id, *d.error_ids} for d in bundled if not d.ok}
    unassigned = set(broken)
    if runtime.refused or broken:
        for record in (await session.execute(select(ExtensionRecord))).scalars():
            stored_id = stored_manifest_id(record)
            if record.id != stored_id and (reason := runtime.refused.get(stored_id)):
                runtime.refused_old.setdefault(record.id, reason)
            if record.source != "bundled":
                continue
            names = _ids_of(record)
            for path, error_ids in broken.items():
                if names.isdisjoint(error_ids):
                    continue
                unassigned.discard(path)
                if runtime.canonical(record.id) not in by_id:
                    runtime.refused_old.setdefault(record.id, BROKEN_MANIFEST)
    # Ein nicht zugeordnetes kaputtes Manifest kann zu jeder fehlenden Erweiterung gehören.
    runtime.bundled_scan_complete = any(d.ok for d in bundled) and not unassigned
    originals = {d.id: d for d in found if d.ok}
    runtime.awaiting_consent = {pair: originals[pair[0]] for pair in resolution.awaiting_consent}
    runtime.takeovers_allowed = {}
    runtime.missing_bundled_twins = {}
    if edition_of(settings).choose_modules:
        records = list((await session.execute(select(ExtensionRecord))).scalars())
        runtime.missing_bundled_twins = await _missing_bundled_twins(session, runtime, records)
    return by_id


async def load_enabled_from_registry(
    app: FastAPI, session: AsyncSession, settings: Settings,
) -> list[str]:
    """Lädt eingeschaltete und fest vorgegebene Erweiterungen und gibt offene Wegfallmeldungen als Schlüssel zurück."""
    runtime = get_extension_runtime()
    edition = edition_of(settings)
    records = (await session.execute(select(ExtensionRecord))).scalars().all()
    to_load = [
        record for record in records
        if record.state == "enabled"
        or (record.state == "error" and runtime.canonical(record.id) in runtime.discovered)
        or (
            not edition.choose_modules and record.state == "disabled"
            and _allowed_in_edition(runtime, settings, runtime.canonical(record.id))
            and not pending_permissions(record)
        )
    ]
    for record in to_load:
        if runtime.is_stale_twin(record.id) or record.id in runtime.missing_bundled_twins:
            continue  # Zeile einer alten Kennung, die Erweiterung nutzt eine andere
        await enable_extension(app, session, settings, record.id, at_boot=True)
    gone: list[tuple[str, str]] = []
    if edition.choose_modules:
        gone = [
            (r.id, _display_name(r, stored_manifest_id(r))) for r in records
            if r.state in ("enabled", "error") and not runtime.is_stale_twin(r.id)
            and r.id not in runtime.missing_bundled_twins and is_gone_bundled(runtime, r)
        ]
    runtime.gone_bundled_ids = sorted(record_id for record_id, _ in gone if ID_RE.fullmatch(record_id))
    _announce_loaded(runtime, to_load, gone_ids=runtime.gone_bundled_ids)
    # Vor dem ersten Speichern ermittelt: Nach einem Rollback wären die Zeilen abgelaufen.
    paused = [
        (record.id, _display_name(record, stored_manifest_id(record)), missing) for record in to_load
        if record.state == "enabled" and not runtime.is_stale_twin(record.id)
        and runtime.canonical(record.id) in runtime.awaiting_permissions
        and (missing := pending_permissions(record))
    ]
    if gone or paused:
        await release_connection(session)
    for record_id, name in gone:
        await _save_removal_notice(session, record_id, name)
    for record_id, name, missing in paused:
        await _save_permission_notice(session, record_id, name, missing)
    return list(await session.scalars(select(Setting.key).where(
        Setting.scope == "global", Setting.user_id == "",
        Setting.key.startswith(REMOVAL_DELIVERY_KEY_PREFIX, autoescape=True),
    ).order_by(Setting.updated_at, Setting.key)))


# Beginn der Zeile im Container-Protokoll, die `deploy/pi_switch.sh` sucht (die letzte zählt); ein Test prüft beide.
LOADED_LINE_PREFIX = "Erweiterungen geladen: "
# Steht dahinter, wenn nichts läuft; Klammern kommen in Kennungen nie vor.
LOADED_LINE_NONE = "(keine)"
LOADED_LINE_PENDING = " | Berechtigungen offen: "


def _announce_loaded(
    runtime: ExtensionRuntime, records: list[ExtensionRecord], *, gone_ids: Iterable[str] = (),
) -> None:
    # Der Deploy-Vergleich braucht den Ladestand nach jedem Ein- und Ausschalten im Container-Protokoll.
    ids: set[str] = set()
    pending: set[str] = set()
    for record in records:
        if record.state != "enabled" or runtime.is_stale_twin(record.id):
            continue
        canonical = runtime.canonical(record.id)
        if (ext := runtime.loaded.get(canonical)) is not None:
            ids.add(ext.store_id or ext.manifest.id)
        elif canonical in runtime.awaiting_permissions:
            pending.add(record.id)
    line = LOADED_LINE_PREFIX + (",".join(sorted(ids)) or LOADED_LINE_NONE)
    if pending:
        line += LOADED_LINE_PENDING + ",".join(sorted(pending))
    if gone := ",".join(gone_ids):
        line += f" (entfallen={gone})"
    with contextlib.suppress(OSError, ValueError):
        print(line, flush=True)


async def _announce_current(session: AsyncSession) -> None:
    # Ohne Autoflush: Ein Schreibvorgang hielte die Datenbanksperre, während der Aufrufer womöglich noch Code einer
    # Erweiterung ausführt (siehe `enable_extension`).
    with session.no_autoflush:
        records = (await session.execute(select(ExtensionRecord))).scalars().all()
    runtime = get_extension_runtime()
    _announce_loaded(runtime, list(records), gone_ids=runtime.gone_bundled_ids)


async def enable_extension(
    app: FastAPI, session: AsyncSession, settings: Settings, ext_id: str, *,
    at_boot: bool = False, confirmed_permissions: list[str] | None = None,
) -> None:
    """Lädt die Erweiterung (`ext_id` darf eine alte Kennung sein) und setzt `state`; mit `at_boot=True` behält
    eine fehlende ihren Zustand."""
    runtime = get_extension_runtime()
    canonical = runtime.canonical(ext_id)
    # Wartende Anfragen halten sonst je eine Poolverbindung, solange der Besitzer der Sperre noch im Fremdcode hängt.
    await release_connection(session)
    async with runtime.lock_for(canonical):
        await _refresh_record(session, ext_id)
        await _enable_extension(
            app, session, settings, ext_id, at_boot=at_boot, confirmed_permissions=confirmed_permissions,
        )
        # Vor der Freigabe der Sperre, sonst liest ein wartendes Ausschalten noch den alten Zustand.
        await session.commit()
    if not at_boot:
        await _announce_current(session)


def _allowed_in_edition(runtime: ExtensionRuntime, settings: Settings, ext_id: str) -> bool:
    """In einer festen Ausgabe laufen nur Module, die ihr Manifest dafür nennt (`editions`)."""
    edition = edition_of(settings)
    if edition.choose_modules:
        return True
    manifest = getattr(runtime.discovered.get(ext_id), "manifest", None)
    return edition.id in (getattr(manifest, "editions", None) or ())


PERMISSIONS_PENDING_ERROR = (
    "Das Modul fordert neue Rechte an und bleibt bis zur Bestätigung pausiert. "
    "Bitte unter Einstellungen → Erweiterungen prüfen und erneut einschalten."
)


async def _update_confirms_permissions(
    session: AsyncSession, discovered: DiscoveredExtension, record: ExtensionRecord,
) -> bool:
    """Nur ein Modul aus dem Ordner der mitgelieferten Module, dessen Zeile ihm schon vor dem Start gehörte."""
    if discovered.source != "bundled" or record.source != "bundled":
        return False
    # Eine beschädigte Freigabe stammt nicht aus einem Update, etwa nach dem Einspielen einer Sicherung.
    granted = record.granted_permissions
    if not isinstance(granted, list) or valid_grants(granted) != granted:
        return False
    return await settings_service.get_global(session, PERMISSION_REVIEW_KEY_PREFIX + record.id) is None


async def _enable_extension(
    app: FastAPI, session: AsyncSession, settings: Settings, ext_id: str, *,
    at_boot: bool, confirmed_permissions: list[str] | None,
) -> None:
    runtime = get_extension_runtime()
    ext_id = runtime.canonical(ext_id)
    if not _allowed_in_edition(runtime, settings, ext_id):
        if at_boot:
            return
        raise ExtensionLoadError(f"Extension '{ext_id}' ist in dieser Ausgabe nicht verfügbar.")
    if ext_id in runtime.loaded:
        existing = await get_record(session, ext_id)
        if existing is None or existing.state != "error":
            return  # idempotent

    record = await get_record(session, ext_id)
    if record is None:
        raise ExtensionLoadError(f"Extension '{ext_id}' ist nicht in der Registry.")

    discovered = runtime.discovered.get(ext_id)
    if discovered is None or not discovered.ok:
        # Wegen einer alten Kennung abgelehnt: den eigentlichen Grund nennen, auch für die Zeile der alten Kennung.
        refused = runtime.refused.get(ext_id) or runtime.refused_old.get(ext_id)
        if not at_boot:
            # Ausdrücklich eingeschaltet, aber nicht da: nichts schreiben, auch `state` bleibt.
            if refused:
                raise ExtensionLoadError(f"Extension '{ext_id}' wird nicht geladen: {refused}")
            if record.source == "bundled":
                raise ExtensionLoadError(
                    f"Extension '{ext_id}' wurde nicht gefunden: Sie ist in dieser Installation nicht vorhanden."
                )
            raise ExtensionLoadError(
                f"Extension '{ext_id}' wurde nicht gefunden (Ordner oder Paket fehlt, oder das Manifest ist ungültig)."
            )
        # Beim Start bleibt `state` stehen, damit ein Rückweg die Entscheidung "eingeschaltet" wiederfindet.
        if refused and any(old == ext_id != new for new, old in runtime.awaiting_consent):
            record.last_error = refused  # nach der Erlaubnis lädt die neue, nicht diese
        elif refused:
            # Die Warnung dazu steht schon im Protokoll (`discover_and_sync`).
            record.last_error = (
                f"Die Erweiterung wird nicht geladen: {refused} "
                "Sie bleibt eingeschaltet und wird beim nächsten Start wieder geladen, sobald das behoben ist."
            )
        elif is_gone_bundled(runtime, record):
            record.last_error = None
            record.last_error_at = None
            return
        else:
            log.warning(
                "Erweiterung '%s' ist eingeschaltet, wurde beim Start aber nicht gefunden: sie bleibt "
                "eingeschaltet und wird nicht geladen.", ext_id,
            )
            record.last_error = (
                "Die Erweiterung wurde nicht gefunden (Ordner oder Paket fehlt, oder das Manifest ist ungültig). "
                "Sie bleibt eingeschaltet und wird beim nächsten Start wieder geladen, sobald sie da ist."
            )
        record.last_error_at = utcnow()
        return

    manifest = discovered.manifest
    assert manifest is not None  # `discovered.ok` garantiert das

    if not is_compatible(manifest.api_version):
        record.state = "incompatible"
        record.last_error = (
            f"api_version {manifest.api_version!r} inkompatibel mit Kern-SDK {SDK_API_VERSION!r}."
        )
        record.last_error_at = utcnow()
        return

    granted = list(manifest.permissions)
    missing = _uncovered(granted, record.granted_permissions)
    if at_boot and missing:
        if not await _update_confirms_permissions(session, discovered, record):
            runtime.awaiting_permissions.add(ext_id)
            record.last_error = PERMISSIONS_PENDING_ERROR
            record.last_error_at = utcnow()
            return
        # Deck liefert das Modul mit: Neue Rechte aus dem Manifest dieses Images gelten mit dem Update als bestätigt.
        record.granted_permissions = granted
        log.info("Mitgeliefertes Modul '%s' erhält mit dem Update neue Rechte: %s", ext_id, ", ".join(missing))
        await audit_service.log(
            session, actor_type="system", actor_id="system", action="extension.permissions_updated",
            outcome="success", target_type="extension", target_id=record.id,
            detail={"version": manifest.version, "permissions": missing},
        )
    if confirmed_permissions is not None and set(confirmed_permissions) != set(missing):
        raise PermissionConfirmationRequired("Bitte prüfe und bestätige die aktuellen Modulrechte.")
    runtime.awaiting_permissions.discard(ext_id)
    await _clear_permission_notice(session, record.id)
    if ext_id in runtime.loaded:
        # Bei einem fehlgeschlagenen on_start() ist das Modul noch teilweise geladen.
        await _unload_extension(app, session, ext_id)
    if not at_boot:
        record.granted_permissions = granted
        review = await session.get(Setting, (PERMISSION_REVIEW_KEY_PREFIX + record.id, "global", ""))
        if review is not None:
            await session.delete(review)
            await session.flush()

    if discovered.source == "bundled":
        src_dir = discovered.source_path / "src"
        if src_dir.is_dir() and str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))

    # Vor dem Import und ohne Code des Moduls: Der Text läuft später als root auf den Servern.
    root_helper = read_root_helper(discovered)

    module_name, _, class_name = manifest.entrypoint.partition(":")
    try:
        module = importlib.import_module(module_name)
        extension_cls = getattr(module, class_name)
        instance = extension_cls()
    except Exception as exc:  # noqa: BLE001 - Fehler-Isolation
        record.state = "error"
        record.last_error = old_import_error(exc) or error_message(exc, "Import der Erweiterung fehlgeschlagen.")
        record.last_error_at = utcnow()
        return

    loaded = LoadedExtension(
        manifest=manifest, instance=instance, ctx=None, granted_permissions=granted, store_id=record.id,
        root_helper=root_helper,
    )
    ctx = build_context(runtime, loaded, manifest, granted, _data_dir(settings, manifest, record.id), settings)
    loaded.ctx = ctx

    # Vor jedem Übergang in Extension-Code committen: setup() und on_start() öffnen über ihre Handles eigene
    # `session_scope()`-Sitzungen, und neben einer offenen Transaktion hier sperrt SQLite ("database is locked").
    await session.commit()
    try:
        # Ein- und Ausschalten läuft nicht im Namen dessen, der schaltet, auch darin gestartete Tasks nicht.
        with known_actors.known_while(()):
            await instance.setup(ctx)
        # Auch Routen, die setup() erst nach include_router() angehängt hat.
        ctx.api.check_routes()
    except Exception as exc:  # noqa: BLE001
        record.state = "error"
        record.last_error = error_message(exc, "setup() fehlgeschlagen.")
        record.last_error_at = utcnow()
        # Was setup() schon angemeldet hat (Abos, Aufgaben, Seiten ...), kennt `runtime.loaded` nicht, und
        # `_unload_extension` fasst es nie an; ohne Aufräumen liefe nach dem erneuten Einschalten alles doppelt.
        try:
            await _cleanup_loaded(app, loaded)
        except Exception:  # der setup()-Fehler bleibt die eigentliche Meldung
            logging.getLogger(__name__).exception("Aufräumen nach fehlgeschlagenem setup() von '%s'", manifest.id)
        return

    if loaded.router is not None:
        # Unter der heutigen Kennung, jeder alten und den übernommenen Adressen anderer Module (`adopts.routes`);
        # `mounted_routes` lässt das Ausschalten alle entfernen.
        adopts = [spec for spec in manifest.adopts if await _may_alias(session, runtime, discovered, spec.from_)]
        loaded.mounted_routes = _mount_routes(
            app, runtime, manifest.id, loaded.router, adopts=adopts, included=ctx.api.included,
        )

    await session.commit()
    start_error: Exception | None = None
    try:
        with known_actors.known_while(()):
            await instance.on_start(ctx)
    except Exception as exc:  # noqa: BLE001
        start_error = exc

    # Der Router ist seit setup() live: Routen, die on_start() (auch kurz vor einem Absturz) anhängt, bekommen
    # keine Anmeldeprüfung. Die Erweiterung wird dann wie bei einem setup()-Fehler zurückgebaut.
    try:
        ctx.api.check_routes()
    except Exception as exc:  # noqa: BLE001
        record.state = "error"
        record.last_error = error_message(exc, "on_start() hat Routen ohne Anmeldeprüfung angehängt.")
        record.last_error_at = utcnow()
        try:
            with known_actors.known_while(()):
                await instance.on_stop(ctx)
        except Exception:  # Aufräumen darf nicht an einer kaputten Extension scheitern
            log.exception("on_stop() nach abgelehnten Routen von '%s' fehlgeschlagen", manifest.id)
        try:
            await _cleanup_loaded(app, loaded)
        except Exception:  # der eigentliche Fehler bleibt die Meldung
            logging.getLogger(__name__).exception("Aufräumen nach abgelehnten Routen von '%s'", manifest.id)
        return

    if start_error is not None:
        # setup() lief durch, Seiten, Widgets und Router stehen bewusst weiter (halb registriert hilft mehr als
        # unsichtbar); die Extension bleibt in `runtime.loaded`, damit disable() sie entfernen kann.
        runtime.loaded[manifest.id] = loaded
        record.state = "error"
        record.last_error = error_message(start_error, "on_start() fehlgeschlagen.")
        record.last_error_at = utcnow()
        return

    runtime.loaded[manifest.id] = loaded
    record.state = "enabled"
    record.last_error = None
    record.last_error_at = None

    # Nur die tatsächliche Registrierung unterscheidet einen Kanal von einem reinen Absender.
    provider_key = CHANNEL_PROVIDER_KEY_PREFIX + record.id
    provides_channel = runtime.capabilities.provided_by(NotificationChannel, manifest.id) is not None
    known_provider = await settings_service.get_global(session, provider_key)
    if known_provider != provides_channel and (known_provider is not None or "notify.send" in granted):
        await settings_service.set_global(session, provider_key, provides_channel)

    # Per WebSocket hält der Browser den Katalog aktuell; ohne das Ereignis sähe er neue Widgets erst nach einem Reload.
    await get_event_bus().publish(Event(name="extension.enabled", payload={"ext_id": ext_id}))


async def _may_alias(session: AsyncSession, runtime: ExtensionRuntime, d: DiscoveredExtension, source_id: str) -> bool:
    if d.source != "bundled":
        return False
    found = runtime.discovered.get(source_id)
    if found is not None:
        return found.source == "bundled"
    record = await session.get(ExtensionRecord, source_id)
    return record is not None and record.source == "bundled"


def _path_shape(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path)


def _served_by(runtime: ExtensionRuntime, ext_id: str) -> set[str]:
    from fastapi.routing import APIRoute


    loaded = runtime.loaded.get(ext_id)
    if loaded is None or loaded.ctx is None:
        return set()
    return {
        _path_shape(prefix + route.path)
        for router, prefix, _deps in loaded.ctx.api.included
        for route in getattr(router, "routes", [])
        if isinstance(route, APIRoute)
    }


def _adopted_router(included: Iterable[tuple[APIRouter, str, list]], routes: dict[str, str]) -> tuple[APIRouter, list[str]]:
    from fastapi.routing import APIRoute
    from ..api.responses import error_responses

    out = APIRouter()
    found: set[str] = set()
    for router, prefix, dependencies in included:
        part = APIRouter()
        for route in getattr(router, "routes", []):
            if not isinstance(route, APIRoute):
                continue  # Unter-Router und anderes: keine Weiterleitung
            for old, new in routes.items():
                if prefix + route.path == new:
                    # Eine Kopie mit der alten Adresse; FastAPI baut die Route beim Einhängen daraus neu auf.
                    clone = copy.copy(route)
                    clone.path = old
                    part.routes.append(clone)
                    found.add(old)
        if part.routes:
            responses = error_responses(401, 403, 507) if dependencies else {}
            out.include_router(part, dependencies=dependencies, responses=responses)
    return out, [old for old in routes if old not in found]


def _mount_routes(
    app: FastAPI, runtime: ExtensionRuntime, ext_id: str, router: APIRouter, *,
    adopts: Iterable[AdoptSpec] = (), included: Iterable[tuple[APIRouter, str, list]] = (),
) -> list[BaseRoute]:
    # `mount_router` fügt immer an derselben Stelle ein, Späteres steht also davor: erst die übernommenen und die
    # alten Kennungen rückwärts, die heutige zuletzt, damit sie vorn steht.
    legacy_routes: list[BaseRoute] = []
    included = list(included)
    try:
        for spec in reversed(list(adopts)):
            # Was die geladene Quelle selbst bedient, bleibt bei ihr: keine Weiterleitung davor.
            served = _served_by(runtime, spec.from_)
            routes = {old: new for old, new in spec.routes.items() if _path_shape(old) not in served}
            for skipped in [old for old in spec.routes if old not in routes]:
                log.warning("Erweiterung '%s': '%s' bedient %r selbst, keine Weiterleitung.", ext_id, spec.from_, skipped)
            if not routes:
                continue
            alias, missing = _adopted_router(included, routes)
            for old in missing:
                log.warning("Erweiterung '%s': zu adopts.routes %r gibt es keine eigene Route.", ext_id, old)
            if alias.routes:
                legacy_routes += runtime.mount_router(app, spec.from_, alias, deprecated=True)
        for old in reversed(runtime.legacy_ids_of(ext_id)):
            legacy_routes += runtime.mount_router(app, old, router, deprecated=True)
        current = runtime.mount_router(app, ext_id, router)
    except Exception:
        runtime.unmount_router(app, legacy_routes)
        raise
    return current + legacy_routes


def _data_dir(settings: Settings, manifest: ExtensionManifest, store_id: str) -> Path:
    # Dort liegen die Dateien zu den Tabellenzeilen, die alle Kennungen teilen; verschoben wird nie etwas. Ein leerer
    # Ordner, den ein Start nur angelegt hat, verdeckt keinen gefüllten.
    names = dict.fromkeys((store_id, manifest.id, *manifest.legacy_ids))
    found = [settings.ext_data_dir / name for name in names if (settings.ext_data_dir / name).is_dir()]
    filled = [path for path in found if not _is_empty(path)]
    return (filled or found or [settings.ext_data_dir / store_id])[0]


async def preserve_unbound_npm_cert_markers(settings: Settings, store_id: str, previous_url: Any) -> None:
    runtime = get_extension_runtime()
    discovered = runtime.discovered.get("npm")
    if "npm" in runtime.loaded or discovered is None:
        return

    def preserve() -> None:
        markers = _data_dir(settings, discovered.manifest, store_id) / "cert-notified.json"
        if not markers.is_file():
            return
        address = str(previous_url or "").strip()
        saved = b""
        if address and "@" not in unicodedata.normalize("NFKC", address):
            with contextlib.suppress(ValueError):
                parts = urlsplit(address if "://" in address else "http://" + address)
                if parts.scheme in ("http", "https") and parts.hostname:
                    saved = ("url:" + urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))).encode("utf-8")
        # Das Modul normalisiert beim nächsten Start die bisherige Adresse.
        with contextlib.suppress(FileExistsError), markers.with_suffix(".instance").open("xb") as file:
            file.write(saved)

    await asyncio.to_thread(preserve)


def _is_empty(path: Path) -> bool:
    # Was sich nicht lesen lässt, gilt als belegt: lieber der bisherige Ordner als ein falscher leerer.
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError:
        return False


SECRET_HOOK_TIMEOUT_S = 10.0
"""So lange darf `on_secret_changed` einer Erweiterung die Anfrage aufhalten, die das Geheimnis geändert hat; alle
Erweiterungen laufen nebeneinander."""


async def notify_secret_changed(session: AsyncSession, labels: Iterable[str]) -> None:
    """Ruft `on_secret_changed` bei jeder geladenen Erweiterung, die eines der Geheimnisse lesen darf."""
    labels = list(dict.fromkeys(labels))
    if not labels:
        return
    # Erst speichern: Meldet sich eine Erweiterung im Hook gleich neu an, läse sie sonst noch den alten Wert.
    await session.commit()
    calls = []
    for loaded in list(get_extension_runtime().loaded.values()):
        hook = getattr(loaded.instance, "on_secret_changed", None)
        readable = [label for label in labels if loaded.ctx._perm.allows(f"secrets.read:{label}")]
        if hook is not None and readable:
            calls.append(_tell_secret_changed(loaded, hook, readable))
    await asyncio.gather(*calls)


async def _tell_secret_changed(loaded: LoadedExtension, hook: Any, labels: list[str]) -> None:
    ext_id = loaded.manifest.id
    with known_actors.known_while(()):
        try:
            async with asyncio.timeout(SECRET_HOOK_TIMEOUT_S):
                for label in labels:
                    try:
                        await hook(loaded.ctx, label)
                    except Exception:  # das Geheimnis ist gespeichert, ein kaputter Hook ändert daran nichts
                        log.exception("on_secret_changed von '%s' ist fehlgeschlagen", ext_id)
        except TimeoutError:
            log.error("on_secret_changed von '%s' hat zu lange gebraucht", ext_id)


async def _unload_extension(app: FastAPI, session: AsyncSession, ext_id: str) -> None:
    runtime = get_extension_runtime()
    loaded = runtime.loaded.pop(ext_id, None)
    if loaded is None:
        return

    # Wie in `enable_extension`: vor Extension-Code committen, ohne den Aufrufer zu prüfen.
    await session.commit()
    try:
        with known_actors.known_while(()):
            await loaded.instance.on_stop(loaded.ctx)
    except Exception:  # noqa: BLE001 - Aufräumen darf nicht an einer kaputten Extension scheitern
        pass
    await _cleanup_loaded(app, loaded)


async def _cleanup_loaded(app: FastAPI, loaded: LoadedExtension) -> None:
    runtime = get_extension_runtime()
    ext_id = loaded.manifest.id
    await runtime.cancel_tasks(loaded)
    if loaded.mounted_routes:
        runtime.unmount_router(app, loaded.mounted_routes)
    runtime.ui.clear_extension(ext_id)
    runtime.capabilities.clear_extension(ext_id)
    runtime.actions.clear_extension(ext_id)
    # Jobs hängen an der Speicher-Kennung (siehe `SchedulerHandle`).
    runtime.scheduler.clear_extension(loaded.store_id or ext_id)
    events_handle = getattr(loaded.ctx, "events", None)
    if events_handle is not None:
        events_handle.unsubscribe_all()

    from ..core.scheduler import get_scheduler_service

    await get_scheduler_service().unschedule_extension(loaded.store_id or ext_id)
    http_handle = getattr(loaded.ctx, "http", None)
    if http_handle is not None:
        await http_handle.aclose()


async def disable_extension(app: FastAPI, session: AsyncSession, ext_id: str) -> None:
    runtime = get_extension_runtime()
    ext_id = runtime.canonical(ext_id)
    # Wartende Anfragen halten sonst je eine Poolverbindung, solange der Besitzer der Sperre noch im Fremddienst hängt.
    await release_connection(session)
    async with runtime.lock_for(ext_id):
        await _refresh_record(session, ext_id)
        await _unload_extension(app, session, ext_id)

        record = await get_record(session, ext_id)
        if record is not None:
            runtime.awaiting_permissions.discard(ext_id)
            await _clear_permission_notice(session, record.id)
            record.state = "disabled"
            record.last_error = None
            record.last_error_at = None
            twin_ids = [row_id for row_id, selected in runtime.missing_bundled_twins.items() if selected == record.id]
            if twin_ids:
                # Auch ein älteres Image kann eine dieser Zeilen zum Starten auswählen.
                twins = await session.scalars(select(ExtensionRecord).where(ExtensionRecord.id.in_(twin_ids)))
                for twin in twins:
                    twin.state = "disabled"
                    twin.last_error = None
                    twin.last_error_at = None
                    await _clear_permission_notice(session, twin.id)
                    await _clear_untouched(session, twin.id)
            await get_event_bus().publish(Event(name="extension.disabled", payload={"ext_id": ext_id}))
        await session.commit()
    await _announce_current(session)
