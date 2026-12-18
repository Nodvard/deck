"""Dateimanager (docs/04-API.md §3 „Dateien“, docs/02-EXTENSION-API.md §4/§7)."""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from fastapi.responses import StreamingResponse
from nodvard_sdk import FileEntry, FilePlace, FileSourceCaps, SourceInfo, max_body_bytes
from nodvard_sdk.capabilities import FilePlaceProvider, FileSource, FileSourceProvider
from nodvard_sdk.errors import FileSearchIncomplete, error_message
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from ...branding import UNTRUSTED_FILE_HEADERS
from ...config import get_settings
from ...core import gate
from ...core.action_output import OUTPUT_PERMISSION
from ...core.error_text import describe_connection_error, is_expected_connection_error
from ...core.ws_hub import get_ws_hub
from ...db.session import release_connection
from ...ext.runtime import get_extension_runtime
from ...models import Host, User
from ...services import audit as audit_service
from ...services import jobs as jobs_service
from ...services.auth import user_has_permission
from ..body_limit import NO_LIMIT, format_bytes, too_large_message
from ..deps import CurrentUser, SessionDep, require_permission
from ..models import RequestModel
from ..responses import error_responses, file_responses

logger = logging.getLogger("nodvard_deck.files")

router = APIRouter(tags=["files"])

# Der Kern kennt keine konkrete Quelle (kein SSH, kein WebDAV), nur `FileSourceProvider`/`FileSource`; `file_sources()`
# wird bei JEDER Anfrage frisch aufgerufen, weil Hosts jederzeit dazukommen oder wegfallen.
#
# `files.read`/`files.write` erlauben nur den Dateimanager. Jede Quelle verlangt zusätzlich ihr `required_permission`
# (SSH: `hosts.execute`, Nextcloud: `files.nextcloud`), das `_resolve_source()` gegen den NUTZER prüft; `/files/sources`
# und `/files/search` blenden sie sonst aus. Ohne Angabe nur Owner und admin, offene Quellen nennen `files.read`.
# Protokolliert werden für jede Quelle Herunterladen, Suchen (ohne Begriff), Schreibaktionen und Kopieren zwischen
# Quellen, nur Quelle und Pfad, nie Inhalte; verweigerte Zugriffe als `files.access`.

# So lange darf jeder Anbieter für `GET /files/places` höchstens brauchen; ein hängender kostet nur seine eigenen Orte.
PLACES_TIMEOUT_S = 6.0
# Mehr Orte zeigt die Seite nicht (zuerst die der zuerst angemeldeten Anbieter).
MAX_PLACES = 30
_MAX_PLACE_PATH = 1024

# Fortschritt höchstens einmal pro Megabyte statt bei jedem Chunk, sonst flutet er bei kleinen Chunks den Kanal.
_PROGRESS_EVERY_BYTES = 1_048_576
_PAGE_SIZE = 500
_PAGE_TTL_S = 300
_MAX_PAGE_SNAPSHOTS = 8
_MAX_USER_PAGE_SNAPSHOTS = 3
_MAX_LIST_ENTRIES = 200_000
_MAX_USER_PAGE_ENTRIES = _MAX_LIST_ENTRIES
_MAX_CACHED_PAGE_ENTRIES = 2 * _MAX_USER_PAGE_ENTRIES
_MAX_SEARCH_HITS = 100_000
_MAX_LEGACY_HITS_PER_SOURCE = 200
_SEARCH_TIMEOUT_S = 90
_SOURCE_SEARCH_TIMEOUT_S = 45
_SEARCH_WORKERS = 4
_search_slots = asyncio.Semaphore(2)
_CURSOR_STRIDE = 1_000_000


class FileSourceOut(BaseModel):
    source_id: str
    label: str
    icon: str
    caps: FileSourceCaps
    # Server hinter der Quelle (SSH-Quellen), damit die Seite Status und Betriebssystem zeigen kann; sonst None.
    host_id: str | None = None
    # Pfade der Quelle sind die des Servers; nur dann führen wichtige Orte und Server-Links in diese Quelle.
    host_paths: bool = False


class FilePlaceOut(BaseModel):
    label: str
    path: str
    icon: str = "folder"
    hint: str | None = None


class MkdirIn(RequestModel):
    path: str


class RenameIn(RequestModel):
    src: str
    dst: str


class RemoveIn(RequestModel):
    path: str
    recursive: bool = False


class TransferEndpoint(RequestModel):
    source: str
    path: str


class TransferIn(RequestModel):
    model_config = {"populate_by_name": True}

    from_: TransferEndpoint = Field(alias="from")
    to: TransferEndpoint


class TransferOut(BaseModel):
    run_id: str


class SearchHit(BaseModel):
    source_id: str
    entry: FileEntry


class SearchPage(BaseModel):
    items: list[SearchHit]
    next_cursor: str | None = None
    failed_sources: list[str] = []
    total: int = 0


@dataclass(frozen=True)
class _PageSnapshot[T]:
    scope: tuple[object, ...]
    items: list[T]
    expires: float
    failed: list[str]
    page_size: int


