"""`settings.bots` lesen und ändern; jede Änderung läuft unter einer Sperre."""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from .commands import NAME_RE
from .templates import TEMPLATES


class BotStore:
    """`ctx.settings.set` ersetzt das ganze Objekt, darum liest und schreibt jede Änderung unter einer Sperre und lässt
    alle anderen Schlüssel unverändert."""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._lock = asyncio.Lock()
        self._operations: dict[str, asyncio.Lock] = {}

    def operation(self, name: str) -> asyncio.Lock:
        return self._operations.setdefault(name, asyncio.Lock())

    async def bots(self) -> dict[str, dict[str, Any]]:
        value = (await self._ctx.settings.get()).get("bots")
        return dict(value) if isinstance(value, dict) else {}

    @asynccontextmanager
    async def _edit_settings(self) -> AsyncIterator[dict[str, Any]]:
        async with self._lock:
            settings = dict(await self._ctx.settings.get())
            yield settings
            await self._ctx.settings.set(settings)

    async def update_settings(self, change: Any) -> Any:
        async with self._edit_settings() as settings:
            return change(settings)

    async def _change(self, change: Any) -> Any:
        def apply(settings: dict[str, Any]) -> Any:
            bots = dict(settings.get("bots") or {})
            result = change(bots)
            settings["bots"] = bots
            return result

        return await self.update_settings(apply)

    async def add(self, name: str, entry: dict[str, Any]) -> None:
        if not NAME_RE.match(name):
            raise ValueError(f"Ungültiger Bot-Name: {name!r}")

        def change(bots: dict[str, Any]) -> None:
            if name in bots:
                raise ValueError(f"Einen Bot „{name}“ gibt es schon.")
            bots[name] = {**entry, "created_at": int(time.time())}

        await self._change(change)

    async def remove(self, name: str) -> None:
        await self._change(lambda bots: bots.pop(name, None))

    async def update(self, name: str, values: dict[str, Any]) -> None:
        def change(bots: dict[str, Any]) -> None:
            if name not in bots:
                raise ValueError("Unbekannter Bot.")
            bots[name] = {**bots[name], **values}

        await self._change(change)

    async def secret_changed(self, label: str) -> bool:
        """Markiert den Bot, dessen Geheimnis sich im Tresor geändert hat, als „noch nicht angewendet“."""
        prefix, _, rest = label.partition(":")
        bot, _, name = rest.partition(":")
        if prefix != "bot-secret" or not NAME_RE.match(bot) or not name:
            return False

        def change(bots: dict[str, Any]) -> bool:
            entry = bots.get(bot)
            if not isinstance(entry, dict):
                return False
            names = entry.get("secret_names")
            names = list(names) if isinstance(names, list) else []
            template = TEMPLATES.get(entry.get("template"))
            for required in template.secret_names if template else ():
                if required not in names:
                    names.append(required)
            if name not in names:
                return False
            version = entry.get("secrets_version", 0)
            updated = {**entry, "secret_names": names, "secrets_version": (version if isinstance(version, int) else 0) + 1}
            if entry.get("secrets_missing"):
                confirmed = set(entry.get("confirmed_secret_names") or [])
                confirmed.add(name)
                if confirmed == set(names):
                    updated.pop("secrets_missing", None)
                    updated.pop("confirmed_secret_names", None)
                else:
                    updated["confirmed_secret_names"] = sorted(confirmed)
            bots[bot] = updated
            return True

        return await self._change(change)

    async def base_dir(self, host_id: str) -> str | None:
        hosts = (await self._ctx.settings.get()).get("bot_hosts")
        entry = hosts.get(host_id) if isinstance(hosts, dict) else None
        value = entry.get("base_dir") if isinstance(entry, dict) else None
        return value if isinstance(value, str) else None

    async def set_base_dir(self, host_id: str, path: str) -> None:
        async with self._edit_settings() as settings:
            hosts = dict(settings.get("bot_hosts") or {})
            hosts[host_id] = {"base_dir": path}
            settings["bot_hosts"] = hosts
