"""Fortsetzung gespeicherter Update-Läufe und automatischer Aufruf ohne Job."""

import asyncio
from datetime import UTC, datetime, timedelta
from sqlite3 import OperationalError
from unittest.mock import AsyncMock

import pytest
import test_ext_shield_updates as helpers


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("resume_delay", [0, 1])
async def test_resume_loads_runs_saved_after_center_setup(monkeypatch, late, resume_delay):
    from nodvard_deck_ext_shield import defender, patching

    now = datetime(2026, 12, 1, tzinfo=UTC)
    monkeypatch.setattr(defender, "_now", lambda: now)
    monkeypatch.setattr(patching, "RESUME_DELAY_S", 0)
    engine, ctx, center = await helpers._center()
    run_id = "upd_0123456789abcdef"
    ctx.polls = [helpers.POLL_DONE]
    try:
        now += timedelta(seconds=1)
        async with ctx.db.session() as db:
            db.add(patching.UpdateRunRecord(
                id=run_id, remote_id=run_id, host_id=ctx._host.id, host_name=ctx._host.name,
                mode="security", trigger="manual", status="error" if late else "running", started_at=now,
                late_until=now + timedelta(hours=1) if late else None,
            ))
        now += timedelta(seconds=resume_delay)

        assert await center.resume_interrupted() == 1
        [record] = await helpers._runs(ctx)
        assert (record.status, record.upgraded, record.late_until) == ("ok", 2, None)
        assert len(ctx.notes) == 1 and not center.busy(ctx._host.id)
        assert await center.resume_interrupted() == 0
    finally:
        await engine.dispose()


@pytest.mark.parametrize("mode", ["security", "all"])
async def test_auto_update_without_a_job_runs_the_enabled_automation(mode):
    from nodvard_sdk import current_job_trigger

    engine, ctx, center = await helpers._center(settings={"auto_updates_enabled": True, "auto_updates_mode": mode})
    ctx.polls = [helpers.POLL_DONE]
    try:
        assert current_job_trigger() is None
        assert await center.auto_update() == {"hosts": 1, "failed": 0}
        [record] = await helpers._runs(ctx)
        assert (record.trigger, record.mode, record.status) == ("schedule", mode, "ok")
        assert any("@@launch" in command for command in ctx.commands)
        assert current_job_trigger() is None
    finally:
        await engine.dispose()


@pytest.mark.parametrize("operation", ["load", "save"])
@pytest.mark.parametrize("failure", ["locked-once", "locked", "unavailable", "cancelled"])
async def test_resume_database_retries_end(monkeypatch, operation, failure):
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "ACTION_SAVE_RETRY_DELAY_S", 0)
    monkeypatch.setattr(patching, "RESUME_DELAY_S", 0)
    engine, ctx, center = await helpers._center()
    error = asyncio.CancelledError() if failure == "cancelled" else OperationalError(
        "database is locked" if failure.startswith("locked") else "database unavailable",
    )
    result = ([], [], []) if operation == "load" else True
    attempts = patching.ACTION_RESULT_TRIES if failure in ("locked", "unavailable") else 1
    call = AsyncMock(side_effect=[error, result] if failure == "locked-once" else error)
    if operation == "load":
        monkeypatch.setattr(center, "_interrupted_runs", call)
        pending = center.resume_interrupted()
    else:
        pending = center._save_late("upd_0123456789abcdef", call)
    try:
        if failure == "locked-once":
            assert await asyncio.wait_for(pending, timeout=1) == (0 if operation == "load" else True)
            assert call.await_count == 2
        else:
            with pytest.raises(type(error)):
                await asyncio.wait_for(pending, timeout=1)
            assert call.await_count == attempts
        assert not center.busy(ctx._host.id)
    finally:
        await engine.dispose()