class _PageCache[T]:
    def __init__(self, *, keep_completed: bool = False) -> None:
        self.snapshots: dict[int, _PageSnapshot[T]] = {}
        self.keep_completed = keep_completed

    def _expire(self, now: float) -> None:
        for key in [key for key, snapshot in self.snapshots.items() if snapshot.expires <= now]:
            del self.snapshots[key]

    def start(
        self, scope: tuple[object, ...], items: list[T], failed: list[str], *, page_size: int | None = None,
    ) -> tuple[list[T], str | None]:
        page_size = _PAGE_SIZE if page_size is None else page_size
        if len(items) <= page_size:
            return items, None
        now = time.monotonic()
        self._expire(now)
        own = {key: snapshot for key, snapshot in self.snapshots.items() if snapshot.scope[0] == scope[0]}
        other_count = len(self.snapshots) - len(own)
        other_entries = sum(len(snapshot.items) for key, snapshot in self.snapshots.items() if key not in own)
        own_entries = len(items)
        if (
            other_count >= _MAX_PAGE_SNAPSHOTS
            or own_entries > _MAX_USER_PAGE_ENTRIES
            or other_entries + own_entries > _MAX_CACHED_PAGE_ENTRIES
        ):
            raise HTTPException(429, "Es sind bereits zu viele Dateilisten geöffnet. Bitte versuche es gleich erneut.")
        own_entries += sum(len(snapshot.items) for snapshot in own.values())
        while (
            len(own) >= _MAX_USER_PAGE_SNAPSHOTS
            or other_count + len(own) >= _MAX_PAGE_SNAPSHOTS
            or own_entries > _MAX_USER_PAGE_ENTRIES
            or other_entries + own_entries > _MAX_CACHED_PAGE_ENTRIES
        ):
            key = next(iter(own))
            own_entries -= len(own.pop(key).items)
            del self.snapshots[key]
        key = secrets.randbits(96) + 1
        self.snapshots[key] = _PageSnapshot(scope, items, now + _PAGE_TTL_S, failed, page_size)
        asyncio.get_running_loop().call_later(_PAGE_TTL_S, self.snapshots.pop, key, None)
        return items[:page_size], str(key * _CURSOR_STRIDE + page_size)

    def resume(self, scope: tuple[object, ...], cursor: int) -> tuple[list[T], str | None, _PageSnapshot[T]]:
        now = time.monotonic()
        self._expire(now)
        key, start = divmod(cursor, _CURSOR_STRIDE)
        snapshot = self.snapshots.get(key)
        if (
            snapshot is None or snapshot.scope != scope
            or start < snapshot.page_size or start >= len(snapshot.items) or start % snapshot.page_size
        ):
            raise HTTPException(400, "Diese Fortsetzung ist abgelaufen oder ungültig. Bitte neu laden.")
        del self.snapshots[key]
        end = start + snapshot.page_size
        next_cursor = str(key * _CURSOR_STRIDE + end) if end < len(snapshot.items) else None
        if next_cursor is not None or self.keep_completed:
            self.snapshots[key] = snapshot
        return snapshot.items[start:end], next_cursor, snapshot


_directories = _PageCache[FileEntry]()
_searches = _PageCache[SearchHit](keep_completed=True)


async def _all_sources() -> list[FileSource]:
    runtime = get_extension_runtime()
    providers = runtime.capabilities.query(FileSourceProvider, allowed_ext_ids=None)
    sources: list[FileSource] = []
    for provider in providers:
        try:
            sources.extend(await provider.file_sources())
        except Exception as exc:  # noqa: BLE001 - eine kaputte Quelle darf die anderen nicht verstecken
            logger.warning("file_source_provider_failed reason=%s", error_message(exc))
    return sources


# Für eine Quelle ohne lesbare `required_permission`: `*` haben nur der Owner und die Rolle admin, im Zweifel also zu.
_LOCKED_PERMISSION = "*"


def _required_permission(source: FileSource) -> str:
    """Das Recht, das der Nutzer für die Quelle selbst braucht; fehlt die Angabe oder ist sie unlesbar, `*`."""
    # Kein Pflichtmitglied des `FileSource`-Protokolls: `@runtime_checkable` wiese sonst jede ältere Quelle ab.
    permission = getattr(source, "required_permission", None)
    return permission if isinstance(permission, str) and permission else _LOCKED_PERMISSION


def _may_use(user: User, source: FileSource) -> bool:
    return user_has_permission(user, _required_permission(source))


async def _audit(
    session: AsyncSession, actor_id: str, source: FileSource, action: str, *, outcome: str = "success",
    detail: dict[str, Any] | None = None,
) -> None:
    """Protokolliert einen Zugriff auf eine Quelle, nur Quelle und Pfad, nie Dateiinhalte."""
    await audit_service.log(
        session, actor_type="user", actor_id=actor_id, action=action, outcome=outcome,
        target_type="file_source", target_id=source.source_id, detail=detail,
    )


async def _audited(
    session: AsyncSession, user: User, source: FileSource, action: str, detail: dict[str, Any], coro: Any
) -> Any:
    """Führt eine schreibende Dateiaktion aus und protokolliert sie auch bei Misserfolg (ein abgebrochener Upload hat
    die Zieldatei schon geleert). Der Commit vor dem Weiterwerfen verhindert, dass `session_scope()` die Zeile
    zurückrollt."""
    try:
        result = await _call(coro)
    except HTTPException as exc:
        await _audit(session, user.id, source, action, outcome="failure", detail={**detail, "status": exc.status_code})
        await session.commit()
        raise
    await _audit(session, user.id, source, action, detail=detail)
    return result


async def _resolve_source(source_id: str, user: User, session: AsyncSession) -> FileSource:
    """Löst die Quelle auf und prüft ihre `required_permission` gegen den Nutzer; jeder Endpunkt geht hier durch."""
    for source in await _all_sources():
        if source.source_id != source_id:
            continue
        if not _may_use(user, source):
            await _audit(session, user.id, source, "files.access", outcome="denied", detail={"reason": "permission"})
            await session.commit()
            permission = _required_permission(source)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Diese Quelle dürfen nur Admins benutzen." if permission == _LOCKED_PERMISSION
                else f"Für diese Quelle brauchst du die Berechtigung '{permission}'.",
            )
        return _authorized_source(source)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unbekannte Quelle '{source_id}'.")


