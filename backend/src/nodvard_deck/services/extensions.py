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
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI
from nodvard_sdk import AdoptSpec, ExtensionManifest, is_compatible
from nodvard_sdk.errors import error_message
from nodvard_sdk.version import API_VERSION as SDK_API_VERSION
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.routing import BaseRoute

from nodvard_sdk.types import Event

from ..config import Settings
from ..core import known_actors, rbac
from ..core.events import get_event_bus
from ..db import utcnow
from ..db.session import release_connection
from ..edition import of as edition_of
from ..ext.context import build_context
from ..ext.discovery import LEGACY_BLOCKING_PERMISSIONS, DiscoveredExtension, discover_all, resolve_legacy
from ..ext.old_names import old_import_error
from ..ext.root_helpers import read_root_helper
from ..ext.runtime import ExtensionRuntime, LoadedExtension, get_extension_runtime
from ..models import Action, DashboardLayout, ExtensionRecord, Secret, Setting
from . import audit as audit_service
from . import settings as settings_service


log = logging.getLogger(__name__)

# Globale Einstellung `extension.untouched.<Speicher-Kennung>`: neu entdeckt und seither von niemandem ein- oder
# ausgeschaltet. Nur dann darf der Kern die Erweiterung bei einem Anlass aus `enable_on` selbst einschalten; ältere
# Erweiterungen haben den Eintrag nie und bleiben, wie jemand sie hinterlassen hat.
UNTOUCHED_KEY_PREFIX = "extension.untouched."
# Globale Einstellung `extension.takeover_allowed.<Kennung>:<frühere Kennung>` mit `{source, permissions}`: Ein Admin
# hat erlaubt, dass die Erweiterung mit dieser Quelle und diesen Rechten die Daten unter der Kennung übernimmt (siehe
# `_takeovers_awaiting_consent`).
TAKEOVER_KEY_PREFIX = "extension.takeover_allowed."


class ExtensionLoadError(Exception):
    pass


async def get_record(session: AsyncSession, ext_id: str) -> ExtensionRecord | None:
    """Die Registry-Zeile zu einer Kennung (heutige oder alte), ein verwaister Zwilling kommt nie zurück."""
    # Einzelzugriffe auf die Registry laufen nur hierüber, ein Test verbietet sie sonst.
    return await session.get(ExtensionRecord, get_extension_runtime().store_id(ext_id))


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
    """`ext_id` ist eine alte Kennung mit eigener, ungenutzter Registry-Zeile; die Adresse ist dann mehrdeutig, die
    API ändert darüber nichts."""
    if not get_extension_runtime().is_stale_twin(ext_id):
        return False
    return await session.get(ExtensionRecord, ext_id) is not None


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
    """Schaltet ausgeschaltete, unberührte Erweiterungen mit `trigger` in `enable_on` ein; der Aufrufer scheitert
    daran nie."""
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
            # Gilt auch bei Fehlschlag als entschieden: ein zweiter Versuch beim nächsten Zugang wäre nur Lärm.
            await _clear_untouched(session, record.id)
            # Wer die Modulsperre hält, muss noch schreiben können; offene Schreibvorgänge hier würden ihn aussperren.
            await release_connection(session)
            try:
                await enable_extension(app, session, settings, ext_id)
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
    # Leere `legacy_ids`- und `adopts`-Listen, ein fehlendes `root_helper` und die Vorgaben von `calls_any_version` und
    # `sudo_fallback` bleiben weg, damit die Zeilen der übrigen Module unverändert bleiben.
    data = manifest.model_dump(mode="json", by_alias=True)
    for key in ("legacy_ids", "adopts"):
        if not data.get(key):
            data.pop(key, None)
    if data.get("root_helper") is None:
        data.pop("root_helper", None)
    else:
        if not data["root_helper"].get("calls_any_version"):
            data["root_helper"].pop("calls_any_version", None)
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


def _uncovered(permissions: Iterable[str], granted: Iterable[str] | None) -> list[str]:
    have = list(granted or [])
    return [p for p in permissions if not rbac.has_permission(have, p)]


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


def _stored_id(record: ExtensionRecord) -> str:
    # Eine von Hand verdorbene Zeile darf den Start nicht abbrechen; was unbrauchbar ist, zählt wie nicht vorhanden.
    stored = record.manifest.get("id") if isinstance(record.manifest, dict) else None
    return stored if isinstance(stored, str) and stored else record.id


def _ids_of(record: ExtensionRecord) -> set[str]:
    """Die Kennungen, unter denen die Zeile Daten hält: ihre `id` und die aus dem gespeicherten Manifest."""
    legacy = record.manifest.get("legacy_ids") if isinstance(record.manifest, dict) else None
    names = [record.id, _stored_id(record), *(legacy if isinstance(legacy, list) else [])]
    return {name for name in names if isinstance(name, str)}


def _foreign(record: ExtensionRecord, d: DiscoveredExtension) -> bool:
    """Die Zeile gehört einer anderen Erweiterung als `d`, oder ein Paket will ein mitgeliefertes Modul ersetzen."""
    return _stored_id(record) != d.id or (record.source == "bundled" and d.source != "bundled")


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
        switched_off = record is not None and record.state == "enabled" and bool(extra)
        if record is not None and record.state == "enabled":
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


