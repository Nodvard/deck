"""Gespeicherte Shield-Ergebnisse und abgelaufene Nachprüfungen."""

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


@pytest.mark.parametrize("state", [
    "unknown", "confirmed", "unlinked", "elapsed-success", "elapsed-unknown", "elapsed-schedule",
    "missing", "lost", "unconfirmed-loss",
])
async def test_shield_expired_follow_checks_the_remote_outcome(
    shield_api, db_session, monkeypatch, fake_probe, state,
):
    from datetime import timedelta

    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord

    loaded = get_extension_runtime().loaded["shield"]
    run_id = "upd_0123456789abcdef"
    now = datetime.now(UTC)
    elapsed_in_process = state.startswith("elapsed-")
    scheduled = state == "elapsed-schedule"
    unknown = {"success": False, "error": gate.INTERRUPTED_ERROR}
    action_result = {"success": False, "exit_code": 100} if state == "confirmed" else unknown
    action = Action(
        ext_id="shield", action_type=ACTION_UPGRADE, host_id=shield_api.host.id, payload={}, risk="high",
        status="failed", proposed_by_type="user", proposed_by_id="owner", reason="Paket-Update", result=action_result,
    )
    db_session.add(action)
    await db_session.flush()
    db_session.add(UpdateRunRecord(
        id=run_id, host_id=shield_api.host.id, host_name="Server", mode="all", trigger="schedule" if scheduled else "manual",
        status="running" if elapsed_in_process else "error", started_at=now - timedelta(hours=4), remote_id=run_id,
        action_id=None if scheduled or state == "unlinked" else action.id,
        late_until=None if elapsed_in_process else now - timedelta(hours=1),
    ))
    await db_session.commit()
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patch, "POLL_INTERVAL_S", 0)
    poll_command = patch.poll_as_root(run_id)
    fake_probe[poll_command] = (0, "@@running\n@@tail\n", "")
    center = loaded.instance._updates
    if elapsed_in_process:
        monkeypatch.setattr(patch, "RESUME_MIN_WAIT_S", 0)
        monkeypatch.setattr(patch, "LATE_FOLLOW_S", 0)
        fake_probe[poll_command] = (None, "", "")
        fake_probe[up.status_command(refresh=False)] = (0, "@@pm\napt\n@@list\nrc list 0\n@@end\n", "")
        assert await center.resume_interrupted() == 1
        await asyncio.wait_for(asyncio.gather(*center._late), timeout=5)
        assert not center.provisional(run_id)
        assert not center._busy
        if scheduled:
            async with session_scope() as session:
                record = await session.get(UpdateRunRecord, run_id)
                assert record.status == "error" and record.late_until is None
        center = patch.UpdateCenter(loaded.ctx, loaded.instance._defender)
        if state == "elapsed-success":
            fake_probe[poll_command] = (0, f"@@rc=0\n@@tail\n{up.UPGRADE_DONE}\n", "")
    final_answer = {"missing": "@@unknown", "lost": "@@lost", "unconfirmed-loss": "@@lost"}.get(state)
    if final_answer:
        fake_probe[poll_command] = (0, f"{final_answer}\n@@tail\n", "")
    original = loaded.ctx.exec.run

    async def probe(host, command, **kwargs):
        response = await original(host, command, **kwargs)
        if command == poll_command and state == "unconfirmed-loss":
            fake_probe[poll_command] = (0, "@@unknown\n@@tail\n", "")
        return response

    run = AsyncMock(wraps=probe)
    monkeypatch.setattr(loaded.ctx.exec, "run", run)

    await asyncio.wait_for(center.resume_interrupted(), timeout=5)
    expected_polls = 2 if final_answer else int(state == "unknown" or (elapsed_in_process and not scheduled))
    assert [call.args[1] for call in run.await_args_list].count(poll_command) == expected_polls
    assert await center.resume_interrupted() == 0
    await db_session.refresh(action)
    if state == "elapsed-success":
        assert action.status == "succeeded" and action.result["exit_code"] == 0
    elif state in ("missing", "lost"):
        assert action.status == "failed"
        assert action.result["error"] == (patch.MISSING_RUN_MESSAGE if state == "missing" else patch.LOST_MESSAGE)
    else:
        assert action.status == "failed" and action.result == action_result


