"""Shield-Updates beim Start und während der ersten Prüfung."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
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


async def test_shield_update_has_one_result_handler(shield_api):
    from nodvard_deck.core.events import get_event_bus

    assert len(get_event_bus().matching_handlers("action.executed")) == 1


async def test_shield_start_resumes_package_update(shield_api, db_session, monkeypatch, fake_probe):
    from nodvard_deck.core import gate
    from nodvard_deck.core.ws_hub import get_ws_hub
    from nodvard_deck.models import Action
    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord

    loaded = get_extension_runtime().loaded["shield"]
    run_id = "upd_0123456789abcdef"
    action = Action(
        ext_id="shield", action_type=ACTION_UPGRADE, host_id=shield_api.host.id, payload={}, risk="high",
        status="failed", proposed_by_type="user", proposed_by_id="owner", reason="Paket-Update",
        result={"success": False, "error": gate.INTERRUPTED_ERROR},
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
    fake_probe[patch.poll_as_root(run_id)] = (0, f"@@rc=0\n@@tail\n{up.UPGRADE_DONE}\n", "")
    fake_probe[up.status_command(refresh=False)] = (0, "@@pm\napt\n@@list\nrc list 0\n@@end\n", "")
    action_id = action.id
    events = []
    corrected = asyncio.Event()

    async def receive(message):
        if message["payload"]["name"] == "action.corrected":
            async with session_scope() as session:
                stored = await session.get(Action, action_id)
                events.append((message["payload"]["data"], stored.status))
            corrected.set()

    hub = get_ws_hub()
    reader = hub.connect(SimpleNamespace(send_json=receive), user_id="reader", permissions=["hosts.read"])
    guest = SimpleNamespace(send_json=AsyncMock())
    other = hub.connect(guest, user_id="guest")
    for connection in (reader, other):
        hub.subscribe(connection, "events")
    try:
        await shield_api.shield_on_start(loaded.instance, loaded.ctx)
        resume_task = next(task.task for task in loaded.tasks if task.name == "shield-update-resume")
        await asyncio.wait_for(resume_task, timeout=10)
        await asyncio.wait_for(corrected.wait(), timeout=10)
    finally:
        hub.disconnect(reader)
        hub.disconnect(other)
    async with session_scope() as session:
        record = await session.get(UpdateRunRecord, run_id)
        assert record.status == "ok", record.summary
        assert record.action_result is None
    await db_session.refresh(action)
    assert action.status == "succeeded"
    assert action.result["success"] is True and action.result["exit_code"] == 0
    assert events == [({"action_id": action_id}, "succeeded")]
    guest.send_json.assert_not_awaited()


@pytest.mark.parametrize("launch_confirmed", [True, False])
@pytest.mark.parametrize("known_outcome", [True, False])
async def test_shield_update_saves_execution_id(
    shield_api, db_session, monkeypatch, fake_probe, known_outcome, launch_confirmed,
):
    from nodvard_deck_ext_shield import defender
    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord
    from nodvard_sdk import ActionRequest, Actor, GateOutcome, Risk

    run_id = "upd_0123456789abcdef"
    command = up.upgrade_command("apt", "all")
    plan = up.upgrade_args("apt", "all")
    monkeypatch.setattr(defender, "_new_id", lambda prefix: run_id)
    monkeypatch.setattr(patch, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patch, "LATE_FOLLOW_S", 0)
    fake_probe[patch.launch_as_root(run_id, command, plan)] = (
        (0, "@@launch\n@@method=setsid\n@@pid=42\n", "") if launch_confirmed else (None, "", "")
    )
    fake_probe[patch.poll_as_root(run_id)] = (0, f"@@rc=0\n@@tail\n{up.UPGRADE_DONE}\n", "")
    fake_probe[up.status_command(refresh=False)] = (0, "@@pm\napt\n@@list\nrc list 0\n@@end\n", "")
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
    assert action.status == "succeeded", action.result
    assert action.result["exit_code"] == 0
    async with session_scope() as session:
        record = await session.get(UpdateRunRecord, run_id)
        assert record.status == "ok" and record.action_id == action.id
        saved = dict(action.result)
        assert record.action_result == saved
    loaded = get_extension_runtime().loaded["shield"]
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patch, "LATE_POLL_INTERVAL_S", 0)
    restarted = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
    if not known_outcome:
        action.status = "failed"
        action.result = {"success": False, "error": "Speicherfehler"}
        await db_session.commit()
        assert await restarted.resume_interrupted() == 1
        await db_session.refresh(action)
        assert action.result == {"success": False, "error": "Speicherfehler"}
        async with session_scope() as session:
            assert (await session.get(UpdateRunRecord, run_id)).action_result == saved
        action.status, action.result = "succeeded", saved
        await db_session.commit()
    assert await restarted.resume_interrupted() == 1
    await db_session.refresh(action)
    assert action.status == "succeeded" and action.result == saved
    async with session_scope() as session:
        assert (await session.get(UpdateRunRecord, run_id)).action_result is None
    assert await restarted.resume_interrupted() == 0


@pytest.mark.parametrize(("exit_code", "completion"), [
    (0, "restart"), (100, "restart"), (None, "restart"),
    (0, "check-error"), (100, "check-error"),
    (0, "gate-locked"), (100, "gate-locked"),
    (0, "gate-locked-delayed"), (100, "gate-locked-delayed"),
    (0, "gate-timeout"), (100, "gate-timeout"),
])
async def test_shield_first_update_keeps_result_during_check(
    shield_api, db_session, monkeypatch, fake_probe, exit_code, completion,
):
    from sqlite3 import OperationalError as SQLiteError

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
    outcome_ready = asyncio.Event()
    release_outcome = asyncio.Event()
    delayed = completion == "gate-locked-delayed"
    if delayed:
        completion = "gate-locked"
        record_outcome = gate._record_outcome

        async def delayed_outcome(action_id, status, result, **kwargs):
            if result.get("exit_code") == exit_code:
                outcome_ready.set()
                await release_outcome.wait()
            return await record_outcome(action_id, status, result, **kwargs)

        monkeypatch.setattr(gate, "_record_outcome", delayed_outcome)
    run_id = "upd_0123456789abcdef"
    command = up.upgrade_command("apt", "all")
    plan = up.upgrade_args("apt", "all")
    output = f"{up.UPGRADE_DONE}\n" if exit_code == 0 else "Paket konnte nicht eingerichtet werden.\n"
    if exit_code is None:
        output = "Paketinstallation unterbrochen."
    monkeypatch.setattr(defender, "_new_id", lambda prefix: run_id)
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patch, "POLL_INTERVAL_S", 0)
    monkeypatch.setattr(patch, "LATE_POLL_INTERVAL_S", 0)
    execute_ready = asyncio.Event()
    run_action = gate._run_action

    async def after_request(action_id):
        await execute_ready.wait()
        assert not db_session.in_transaction()
        await run_action(action_id)

    monkeypatch.setattr(gate, "_run_action", after_request)
    deadline = None
    if completion == "gate-timeout":
        def execution_timeout(delay):
            nonlocal deadline
            assert delay == gate.EXECUTE_TIMEOUT_S
            deadline = asyncio.timeout(None)
            return deadline

        gate_asyncio = SimpleNamespace(**vars(asyncio))
        gate_asyncio.timeout = execution_timeout
        monkeypatch.setattr(gate, "asyncio", gate_asyncio)
    fake_probe[patch.launch_as_root(run_id, command, plan)] = (0, "@@launch\n@@method=setsid\n@@pid=42\n", "")
    status_line = "@@lost" if exit_code is None else f"@@rc={exit_code}"
    fake_probe[patch.poll_as_root(run_id)] = (0, f"{status_line}\n@@tail\n{output}", "")
    checking = asyncio.Event()
    release_check = asyncio.Event()
    attempts = 0

    def lock_gate_result(conn, cursor, statement, parameters, context, executemany):
        nonlocal attempts
        if statement.startswith("UPDATE actions ") and decision.action_id in parameters and any(
            isinstance(value, str) and value.startswith("{") and json.loads(value).get("exit_code") == exit_code
            for value in parameters
        ):
            attempts += 1
            raise OperationalError(statement, parameters, SQLiteError("database is locked"))

    async def check_host(host, *, refresh=True):
        checking.set()
        await release_check.wait()
        raise OSError("Paketstand konnte nicht gespeichert werden")

    monkeypatch.setattr(center, "check_host", check_host)
    broadcast = AsyncMock(wraps=loaded.ctx.ws.broadcast)
    monkeypatch.setattr(loaded.ctx.ws, "broadcast", broadcast)
    decision = await gate.propose(
        db_session, ext_id="shield", command_field="command", wait_s=0,
        request=ActionRequest(
            action_type=ACTION_UPGRADE, host_ref=shield_api.host.id, risk=Risk.HIGH,
            payload={"mode": "all", "manager": "apt", "packages": [], "command": command},
            proposed_by=Actor.extension("shield"), reason="Paket-Update",
        ),
    )
    if decision.outcome == GateOutcome.REQUIRE_CONFIRMATION:
        _, moved = await gate.approve(db_session, decision.action_id, user_id="test-user", wait_s=0)
        assert moved
    try:
        await db_session.commit()
        execute_ready.set()
        await asyncio.wait_for(checking.wait(), 10)
        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, run_id)
            assert record.status == ("ok" if exit_code == 0 else "error")
            assert record.late_until is None and record.action_id == decision.action_id
            assert record.action_result is not None
            assert record.action_result["exit_code"] == exit_code
            saved_result = record.action_result
            assert saved_result["success"] is (exit_code == 0)
            assert saved_result["output"] == output
            assert (await session.get(Action, decision.action_id)).status == "executing"
        if completion != "restart":
            engine = db_session.bind.sync_engine
            if completion == "gate-locked":
                monkeypatch.setattr(gate, "_RECORD_RETRY_DELAYS_S", (0, 0))
                monkeypatch.setattr(patch, "ACTION_SAVE_RETRY_DELAY_S", 0)
                event.listen(engine, "before_cursor_execute", lock_gate_result)
            try:
                if completion == "gate-timeout":
                    assert deadline is not None
                    deadline.reschedule(asyncio.get_running_loop().time())
                else:
                    release_check.set()
                if delayed:
                    await asyncio.wait_for(outcome_ready.wait(), 10)
                    assert gate.is_running(decision.action_id)
                    assert attempts == 0
                    async with session_scope() as session:
                        assert (await session.get(Action, decision.action_id)).status == "executing"
                        assert (await session.get(UpdateRunRecord, run_id)).action_result == saved_result
                    release_outcome.set()
                timeout = None if completion == "gate-locked" else 10
                assert await gate.wait_for_action(decision.action_id, timeout=timeout)
            finally:
                if completion == "gate-locked":
                    event.remove(engine, "before_cursor_execute", lock_gate_result)
    finally:
        release_outcome.set()
        await gate.shutdown_running()

    async with session_scope() as session:
        action = await session.get(Action, decision.action_id)
        if completion == "check-error":
            assert action.result["exit_code"] == exit_code
            broadcast.assert_any_await("defender", {"update_run": run_id, "status": "ok" if exit_code == 0 else "error"})
        elif completion == "restart":
            assert action.status == "failed" and action.result["error"] == gate.CANCELLED_ERROR
        elif completion == "gate-timeout":
            assert action.status == ("succeeded" if exit_code == 0 else "failed")
            assert action.result["exit_code"] == exit_code
            assert action.result["output"] == output
            assert (await session.get(UpdateRunRecord, run_id)).action_result is None
        else:
            assert attempts == 3 + patch.ACTION_RESULT_TRIES
            assert action.status == "failed" and action.result.get("exit_code") is None
            assert (await session.get(UpdateRunRecord, run_id)).action_result == saved_result

    restarted = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
    run = AsyncMock(wraps=loaded.ctx.exec.run)
    monkeypatch.setattr(loaded.ctx.exec, "run", run)
    resumed = await restarted.resume_interrupted()
    run.assert_not_awaited()
    async with session_scope() as session:
        action = await session.get(Action, decision.action_id)
        assert action.status == ("succeeded" if exit_code == 0 else "failed")
        assert action.result["success"] is (exit_code == 0)
        assert action.result["exit_code"] == exit_code
        assert action.result["output"] == output
        assert action.result == saved_result
        assert action.result["error"] != gate.CANCELLED_ERROR
        if exit_code is None:
            assert action.result["error"] == patch.LOST_MESSAGE
    assert resumed == (0 if completion == "gate-timeout" else 1)
    assert await restarted.resume_interrupted() == 0


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("exit_code", [0, 100])
async def test_shield_update_action_survives_restart_during_check(
    shield_api, db_session, monkeypatch, fake_probe, late, exit_code,
):
    from datetime import timedelta

    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord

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
        status="error" if late else "running", started_at=now, remote_id=run_id, action_id=action.id,
        late_until=now + timedelta(hours=1) if late else None,
    ))
    await db_session.commit()
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    output = f"{up.UPGRADE_DONE}\n" if exit_code == 0 else "Paket konnte nicht eingerichtet werden.\n"
    poll_command = patch.poll_as_root(run_id)
    fake_probe[poll_command] = (0, f"@@rc={exit_code}\n@@tail\n{output}", "")
    checking = asyncio.Event()

    async def check_host(host, *, refresh=True):
        checking.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(center, "check_host", check_host)
    task = asyncio.create_task(center.resume_interrupted())
    try:
        await asyncio.wait_for(checking.wait(), 10)
        async with session_scope() as session:
            record = await session.get(UpdateRunRecord, run_id)
            assert record.status == ("ok" if exit_code == 0 else "error")
            assert record.late_until is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    restarted = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
    run = AsyncMock(wraps=loaded.ctx.exec.run)
    monkeypatch.setattr(loaded.ctx.exec, "run", run)
    assert await restarted.resume_interrupted() == 0
    run.assert_not_awaited()
    await db_session.refresh(action)
    assert action.status == ("succeeded" if exit_code == 0 else "failed")
    assert action.result["success"] is (exit_code == 0)
    assert action.result["exit_code"] == exit_code
    assert action.result["output"] == output
    assert action.result["error"] != gate.INTERRUPTED_ERROR


