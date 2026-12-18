"""Einstellungen, Geheimnisse und Verbindungstest einer Erweiterung. `{id}` darf auch eine alte Kennung sein
(`legacy_ids`), es gilt dann die heutige (`extensions.resolve_extension`)."""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from nodvard_sdk import sha256_fingerprint
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ... import edition
from ...branding import load_branding
from ...config import Settings
from ...core import vault
from ...core.cron import cron_trigger
from ...core.schema_check import PATTERN_MAX_LENGTH as _PATTERN_MAX_LENGTH
from ...core.schema_check import bound as _bound
from ...core.schema_check import number_text as _number_text
from ...core.schema_check import pattern_matches as _pattern_matches
from ...core.schema_check import range_text as _range_text
from ...db.session import release_connection
from ...edition import display_text
from ...ext.runtime import get_extension_runtime
from ...models import ExtensionRecord, Secret
from ...services import audit as audit_service
from ...services import extension_settings, extension_setup, extension_test
from ...services import extensions as extensions_service
from ..deps import CurrentUser, SessionDep, SettingsDep, require_permission
from ..models import RequestModel
from ..responses import error_responses
from .auth import confirm_stored_secret_change
from .extensions import resolve_extension
from .secrets import SecretConfirm

router = APIRouter(
    prefix="/extensions",
    tags=["extensions"],
    dependencies=[Depends(require_permission("extensions.manage"))],
)


class SecretSlot(BaseModel):
    label: str
    title: str
    description: str | None = None
    item: str | None = None
    """Bei Geheimnissen je Listeneintrag (z. B. Proxmox-Verbindung): dessen Name."""
    is_set: bool
    optional: bool = False
    """`x-secrets[].optional`: die Erweiterung arbeitet auch ohne dieses Geheimnis."""
    target_revision: str | None = None
    """Prüfwert für das gespeicherte Ziel eines gebundenen Geheimnisses."""


class ExtensionSettingsOut(BaseModel):
    schema_: dict[str, Any] | None = Field(default=None, alias="schema")
    values: dict[str, Any]
    secrets: list[SecretSlot]
    secrets_cleared: list[str] = Field(default_factory=list)
    """Nur nach `PUT .../settings`: Labels der Geheimnisse, die gelöscht wurden, weil sich ihr Ziel geändert hat."""

    model_config = {"populate_by_name": True}


class ExtensionSettingsIn(SecretConfirm):
    """Werte; Passwort und Code nur, wenn die Änderung hinterlegte Zugangsdaten löscht (sonst 403 `confirm_required`)."""

    values: dict[str, Any]


class FingerprintIn(SecretConfirm):
    connection: str = Field(min_length=1, max_length=200)
    """Name des Eintrags, etwa der Proxmox-Verbindung."""
    sha256: str = Field(max_length=200)


class SecretIn(SecretConfirm):
    label: str
    value: str = Field(min_length=1, max_length=4096)
    target_revision: str | None = Field(default=None, min_length=64, max_length=64)


class TestIn(RequestModel):
    __test__ = False  # kein pytest-Testfall, nur ein Name

    mode: Literal["connection", "message"] = "connection"
    """`connection`: Verbindung prüfen. `message`: eine Testnachricht über den Benachrichtigungskanal senden."""


class TestDetailOut(BaseModel):
    __test__ = False

    name: str
    ok: bool
    message: str


class TestOut(BaseModel):
    __test__ = False

    ok: bool
    message: str
    details: list[TestDetailOut] | None = None
    """Bei Erweiterungen mit mehreren Verbindungen: das Ergebnis je Verbindung."""


def schema_for(ext_id: str) -> dict[str, Any] | None:
    """Zuerst `settings.schema.json` (Titel, Beschreibungen, `x-secrets`), sonst `ctx.settings.declare()`.
    `ext_id` ist die heutige Kennung, nicht die Speicher-Kennung `ExtensionRecord.id`."""
    runtime = get_extension_runtime()
    manifest = getattr(runtime.discovered.get(ext_id), "manifest", None)
    if getattr(manifest, "settings_schema", None):
        return manifest.settings_schema
    loaded = runtime.loaded.get(ext_id)
    return loaded.settings_schema if loaded is not None else None


