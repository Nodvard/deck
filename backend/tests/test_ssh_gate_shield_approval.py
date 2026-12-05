"""Shield-Freigaben bei fehlenden oder gesperrten Ergebnissen."""

import asyncio
from datetime import UTC, datetime, timedelta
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


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("failure", ["locked-once", "locked-result", "no-poll-permission"])
async def test_shield_resume_handles_result_failures(
    shield_api, db_session, monkeypatch, fake_probe, caplog, late, failure,
):
    from datetime import timedelta
    from sqlite3 import OperationalError as SQLiteError

    from nodvard_deck_ext_shield import antivirus as av, defender
    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError

    loaded = get_extension_runtime().loaded["shield"]
    run_id = "upd_0123456789abcdef"
    unknown = {"success": False, "error": gate.INTERRUPTED_ERROR}
    action = Action(
        ext_id="shield", action_type=ACTION_UPGRADE, host_id=shield_api.host.id, payload={}, risk="high",
        status="failed", proposed_by_type="user", proposed_by_id="owner", reason="Paket-Update",
        result=unknown,
    )
    db_session.add(action)
    await db_session.flush()
    now = datetime.now(UTC)
    db_session.add(UpdateRunRecord(
        id=run_id, host_id=shield_api.host.id, host_name="Server", mode="all", trigger="manual",
        status="error" if late else "running", started_at=now, remote_id=run_id, action_id=action.id,
        late_until=now + timedelta(hours=1) if late else None,
    ))
    await db_session.commit()
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patch, "ACTION_SAVE_RETRY_DELAY_S", 0)
    fake_probe[up.status_command(refresh=False)] = (0, "@@pm\napt\n@@list\nrc list 0\n@@end\n", "")
    poll_command = patch.poll_as_root(run_id)
    center = loaded.instance._updates
    if failure == "no-poll-permission":
        fake_probe[poll_command] = (126, f"{av.NO_ROOT}\n", "")
        monkeypatch.setattr(patch, "LATE_POLL_INTERVAL_S", 0)
        original_run = loaded.ctx.exec.run
        repeated = asyncio.Event()
        follow_polls = 0

        async def poll_until_restart(host, command, **kwargs):
            nonlocal follow_polls
            if command == poll_command and center.provisional(run_id):
                follow_polls += 1
                if follow_polls == 3:
                    repeated.set()
                    await asyncio.Event().wait()
            return await original_run(host, command, **kwargs)

        monkeypatch.setattr(loaded.ctx.exec, "run", poll_until_restart)
        task = asyncio.create_task(center.resume_interrupted())
        try:
            await asyncio.wait_for(repeated.wait(), timeout=5)
            async with session_scope() as session:
                record = await session.get(UpdateRunRecord, run_id)
                assert record.status == "error" and record.late_until is not None
                assert record.action_result is None
            await db_session.refresh(action)
            assert action.status == "failed" and action.result == unknown
        finally:
            tasks = [task, *center._late]
            for pending in tasks:
                pending.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        fake_probe[poll_command] = (0, f"@@rc=0\n@@tail\n{up.UPGRADE_DONE}\n", "")
        restarted = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
        assert await restarted.resume_interrupted() == 1
        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, run_id)
            assert record.status == "ok" and record.late_until is None and record.action_result is None
        await db_session.refresh(action)
        assert action.status == "succeeded" and action.result["exit_code"] == 0
        return

    output = "vertrauliche Testausgabe des Update-Laufs"
    fake_probe[poll_command] = (0, f"@@rc=0\n@@tail\n{up.UPGRADE_DONE}\n{output}\n", "")
    attempts = 0

    def lock_result_write(conn, cursor, statement, parameters, context, executemany):
        nonlocal attempts
        if (
            statement.startswith(f"UPDATE {UpdateRunRecord.__tablename__} ")
            and "action_result=" in statement and output in str(parameters)
        ):
            attempts += 1
            if attempts == 1 or failure == "locked-result":
                raise OperationalError(statement, parameters, SQLiteError("database is locked"))

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", lock_result_write)
    try:
        assert await asyncio.wait_for(center.resume_interrupted(), timeout=5) == 1
    finally:
        event.remove(engine, "before_cursor_execute", lock_result_write)
    assert output not in caplog.text
    assert "OperationalError" in caplog.text and "Fehlerkennung:" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    await db_session.refresh(action)
    if failure == "locked-once":
        assert action.status == "succeeded" and action.result["exit_code"] == 0
        assert action.result["output"] == f"{up.UPGRADE_DONE}\n{output}\n"
        assert attempts == 2
        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, run_id)
            assert record.status == "ok" and record.late_until is None and record.action_result is None
    else:
        assert attempts == patch.ACTION_RESULT_TRIES
        assert not center.busy(shield_api.host.id)
        assert not center.provisional(run_id)
        assert action.status == "failed" and action.result == unknown
        if late:
            async with session_scope() as session:
                record = await session.get(UpdateRunRecord, run_id)
                assert record.status == "error" and record.late_until is not None
                assert record.action_result is None
            monkeypatch.setattr(defender, "_now", lambda: now + timedelta(hours=2))
        restarted = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
        run = AsyncMock(wraps=loaded.ctx.exec.run)
        monkeypatch.setattr(loaded.ctx.exec, "run", run)
        assert await restarted.resume_interrupted() == 1
        assert [call.args[1] for call in run.await_args_list].count(poll_command) == 1
        await db_session.refresh(action)
        assert action.status == "succeeded" and action.result["exit_code"] == 0
        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, run_id)
            assert record.status == "ok" and record.late_until is None and record.action_result is None
        assert await restarted.resume_interrupted() == 0


