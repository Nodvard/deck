"""WebDAV-Client für Nextcloud (`{base_url}/remote.php/dav/files/{username}/…`, HTTP Basic mit App-Passwort), nur
über `ctx.http`, damit die `net.outbound`-Prüfung greift. Selbstsignierte Zertifikate nur mit
`net.outbound.insecure_tls`."""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlsplit
from xml.etree.ElementTree import Element, TreeBuilder

import httpx
from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from nodvard_sdk.errors import FileSearchIncomplete, HttpResponseTooLarge, TargetAddressBlocked

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext

log = logging.getLogger(__name__)

_DAV = "{DAV:}"
_MAX_PROPFIND_BYTES = 4 * 1024 * 1024
_PROPFIND_TIMEOUT_S = 30.0
_MAX_WRITE_RESPONSE_BYTES = 64 * 1024
_MAX_AFFECTED_PATHS = 10
_MAX_AFFECTED_STATUSES = 3
_MAX_DISPLAY_PATH = 160
_MULTISTATUS_WRITES = {"DELETE", "MOVE"}
_HTML_START = re.compile(rb"<(?:!doctype\s+html|html|head|body|form)(?:\s|[/>])", re.IGNORECASE)
_INVALID_DAV_RESPONSE = (
    "Nextcloud hat keine gültige WebDAV-Antwort geschickt. Prüfe die Adresse in den Einstellungen "
    "(die Adresse der Nextcloud, ohne /remote.php/dav)."
)
_COMPLETED_WRITE_STATUSES = {
    "PUT": {200, 201, 204},
    "MKCOL": {200, 201, 204},
    "MOVE": {200, 201, 204},
    "DELETE": {200, 201, 204},
}


class WebDavError(Exception):
    """Fehler beim Zugriff auf Nextcloud (aus, falsche Zugangsdaten, Ordner fehlt): kein Programmfehler,
    der Text wird der Person gezeigt und im Protokoll ohne Traceback vermerkt."""

    readable = True


class WebDavMetadataTooLarge(WebDavError):
    """Die Metadaten passen nicht in das Leselimit."""


class WebDavMetadataTimeout(WebDavError):
    """Beim Warten auf Metadaten ist eine Frist abgelaufen."""


class WebDavEncodedFile(WebDavError):
    """Die Datei wurde trotz Accept-Encoding: identity komprimiert übertragen."""


def redirect_text(status_code: int | None = None) -> str:
    """Der Satz für jede Weiterleitung. Der `Location`-Header kommt vom fremden Server und steht
    darum nirgends im Text, auch nicht als Adressvorschlag: ein Angreifer könnte sich sonst eine
    Adresse aussuchen, die die Person dann in die Einstellungen übernimmt."""
    code = f" (HTTP {status_code})" if status_code else ""
    return (
        f"Nextcloud leitet auf eine andere Adresse um{code}. "
        "Solchen Umleitungen folgt Nodvard Deck aus Sicherheitsgründen nicht. "
        "Meist ist http:// statt https:// eingetragen (oder umgekehrt), oder ein Proxy davor leitet um. "
        "Trage in den Einstellungen die endgültige Adresse ein."
    )


def _url_is_valid(url: str) -> bool:
    try:
        _ = httpx.URL(url).host  # `.host` entschlüsselt Punycode und scheitert an einem kaputten Namen
    except (httpx.InvalidURL, ValueError):
        return False
    return True


# Die Schritte, in denen httpx eine Weiterleitung zusammenbaut (siehe `_came_from_redirect`).
_REDIRECT_STEPS = frozenset(
    {"_build_redirect_request", "_redirect_url", "_redirect_method", "_redirect_headers", "_redirect_stream"}
)


def _came_from_redirect(exc: BaseException) -> bool:
    """Ob `exc` beim Zusammenbauen einer Weiterleitung entstand (erkannt an der Stelle im Traceback,
    ersatzweise am Wort "location" im Text). Wählt nur zwischen festen Sätzen."""
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_name in _REDIRECT_STEPS:
            return True
        tb = tb.tb_next
    return "location" in str(exc).lower()


