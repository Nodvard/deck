"""Bots im Gameserver-Modul: eigene Seite „Bots“, Routen und Anlegen über das Aktions-Gate."""
from __future__ import annotations

from http import HTTPStatus
from typing import Annotated, Any
from typing import Literal
from uuid import UUID

from contextlib import AsyncExitStack, aclosing

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi import status as http_status
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from nodvard_sdk import (
    REQUEST_WAIT_S,
    ActionRequest,
    Actor,
    ExtensionContext,
    PageSpec,
    Risk,
)
from nodvard_sdk.errors import error_message
from pydantic import BaseModel, ConfigDict, Field

from . import commands
from .bot_status import BotStatus
from .discovery import find_bots
from .executor import ACTIONS, CREATE, BotActionExecutor, create_spec, desired_spec, operation_specs, secret_names, secrets_missing, secrets_unconfirmed, validate_request
from .files import BotFiles
from .fingerprint import fingerprint as secrets_fingerprint, matches
from .host import HostProblem, ProbeProblem, check_host, probe, tag_of
from .logs import BUSY, CHANGED, MAX_STREAMS_PER_BOT, LogRefused, Redactor, check_applied, encode, events, read_secrets, read_target
from .shell import BotShell
from .store import BotStore
from .templates import TEMPLATES
from .watch import BotWatchJob

__all__ = ["BotStore", "setup_bots"]

_CorrelationId = Annotated[UUID | None, Header(alias="X-Action-Correlation-ID")]


def _responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    return {code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}} for code in codes}


class _CreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    template: str
    host_id: str
    memory_mb: int = commands.DEFAULT_MEMORY_MB
    cpus: float = commands.DEFAULT_CPUS
    autostart: bool = True


class _DesiredIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    memory_mb: int
    cpus: float
    autostart: bool


class _DeleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    remove_data: bool
    creation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class _ImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    names: list[str]


