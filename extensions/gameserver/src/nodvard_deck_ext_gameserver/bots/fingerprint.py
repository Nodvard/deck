"""Fingerabdruck der Bot-Geheimnisse: Er zeigt, ob der Container noch die Werte aus dem Tresor kennt."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

from nodvard_sdk import SecretUnavailable

# Bot-Namen beginnen nie mit „-“, das Label stößt also mit keinem Geheimnis eines Bots zusammen.
KEY_LABEL = "bot-secret:-:fingerprint-key"


async def _key(ctx: Any, create: bool) -> bytes:
    try:
        handle = await ctx.secrets.get_handle(KEY_LABEL)
    except SecretUnavailable:
        if not create:
            raise
        try:
            handle = await ctx.secrets.create(
                label=KEY_LABEL, kind="generic", value=secrets.token_hex(32),
                description="Schlüssel der Bots-Seite für den Vergleich mit den angewendeten Geheimnissen.",
            )
        except Exception:  # noqa: BLE001 - eine gleichzeitige Anfrage hat ihn gerade angelegt
            handle = await ctx.secrets.get_handle(KEY_LABEL)
    async with ctx.vault_use(handle) as value:
        return str(value).encode()


async def fingerprint(ctx: Any, values: dict[str, str], *, create: bool = True) -> str:
    """HMAC über Namen und Werte; der Schlüssel liegt im Tresor, der Abdruck verrät so keinen Wert."""
    if not values:
        return ""
    mac = hmac.new(await _key(ctx, create), digestmod=hashlib.sha256)
    for name in sorted(values):
        for part in (name, values[name]):
            raw = part.encode()
            mac.update(len(raw).to_bytes(4, "big") + raw)
    return mac.hexdigest()


def matches(entry: dict[str, Any], current: str) -> bool:
    """Ohne Geheimnisse passt immer; sonst nur der beim Anwenden gemerkte Abdruck."""
    if not current:
        return True
    applied = entry.get("applied_secrets_fp")
    return isinstance(applied, str) and hmac.compare_digest(applied, current)