def vault_target_candidate(label: str, *, require_revision: bool = True) -> tuple[str, dict[str, Any]] | None:
    """Findet das Schema für ein Tresor-Label, bei Bedarf mit Zielprüfung."""
    runtime = get_extension_runtime()
    for ext_id in dict.fromkeys((*runtime.discovered, *runtime.loaded)):
        schema = schema_for(ext_id)
        if not schema:
            continue
        for spec in schema.get("x-secrets") or []:
            if not isinstance(spec, dict) or (require_revision and not spec.get("x-secret-vault-target-revision")):
                continue
            pattern = spec.get("label")
            if not isinstance(pattern, str):
                continue
            prefix, marker, suffix = pattern.partition("{name}")
            if spec.get("per_item") and marker:
                if label.startswith(prefix) and label.endswith(suffix) and len(label) > len(prefix) + len(suffix):
                    return ext_id, schema
            elif label == pattern:
                return ext_id, schema
    return None


_secret_slots_spec = extension_setup.secret_slots_spec


_SCHEDULE_HINT = (
    "Erlaubt sind fünf Angaben: Minute (0–59), Stunde (0–23), Tag (1–31), Monat (1–12) und Wochentag (0–7), "
    "zum Beispiel „0 2 * * *“ für täglich um 2 Uhr."
)


def _check_schedule(value: str, schema: dict[str, Any], path: str) -> None:
    """Ein Zeitplan-Feld muss sich planen lassen (wie beim Anmelden des Jobs, `core.cron.cron_trigger`), sonst
    legt es die Extension beim nächsten Start lahm."""
    if value == "":
        return  # leer: es gilt der Standard der Extension
    try:
        cron_trigger(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"„{_field_name(schema, path)}“: Der Zeitplan „{value}“ ist ungültig. {_SCHEDULE_HINT}"
        ) from exc


def _field_name(schema: dict[str, Any], path: str) -> str:
    title = schema.get("title")
    return title if isinstance(title, str) and title else path


def _check_number(value: float, schema: dict[str, Any], path: str) -> None:
    """Zahlenfelder: `minimum` und `maximum` gelten einschließlich der Grenzen (wie `rangeError` in der Oberfläche)."""
    # NaN und unendlich nimmt der JSON-Leser von Python an, gespeichert wären sie kein gültiges JSON mehr
    # und die Seite ließe sich nicht mehr laden. Nur ein `float` kann das sein: `math.isfinite` auf einer riesigen ganzen
    # Zahl (`10**400`) würfe `OverflowError`.
    if isinstance(value, float) and not math.isfinite(value):
        raise HTTPException(status_code=422, detail=f"„{_field_name(schema, path)}“: Bitte eine Zahl eintragen.")
    low, high = _bound(schema, "minimum"), _bound(schema, "maximum")
    if (low is not None and value < low) or (high is not None and value > high):
        raise HTTPException(
            status_code=422,
            detail=f"„{_field_name(schema, path)}“: {_range_text(low, high)} Eingetragen ist {_number_text(value)}.",
        )


_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "boolean": (bool,),
    "integer": (int,),
    "number": (int, float),
    "array": (list,),
    "object": (dict,),
}


