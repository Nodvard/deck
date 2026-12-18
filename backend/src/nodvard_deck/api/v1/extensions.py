"""Extension-Registry: Auflisten, Ein- und Ausschalten und das Frontend-Bundle einer Erweiterung."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, Response
from nodvard_sdk.manifest import KNOWN_STAGES
from pydantic import BaseModel
from sqlalchemy import select

from ...ext.runtime import get_extension_runtime
from ...edition import of
from ...models import ExtensionRecord, User
from ...services import audit as audit_service
from ...services import extension_setup
from ...services import extensions as extensions_service
from ...services.auth import user_has_permission
from ...version import __version__
from ..deps import CurrentUser, SessionDep, SettingsDep, require_permission
from ..models import RequestModel
from ..responses import error_responses, file_responses

router = APIRouter(prefix="/extensions", tags=["extensions"])


async def refuse_stale_twin_address(session, ext_id: str) -> None:
    """409, wenn unter `ext_id` eine weiterhin gespeicherte, ungenutzte Registry-Zeile liegt."""
    if await extensions_service.is_stale_twin_address(session, ext_id):
        runtime = get_extension_runtime()
        if selected := runtime.missing_bundled_twins.get(ext_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Unter „{ext_id}“ liegt ein ungenutzter Stand. Verwende „{selected}“.",
            )
        canonical = runtime.canonical(ext_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"„{ext_id}“ ist die alte Kennung von „{canonical}“, und darunter liegt noch ein älterer Stand, "
                f"den die Erweiterung nicht nutzt. Damit nichts verwechselt wird, geht das nur über „{canonical}“."
            ),
        )


async def resolve_extension(
    session, ext_id: str, *, change: bool = False, not_found: str = "Unbekannte Extension."
) -> tuple[str, ExtensionRecord]:
    """Kennung aus der Adresse -> (heutige Kennung, Registry-Zeile); eine alte Kennung (`legacy_ids`) gilt wie die
    heutige. 404 ohne Zeile. `change=True` für alles, was etwas ändert, prüft zusätzlich `refuse_stale_twin_address`."""
    canonical = get_extension_runtime().canonical(ext_id)
    # get_record liefert die Zeile der Speicher-Kennung, die nach einer Umbenennung noch eine alte sein kann.
    record = await extensions_service.get_record(session, canonical)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found)
    if change:
        await refuse_stale_twin_address(session, ext_id)
    return canonical, record


def _has_settings(ext_id: str) -> bool:
    from .extension_settings import schema_for

    schema = schema_for(ext_id) or {}
    return any(not p.get("x-hidden") for p in (schema.get("properties") or {}).values())


def _effective_state(record: ExtensionRecord) -> str:
    """Der gemeldete Zustand berücksichtigt Ladefehler."""
    if record.state == "enabled" and record.last_error:
        return "error"
    return record.state


def _left_over(runtime, record: ExtensionRecord) -> bool:  # noqa: ANN001
    """Eine fehlende mitgelieferte Erweiterung ohne aktive Einschaltentscheidung."""
    return record.state not in ("enabled", "error") and extensions_service.is_missing_bundled(runtime, record)


class TakeoverRequestOut(BaseModel):
    """Eine Erweiterung, die gespeicherte Daten einer anderen übernehmen will (gleiche oder frühere Kennung)."""

    id: str
    """Kennung der neuen Erweiterung; erlaubt wird über `POST /extensions/{id}/takeover`."""
    old_id: str
    """Die Kennung, unter der die Daten liegen; gleich `id`, wenn die neue genauso heißt wie die bisherige."""
    name: str
    source: str
    """`pip` bei einem nachinstallierten Paket, `bundled` bei einem Ordner im Erweiterungsverzeichnis."""
    permissions: list[str]
    """Die Rechte aus ihrem Manifest."""
    allowed: bool = False
    """Schon erlaubt; die Übernahme gilt ab dem nächsten Start, bis dahin läuft keine der beiden."""


class ExtensionOut(BaseModel):
    id: str
    version: str
    api_version: str
    state: str
    """`enabled`, `disabled`, `error` oder `incompatible`."""
    unavailable: bool = False
    """Eine aktive mitgelieferte Erweiterung fehlt im Image; ihre Daten bleiben erhalten."""
    manifest_id: str | None = None
    """Bei `unavailable` die Kennung im zuletzt gespeicherten Manifest."""
    removal_reported: bool = False
    """Deck hat das Fehlen dieser Erweiterung bereits gemeldet."""
    source: str
    name: str | None
    description: str | None
    icon: str | None
    granted_permissions: list[str]
    pending_permissions: list[str] = []
    """Im installierten Manifest angeforderte Rechte, die noch nicht bestätigt sind."""
    last_error: str | None
    category: str | None = None
    """Gruppe in der Modul-Auswahl (aus dem Manifest, siehe `ExtensionManifest.category`)."""
    sort_order: int = 100
    stage: str = "stable"
    """Reifegrad aus dem Manifest (`ExtensionManifest.stage`): `stable` oder `beta`, bei `beta` zeigt die Oberfläche ein
    Abzeichen „Beta“. Fehlt das Feld im Manifest, steht hier `stable`."""
    has_settings: bool = False
    needs_setup: bool = False
    """Nur bei eingeschalteten Erweiterungen: Pflichtfelder oder Pflicht-Zugangsdaten fehlen,
    oder der letzte Verbindungstest ist fehlgeschlagen (Gründe in `setup_reasons`)."""
    setup_reasons: list[str] = []
    last_test: dict | None = None
    """Ergebnis des letzten Verbindungstests `{ok, message, at}`; weg nach jeder Änderung von Einstellungen oder
    Zugangsdaten."""
    bundled: bool = False
    """`true` bei mitgelieferten Erweiterungen (`source == "bundled"`). Ihre eigene `version` wird bis zur 1.0
    nicht gepflegt, maßgeblich ist die Programmversion."""
    display_version: str | None = None
    """Die angezeigte Version: bei mitgelieferten Erweiterungen die Programmversion, bei nachinstallierten die eigene."""
    legacy_ids: list[str] = []
    """Frühere Kennungen einer umbenannten Erweiterung (`legacy_ids` im Manifest). Adressen mit einer alten Kennung
    gelten weiter (als veraltet markiert) und meinen diese Erweiterung; `id` ist immer die heutige. Liegt unter einer
    alten Kennung noch ein verwaister Zwilling, ändern die Kern-Adressen über sie nichts (409)."""
    takeover_requests: list[TakeoverRequestOut] = []
    """Nur für Verwalter: Erweiterungen, die die Daten dieser hier übernehmen wollen. Sie werden erst geladen, wenn ein
    Admin das erlaubt; leer für alle anderen."""

    @classmethod
    def from_model(cls, record: ExtensionRecord) -> "ExtensionOut":
        """`id` ist die heutige Kennung, auch wenn der Stand noch in der Zeile einer alten Kennung liegt."""
        runtime = get_extension_runtime()
        ext_id = runtime.canonical(record.id)
        manifest = record.manifest or {}
        unavailable = record.state in ("enabled", "error") and extensions_service.is_gone_bundled(runtime, record)
        return cls(
            id=ext_id,
            version=record.version,
            api_version=record.api_version,
            state=_effective_state(record),
            unavailable=unavailable,
            manifest_id=extensions_service.stored_manifest_id(record) if unavailable else None,
            source=record.source,
            name=manifest.get("name"),
            description=manifest.get("description"),
            icon=manifest.get("icon"),
            granted_permissions=extensions_service.valid_grants(record.granted_permissions),
            pending_permissions=extensions_service.pending_permissions(record),
            last_error=record.last_error,
            category=manifest.get("category") or None,
            sort_order=manifest.get("sort_order") if isinstance(manifest.get("sort_order"), int) else 100,
            stage=manifest["stage"] if manifest.get("stage") in KNOWN_STAGES else "stable",
            has_settings=_has_settings(ext_id),
            bundled=record.source == "bundled",
            display_version=__version__ if record.source == "bundled" else record.version,
            legacy_ids=runtime.legacy_ids_of(ext_id),
        )


async def _with_setup(
    session, records: list[ExtensionRecord], user: User  # noqa: ANN001 - AsyncSession
) -> list[ExtensionOut]:
    """`ExtensionOut` samt „Einrichtung nötig“; Geheimnisse und Testergebnisse werden einmal für alle geladen."""
    from .extension_settings import schema_for

    labels = await extension_setup.present_secret_labels(session)
    tests = await extension_setup.load_last_tests(session)
    removal_notified = await extensions_service.removal_notified_ids(session)
    # Der Text eines Testergebnisses nennt Adressen und Fehlergründe: nur für Verwalter.
    can_manage = user_has_permission(user, "extensions.manage")
    out: list[ExtensionOut] = []
    for record in records:
        item = ExtensionOut.from_model(record)
        item.removal_reported = item.unavailable and record.id in removal_notified
        if can_manage:
            item.takeover_requests = [
                TakeoverRequestOut(
                    id=ext_id, old_id=old, name=found.manifest.name, source=found.source,
                    permissions=list(found.manifest.permissions), allowed=allowed,
                )
                for ext_id, old, found, allowed in extensions_service.takeover_requests(record)
            ]
        last = tests.get(record.id)
        item.last_test = last if (last is None or can_manage) else {"ok": last.get("ok"), "at": last.get("at")}
        if item.state == "enabled" and not item.unavailable:
            reasons = extension_setup.setup_reasons(
                schema_for(item.id), dict(record.settings or {}), labels, last, with_test_message=can_manage
            )
            item.setup_reasons = reasons
            item.needs_setup = bool(reasons)
        out.append(item)
    return out


async def _audit_toggle(session, user: User, action: str, ext_id: str, record: ExtensionRecord | None) -> None:  # noqa: ANN001
    """Protokolleintrag fürs bewusste Ein- und Ausschalten; `state` ist das Ergebnis (nach einem Absturz `error`)."""
    detail: dict = {"state": record.state if record else None}
    # Bietet die Erweiterung Adressen ohne Anmeldung an (`public=True`, Berechtigung `api.public`),
    # steht das im Protokoll: wer sie einschaltet, soll es nachlesen können.
    public_routes = extensions_service.public_route_prefixes(ext_id)
    if public_routes:
        detail["public_routes"] = public_routes
    await audit_service.log(
        session, actor_type="user", actor_id=user.id, action=action, outcome="success",
        target_type="extension", target_id=ext_id, detail=detail,
    )


@router.get("", responses=error_responses(401, 403, 404, 507))
async def list_extensions(session: SessionDep, user: CurrentUser, settings: SettingsDep) -> list[ExtensionOut]:
    """Erweiterungen unter ihrer heutigen Kennung, ohne Zwillinge und ausgeschaltete entfallene Module."""
    runtime = get_extension_runtime()
    result = await session.execute(select(ExtensionRecord).order_by(ExtensionRecord.id))
    records = [r for r in result.scalars().all() if not runtime.is_stale_twin(r.id)
               and r.id not in runtime.missing_bundled_twins
               and (of(settings).choose_modules or runtime.canonical(r.id) in runtime.discovered)
               and not _left_over(runtime, r)]
    items = await _with_setup(session, records, user)
    return sorted(items, key=lambda item: item.id)


@router.get("/{ext_id}", responses=error_responses(401, 403, 404, 409, 507))
async def get_extension(ext_id: str, session: SessionDep, user: CurrentUser, settings: SettingsDep) -> ExtensionOut:
    """Auch über eine alte Kennung (`legacy_ids`); die Antwort nennt die heutige in `id`."""
    if not of(settings).choose_modules and get_extension_runtime().canonical(ext_id) not in get_extension_runtime().discovered:
        raise HTTPException(404, "Dieses Modul ist in dieser Ausgabe nicht verfügbar.")
    _, record = await resolve_extension(session, ext_id)
    return (await _with_setup(session, [record], user))[0]


class EnableExtensionIn(RequestModel):
    confirmed_permissions: list[str] = []


@router.post(
    "/{ext_id}/enable",
    dependencies=[Depends(require_permission("extensions.manage"))],
    responses=error_responses(401, 403, 404, 409, 507),
)
async def enable_extension(
    ext_id: str, request: Request, session: SessionDep, settings: SettingsDep, user: CurrentUser,
    payload: EnableExtensionIn | None = None,
) -> ExtensionOut:
    # Fehlt die Zeile, meldet das Einschalten selbst den Grund (404 mit Text aus dem Dienst).
    await refuse_stale_twin_address(session, ext_id)
    canonical = get_extension_runtime().canonical(ext_id)
    try:
        await extensions_service.enable_extension(
            request.app, session, settings, canonical,
            confirmed_permissions=payload.confirmed_permissions if payload is not None else [],
        )
    except extensions_service.PermissionConfirmationRequired as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except extensions_service.ExtensionLoadError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    record = await extensions_service.get_record(session, canonical)
    # Eine bewusste Entscheidung: der Kern schaltet die Erweiterung nie wieder von selbst ein.
    await extensions_service.record_user_choice(session, canonical)
    await _audit_toggle(session, user, "extension.enabled", canonical, record)
    return ExtensionOut.from_model(record)


class TakeoverIn(RequestModel):
    old_id: str


class TakeoverOut(BaseModel):
    restart_needed: bool = True
    """Die Übernahme gilt ab dem nächsten Start von Nodvard Deck."""
    switched_off: bool
    """Die Zeile der alten Kennung war eingeschaltet und ist jetzt aus, weil die neue Erweiterung mehr Rechte will."""
    extra_permissions: list[str]
    """Diese Rechte hatte die alte Erweiterung nicht."""


@router.post(
    "/{ext_id}/takeover",
    dependencies=[Depends(require_permission("extensions.manage"))],
    responses=error_responses(401, 403, 404, 409, 507),
)
async def allow_takeover(ext_id: str, payload: TakeoverIn, session: SessionDep, user: CurrentUser) -> TakeoverOut:
    """Erlaubt der wartenden Erweiterung `ext_id`, die gespeicherten Daten unter `old_id` zu übernehmen, ab dem nächsten
    Start. 404, wenn sie nicht darauf wartet; 409, wenn `old_id` schon einer anderen gehört."""
    try:
        extra = await extensions_service.allow_takeover(session, ext_id, payload.old_id, user_id=user.id)
    except extensions_service.TakeoverConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except extensions_service.TakeoverError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return TakeoverOut(switched_off=bool(extra), extra_permissions=extra)


@router.get(
    "/{ext_id}/frontend/index.js",
    response_class=Response,
    responses={
        **error_responses(400, 404, 416),
        **file_responses("application/javascript", ranges=True),
        304: {"description": "Unverändert."},
    },
)
async def get_extension_frontend_bundle(ext_id: str, request: Request) -> Response:
    """Öffentlich wie das Kern-Frontend (ein Bundle ist nur Code, keine Nutzerdaten) und unabhängig vom Ladezustand der
    Erweiterung. Auch über eine alte Kennung (`legacy_ids`): offene Tabs mit altem Stand laden so das heutige Bundle."""
    # Bewusst unter /extensions/{id} statt /ext/<id>: ein statisches Bundle braucht keinen laufenden Extension-Router.
    runtime = get_extension_runtime()
    discovered = runtime.discovered.get(runtime.canonical(ext_id))
    if discovered is None or not discovered.ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannte Extension.")
    manifest = discovered.manifest
    assert manifest is not None  # discovered.ok garantiert das
    if not manifest.frontend:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Diese Extension liefert kein Frontend-Bundle.")

    bundle_path = (discovered.source_path / manifest.frontend).resolve()
    extension_root = discovered.source_path.resolve()
    if extension_root not in bundle_path.parents or not bundle_path.is_file():
        # `manifest.frontend` ist Freitext aus einer extension.toml: ohne diese Prüfung könnte ein Manifest
        # mit "../../../etc/passwd" außerhalb des Extension-Verzeichnisses lesen.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Frontend-Bundle nicht gefunden.")
    # Feste URL ohne Inhaltshash: ohne `no-cache` hielt der Browser nach einem Redeploy stundenlang das alte Bundle
    # (siehe main.py::_cache_policy_for). `no-cache` heißt, immer per ETag zu revalidieren. Anders als `StaticFiles`
    # beantwortet eine aus einer Route zurückgegebene `FileResponse` `If-None-Match` nicht selbst, das geschieht hier.
    response = FileResponse(
        bundle_path, media_type="application/javascript",
        headers={"Cache-Control": "no-cache"}, stat_result=bundle_path.stat(),
    )
    if request.headers.get("if-none-match") == response.headers["etag"]:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers={"ETag": response.headers["etag"], "Cache-Control": "no-cache"},
        )
    return response


@router.post(
    "/{ext_id}/disable",
    dependencies=[Depends(require_permission("extensions.manage"))],
    responses=error_responses(401, 403, 404, 409, 507),
)
async def disable_extension(ext_id: str, request: Request, session: SessionDep, user: CurrentUser) -> ExtensionOut:
    canonical, _ = await resolve_extension(session, ext_id, change=True)
    # Vor dem Schalten: bricht die Anfrage danach ab, bleibt kein unberührtes, ausgeschaltetes Modul zurück.
    await extensions_service.record_user_choice(session, canonical)
    await extensions_service.disable_extension(request.app, session, canonical)
    # Kein session.refresh(): die Zeile ist (Identity Map) dasselbe Objekt, das disable_extension() gerade geändert hat;
    # ein refresh() lüde den alten DB-Stand und überschriebe die noch nicht geflushte Änderung.
    record = await extensions_service.get_record(session, canonical)
    await _audit_toggle(session, user, "extension.disabled", canonical, record)
    return ExtensionOut.from_model(record)