@pytest.mark.parametrize("exit_code", [0, 100])
@pytest.mark.parametrize(("initial", "next_status"), [
    ("timeout", None),
    ("lost-launch-reply", None),
    ("no-poll-permission", None),
    ("locked-result", None),
    ("locked-result", "running"),
    ("locked-result", "late"),
    ("locked-result", "expired"),
])
async def test_shield_resume_finishes_approval_without_recorded_outcome(
    shield_api, db_session, monkeypatch, fake_probe, exit_code, initial, next_status,
):
    from sqlite3 import OperationalError as SQLiteError

    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield import defender
    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord
    from nodvard_sdk import ActionRequest, Actor, GateOutcome, Risk
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError

    loaded = get_extension_runtime().loaded["shield"]
    center = loaded.instance._updates
    run_id = "upd_0123456789abcdef"
    command = up.upgrade_command("apt", "all")
    plan = up.upgrade_args("apt", "all")
    poll_command = patch.poll_as_root(run_id)
    monkeypatch.setattr(defender, "_new_id", lambda prefix: run_id)
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    if initial == "lost-launch-reply":
        monkeypatch.setattr(patch, "REACH_GRACE_S", 0)
    else:
        monkeypatch.setattr(patch, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patch, "ACTION_SAVE_RETRY_DELAY_S", 0)
    fake_probe[patch.launch_as_root(run_id, command, plan)] = (
        (None, "", "") if initial == "lost-launch-reply" else (0, "@@launch\n@@method=setsid\n@@pid=42\n", "")
    )
    output = f"{up.UPGRADE_DONE}\n" if exit_code == 0 else "Paket konnte nicht eingerichtet werden.\n"
    completed_poll = (0, f"@@rc={exit_code}\n@@tail\n{output}", "")
    fake_probe[poll_command] = {
        "timeout": (0, "@@running\n@@tail\n", ""),
        "lost-launch-reply": (None, "", ""),
        "no-poll-permission": (126, f"{av.NO_ROOT}\n", ""),
        "locked-result": completed_poll,
    }[initial]
    fake_probe[up.status_command(refresh=False)] = (0, "@@pm\napt\n@@list\nrc list 0\n@@end\n", "")
    late_poll = asyncio.Event()
    run_ssh = loaded.ctx.exec.run

    async def run(host, ssh_command, **kwargs):
        if ssh_command == poll_command and center.provisional(run_id):
            late_poll.set()
            await asyncio.Event().wait()
        return await run_ssh(host, ssh_command, **kwargs)

    save_attempts = 0

    def lock_result_write(conn, cursor, statement, parameters, context, executemany):
        nonlocal save_attempts
        if statement.startswith(f"UPDATE {UpdateRunRecord.__tablename__} ") and "action_result=" in statement:
            save_attempts += 1
            raise OperationalError(statement, parameters, SQLiteError("database is locked"))

    monkeypatch.setattr(loaded.ctx.exec, "run", run)
    engine = db_session.bind.sync_engine
    if initial == "locked-result":
        event.listen(engine, "before_cursor_execute", lock_result_write)
    try:
        decision = await gate.propose(
            db_session, ext_id="shield", command_field="command",
            request=ActionRequest(
                action_type=ACTION_UPGRADE, host_ref=shield_api.host.id, risk=Risk.HIGH,
                payload={"mode": "all", "manager": "apt", "packages": [], "command": command},
                proposed_by=Actor.extension("shield"), reason="Paket-Update",
            ),
        )
        if decision.outcome == GateOutcome.REQUIRE_CONFIRMATION:
            action, moved = await gate.approve(db_session, decision.action_id, user_id="test-user")
            assert moved
        else:
            action = await db_session.get(Action, decision.action_id)
        assert action.status == "failed" and action.approved_at is not None
        assert action.result.get("detail", {}).get("outcome_pending") is True, action.result
        assert action.result["exit_code"] is None
        if initial == "locked-result":
            assert save_attempts == patch.ACTION_RESULT_TRIES
        else:
            assert ("root-Rechte" if initial == "no-poll-permission" else "der Lauf kann") in action.result["error"]
            await asyncio.wait_for(late_poll.wait(), 10)
            assert center.busy(shield_api.host.id)
        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, run_id)
            assert record.action_id == action.id
            if initial == "locked-result":
                assert record.status == "running" and record.action_result is None
            else:
                assert record.status == "error" and record.late_until is not None
    finally:
        if initial == "locked-result":
            event.remove(engine, "before_cursor_execute", lock_result_write)
        tasks = list(center._late)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    monkeypatch.setattr(loaded.ctx.exec, "run", run_ssh)
    fake_probe[poll_command] = completed_poll
    next_action = None
    if next_status is not None:
        assert not center.busy(shield_api.host.id)
        next_run_id = "upd_fedcba9876543210"
        next_code = 100 if exit_code == 0 else 0
        next_output = f"{up.UPGRADE_DONE}\n" if next_code == 0 else "Zweites Update fehlgeschlagen.\n"
        fake_probe[patch.poll_as_root(next_run_id)] = (0, f"@@rc={next_code}\n@@tail\n{next_output}", "")
        next_action = Action(
            ext_id="shield", action_type=ACTION_UPGRADE, host_id=shield_api.host.id, payload={}, risk="high",
            status="failed", proposed_by_type="user", proposed_by_id="owner", reason="Zweites Paket-Update",
            result={"success": False, "error": gate.INTERRUPTED_ERROR},
        )
        db_session.add(next_action)
        await db_session.flush()
        now = datetime.now(UTC)
        late_until = now + timedelta(hours=1 if next_status == "late" else -1) if next_status != "running" else None
        db_session.add(UpdateRunRecord(
            id=next_run_id, host_id=shield_api.host.id, host_name="Server", mode="all", trigger="manual",
            status="error" if late_until else "running", started_at=now, remote_id=next_run_id,
            action_id=next_action.id, late_until=late_until,
        ))
        await db_session.commit()

    restarted = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
    assert await restarted.resume_interrupted() == (2 if next_action is not None else 1)
    assert not restarted.busy(shield_api.host.id)
    await db_session.refresh(action)
    assert action.status == ("succeeded" if exit_code == 0 else "failed")
    assert action.result["exit_code"] == exit_code and action.result["output"] == output
    async with session_scope() as session:
        record = await session.get(UpdateRunRecord, run_id)
        assert record.status == ("ok" if exit_code == 0 else "error")
        assert record.late_until is None and record.action_result is None
    if next_action is not None:
        await db_session.refresh(next_action)
        assert next_action.status == ("succeeded" if next_code == 0 else "failed")
        assert next_action.result["exit_code"] == next_code and next_action.result["output"] == next_output
        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, next_run_id)
            assert record.status == ("ok" if next_code == 0 else "error")
            assert record.late_until is None and record.action_result is None