def _check(value: Any, schema: dict[str, Any], path: str) -> None:
    """Bewusst schmal (keine jsonschema-Abhängigkeit): Typ, Pflichtfelder, Enum, `pattern`, Zeitplan-Felder
    (`x-widget: "schedule"`), `minimum`/`maximum` bei Zahlen, `maxItems` bei Listen."""
    expected = schema.get("type")
    if value is None:
        return
    if expected in _TYPES:
        ok = isinstance(value, _TYPES[expected]) and not (expected in ("integer", "number") and isinstance(value, bool))
        if not ok:
            raise HTTPException(status_code=422, detail=f"„{path}“ hat den falschen Typ (erwartet {expected}).")
        if expected in ("integer", "number"):
            _check_number(value, schema, path)
    if "enum" in schema and value not in schema["enum"]:
        raise HTTPException(
            status_code=422,
            detail=f"„{_field_name(schema, path)}“ muss einer dieser Werte sein: {', '.join(map(str, schema['enum']))}.",
        )
    if isinstance(value, str) and value != "" and isinstance(schema.get("pattern"), str):
        limit = schema["maxLength"] if isinstance(schema.get("maxLength"), int) and schema["maxLength"] > 0 else _PATTERN_MAX_LENGTH
        if len(value) > limit:
            raise HTTPException(status_code=422, detail=f"„{path}“ ist zu lang (höchstens {limit} Zeichen).")
        if not _pattern_matches(schema["pattern"], value):
            raise HTTPException(
                status_code=422,
                detail=f"„{path}“: {schema.get('x-pattern-message') or 'Das Format stimmt nicht.'}",
            )
    if isinstance(value, str) and schema.get("x-widget") == "schedule":
        _check_schedule(value, schema, path)
    if expected == "object" and isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in schema.get("required") or []:
            if value.get(key) in (None, ""):
                raise HTTPException(status_code=422, detail=f"„{path}.{key}“ ist ein Pflichtfeld.")
        for key, sub in props.items():
            if key in value:
                _check(value[key], sub, f"{path}.{key}")
    max_items = schema.get("maxItems")
    if expected == "array" and isinstance(value, list) and isinstance(max_items, int) and len(value) > max_items:
        raise HTTPException(status_code=422, detail=f"„{_field_name(schema, path)}“: höchstens {max_items} Einträge.")
    items = schema.get("items")
    if expected == "array" and isinstance(value, list) and isinstance(items, dict):
        for i, item in enumerate(value, start=1):
            item_path = f"{path}[{i}]"
            if item is None and items.get("type") == "object":
                raise HTTPException(status_code=422, detail=f"„{item_path}“ benötigt einen Eintrag.")
            _check(item, items, item_path)


async def _record(session, ext_id: str, *, change: bool = False) -> tuple[str, ExtensionRecord]:  # noqa: ANN001
    """(heutige Kennung, Registry-Zeile) zur Kennung aus der Adresse, siehe `resolve_extension`."""
    return await resolve_extension(session, ext_id, change=change, not_found="Unbekannte Erweiterung.")


def _display_schema(value: Any, settings: Any) -> Any:
    if isinstance(value, list):
        return [_display_schema(item, settings) for item in value]
    if isinstance(value, dict):
        return {
            key: display_text(settings, item) if key in {"title", "description"} and isinstance(item, str)
            else _display_schema(item, settings)
            for key, item in value.items()
        }
    return value


async def _settings_out(
    session, ext_id: str, values: dict[str, Any], secrets_cleared: list[str] | None = None, *, settings=None  # noqa: ANN001
) -> ExtensionSettingsOut:
    schema = schema_for(ext_id)
    slots = []
    for spec in _secret_slots_spec(schema, values):
        stored = set((await session.execute(select(Secret.label).where(Secret.label.in_(spec["labels"])))).scalars())
        # Ersetzen und Entfernen nehmen dieses Label; es muss das sein, unter dem das Modul das Geheimnis liest.
        label = next((candidate for candidate in spec["labels"] if candidate in stored), spec["labels"][0])
        shown = _display_schema(spec, settings)
        slots.append(SecretSlot(
            label=label, title=shown.get("title") or shown["label"], description=shown.get("description"),
            item=spec.get("item"), is_set=bool(stored), optional=bool(spec.get("optional")),
            target_revision=extension_setup.secret_target_revision(schema, values, spec),
        ))
    return ExtensionSettingsOut(
        schema=_display_schema(schema, settings), values=values, secrets=slots, secrets_cleared=secrets_cleared or [],
    )


@router.get(
    "/{ext_id}/settings",
    response_model=ExtensionSettingsOut,
    response_model_by_alias=True,
    responses=error_responses(401, 403, 404, 409, 507),
)
async def get_extension_settings(ext_id: str, session: SessionDep, settings: SettingsDep) -> ExtensionSettingsOut:
    ext_id, record = await _record(session, ext_id)
    return await _settings_out(session, ext_id, dict(record.settings or {}), settings=settings)


