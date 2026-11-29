"""Docker-Ereignisse eines Servers lesen (docker events), nur mit den Feldern, die die Seite zeigt."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, HTTPException, status

TIMEOUT_S = 30
MAX_EVENTS = 1000
MAX_TEXT = 255
# Nur Ereignisse, die jemand sehen will; die exec_* der Healthchecks kämen sonst zu Hunderten.
EVENTS: dict[str, tuple[str, ...]] = {
    "container": ("create", "start", "stop", "die", "kill", "oom", "restart", "destroy", "pause", "unpause", "health_status",
                  "rename", "update"),
    "image": ("pull", "delete", "tag", "untag", "load", "import"),
    "network": ("create", "destroy", "connect", "disconnect"),
    "volume": ("create", "destroy"),
}
HOURS = (1, 24, 168)


class EventsProblem(Exception):
    """Docker ließ sich nicht befragen; der Text ist für die Seite bestimmt."""


def cmd_events(hours: int) -> list[str]:
    """Ohne Filter, damit das älteste Ereignis zeigt, wie weit Dockers Speicher zurückreicht; die Zeiten rechnet die
    Docker-CLI auf dem Server aus (`0s` = jetzt), eine abweichende Uhr des Dashboards hält den Aufruf nicht offen."""
    if hours not in HOURS:
        raise ValueError("hours")
    return ["docker", "events", "--since", f"{hours}h", "--until", "0s", "--format", "{{json .}}"]

def _text(value: Any) -> str | None:
    if not isinstance(value, str) or not value or not value.isprintable():
        return None
    return value[:MAX_TEXT]


def _short(value: Any) -> str | None:
    text = _text(value)
    return text.removeprefix("sha256:")[:12] if text else None


def _exit_code(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _name(kind: str, action: str, actor: dict[str, Any], attrs: dict[str, Any]) -> str | None:
    """Volumes heißen wie ihre ID, beim Holen nennt die ID den ganzen Image-Namen, sonst kürzt sich eine `sha256:`-ID."""
    if kind == "volume" or (kind == "image" and action == "pull"):
        return _text(actor.get("ID")) or _text(attrs.get("name"))
    name = _text(attrs.get("name"))
    if name and name.startswith("sha256:"):
        return _short(name)
    return name or _short(actor.get("ID"))


def _nano(raw: dict[str, Any]) -> int:
    nano = raw.get("timeNano")
    return nano if isinstance(nano, int) else raw["time"] * 10**9


def parse_events(text: str) -> dict[str, Any]:
    """Zeilen von `docker events --format '{{json .}}'` -> Ereignisse, neueste zuerst, und die Zeit des ältesten
    überhaupt (`oldest`); Labels der Container bleiben draußen."""
    raw_events = []
    for line in text.splitlines():
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if isinstance(raw, dict) and isinstance(raw.get("time"), int):
            raw_events.append(raw)
    names = {}
    for raw in raw_events:
        actor = raw.get("Actor") if isinstance(raw.get("Actor"), dict) else {}
        attrs = actor.get("Attributes") if isinstance(actor.get("Attributes"), dict) else {}
        if raw.get("Type") == "container" and _text(actor.get("ID")) and _text(attrs.get("name")):
            names[actor["ID"]] = attrs["name"]
    events = []
    for raw in sorted(raw_events, key=_nano, reverse=True):
        kind, action = raw.get("Type"), raw.get("Action")
        if kind not in EVENTS or not isinstance(action, str):
            continue
        base, _, detail = action.partition(":")
        if base not in EVENTS[kind]:
            continue
        actor = raw.get("Actor") if isinstance(raw.get("Actor"), dict) else {}
        attrs = actor.get("Attributes") if isinstance(actor.get("Attributes"), dict) else {}
        event: dict[str, Any] = {"time": raw["time"], "type": kind, "action": base, "name": _name(kind, base, actor, attrs)}
        if kind == "container":
            event["image"] = _text(attrs.get("image"))
            event["stack"] = _text(attrs.get("com.docker.compose.project"))
            if base == "die":
                event["exit_code"] = _exit_code(attrs.get("exitCode"))
            if base == "kill":
                event["signal"] = _text(attrs.get("signal"))
            if base == "health_status":
                event["health"] = _text(detail.strip())
        elif kind == "network" and base in ("connect", "disconnect"):
            container = attrs.get("container")
            event["network"] = event["name"]
            event["name"] = _text(names.get(container)) or _short(container)
        events.append(event)
    oldest = min((raw["time"] for raw in raw_events), default=None)
    return {"events": events[:MAX_EVENTS], "oldest": oldest}

async def read_events(ctx: Any, host: Any, hours: int) -> dict[str, Any]:
    try:
        result = await ctx.exec.run_argv(host, cmd_events(hours), timeout_s=TIMEOUT_S)
    except Exception as exc:
        if type(exc) is TimeoutError:
            raise EventsProblem(f"Docker hat nach {TIMEOUT_S} Sekunden nicht geantwortet.") from exc
        raise EventsProblem(f"Server nicht erreichbar: {str(exc) or type(exc).__name__}") from exc
    if result.exit_code != 0:
        text = result.stderr or ""
        if "cannot connect to the docker daemon" in text.lower() or "permission denied while trying to connect" in text.lower():
            raise EventsProblem("Docker läuft auf dem Server nicht, oder der Zugang darf Docker nicht benutzen (Gruppe docker).")
        line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        raise EventsProblem(f"Docker meldet: {line[:300] or f'Exit-Code {result.exit_code}'}")
    return parse_events(result.stdout)

def event_routes(ctx: Any, docker_host: Callable[[str], Awaitable[Any]]) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/hosts/{host_id}/events",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}} for code in (422, 502)},
    )
    async def list_events(host_id: str, hours: int = 24) -> dict:
        """Docker-Ereignisse der letzten Stunden (1, 24 oder 168), neueste zuerst, dazu `oldest`: so weit reicht Dockers Speicher."""
        if hours not in HOURS:
            raise HTTPException(status_code=422, detail="hours: 1, 24 oder 168.")
        host = await docker_host(host_id)
        try:
            found = await read_events(ctx, host, hours)
        except EventsProblem as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
        return {"host_id": host_id, "hours": hours, **found}

    return router
