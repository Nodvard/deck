"""Einstellungen des Nginx Proxy Managers; das Passwort liegt nur im Tresor (`x-secrets`) und wird erst bei der
Anmeldung gelesen."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

NPM_SECRET = "network-npm-password"
NPMPLUS_HTTPS_HINT = (
    "Die Anmeldung bei NPMplus mit Sitzungscookie braucht HTTPS. "
    "Trage in den Einstellungen die Verwaltungsadresse mit https:// ein."
)

SETTINGS_HINT = "Einstellungen → Erweiterungen → Nginx Proxy Manager"


class NotConfigured(Exception):
    """Dienst nicht (vollständig) eingetragen; `str(exc)` sagt auf Deutsch, was fehlt."""


class InvalidSetting(NotConfigured):
    """Etwas ist eingetragen, aber unbrauchbar (z. B. eine ungültige Adresse). Die Übersicht zählt das als
    eingerichtet, damit die Kachel den Fehler zeigt, statt zu verschwinden."""


@dataclass(frozen=True)
class NpmConfig:
    url: str
    identity: str
    insecure_tls: bool
    notify_expiring: bool
    login_type: str = "npm"


UI_PATHS = (
    "login", "users", "audit-log", "settings", "nginx/proxy", "nginx/redirection", "nginx/stream", "nginx/404",
    "nginx/certificates", "nginx/access", "certificates", "access", "logs",
)
"""Seiten der Weboberfläche des Nginx Proxy Managers (`/nginx/proxy`, `/certificates`, `/users`, …). Wer die Adresse aus dem
Browser kopiert, hat oft eine davon dabei; die Anfragen gehören aber an die Grundadresse. Ein Eintrag mit `/` gilt nur,
wenn beide Teile hintereinander stehen (ein Pfad `/nginx` davor bleibt)."""


def strip_ui_path(path: str) -> str:
    """Schneidet den Pfad ab der ersten Seite aus `UI_PATHS` ab, ohne Schrägstrich am Ende. Ein Pfad davor bleibt (z. B.
    `/npm` hinter einem Reverse Proxy), ein Teil wie `users-verwaltung` zählt nicht."""
    parts = path.split("/")
    names = [part.lower() for part in parts]
    for index in range(len(parts)):
        for page in UI_PATHS:
            wanted = page.split("/")
            if names[index : index + len(wanted)] == wanted:
                return "/".join(parts[:index]).rstrip("/")
    return "/".join(parts).rstrip("/")


def normalize_url(raw: Any, *, strip_suffixes: tuple[str, ...] = ()) -> str | None:
    """`192.0.2.10` wird `http://192.0.2.10`, `http://npm.example/nginx/proxy` wird `http://npm.example`.

    `None` bei leer, `ValueError` bei offensichtlich unbrauchbar."""
    text = str(raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(text)
    path = strip_ui_path(re.sub("/{2,}", "/", parts.path))
    changed = True
    while changed:
        changed = False
        for suffix in strip_suffixes:
            if path.lower().endswith(suffix):
                path = path[: -len(suffix)].rstrip("/")
                changed = True
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _at_signs(text: str) -> int:
    """Zählt `@` auch in Formen, die `urlsplit` per NFKC zu `@` macht (Vollbreite, klein)."""
    return unicodedata.normalize("NFKC", text).count("@")


def shown_url(raw: Any, url: str) -> str | None:
    """Die Adresse für Leser, ohne `benutzer:passwort@`. Steht ein `@` der Eingabe nicht im Adressteil (etwa bei einem
    Passwort mit `/` oder `#`), lässt sich nicht sicher kürzen, dann `None`."""
    parts = urlsplit(url)
    if _at_signs(str(raw or "")) != _at_signs(parts.netloc):
        return None
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))


def npm_url(raw: Any) -> str | None:
    return normalize_url(raw, strip_suffixes=("/api",))


def npm_config(settings: dict[str, Any]) -> NpmConfig:
    """Ohne Passwortprüfung (die braucht den Tresor, siehe `service.py`)."""
    raw_url = settings.get("url")
    try:
        url = npm_url(raw_url)
    except ValueError as exc:
        # Mit `@` könnte die Eingabe ein Passwort enthalten, dann wird sie nicht zitiert.
        shown = "" if _at_signs(str(raw_url or "")) else f" „{exc}“"
        raise InvalidSetting(f"Die Adresse des Nginx Proxy Managers{shown} ist ungültig – bitte in den Einstellungen prüfen.") from exc
    identity = str(settings.get("identity") or "").strip()
    if url is None:
        raise NotConfigured(
            "Nginx Proxy Manager ist noch nicht eingerichtet. Adresse, E-Mail-Adresse und Passwort unter "
            f"{SETTINGS_HINT} eintragen."
        )
    login_type = settings.get("login_type", "npm")
    if login_type == "npmplus" and urlsplit(url).scheme != "https":
        raise InvalidSetting(NPMPLUS_HTTPS_HINT)
    if not identity:
        raise NotConfigured(f"Für den Nginx Proxy Manager fehlt noch die E-Mail-Adresse zum Anmelden ({SETTINGS_HINT}).")
    return NpmConfig(
        url=url,
        identity=identity,
        insecure_tls=bool(settings.get("tls_insecure_skip_verify", False)),
        notify_expiring=settings.get("notify_expiring", True) is not False,
        login_type=login_type,
    )