@router.put(
    "/{ext_id}/settings",
    response_model=ExtensionSettingsOut,
    response_model_by_alias=True,
    responses=error_responses(400, 401, 403, 404, 409, 422, 429, 503, 507),
)
async def put_extension_settings(
    ext_id: str, payload: ExtensionSettingsIn, request: Request, session: SessionDep, settings: SettingsDep,
    user: CurrentUser,
) -> ExtensionSettingsOut | JSONResponse:
    ext_id, record = await _record(session, ext_id, change=True)
    schema = schema_for(ext_id)
    if not schema or not schema.get("properties"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Diese Erweiterung hat keine Einstellungen.")

    known = schema["properties"]
    # Gespeichert werden nur Schlüssel des Schemas, interne Zustände der Erweiterung bleiben unangetastet.
    # `x-hidden`-Felder pflegt die Erweiterung über eigene Routen (z. B. die Profile der Gameserver);
    # eine alte Kopie aus der Oberfläche darf sie nicht überschreiben.
    writable = {k: v for k, v in known.items() if not (isinstance(v, dict) and v.get("x-hidden"))}
    incoming = {k: v for k, v in payload.values.items() if k in writable}
    _check(incoming, {"type": "object", "properties": writable}, "Einstellungen")

    await release_connection(session)
    async with extension_settings.lock_for(record.id):
        await extension_settings.reserve_merge_settings_write(session, record.id)
        await session.refresh(record, ["settings"])
        stored = dict(record.settings or {})
        merged = {**stored, **incoming}
        # Ein `null` entfernt den Wert, dann gilt wieder der Standard.
        for key, value in incoming.items():
            if value is None:
                merged.pop(key, None)
        # Pflichtfelder gelten für den Stand nach dem Zusammenführen (die Oberfläche schickt nur Geändertes);
        # ein Standardwert im Schema zählt wie in der Einrichtungsprüfung als gesetzt.
        required = [k for k in schema.get("required") or [] if (known.get(k) or {}).get("default") is None]
        _check(merged, {"type": "object", "properties": {}, "required": required}, "Einstellungen")
        changed = sorted(k for k in incoming if stored.get(k) != merged.get(k))

        # Ein Geheimnis gehört zu seinem Ziel: wer die Adresse ändert, gibt es neu ein.
        # Gemeldet (Antwort und Protokoll) wird nur, was wirklich im Tresor lag.
        stored_rows = []
        to_clear = extension_setup.secrets_to_clear(schema, stored, merged)
        for label in to_clear:
            row = (await session.execute(select(Secret).where(Secret.label == label))).scalar_one_or_none()
            if row is not None:
                stored_rows.append(row)
        tls_labels = extension_setup.secrets_exposed_by_tls(schema, stored, merged)
        http_labels = extension_setup.secrets_exposed_over_http(schema, stored, merged)
        exposed_labels = set(tls_labels + http_labels).difference(to_clear)
        stored_exposed = set()
        if exposed_labels:
            stored_exposed = set(
                (await session.execute(select(Secret.label).where(Secret.label.in_(exposed_labels)))).scalars()
            )
        exposed = [label for label in tls_labels if label in stored_exposed]
        exposed_http = [label for label in http_labels if label in stored_exposed]
        if (exposed or exposed_http) and not stored_rows:
            if exposed_http:
                detail = (
                    "Mit dieser Änderung sendet Nodvard Deck die hinterlegten Zugangsdaten bei der Anmeldung "
                    "unverschlüsselt über HTTP. Bitte zur Bestätigung das aktuelle Passwort eingeben."
                )
            else:
                detail = (
                    "Mit dieser Änderung prüft Nodvard Deck das Zertifikat schwächer, und die hinterlegten Zugangsdaten "
                    "gehen dann auch an einen Server, der bisher abgelehnt wurde. Bitte zur Bestätigung das aktuelle "
                    "Passwort eingeben."
                )
            refused = await confirm_stored_secret_change(
                request, session, settings, user, payload.current_password, payload.totp_code, "tresor_ersetzen", detail,
            )
            if refused is not None:
                return refused
        if stored_rows:
            # Löscht gespeicherte Zugangsdaten wie „Löschen“ auf der Seite Tresor, also mit derselben Bestätigung.
            refused = await confirm_stored_secret_change(
                request, session, settings, user, payload.current_password, payload.totp_code, "tresor_loeschen",
                "Mit dieser Änderung werden hinterlegte Zugangsdaten gelöscht. Bitte zur Bestätigung das aktuelle "
                "Passwort eingeben.",
            )
            if refused is not None:
                return refused
        if ext_id == "npm" and "url" in changed:
            try:
                await extensions_service.preserve_unbound_npm_cert_markers(settings, record.id, stored.get("url"))
            except OSError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Die alten Zertifikatsmarkierungen konnten keiner Adresse zugeordnet werden.",
                ) from exc
        cleared = []
        for row in stored_rows:
            cleared.append(row.label)
            await vault.delete_secret(session, row.id)
        if cleared:
            await session.flush()

        record.settings = merged
        await extension_setup.clear_last_test(session, ext_id)
        await session.commit()

    loaded = get_extension_runtime().loaded.get(ext_id)
    if loaded is not None:
        await loaded.ctx.settings._notify_changed(merged)

    await audit_service.log(
        session, actor_type="user", actor_id=user.id, action="extension.settings", outcome="success",
        target_type="extension", target_id=ext_id,
        detail={
            "changed": changed, **({"secrets_cleared": cleared} if cleared else {}),
            **({"tls_weakened": exposed} if exposed else {}),
            **({"http_login_enabled": exposed_http} if exposed_http else {}),
        },
    )
    await extensions_service.notify_secret_changed(session, cleared)
    return await _settings_out(session, ext_id, merged, cleared, settings=settings)


