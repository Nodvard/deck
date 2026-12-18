"""Updates über die Pelican-Client-API."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from uuid import uuid4

import httpx
from sqlalchemy import Text, cast, delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..core import release_signing, updates, vault
from ..db.session import release_connection, session_scope
from ..models import Secret, Setting
from . import audit
from . import settings as settings_service
from .update_helper import HelperRefused, _lock

CONFIG_KEY = "system.pelican.connection"
PENDING_KEY = "system.pelican.pending"
RESULT_KEY = "system.pelican.result"
IMAGE = f"ghcr.io/{updates.PELICAN_REPOSITORY}"
TIMEOUT_S = 10
RESTART_TIMEOUT_S = 30 * 60
MAX_BODY_BYTES = 64 * 1024
UNDECODABLE = "Could not decode to UTF-8"  # Meldung von sqlite3 für Text, der kein gültiges UTF-8 ist
BOOT_ID = str(uuid4())
# Antworten, nach denen das Panel sicher nichts ausgeführt hat.
REFUSALS = {400: "Anfrage ungültig", 401: "Client-API-Schlüssel abgelehnt", 403: "Berechtigung fehlt",
            404: "Server nicht gefunden", 409: "Server ist gesperrt oder gerade nicht bereit", 422: "Anfrage ungültig",
            429: "zu viele Anfragen"}
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def detected() -> bool:
    return (os.environ.get("NODVARD_DECK_PELICAN") == "1" or bool(os.environ.get("P_SERVER_UUID"))
            or os.environ.get("NODVARD_DECK_HOSTING") == "pelican")


def server_uuid() -> str:
    value = os.environ.get("P_SERVER_UUID", "")
    if not _UUID.fullmatch(value):
        raise HelperRefused(409, "pelican_uuid_missing", "Die Server-UUID von Wings fehlt. Starte Deck im Panel neu.")
    return value.lower()


def panel_url(value: str) -> str:
    try:
        url = httpx.URL(value)
        valid = (url.scheme == "https" and url.host and not url.userinfo and url.path in ("", "/")
                 and not url.query and not url.fragment and not any(ord(c) < 33 for c in value))
    except (httpx.InvalidURL, ValueError):
        valid = False
    if not valid:
        raise HelperRefused(422, "pelican_panel_url", "Gib die HTTPS-Adresse des Panels ohne Pfad und Zugangsdaten ein.")
    return str(url).rstrip("/")


async def is_connection_secret(session: AsyncSession, secret_id: str) -> bool:
    config = await settings_service.get_global(session, CONFIG_KEY)
    return isinstance(config, dict) and config.get("secret_id") == secret_id


async def configure(session: AsyncSession, settings: Settings, *, panel: str, api_key: str, user_id: str) -> dict:
    async with _lock("pelican_request"):
        if not detected():
            raise HelperRefused(409, "pelican_missing", "Diese Installation läuft nicht unter Pelican.")
        panel = panel_url(panel)
        if not re.fullmatch(r"[A-Za-z0-9_.-]{16,512}", api_key):
            raise HelperRefused(422, "pelican_api_key", "Der Client-API-Schlüssel ist ungültig.")
        config = await settings_service.get_global(session, CONFIG_KEY, {})
        keyring = await asyncio.to_thread(vault.load_keyring, settings)
        secret = await session.get(Secret, config.get("secret_id")) if config.get("secret_id") else None
        if secret is None:
            secret = await vault.create_secret(session, keyring, label=f"Pelican-Updates ({uuid4()})", kind="api_token",
                                               plaintext=api_key, created_by_user_id=user_id)
        else:
            await vault.replace_secret_value(session, keyring, secret.id, api_key)
        await settings_service.set_global(session, CONFIG_KEY, {"panel": panel, "secret_id": secret.id})
        await session.commit()
        return {"panel": panel, "configured": True}


def approved(settings: Settings, result: dict) -> bool:
    cached = updates.load_cache(settings.data_dir)
    if cached.get("repository") != updates.PELICAN_REPOSITORY or cached.get("latest") != result.get("latest"):
        return False
    found = updates._usable_grant(cached, result.get("latest"), result.get("latest_digest"), time.time(),
                                  updates.PELICAN_REPOSITORY)
    return found is not None and release_signing.verify(found["grant"], found["sig"])


async def status_view(session: AsyncSession, settings: Settings, result: dict) -> dict:
    await _record_result(session, settings)
    config = await settings_service.get_global(session, CONFIG_KEY, {})
    secret = await session.get(Secret, config.get("secret_id")) if config.get("secret_id") else None
    result["approved"] = approved(settings, result)
    result["approved_key"] = result.get("approved_key") if result["approved"] else None
    pending = await settings_service.get_global(session, PENDING_KEY)
    result["pelican"] = {
        "configured": secret is not None, "panel": config.get("panel"),
        "pending": bool(pending),
        "pending_id": pending.get("id") if isinstance(pending, dict) else None,
        "last_result": await settings_service.get_global(session, RESULT_KEY),
    }
    return result


def _client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, trust_env=False,
                             transport=transport,
                             headers={"Accept": "application/json", "Accept-Encoding": "identity",
                                      "User-Agent": updates.USER_AGENT})


async def _api(client: httpx.AsyncClient, method: str, url: str, api_key: str, *, restart: bool = False) -> dict:
    try:
        async with asyncio.timeout(TIMEOUT_S):
            async with client.stream(method, url, headers={"Authorization": f"Bearer {api_key}"},
                                     **({"json": {"signal": "restart"}} if restart else {})) as response:
                status = response.status_code
                if status != (204 if restart else 200):
                    if status in REFUSALS:
                        raise HelperRefused(502, "pelican_api_failed", f"Pelican hat die Anfrage abgelehnt: {REFUSALS[status]}.")
                    if restart:
                        # Ein Proxy vor dem Panel meldet 5xx auch dann, wenn der Neustart schon ausgelöst ist.
                        raise HelperRefused(
                            502, "pelican_restart_unclear",
                            f"Das Panel antwortet mit HTTP {status}. Der Neustart kann trotzdem laufen. Prüfe den Server im Panel.")
                    if 300 <= status < 400:
                        raise HelperRefused(502, "pelican_redirect",
                                            "Das Panel leitet die Anfrage weiter. Prüfe die HTTPS-Adresse des Panels.")
                    raise HelperRefused(502, "pelican_api_failed",
                                        f"Das Panel antwortet mit HTTP {status}. Prüfe den Server im Panel.")
                if restart:
                    return {}
                if response.headers.get("content-encoding", "").lower() not in ("", "identity"):
                    raise ValueError
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > MAX_BODY_BYTES:
                        raise ValueError
                data = json.loads(raw)
                if not isinstance(data, dict) or not isinstance(data.get("attributes"), dict):
                    raise TypeError
                return data["attributes"]
    except (httpx.HTTPError, TimeoutError) as exc:
        # Ohne Verbindung hat das Panel nichts erhalten.
        connected = not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
        if connected and isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            raise HelperRefused(502, "pelican_timeout", "Pelican antwortet nicht rechtzeitig. Prüfe den Server im Panel.") from None
        if connected and restart:
            raise HelperRefused(502, "pelican_restart_unclear", "Die Verbindung zum Panel ist abgebrochen. Der Neustart kann "
                                "trotzdem laufen. Prüfe den Server im Panel.") from None
        raise HelperRefused(502, "pelican_connection", "Pelican ist nicht erreichbar. Prüfe Panel-Adresse und TLS-Zertifikat.") from None
    except (ValueError, TypeError, RecursionError):
        raise HelperRefused(502, "pelican_response", "Pelican hat eine ungültige Antwort gesendet.") from None


async def apply(session: AsyncSession, settings: Settings, *, version: str) -> dict:
    from . import update_check

    async with _lock("pelican_request"):
        if not detected():
            raise HelperRefused(409, "pelican_missing", "Diese Installation läuft nicht unter Pelican.")
        uuid = server_uuid()
        config = await settings_service.get_global(session, CONFIG_KEY, {})
        secret = await session.get(Secret, config.get("secret_id")) if config.get("secret_id") else None
        if secret is None:
            raise HelperRefused(409, "pelican_key_missing", "Kein Client-API-Schlüssel hinterlegt. Hinterlege ihn unter "
                                "Pelican-Zugang oder starte den Server mit dem freigegebenen Abbild von Hand im Panel neu.")
        panel = panel_url(config.get("panel", ""))
        if await settings_service.get_global(session, PENDING_KEY):
            raise HelperRefused(409, "request_pending", "Ein Pelican-Neustart ist bereits angefordert. Prüfe den Server im Panel.")
        cached = await update_check.check_now(session, settings)
        if (cached.get("source") != "live" or not cached.get("available") or cached.get("latest") != version
                or not cached.get("approved") or not cached.get("official_image")):
            raise HelperRefused(409, "not_released", "Keine aktuelle signierte Freigabe für diese Version. Suche erneut nach Updates.")
        keyring = await asyncio.to_thread(vault.load_keyring, settings)
        handle = vault.SecretHandle(secret.id, secret.label, secret.kind)
        async with (
            vault.vault_use(session, keyring, handle, actor_type="system", actor_id="pelican-updates") as api_key,
            _client() as client,
        ):
            await release_connection(session)
            url = f"{panel}/api/client/servers/{uuid}"
            server = await _api(client, "GET", url, api_key)
            if server.get("uuid") != uuid:
                raise HelperRefused(409, "pelican_server_mismatch", "Die Serverzuordnung im Panel stimmt nicht. Prüfe die Panel-Adresse.")
            image_ref = f"{IMAGE}@{cached['latest_digest']}"
            if server.get("docker_image") != image_ref:
                raise HelperRefused(409, "pelican_image_pinned",
                                    f"Wähle im Panel für diesen Server das freigegebene Abbild {image_ref}.")
            await _check_stable(settings, cached)
            entry = {"id": str(uuid4()), "from": cached["current"], "to": version, "at": int(time.time()),
                     "boot_id": BOOT_ID, "monotonic_at": int(time.monotonic())}
            await settings_service.set_global(session, PENDING_KEY, entry)
            await audit.log(session, actor_type="system", actor_id="pelican-updates", action="system.update.requested",
                            outcome="success", target_type="system", target_id=entry["id"],
                            detail={"from": entry["from"], "to": version, "via": "pelican"})
            await session.commit()
            try:
                await _api(client, "POST", url + "/power", api_key, restart=True)
            except HelperRefused as exc:
                # Abgelehnt oder gar nicht angekommen: Der Auftrag fällt weg, ein neuer Versuch geht sofort.
                if exc.code in ("pelican_api_failed", "pelican_connection"):
                    await settings_service.set_global(session, PENDING_KEY, None)
                    await session.commit()
                else:
                    exc.request_id = entry["id"]
                raise
        return {"request_id": entry["id"], "action": "update", "from": entry["from"], "to": version,
                "digest": cached["latest_digest"], "signed": True}


async def _check_stable(settings: Settings, cached: dict) -> None:
    try:
        async with asyncio.timeout(updates.TOTAL_TIMEOUT_S), updates._make_client() as client:
            token = await updates._token(client, updates.PELICAN_REPOSITORY)
            raw = await updates._manifest(client, token, "stable", updates.PELICAN_REPOSITORY)
            matches = raw is not None and "sha256:" + hashlib.sha256(raw).hexdigest() == cached["latest_digest"]
    except (httpx.HTTPError, updates.CheckFailed, TimeoutError):
        matches = False
    if not matches or not approved(settings, cached):
        raise HelperRefused(409, "pelican_stable_changed", "Das stable-Abbild passt nicht zur signierten Freigabe. Suche später erneut.")


async def record_result(settings: Settings) -> None:
    if not detected():
        return
    async with _lock("pelican_request"), session_scope() as session:
        await _record_result(session, settings)


async def _record_result(session: AsyncSession, settings: Settings) -> None:
    key = (Setting.key == PENDING_KEY, Setting.scope == "global", Setting.user_id == "")
    raw = cast(Setting.value, Text)
    try:
        stored = (await session.execute(select(raw).where(*key))).scalar_one_or_none()
    except OperationalError as exc:
        # Eine eingespielte Sicherung kann einen Eintrag enthalten, den SQLite nicht als UTF-8 lesen kann. Er darf den
        # Start nicht aufhalten. Jeder andere Datenbankfehler (gesperrt, Ein-/Ausgabe) lässt den Eintrag stehen.
        if UNDECODABLE not in str(exc.orig):
            raise
        await session.rollback()
        claimed = await session.execute(delete(Setting).where(*key).execution_options(synchronize_session=False))
        if claimed.rowcount:
            await audit.log(session, actor_type="system", actor_id="pelican-updates", action="system.update.failed",
                            outcome="failure", target_type="system", reason="pelican_pending_invalid")
        return
    if stored is None:
        return
    try:
        wrapped = json.loads(stored)
    except (ValueError, RecursionError):
        wrapped = None
    if wrapped == {"value": None}:
        return
    entry = wrapped.get("value") if isinstance(wrapped, dict) else None
    valid = (
        isinstance(entry, dict)
        and isinstance(entry.get("id"), str) and _UUID.fullmatch(entry["id"]) is not None
        and isinstance(entry.get("boot_id"), str) and _UUID.fullmatch(entry["boot_id"]) is not None
        and updates.is_version(entry.get("from")) and updates.is_version(entry.get("to"))
        and type(entry.get("at")) is int and entry["at"] >= 0
        and ("monotonic_at" not in entry or type(entry["monotonic_at"]) is int and entry["monotonic_at"] >= 0)
    )
    if valid and entry["boot_id"] == BOOT_ID:
        if "monotonic_at" in entry:
            waiting = 0 <= int(time.monotonic()) - entry["monotonic_at"] < RESTART_TIMEOUT_S
        else:
            waiting = int(time.time()) - entry["at"] < RESTART_TIMEOUT_S
        if waiting:
            return
    # Nur die Abfrage, die genau diesen Eintrag übernimmt, darf das Ergebnis schreiben.
    claimed = await session.execute(delete(Setting).where(*key, raw == stored).execution_options(synchronize_session=False))
    if not claimed.rowcount:
        return
    if not valid:
        await audit.log(session, actor_type="system", actor_id="pelican-updates", action="system.update.failed",
                        outcome="failure", target_type="system", reason="pelican_pending_invalid")
        return
    current = updates.running_version(settings)
    success = entry["boot_id"] != BOOT_ID and current == entry["to"]
    result = {"request_id": entry["id"], "from": entry["from"], "to": entry["to"], "current": current, "success": success}
    await audit.log(session, actor_type="system", actor_id="pelican-updates", action="system.update.applied" if success
                    else "system.update.failed", outcome="success" if success else "failure", target_type="system",
                    target_id=entry["id"], detail=result)
    await settings_service.set_global(session, RESULT_KEY, result)