class _AuthorizedFileSource:
    """Begrenzt die SSH-Freigabe auf den jeweiligen Aufruf einer geprüften Dateiquelle."""

    def __init__(self, source: FileSource, host_id: str) -> None:
        self._source = source
        self._host_id = host_id

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._source, name)
        if inspect.isasyncgenfunction(value) or name in {"search", "search_page"}:
            @functools.wraps(value)
            async def stream(*args, **kwargs):
                with gate.authorized_ssh(self._host_id, operations=frozenset({"sftp"})):
                    iterator = aiter(value(*args, **kwargs))
                try:
                    while True:
                        with gate.authorized_ssh(self._host_id, operations=frozenset({"sftp"})):
                            try:
                                item = await anext(iterator)
                            except StopAsyncIteration:
                                return
                        yield item
                finally:
                    close = getattr(iterator, "aclose", None)
                    if close is not None:
                        with gate.authorized_ssh(self._host_id, operations=frozenset({"sftp"})):
                            await close()
            return stream
        if inspect.iscoroutinefunction(value):
            @functools.wraps(value)
            async def call(*args, **kwargs):
                with gate.authorized_ssh(self._host_id, operations=frozenset({"sftp"})):
                    return await value(*args, **kwargs)
            return call
        return value


def _authorized_source(source: FileSource) -> FileSource:
    host_id = _source_host_id(source)
    if host_id is None or _required_permission(source) != "hosts.execute":
        return source
    return _AuthorizedFileSource(source, host_id)


async def _call(coro: Any, *, not_found: str | None = None) -> Any:
    """Übersetzt einen Fehler EINER Quelle (SFTP/WebDAV/...) in eine saubere HTTP-Antwort; eine `FileSource` muss ihre
    Fehler nicht selbst normalisieren, das tut dieser generische Aufrufer für alle."""
    try:
        return await coro
    except HTTPException:
        raise
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found or "Datei nicht gefunden.") from None
    except Exception as exc:  # noqa: BLE001 - siehe Docstring: jede Quelle normalisiert hier einheitlich
        # `str(exc)` ist bei Zeitüberschreitungen leer. Ein Fehler der Quelle (Server aus, falsche Zugangsdaten, Ordner
        # fehlt) ist kein Programmfehler: eine Zeile, nie ein Traceback (`deploy_pi.sh` wertet "Traceback" im Protokoll
        # als gescheiterten Start). Die Person bekommt den Grund als 502 zurück.
        reason = describe_connection_error(exc)
        expected = is_expected_connection_error(exc)
        logger.log(
            logging.INFO if expected else logging.WARNING,
            "file_source_failed type=%s reason=%s",
            type(exc).__name__,
            reason,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Zugriff auf die Quelle fehlgeschlagen: {reason}"
        ) from exc


# Marke für "die Quelle hat nichts geliefert" (leere Datei), unterscheidbar von einem leeren Teil.
_STREAM_END = object()


class _RangeIncomplete(EOFError):
    """Die Quelle lieferte weniger als den verlangten Bereich. Fester Satz aus dem Kern, kein Text der Quelle; `readable`
    lässt ihn lesbar in der Antwort stehen (`describe_connection_error`)."""

    readable = True

    def __init__(self) -> None:
        super().__init__("Die Quelle hat den Dateibereich nicht vollständig geliefert.")


