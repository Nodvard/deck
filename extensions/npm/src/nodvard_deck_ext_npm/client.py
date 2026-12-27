"""Dünner Client für die API von Nginx Proxy Manager und NPMplus."""

from __future__ import annotations

import asyncio
import math
import re
import time
import zlib
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from io import BytesIO
from typing import Any, Protocol
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

import httpx
from cryptography import x509
from nodvard_sdk.errors import NodvardError

from .config import NPMPLUS_HTTPS_HINT
from .transport import (
    DEFAULT_TIMEOUT_S,
    HttpLike,
    ServiceError,
    as_bool,
    as_int,
    error_message,
    json_body,
    raise_if_redirect,
    send,
)

SERVICE = "Nginx Proxy Manager"
MAX_CERTIFICATE_ARCHIVE_BYTES = 1024 * 1024
CERTIFICATE_EXPORT_BUDGET_S = 10.0
CERTIFICATE_EXPORT_PARALLELISM = 4

# Obergrenze für die Warnfrist.
WARN_DAYS = 14
_MAX_CERTIFICATES = 1000
# Nach einer abgelehnten Anmeldung so lange nicht erneut versuchen, sonst wäre jede Kachel-Aktualisierung ein Fehlversuch.
LOGIN_RETRY_AFTER_S = 30.0
_MAX_LOGIN_RETRY_AFTER_S = 15 * 60
# Die Sitzung so früh erneuern, dass sie nicht mitten in einem Aufruf abläuft.
TOKEN_MARGIN_S = 120.0
SESSION_COOKIE = "__Host-Http-token"
CHALLENGE_COOKIE = "__Host-Http-challenge_token"
_COOKIE_VALUE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+")  # cookie-octet nach RFC 6265


class NpmError(ServiceError):
    state = "unreachable"


class CertificateLimitExceeded(NpmError):
    pass


class NpmAuthError(NpmError):
    state = "auth_failed"

    def __init__(self, message: str, *, retry_after_s: float = LOGIN_RETRY_AFTER_S) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class _LoginRateLimitError(NpmAuthError):
    def __init__(self, retry_after_s: float) -> None:
        seconds = math.ceil(retry_after_s)
        unit = "Sekunde" if seconds == 1 else "Sekunden"
        wait = f"in {seconds} {unit} " if seconds else ""
        super().__init__(
            f"Nginx Proxy Manager meldet zu viele Anmeldeversuche. Bitte {wait}erneut versuchen.",
            retry_after_s=retry_after_s,
        )


@dataclass
class LoginRateLimit:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    retry_at: float = 0.0


STARTING_STATUS = (502, 503, 504)

STARTING_TEXT = (
    "Nginx Proxy Manager startet gerade noch oder ist kurz nicht bereit. Bitte in einer Minute erneut versuchen."
)
WRONG_ADDRESS_TEXT = (
    "Unter dieser Adresse läuft die Verwaltungsoberfläche des Nginx Proxy Managers nicht (HTTP 405). Bitte die Adresse "
    "in den Einstellungen prüfen, bei einem Pfad auch den Pfad."
)

PasswordGetter = Callable[[], Awaitable[str | None]]


def parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    # Ältere NPM-Versionen liefern "YYYY-MM-DD HH:MM:SS" statt ISO.
    if len(text) >= 19 and text[10] == " ":
        text = text[:10] + "T" + text[11:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _http_date_timestamp(value: str) -> float | None:
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _retry_after_delay(value: str, now: float) -> float:
    value = value.strip()
    if value.isascii() and value.isdecimal():
        delay = float(value)
        if math.isfinite(delay):
            return delay
    elif (deadline := _http_date_timestamp(value)) is not None:
        return max(0.0, deadline - now)
    return LOGIN_RETRY_AFTER_S


CERT_STATUS_LABEL = {"ok": "gültig", "warn": "läuft bald ab", "expired": "abgelaufen", "unknown": "unbekannt"}
CERT_STATUS_TONE = {"ok": "good", "warn": "warn", "expired": "danger", "unknown": "neutral"}


def certificate_state(
    expires_at: datetime | None, now: datetime, *, starts_at: datetime | None = None, warn_days: int = WARN_DAYS,
) -> tuple[str, int | None]:
    """(`ok`, `warn`, `expired` oder `unknown`; volle Tage bis zum Ablauf, negativ wenn schon abgelaufen)."""
    if expires_at is None:
        return "unknown", None
    seconds = (expires_at - now).total_seconds()
    days = math.floor(seconds / 86400)
    if seconds <= 0:
        return "expired", days
    warning_seconds = warn_days * 86400
    if starts_at is not None and starts_at < expires_at:
        warning_seconds = min(warning_seconds, (expires_at - starts_at).total_seconds() / 3)
    if seconds <= warning_seconds:
        return "warn", days
    return "ok", days


def days_text(status: str, days: int | None) -> str:
    """Die Frist in Worten; bei `expired` ohne das Wort „abgelaufen“, das steht schon in `status_label`."""
    if days is None:
        return "Ablaufdatum unbekannt"
    if status == "expired":
        ago = -days - 1 if days < 0 else 0
        if ago <= 0:
            return "seit heute"
        return f"seit {ago} Tag{'en' if ago != 1 else ''}"
    if days <= 0:
        return "läuft heute ab"
    return f"noch {days} Tag{'e' if days != 1 else ''}"


def _domains(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(d) for d in raw if isinstance(d, (str, int)) and str(d).strip()]
    if isinstance(raw, str) and raw.strip():
        return [d.strip() for d in raw.split(",") if d.strip()]
    return []


def _certificate_start(raw: dict[str, Any], expires_at: datetime | None) -> datetime | None:
    meta = raw.get("meta")
    if not isinstance(meta, dict):
        return None
    for key in ("letsencrypt_certificate", "certificate"):
        info = meta.get(key)
        dates = info.get("dates") if isinstance(info, dict) else None
        if not isinstance(dates, dict):
            continue
        try:
            start = datetime.fromtimestamp(float(dates["from"]), timezone.utc)
            end = datetime.fromtimestamp(float(dates["to"]), timezone.utc)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if end == expires_at and start < end:
            return start
    return None


def parse_certificate(raw: Any, now: datetime, *, starts_at: datetime | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    cert_id = as_int(raw.get("id"))
    if cert_id is None:
        return None
    domains = _domains(raw.get("domain_names"))
    expires_at = parse_datetime(raw.get("expires_on"))
    status, days = certificate_state(expires_at, now, starts_at=starts_at or _certificate_start(raw, expires_at))
    provider = str(raw.get("provider") or "")
    return {
        "id": cert_id,
        "name": str(raw.get("nice_name") or "").strip() or (domains[0] if domains else f"Zertifikat {cert_id}"),
        "domains": domains,
        "provider": provider,
        "provider_label": "Let's Encrypt" if provider == "letsencrypt" else "eigenes Zertifikat" if provider == "other" else provider,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "days_left": days,
        "status": status,
        "status_label": CERT_STATUS_LABEL[status],
        "days_text": days_text(status, days),
    }


def parse_proxy_host(
    raw: Any, certificates: dict[int, dict[str, Any]], *, require_known_state: bool = False
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    host_id = as_int(raw.get("id"))
    if host_id is None:
        return None
    enabled = raw.get("enabled")
    if require_known_state:
        state = enabled.strip().lower() if isinstance(enabled, str) else enabled
        if state not in (0, 1, "0", "1", "false", "true", "no", "yes"):
            return None
    scheme = str(raw.get("forward_scheme") or "http")
    forward_host = str(raw.get("forward_host") or "").strip()
    port = as_int(raw.get("forward_port"))
    target = f"{scheme}://{forward_host}{':' + str(port) if port else ''}" if forward_host else None
    cert_id = as_int(raw.get("certificate_id"))
    cert_id = cert_id if cert_id and cert_id > 0 else None
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    online = meta.get("nginx_online")
    return {
        "id": host_id,
        "domains": _domains(raw.get("domain_names")),
        "target": target,
        # Für den Adress-Check (`address_check.py`): das Ziel in Teilen.
        "forward_host": forward_host or None,
        "forward_port": port,
        # Ältere NPM-Versionen liefern `enabled` und `ssl_forced` als 0/1.
        "enabled": as_bool(enabled),
        "ssl_forced": as_bool(raw.get("ssl_forced")),
        "certificate_id": cert_id,
        "certificate": certificates.get(cert_id) if cert_id else None,
        "nginx_online": online if isinstance(online, bool) else None,
        "nginx_error": str(meta.get("nginx_err") or "") or None,
    }


class NpmHttp(HttpLike, Protocol):
    def stream(self, method: str, url: str, **kwargs: Any) -> AbstractAsyncContextManager[httpx.Response]: ...


def _auth_headers(token: str | None, cookie: str | None) -> dict[str, str]:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = f"{SESSION_COOKIE}={cookie}"
    return headers


class NpmClient:
    def __init__(
        self,
        http: NpmHttp,
        *,
        base_url: str,
        identity: str,
        password: PasswordGetter,
        insecure_tls: bool = False,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        clock: Callable[[], float] = time.time,
        login_rate_limit: LoginRateLimit | None = None,
    ) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._identity = identity
        self._password = password
        self._insecure_tls = insecure_tls
        self._timeout_s = timeout_s
        self._clock = clock
        self._lock = asyncio.Lock()
        self._login_rate_limit = login_rate_limit if login_rate_limit is not None else LoginRateLimit()
        self._token: str | None = None
        self._cookie: str | None = None
        self._refresh_at = 0.0
        self._login_error: NpmError | None = None
        self._login_retry_at = 0.0
        self._certificate_dates: dict[tuple[int, datetime, datetime | None], tuple[datetime, datetime]] = {}
        self._certificate_lock = asyncio.Lock()

    @property
    def base_url(self) -> str:
        return self._base

    async def _send(
        self, method: str, path: str, *, token: str | None = None, cookie: str | None = None, json: Any = None
    ) -> Any:
        headers = {"Accept": "application/json", **_auth_headers(token, cookie)}
        kwargs: dict[str, Any] = {"headers": headers}
        if json is not None:
            kwargs["json"] = json
        return await send(
            self._http, method, f"{self._base}{path}", service=SERVICE, error_cls=NpmError,
            insecure_tls=self._insecure_tls, timeout_s=self._timeout_s, use_cookie_jar=False, **kwargs,
        )

    async def _login(self) -> None:
        """Muss unter `self._lock` laufen."""
        limit = self._login_rate_limit
        async with limit.lock:
            now = self._clock()
            if now < limit.retry_at:
                raise _LoginRateLimitError(limit.retry_at - now)
            if self._login_error is not None and now < self._login_retry_at:
                raise self._login_error
            try:
                await self._do_login()
            except _LoginRateLimitError as exc:
                limit.retry_at = self._clock() + exc.retry_after_s
                raise
            except NpmAuthError as exc:
                self._login_error = exc
                self._login_retry_at = self._clock() + exc.retry_after_s
                raise
            self._login_error = None

    async def _do_login(self) -> None:
        password = await self._password()
        if not password:
            raise NpmAuthError("Für den Nginx Proxy Manager fehlt noch das Passwort (Einstellungen → Erweiterungen → Nginx Proxy Manager).")
        response = await self._send("POST", "/api/tokens", json={"identity": self._identity, "secret": password})
        raise_if_redirect(response, SERVICE, NpmError)
        body = json_body(response) if response.status_code < 400 else None
        # POST /api/tokens {"identity", "secret"} liefert {"token", "expires"}.
        if response.status_code == 404 or (response.status_code < 400 and not isinstance(body, dict)):
            raise NpmError(
                "Unter dieser Adresse antwortet keine Nginx-Proxy-Manager-Schnittstelle. Gemeint ist die "
                "Verwaltungsoberfläche, meist Port 81."
            )
        if response.status_code == 405:
            raise NpmError(WRONG_ADDRESS_TEXT)
        if response.status_code in STARTING_STATUS:
            raise NpmError(STARTING_TEXT)
        if response.status_code in (400, 401, 403):
            raise NpmAuthError("Nginx Proxy Manager hat die Anmeldung abgelehnt – bitte E-Mail-Adresse und Passwort prüfen.")
        if response.status_code == 429:
            delay = _retry_after_delay(response.headers.get("retry-after", ""), self._clock())
            raise _LoginRateLimitError(min(delay, _MAX_LOGIN_RETRY_AFTER_S))
        if response.status_code >= 400:
            raise NpmError(f"Anmeldung beim Nginx Proxy Manager fehlgeschlagen (HTTP {response.status_code}).")
        cookies = self._response_cookies(response)
        # Beide Varianten geben bei Zwei-Faktor-Anmeldung noch keine verwendbare Sitzung aus.
        if body.get("requires_2fa") or body.get("requiresTotp") is True or CHALLENGE_COOKIE in cookies:
            raise NpmAuthError(
                "Für dieses Konto ist die Zwei-Faktor-Anmeldung aktiv. Das wird noch nicht unterstützt – bitte im "
                "Nginx Proxy Manager ein eigenes Konto ohne Zwei-Faktor-Anmeldung für das Dashboard anlegen."
            )
        token = body.get("token")
        expires = parse_datetime(body.get("expires"))
        expires_at = expires.timestamp() if expires else None
        if isinstance(token, str) and token:
            self._token = token
            self._cookie = None
        elif SESSION_COOKIE in cookies:
            if urlsplit(self._base).scheme != "https":
                raise NpmError(NPMPLUS_HTTPS_HINT)
            self._token = None
            self._cookie, cookie_expires_at = cookies[SESSION_COOKIE]
            if cookie_expires_at is not None and (expires_at is None or cookie_expires_at < expires_at):
                expires_at = cookie_expires_at
        else:
            raise NpmError(
                "Nginx Proxy Manager hat weder ein Anmelde-Token noch ein Sitzungscookie geliefert. "
                "Prüfe Adresse und Version der Gegenstelle und versuche es erneut."
            )
        now = self._clock()
        expires_at = expires_at if expires_at is not None else now + 3600
        margin = min(TOKEN_MARGIN_S, max(0.0, expires_at - now) / 5)
        self._refresh_at = expires_at - margin

    def _response_cookies(self, response: Any) -> dict[str, tuple[str, float | None]]:
        cookies: dict[str, tuple[str, float | None]] = {}
        now = self._clock()
        for header in response.headers.get_list("set-cookie"):
            parsed = SimpleCookie()
            try:
                parsed.load(header)
            except CookieError:
                continue
            for name in (SESSION_COOKIE, CHALLENGE_COOKIE):
                morsel = parsed.get(name)
                # Die Sitzung gilt nur für den Host und den Wurzelpfad.
                if morsel is None or morsel["path"] != "/" or morsel["domain"]:
                    continue
                value = morsel.value
                if value and not _COOKIE_VALUE.fullmatch(value):
                    continue
                try:
                    expires_at = now + int(morsel["max-age"])
                except (ValueError, OverflowError):
                    expires_at = _http_date_timestamp(morsel["expires"])
                if not value or (expires_at is not None and expires_at <= now):
                    cookies.pop(name, None)
                    continue
                cookies[name] = (value, expires_at)
        return cookies

    async def _current_auth(self) -> tuple[str | None, str | None]:
        async with self._lock:
            if (self._token is None and self._cookie is None) or self._refresh_at <= self._clock():
                self._token = None
                self._cookie = None
                await self._login()
            return self._token, self._cookie

    async def _renew_auth(self, token: str | None, cookie: str | None) -> tuple[str | None, str | None]:
        async with self._lock:
            if (self._token, self._cookie) == (token, cookie):
                self._token = self._cookie = None
            if self._token is None and self._cookie is None:
                await self._login()
            return self._token, self._cookie

    async def _api(self, method: str, path: str) -> Any:
        token, cookie = await self._current_auth()
        response = await self._send(method, path, token=token, cookie=cookie)
        if response.status_code == 401:
            # Sitzung abgelaufen oder widerrufen: genau einmal neu anmelden und wiederholen.
            token, cookie = await self._renew_auth(token, cookie)
            response = await self._send(method, path, token=token, cookie=cookie)
            if response.status_code == 401:
                async with self._lock:
                    self._token = self._cookie = None
                raise NpmAuthError("Nginx Proxy Manager lehnt die Anmeldung ab – bitte Zugangsdaten prüfen.")
        raise_if_redirect(response, SERVICE, NpmError)
        return response

    async def _api_json(self, method: str, path: str) -> Any:
        response = await self._api(method, path)
        if response.status_code in STARTING_STATUS:
            raise NpmError(STARTING_TEXT)
        if response.status_code >= 400:
            raise NpmError(f"Nginx Proxy Manager meldet einen Fehler (HTTP {response.status_code}).")
        body = json_body(response)
        if body is None:
            raise NpmError("Nginx Proxy Manager hat keine gültige Antwort geschickt.")
        return body

    async def certificates(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        body = await self._api_json("GET", "/api/nginx/certificates")
        if not isinstance(body, list):
            raise NpmError("Nginx Proxy Manager hat keine Zertifikatsliste geliefert.")
        if len(body) > _MAX_CERTIFICATES:
            raise CertificateLimitExceeded(f"Nginx Proxy Manager hat mehr als {_MAX_CERTIFICATES} Zertifikate geliefert.")
        moment = now or datetime.now(timezone.utc)
        async with self._certificate_lock:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + CERTIFICATE_EXPORT_BUDGET_S
            certificates: list[dict[str, Any]] = []
            to_check = []
            current = set()
            for raw in body:
                cert = parse_certificate(raw, moment)
                if cert is None:
                    continue
                certificates.append(cert)
                expires = parse_datetime(cert["expires_at"])
                if expires is None or _certificate_start(raw, expires) is not None:
                    continue
                # Ein ersetztes Zertifikat kann zum selben Zeitpunkt ablaufen wie das alte; NPM ändert dabei immer `modified_on`.
                key = (cert["id"], expires, parse_datetime(raw.get("modified_on")))
                current.add(key)
                if key in self._certificate_dates or cert["status"] in ("warn", "expired"):
                    to_check.append((len(certificates) - 1, raw, key))
            self._certificate_dates = {k: v for k, v in self._certificate_dates.items() if k in current}

            # Nur tatsächlich fehlende Exporte teilen sich die verbleibende Zeit.
            pending = [key for _, _, key in to_check if key not in self._certificate_dates]
            size = CERTIFICATE_EXPORT_PARALLELISM
            for offset in range(0, len(pending), size):
                now_s = loop.time()
                if now_s >= deadline:
                    break
                batches = math.ceil((len(pending) - offset) / size)
                batch_deadline = now_s + (deadline - now_s) / batches
                batch = pending[offset:offset + size]
                results = await asyncio.gather(*(
                    self._download_certificate_dates(cert_id, deadline=batch_deadline) for cert_id, _, _ in batch
                ))
                for key, dates in zip(batch, results, strict=True):
                    if dates is not None:
                        self._certificate_dates[key] = dates

            for index, raw, key in to_check:
                if key in self._certificate_dates:
                    start, end = self._certificate_dates[key]
                    updated = parse_certificate({**raw, "expires_on": end.isoformat()}, moment, starts_at=start)
                    if updated is not None:
                        certificates[index] = updated
            return certificates

    async def _read_certificate_archive(self, cert_id: int) -> bytearray | None:
        url = f"{self._base}/api/nginx/certificates/{cert_id}/download"
        token, cookie = await self._current_auth()
        for attempt in range(2):
            headers = {"Accept-Encoding": "identity", **_auth_headers(token, cookie)}
            async with self._http.stream(
                "GET", url, headers=headers, timeout=self._timeout_s, use_cookie_jar=False, follow_redirects=False,
            ) as response:
                if response.status_code == 200:
                    if response.headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
                        return None
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > MAX_CERTIFICATE_ARCHIVE_BYTES:
                            return None
                        content.extend(chunk)
                    return content
                if response.status_code != 401:
                    return None
            if attempt == 0:
                token, cookie = await self._renew_auth(token, cookie)
        return None

    async def _download_certificate_dates(self, cert_id: int, *, deadline: float) -> tuple[datetime, datetime] | None:
        # Der Export kann den privaten Schlüssel enthalten.
        if self._insecure_tls or urlsplit(self._base).scheme != "https":
            return None
        if asyncio.get_running_loop().time() >= deadline:
            return None
        try:
            async with asyncio.timeout_at(deadline):
                content = await self._read_certificate_archive(cert_id)
            if content is None:
                return None
            with ZipFile(BytesIO(content)) as archive:
                entry = archive.getinfo("fullchain.pem")
                if entry.file_size > MAX_CERTIFICATE_ARCHIVE_BYTES or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                    return None
                with archive.open(entry) as chain:
                    certificate = x509.load_pem_x509_certificate(chain.read(MAX_CERTIFICATE_ARCHIVE_BYTES))
            return certificate.not_valid_before_utc, certificate.not_valid_after_utc
        except (
            NpmError, NodvardError, httpx.HTTPError, httpx.InvalidURL,
            BadZipFile, KeyError, ValueError, OSError, RuntimeError, zlib.error,
        ):
            return None

    async def proxy_hosts(
        self, certificates: list[dict[str, Any]] | None = None, *, require_known_state: bool = False
    ) -> list[dict[str, Any]]:
        body = await self._api_json("GET", "/api/nginx/proxy-hosts")
        if not isinstance(body, list):
            raise NpmError("Nginx Proxy Manager hat keine Liste der Proxy-Hosts geliefert.")
        by_id = {c["id"]: c for c in certificates or []}
        hosts = (parse_proxy_host(raw, by_id, require_known_state=require_known_state) for raw in body)
        return [host for host in hosts if host is not None]

    async def set_host_enabled(self, host_id: int, enabled: bool) -> bool:
        """`True` bei erfolgreicher Änderung, `False` wenn NPM meldet, dass der Host schon so war."""
        verb = "enable" if enabled else "disable"
        response = await self._api("POST", f"/api/nginx/proxy-hosts/{int(host_id)}/{verb}")
        # Ist der Host schon so, antwortet NPM mit 400 "Host is already enabled/disabled".
        if response.status_code == 400 and error_message(response) == f"Host is already {verb}d":
            return False
        if response.status_code == 404:
            raise NpmError(f"Proxy-Host {host_id} gibt es im Nginx Proxy Manager nicht (mehr).")
        if response.status_code >= 400:
            raise NpmError(f"Nginx Proxy Manager meldet einen Fehler (HTTP {response.status_code}).")
        return True

    def forget(self) -> None:
        """Die zwischengespeicherte Anmeldung verwerfen."""
        self._token = None
        self._cookie = None
        self._refresh_at = 0.0
