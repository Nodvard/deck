"""Shield-Ereignisse zu geänderten Dateien: Der gemerkte Dateistand bleibt in der Datenbank."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_ext_shield_guard import BOTH_CHANGED, SHA_A, SHA_B, _Ctx, _engine, _files, _output, _two_file_events

SHA_C = "c" * 64
CHANGE_KEYS = {"path", "file_key", "change", "severity", "note"}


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
async def ctx():
    engine, sm = await _engine()
    yield _Ctx(sm, [])
    await engine.dispose()


async def _get_events(ctx, guard, **params):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_sdk import Actor
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.defender_api import build_routers

    ctx.api = SimpleNamespace(current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None)
    read, _ = build_routers(ctx, Defender(ctx), guard=guard)
    app = FastAPI()
    app.include_router(read)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/defender/events", params=params)
    assert response.status_code == 200
    return response


async def _stored_states(ctx):
    from nodvard_deck_ext_shield.models import SecurityEventRecord
    from sqlalchemy import select

    async with ctx.db.session() as session:
        rows = (await session.execute(select(SecurityEventRecord))).scalars().all()
        return {change["path"]: change["file_state"] for row in rows for change in row.detail["changes"]}


STORED = {
    "/etc/passwd": {"sha256": SHA_B, "mode": "644", "owner": "root"},
    "/etc/shadow": {"sha256": SHA_B, "mode": "640", "owner": "root"},
}


def _assert_without_state(details):
    text = json.dumps(details)
    assert "file_state" not in text and SHA_A not in text and SHA_B not in text
    changes = [change for detail in details for change in detail["changes"]]
    assert all(set(change) == CHANGE_KEYS for change in changes)
    assert {(c["path"], c["file_key"], c["change"], c["severity"], c["note"]) for c in changes} == {
        ("/etc/passwd", "/etc/passwd", "changed", "warning", "Inhalt geändert"),
        ("/etc/shadow", "/etc/shadow", "changed", "warning", "Inhalt geändert"),
    }


@pytest.mark.asyncio
async def test_events_route_leaves_out_the_file_state(ctx):
    guard, _ = await _two_file_events(ctx)

    response = await _get_events(ctx, guard)
    assert SHA_B not in response.text
    _assert_without_state([event["detail"] for event in response.json()])
    assert await _stored_states(ctx) == STORED


@pytest.mark.asyncio
async def test_audit_log_leaves_out_the_file_state(ctx):
    await _two_file_events(ctx)

    logged = [entry for entry in ctx.audits if entry["action"] == "shield.guard_file_changed"]
    assert len(logged) == 2
    _assert_without_state([entry["detail"] for entry in logged])
    assert await _stored_states(ctx) == STORED


@pytest.mark.asyncio
async def test_event_output_does_not_touch_the_loaded_row(ctx):
    from nodvard_deck_ext_shield.guard import event_out
    from nodvard_deck_ext_shield.models import SecurityEventRecord
    from sqlalchemy import select

    await _two_file_events(ctx)
    async with ctx.db.session() as session:
        for row in (await session.execute(select(SecurityEventRecord))).scalars():
            event_out(row)
            assert "file_state" in row.detail["changes"][0]
            assert row not in session.dirty
    assert await _stored_states(ctx) == STORED


@pytest.mark.asyncio
async def test_other_event_details_stay_complete(ctx):
    from nodvard_deck_ext_shield.defender import Defender, _now
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    details = {
        "port": {"ports": [{"port": 4444, "proto": "tcp", "public": True}]},
        "setup": {"by_setup": True, "changes": [{"path": "/etc/group", "change": "changed", "severity": "info", "note": "x"}]},
        "empty": {},
    }
    async with ctx.db.session() as session:
        for ident, detail in details.items():
            session.add(SecurityEventRecord(
                id=ident, host_id="h1", host_name="pve2", kind="new_port" if ident == "port" else "file_changed",
                severity="info", title="Ereignis", detail=detail, created_at=_now(),
            ))

    response = await _get_events(ctx, Guard(ctx, Defender(ctx)))
    assert {event["id"]: event["detail"] for event in response.json()} == details


@pytest.mark.asyncio
@pytest.mark.parametrize(("passwd_now", "result", "still_open"), [
    (SHA_B, (2, 0), []),
    (SHA_C, (1, 1), ["/etc/passwd"]),
], ids=["unverändert", "erneut-geändert"])
async def test_bulk_acknowledgment_still_compares_the_stored_state(ctx, passwd_now, result, still_open):
    guard, _ = await _two_file_events(ctx)
    await _get_events(ctx, guard)
    through = await guard.event_cutoff()
    ctx.outputs[:] = [_output(files=BOTH_CHANGED.replace(SHA_B, passwd_now, 1))]

    assert await guard.acknowledge_all(through=through) == result
    events = (await _get_events(ctx, guard)).json()
    assert [change["path"] for event in events for change in event["detail"]["changes"]] == still_open
    files, _ = await _files(ctx)
    assert files["accepted"]["/etc/passwd"]["sha256"] == (SHA_A if still_open else SHA_B)
