from __future__ import annotations

import asyncio
import importlib
import socket
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from test_ext_context import _build

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
async def offline(monkeypatch):
    # Der Event-Loop richtet unter Windows zuerst seine internen Sockets ein.
    modules_before = set(sys.modules)

    def blocked(*args, **kwargs):
        pytest.fail("Der Großmengentest darf keine Netzwerkverbindung öffnen.")

    def blocked_lookup(*args, **kwargs):
        pytest.fail("Der Großmengentest darf keine Namensauflösung auslösen.")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked_lookup)
    yield
    for name in set(sys.modules) - modules_before:
        if name.startswith("nodvard_deck_ext_"):
            del sys.modules[name]


@pytest.fixture
def extension_manifest():
    def load(ext_id):
        manifest = ROOT / "extensions" / ext_id / "extension.toml"
        return tomllib.loads(manifest.read_text(encoding="utf-8"))["extension"]

    return load


@pytest.fixture
async def extension_api(tmp_path, monkeypatch, db_session, extension_manifest):
    clients = []

    async def load(ext_id):
        directory = ROOT / "extensions" / ext_id
        manifest = extension_manifest(ext_id)
        monkeypatch.syspath_prepend(str(directory / "src"))
        module = importlib.import_module(f"nodvard_deck_ext_{ext_id}")
        _, _, ctx = _build(tmp_path / ext_id, ext_id=ext_id, permissions=manifest["permissions"],
                           legacy_ids=manifest.get("legacy_ids"))
        app = FastAPI()

        def include(router, *, prefix="", **kwargs):
            app.include_router(router, prefix=f"/api/v1/ext/{ext_id}{prefix}")

        ctx.api = SimpleNamespace(include_router=include, current_actor=lambda: None,
                                  require_permission=lambda permission: lambda: None,
                                  secret_change_confirmation=ctx.api.secret_change_confirmation)
        ctx.scheduler = SimpleNamespace(register_job=AsyncMock())
        instance = module.Extension()
        await instance.setup(ctx)
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        clients.append(client)
        return module, instance, ctx, client

    yield load
    for client in clients:
        await client.aclose()


@pytest.fixture
def measured_get(record_property):
    import time

    async def get(client, route, *, budget=5.0, **kwargs):
        started = time.perf_counter()
        try:
            response = await asyncio.wait_for(client.get(route, **kwargs), timeout=budget)
        finally:
            elapsed = time.perf_counter() - started
            record_property(f"{route} Sekunden", round(elapsed, 4))
        assert elapsed < budget, f"{route}: {elapsed:.3f} s, Grenze {budget:.1f} s"
        assert response.status_code == 200, response.text
        return response.json()

    return get