@pytest.mark.parametrize("recover_on_retry", [False, True])
@pytest.mark.parametrize("exit_code", [0, 100])
async def test_shield_saved_update_result_retries_failed_action_correction(
    shield_api, db_session, monkeypatch, caplog, recover_on_retry, exit_code,
):
    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield.ids import ACTION_UPGRADE
    from nodvard_deck_ext_shield.models import UpdateRunRecord
    from nodvard_sdk import ActionResult
    from sqlalchemy.exc import OperationalError

    loaded = get_extension_runtime().loaded["shield"]
    center = loaded.instance._updates
    run_id = "upd_0123456789abcdef"
    output = "2 Paket(e) aktualisiert\n" if exit_code == 0 else "Paket konnte nicht eingerichtet werden.\n"
    output += "vertraulich-gespeicherte-ausgabe\n"
    saved_result = ActionResult(
        success=exit_code == 0, exit_code=exit_code, output=output,
        error=None if exit_code == 0 else output.strip(),
    ).model_dump(mode="json")
    action = Action(
        ext_id="shield", action_type=ACTION_UPGRADE, host_id=shield_api.host.id, payload={}, risk="high",
        status="executing", proposed_by_type="user", proposed_by_id="owner", reason="Paket-Update",
    )
    db_session.add(action)
    await db_session.flush()
    finished_at = datetime.now(UTC)
    db_session.add(UpdateRunRecord(
        id=run_id, host_id=shield_api.host.id, host_name="Server", mode="all", trigger="manual",
        status="ok" if exit_code == 0 else "error", started_at=finished_at, finished_at=finished_at,
        summary=output.strip(), output_tail=output, remote_id=run_id, action_id=action.id, action_result=saved_result,
    ))
    await db_session.commit()
    assert await gate.fail_interrupted_on_boot(db_session) == 1
    await db_session.commit()
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patch, "LATE_POLL_INTERVAL_S", 0)
    original = gate.finish_interrupted
    attempts = []

    async def locked(session, action_id, result):
        async with session_scope() as verify:
            record = await verify.get(UpdateRunRecord, run_id)
            attempts.append(record.action_result)
        if len(attempts) == 1 or not recover_on_retry:
            raise OperationalError(
                "UPDATE actions SET result = :result", {"result": result.model_dump(mode="json")},
                RuntimeError("database is locked"),
            )
        return await original(session, action_id, result)

    monkeypatch.setattr(gate, "finish_interrupted", locked)
    run = AsyncMock(wraps=loaded.ctx.exec.run)
    monkeypatch.setattr(loaded.ctx.exec, "run", run)
    assert await center.resume_interrupted() == 1
    assert len(attempts) == (2 if recover_on_retry else patch.ACTION_RESULT_TRIES)
    assert attempts == [saved_result] * len(attempts)
    run.assert_not_awaited()
    async with session_scope() as session:
        record = await session.get(UpdateRunRecord, run_id)
        assert record.status == ("ok" if exit_code == 0 else "error")
        assert record.summary == output.strip() and record.output_tail == output
        assert record.finished_at.replace(tzinfo=UTC) == finished_at and record.late_until is None
        assert record.action_result == (None if recover_on_retry else saved_result)
        action = await session.get(Action, action.id)
        if recover_on_retry:
            assert action.status == ("succeeded" if exit_code == 0 else "failed")
            assert action.result == saved_result
        else:
            assert action.status == "failed" and action.result["error"] == gate.INTERRUPTED_ERROR
    assert not center.busy(shield_api.host.id)
    assert "shield_update_action_finish_failed" in caplog.text
    assert "OperationalError" in caplog.text and "Fehlerkennung:" in caplog.text
    assert "vertraulich-gespeicherte-ausgabe" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_shield_invalid_saved_update_result_hides_values(shield_api, db_session, monkeypatch, caplog):
    from nodvard_deck_ext_shield import patching as patch
    from nodvard_deck_ext_shield.models import UpdateRunRecord

    loaded = get_extension_runtime().loaded["shield"]
    run_id = "upd_0123456789abcdef"
    saved_result = {"success": "vertraulich-ungueltiges-ergebnis", "output": "vertraulich-serverausgabe"}
    db_session.add(UpdateRunRecord(
        id=run_id, host_id=shield_api.host.id, host_name="Server", mode="all", trigger="manual",
        status="ok", started_at=datetime.now(UTC), remote_id=run_id, action_id="interrupted-action",
        action_result=saved_result,
    ))
    await db_session.commit()
    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    finish = AsyncMock(wraps=loaded.ctx.actions.finish_interrupted)
    monkeypatch.setattr(loaded.ctx.actions, "finish_interrupted", finish)
    assert await loaded.instance._updates.resume_interrupted() == 1
    finish.assert_not_awaited()
    async with session_scope() as session:
        assert (await session.get(UpdateRunRecord, run_id)).action_result == saved_result
    assert "shield_update_action_resume_failed" in caplog.text
    assert "ValidationError" in caplog.text and "Fehlerkennung:" in caplog.text
    assert "vertraulich-ungueltiges-ergebnis" not in caplog.text
    assert "vertraulich-serverausgabe" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize("outcome", [
    "lost", "lost-no-log", "missing", "succeeded", "late-start", "lost-ssh-error", "lost-incomplete",
])
async def test_shield_resume_records_update_outcome(shield_api, db_session, monkeypatch, fake_probe, outcome):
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
        status="executing", proposed_by_type="user", proposed_by_id="owner", reason="Paket-Update",
    )
    db_session.add(action)
    await db_session.flush()
    started_at = datetime.now(UTC) - timedelta(minutes=5) if outcome == "missing" else datetime.now(UTC)
    db_session.add(UpdateRunRecord(
        id=run_id, host_id=shield_api.host.id, host_name="Server", mode="all", trigger="manual",
        status="running", started_at=started_at, remote_id=run_id, action_id=action.id,
    ))
    await db_session.commit()
    assert await gate.fail_interrupted_on_boot(db_session) == 1
    await db_session.commit()
    await db_session.refresh(action)
    assert action.result["error"] == gate.INTERRUPTED_ERROR

    monkeypatch.setattr(patch, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patch, "POLL_INTERVAL_S", 0)
    poll_command = patch.poll_as_root(run_id)
    interrupted_probe = outcome in ("lost-ssh-error", "lost-incomplete")
    success = outcome in ("succeeded", "late-start") or interrupted_probe
    output = f"{up.UPGRADE_DONE}\n" if success else "Paketinstallation unterbrochen." if outcome == "lost" else ""
    first_status = "@@lost" if outcome.startswith("lost") else "@@unknown"
    poll_exit = 1 if outcome == "lost-no-log" else 0
    first_reply = (poll_exit, f"{first_status}\n@@tail\n" + (output if outcome == "lost" else ""), "")
    final_status = "@@rc=0" if success else first_status
    final_reply = (poll_exit, f"{final_status}\n@@tail\n{output}", "")
    fake_probe[poll_command] = first_reply
    fake_probe[up.status_command(refresh=False)] = (0, "@@pm\napt\n@@list\nrc list 0\n@@end\n", "")
    polls = 0
    original = loaded.ctx.exec.run

    async def run(host, command, **kwargs):
        nonlocal polls
        if command != poll_command:
            return await original(host, command, **kwargs)
        polls += 1
        if interrupted_probe and polls == 2:
            if outcome == "lost-ssh-error":
                raise OSError("SSH-Verbindung unterbrochen")
            fake_probe[poll_command] = (0, "@@lost", "")
        elif interrupted_probe and polls == 3:
            fake_probe[poll_command] = first_reply
        elif polls > (3 if interrupted_probe else 2 if outcome == "late-start" else 1):
            fake_probe[poll_command] = final_reply
        return await original(host, command, **kwargs)

    monkeypatch.setattr(loaded.ctx.exec, "run", run)

    assert await asyncio.wait_for(center.resume_interrupted(), 10) == 1
    assert polls == (4 if interrupted_probe else 3 if outcome == "late-start" else 2)
    error = {
        "lost": patch.LOST_MESSAGE,
        "lost-no-log": patch.LOST_MESSAGE,
        "missing": "Der Update-Lauf wurde auf dem Server nicht gefunden.",
    }.get(outcome)
    async with session_scope() as session:
        record = await session.get(UpdateRunRecord, run_id)
        assert record.status == ("ok" if success else "error")
        if error is not None:
            assert record.summary == error
        assert record.finished_at is not None and record.late_until is None
        assert record.action_result is None
    await db_session.refresh(action)
    assert action.status == ("succeeded" if success else "failed")
    assert action.result["error"] == error
    assert action.result["success"] is success and action.result["exit_code"] == (0 if success else None)
    assert action.result["output"] == (output or error)
    assert not action.result["detail"].get("outcome_pending")