async def discover_and_sync(session: AsyncSession, settings: Settings) -> dict[str, DiscoveredExtension]:
    """Scannt, legt Zeilen für neue Funde an (`state=disabled`) und merkt sich das Ergebnis; die Zeile einer alten
    Kennung gilt weiter."""
    found = _without_twins(discover_all(settings.extensions_dir))
    resolution = resolve_legacy(found, await _takeovers_awaiting_consent(session, found))
    refused_all = [*resolution.refused, *(d for d in found if not d.ok and d not in resolution.refused)]
    for refused in refused_all:
        log.warning("Erweiterung '%s' wird nicht geladen: %s", refused.id, refused.error)
    by_id: dict[str, DiscoveredExtension] = {}
    store_ids: dict[str, str] = {}
    # Zeilen vor diesem Start: nur aus ihnen übernimmt ein neues Modul etwas (`adopts`).
    existing = set((await session.execute(select(ExtensionRecord.id))).scalars())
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
            record.source = d.source
            record.manifest = _stored_manifest(d.manifest)
            store_ids[d.id] = record.id
    await session.flush()

    runtime = get_extension_runtime()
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
    if runtime.refused:
        # Bei unlesbarem TOML kennt der gespeicherte Stand die neue Kennung eventuell noch.
        for record in (await session.execute(select(ExtensionRecord))).scalars():
            stored_id = _stored_id(record)
            if record.id != stored_id and (reason := runtime.refused.get(stored_id)):
                runtime.refused_old.setdefault(record.id, reason)
    originals = {d.id: d for d in found if d.ok}
    runtime.awaiting_consent = {pair: originals[pair[0]] for pair in resolution.awaiting_consent}
    runtime.takeovers_allowed = {}
    return by_id


async def load_enabled_from_registry(app: FastAPI, session: AsyncSession, settings: Settings) -> None:
    """Lädt beim Start alles, was noch `state=enabled` ist; fehlt eine Erweiterung, bleibt ihr Zustand stehen und
    `last_error` nennt den Grund."""
    runtime = get_extension_runtime()
    result = await session.execute(select(ExtensionRecord).where(ExtensionRecord.state == "enabled"))
    records = result.scalars().all()
    for record in records:
        if runtime.is_stale_twin(record.id):
            continue  # Zeile einer alten Kennung, die Erweiterung nutzt eine andere
        await enable_extension(app, session, settings, record.id, at_boot=True)
    _announce_loaded(runtime, records)


# Beginn der Zeile im Container-Protokoll, die `deploy/pi_switch.sh` sucht (die letzte zählt); ein Test prüft beide.
LOADED_LINE_PREFIX = "Erweiterungen geladen: "
# Steht dahinter, wenn nichts läuft; Klammern kommen in Kennungen nie vor.
LOADED_LINE_NONE = "(keine)"


def _announce_loaded(runtime: ExtensionRuntime, records: list[ExtensionRecord]) -> None:
    # `deploy/pi_switch.sh` vergleicht damit alten und neuen Container und schaltet zurück, wenn eine Kennung fehlt,
    # darum schreibt auch jedes Ein- und Ausschalten die Zeile. `print` statt `logging`: Der Dienst richtet kein
    # Logging ein.
    ids = sorted(
        {
            ext.store_id or ext.manifest.id
            for record in records
            if record.state == "enabled"
            and not runtime.is_stale_twin(record.id)
            and (ext := runtime.loaded.get(runtime.canonical(record.id))) is not None
        }
    )
    with contextlib.suppress(OSError, ValueError):
        print(LOADED_LINE_PREFIX + (",".join(ids) or LOADED_LINE_NONE), flush=True)


async def _announce_current(session: AsyncSession) -> None:
    # Ohne Autoflush: Ein Schreibvorgang hielte die Datenbanksperre, während der Aufrufer womöglich noch Code einer
    # Erweiterung ausführt (siehe `enable_extension`).
    with session.no_autoflush:
        records = (await session.execute(select(ExtensionRecord))).scalars().all()
    _announce_loaded(get_extension_runtime(), list(records))


async def enable_extension(
    app: FastAPI, session: AsyncSession, settings: Settings, ext_id: str, *, at_boot: bool = False
) -> None:
    """Lädt die Erweiterung (`ext_id` darf eine alte Kennung sein) und setzt `state`; mit `at_boot=True` behält
    eine fehlende ihren Zustand."""
    runtime = get_extension_runtime()
    # Wartende Anfragen halten sonst je eine Poolverbindung, solange der Besitzer der Sperre noch im Fremdcode hängt.
    await release_connection(session)
    async with runtime.lock_for(runtime.canonical(ext_id)):
        await _refresh_record(session, ext_id)
        await _enable_extension(app, session, settings, ext_id, at_boot=at_boot)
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


async def _enable_extension(
    app: FastAPI, session: AsyncSession, settings: Settings, ext_id: str, *, at_boot: bool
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
        # on_start() ist beim letzten Mal abgestürzt, die Extension blieb halb geladen: sauber entladen und neu starten.
        await _unload_extension(app, session, ext_id)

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
        elif record.source == "bundled":
            log.info(
                "Mitgelieferte Erweiterung '%s' ist in diesem Image nicht mehr vorhanden; ihre Daten bleiben erhalten.",
                ext_id,
            )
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

    # Aktivieren gewährt das ganze im Manifest deklarierte Set (keine Auswahl).
    granted = list(manifest.permissions)
    record.granted_permissions = granted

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
            record.state = "disabled"
            record.last_error = None
            record.last_error_at = None
            await get_event_bus().publish(Event(name="extension.disabled", payload={"ext_id": ext_id}))
        await session.commit()
    await _announce_current(session)
