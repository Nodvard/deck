"""Beispiel-Erweiterung `hello-world` (zugleich Integrationstest der Schnittstelle).

Zeigt Seite, Widget, Job, Einstellung, Capability, `ctx.spawn`, `ctx.events`, `ctx.audit`, `ctx.vault_use()`, `ctx.notify`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter
from nodvard_sdk import (
    Event,
    ExtensionContext,
    GridSize,
    HealthReport,
    ListItem,
    ListView,
    NodvardExtension,
    Notification,
    PageSpec,
    Refresh,
    Severity,
    WidgetSpec,
)


class _DummySearchProvider:
    """Erfüllt `nodvard_sdk.capabilities.SearchProvider` nur strukturell; das Protocol prüft nur Attributnamen."""

    async def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        return [{"title": f"hello-world Treffer für '{query}'", "id": "1"}][:limit]


class _HelloJobSpec:
    """Erfüllt `nodvard_sdk.context.JobSpec` strukturell; der Kern-Scheduler führt `handler` bei Fälligkeit und über
    `POST /jobs/{id}/run` aus."""

    id = "hello-ping"
    name = "Hello-Ping"
    schedule = "*/5 * * * *"
    params: dict[str, Any] = {}
    enabled = True

    async def handler(self, **kwargs: Any) -> dict[str, str]:
        return {"greeting": "hallo vom Scheduler"}


class Extension(NodvardExtension):
    def __init__(self) -> None:
        self._tick_count = 0

    async def setup(self, ctx: ExtensionContext) -> None:
        router = APIRouter()

        # Ohne `permission=` verlangt der Kern eine gültige Anmeldung (Standard von `include_router`); für ein Demo-Widget
        # reicht das.
        @router.get("/widgets/hello")
        async def hello_widget_data() -> dict:
            return {
                "data": [
                    {"title": "Hallo Welt", "subtitle": f"{self._tick_count} Ticks seit Start"}
                ],
                "meta": {},
            }

        protected_router = APIRouter()

        # API-Vertrag: SDK-Beispiel für include_router(permission=...).
        @protected_router.get("/protected-widget")
        async def protected_widget_data() -> dict:
            """Zeigt `ctx.api.include_router(..., permission=...)`: Anders als `/widgets/hello` (nur Anmeldung) verlangt
            diese Route zusätzlich `hosts.read`."""
            return {"ok": True}

        @protected_router.get("/examples")
        async def examples() -> dict:
            return {
                "examples": [
                    {"id": "server-1", "name": "Beispielserver", "status": "online"},
                    {"id": "server-2", "name": "Testsystem", "status": "offline"},
                ]
            }

        ctx.api.include_router(protected_router, permission="hosts.read")

        # Die beiden schreibenden Demo-Routen lösen echte Wirkungen aus (Push-Meldung, Tresor-Eintrag, Fehler im Protokoll),
        # deshalb nur für Verwalter von Erweiterungen, nicht für jeden angemeldeten Nutzer.
        admin_router = APIRouter()

        # API-Vertrag: SDK-Beispiel für notify.send() mit Wartungsfenster-Prüfung.
        @admin_router.post("/notify-test")
        async def notify_test(host_id: str | None = None) -> dict:
            """Löst `ctx.notify.send()` aus; `host_id` macht die Meldung für die Wartungsfenster-Prüfung sichtbar."""
            # Sonst gibt es keinen HTTP-Weg dafür, Meldungen sind über die API absichtlich nur lesbar. Die Wartungsfenster
            # lesen die Konvention `payload["host_id"]`.
            await ctx.notify.send(
                Notification(
                    title="Testmeldung von hello-world",
                    body="Ausgelöst über POST /notify-test",
                    severity=Severity.WARNING,
                    payload={"notification_type": "hello.test", **({"host_id": host_id} if host_id else {})},
                )
            )
            return {"sent": True}

        # API-Vertrag: SDK-Beispiel für vault_use() mit Audit-Eintrag trotz Fehler.
        @admin_router.post("/vault-use-and-fail")
        async def vault_use_and_fail() -> dict:
            # Materialisiert ein Geheimnis und scheitert absichtlich: der `secret.used`-Audit-Eintrag muss trotzdem bleiben.
            if not await ctx.secrets.exists("hello-world-demo"):
                await ctx.secrets.create(
                    label="hello-world-demo", kind="generic", value="demo-wert"
                )
            handle = await ctx.secrets.get_handle("hello-world-demo")
            async with ctx.vault_use(handle) as value:
                assert value == "demo-wert"
            raise RuntimeError("Absichtlicher Fehler NACH der Materialisierung (WP-3-Boot-Test)")

        ctx.api.include_router(router)
        ctx.api.include_router(admin_router, permission="extensions.manage")

        ctx.ui.register_page(
            PageSpec(
                id="hello",
                path="/hello",
                title="Hello World",
                icon="sparkles",
                nav_section="Beispiele",
                nav_order=999,
                component="HelloPage",
            )
        )

        ctx.ui.register_widget(
            WidgetSpec(
                id="hello",
                title="Hallo Welt",
                icon="sparkles",
                size=GridSize(w=2, h=1),
                # `ws_channel` neben `interval_s`: der Ticker sendet darüber, das Widget wartet nicht 30 s auf den Poll.
                refresh=Refresh(interval_s=30, ws_channel="ext.hello-world.tick"),
                data_endpoint="widgets/hello",
                view=ListView(item=ListItem(title="{{ title }}", subtitle="{{ subtitle }}")),
            )
        )

        # Legt zusätzlich die `jobs`-Zeile an.
        await ctx.scheduler.register_job(_HelloJobSpec())

        ctx.settings.declare(
            {"type": "object", "properties": {"greeting": {"type": "string"}}}
        )

        ctx.capabilities.provide(_DummySearchProvider())

    async def on_start(self, ctx: ExtensionContext) -> None:
        async def _tick() -> None:
            while True:
                self._tick_count += 1
                await ctx.events.publish(Event(name="hello.tick", payload={"count": self._tick_count}))
                # `ctx.events.publish()` erreicht nur Handler im Prozess (`hello.*` geht nicht über WebSocket), die
                # Oberfläche erreicht `ctx.ws.broadcast()` auf dem Kanal aus `Refresh.ws_channel`, den das Widget abonniert.
                await ctx.ws.broadcast("tick", {"count": self._tick_count})
                await asyncio.sleep(2.0)

        # Die Funktion selbst, nicht `_tick()`: Nur so startet der Kern den Task nach einem Absturz neu.
        ctx.spawn(_tick, name="hello-ticker")
        await ctx.audit.log(action="hello.started", outcome="success")

    async def on_stop(self, ctx: ExtensionContext) -> None:
        return None

    async def health(self, ctx: ExtensionContext) -> HealthReport:
        return HealthReport(healthy=True, details={"ticks": self._tick_count})
