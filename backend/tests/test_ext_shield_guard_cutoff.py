"""Stichtag und Blättern der Shield-Ereignisse mit einer anderen Zeitzone als UTC."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_sdk import Actor
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

CUTOFF = datetime(2026, 7, 1, 10, 0, tzinfo=UTC)
ZONES = [
    pytest.param(timezone(timedelta(hours=2)), id="ost"),
    pytest.param(timezone(timedelta(hours=-5)), id="west"),
]


@pytest.fixture(autouse=True)
def _shield_imports(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"))

    def shield_modules():
        return [name for name in sys.modules if name == "nodvard_deck_ext_shield"
                or name.startswith("nodvard_deck_ext_shield.")]

    previous = {name: sys.modules.pop(name) for name in shield_modules()}
    try:
        yield
    finally:
        for name in shield_modules():
            del sys.modules[name]
        sys.modules.update(previous)


@pytest.fixture
async def shield(_shield_imports):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.defender_api import build_routers
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.models import Base, SecurityEventRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with sessions() as s:
            yield s
            await s.commit()

    async def ignore(*args, **kwargs):
        return None

    ctx = SimpleNamespace(
        db=SimpleNamespace(session=session), audit=SimpleNamespace(log=ignore), ws=SimpleNamespace(broadcast=ignore),
        api=SimpleNamespace(
            current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None,
        ),
    )
    async with session() as s:
        for event_id, created_at in (("alt", CUTOFF - timedelta(hours=1)), ("neu", CUTOFF + timedelta(hours=1))):
            s.add(SecurityEventRecord(
                id=event_id, host_id="h1", host_name="Server", kind="bruteforce", severity="warning",
                title="Ereignis", detail={}, created_at=created_at,
            ))

    async def acknowledged():
        async with session() as s:
            return set(await s.scalars(select(SecurityEventRecord.id).where(SecurityEventRecord.acknowledged.is_(True))))

    defender = Defender(ctx)
    app = FastAPI()
    for router in build_routers(ctx, defender, guard=Guard(ctx, defender)):
        app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(client=client, acknowledged=acknowledged)
    await engine.dispose()


@pytest.mark.parametrize("zone", ZONES)
async def test_bulk_acknowledgment_respects_a_zoned_cutoff(shield, zone):
    response = await shield.client.post(
        "/defender/events/acknowledge-all", params={"through": CUTOFF.astimezone(zone).isoformat()},
    )
    assert response.status_code == 200
    assert response.json() == {"acknowledged": 1, "kept_open": 0}
    assert await shield.acknowledged() == {"alt"}


@pytest.mark.parametrize("zone", ZONES)
async def test_paging_respects_a_zoned_cursor(shield, zone):
    response = await shield.client.get(
        "/defender/events", params={"before": CUTOFF.astimezone(zone).isoformat(), "before_id": "x"},
    )
    assert response.status_code == 200
    assert [event["id"] for event in response.json()] == ["alt"]