async def setup_bots(ctx: ExtensionContext, store: BotStore) -> None:
    statuses = BotStatus(ctx, store)
    ctx.capabilities.provide(BotActionExecutor(ctx, store, statuses))
    ctx.capabilities.provide(BotShell(ctx, store))
    ctx.capabilities.provide(BotFiles(ctx, store))
    ctx.actions.register(create_spec())
    for spec in operation_specs():
        ctx.actions.register(spec)
    await ctx.scheduler.register_job(BotWatchJob(ctx, store, statuses))

    async def _bot_hosts() -> list[Any]:
        hosts = await ctx.hosts.list(tag=tag_of(await ctx.settings.get()))
        return [h for h in hosts if h.os_family == "linux"]

    async def _bot_host_or_404(host_id: str) -> Any:
        """Nur getaggte Linux-Hosts: Sonst liefe ein Betrachter per SSH Befehle auf beliebigen Hosts."""
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Unbekannter Bot-Server.")
        try:
            check_host(host, tag_of(await ctx.settings.get()))
        except HostProblem as exc:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        return host

    read = APIRouter()
    act = APIRouter()
    open_logs: dict[str, int] = {}

    def _secrets_applied(entry: dict[str, Any]) -> bool:
        return entry.get("secrets_version", 0) == entry.get("applied_secrets_version", 0) and not secrets_missing(entry)

    async def _secrets_changed(name: str, entry: dict[str, Any]) -> bool:
        """Weicht der Tresor vom angewendeten Abdruck ab? Fängt auch Änderungen, deren Hinweis das Modul verpasst hat."""
        if not isinstance(entry.get("applied_secrets_fp"), str) or secrets_missing(entry):
            return False
        try:
            current = await secrets_fingerprint(ctx, await read_secrets(ctx, name, entry), create=False)
        except Exception:  # noqa: BLE001 - im Zweifel bietet die Karte „Anwenden“ an
            return True
        return not matches(entry, current)

    @read.get("/bots")
    async def list_bots() -> dict[str, Any]:
        hosts = {h.id: h for h in await _bot_hosts()}
        entries = await store.bots()
        rows = {}
        for host in hosts.values():
            selected = {name: entry for name, entry in entries.items() if entry.get("host_id") == host.id}
            rows.update(await statuses.get(host, selected, metrics=True))
        bots = []
        for name, entry in sorted(entries.items()):
            host = hosts.get(entry.get("host_id"))
            try:
                desired_hash = desired_spec(entry, "/home/user/nodvard-bots").spec_hash()
            except (KeyError, TypeError, ValueError):
                desired_hash = None
            current = rows.get(name, {"state": "unknown", "error": "Der Server ist nicht mehr als Bot-Server markiert."})
            changed = await _secrets_changed(name, entry)
            bots.append({
                "name": name,
                "host_id": entry.get("host_id"),
                "host_name": (host.display_name or host.name) if host else None,
                "template": entry.get("template"),
                "state": entry.get("state"),
                "desired": entry.get("desired") or {},
                "status": current,
                "pending": (
                    desired_hash != entry.get("applied_hash") or entry.get("secrets_version", 0) != entry.get("applied_secrets_version", 0)
                    or secrets_unconfirmed(entry) or changed
                ),
                "drifted": bool(current.get("spec_hash") and current["spec_hash"] != entry.get("applied_hash")),
                "secrets_missing": secrets_missing(entry),
                "secrets_unconfirmed": secrets_unconfirmed(entry),
                "secrets_changed": changed,
            })
        return {
            "bots": bots,
            "hosts": [{"host_id": h.id, "name": h.display_name or h.name} for h in hosts.values()],
            "templates": [{"id": t.id, "label": t.label, "description": t.description} for t in TEMPLATES.values()],
            "tag": tag_of(await ctx.settings.get()),
            "limits": {"memory_mb": commands.MEMORY_MB, "cpus": commands.CPUS},
        }

    @act.post("/bots/hosts/{host_id}/check", responses=_responses(404))
    async def check_bot_host(host_id: str) -> dict[str, Any]:
        """Prüft lesend, ob der Server Bots tragen kann."""
        host = await _bot_host_or_404(host_id)
        try:
            with ctx.exec.read_access(host, timeout_s=45):
                found = await probe(ctx, host)
        except ProbeProblem as exc:
            return {"ok": False, "reason": exc.reason}
        except HostProblem as exc:
            return {"ok": False, "reason": error_message(exc, "Der Bot-Server ließ sich nicht prüfen.")}
        return {"ok": True, "docker_version": found.docker_version}

    @act.post("/bots", status_code=http_status.HTTP_202_ACCEPTED, responses=_responses(404, 409, 422))
    async def create_bot(
        payload: _CreateIn, correlation_id: _CorrelationId = None, actor: Actor = Depends(ctx.api.current_actor),
    ) -> dict[str, Any]:
        body = payload.model_dump()
        try:
            validate_request(body)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        host = await _bot_host_or_404(payload.host_id)
        if payload.name in await store.bots():
            raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=f"Einen Bot „{payload.name}“ gibt es schon.")
        decision = await ctx.actions.propose(
            ActionRequest(
                action_type=CREATE, host_ref=host.id,
                payload={k: v for k, v in body.items() if k != "host_id"},
                risk=Risk.MEDIUM, proposed_by=actor, correlation_id=str(correlation_id) if correlation_id else None,
                reason=f"Bot „{payload.name}“ über die Bots-Seite anlegen.",
            ),
            wait_s=REQUEST_WAIT_S,
        )
        return {"action_id": decision.action_id, "status": decision.status.value, "risk": Risk.MEDIUM.value}

    async def _bot_or_404(bot_id: str) -> tuple[dict[str, Any], Any]:
        entry = (await store.bots()).get(bot_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Unbekannter Bot.")
        return entry, await _bot_host_or_404(entry["host_id"])

    @act.put("/bots/{bot_id}/config", responses=_responses(404, 422))
    async def configure_bot(bot_id: str, payload: _DesiredIn) -> dict[str, Any]:
        await _bot_or_404(bot_id)
        async with store.operation(bot_id):
            entry, _ = await _bot_or_404(bot_id)
            try:
                validate_request({"name": bot_id, "template": entry["template"], **payload.model_dump()})
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            await store.update(bot_id, {"desired": payload.model_dump()})
        return {"desired": payload.model_dump(), "pending": True}

    @act.get("/bots/{bot_id}/deletion", responses=_responses(404))
    async def deletion_details(bot_id: str) -> dict[str, Any]:
        entry, _ = await _bot_or_404(bot_id)
        return {"secret_names": secret_names(entry), "remove_data": False}

    async def _propose(
        bot_id: str, action: str, actor: Actor, correlation_id: UUID | None, deletion: _DeleteIn | None = None,
    ) -> dict[str, Any]:
        entry, host = await _bot_or_404(bot_id)
        label, risk = ACTIONS[action]
        payload: dict[str, Any] = {"bot_id": bot_id}
        reason = f"{label}: „{bot_id}“ über die Bots-Seite."
        if deletion is not None:
            payload.update(deletion.model_dump(exclude_none=True))
            names = secret_names(entry)
            reason += f" Geheimnisse: {', '.join(names) or 'keine'}. Code und Daten " + ("löschen." if deletion.remove_data else "behalten.")
        decision = await ctx.actions.propose(ActionRequest(
            action_type=f"gameserver.bot_{action}", host_ref=host.id, payload=payload, risk=risk,
            proposed_by=actor, reason=reason, correlation_id=str(correlation_id) if correlation_id else None,
        ), wait_s=REQUEST_WAIT_S)
        return {"action_id": decision.action_id, "status": decision.status.value, "risk": risk.value}

    @act.post("/bots/{bot_id}/delete", status_code=202, responses=_responses(404, 422))
    async def delete_bot(
        bot_id: str, payload: _DeleteIn, correlation_id: _CorrelationId = None,
        actor: Actor = Depends(ctx.api.current_actor),
    ) -> dict[str, Any]:
        return await _propose(bot_id, "delete", actor, correlation_id, payload)

    @act.post("/bots/{bot_id}/{action}", status_code=202, responses=_responses(404, 422))
    async def operate_bot(
        bot_id: str, action: Literal["start", "stop", "restart", "apply"], correlation_id: _CorrelationId = None,
        actor: Actor = Depends(ctx.api.current_actor),
    ) -> dict[str, Any]:
        return await _propose(bot_id, action, actor, correlation_id)

    @act.post("/bots/hosts/{host_id}/search", responses=_responses(404, 422))
    async def search_bots(host_id: str, missing_base_ok: bool = False) -> dict[str, Any]:
        host = await _bot_host_or_404(host_id)
        try:
            with ctx.exec.read_access(host, timeout_s=60):
                return {"found": await find_bots(ctx, store, host, missing_base_ok=missing_base_ok)}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @act.post("/bots/hosts/{host_id}/import", responses=_responses(404, 409, 422))
    async def import_bots(host_id: str, payload: _ImportIn) -> dict[str, Any]:
        host = await _bot_host_or_404(host_id)
        try:
            with ctx.exec.read_access(host, timeout_s=60):
                found = {item["name"]: item for item in await find_bots(ctx, store, host)}
            if not payload.names or any(name not in found or not found[name]["complete"] for name in payload.names):
                raise ValueError("Wähle vollständige, noch nicht eingetragene Bots aus der Suche.")
            def save(settings: dict[str, Any]) -> None:
                bots = dict(settings.get("bots") or {})
                hosts = dict(settings.get("bot_hosts") or {})
                for name in payload.names:
                    if name in bots:
                        raise ValueError("Ein Bot aus der Suche wurde bereits eingetragen.")
                    bots[name] = found[name]["entry"]
                hosts[host.id] = {"base_dir": found[payload.names[0]]["base_dir"]}
                settings.update(bots=bots, bot_hosts=hosts)
            await store.update_settings(save)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"imported": payload.names}

    @act.get(
        "/bots/hosts/{host_id}/{bot_id}/logs", response_class=StreamingResponse,
        responses={**_responses(404, 409, 502), 200: {
            "description": "Zeilen des Live-Logs, je Zeile ein JSON-Objekt mit `line`, `note` oder `end`.",
            "content": {"application/x-ndjson": {"schema": {"type": "string"}}},
        }},
    )
    async def bot_logs(host_id: str, bot_id: str, watch: Any = Depends(ctx.api.access_watch("hosts.execute"))) -> StreamingResponse:
        """Live-Log des Bots als Strom, bekannte Geheimwerte geschwärzt; endet von selbst nach einer festen Zeit."""
        entry, host = await _bot_or_404(bot_id)
        if host.id != host_id or entry.get("name") != bot_id:
            raise HTTPException(status_code=404, detail="Unbekannter Bot.")
        if not _secrets_applied(entry):
            # Der laufende Container kennt noch die alten Werte, die Deck nicht mehr schwärzen könnte.
            raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=CHANGED)
        if open_logs.get(bot_id, 0) >= MAX_STREAMS_PER_BOT:
            raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=(
                f"Für diesen Bot sind schon {MAX_STREAMS_PER_BOT} Live-Logs offen. Schließe einen davon."
            ))
        open_logs[bot_id] = open_logs.get(bot_id, 0) + 1
        stack = AsyncExitStack()
        closed = False

        async def close() -> None:
            nonlocal closed
            if closed:
                return
            closed = True
            if open_logs.get(bot_id, 0) <= 1:
                open_logs.pop(bot_id, None)
            else:
                open_logs[bot_id] -= 1
            await stack.aclose()

        async def still_allowed() -> str | None:
            try:
                if reason := await watch.ended_reason():
                    return reason
                current = (await store.bots()).get(bot_id)
                if not current or current.get("host_id") != host.id:
                    return "Der Bot wurde gelöscht."
                if not _secrets_applied(current):
                    return "Die Geheimnisse des Bots wurden geändert. Wähle „Anwenden“ und öffne den Live-Log neu."
                # Verglichen wird mit dem Stand der Schwärzung, nicht nur mit dem zuletzt angewendeten.
                if await check_applied(ctx, current, await read_secrets(ctx, bot_id, current)) != started_fp:
                    raise LogRefused(CHANGED)
                now = await ctx.hosts.get(host.id)
                if now is None:
                    return "Der Server ist nicht mehr als Bot-Server markiert."
                check_host(now, tag_of(await ctx.settings.get()))
            except HostProblem:
                return "Der Server ist nicht mehr als Bot-Server markiert."
            except LogRefused as exc:
                return str(exc)
            except Exception:  # noqa: BLE001 - im Zweifel endet der Strom
                return "Die Berechtigung ließ sich nicht prüfen."
            return None

        started_fp = ""
        lock = store.operation(bot_id)
        try:
            if lock.locked():
                raise LogRefused(BUSY)
            # Unter der Sperre von „Anwenden“: Geheimnisse, Container und Strom gehören so sicher zum selben Stand.
            async with lock:
                entry = (await store.bots()).get(bot_id) or {}
                if entry.get("host_id") != host.id or entry.get("name") != bot_id:
                    raise LogRefused("Der Bot wurde gelöscht oder verschoben.")
                if not _secrets_applied(entry):
                    raise LogRefused(CHANGED)
                values = await read_secrets(ctx, bot_id, entry)
                started_fp = await check_applied(ctx, entry, values)
                redactor = Redactor(list(values.values()))
                target = await read_target(ctx, host, bot_id)
                # Vor der Antwort öffnen: Ein unerreichbarer Server wird so ein ehrlicher Fehler statt eines leeren Stroms.
                chunks = await stack.enter_async_context(ctx.exec.stream_argv(host, commands.logs(target.container_id)))
        except LogRefused as exc:
            await close()
            raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except Exception as exc:
            await close()
            raise HTTPException(status_code=http_status.HTTP_502_BAD_GATEWAY, detail="Der Live-Log ließ sich nicht öffnen. Prüfe die Verbindung zum Server.") from exc
        except BaseException:
            await close()
            raise

        async def body() -> Any:
            try:
                async with aclosing(events(chunks, redactor, still_allowed)) as stream:
                    async for event in stream:
                        yield encode(event)
            finally:
                await close()

        return StreamingResponse(
            body(), media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            # Falls die Antwort endet, bevor der Strom je gelesen wurde.
            background=BackgroundTask(close),
        )

    ctx.api.include_router(read, permission="hosts.read")
    ctx.api.include_router(act, permission="hosts.execute")

    ctx.ui.register_page(
        PageSpec(
            # Der Menü-Schlüssel ist ext_id:id, die Seite muss sich also von „servers“ unterscheiden.
            id="bots", path="/bots", title="Bots", icon="terminal-square", nav_section="Infrastruktur", nav_order=41,
            permissions=["hosts.read"], component="BotsPage",
        )
    )