def _quotes_the_answer(exc: BaseException) -> bool:
    """Ob der Text von `exc` die fremde Antwort (oder den eigenen Header samt Wert) zitieren kann. Solche
    Ausnahmen hängen nie als Ursache an einer Meldung: wer die Ursachenkette abschreibt, trüge ihren Text
    sonst weiter."""
    return isinstance(exc, (httpx.ProtocolError, httpx.InvalidURL, ValueError))


def _transport_problem(method: str, path: str, url: str, exc: BaseException) -> str:
    """Satz zu einem Fehler beim Senden oder Empfangen. Bei `InvalidURL`, `ValueError` und `ProtocolError` steht der
    Text der Ausnahme nie darin, er zitiert bei einer kaputten Weiterleitung die fremde Antwort."""
    if isinstance(exc, TargetAddressBlocked):
        return str(exc)  # gesperrte Zieladresse: Satz des Kerns samt Rat
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        # httpx-Zeitüberschreitungen haben keinen Text: ohne diesen Zweig stünde nur "PROPFIND / -> ".
        return "Nextcloud antwortet nicht (Zeitüberschreitung)."
    if isinstance(exc, httpx.ProtocolError):
        if _came_from_redirect(exc):
            return redirect_text()
        if isinstance(exc, httpx.LocalProtocolError):
            return "Die Anfrage an die Nextcloud ließ sich nicht senden. Prüfe die Einstellungen."
        return (
            "Nextcloud hat die Verbindung abgebrochen oder eine fehlerhafte Antwort geschickt. "
            "Prüfe die Adresse in den Einstellungen (http:// oder https://, Port)."
        )
    if isinstance(exc, (httpx.InvalidURL, ValueError)):
        if not _url_is_valid(url):
            return "Die Adresse der Nextcloud ist ungültig. Prüfe sie in den Einstellungen."
        if _came_from_redirect(exc):
            return redirect_text()
        return "Die Anfrage an die Nextcloud ließ sich nicht senden. Prüfe die Einstellungen."
    log.info("Nextcloud: Verbindungsfehler (%s)", type(exc).__name__)  # der Text könnte Adresse oder Zugangsdaten zitieren
    return _connection_text(str(exc).lower())


_DNS_MARKERS = ("name or service not known", "getaddrinfo", "nodename nor servname", "no address associated", "name resolution")
_REFUSED_MARKERS = ("connection refused", "errno 111", "[winerror 10061]")
_CERT_MARKERS = ("certificate_verify_failed", "certificate verify failed", "self-signed", "self signed")
_TLS_MARKERS = ("[ssl", "wrong_version_number", "unknown protocol", "record layer failure")


def _connection_text(text: str) -> str:
    """Fester Satz zu einem Verbindungsfehler; `text` (klein geschrieben) wählt nur den Satz."""
    if any(marker in text for marker in _CERT_MARKERS):
        return (
            "Das Zertifikat der Nextcloud wurde nicht akzeptiert. Bei einem selbstsignierten Zertifikat in den "
            "Einstellungen „Selbstsigniertes Zertifikat erlauben“ einschalten."
        )
    if any(marker in text for marker in _DNS_MARKERS):
        return "Der Name in der Adresse der Nextcloud lässt sich nicht auflösen. Prüfe die Schreibweise und das Netzwerk."
    if any(marker in text for marker in _REFUSED_MARKERS):
        return "Die Nextcloud lehnt die Verbindung ab. Läuft sie, und stimmen Adresse und Port?"
    if any(marker in text for marker in _TLS_MARKERS):
        return (
            "Die Verschlüsselung passt nicht zum Port der Nextcloud. Läuft sie ohne https, "
            "trage in den Einstellungen http:// ein (und umgekehrt)."
        )
    return "Die Nextcloud ist nicht erreichbar. Prüfe Adresse und Port und ob der Server läuft."


def _display_path(path: str) -> str:
    text = "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in path[:_MAX_DISPLAY_PATH]
    )
    return text if len(text) <= _MAX_DISPLAY_PATH and len(path) <= _MAX_DISPLAY_PATH else text[:_MAX_DISPLAY_PATH] + "…"


