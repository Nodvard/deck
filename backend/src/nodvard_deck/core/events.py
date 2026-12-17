"""In-Process-Event-Bus mit Pattern-Abo (`ctx.events`); nur Prozessspeicher, kein Redis oder RabbitMQ."""

from __future__ import annotations

import fnmatch
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy

from nodvard_sdk.types import Event

logger = logging.getLogger("nodvard_deck.events")

Handler = Callable[[Event], Awaitable[None]]


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[tuple[str, Handler]] = []

    def subscribe(self, pattern: str, handler: Handler) -> None:
        self._subscribers.append((pattern, handler))

    def unsubscribe(self, pattern: str, handler: Handler) -> None:
        try:
            self._subscribers.remove((pattern, handler))
        except ValueError:
            pass

    def matching_handlers(self, name: str) -> list[Handler]:
        """`fnmatchcase` statt `fnmatch`: Letzteres normalisiert die Schreibweise über `os.path.normcase` und verhielte
        sich unter Windows anders als unter Linux."""
        return [h for pattern, h in self._subscribers if fnmatch.fnmatchcase(name, pattern)]

    async def publish(self, event: Event) -> None:
        """Ruft jeden passenden Handler auf und verteilt das Event an den WebSocket-Kanal `events`. Ein fehlerhafter
        Handler darf weder die anderen noch den Aufrufer abbrechen, sonst legte eine kaputte Extension den Bus lahm."""
        event = event.model_copy(deep=True)
        # Vor den Handlern einreihen, damit ihre Korrektur auf jeder Verbindung danach kommt.
        execution = event.name == "action.executed"
        if execution:
            await self._publish_ws(event)
        for handler in self.matching_handlers(event.name):
            try:
                await handler(event.model_copy(deep=True))
            except Exception:
                logger.exception("event_handler_failed name=%s", event.name)
        if not execution:
            await self._publish_ws(event)

    async def _publish_ws(self, event: Event) -> None:
        from . import rbac
        from .action_output import OUTPUT_PERMISSION, redact_action_event
        from .ws_hub import get_ws_hub

        if not rbac.event_reaches_ws(event.name):
            return

        # Die RBAC-Filterung hängt am Event-Namen (`core.rbac.permission_for_event()`), nicht am Kanal: `events` bleibt
        # ein Kanal, einzelne Nachrichten sind je nach Berechtigung sichtbar.
        wait_for_delivery = event.name not in {"action.executed", "action.corrected"}
        data = event.payload if wait_for_delivery else deepcopy(event.payload)
        message = {"name": event.name, "data": data, "correlation_id": event.correlation_id}
        # `action.*` trägt den Befehl der Aktion (Handler im Prozess bekommen ihn). Über WebSocket sehen ihn nur Nutzer
        # mit Server-Recht, alle anderen bekommen die Aktion ohne Befehl (`core/action_output.py`).
        reduced = None
        if event.name.split(".", 1)[0] == "action":
            reduced = {**message, "data": redact_action_event(data)}
        await get_ws_hub().publish(
            "events",
            message,
            required_permission=rbac.permission_for_event(event.name),
            reduced_payload=reduced,
            full_permission=OUTPUT_PERMISSION if reduced is not None else None,
            wait_for_delivery=wait_for_delivery,
        )


_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    global _bus
    if _bus is None:
        _bus = EventBus()
    return _bus


def reset_event_bus() -> None:
    """Nur für Tests: der nächste `get_event_bus()` liefert eine frische, leere Instanz."""
    global _bus
    _bus = None