@router.put(
    "/{ext_id}/settings/fingerprint",
    response_model=ExtensionSettingsOut,
    response_model_by_alias=True,
    responses=error_responses(400, 401, 403, 404, 409, 422, 429, 503, 507),
)
async def pin_extension_fingerprint(
    ext_id: str, payload: FingerprintIn, request: Request, session: SessionDep, settings: SettingsDep,
    user: CurrentUser,
) -> ExtensionSettingsOut | JSONResponse:
    """Merkt den Fingerabdruck eines einzelnen Eintrags und lässt alles andere, wie es gespeichert ist; betrifft das
    hinterlegte Zugangsdaten, nur mit Passwort und gegebenenfalls Code (403 `confirm_required`)."""
    ext_id, record = await _record(session, ext_id, change=True)
    schema = schema_for(ext_id)
    lists = extension_setup.pinnable_lists(schema)
    if not lists:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Diese Erweiterung merkt keine Fingerabdrücke.")
    try:
        pin = sha256_fingerprint(payload.sha256)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    await release_connection(session)
    async with extension_settings.lock_for(record.id):
        await session.refresh(record, ["settings"])
        stored = dict(record.settings or {})
        found = next(
            (
                (key, index)
                for key in lists if isinstance(stored.get(key), list)
                for index, item in enumerate(stored[key])
                if isinstance(item, dict) and item.get("name") == payload.connection
            ),
            None,
        )
        if found is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Diesen Eintrag gibt es nicht.")
        key, index = found
        items = list(stored[key])
        entry = {**items[index], extension_setup.PIN_FIELD: pin}
        if extension_setup.SKIP_VERIFY_FIELD in schema["properties"][key]["items"]["properties"]:
            entry[extension_setup.SKIP_VERIFY_FIELD] = False
        items[index] = entry
        merged = {**stored, key: items}

        exposed = []
        for label in extension_setup.secrets_exposed_by_tls(schema, stored, merged):
            if (await session.execute(select(Secret.id).where(Secret.label == label))).first() is not None:
                exposed.append(label)
        if exposed:
            refused = await confirm_stored_secret_change(
                request, session, settings, user, payload.current_password, payload.totp_code, "tresor_ersetzen",
                "Die hinterlegten Zugangsdaten gehen künftig an den Server mit diesem neuen Zertifikat. Bitte zur "
                "Bestätigung das aktuelle Passwort eingeben.",
            )
            if refused is not None:
                return refused
        record.settings = merged
        await extension_setup.clear_last_test(session, ext_id)
        await session.commit()

    loaded = get_extension_runtime().loaded.get(ext_id)
    if loaded is not None:
        await loaded.ctx.settings._notify_changed(merged)
    await audit_service.log(
        session, actor_type="user", actor_id=user.id, action="extension.settings", outcome="success",
        target_type="extension", target_id=ext_id,
        detail={"changed": [key], **({"tls_weakened": exposed} if exposed else {})},
    )
    return await _settings_out(session, ext_id, merged, settings=settings)