def _is_html_response(response: Any) -> bool:
    content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if content_type in {"text/html", "application/xhtml+xml"}:
        return response.status_code != 204 or bool(response.content)
    sample = response.content[:1024].removeprefix(b"\xef\xbb\xbf").lstrip()
    if sample.startswith(b"<?xml"):
        sample = sample.partition(b"?>")[2].lstrip()
    while sample.startswith(b"<!--"):
        sample = sample.partition(b"-->")[2].lstrip()
    return bool(_HTML_START.match(sample))


def _status_problem(method: str, path: str, status_code: int) -> str | None:
    """`None` bei Erfolg, sonst ein fester Satz ohne Antworttext des Servers."""
    completed = _COMPLETED_WRITE_STATUSES.get(method)
    if 200 <= status_code < 300 and (completed is None or status_code in completed):
        return None
    if 300 <= status_code < 400:
        return redirect_text(status_code)
    where = _display_path(path if path.startswith("/") else f"/{path}")
    if status_code == 207 and method in _MULTISTATUS_WRITES:
        action = "löschen" if method == "DELETE" else "verschieben"
        return f"Nextcloud konnte {where} nicht vollständig {action} (HTTP 207)."
    if status_code == 401:
        return "Nextcloud hat die Anmeldung abgelehnt (HTTP 401). Prüfe Benutzername und App-Passwort in den Einstellungen."
    if status_code == 403:
        return f"Nextcloud verweigert den Zugriff auf {where} (HTTP 403)."
    if status_code == 404:
        return f"Nextcloud findet {where} nicht (HTTP 404). Prüfe auch Adresse und Benutzernamen in den Einstellungen."
    if status_code == 405 and method == "MKCOL":
        return f"Den Ordner {where} gibt es schon (HTTP 405)."
    if status_code == 412 and method == "MOVE":
        return "Am Ziel gibt es schon eine Datei oder einen Ordner mit diesem Namen (HTTP 412)."
    if status_code == 423:
        return f"{where} ist in der Nextcloud gerade gesperrt (HTTP 423). Versuche es später erneut."
    if status_code == 503:
        return "Nextcloud ist gerade nicht bereit (HTTP 503), zum Beispiel im Wartungsmodus. Versuche es später erneut."
    if status_code == 507:
        return "In der Nextcloud ist kein Speicherplatz mehr frei (HTTP 507)."
    if status_code >= 500:
        return f"Die Nextcloud meldet einen Fehler (HTTP {status_code}). Versuche es später erneut."
    if status_code >= 400:
        return f"Nextcloud hat die Anfrage abgelehnt ({method} {where}, HTTP {status_code})."
    return f"Nextcloud hat unerwartet geantwortet ({method} {where}, HTTP {status_code})."


class InvalidPathError(WebDavError, FileNotFoundError):
    """Der Pfad würde den eigenen Dateibereich verlassen (`..`, Backslash, NUL,
    kodierte Trenner). Es geht keine Anfrage raus. Als `FileNotFoundError` wird das im
    Dateimanager der Kern zu einer 404-Antwort."""


def _clean_segments(path: str) -> list[str]:
    """Teile eines logischen Pfads; lehnt `.`/`..` (auch kodiert), Backslash, NUL und kodierte Schrägstriche ab,
    damit kein Pfad aus dem Dateibereich des Benutzers führt. Leere Teile fallen weg."""
    if "\x00" in path or "\\" in path:
        raise InvalidPathError("Ungültiger Pfad.")
    segments: list[str] = []
    for segment in path.split("/"):
        if not segment:
            continue
        # Auch mehrfach kodierte Formen prüfen (%2e%2e, %252e%252e, %2F, %5C ...).
        decoded = segment
        for _ in range(5):
            if decoded in (".", "..") or any(c in decoded for c in ("/", "\\", "\x00")):
                raise InvalidPathError("Ungültiger Pfad.")
            again = unquote(decoded)
            if again == decoded:
                break
            decoded = again
        else:
            raise InvalidPathError("Ungültiger Pfad.")
        segments.append(segment)
    return segments


