"""Anwendungseinstiegspunkt, nur für einen Worker, weil Registry, Event-Bus und Scheduler Prozesszustand halten."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from pathlib import Path

import asyncssh
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from nodvard_sdk.errors import HostUnreachable, SecretNotOwned
from nodvard_sdk.errors import PermissionDenied as ExtensionPermissionDenied
from nodvard_sdk.types import Event
from sqlalchemy.exc import OperationalError as SqlOperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import Scope

from .api import api_v1_router
from .api.methods import ApiMethodsMiddleware
from .api.responses import describe_required_headers
from .api.body_limit import BodyLimitMiddleware
from .api.errors import ErrorMiddleware, install_coded_error_handler, install_validation_error_handler
from .api.edition import dock_route_allowed
from .api.proxy_headers import ProxyHeadersMiddleware
from .api.security_headers import SecurityHeadersMiddleware
from .config import ENV_PREFIX, EXT_PLACE_MARKER, Settings, get_settings, legacy_env_blocking, legacy_env_refusal
from .edition import of
from .core import bootstate, trusted_proxies
from .core.demo_seed import DemoBlockedError, seed_demo_data
from .core.error_text import describe_connection_error
from .core.events import get_event_bus
from .core.gate import fail_interrupted_on_boot as fail_interrupted_actions_on_boot
from .core.gate import shutdown_running as shutdown_running_actions
from .core.log_filters import install_access_log_filters
from .core.metrics_history import get_metrics_collector
from .core.restart import exit_if_requested
from .core.scheduler import get_scheduler_service, register_core_jobs
from .core.security import HashingBusy
from .core.ssh import SshError
from .db.session import get_engine, session_scope
from .ext.context import CallerPermissionDenied, OutboundLocalDenied
from .services import update_helper
from .services.auth import (
    end_old_web_logins,
    ensure_builtin_roles,
    prepare_setup_code,
    restore_code_limits,
    web_key_since,
)
from .services.extensions import discover_and_sync, dispatch_removal_notices, load_enabled_from_registry
from .services.jobs import mark_interrupted_on_boot
from .services.restore import record_result as record_restore_result
from .version import __version__
from .telemetry import service as telemetry_service

_event_logger = logging.getLogger("nodvard_deck.events")
_demo_logger = logging.getLogger("nodvard_deck.demo")
_boot_logger = logging.getLogger("nodvard_deck.boot")

APP_LOCK_WAIT_S = 20.0
"""So lange wartet die Anwendung auf die Sperre des Datenordners (etwa ein laufendes `boot`), bevor sie ohne Sperre
weitermacht."""
APP_LOCK_RETRY_S = 0.2
STARTED_OK_RETRY_S = 60.0
"""Scheitert das Festhalten von `started_ok`, wird es in diesem Abstand wiederholt, bis es klappt."""


SPA_CSP = (
    "default-src 'self'; style-src 'self' 'nonce-__DECK_CSP_NONCE__'; style-src-attr 'none'; "
    "img-src 'self' data: blob:; font-src 'self'; connect-src 'self' __DECK_CSP_SOCKET__; "
    "frame-src blob:; object-src 'none'; base-uri 'self'; form-action 'self'"
)
"""Bilder aus Uploads und Blob-Vorschauen; Frames nur für die PDF-Vorschau in Dokumente."""


def _socket_source(scope: Scope) -> str:
    url = Request(scope).url
    # Nur die eigene Adresse, niemals Trennzeichen aus einem manipulierten Host-Header.
    try:
        host = url.netloc
    except ValueError:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9.\[\]:-]+", host):
        return ""
    return f"{'wss' if url.scheme == 'https' else 'ws'}://{host}"


# Auskommentierte Skripte zählen nicht: HTML-Kommentare überspringt der Parser selbst.
class _InlineScripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self._current: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and all(name != "src" for name, _ in attrs):
            self._current = []

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._current is not None:
            self.scripts.append("".join(self._current))
            self._current = None


def spa_script_policy(index_html: Path) -> str:
    """`script-src` der App-Seite: nur eigene Dateien und die eingebetteten Skripte der `index.html` über ihre
    Prüfsumme."""
    try:
        return _script_policy(index_html.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return "script-src 'self'"


def _script_policy(html: str) -> str:
    parser = _InlineScripts()
    # Der Browser rechnet die Prüfsumme über den Text mit LF als Zeilenende, auch wenn die Datei CRLF hat.
    parser.feed(html.replace("\r\n", "\n").replace("\r", "\n"))
    parser.close()
    hashes = {
        f"'sha256-{base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"
        for script in parser.scripts
    }
    return " ".join(["script-src", "'self'", *sorted(hashes)])


# `StaticFiles(html=True)` liefert `index.html` nicht für Tiefen-Links wie `/settings`; darum fällt jede 404 hier auf
# `index.html` zurück, außer unter `/api/` (siehe `_is_api_path()`).
class _SpaStaticFiles(StaticFiles):
    def __init__(self, *args, csp_legacy: bool = False, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if csp_legacy:
            _boot_logger.warning(
                "NODVARD_DECK_CSP_LEGACY wird ignoriert: Die Inhaltsrichtlinie bleibt strikt. "
                "Entferne die veraltete Einstellung."
            )

    def file_response(
        self, full_path: str | os.PathLike[str], stat_result: os.stat_result, scope: Scope, status_code: int = 200
    ) -> Response:
        if os.fspath(full_path).endswith(".html"):
            nonce = secrets.token_urlsafe(32)
            html = Path(full_path).read_text(encoding="utf-8")
            if "__DECK_CSP_NONCE__" not in html:
                meta = f'<meta name="csp-nonce" content="{nonce}">'
                html = html.replace("<head>", f"<head>{meta}", 1) if "<head>" in html else meta + html
            html = html.replace("__DECK_CSP_NONCE__", nonce)
            policy = SPA_CSP.replace("__DECK_CSP_NONCE__", nonce).replace("__DECK_CSP_SOCKET__", _socket_source(scope))
            policy = f"{policy}; {_script_policy(html)}"
            content = html.encode("utf-8")
            return Response(
                content=b"" if scope["method"] == "HEAD" else content,
                status_code=status_code,
                media_type="text/html",
                headers={"Content-Security-Policy": policy, "Content-Length": str(len(content))},
            )
        return super().file_response(full_path, stat_result, scope, status_code)

    async def get_response(self, path: str, scope: Scope):
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # Starlettes StaticFiles.get_response() wirft bei „nicht gefunden“ und gibt keine 404-Response zurück, die
            # sich einfach abfangen ließe.
            if exc.status_code != 404:
                raise
            # Ein unbekannter `/api/...`-Pfad (Tippfehler, Route einer deaktivierten Extension) landet auch hier und
            # darf nicht `index.html` mit 200 bekommen, sonst scheitern API-Aufrufer an „Unexpected token <“ statt an
            # einem ehrlichen 404.
            if _is_api_path(path) or _is_api_doc_path(path):
                raise
            response = await super().get_response("index.html", scope)
            path = "index.html"
        response.headers["Cache-Control"] = (
            "no-store" if response.headers.get("content-type", "").startswith("text/html") else _cache_policy_for(path)
        )
        return response


def _is_api_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lstrip("./")
    return normalized == "api" or normalized.startswith("api/")


_API_DOC_PATHS = frozenset({"docs", "docs/oauth2-redirect", "redoc", "openapi.json"})
"""Adressen der API-Doku von FastAPI; sind sie abgeschaltet, soll hier ein ehrlicher 404 kommen statt der App-Shell
(200, HTML)."""


def _is_api_doc_path(path: str) -> bool:
    return path.replace("\\", "/").lstrip("./").rstrip("/") in _API_DOC_PATHS


def _cache_policy_for(path: str) -> str:
    # Ohne `Cache-Control` cachen Browser heuristisch, ein veraltetes `index.html` verwiese auf gehashte Assets, die
    # es nach dem Rebuild nicht mehr gibt. `assets/` ist dauerhaft cachebar, alles andere nur mit Revalidierung.
    normalized = path.replace("\\", "/").lstrip("./")
    if normalized.startswith("assets/"):
        return "public, max-age=31536000, immutable"
    return "no-cache"


async def _log_event(event: Event) -> None:
    _event_logger.info("event name=%s correlation_id=%s", event.name, event.correlation_id)


async def _take_boot_lock(settings) -> tuple[bootstate.Lock, bool]:
    """Liefert die Startsperre und meldet, ob sie ein anderer Prozess hält."""
    # Die laufende Anwendung hält die Sperre des Datenordners, damit `boot` nie unter ihr etwas einspielt; geht sie
    # nicht, wird ohne Sperre weitergemacht.
    try:
        lock = await asyncio.to_thread(bootstate.acquire_lock, settings.data_dir, purpose="app", wait_s=APP_LOCK_WAIT_S)
    except bootstate.LockHeld:
        _boot_logger.error(
            "Die Sperre des Datenordners gehört einem anderen Prozess (läuft Nodvard Deck zweimal mit demselben Datenordner?). "
            "Ich starte trotzdem, aber ohne Sperre."
        )
        return bootstate.Lock(None, False), True
    except Exception:  # noqa: BLE001
        _boot_logger.exception("boot_lock_failed")
        return bootstate.Lock(None, False), False
    if not lock.held:
        _boot_logger.warning("Der Datenordner ließ sich nicht sperren (Dateisystem ohne Sperren?).")
    return lock, False


async def _dispatch_after_boot_lock(app: FastAPI, settings: Settings, notices: list[str]) -> None:
    while True:
        try:
            app.state.boot_lock = bootstate.acquire_lock(settings.data_dir, purpose="app")
        except bootstate.LockHeld:
            await asyncio.sleep(APP_LOCK_RETRY_S)
        except Exception:
            _boot_logger.exception("boot_lock_retry_failed")
            return
        else:
            break
    await dispatch_removal_notices(notices)


async def _mark_started_ok(settings, *, retry: bool = False) -> bool:
    try:
        await asyncio.to_thread(bootstate.mark_started_ok, settings.data_dir)
    except Exception as exc:  # noqa: BLE001 - nie ein Grund, nicht zu starten
        if retry:  # beim Wiederholen nur eine Zeile, kein Traceback je Minute
            _boot_logger.warning("boot_mark_started_retry_failed error=%s", type(exc).__name__)
        else:
            _boot_logger.exception("boot_mark_started_failed")
        return False
    return True


async def _keep_marking_started_ok(settings) -> None:
    # Bliebe `started_ok=false` stehen, hielte eine später zurückgestellte ältere Version die neue für nie gestartet.
    while True:
        await asyncio.sleep(STARTED_OK_RETRY_S)
        if await _mark_started_ok(settings, retry=True):
            _boot_logger.info("boot_mark_started_ok_retried")
            return


async def _load_trusted_proxies(settings) -> None:
    try:
        async with session_scope() as session:
            loaded = await trusted_proxies.load(session, settings)
    except Exception as exc:  # noqa: BLE001 - nie ein Grund, nicht zu starten
        trusted_proxies.reset()
        _boot_logger.warning("trusted_proxies_load_failed error=%s", type(exc).__name__)
        return
    if loaded.entries:
        _boot_logger.info("trusted_proxies source=%s entries=%d", loaded.source, len(loaded.entries))


async def _restore_code_limits() -> None:
    # Der Start darf daran nie scheitern (sonst Notseite oder Rückweg), und jedes Konto vorsorglich zu sperren,
    # sperrte den Besitzer bis zu einem Tag von allem aus, was einen Code verlangt. Die Warnung ist eine Zeile ohne
    # Traceback, weil `deploy_pi.sh` jeden Traceback als Fehler wertet.
    try:
        async with session_scope() as session:
            restored = await restore_code_limits(session)
    except Exception as exc:  # noqa: BLE001 - nie ein Grund, nicht zu starten
        first_line = next(iter(str(exc).splitlines()), "")[:200]
        _boot_logger.warning("code_limits_restore_failed error=%s: %s", type(exc).__name__, first_line)
        return
    if restored:
        _boot_logger.info("code_limits_restored entries=%d", restored)


async def _end_old_web_logins() -> None:
    # Scheitert das, fehlt auch der Merker, und der nächste Start holt es nach. Abgelehnt werden die alten Anmeldungen
    # unabhängig davon.
    try:
        # Eigene Transaktion: Scheitert erst der Widerruf, bleibt der Zeitpunkt stehen.
        async with session_scope() as session:
            since = await web_key_since(session)
        async with session_scope() as session:
            ended = await end_old_web_logins(session, created_before=since)
    except Exception as exc:  # noqa: BLE001 - nie ein Grund, nicht zu starten
        first_line = next(iter(str(exc).splitlines()), "")[:200]
        _boot_logger.warning("old_web_logins_end_failed error=%s: %s", type(exc).__name__, first_line)
        return
    if ended:
        _boot_logger.info("old_web_logins_ended count=%d", ended)


async def _record_pelican_result(settings) -> None:
    # Scheitert das, etwa an einer kurz gesperrten Datenbank, bleibt der Neustartauftrag stehen, und der nächste Abruf
    # von `GET /system/updates` hält das Ergebnis fest. Eine Zeile ohne Traceback wie bei `_restore_code_limits`.
    from .services import pelican_updates

    try:
        await pelican_updates.record_result(settings)
    except Exception as exc:  # noqa: BLE001 - nie ein Grund, nicht zu starten
        first_line = next(iter(str(exc).splitlines()), "")[:200]
        _boot_logger.warning("pelican_record_result_failed error=%s: %s", type(exc).__name__, first_line)


def _remember_ext_data_dir(settings: Settings) -> None:
    try:
        settings.remember_ext_data_dir()
    except OSError as exc:
        _boot_logger.warning("Der Ort der Moduldaten ließ sich nicht im Datenordner festhalten (%s).", type(exc).__name__)


def _log_legacy_ext_data_dir(settings: Settings) -> None:
    new = settings.ext_data_dir_moved_to()
    if new is None:
        return
    old = settings.ext_data_dir.resolve()
    marker = (settings.data_dir / EXT_PLACE_MARKER).resolve()
    _boot_logger.warning(
        "Die Daten der Module liegen noch am alten Ort %s und werden dort weiter benutzt. Ihr neuer Ort ist %s. "
        "Zum Umziehen Deck anhalten, den Inhalt von %s nach %s verschieben, die Datei %s löschen und Deck neu starten. "
        "Oder den alten Ort mit %sEXT_DATA_DIR=%s fest eintragen.",
        old, new.resolve(), old, new.resolve(), marker, ENV_PREFIX, old,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    blocked = legacy_env_blocking()
    if blocked:
        raise RuntimeError(legacy_env_refusal(blocked))
    settings.ensure_data_dir()
    lock, boot_lock_occupied = await _take_boot_lock(settings)
    app.state.boot_lock = lock
    try:
        async with _lifespan_body(app, boot_lock_occupied=boot_lock_occupied):
            yield
    finally:
        app.state.boot_lock.release()


@asynccontextmanager
async def _lifespan_body(app: FastAPI, *, boot_lock_occupied: bool):
    settings = get_settings()
    install_access_log_filters()  # falls das Logging nach dem Import neu eingerichtet wurde
    _remember_ext_data_dir(settings)
    _log_legacy_ext_data_dir(settings)
    app.state.started_at = time.monotonic()

    # Wem `X-Forwarded-For`/`-Proto` geglaubt wird (api/proxy_headers.py), steht vor der ersten Anfrage fest.
    await _load_trusted_proxies(settings)

    # Idempotent – sicher bei jedem Start (eingebaute Rollen müssen
    # existieren, bevor irgendjemand eine davon zugewiesen bekommen kann).
    async with session_scope() as session:
        await ensure_builtin_roles(session)

    # Noch kein Konto? Dann den Einrichtungscode ins Protokoll schreiben (bei JEDEM Start,
    # bis die Einrichtung fertig ist). Mit vorhandenem Owner passiert hier nichts.
    async with session_scope() as session:
        await prepare_setup_code(session, settings)

    # Die Grenzen für falsche Zwei-Faktor-Codes gelten über einen Neustart hinweg (vor der ersten Anfrage).
    await _restore_code_limits()

    await _end_old_web_logins()

    # Ergebnis einer Wiederherstellung (von `nodvard_deck.boot` vor dem Start geschrieben) ins Audit-Protokoll
    # der jetzt gültigen Datenbank eintragen und Aufgegebenes in restore/ wegräumen.
    await record_restore_result(settings)

    # Ergebnisse des Update-Helfers (ein Update oder ein Rückweg hat gerade diesen Start ausgelöst) ins Audit-Protokoll
    # und als Meldung, genau einmal je Anforderung. Ist der Helfer noch beschäftigt (er wartet z. B. auf das erste
    # "gesund" dieses Starts), schaut ein kleiner Nachlauf alle 30 s nach, höchstens 30 Minuten.
    await update_helper.record_results(settings)
    await _record_pelican_result(settings)
    helper_follow_up = update_helper.start_follow_up(settings)

    # Der Demo-Modus ergänzt beim Start auch ältere Beispieldaten.
    if settings.demo_mode:
        try:
            async with session_scope() as session:
                await seed_demo_data(session, upgrade_existing=True)
        except DemoBlockedError:
            _demo_logger.info("demo_mode_skipped reason=hosts_exist")

    # Aktionen, die ein Neustart mitten in der Ausführung abgebrochen hat,
    # als fehlgeschlagen markieren – VOR dem Laden der Extensions, damit keine gerade
    # neu gestartete Ausführung (z. B. aus einem Extension-Hintergrund-Task) mit
    # erwischt wird.
    async with session_scope() as session:
        await fail_interrupted_actions_on_boot(session)

    bus = get_event_bus()
    bus.subscribe("*", _log_event)
    await bus.publish(Event(name="system.started"))

    # Extensions entdecken (Verzeichnis und Entry-Points), Registry-Zeilen für neue Funde anlegen, dann alles laden,
    # was von einem früheren Lauf noch `state=enabled` ist: „aktiviert“ ist eine dauerhafte Admin-Entscheidung, die
    # ein Neustart nicht vergessen darf. Fehler werden pro Extension isoliert (`services/extensions.py`), ein
    # Boot-Fehler einer Extension verhindert den restlichen Start nie.
    async with session_scope() as session:
        await discover_and_sync(session, settings)
        removal_notices = await load_enabled_from_registry(app, session, settings)

    # `interrupted` muss vor jeder neuen Ausführung laufen, sonst markiert ein sofort danach gestarteter echter Lauf
    # sich selbst um (docs/03 §7). Kern-Jobs haben kein `setup()`, das sie erneut anmeldet (anders als Extension-Jobs,
    # siehe `core/scheduler.py`), darum werden sie explizit registriert, dann erst gestartet.
    async with session_scope() as session:
        await mark_interrupted_on_boot(session)
    await register_core_jobs(settings.data_dir / "runs")
    get_scheduler_service().start()
    get_metrics_collector().start()

    retry_mark = None if await _mark_started_ok(settings) else asyncio.create_task(_keep_marking_started_ok(settings))

    telemetry_task = asyncio.create_task(telemetry_service.run_daily())
    removal_task = None
    if removal_notices:
        if boot_lock_occupied:
            removal_task = asyncio.create_task(_dispatch_after_boot_lock(app, settings, removal_notices))
        else:
            removal_task = asyncio.create_task(dispatch_removal_notices(removal_notices))
    try:
        yield
    finally:
        if removal_task is not None:
            removal_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await removal_task

    await telemetry_service.stop(telemetry_task)
    await update_helper.stop_follow_up(helper_follow_up)
    if retry_mark is not None:
        retry_mark.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await retry_mark
    await get_metrics_collector().stop()
    await get_scheduler_service().shutdown()
    # Aktionen laufen als Hintergrund-Tasks. Vor dem Schließen der
    # Datenbank abbrechen, damit sie sich noch als abgebrochen vermerken können.
    await shutdown_running_actions()
    engine = get_engine()
    await engine.dispose()
    exit_if_requested(app)  # Neustart auf Wunsch (POST /system/restart): Ende mit Rückgabewert 75


def create_app() -> FastAPI:
    install_access_log_filters()  # Download-Tickets nicht ins Zugriffsprotokoll von uvicorn
    settings = get_settings()
    # API-Doku (Swagger-Oberfläche, ReDoc, `/openapi.json`): FastAPI liefert sie sonst ohne
    # Anmeldung aus und verrät damit jeden Endpunkt samt Feldern. Nur im Entwicklungsmodus
    # (`Settings.api_docs_public`) bleiben die drei Routen; sonst gibt es sie nicht (404).
    # `app.openapi()` läuft unabhängig davon (Vertragstests, `GET /api/v1/system/openapi.json`
    # für angemeldete Admins) – `openapi_url=None` schaltet nur die Route ab.
    docs_public = settings.api_docs_public
    app = FastAPI(
        title=of(settings).product_name,
        # Fester Produktname im API-Dokument (technische Angabe, kein White-Label);
        # das Branding für Menschen kommt aus GET /api/v1/branding.
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs_public else None,
        redoc_url="/redoc" if docs_public else None,
        openapi_url="/openapi.json" if docs_public else None,
    )
    app.include_router(api_v1_router)
    describe_required_headers(app)
    app.add_middleware(ApiMethodsMiddleware, router=app.router)
    if not of(settings).choose_modules:
        original_openapi = app.openapi

        def edition_openapi() -> dict:
            schema = original_openapi()
            paths = {
                path: {method: spec for method, spec in methods.items() if dock_route_allowed(path, method.upper())}
                for path, methods in schema["paths"].items()
            }
            return {**schema, "paths": {path: methods for path, methods in paths.items() if methods}}

        app.openapi = edition_openapi
    install_validation_error_handler(app)
    install_coded_error_handler(app)
    app.add_middleware(ErrorMiddleware)
    app.add_middleware(BodyLimitMiddleware, max_body_bytes=settings.max_body_bytes)
    # Nach der Größen-Grenze eingehängt, also weiter außen: Auch ihre 413 bekommt die Sicherheits-Kopfzeilen.
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.hsts)
    # Echte Client-Adresse und echtes Schema hinter einem vertrauenswürdigen Proxy (api/proxy_headers.py). Zuletzt
    # hinzugefügt = ganz außen: alles danach (auch die Routen) sieht schon die echte Adresse.
    app.add_middleware(ProxyHeadersMiddleware)

    # Schlägt eine Extension eine Aktion vor, für die ihr selbst eine Berechtigung fehlt, soll beim Nutzer nicht nur
    # „HTTP 500“ ankommen: Es bleibt ein Serverfehler (nicht die Schuld des Nutzers), aber mit lesbarem Grund.
    @app.exception_handler(ExtensionPermissionDenied)
    async def _extension_permission_denied(_request: Request, exc: ExtensionPermissionDenied) -> JSONResponse:
        if isinstance(exc, CallerPermissionDenied):
            return JSONResponse(status_code=403, content={"detail": str(exc)})
        if isinstance(exc, OutboundLocalDenied):
            # Eine gesperrte Zieladresse kommt aus der Eingabe des Nutzers; das Protokoll hat sie schon (gedrosselt).
            return JSONResponse(status_code=500, content={"detail": str(exc)})
        logging.getLogger("nodvard_deck.ext").warning("Extension-Berechtigung fehlt: %s", exc)
        return JSONResponse(status_code=500, content={"detail": f"Einer Erweiterung fehlt eine Berechtigung: {exc}"})

    # Eine Erweiterung wollte ein Geheimnis ersetzen oder löschen, das nicht ihr gehört (ext/context.py,
    # `SecretsHandle`): kein Programmfehler und keine fehlende Berechtigung, sondern ein Zustand im Tresor, den der
    # Nutzer auflösen kann. Das Geheimnis bleibt unverändert.
    @app.exception_handler(SecretNotOwned)
    async def _secret_not_owned(_request: Request, exc: SecretNotOwned) -> JSONResponse:
        logging.getLogger("nodvard_deck.ext").warning(
            "Erweiterung %s: fremdes Geheimnis nicht angefasst (%s)", exc.ext_id, exc.label,
        )
        detail = str(exc) if exc.login_secret else (
            f"{exc} Es bleibt unverändert. Wurde es von Hand angelegt, lösch es selbst unter Einstellungen → Tresor, mit "
            "deinem Passwort und, wenn Zwei-Faktor an ist, dem Code aus der App (API: DELETE /api/v1/secrets/{id} mit "
            "current_password) – oder nimm einen anderen Namen."
        )
        return JSONResponse(status_code=409, content={"detail": detail})

    # Passwort-Prüfungen rechnen in wenigen Threads (`security.run_hashing`); stauen sich dahinter
    # zu viele, kommt ein ehrliches "gleich nochmal" statt einer Warteschlange ohne Ende.
    @app.exception_handler(HashingBusy)
    async def _hashing_busy(_request: Request, _exc: HashingBusy) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "5"},
            content={"detail": "Gerade sind viele Anmeldungen gleichzeitig im Gange. Bitte versuche es in ein paar Sekunden noch einmal."},
        )

    # Eine volle Platte des Hosts (z. B. durch einen abgebrochenen VZDump-Lauf) ließ jeden Schreibzugriff mit SQLites
    # „database or disk is full“ enden und beim Nutzer nur „HTTP 500“ ankommen: 507 Insufficient Storage mit Klartext;
    # jeder andere OperationalError bleibt ein normaler 500 (re-raise).
    @app.exception_handler(SqlOperationalError)
    async def _sql_operational_error(_request: Request, exc: SqlOperationalError) -> JSONResponse:
        if "disk is full" not in str(exc.orig if exc.orig is not None else exc):
            raise exc
        logging.getLogger("nodvard_deck.db").error("Speicher voll, Schreibzugriff gescheitert: %s", exc.orig)
        return JSONResponse(
            status_code=507,
            content={
                "detail": "Der Speicherplatz auf dem Server ist voll -- Änderungen können nicht "
                "gespeichert werden. Bitte Platz freigeben (z. B. alte Backups löschen)."
            },
        )

    # Ein Server, der nicht antwortet, ist kein Programmfehler. Fängt eine Anfrage das nirgends selbst ab (z. B. eine
    # Erweiterung, die per SSH misst), gäbe es sonst einen 500 mit Traceback im Protokoll, und `deploy_pi.sh` wertet
    # „Traceback“ in den letzten Minuten als gescheiterten Start: Stattdessen 502 mit verständlichem Grund und einer
    # Zeile im Protokoll.
    @app.exception_handler(SshError)
    @app.exception_handler(asyncssh.Error)
    @app.exception_handler(HostUnreachable)
    async def _server_unreachable(request: Request, exc: Exception) -> JSONResponse:
        reason = describe_connection_error(exc)
        logging.getLogger("nodvard_deck.ssh").info("server_unreachable path=%s reason=%s", request.url.path, reason)
        return JSONResponse(status_code=502, content={"detail": reason})

    # Merkposition für Extension-Routen: Sie müssen vor dem StaticFiles-Catch-all unten stehen, sonst würde „/“ ihn
    # zuerst treffen und jede /api/v1/ext/<id>/...-Anfrage verschlucken, bevor der Router sie je sieht.
    # `ext.runtime.mount_router()` fügt neue Routen immer an dieser Stelle ein, nie ans Ende von app.router.routes.
    app.state.ext_mount_index = len(app.router.routes)

    frontend_dist = settings.frontend_dist
    if frontend_dist.is_dir():
        # Produktionsauslieferung: ein Port, ein Dienst. Im Entwicklungsbetrieb läuft das Frontend über `npm run dev`
        # mit Proxy auf :8080, dann existiert `frontend/dist` noch nicht und das wird übersprungen.
        app.mount("/", _SpaStaticFiles(directory=frontend_dist, html=True, csp_legacy=settings.csp_legacy), name="frontend")

    return app


app = create_app()