def _checked_secret_slot(
    schema: dict[str, Any] | None, values: dict[str, Any], label: str, target_revision: str | None,
) -> dict[str, Any]:
    slot = extension_setup.secret_slot_for(schema, values, label)
    if slot is None:
        raise HTTPException(status_code=422, detail="Dieses Geheimnis gehört nicht zu dieser Erweiterung.")
    if target_revision is not None and target_revision != extension_setup.secret_target_revision(schema, values, slot):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Das Ziel für diese Zugangsdaten wurde geändert. Bitte die Seite neu laden.",
        )
    return slot


@router.put(
    "/{ext_id}/secrets",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses=error_responses(400, 401, 403, 404, 409, 422, 429, 503, 507),
)
async def put_extension_secret(
    ext_id: str, payload: SecretIn, request: Request, session: SessionDep, settings: SettingsDep, user: CurrentUser
) -> JSONResponse | None:
    """Hinterlegt ein Geheimnis der Erweiterung; ein schon gespeichertes ersetzt es nur mit Passwort und
    gegebenenfalls Code (403 `confirm_required`, sonst wie `PUT /secrets/{id}/value`)."""
    ext_id, record = await _record(session, ext_id, change=True)
    schema = schema_for(ext_id)
    await release_connection(session)
    async with extension_settings.lock_for(record.id):
        await session.refresh(record, ["settings"])
        values = dict(record.settings or {})
        slot = _checked_secret_slot(schema, values, payload.label, payload.target_revision)
        if extension_setup.secret_name_twice(values, slot):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Der Name „{slot['item']}“ kommt mehrfach vor. Erst einen der Einträge umbenennen und die "
                    "Einstellungen speichern, danach die Zugangsdaten hinterlegen."
                ),
            )
        if extension_setup.secret_target_missing(schema, values, slot):
            # Zugangsdaten erst speichern, wenn ihr Ziel feststeht.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Erst die Adresse eintragen und die Einstellungen speichern, danach die Zugangsdaten hinterlegen.",
            )

        keyring = vault.load_keyring(settings)
        existing = (await session.execute(select(Secret).where(Secret.label == payload.label))).scalar_one_or_none()
        if existing is not None:
            refused = await confirm_stored_secret_change(
                request, session, settings, user, payload.current_password, payload.totp_code, "tresor_ersetzen",
                "Hier sind schon Zugangsdaten hinterlegt. Zum Ersetzen bitte das aktuelle Passwort eingeben.",
            )
            if refused is not None:
                return refused
            await vault.replace_secret_value(session, keyring, existing.id, payload.value)
        else:
            await vault.create_secret(
                session, keyring, label=payload.label, kind="generic", plaintext=payload.value,
                owner_ext_id=ext_id, created_by_user_id=user.id,
            )
        await extension_setup.clear_last_test(session, ext_id)
        await audit_service.log(
            session, actor_type="user", actor_id=user.id, action="extension.secret_set", outcome="success",
            target_type="extension", target_id=ext_id, detail={"label": payload.label, "replaced": existing is not None},
        )
        await session.commit()
    await extensions_service.notify_secret_changed(session, [payload.label])
    return None


@router.delete(
    "/{ext_id}/secrets",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses=error_responses(400, 401, 403, 404, 409, 422, 429, 503, 507),
)
async def delete_extension_secret(
    ext_id: str,
    label: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    user: CurrentUser,
    payload: Annotated[SecretConfirm | None, Body()] = None,
    target_revision: Annotated[str | None, Query(min_length=64, max_length=64)] = None,
) -> JSONResponse | None:
    """Entfernt ein Geheimnis der Erweiterung (nur Labels aus `x-secrets`), ein gespeichertes nur mit Passwort und
    gegebenenfalls Code im Body (403 `confirm_required`). Idempotent: ein nicht gesetztes Geheimnis ist kein Fehler."""
    ext_id, record = await _record(session, ext_id, change=True)
    schema = schema_for(ext_id)
    await release_connection(session)
    async with extension_settings.lock_for(record.id):
        await session.refresh(record, ["settings"])
        values = dict(record.settings or {})
        _checked_secret_slot(schema, values, label, target_revision)
        existing = (await session.execute(select(Secret).where(Secret.label == label))).scalar_one_or_none()
        if existing is not None:
            confirm = payload or SecretConfirm()
            refused = await confirm_stored_secret_change(
                request, session, settings, user, confirm.current_password, confirm.totp_code, "tresor_loeschen",
                "Zum Entfernen der hinterlegten Zugangsdaten bitte das aktuelle Passwort eingeben.",
            )
            if refused is not None:
                return refused
            await vault.delete_secret(session, existing.id)
            await session.flush()
        await extension_setup.clear_last_test(session, ext_id)
        await audit_service.log(
            session, actor_type="user", actor_id=user.id, action="extension.secret_removed", outcome="success",
            target_type="extension", target_id=ext_id, detail={"label": label, "existed": existing is not None},
        )
        await session.commit()
    if existing is not None:
        await extensions_service.notify_secret_changed(session, [label])
    return None


