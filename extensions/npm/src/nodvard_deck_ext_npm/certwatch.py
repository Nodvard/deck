"""Stündliche Prüfung auf ablaufende Zertifikate, höchstens eine Meldung je Zertifikat und Tag."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import httpx
from nodvard_sdk import Notification, Severity
from nodvard_sdk.errors import NodvardError

from .client import CertificateLimitExceeded, NpmError
from .config import NotConfigured, npm_config, npm_url
from .widgets import date_text

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext

    from .service import NpmService

_log = logging.getLogger("nodvard_deck.ext.npm")

STATE_FILE = "cert-notified.json"
_MAX_LEGACY_STATE_CHARS = 1024 * 1024
_MAX_OWNER_CHARS = 4096
SCHEDULE = "20 * * * *"
PAGE_PATH = "/ext/npm/npm"
_watch_lock = asyncio.Lock()


def _instance_key(url: str) -> str:
    try:
        target = str(httpx.URL(url).copy_with(userinfo=b"")).rstrip("/")
    except (httpx.InvalidURL, ValueError):
        return ""
    return sha256(target.encode()).hexdigest()


def _bind_legacy_markers(path: Path, instance_key: str) -> str:
    owner = path.with_suffix(".instance")
    try:
        if not path.is_file():
            return ""
        with owner.open("x", encoding="ascii") as file:
            file.write(instance_key)
        return instance_key
    except FileExistsError:
        try:
            with owner.open(encoding="utf-8") as file:
                saved = file.read(_MAX_OWNER_CHARS + 1)
            if len(saved) > _MAX_OWNER_CHARS:
                return ""
            if saved.startswith("url:"):
                url = npm_url(saved.removeprefix("url:"))
                return _instance_key(url) if url else ""
            return saved
        except (OSError, ValueError):
            return ""
    except OSError:
        _log.warning("Alte Zertifikatsmarkierungen konnten keiner Instanz zugeordnet werden.")
        return ""


def _legacy_markers(path: Path, day: date, *, instance_key: str, legacy_key: str) -> set[str]:
    """Liest Tagesmarker, sofern sie zur geprüften Instanz gehören."""
    try:
        with path.open(encoding="utf-8") as file:
            content = file.read(_MAX_LEGACY_STATE_CHARS + 1)
        if len(content) > _MAX_LEGACY_STATE_CHARS:
            return set()
        data = json.loads(content)
    except (OSError, ValueError, RecursionError):
        return set()
    today = day.isoformat()
    markers = {key for key, value in data.items() if value == today} if isinstance(data, dict) else set()
    if not markers:
        return markers
    owner = _bind_legacy_markers(path, legacy_key)
    return markers if owner and owner == instance_key else set()


async def run_cert_watch(
    ctx: ExtensionContext, service: NpmService, *, now: datetime | None = None, legacy_key: str | None = None,
) -> dict[str, Any]:
    # Manuelle und geplante Läufe sollen die Zertifikate nacheinander prüfen.
    async with _watch_lock:
        settings = await ctx.settings.get()
        try:
            config = npm_config(settings)
        except NotConfigured:
            return {"checked": 0, "notified": 0, "skipped": "nicht eingerichtet"}
        if not config.notify_expiring:
            return {"checked": 0, "notified": 0, "skipped": "abgeschaltet"}
        moment = now or datetime.now(UTC)
        try:
            client = await service.npm_client(settings)
            certificates = await client.certificates(now=moment)
        except CertificateLimitExceeded as exc:
            raise NodvardError(str(exc)) from exc
        except (NotConfigured, NpmError) as exc:
            _log.warning("Zertifikatsprüfung übersprungen: %s", exc)
            return {"checked": 0, "notified": 0, "skipped": str(exc)}
        certificates.sort(key=lambda c: (c["days_left"] is None, c["days_left"] if c["days_left"] is not None else 0))
        instance_key = _instance_key(config.url)
        return await _notify_certificates(
            ctx, certificates, moment.date(), instance_key=instance_key,
            legacy_key=instance_key if legacy_key is None else legacy_key,
        )


async def _notify_certificates(
    ctx: ExtensionContext, certificates: list[dict[str, Any]], day: date, *,
    instance_key: str, legacy_key: str,
) -> dict[str, int]:
    path = Path(str(ctx.data_dir)) / STATE_FILE
    notified = await asyncio.to_thread(_legacy_markers, path, day, instance_key=instance_key, legacy_key=legacy_key)
    sent = 0
    for cert in certificates:
        if cert["status"] not in ("warn", "expired"):
            continue
        cert_id = str(cert["id"])
        if cert_id in notified:
            continue
        expired = cert["status"] == "expired"
        domains = ", ".join(cert["domains"]) or cert["name"]
        when = date_text(cert["expires_at"])
        body = (
            f"Das Zertifikat für {domains} ist am {when} abgelaufen – Besucher sehen eine Sicherheitswarnung."
            if expired
            else f"Das Zertifikat für {domains} läuft am {when} ab ({cert['days_text']})."
        )
        # NPM erneuert Let's-Encrypt-Zertifikate meist ~30 Tage vor Ablauf selbst; eine Meldung heißt, die Erneuerung klemmt.
        body += " Im Nginx Proxy Manager unter „SSL-Zertifikate“ erneuern, falls das nicht von selbst passiert."
        notification = Notification(
            title=f"Zertifikat {'abgelaufen' if expired else 'läuft bald ab'}: {cert['name']}",
            body=body,
            severity=Severity.CRITICAL if expired else Severity.WARNING,
            correlation_id=f"network-cert:{cert_id}",
            payload={"notification_type": "npm.certificate", "path": PAGE_PATH, "tags": ["lock"]},
        )
        if await ctx.notify.send_once_per_day(notification, day=day, key=f"{instance_key}:{cert_id}"):
            notified.add(cert_id)
            sent += 1
    return {"checked": len(certificates), "notified": sent}


class CertWatchJob:
    """`JobSpec` für `ctx.scheduler.register_job()`."""

    id = "cert-watch"
    name = "Zertifikats-Warnung (Nginx Proxy Manager)"
    schedule = SCHEDULE
    params: ClassVar[dict[str, Any]] = {}
    enabled = True

    def __init__(self, ctx: ExtensionContext, service: NpmService, *, configured_url: str | None) -> None:
        self._ctx = ctx
        self._service = service
        self._configured_key = _instance_key(configured_url) if configured_url else ""

    async def preserve_legacy(self) -> None:
        async with _watch_lock:
            path = Path(str(self._ctx.data_dir)) / STATE_FILE
            await asyncio.to_thread(_bind_legacy_markers, path, self._configured_key)

    async def settings_changed(self) -> None:
        await self.preserve_legacy()
        config = await self._service.npm_settings()
        self._configured_key = _instance_key(config.url) if config else ""

    async def handler(self, **_: Any) -> dict[str, Any]:
        return await run_cert_watch(self._ctx, self._service, legacy_key=self._configured_key)
