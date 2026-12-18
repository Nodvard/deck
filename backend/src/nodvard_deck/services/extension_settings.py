"""Gemeinsame Sperre für die Einstellungen einer Erweiterung."""

from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary

from sqlalchemy import column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import HostMerge

_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = WeakValueDictionary()


def lock_for(store_id: str) -> asyncio.Lock:
    key = (asyncio.get_running_loop(), store_id)
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


async def reserve_merge_settings_write(session: AsyncSession, store_id: str, *, for_host: bool = False) -> None:
    if store_id != "system" and not for_host:
        return
    # SQLite sperrt damit den Schreibzugriff auf die Datenbank, PostgreSQL die Einstellungszeile.
    extensions = table("extensions", column("id"), column("settings"))
    await session.execute(extensions.update().where(extensions.c.id == "system").values(settings=extensions.c.settings))


async def record_alarm_rule_edits(session: AsyncSession, host_id: str, previous: dict | None, saved: dict) -> None:
    old_rules = (previous or {}).get(host_id)
    before = old_rules if isinstance(old_rules, dict) else {}
    after = saved.get(host_id) or {}
    edited = {metric for metric in before.keys() | after.keys() if before.get(metric) != after.get(metric)}
    if not edited:
        return
    merges = await session.scalars(select(HostMerge).where(HostMerge.host_id == host_id))
    for merge in merges:
        snapshot = merge.snapshot
        if any("alarm_rules_before" in change for change in snapshot.get("changes", ())):
            # Auch neu gesetzte Regeln mit dem Wert der Quelle bleiben nach der Rücknahme erhalten.
            merge.snapshot = {
                **snapshot, "alarm_rules_edited": sorted(edited.union(snapshot.get("alarm_rules_edited", ()))),
            }


async def record_temp_limit_edit(session: AsyncSession, host_id: str, previous: object, saved: dict) -> None:
    before = previous.get(host_id) if isinstance(previous, dict) else None
    if before == saved.get(host_id):
        return
    merges = await session.scalars(select(HostMerge).where(HostMerge.host_id == host_id))
    for merge in merges:
        snapshot = merge.snapshot
        if not snapshot.get("temp_limit_edited") and any(
            "temp_limits_before" in change for change in snapshot.get("changes", ())
        ):
            merge.snapshot = {**snapshot, "temp_limit_edited": True}
