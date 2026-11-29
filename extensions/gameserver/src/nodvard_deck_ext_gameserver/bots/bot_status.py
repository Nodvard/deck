"""Bot-Status mit einer gemeinsamen Docker-Abfrage je Server."""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

from ..watch import LIVE_HOST_STATUSES
from . import commands


class BotStatus:
    def __init__(self, ctx: Any, store: Any) -> None:
        self._ctx = ctx
        self._store = store
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def invalidate(self, bot_id: str) -> None:
        self._cache.pop(bot_id, None)

    async def get(self, host: Any, bots: dict[str, dict[str, Any]], *, fresh: bool = False, metrics: bool = False) -> dict[str, dict[str, Any]]:
        async with self._locks.setdefault(host.id, asyncio.Lock()):
            now = time.monotonic()
            cached = {name: self._cache.get(name) for name in bots}
            if not fresh and all(c and now - c[0] < (60 if c[1].get("error") else 20) and (not metrics or c[1].get("metrics")) for c in cached.values()):
                return {name: c[1] for name, c in cached.items() if c}
            if not bots:
                return {}
            try:
                if getattr(host.status, "value", host.status) not in LIVE_HOST_STATUSES:
                    raise ValueError("Server nicht erreichbar.")
                with self._ctx.exec.read_access(host, timeout_s=60):
                    data = await self._read(host, bots, metrics)
            except Exception:
                data = {name: {"state": "unknown", "error": "Der Bot-Status ließ sich nicht laden."} for name in bots}
            for name, value in data.items():
                self._cache[name] = (now, value)
            return data

    async def _run(self, host: Any, argv: list[str]) -> str:
        result = await self._ctx.exec.run_argv(host, argv, timeout_s=45)
        if result.exit_code:
            raise ValueError("Statusabfrage gescheitert.")
        return result.stdout

    async def _read(self, host: Any, bots: dict[str, dict[str, Any]], metrics: bool) -> dict[str, dict[str, Any]]:
        ids = (await self._run(host, commands.list_containers())).split()
        if any(not re.fullmatch(r"[a-f0-9]{12,64}", id_) for id_ in ids):
            raise ValueError("Ungültige Container-Kennung.")
        result = {name: {"state": "missing", "restart_count": 0, "error": None, "metrics": metrics} for name in bots}
        if ids:
            for line in (await self._run(host, commands.inspect_containers(ids))).splitlines():
                row = json.loads(line)
                name = row.get("bot")
                if name not in bots or row.get("name") != "/" + commands.container_name(name):
                    continue
                result[name] = {
                    "state": "running" if row["state"] == "running" else "stopped",
                    "restart_count": int(row["restart_count"]), "started_at": row["started_at"],
                    "spec_hash": row.get("spec"), "error": None, "metrics": metrics,
                }
        if metrics:
            running = [commands.container_name(n) for n, row in result.items() if row["state"] == "running"]
            if running:
                try:
                    for line in (await self._run(host, commands.stats_containers(running))).splitlines():
                        row = json.loads(line)
                        name = row.get("Name", "").removeprefix("nodvard-bot-")
                        if name in result:
                            result[name].update(cpu=row.get("CPUPerc"), memory=row.get("MemUsage"))
                except Exception:
                    for row in result.values():
                        row["metrics_error"] = "Die Auslastung ließ sich nicht laden."
            base = await self._store.base_dir(host.id)
            if commands.base_problem(base) is None:
                paths = {f"{base}/{n}/data": n for n in bots if commands.NAME_RE.fullmatch(n)}
                if paths:
                    try:
                        for line in (await self._run(host, commands.data_sizes(list(paths)))).splitlines():
                            size, path = line.split("\t", 1)
                            if path in paths:
                                result[paths[path]]["data_bytes"] = int(size) * 1024
                    except Exception:
                        pass
        return result