class WebDavEntry:
    def __init__(self, *, name: str, path: str, is_dir: bool, size: int | None, modified_at: datetime | None, mime: str | None) -> None:
        self.name = name
        self.path = path
        self.is_dir = is_dir
        self.size = size
        self.modified_at = modified_at
        self.mime = mime


def _propfind_entry(response: Element, *, skip_href: str | None, strip_prefix: str) -> WebDavEntry | None:
    href = response.findtext(f"{_DAV}href")
    if not href:
        return None
    href = href.rstrip("/")
    decoded_href = _unquote_path_segment(href)
    if skip_href is not None and decoded_href == skip_href.rstrip("/"):
        return None
    prop = response.find(f"{_DAV}propstat/{_DAV}prop")
    if prop is None:
        return None

    is_dir = prop.find(f"{_DAV}resourcetype/{_DAV}collection") is not None
    size_text = prop.findtext(f"{_DAV}getcontentlength")
    size = int(size_text) if size_text else None
    modified_text = prop.findtext(f"{_DAV}getlastmodified")
    modified_at = None
    if modified_text:
        try:
            modified_at = parsedate_to_datetime(modified_text)
        except (TypeError, ValueError):
            pass

    logical_path = decoded_href[len(strip_prefix):] if decoded_href.startswith(strip_prefix) else decoded_href
    return WebDavEntry(
        name=_unquote_path_segment(href.rsplit("/", 1)[-1]), path=logical_path or "/",
        is_dir=is_dir, size=None if is_dir else size, modified_at=modified_at,
        mime=None if is_dir else prop.findtext(f"{_DAV}getcontenttype") or None,
    )


def _parse_propfind(body: bytes, *, skip_href: str | None, strip_prefix: str) -> list[WebDavEntry]:
    root = SafeET.fromstring(body, forbid_dtd=True)
    return [
        entry for response in root.iterfind(f"{_DAV}response")
        if (entry := _propfind_entry(response, skip_href=skip_href, strip_prefix=strip_prefix)) is not None
    ]


class _SearchPropfind:
    """Behält nur die WebDAV-Einträge aus dem aktuellen Abschnitt der XML-Antwort."""

    def __init__(self, limit: int, skip_href: str) -> None:
        self.remaining = limit
        self.skip_href = skip_href
        self.depth = 0
        self.builder: TreeBuilder | None = None
        self.rows: list[Element] = []
        self.finished = 0

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        if self.depth == 1 and tag == f"{_DAV}response":
            if self.remaining == 0 and not self.skip_href:
                raise FileSearchIncomplete
            self.builder = TreeBuilder()
        if self.builder is not None:
            self.builder.start(tag, attrs)
        self.depth += 1

    def data(self, data: str) -> None:
        if self.builder is not None:
            self.builder.data(data)

    def end(self, tag: str) -> None:
        self.depth -= 1
        if self.builder is None:
            return
        row = self.builder.end(tag)
        if self.depth != 1:
            return
        self.builder = None
        self.finished += 1
        href = row.findtext(f"{_DAV}href") or ""
        if self.skip_href and _unquote_path_segment(href.rstrip("/")) == self.skip_href:
            self.skip_href = ""
            return
        if self.remaining == 0:
            raise FileSearchIncomplete
        self.remaining -= 1
        self.rows.append(row)

    def close(self) -> None:
        pass


def _unquote_path_segment(value: str) -> str:
    from urllib.parse import unquote

    return unquote(value)


