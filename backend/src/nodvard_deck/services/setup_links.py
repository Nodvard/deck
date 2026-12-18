"""Kurzer Einrichtungsbefehl: Deck hält das lange Einrichtungsskript 30 Minuten unter einer zufälligen Adresse bereit,
weil manche Webkonsolen beim Einfügen des langen Befehls hängen. Das Token liegt nur als SHA-256 im Speicher und ist an
Server, Zugang, Schlüssel und die anzeigende Anmeldung gebunden."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlsplit

LINK_TTL_S = 30 * 60
TOKEN_BYTES = 32
MAX_LINKS = 200
"""Obergrenze im Speicher; jedes Anzeigen legt ein Skript an (bis etwa 100 kB), das älteste fällt zuerst heraus."""
MAX_LINKS_PER_CREDENTIAL = 10

ROUTE = "/api/v1/einrichtung/"
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
"""`secrets.token_urlsafe(32)`: 43 Zeichen ohne Auffüllung."""

# Nur Schema, Rechnername oder IP und Port: Die Adresse steht in einfachen Anführungszeichen im Shell-Befehl.
_BASE_RE = re.compile(r"(?i:https?)://(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?")


@dataclass(frozen=True)
class SetupLink:
    digest: bytes
    """SHA-256 des Tokens; das Token selbst bleibt nirgends liegen."""
    host_id: str
    credential_id: str
    secret_id: str
    """Der Schlüssel im Tresor beim Anzeigen; ein neuer Schlüssel für den Zugang macht die Adresse ungültig."""
    user_id: str
    login_id: str | None
    stamp: str
    """Fingerabdruck des Passworts (`session_guard.credential_stamp`)."""
    body: bytes
    sha256: str
    expires_at: float


class SetupLinkRegistry:
    def __init__(self) -> None:
        self._links: OrderedDict[bytes, SetupLink] = OrderedDict()

    def create(
        self, *, host_id: str, credential_id: str, secret_id: str, user_id: str, login_id: str | None, stamp: str,
        body: bytes,
    ) -> tuple[str, SetupLink]:
        self.sweep()
        token = secrets.token_urlsafe(TOKEN_BYTES)
        link = SetupLink(
            digest=_digest(token), host_id=host_id, credential_id=credential_id, secret_id=secret_id, user_id=user_id,
            login_id=login_id, stamp=stamp, body=body, sha256=hashlib.sha256(body).hexdigest(),
            expires_at=time.monotonic() + LINK_TTL_S,
        )
        same = [key for key, old in self._links.items() if old.credential_id == credential_id]
        for key in same[: max(0, len(same) - MAX_LINKS_PER_CREDENTIAL + 1)]:
            del self._links[key]
        while len(self._links) >= MAX_LINKS:
            self._links.popitem(last=False)
        self._links[link.digest] = link
        return token, link

    def get(self, token: str) -> SetupLink | None:
        """Der Eintrag zum Token, solange er gilt; sonst `None`, gleich ob unbekannt, falsch geformt oder abgelaufen."""
        self.sweep()
        if not TOKEN_RE.fullmatch(token):
            return None
        digest = _digest(token)
        link = self._links.get(digest)
        if link is None or not hmac.compare_digest(link.digest, digest):
            return None
        return link

    def sweep(self) -> None:
        now = time.monotonic()
        for key in [key for key, link in self._links.items() if link.expires_at <= now]:
            del self._links[key]

    def clear(self) -> None:
        self._links.clear()

    def __len__(self) -> int:
        return len(self._links)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


_registry: SetupLinkRegistry | None = None


def get_registry() -> SetupLinkRegistry:
    global _registry
    if _registry is None:
        _registry = SetupLinkRegistry()
    return _registry


def reset_registry() -> None:
    """Nur für Tests."""
    global _registry
    _registry = None


# ---------------------------------------------------------------------------
# Adresse von Deck, wie der Server sie aufruft
# ---------------------------------------------------------------------------

NO_BASE = (
    "Für den kurzen Befehl fehlt eine Adresse, unter der der Server Nodvard Deck erreicht. Setze "
    "NODVARD_DECK_PUBLIC_URL, bis dahin geht der lange Befehl."
)
LOCAL_BASE = (
    "Für den kurzen Befehl fehlt eine Adresse, unter der der Server Nodvard Deck erreicht: Die Seite ist über diesen "
    "Rechner selbst geöffnet (localhost). Öffne Nodvard Deck über seine Adresse im Netz oder setze "
    "NODVARD_DECK_PUBLIC_URL. Bis dahin geht der lange Befehl."
)
BAD_PUBLIC_URL = (
    "NODVARD_DECK_PUBLIC_URL ist keine gültige Adresse (erwartet etwa http://192.168.1.10:8080, ohne Pfad). Bis das "
    "korrigiert ist, geht nur der lange Befehl."
)
LOOPBACK_PUBLIC_URL = (
    "NODVARD_DECK_PUBLIC_URL zeigt auf diesen Rechner selbst (localhost). Ein anderer Server erreicht Nodvard Deck so "
    "nicht, darum geht nur der lange Befehl."
)


def normalize_base(raw: str | None) -> str | None:
    """`scheme://host[:port]` ohne `/` am Ende, oder `None`, wenn die Adresse nicht in diese enge Form passt."""
    if not raw:
        return None
    value = raw.strip().rstrip("/")
    if not _BASE_RE.fullmatch(value):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if port is not None and not 0 < port < 65536:
        return None
    if parts.hostname is None or ".." in parts.hostname:
        return None
    if "[" in parts.netloc:
        try:
            ipaddress.IPv6Address(parts.hostname)
        except ValueError:
            return None
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def is_loopback(base: str) -> bool:
    host = (urlsplit(base).hostname or "").lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def choose_base(public_url: str | None, browser_base: str | None) -> tuple[str | None, str | None]:
    """Welche Adresse in den kurzen Befehl kommt, und sonst warum keine: `(adresse, None)` oder `(None, hinweis)`.

    `NODVARD_DECK_PUBLIC_URL` gewinnt. Ohne sie gilt die Adresse, unter der der Browser Nodvard Deck gerade öffnet
    (`window.location.origin`): Über sie erreicht der Server Deck meist auch. localhost hilft dem Server nicht."""
    if public_url and public_url.strip():
        base = normalize_base(public_url)
        if base is None:
            return None, BAD_PUBLIC_URL
        if is_loopback(base):
            return None, LOOPBACK_PUBLIC_URL
        return base, None
    base = normalize_base(browser_base)
    if base is None:
        return None, NO_BASE
    if is_loopback(base):
        return None, LOCAL_BASE
    return base, None
