"""Meldungen für gestoppte, fehlende und ständig neu startende Bots."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from nodvard_sdk import Notification, Severity

from ..watch import LIVE_HOST_STATUSES
from .host import tag_of


async def run_bot_watch(ctx: Any, store: Any, statuses: Any) -> dict[str, int]:
    path = Path(str(ctx.data_dir)) / "watch-bots.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    bots = await store.bots()
    state = {key: value for key, value in state.items() if key in bots and isinstance(value, dict)}
    checked = sent = 0
    now = time.time()
    for host in await ctx.hosts.list(tag=tag_of(await ctx.settings.get())):
        if host.os_family != "linux" or getattr(host.status, "value", host.status) not in LIVE_HOST_STATUSES:
            continue
        selected = {name: entry for name, entry in bots.items() if entry.get("host_id") == host.id}
        rows = await statuses.get(host, selected, fresh=True)
        for name, data in rows.items():
            checked += 1
            if data.get("error"):
                continue
            entry = state.setdefault(name, {})
            entry["state"] = data["state"]
            if data["state"] == "stopped" and selected[name].get("desired", {}).get("autostart", True):
                entry["down_streak"] = entry.get("down_streak", 0) + 1
            else:
                entry.update(down_streak=0, down_alerted=False)
            count = int(data.get("restart_count", 0))
            samples = [s for s in entry.get("restarts", []) if now - s[0] <= 600]
            if samples and count < samples[-1][1]:
                samples = []
                entry["loop_alerted"] = False
            samples.append([now, count])
            entry["restarts"] = samples
            loop = count - samples[0][1] >= 5
            if not loop:
                entry["loop_alerted"] = False
            events = [
                ("missing", data["state"] == "missing", "Container fehlt", "Der Container fehlt. Wähle „Reparieren“ auf der Bots-Seite."),
                ("down", entry["down_streak"] >= 2, "Bot läuft nicht", "Der Bot ist gestoppt. Du kannst ihn auf der Bots-Seite starten."),
                ("loop", loop, "Bot startet ständig neu", "Mindestens fünf Neustarts in zehn Minuten. Prüfe den Code des Bots."),
            ]
            for event, active, title, body in events:
                flag = f"{event}_alerted"
                if not active:
                    if event != "missing":
                        entry[flag] = False
                    continue
                if entry.get(flag) or await ctx.notify.would_suppress(host_id=host.id):
                    continue
                result = await ctx.notify.send(Notification(
                    title=f"{name}: {title}", body=body, severity=Severity.WARNING,
                    correlation_id=f"gameserver-bot-{event}:{name}",
                    payload={"host_id": host.id, "bot_id": name, "notification_type": f"gameserver.bot_{event}"},
                ))
                if not getattr(result, "suppressed", False):
                    entry[flag] = True
                sent += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    temporary.replace(path)
    return {"checked": checked, "notified": sent}


class BotWatchJob:
    id = "bots-watch"
    name = "Bot-Wächter"
    schedule = "*/5 * * * *"
    params: dict[str, Any] = {}
    enabled = True

    def __init__(self, ctx: Any, store: Any, statuses: Any) -> None:
        self._ctx, self._store, self._statuses = ctx, store, statuses

    async def handler(self, **_: Any) -> dict[str, int]:
        return await run_bot_watch(self._ctx, self._store, self._statuses)