async def _close_stream(stream: Any) -> None:
    """Schließt den Strom einer Quelle (`aclose()` eines Async-Generators gibt Dateien und Verbindungen frei).
    Mehrfaches Schließen ist harmlos; ein Fehler dabei stört eine fertige oder abgebrochene Antwort nicht."""
    aclose = getattr(stream, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:  # die Antwort ist schon gelaufen, mehr als ein Vermerk ist nicht nötig
        logger.debug("file_source_close_failed", exc_info=True)


async def _start_stream(source: FileSource, path: PurePosixPath, offset: int, length: int | None = None) -> tuple[Any, Any]:
    """Öffnet `open_read()` und holt den ersten Teil. Gibt (Strom, erster Teil) zurück, der erste Teil ist `_STREAM_END`
    bei einer leeren Datei. Scheitert das, ist der Strom geschlossen und der Fehler geht weiter (der Aufrufer übersetzt
    ihn mit `_call()`)."""
    stream = aiter(source.open_read(path, offset=offset))
    try:
        first = await anext(stream, _STREAM_END)
        if first is _STREAM_END and length:
            raise _RangeIncomplete()
        return stream, first
    except BaseException:
        await _close_stream(stream)
        raise


async def _primed_stream(stream: Any, first: Any, remaining: int | None = None) -> Any:
    """Der schon geholte erste Teil, danach der Rest des Stroms; der Strom wird am Ende immer geschlossen."""
    try:
        chunk = first
        while chunk is not _STREAM_END:
            if remaining is not None:
                chunk = chunk[:remaining]
                remaining -= len(chunk)
            yield chunk
            if remaining == 0:
                return
            chunk = await anext(stream, _STREAM_END)
        if remaining:
            raise _RangeIncomplete()
    finally:
        await _close_stream(stream)


@router.get(
    "/files/sources",
    dependencies=[Depends(require_permission("files.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def list_sources(user: CurrentUser) -> list[FileSourceOut]:
    sources = [s for s in await _all_sources() if _may_use(user, s)]
    return [
        FileSourceOut(
            source_id=s.source_id, label=s.label, icon=s.icon, caps=s.caps, host_id=_source_host_id(s), host_paths=_host_paths(s)
        )
        for s in sources
    ]


@router.get(
    "/files/places",
    dependencies=[Depends(require_permission("files.read")), Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def list_places(host_id: str, user: CurrentUser, session: SessionDep) -> list[FilePlaceOut]:
    """Wichtige Orte eines Servers (Abkürzungen im Dateimanager): gesammelt bei allen `FilePlaceProvider`, gleichzeitig,
    mit Zeitgrenze je Anbieter (ein Anbieter, der scheitert oder zu lange braucht, kostet nur seine Orte). Entdoppelt
    nach Pfad, nur absolute Pfade, höchstens `MAX_PLACES`; leer ohne Recht auf eine Dateiquelle dieses Servers."""
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    # Jede Server-Seite fragt die Orte ab, ein Anbieter darf dafür bis zu `PLACES_TIMEOUT_S` brauchen.
    await release_connection(session)
    # Ohne Dateiquelle des Servers führten die Abkürzungen ins Leere und verrieten Ordner, die der Nutzer nicht sehen
    # darf.
    if not any(_source_host_id(s) == host.id and _host_paths(s) and _may_use(user, s) for s in await _all_sources()):
        return []
    providers = get_extension_runtime().capabilities.query_named(FilePlaceProvider)
    batches = await asyncio.gather(*(_places_of(provider, host.id, ext_id=ext_id) for ext_id, provider in providers))
    places: list[FilePlaceOut] = []
    seen: set[str] = set()
    for batch in batches:
        for raw in batch:
            place = _clean_place(raw)
            if place is None or place.path in seen:
                continue
            seen.add(place.path)
            places.append(place)
    return places[:MAX_PLACES]


async def _places_of(provider: FilePlaceProvider, host_id: str, *, ext_id: str) -> list[Any]:
    try:
        with gate.authorized_ssh(host_id, operations=frozenset({"command"}), ext_id=ext_id):
            found = await asyncio.wait_for(provider.places_for_host(host_id), timeout=PLACES_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - ein Anbieter darf die anderen nicht verstecken
        # Ohne Traceback: das Protokoll gilt beim Ausliefern als Fehlerzeichen, und jede Server-Seite fragt neu.
        logger.warning("file_places_provider_failed provider=%r host=%s reason=%s", provider, host_id, str(exc) or type(exc).__name__)
        return []
    return list(found) if isinstance(found, list | tuple) else []


def _clean_place(raw: Any) -> FilePlaceOut | None:
    """Nimmt einen Ort eines Anbieters in die Antwort auf, oder `None`: kein brauchbarer Ort, Pfad nicht absolut (oder
    mit `..`/NUL), Beschriftung leer. Der Pfad wird geglättet (`//`, `/./`, Schrägstrich am Ende)."""
    try:
        place = FilePlace.model_validate(raw)
    except ValueError:
        return None
    label = place.label.strip()
    if not label or not place.path.startswith("/") or "\x00" in place.path or len(place.path) > _MAX_PLACE_PATH:
        return None
    parts = [part for part in place.path.split("/") if part and part != "."]
    if ".." in parts:
        return None
    hint = (place.hint or "").strip()
    return FilePlaceOut(
        label=label[:60], path="/" + "/".join(parts), icon=(place.icon or "").strip()[:40] or "folder", hint=hint[:160] or None
    )


def _source_host_id(source: object) -> str | None:
    """Optionales Attribut `host_id` einer Quelle (SDK, `FileSource`); nur ein nicht leerer String zählt."""
    value = getattr(source, "host_id", None)
    return value if isinstance(value, str) and value else None


def _host_paths(source: object) -> bool:
    """Ob die Pfade der Quelle die des Servers sind; ohne Angabe gilt das für jede Quelle mit `host_id`."""
    return _source_host_id(source) is not None and getattr(source, "host_paths", True) is not False


# API-Vertrag: FileSource.info() für externe Clients.
@router.get(
    "/files/{source_id}/info",
    dependencies=[Depends(require_permission("files.read"))],
    responses=error_responses(401, 403, 404, 502, 507),
)
async def source_info(source_id: str, user: CurrentUser, session: SessionDep) -> SourceInfo:
    """Quota, Health und Deep-Link der Quelle (`SourceInfo`, `FileSource.info()`); gleicher Fehlerpfad (`_call()`) wie
    jeder Quellen-Zugriff."""
    source = await _resolve_source(source_id, user, session)
    return await _call(source.info())


@router.get(
    "/files/{source_id}/list",
    dependencies=[Depends(require_permission("files.read"))],
    responses=error_responses(400, 401, 403, 404, 413, 429, 502, 507),
)
async def list_dir(
    source_id: str, user: CurrentUser, session: SessionDep, path: str = "/", cursor: str | None = None, paged: bool = False,
) -> Any:
    source = await _resolve_source(source_id, user, session)
    await release_connection(session)
    folder = PurePosixPath(path)
    page_size = _PAGE_SIZE if paged else getattr(source, "list_page_size", None)
    if page_size is None or (not paged and cursor is not None and not cursor.startswith("deck:")):
        page = await _call(source.list_dir(folder, cursor=cursor))
        return {"items": page.items, "next_cursor": page.next_cursor, "total": getattr(page, "total", None)}

    scope = (user.id, source_id, str(folder), paged)
    if cursor is not None and cursor.startswith("deck:"):
        try:
            token = int(cursor.removeprefix("deck:"))
        except ValueError:
            raise HTTPException(400, "Ungültige Fortsetzung für diesen Ordner.") from None
        items, following, snapshot = _directories.resume(scope, token)
        return {"items": items, "next_cursor": f"deck:{following}" if following else None, "total": len(snapshot.items)}

    if cursor is not None and not cursor.startswith("source:"):
        raise HTTPException(400, "Ungültige Fortsetzung für diesen Ordner.")
    full_list = getattr(source, "list_dir_snapshot", None)
    if cursor is None and full_list is not None:
        page = await _call(full_list(folder, limit=_MAX_LIST_ENTRIES))
        if page.next_cursor is not None:
            raise HTTPException(413, f"Dieser Ordner hat mehr als {_MAX_LIST_ENTRIES} Einträge.")
    else:
        page = await _call(source.list_dir(folder, cursor=cursor.removeprefix("source:") if cursor is not None else None))
    if cursor is not None or page.next_cursor is not None:
        following = f"source:{page.next_cursor}" if page.next_cursor is not None else None
        return {"items": page.items, "next_cursor": following, "total": getattr(page, "total", None)}
    if len(page.items) > _MAX_LIST_ENTRIES:
        raise HTTPException(413, f"Dieser Ordner hat mehr als {_MAX_LIST_ENTRIES} Einträge.")
    ordered = sorted(page.items, key=lambda entry: (not entry.is_dir, entry.name, entry.path))
    items, following = _directories.start(scope, ordered, [], page_size=page_size)
    return {"items": items, "next_cursor": f"deck:{following}" if following else None, "total": len(ordered)}


# API-Vertrag: FileSource.stat() für externe Clients.
@router.get(
    "/files/{source_id}/stat",
    dependencies=[Depends(require_permission("files.read"))],
    responses=error_responses(401, 403, 404, 502, 507),
)
async def stat_entry(source_id: str, path: str, user: CurrentUser, session: SessionDep) -> FileEntry:
    source = await _resolve_source(source_id, user, session)
    return await _call(source.stat(PurePosixPath(path)), not_found=f"'{path}' nicht gefunden.")


@router.get(
    "/files/{source_id}/download",
    dependencies=[Depends(require_permission("files.read"))],
    response_class=Response,
    responses={
        **error_responses(401, 403, 404, 416, 502, 507),
        **file_responses("*/*"),
        206: {"description": "Teilinhalt.", "content": file_responses("*/*")[200]["content"]},
    },
)
async def download_file(
    source_id: str, path: str, request: Request, user: CurrentUser, session: SessionDep
) -> StreamingResponse:
    source = await _resolve_source(source_id, user, session)
    p = PurePosixPath(path)
    entry = await _call(source.stat(p), not_found=f"'{path}' nicht gefunden.")

    offset = 0
    length = None
    response_status = status.HTTP_200_OK
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(p.name, safe='')}",
        **UNTRUSTED_FILE_HEADERS,
    }
    range_header = request.headers.get("range")
    if range_header and source.caps.range_read and entry.size is not None:
        match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", range_header)
        if match and any(match.groups()):
            start_text, end_text = match.groups()
            try:
                start = int(start_text) if start_text else None
                end = int(end_text) if end_text else None
            except ValueError:
                pass
            else:
                offset = start if start is not None else max(0, entry.size - end)
                last = min(end, entry.size - 1) if start is not None and end is not None else entry.size - 1
                if offset >= entry.size or last < offset:
                    raise HTTPException(
                        status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
                        detail="Dateibereich nicht verfügbar.",
                        headers={"Content-Range": f"bytes */{entry.size}"},
                    )
                length = last - offset + 1
                response_status = status.HTTP_206_PARTIAL_CONTENT
                headers["Content-Range"] = f"bytes {offset}-{last}/{entry.size}"

    # Den ersten Teil holen, bevor die Antwort gebaut wird: Starlette schickt den Kopf (200/206) sofort beim Start des
    # Stroms. Scheitert die Quelle gleich am Anfang (Nextcloud antwortet mit einer Weiterleitung oder 404, der Server
    # ist weg), wäre das sonst ein 200 mit leerem oder abgebrochenem Körper statt eines Fehlers.
    try:
        stream, first = await _call(_start_stream(source, p, offset, length), not_found=f"'{path}' nicht gefunden.")
    except HTTPException as exc:
        await _audit(
            session, user.id, source, "files.download", outcome="failure",
            detail={"path": path, "status": exc.status_code},
        )
        await session.commit()
        raise
    try:
        await _audit(session, user.id, source, "files.download", detail={"path": path})
    except BaseException:
        # Ohne Antwort schließt sonst niemand den schon geöffneten Strom.
        await _close_stream(stream)
        raise

    return StreamingResponse(
        _primed_stream(stream, first, length),
        status_code=response_status,
        media_type=entry.mime or "application/octet-stream",
        headers=headers,
        background=BackgroundTask(_close_stream, stream),
    )


async def _free_bytes(source: FileSource, path: PurePosixPath) -> int | None:
    """Freier Platz dort, wohin `path` geschrieben würde, falls die Quelle ihn meldet (`free_bytes`, optional)."""
    method = getattr(source, "free_bytes", None)
    if method is None:
        return None
    try:
        free = await method(path)
    except Exception:  # noqa: BLE001 - nicht prüfbar heißt: die Quelle meldet selbst, wenn der Platz nicht reicht
        logger.info("file_source_free_bytes_failed source_id=%s", source.source_id)
        return None
    return free if isinstance(free, int) and not isinstance(free, bool) and free >= 0 else None


def _upload_limit() -> int:
    """Grenze für `upload_file`: `files_max_upload_bytes`, 0 heißt keine (der Körper geht als Strom an die Quelle und
    liegt nie ganz im Speicher)."""
    return get_settings().files_max_upload_bytes or NO_LIMIT


@router.post(
    "/files/{source_id}/upload",
    dependencies=[Depends(require_permission("files.write"))],
    responses=error_responses(401, 403, 404, 409, 413, 502, 507),
)
@max_body_bytes(_upload_limit)
async def upload_file(source_id: str, path: str, request: Request, user: CurrentUser, session: SessionDep) -> FileEntry:
    source = await _resolve_source(source_id, user, session)
    if not source.caps.write:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Quelle unterstützt kein Schreiben.")
    content_length = request.headers.get("content-length")
    size = int(content_length) if content_length is not None and content_length.isdigit() else None
    # Die Grenze schon HIER prüfen: Die Middleware greift erst beim Lesen des ersten Körperteils, bis dahin kann die
    # Quelle schon etwas angelegt haben (SFTP: Temp-Datei; ohne Zwischendatei wird das Ziel auf 0 Byte gekürzt).
    # `Connection: close` wie bei der Middleware, sonst liest uvicorn den Rest (womöglich viele GB) für die nächste
    # Anfrage noch ein.
    limit = _upload_limit()
    if size is not None and size > limit:
        raise HTTPException(status_code=413, detail=too_large_message(limit), headers={"Connection": "close"})
    free = await _free_bytes(source, PurePosixPath(path))
    if size is not None and free is not None and size > free:
        raise HTTPException(
            status_code=507,
            detail=f"Auf dem Ziel ist nicht genug Platz frei ({format_bytes(free)} frei, die Datei hat {format_bytes(size)}).",
            headers={"Connection": "close"},
        )
    return await _audited(
        session, user, source, "files.upload", {"path": path},
        source.open_write(PurePosixPath(path), request.stream(), size=size),
    )


@router.post(
    "/files/{source_id}/mkdir",
    dependencies=[Depends(require_permission("files.write"))],
    responses=error_responses(401, 403, 404, 409, 502, 507),
)
async def mkdir(source_id: str, payload: MkdirIn, user: CurrentUser, session: SessionDep) -> FileEntry:
    source = await _resolve_source(source_id, user, session)
    if not source.caps.mkdir:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Quelle unterstützt kein Anlegen von Ordnern.")
    return await _audited(session, user, source, "files.mkdir", {"path": payload.path}, source.mkdir(PurePosixPath(payload.path)))


@router.post(
    "/files/{source_id}/rename",
    dependencies=[Depends(require_permission("files.write"))],
    responses=error_responses(401, 403, 404, 409, 502, 507),
)
async def rename(source_id: str, payload: RenameIn, user: CurrentUser, session: SessionDep) -> FileEntry:
    source = await _resolve_source(source_id, user, session)
    if not source.caps.rename:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Quelle unterstützt kein Umbenennen.")
    return await _audited(
        session, user, source, "files.rename", {"from": payload.src, "to": payload.dst},
        source.rename(PurePosixPath(payload.src), PurePosixPath(payload.dst)),
    )


@router.post(
    "/files/{source_id}/remove",
    dependencies=[Depends(require_permission("files.write"))],
    responses=error_responses(401, 403, 404, 409, 502, 507),
)
async def remove(source_id: str, payload: RemoveIn, user: CurrentUser, session: SessionDep) -> dict[str, bool]:
    source = await _resolve_source(source_id, user, session)
    if not source.caps.remove:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Quelle unterstützt kein Löschen.")
    await _audited(
        session, user, source, "files.remove", {"path": payload.path, "recursive": payload.recursive},
        source.remove(PurePosixPath(payload.path), recursive=payload.recursive),
    )
    return {"removed": True}


async def _search_targets(user: User, sources: str | None) -> list[FileSource]:
    wanted = set(sources.split(",")) if sources else None
    return [
        s for s in await _all_sources()
        if (wanted is None or s.source_id in wanted) and s.caps.search and _may_use(user, s)
    ]


async def _scan_search(
    user: User, session: AsyncSession, targets: list[FileSource], query: str, *, legacy: bool = False,
) -> tuple[list[SearchHit], list[str]]:
    for source in targets:
        await _audit(session, user.id, source, "files.search")
    await release_connection(session)
    if not targets:
        return [], []

    deadline = time.monotonic() + _SEARCH_TIMEOUT_S
    workers = min(_SEARCH_WORKERS, len(targets))
    rounds = (len(targets) + workers - 1) // workers
    per_source = min(_SOURCE_SEARCH_TIMEOUT_S, _SEARCH_TIMEOUT_S / rounds)
    pending = iter(enumerate(targets))
    batches: list[list[SearchHit]] = [[] for _ in targets]
    failed: set[int] = set()
    hit_count = 0

    async def scan() -> None:
        nonlocal hit_count
        for index, source in pending:
            remaining_time = min(per_source, deadline - time.monotonic())
            if remaining_time <= 0 or hit_count >= _MAX_SEARCH_HITS:
                failed.add(index)
                continue
            batch = batches[index]
            try:
                async with asyncio.timeout(remaining_time):
                    authorized = _authorized_source(source)
                    search_source = authorized.search if legacy else getattr(authorized, "search_page", authorized.search)
                    stream = search_source(query, root=PurePosixPath("/"))
                    try:
                        async for entry in stream:
                            if hit_count >= _MAX_SEARCH_HITS:
                                raise FileSearchIncomplete
                            batch.append(SearchHit(source_id=source.source_id, entry=entry))
                            hit_count += 1
                            if legacy and len(batch) == _MAX_LEGACY_HITS_PER_SOURCE:
                                break
                    finally:
                        close = getattr(stream, "aclose", None)
                        if close is not None:
                            await close()
            except FileSearchIncomplete:
                failed.add(index)
            except Exception as exc:  # noqa: BLE001 - andere Quellen bleiben durchsuchbar
                if is_expected_connection_error(exc):
                    logger.info("file_source_search_failed source_id=%s reason=%s", source.source_id, describe_connection_error(exc))
                else:
                    logger.warning("file_source_search_failed source_id=%s reason=%s", source.source_id, error_message(exc))
                failed.add(index)

    await asyncio.gather(*(scan() for _ in range(workers)))
    return [hit for batch in batches for hit in batch], [targets[index].source_id for index in sorted(failed)]


def _check_search_capacity() -> None:
    if _search_slots.locked():
        raise HTTPException(429, "Es laufen bereits mehrere Dateisuchen. Bitte versuche es gleich erneut.")


@router.get(
    "/files/search",
    dependencies=[Depends(require_permission("files.read"))],
    responses={
        200: {"headers": {"X-File-Search-Limited": {
            "description": "Steht auf 1, wenn die Suche Ordnerlisten oder Dateiinhalte überspringen musste.",
            "schema": {"type": "string"},
        }}},
        **error_responses(401, 403, 404, 429, 502, 507),
    },
)
async def search(response: Response, user: CurrentUser, session: SessionDep, q: str, sources: str | None = Query(None)) -> list[SearchHit]:
    _check_search_capacity()
    async with _search_slots:
        items, failed = await _scan_search(user, session, await _search_targets(user, sources), q, legacy=True)
    if failed:
        response.headers["X-File-Search-Incomplete"] = "true"
        response.headers["X-File-Search-Limited"] = "1"
    return items


@router.get(
    "/files/search/page",
    dependencies=[Depends(require_permission("files.read"))],
    responses=error_responses(400, 401, 403, 404, 429, 502, 507),
)
async def list_search(
    user: CurrentUser, session: SessionDep, q: str, sources: str | None = Query(None), cursor: int = Query(0, ge=0),
) -> SearchPage:
    async def targets_and_scope() -> tuple[list[FileSource], tuple[object, ...]]:
        targets = sorted(await _search_targets(user, sources), key=lambda source: source.source_id)
        scope = (user.id, q, tuple((source.source_id, _required_permission(source)) for source in targets))
        return targets, scope

    if cursor:
        _, scope = await targets_and_scope()
        items, following, snapshot = _searches.resume(scope, cursor)
        return SearchPage(items=items, next_cursor=following, failed_sources=snapshot.failed, total=len(snapshot.items))

    _check_search_capacity()
    async with _search_slots:
        targets, scope = await targets_and_scope()
        hits, failed = await _scan_search(user, session, targets, q)
    items, following = _searches.start(scope, hits, failed)
    return SearchPage(items=items, next_cursor=following, failed_sources=failed, total=len(hits))


_IDENTITY_STAT_KEYS = ("size", "mtime", "uid", "gid", "mode")


async def _identity(source: FileSource, path: PurePosixPath) -> dict[str, Any] | None:
    """Optionale `file_identity()` einer Quelle (kein Pflichtmitglied des Protokolls, wie `required_permission`). Ohne
    sie oder mit einem Fehler `None`: im Zweifel gilt eine Datei als eine andere."""
    method = getattr(source, "file_identity", None)
    if method is None:
        return None
    try:
        identity = await method(path)
    except Exception as exc:  # noqa: BLE001 - nicht prüfbar heißt nicht "gleich"
        logger.warning("file_identity_failed source_id=%s reason=%s", source.source_id, error_message(exc))
        return None
    return identity if isinstance(identity, dict) else None


async def _is_same_file(source_from: FileSource, path_from: PurePosixPath, source_to: FileSource, path_to: PurePosixPath) -> bool:
    """Meinen Quelle und Ziel dieselbe Datei? Gleiche Quelle: gleicher oder gleich aufgelöster Pfad (Link, `..`). Zwei
    Quellen: gleicher aufgelöster Pfad, nicht verschiedener Rechner (`machine`) und gleiche Größe, Zeit, Besitzer,
    Rechte. Im Zweifel nein."""
    # Ein falsches "gleich" verhindert eine erlaubte Kopie, ein falsches "verschieden" kostet nichts (das Ziel wird erst
    # fertig geschrieben, dann ersetzt). Nicht erkennbar: ein unter zwei Pfaden eingehängter Ordner; beim Verschieben
    # auf den zweiten Pfad löscht das Entfernen der Quelle die Datei (SFTP liefert keine Inode-Nummer).
    same_source = source_from.source_id == source_to.source_id
    if same_source and path_from == path_to:
        return True
    identity_from = await _identity(source_from, path_from)
    identity_to = await _identity(source_to, path_to)
    if not identity_from or not identity_to:
        return False
    resolved_from, resolved_to = identity_from.get("path"), identity_to.get("path")
    if not resolved_from or resolved_from != resolved_to:
        return False
    if same_source:
        return True
    # Kennen beide ihren Rechner und die Kennungen unterscheiden sich, sind es zwei Dateien (auch bei per rsync gleich
    # gehaltenen). Geklonte Rechner teilen oft dieselbe `/etc/machine-id`, die Kennung allein macht /etc/x auf dem Klon
    # nicht zur selben Datei.
    machine_from, machine_to = identity_from.get("machine"), identity_to.get("machine")
    if machine_from and machine_to and machine_from != machine_to:
        return False
    return all(
        identity_from.get(key) is not None and identity_from.get(key) == identity_to.get(key)
        for key in _IDENTITY_STAT_KEYS
    )


async def _audit_transfer_result(
    actor_id: str, sources: tuple[FileSource, ...], outcome: str, detail: dict[str, Any]
) -> None:
    """Abschlusseintrag des Kopierens in einer eigenen Sitzung (die des Requests ist beim Ende längst zu). Scheitert das
    Protokollieren, bleibt es bei einer Zeile im Log; der Lauf bekommt trotzdem sein Ergebnis."""
    from ...db.session import session_scope

    try:
        async with session_scope() as session:
            for gated in {s.source_id: s for s in sources}.values():
                await _audit(session, actor_id, gated, "files.transfer", outcome=outcome, detail=detail)
    except Exception:  # noqa: BLE001 - siehe Docstring
        logger.exception("file_transfer_audit_failed run_id=%s", detail.get("run_id"))


async def _run_transfer(
    run_id: str, source_from: FileSource, path_from: PurePosixPath, source_to: FileSource, path_to: PurePosixPath,
    *, actor_id: str, audit_detail: dict[str, Any], output_permissions: tuple[str, ...],
) -> None:
    """Streamt `open_read(A) -> open_write(B)` serverseitig, ohne dass die Datei über den Client läuft (docs/04 §3),
    IMMER in einem eigenen `session_scope()`: der Request, der den Task gestartet hat, ist längst zurückgekehrt."""
    from ...db.session import session_scope

    hub = get_ws_hub()
    bytes_done = 0
    last_published = 0

    async def _counted_stream():
        nonlocal bytes_done, last_published
        async for chunk in source_from.open_read(path_from):
            bytes_done += len(chunk)
            if bytes_done - last_published >= _PROGRESS_EVERY_BYTES:
                last_published = bytes_done
                await hub.publish(f"runs.{run_id}", {"status": "running", "bytes": bytes_done}, required_permission="files.read")
            yield chunk

    try:
        await source_to.open_write(path_to, _counted_stream(), size=None)
    except Exception as exc:  # noqa: BLE001 - Ergebnis MUSS immer geschrieben werden, siehe core.gate.execute_action()-Präzedenz
        reason = describe_connection_error(exc)
        if is_expected_connection_error(exc):  # Server aus: eine Zeile, kein Traceback
            logger.info("file_transfer_failed run_id=%s reason=%s", run_id, reason)
        else:
            logger.warning("file_transfer_failed run_id=%s reason=%s", run_id, reason)
        # Zuerst ins Protokoll: das Ziel kann schon abgeschnitten sein (`bytes` zeigt, wie weit es kam).
        await _audit_transfer_result(
            actor_id, (source_from, source_to), "failure", {**audit_detail, "bytes": bytes_done}
        )
        async with session_scope() as session:
            run = await jobs_service.get_run(session, run_id)
            if run is not None:
                await jobs_service.finish_run(session, run, status="failed", error=reason)
        await hub.publish(
            f"runs.{run_id}", {"status": "failed", "error": reason},
            required_permission="files.read",
            reduced_payload={"status": "failed", "error": None, "output_hidden": True},
            full_permission=output_permissions,
        )
        return

    await _audit_transfer_result(actor_id, (source_from, source_to), "success", {**audit_detail, "bytes": bytes_done})
    async with session_scope() as session:
        run = await jobs_service.get_run(session, run_id)
        if run is not None:
            await jobs_service.finish_run(session, run, status="succeeded", exit_code=0)
    await hub.publish(f"runs.{run_id}", {"status": "succeeded", "bytes": bytes_done}, required_permission="files.read")


@router.post(
    "/files/transfer",
    dependencies=[Depends(require_permission("files.write"))],
    responses=error_responses(401, 403, 404, 409, 507),
)
async def transfer(payload: TransferIn, session: SessionDep, user: CurrentUser) -> TransferOut:
    source_from = await _resolve_source(payload.from_.source, user, session)
    source_to = await _resolve_source(payload.to.source, user, session)
    if not source_to.caps.write:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Zielquelle unterstützt kein Schreiben.")
    path_from, path_to = PurePosixPath(payload.from_.path), PurePosixPath(payload.to.path)
    if await _is_same_file(source_from, path_from, source_to, path_to):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Quelle und Ziel sind dieselbe Datei.")
    output_permissions = tuple(dict.fromkeys((
        OUTPUT_PERMISSION, "files.read", _required_permission(source_from), _required_permission(source_to),
    )))
    run = await jobs_service.create_run(
        session, job_id=None, ext_id=None, trigger="manual",
        actor={"type": "user", "id": user.id, "label": user.username},
        output_permissions=list(output_permissions),
    )
    transfer_detail = {
        "run_id": run.id,
        "from_source": payload.from_.source, "from_path": payload.from_.path,
        "to_source": payload.to.source, "to_path": payload.to.path,
    }
    # Hier steht nur, dass das Kopieren BEGONNEN hat; ob es klappte, steht im Abschlusseintrag `files.transfer` (gleiche
    # `run_id`). Fehlt der, ist die Kopie unterbrochen worden.
    for gated in {s.source_id: s for s in (source_from, source_to)}.values():
        await _audit(session, user.id, gated, "files.transfer_start", detail=transfer_detail)
    # Lauf und Starteinträge müssen gespeichert sein, bevor der Hintergrundtask losläuft: Scheitert die Kopie sofort,
    # sucht er den Lauf in einer eigenen Sitzung und schreibt dort ins Protokoll.
    await session.commit()
    asyncio.ensure_future(
        _run_transfer(
            run.id, source_from, path_from, source_to, path_to, actor_id=user.id, audit_detail=transfer_detail,
            output_permissions=output_permissions,
        )
    )
    return TransferOut(run_id=run.id)
