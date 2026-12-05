"""Späte Shield-Ergebnisse und erneute Aktionskorrektur."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import ssh_gate_helpers as gate_helpers
from nodvard_deck.core import gate
from nodvard_deck.db.session import session_scope
from nodvard_deck.ext.runtime import get_extension_runtime
from nodvard_deck.models import Action

extension_imports = gate_helpers.extension_imports
shield_api = gate_helpers.shield_api
ssh_api = gate_helpers.ssh_api


@pytest.mark.parametrize("recover_on_retry", [False, True])
@pytest.mark.parametrize("exit_code", [0, 100])
@pytest.mark.parametrize("late", [False, True])
async def test_shield_update_retries_failed_action_correction(
    shield_api, db_session, monkeypatch, fake_probe, caplog, recover_on_retry, exit_code, late,
):
    from datetime import timedelta

    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord
    from sqlalchemy.exc import OperationalError

    loaded = get_extension_runtime().loaded["shield"]
    center = loaded.instance._updates
    run_id = "upd_0123456789abcdef"
    action = Action(
        ext_id="shield", action_type=ACTION_UPGRADE, host_id=shield_api.host.id, payload={}, risk="high",
        status="failed", proposed_by_type="user", proposed_by_id="owner", reason="Paket-Update",
        result={"success": False, "error": gate.INTERRUPTED_ERROR},
    )
    db_session.add(action)
    await db_session.flush()
    now = datetime.now(UTC)
    db_session.add(UpdateRunRecord(
        id=run_id, host_id=shield_api.host.id, host_name="Server", mode="all", trigger="manual",
        status="error" if late else "running", summary="Wartezeit abgelaufen" if late else None,
        started_at=now, remote_id=run_id, action_id=action.id,
        late_until=now + timedelta(hours=1) if late else None,
    ))
    await db_session.commit()
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patch, "LATE_POLL_INTERVAL_S", 0)
    output = f"{up.UPGRADE_DONE}\n" if exit_code == 0 else "Paket konnte nicht eingerichtet werden.\n"
    output += "vertraulich-update-ausgabe\n"
    fake_probe[patch.poll_as_root(run_id)] = (0, f"@@rc={exit_code}\n@@tail\n{output}", "")
    fake_probe[up.status_command(refresh=False)] = (0, "@@pm\napt\n@@list\nrc list 0\n@@end\n", "")
    original = gate.finish_interrupted
    saved_before_correction = []

    async def locked(session, action_id, result):
        async with session_scope() as verify:
            record = await verify.get(UpdateRunRecord, run_id)
            saved_before_correction.append(record.action_result)
        if len(saved_before_correction) == 1 or not recover_on_retry:
            raise OperationalError(
                "UPDATE actions SET result = :result", {"result": result.model_dump(mode="json")},
                RuntimeError("database is locked"),
            )
        return await original(session, action_id, result)

    monkeypatch.setattr(gate, "finish_interrupted", locked)
    notify = AsyncMock(wraps=loaded.ctx.notify.send)
    monkeypatch.setattr(loaded.ctx.notify, "send", notify)
    assert await center.resume_interrupted() == 1
    assert len(saved_before_correction) == (2 if recover_on_retry else patch.ACTION_RESULT_TRIES)
    assert all(saved and saved["exit_code"] == exit_code for saved in saved_before_correction)
    async with session_scope() as session:
        record = await session.get(UpdateRunRecord, run_id)
        assert record.status == ("ok" if exit_code == 0 else "error")
        assert record.output_tail == output and record.late_until is None and record.finished_at is not None
        assert (record.action_result is None) is recover_on_retry
    assert not center.busy(shield_api.host.id)
    baseline = await patch.load_baseline(loaded.ctx, shield_api.host.id, "updates")
    assert baseline and baseline["manager"] == "apt" and baseline["checked_at"]
    assert any(call.args[0].payload.get("notification_type") == "shield.update_result"
               for call in notify.await_args_list)
    assert "shield_update_action_finish_failed" in caplog.text
    assert "OperationalError" in caplog.text and "Fehlerkennung:" in caplog.text
    assert "vertraulich-update-ausgabe" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)

    monkeypatch.setattr(gate, "finish_interrupted", original)
    restarted = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
    run = AsyncMock(wraps=loaded.ctx.exec.run)
    monkeypatch.setattr(loaded.ctx.exec, "run", run)
    assert await restarted.resume_interrupted() == (0 if recover_on_retry else 1)
    run.assert_not_awaited()
    await db_session.refresh(action)
    assert action.status == ("succeeded" if exit_code == 0 else "failed")
    assert action.result["exit_code"] == exit_code and action.result["output"] == output
    async with session_scope() as session:
        assert (await session.get(UpdateRunRecord, run_id)).action_result is None
    assert await restarted.resume_interrupted() == 0


@pytest.mark.parametrize("restart_again", [False, True])
@pytest.mark.parametrize(("exit_code", "truncated"), [(0, False), (100, False), (None, False), (0, True)])
async def test_shield_late_update_finishes_interrupted_action(
    shield_api, db_session, monkeypatch, fake_probe, restart_again, exit_code, truncated,
):
    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord

    loaded = get_extension_runtime().loaded["shield"]
    center = loaded.instance._updates
    run_id = "upd_0123456789abcdef"
    pending = {"success": False, "error": "Deck fragt weiter nach.", "exit_code": None, "detail": {"outcome_pending": True}}
    initial_result = pending if exit_code is None else {"success": False, "error": gate.INTERRUPTED_ERROR}
    action = Action(
        ext_id="shield", action_type=ACTION_UPGRADE, host_id=shield_api.host.id, payload={}, risk="high",
        status="failed", proposed_by_type="user", proposed_by_id="owner", reason="Paket-Update",
        result=initial_result,
    )
    db_session.add(action)
    await db_session.flush()
    db_session.add(UpdateRunRecord(
        id=run_id, host_id=shield_api.host.id, host_name="Server", mode="all", trigger="manual",
        status="running", started_at=datetime.now(UTC), remote_id=run_id, action_id=action.id,
    ))
    await db_session.commit()
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patch, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patch, "RESUME_MIN_WAIT_S", 0)
    monkeypatch.setattr(patch, "LATE_FOLLOW_S", 3600)
    monkeypatch.setattr(patch, "POLL_INTERVAL_S", 0)
    monkeypatch.setattr(patch, "LATE_POLL_INTERVAL_S", 0)
    poll_command = patch.poll_as_root(run_id)
    fake_probe[poll_command] = (0, "@@running\n@@tail\n", "")
    fake_probe[up.status_command(refresh=False)] = (0, "@@pm\napt\n@@list\nrc list 0\n@@end\n", "")
    late_poll = asyncio.Event()
    complete = asyncio.Event()
    original = loaded.ctx.exec.run
    late_polls = 0

    async def run(host, command, **kwargs):
        nonlocal late_polls
        if command == poll_command and center.provisional(run_id):
            late_poll.set()
            await complete.wait()
            assert not db_session.in_transaction()
            late_polls += 1
            if truncated and late_polls == 1:
                reply = fake_probe[command]
                fake_probe[command] = (None, "@@rc=", "")
                try:
                    return await original(host, command, **kwargs)
                finally:
                    fake_probe[command] = reply
        return await original(host, command, **kwargs)

    monkeypatch.setattr(loaded.ctx.exec, "run", run)
    resume_task = None
    try:
        assert await center.resume_interrupted() == 1
        await asyncio.wait_for(late_poll.wait(), 10)
        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, run_id)
            assert record.status == "error" and record.late_until is not None
        await db_session.refresh(action)
        assert action.result == initial_result
        await db_session.commit()

        if restart_again:
            tasks = list(center._late)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            center = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
            late_poll.clear()
            resume_task = asyncio.create_task(center.resume_interrupted())
            await asyncio.wait_for(late_poll.wait(), 10)

        output = f"{up.UPGRADE_DONE}\n" if exit_code == 0 else "Paket konnte nicht eingerichtet werden.\n"
        fake_probe[poll_command] = (0, "@@unknown\n@@tail\n", "") if exit_code is None else (0, f"@@rc={exit_code}\n@@tail\n{output}", "")
        complete.set()
        if resume_task is not None:
            assert await asyncio.wait_for(resume_task, 10) == 1
        else:
            await asyncio.wait_for(asyncio.gather(*center._late), 10)
        if truncated:
            assert late_polls == 2

        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, run_id)
            assert record.status == ("ok" if exit_code == 0 else "error")
            assert record.late_until is None and record.action_id == action.id and record.action_result is None
            if exit_code is None:
                assert "nicht gefunden" in record.summary
        await db_session.refresh(action)
        assert action.status == ("succeeded" if exit_code == 0 else "failed")
        assert action.result["success"] is (exit_code == 0)
        assert action.result["exit_code"] == exit_code
        if exit_code is None:
            assert "nicht gefunden" in action.result["error"]
            assert not action.result["detail"].get("outcome_pending")
        else:
            assert action.result["output"] == output
            assert action.result["error"] != gate.INTERRUPTED_ERROR
    finally:
        tasks = list(center._late) + ([resume_task] if resume_task is not None else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