class Download:
    """Geöffnete Datei aus `open_read()`; `aiter_bytes()` übersetzt Lesefehler hier in `WebDavError` und nicht im
    Context-Manager, sonst hinge die alte Ausnahme samt fremdem Antworttext als `__context__` an der neuen."""

    def __init__(self, response: Any, path: str, url: str, *, method: str = "GET") -> None:
        self._response = response
        self._path = path
        self._url = url
        self._method = method
        self.status_code: int = response.status_code
        self.headers = response.headers

    async def aiter_bytes(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        chunks = self._response.aiter_bytes(chunk_size)
        problem: str | None = None
        while problem is None:
            try:
                chunk = await chunks.__anext__()
            except StopAsyncIteration:
                return
            except (httpx.HTTPError, TimeoutError) as exc:
                problem = _transport_problem(self._method, self._path, self._url, exc)
                if not _quotes_the_answer(exc):
                    raise WebDavError(problem) from exc
            else:
                yield chunk
        raise WebDavError(problem)


class NextcloudConnector:
    def __init__(
        self,
        ctx: "ExtensionContext",
        *,
        base_url: str,
        username: str,
        password: str,
        tls_insecure_skip_verify: bool = False,
    ) -> None:
        self._ctx = ctx
        self._base_url = base_url.rstrip("/")
        self._username = username
        self._auth = (username, password)
        self._tls_insecure_skip_verify = tls_insecure_skip_verify

    @property
    def host(self) -> str:
        return urlsplit(self._base_url).hostname or self._base_url

    def _dav_url(self, path: str) -> str:
        encoded = "/".join(quote(segment, safe="") for segment in _clean_segments(path))
        user_part = f"{self._base_url}/remote.php/dav/files/{quote(self._username, safe='')}/"
        url = f"{user_part}{encoded}"
        # Zweite Absicherung: die fertige Adresse muss im Dateibereich des Benutzers
        # bleiben, so wie der Server sie sieht (einmal dekodiert, `.`/`..` aufgelöst).
        expected = posixpath.normpath(unquote(urlsplit(user_part).path))
        parts = urlsplit(url)
        resolved = posixpath.normpath(unquote(parts.path))
        if (resolved != expected and not resolved.startswith(expected + "/")) or parts.query or parts.fragment:
            raise InvalidPathError("Ungültiger Pfad.")
        return url

    def validate_path(self, path: str) -> None:
        self._dav_url(path)

    def _dav_prefix(self) -> str:
        """WebDAV-Präfix vor jedem logischen Pfad; `_parse_propfind()` rechnet ihn aus dem `href` wieder heraus."""
        base_path = unquote(urlsplit(self._base_url).path).rstrip("/")
        return f"{base_path}/remote.php/dav/files/{self._username}"

    def _dav_href_path(self, path: str) -> str:
        """Der `href`, den Nextcloud für `path` in PROPFIND-Antworten liefert; daran erkennt das Parsen den Eintrag
        der angefragten Ressource selbst."""
        clean = "/".join(_clean_segments(path))
        return f"{self._dav_prefix()}/{clean}".rstrip("/")

    def _multistatus_details(self, body: bytes) -> str:
        try:
            root = SafeET.fromstring(body, forbid_dtd=True)
        except (SafeET.ParseError, ValueError, LookupError, UnicodeError):
            return ""
        affected = []
        prefix = self._dav_prefix()
        for response in root.iterfind(f"{_DAV}response"):
            href = response.findtext(f"{_DAV}href", "")
            try:
                path = unquote(urlsplit(href).path)
            except ValueError:
                continue
            if path != prefix and not path.startswith(f"{prefix}/"):
                continue
            has_status = False
            failed: list[int] = []
            for status in response.iter(f"{_DAV}status"):
                parts = (status.text or "").split(maxsplit=2)
                code = parts[1] if len(parts) >= 2 and parts[0].startswith("HTTP/") else ""
                if len(code) == 3 and code.isascii() and code.isdigit():
                    has_status = True
                    number = int(code)
                    if not 200 <= number < 300 and number not in failed:
                        failed.append(number)
                        if len(failed) == _MAX_AFFECTED_STATUSES:
                            break
            if has_status and not failed:
                continue
            if len(affected) == _MAX_AFFECTED_PATHS:
                affected.append("weitere Einträge")
                break
            entry = _display_path(path[len(prefix):] or "/")
            if failed:
                entry += " (HTTP " + ", ".join(str(code) for code in failed) + ")"
            affected.append(entry)
        return " Betroffen: " + ", ".join(affected) + "." if affected else ""

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = self._dav_url(path)
        if method in _MULTISTATUS_WRITES:
            kwargs["max_response_bytes"] = _MAX_WRITE_RESPONSE_BYTES
        problem: str | None = None
        try:
            response = await self._ctx.http.request(
                method, url, auth=self._auth, insecure_tls=self._tls_insecure_skip_verify, **kwargs
            )
        except WebDavError:
            raise
        except Exception as exc:  # noqa: BLE001 - jeder Netzwerkfehler wird hier vereinheitlicht (wie ProxmoxConnector)
            if method == "PROPFIND" and isinstance(exc, HttpResponseTooLarge):
                raise WebDavMetadataTooLarge(
                    "Die Nextcloud-Antwort für diesen Ordner oder diese Datei ist zu groß. "
                    "Öffne nach Möglichkeit einen kleineren Unterordner."
                ) from exc
            if method in _MULTISTATUS_WRITES and isinstance(exc, HttpResponseTooLarge):
                raise WebDavError(
                    "Die Nextcloud-Antwort zum Schreibvorgang ist zu groß. Prüfe das Ergebnis in Nextcloud."
                ) from exc
            problem = _transport_problem(method, path, url, exc)
            if method == "PROPFIND" and isinstance(exc, (httpx.TimeoutException, TimeoutError)):
                raise WebDavMetadataTimeout(problem) from exc
            if not _quotes_the_answer(exc):
                raise WebDavError(problem) from exc
        else:
            problem = _status_problem(method, path, response.status_code)
            if problem is None and method in _COMPLETED_WRITE_STATUSES and _is_html_response(response):
                raise WebDavError(_INVALID_DAV_RESPONSE)
            if problem is not None and response.status_code == 207 and method in _MULTISTATUS_WRITES:
                problem += self._multistatus_details(response.content)
            if problem is not None and method == "PROPFIND" and response.status_code == 504:
                raise WebDavMetadataTimeout(problem)
        if problem is not None:
            # Außerhalb des `except`-Blocks: sonst hinge die Ausnahme von httpx (mit Teilen der fremden
            # Antwort im Text) als `__context__` an der Meldung.
            raise WebDavError(problem)
        return response

    _PROPFIND_BODY = (
        '<?xml version="1.0"?>'
        '<d:propfind xmlns:d="DAV:">'
        "<d:prop><d:resourcetype/><d:getcontentlength/><d:getlastmodified/>"
        "<d:getcontenttype/></d:prop></d:propfind>"
    )

    @staticmethod
    def _parsed(body: bytes, *, skip_href: str | None, strip_prefix: str) -> list[WebDavEntry]:
        try:
            return _parse_propfind(body, skip_href=skip_href, strip_prefix=strip_prefix)
        # LookupError: unbekannte Kodierung im XML-Kopf (`encoding="..."`), UnicodeError: Bytes passen nicht dazu.
        except (SafeET.ParseError, ValueError, LookupError, UnicodeError) as exc:
            # Z. B. eine Anmeldeseite (HTML) oder ein Proxy-Fehler mit Status 200 statt der WebDAV-Antwort.
            raise WebDavError(_INVALID_DAV_RESPONSE) from exc

    async def _propfind(self, path: str, *, depth: int) -> list[WebDavEntry]:
        try:
            async with asyncio.timeout(_PROPFIND_TIMEOUT_S):
                response = await self._request(
                    "PROPFIND", path, headers={"Depth": str(depth)}, content=self._PROPFIND_BODY,
                    max_response_bytes=_MAX_PROPFIND_BYTES,
                )
        except TimeoutError:
            raise WebDavMetadataTimeout(
                "Nextcloud hat die Ordner- oder Dateiinformationen nicht rechtzeitig geliefert (Zeitüberschreitung)."
            ) from None
        skip_href = self._dav_href_path(path) if depth else None
        return self._parsed(response.content, skip_href=skip_href, strip_prefix=self._dav_prefix())

    async def list_children(self, path: str) -> list[WebDavEntry]:
        return await self._propfind(path, depth=1)

    async def search_children(self, path: str, *, limit: int, paged: bool = True) -> AsyncIterator[WebDavEntry | None]:
        target = _SearchPropfind(limit, self._dav_href_path(path))
        parser = SafeET.DefusedXMLParser(target=target, forbid_dtd=True)
        prefix = self._dav_prefix()
        size = stalled = 0
        max_bytes = 128 * 1024 * 1024 if paged else _MAX_PROPFIND_BYTES
        deadline = asyncio.get_running_loop().time() + _PROPFIND_TIMEOUT_S
        headers = {"Depth": "1", "Accept-Encoding": "identity"}
        async with AsyncExitStack() as stack:
            async with asyncio.timeout_at(deadline):
                listing = await stack.enter_async_context(
                    self._stream("PROPFIND", path, headers=headers, content=self._PROPFIND_BODY)
                )
            chunks = listing.aiter_bytes(16 * 1024)
            try:
                while True:
                    async with asyncio.timeout_at(deadline):
                        chunk = await anext(chunks, None)
                    if chunk is None:
                        break
                    size += len(chunk)
                    stalled += len(chunk)
                    if size > max_bytes or stalled > 1024 * 1024:
                        raise FileSearchIncomplete
                    finished = target.finished
                    exhausted = False
                    try:
                        parser.feed(chunk)
                    except FileSearchIncomplete:
                        exhausted = True
                    if target.finished != finished:
                        stalled = 0
                    for row in target.rows:
                        yield _propfind_entry(row, skip_href=None, strip_prefix=prefix)
                    target.rows.clear()
                    if exhausted:
                        raise FileSearchIncomplete
                parser.close()
            except (SafeET.ParseError, DefusedXmlException, ValueError, LookupError) as exc:
                raise WebDavError("Nextcloud hat keine gültige WebDAV-Antwort geschickt.") from exc

    async def stat_one(self, path: str) -> WebDavEntry:
        parsed = await self._propfind(path, depth=0)
        if not parsed:
            raise WebDavError(f"'{path}' nicht gefunden.")
        return parsed[0]

    @asynccontextmanager
    async def open_read(self, path: str, *, offset: int = 0) -> AsyncIterator[Download]:
        """Streamt die Datei. Die Antwort wird erst geprüft, dann herausgegeben: eine Fehlerseite oder
        eine Weiterleitung wäre sonst der "Inhalt" der Datei. Fehler beim Lesen übersetzt `Download`."""
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        async with self._stream("GET", path, headers=headers) as download:
            yield download

    @asynccontextmanager
    async def _stream(self, method: str, path: str, **kwargs: Any) -> AsyncIterator[Download]:
        url = self._dav_url(path)
        problem: str | None = None
        async with AsyncExitStack() as stack:
            try:
                response = await stack.enter_async_context(
                    self._ctx.http.stream(
                        method, url, auth=self._auth, insecure_tls=self._tls_insecure_skip_verify, **kwargs
                    )
                )
            except WebDavError:
                raise
            except Exception as exc:  # noqa: BLE001 - wie in `_request`
                problem = _transport_problem(method, path, url, exc)
                if not _quotes_the_answer(exc):
                    raise WebDavError(problem) from exc
            else:
                problem = _status_problem(method, path, response.status_code)
            if problem is not None:
                # Außerhalb des `except`-Blocks, aus demselben Grund wie in `_request`.
                raise WebDavError(problem)
            if any(
                encoding.strip().lower() not in ("", "identity")
                for encoding in response.headers.get_list("content-encoding", split_commas=True)
            ):
                if method == "PROPFIND":
                    raise FileSearchIncomplete
                raise WebDavEncodedFile(
                    "Nextcloud hat die Datei komprimiert übertragen. Prüfe, ob Nextcloud oder ein vorgeschalteter Proxy "
                    "die Komprimierung erzwingt."
                )
            yield Download(response, path, url, method=method)

    async def upload(self, path: str, stream: AsyncIterator[bytes]) -> None:
        await self._request("PUT", path, content=stream)

    async def mkdir(self, path: str) -> None:
        await self._request("MKCOL", path)

    async def remove(self, path: str) -> None:
        await self._request("DELETE", path)

    async def rename(self, src: str, dst: str) -> None:
        await self._request(
            "MOVE", src, headers={"Destination": self._dav_url(dst), "Overwrite": "F"}
        )