async def _test_secret_versions(
    session: AsyncSession, schema: dict[str, Any] | None, values: dict[str, Any],
) -> dict[str, datetime | None]:
    labels = {label for spec in _secret_slots_spec(schema, values) for label in spec["labels"]}
    if not labels:
        return {}
    rows = await session.execute(select(Secret.id, Secret.rotated_at).where(Secret.label.in_(labels)))
    return {secret_id: rotated_at for secret_id, rotated_at in rows}


async def _known_secret_values(session: AsyncSession, settings: Settings, secret_ids: Iterable[str]) -> list[str]:
    """Klartexte nur zum Schwärzen von Fehlertexten."""
    keyring = vault.load_keyring(settings)
    out: list[str] = []
    for secret_id in secret_ids:
        try:
            out.append(await vault.read_secret_plaintext(session, keyring, secret_id))
        except Exception:  # noqa: BLE001, S112 - ein unlesbares Geheimnis darf den Test nicht verhindern
            continue
    return out


@router.post(
    "/{ext_id}/test",
    response_model=TestOut,
    responses=error_responses(401, 403, 404, 409, 422, 429, 503, 507),
)
async def test_extension(
    ext_id: str,
    session: SessionDep,
    settings: SettingsDep,
    user: CurrentUser,
    payload: Annotated[TestIn, Body()] = TestIn(),
) -> TestOut:
    """Verbindung der Erweiterung prüfen, mit dem Recht zum Bearbeiten der Einstellungen (`extensions.manage`).
    Das Ergebnis wird als „letzter Test“ gemerkt (`needs_setup` in der Erweiterungsliste) und protokolliert."""
    ext_id, record = await _record(session, ext_id, change=True)
    runtime = get_extension_runtime()
    loaded = runtime.loaded.get(ext_id)
    if loaded is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Die Erweiterung ist ausgeschaltet. Bitte erst einschalten, dann testen.",
        )
    channel = extension_test.find_channel(runtime, ext_id)
    if payload.mode == "message" and channel is None:
        raise HTTPException(status_code=422, detail="Diese Erweiterung kann keine Nachrichten senden.")

    extension_test.check_rate_limit(user.id)

    store_id = record.id
    schema = schema_for(ext_id)
    async with extension_settings.lock_for(store_id):
        await session.refresh(record, ["settings", "updated_at"])
        values = dict(record.settings or {})
        tested_settings = record.updated_at
        tested_secrets = await _test_secret_versions(session, schema, values)
        secrets = await _known_secret_values(session, settings, tested_secrets)
        if payload.mode == "message":
            branding = await load_branding(session, edition.of(settings))
        await release_connection(session)

    if payload.mode == "message":
        outcome = await extension_test.send_test_message(
            channel=channel, settings=values, schema=schema, secrets=secrets, product_name=branding.product_name
        )
    else:
        outcome = await extension_test.run_connection_test(
            loaded, settings=values, schema=schema, secrets=secrets, channel=channel
        )
    del secrets  # nach dem Schwärzen nicht länger als nötig im Speicher halten

    async with extension_settings.lock_for(store_id):
        current_settings = await extensions_service.get_record_updated_at(session, store_id)
        save_result = current_settings == tested_settings and (
            await _test_secret_versions(session, schema, values) == tested_secrets
        )
        await extension_setup.record_test(
            session, ext_id, ok=outcome.ok, message=outcome.message, actor_id=user.id,
            mode=payload.mode, kind=outcome.kind, save_result=save_result,
        )
        await session.commit()
    return TestOut(
        ok=outcome.ok,
        message=outcome.message,
        details=[TestDetailOut(name=d.name, ok=d.ok, message=d.message) for d in outcome.details] or None,
    )
