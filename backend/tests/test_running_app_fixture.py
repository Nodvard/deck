"""Die Fixture `running_app` darf bei langsamem Start nicht vorzeitig weiterlaufen."""

from __future__ import annotations

import asyncio

import pytest
import uvicorn
from httpx import AsyncClient


@pytest.fixture
def slow_startup(monkeypatch):
    original = uvicorn.Server.startup

    async def delayed(self, *args, **kwargs):
        await asyncio.sleep(2.5)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(uvicorn.Server, "startup", delayed)


async def test_fixture_waits_for_slow_startup(slow_startup, running_app):
    http_base, _ = running_app
    async with AsyncClient(base_url=http_base) as client:
        response = await client.get("/api/v1/health")
    assert response.status_code in (200, 503)

