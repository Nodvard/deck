"""Schlanker, nur lesender Client für die REST-API von Jellyfin (er kennt nur `GET`)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from .models import LatestItem, LibraryCounts, Playback
from .parse import (
    RawLatest,
    ServerInfo,
    has_box_set,
    merge_latest,
    parse_counts,
    parse_items_entries,
    parse_latest_entries,
    parse_media_folders,
    parse_sessions,
    parse_system_info,
    parse_user_ids,
)
from .transport import (
    DEFAULT_TIMEOUT_S,
    MAX_LIST_BYTES,
    MAX_SMALL_BYTES,
    TOTAL_TIMEOUT_S,
    AuthFailed,
    Forbidden,
    HttpLike,
    JellyfinError,
    Reply,
    ResponseBudget,
    ResponseTooLarge,
    Unreachable,
    get,
)

# Neueste Medien über alle Bibliotheken.
MAX_LATEST = 12
MAX_LIBRARIES = 30
_LATEST_FETCH_LIMIT = 50
_LATEST_MAX_PAGES = 10
_LIBRARY_CONCURRENCY = 6
_DISCOVERY_TIMEOUT_S = 3.0
_MEDIA_RESPONSE_BYTES = 256 * 1024
_MEDIA_TOTAL_BYTES = 4 * 1024 * 1024
MEDIA_TIMEOUT_S = 20.0
LATEST_ITEM_TYPES = "Movie,Episode,Audio,AudioBook,MusicVideo,Video"
# Für das Datum einer Gruppe zählt der neueste Titel darin.
_LATEST_PARAMS = (
    f"GroupItems=false&IncludeItemTypes={LATEST_ITEM_TYPES}"
    "&ExcludeLocationTypes=Virtual&Fields=DateCreated&EnableImages=false&EnableUserData=false"
)
LATEST_QUERY = (
    f"?SortBy=DateCreated&SortOrder=Descending&Recursive=true&IncludeItemTypes={LATEST_ITEM_TYPES}"
    "&ExcludeLocationTypes=Virtual&Fields=DateCreated&EnableImages=false&EnableUserData=false"
    "&EnableTotalRecordCount=false&CollapseBoxSetItems=false"
)

_INVALID = object()
_NOT_FOUND = object()


def _json(reply: Reply) -> Any:
    try:
        return json.loads(reply.body)
    except (ValueError, RecursionError):
        # Kaputtes, absichtlich tief verschachteltes JSON oder eine HTML-Seite.
        return _INVALID


class JellyfinClient:
    def __init__(
        self,
        http: HttpLike,
        *,
        name: str,
        base_url: str,
        api_key: str,
        insecure_tls: bool = False,
        pin: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        total_timeout_s: float = TOTAL_TIMEOUT_S,
    ) -> None:
        self._http = http
        self._name = name
        self._base = base_url.rstrip("/")
        self._api_key = api_key
        self._insecure_tls = insecure_tls
        self._pin = pin
        self._timeout_s = timeout_s
        self._total_timeout_s = total_timeout_s

    @property
    def service(self) -> str:
        return f"Jellyfin „{self._name}“"

    async def _get(self, path: str, *, max_bytes: int, budget: ResponseBudget | None = None) -> Reply:
        # Der Schlüssel steht nur im Header, nie in einer Adresse, Meldung oder einem Log. Mehr als `Token`
        # braucht Jellyfin bei einem API-Schlüssel nicht (Client, Gerät und Version setzt es selbst ein).
        return await get(
            self._http, f"{self._base}{path}", service=self.service, insecure_tls=self._insecure_tls, pin=self._pin,
            headers={"Authorization": f'MediaBrowser Token="{self._api_key}"', "Accept": "application/json"},
            timeout_s=self._timeout_s, total_timeout_s=self._total_timeout_s, max_bytes=max_bytes, budget=budget,
        )

    def _status_problem(self, status: int) -> JellyfinError:
        """Fester Satz zu einem Statuscode, der kein Erfolg ist."""
        service = self.service
        if status in (401, 403):
            head = (
                "Der API-Schlüssel wurde abgelehnt (HTTP 401)."
                if status == 401
                else "Der API-Schlüssel wurde abgelehnt, oder er darf das nicht (HTTP 403)."
            )
            error_type = AuthFailed if status == 401 else Forbidden
            return error_type(
                f"{service}: {head} Prüfe in Jellyfin unter Dashboard → API-Schlüssel, ob der Schlüssel noch "
                "vorhanden ist, und trage bei Bedarf einen neuen in den Einstellungen ein. Danach „Verbindung "
                "testen“ drücken, sonst fragt Nodvard Deck erst in fünf Minuten wieder."
            )
        if status == 404:
            return JellyfinError(
                f"{service}: Unter dieser Adresse läuft kein Jellyfin, oder der Pfad stimmt nicht. "
                "Prüfe die Adresse; läuft Jellyfin hinter einem Unterpfad, gehört er mit in die Adresse."
            )
        if status == 429:
            return JellyfinError(f"{service} bremst Anfragen gerade (HTTP 429). Versuche es in einigen Minuten noch einmal.")
        if status in (502, 503, 504):
            return JellyfinError(
                f"{service} ist gerade nicht bereit (HTTP {status}). Das ist beim Start oder Neustart von Jellyfin "
                "normal; sonst kann ein Proxy davor Jellyfin nicht erreichen. Versuche es gleich noch einmal."
            )
        if status >= 500:
            return JellyfinError(f"{service} meldet einen Fehler (HTTP {status}). Schau in das Protokoll von Jellyfin.")
        return JellyfinError(f"{service} hat die Anfrage abgelehnt (HTTP {status}).")

    def _bad_format(self, what: str) -> JellyfinError:
        return JellyfinError(
            f"Die Antwort von {self.service} auf {what} hat nicht das erwartete Format. "
            "Führt die Adresse wirklich zu Jellyfin?"
        )

    async def _json_ok(self, path: str, *, max_bytes: int) -> Any:
        reply = await self._get(path, max_bytes=max_bytes)
        return self._checked_json(path, reply)

    def _checked_json(self, path: str, reply: Reply) -> Any:
        if reply.status_code != 200:
            raise self._status_problem(reply.status_code)
        body = _json(reply)
        if body is _INVALID:
            raise self._bad_format(path.partition("?")[0])
        return body

    async def system_info(self) -> ServerInfo:
        """`GET /System/Info`: Name und Version; wirft, wenn Jellyfin nicht antwortet oder den Schlüssel ablehnt."""
        parsed = parse_system_info(await self._json_ok("/System/Info", max_bytes=MAX_SMALL_BYTES))
        if parsed is None:
            raise self._bad_format("/System/Info")
        return parsed

    async def sessions(self) -> list[Playback]:
        """`GET /Sessions`: die laufenden Wiedergaben aller Benutzer."""
        parsed = parse_sessions(await self._json_ok("/Sessions", max_bytes=MAX_LIST_BYTES))
        if parsed is None:
            raise self._bad_format("/Sessions")
        return parsed

    async def counts(self) -> LibraryCounts:
        """`GET /Items/Counts`: Zahl der Filme, Serien, Folgen und so weiter."""
        parsed = parse_counts(await self._json_ok("/Items/Counts", max_bytes=MAX_SMALL_BYTES))
        if parsed is None:
            raise self._bad_format("/Items/Counts")
        return parsed

    async def _media_json(self, path: str, budget: ResponseBudget, *, allow_missing: bool = False) -> Any:
        reply = await self._get(path, max_bytes=_MEDIA_RESPONSE_BYTES, budget=budget)
        if allow_missing and reply.status_code == 404:
            return _NOT_FOUND
        return self._checked_json(path, reply)

    async def _latest_via_items(
        self, parent_id: str | None, start: int, limit: int, budget: ResponseBudget
    ) -> tuple[list[RawLatest], bool]:
        parent = f"&ParentId={parent_id}" if parent_id else ""
        offset = f"&StartIndex={start}" if start else ""
        body = await self._media_json(f"/Items{LATEST_QUERY}&Limit={limit}{parent}{offset}", budget)
        parsed = parse_items_entries(body, limit=limit)
        if parsed is None:
            raise self._bad_format("/Items")
        return parsed, len(body["Items"]) >= limit

    async def _latest_for_user(
        self, user_id: str, parent_id: str | None, limit: int, budget: ResponseBudget, *, legacy: bool,
    ) -> tuple[list[RawLatest], bool, bool] | None:
        """Liefert bei HTTP 404 am aktuellen Endpunkt `None`, damit der ältere eingereiht wird.

        Sonst die Titel, ob die Seite voll war und ob eine Sammlung darin stand.
        """
        source = f"/Users/{user_id}/Items/Latest" if legacy else "/Items/Latest"
        parent = f"&ParentId={parent_id}" if parent_id else ""
        user = "" if legacy else f"userId={user_id}&"
        query = f"{user}{_LATEST_PARAMS}&Limit={limit}{parent}"
        try:
            body = await self._media_json(f"{source}?{query}", budget, allow_missing=True)
        except AuthFailed:
            return [], False, False
        if body is _NOT_FOUND:
            return ([], False, False) if legacy else None
        parsed = parse_latest_entries(body, limit=limit)
        if parsed is None:
            raise self._bad_format(source)
        return parsed, len(body) >= limit, has_box_set(body)

    async def latest(self) -> list[LatestItem]:
        """Neueste Medien über alle Bibliotheken, neueste zuerst."""
        items, error = await self.latest_section()
        if items is None and error is not None:
            raise error
        return items or []

    async def latest_section(self, *, deadline: float | None = None) -> tuple[list[LatestItem] | None, JellyfinError | None]:
        """Liefert verfügbare Medien und bei Bedarf den Grund für fehlende Ergebnisse."""
        budget = ResponseBudget(_MEDIA_TOTAL_BYTES)
        loop = asyncio.get_running_loop()
        media_deadline = loop.time() + MEDIA_TIMEOUT_S
        if deadline is not None:
            media_deadline = min(deadline, media_deadline)
        discovery_timeout = min(_DISCOVERY_TIMEOUT_S, (media_deadline - loop.time()) / 4)
        sem = asyncio.Semaphore(_LIBRARY_CONCURRENCY)
        request_finished = asyncio.Event()
        first_replies_pending = 0
        followups_running = 0
        reply_budget = _MEDIA_RESPONSE_BYTES + 1
        batches: dict[int, list[RawLatest]] = {}
        item_pages: dict[int, list[RawLatest]] = {}
        errors: list[JellyfinError] = []
        targets: list[str | None] = [None]
        library_count = 1

        async def discover(path: str, parse: Callable[[Any], list[str] | None]) -> list[str] | None:
            try:
                async with asyncio.timeout(discovery_timeout):
                    return parse(await self._media_json(path, budget))
            except (JellyfinError, TimeoutError):
                return None

        async def fetch(
            index: int, parent_id: str | None, user_id: str | None = None, *,
            start: int = 0, limit: int = _LATEST_FETCH_LIMIT, page_number: int = 1, after_first: bool = False,
            legacy: bool = False,
        ) -> None:
            nonlocal first_replies_pending, followups_running
            if after_first:
                # Erstabrufe behalten ihre Plätze in der Warteschlange und Platz im Antwortbudget.
                while first_replies_pending and (
                    sem.locked() or budget.remaining < (first_replies_pending + followups_running + 1) * reply_budget
                ):
                    request_finished.clear()
                    await request_finished.wait()
            async with sem:
                first_continues = False
                if after_first:
                    followups_running += 1
                try:
                    if user_id is not None:
                        result = await self._latest_for_user(user_id, parent_id, limit, budget, legacy=legacy)
                        if result is None:
                            first_continues = True
                            queries.create_task(fetch(
                                index, parent_id, user_id, limit=limit, after_first=after_first, legacy=True,
                            ))
                            return
                        latest, full, hidden = result
                        if not latest:
                            first_continues = True
                            if not after_first:
                                first_replies_pending -= 1
                            queries.create_task(fetch(index, parent_id, limit=limit, after_first=after_first))
                            return
                        batches[index] = latest
                        # Eine Sammlung verdeckt Filme, die neuer als alles Sichtbare sein können; erst `/Items` nennt sie.
                        if hidden or (full and len(merge_latest([latest], limit=MAX_LATEST)) < MAX_LATEST):
                            queries.create_task(fetch(index, parent_id, limit=limit, after_first=True))
                        return

                    page, full = await self._latest_via_items(parent_id, start, limit, budget)
                    # Ältere Titel aus /Items/Latest können noch ungelesene Filme verdecken.
                    entries = item_pages.setdefault(index, [])
                    entries.extend(page)
                    if not full or len(merge_latest([entries], limit=MAX_LATEST)) == MAX_LATEST:
                        return
                    if page_number < _LATEST_MAX_PAGES:
                        queries.create_task(fetch(
                            index, parent_id, start=start + limit, limit=limit, page_number=page_number + 1, after_first=True,
                        ))
                    else:
                        errors.append(JellyfinError(
                            f"Deck hat in einer Bibliothek die neuesten {start + limit} Einträge geprüft. "
                            "Weitere Titel können fehlen. Die vollständige Liste findest du in Jellyfin."
                        ))
                except ResponseTooLarge as exc:
                    if limit == 1:
                        errors.append(exc)
                    else:
                        queries.create_task(fetch(
                            index, parent_id, user_id, start=start, limit=limit // 2, page_number=page_number,
                            after_first=True, legacy=legacy,
                        ))
                except Forbidden:
                    errors.append(JellyfinError(f"{self.service}: Der API-Schlüssel erlaubt keinen Zugriff auf die neuen Medien."))
                except JellyfinError as exc:
                    errors.append(exc)
                finally:
                    if after_first:
                        followups_running -= 1
                    elif not first_continues:
                        first_replies_pending -= 2 if user_id is not None else 1
                    request_finished.set()

        try:
            async with asyncio.timeout_at(media_deadline):
                async with asyncio.TaskGroup() as discovery:
                    users = discovery.create_task(discover("/Users", parse_user_ids))
                    folders = discovery.create_task(discover("/Library/MediaFolders", parse_media_folders))
                user_ids, library_ids = users.result(), folders.result()
                if library_ids:
                    library_count = len(library_ids)
                    targets = list(library_ids[:MAX_LIBRARIES])
                # Eine leere Latest-Antwort kann noch einen Items-Abruf brauchen.
                first_replies_pending = len(targets) * (2 if user_ids else 1)
                async with asyncio.TaskGroup() as queries:
                    for index, parent_id in enumerate(targets):
                        queries.create_task(fetch(index, parent_id, user_ids[0] if user_ids else None))
        except TimeoutError:
            errors.append(Unreachable(f"{self.service}: Zeitüberschreitung beim Lesen der neuen Medien."))

        rejected = next((error for error in errors if isinstance(error, AuthFailed)), None)
        if rejected is not None:
            return None, rejected
        for index, entries in item_pages.items():
            batches.setdefault(index, []).extend(entries)
        error = errors[0] if errors else None
        if library_count > MAX_LIBRARIES:
            limit_note = f"Deck prüft höchstens {MAX_LIBRARIES} Bibliotheken pro Jellyfin-Server."
            error = JellyfinError(f"{error} {limit_note}" if error else limit_note)
        if not batches:
            return None, error
        if error is not None and len(batches) < library_count:
            error = JellyfinError(f"{len(batches)} von {library_count} Bibliotheken gelesen. {error}")
        latest = merge_latest([batches[index] for index in sorted(batches)], limit=MAX_LATEST)
        return (latest if latest or error is None else None), error
