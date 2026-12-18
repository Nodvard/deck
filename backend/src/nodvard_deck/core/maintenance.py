"""Wartungsfenster (`maintenance.windows`): Meldungen zu Servern in einem laufenden Fenster werden unterdrückt.
`is_in_window()` ist dafür die einzige Prüfung und gilt für jede host-bezogene Meldung gleich, auch für "wieder da";
sonst würde nur eine Richtung unterdrückt."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import LOCAL_TIMEZONE
from ..db import utcnow
from ..models import HostMerge
from .cron import cron_trigger
from .timezone import get_timezone

# Innerhalb des gemeinsamen Datumsbereichs von datetime und der Cron-Auswertung.
MAX_DURATION_MINUTES = 366 * 24 * 60


def valid_duration(value: object) -> bool:
    return type(value) in (int, float) and 0 < value <= MAX_DURATION_MINUTES


async def is_in_window(
    session: AsyncSession, *, host_id: str | None, host_ids: Sequence[str] | None = None, at: datetime | None = None,
) -> bool:
    """Liegt die Meldung in einem laufenden Wartungsfenster? `host_id`: die Meldung betrifft genau diesen Server.
    `host_ids`: Sammelmeldung, still nur wenn alle in einem laufenden Fenster liegen (verschiedene Fenster dürfen sich
    ergänzen)."""
    # Fenster: "cron" (5-Feld-Crontab für den Fensterstart), "duration_minutes" (int), "host_ids" (Liste von IDs oder "all").
    from ..services import settings as settings_service

    windows = await settings_service.get_global(session, "maintenance.windows", [])
    if not isinstance(windows, list) or not windows:
        return False

    targets = [host_id] if host_id else list(dict.fromkeys(host_ids or []))
    if not targets:
        # Ohne Host-Zuordnung ist kein Wartungsfenster zuständig (eine Meldung ohne `host_id` wird nie unterdrückt).
        return False

    aliases = dict((await session.execute(select(HostMerge.source_id, HostMerge.host_id))).all())
    targets = [aliases.get(target, target) for target in targets]
    now = at if at is not None else utcnow()
    zone = await get_timezone(session)
    running: list[object] = []  # `host_ids` der Fenster, die gerade laufen
    for window in windows:
        if not isinstance(window, dict):
            continue
        cron = window.get("cron")
        duration = window.get("duration_minutes", 0)
        if not isinstance(cron, str) or not cron or not valid_duration(duration):
            continue

        if _window_covers_now(cron, duration, now, zone):
            hosts = window.get("host_ids", "all")
            if isinstance(hosts, list):
                hosts = [aliases.get(host, host) for host in hosts if isinstance(host, str)]
            running.append(hosts)

    return bool(running) and all(
        any(hosts == "all" or (isinstance(hosts, list) and target in hosts) for hosts in running)
        for target in targets
    )


def _window_covers_now(cron: str, duration_minutes: float, now, zone: str = LOCAL_TIMEZONE) -> bool:  # noqa: ANN001 - datetime
    # Der Cron meint die eingestellte Ortszeit (`system.timezone`) wie Zeitplan-Wähler und Jobs, nicht UTC; sonst läge
    # "03:00" im Sommer bei 05:00 deutscher Zeit.
    try:
        trigger = cron_trigger(cron, timezone=zone)
        lookback_start = now - timedelta(minutes=duration_minutes)
        last_start = trigger.get_next_fire_time(None, lookback_start)
    except Exception:  # noqa: BLE001 - ein kaputtes Muster blockt nichts, statt den Aufrufer abzuschießen
        return False

    return last_start is not None and last_start <= now
