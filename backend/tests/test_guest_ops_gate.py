"""GuestOps sind nur während der passenden Aktionsausführung freigegeben."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from nodvard_sdk import ActionRequest, ActionResult, Actor, GateOutcome, GuestOps, GuestResult, Host, Risk

from nodvard_deck.core import gate
from nodvard_deck.ext.context import CapabilitiesHandle
from nodvard_deck.ext.runtime import ExtensionRuntime

HOST = Host(id="guest-1", name="gast", display_name="Gast", address="192.0.2.1")
CHANGES = (
    ("power", ("start", 60)),
    ("power", ("shutdown", 60)),
    ("snapshot_and_wait", ("nodvard-upd-test", 60)),
    ("delete_snapshot", ("nodvard-upd-test",)),
    ("rollback_and_restore", ("nodvard-upd-test", "running")),
)


@pytest.fixture
async def ops():
    provider = SimpleNamespace(**{
        name: AsyncMock(return_value=GuestResult(success=True))
        for name in ("power", "snapshot_and_wait", "delete_snapshot", "rollback_and_restore")
    })
    for name, result in (("guest_info", None), ("snapshots", []), ("storage_free", None), ("busy", None)):
        setattr(provider, name, AsyncMock(return_value=result))
    runtime = ExtensionRuntime()
    runtime.capabilities.provide("hypervisor", GuestOps, provider)
    handle = CapabilitiesHandle(runtime, "updates", ["hypervisor"])
    [wrapped] = await handle.query(GuestOps)
    return provider, wrapped


async def _approved(session, callback, *, host_id=HOST.id, risk=Risk.HIGH):
    results, errors = [], []

    class Executor:
        async def execute(self, request):
            try:
                results.append(await callback())
            except Exception as exc:
                errors.append(exc)
                raise
            return ActionResult(success=True)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gate, "find_executor", AsyncMock(return_value=Executor()))
        decision = await gate.propose(
            session, ext_id="updates", command_field=None,
            request=ActionRequest(
                action_type=f"test.guest_ops.{uuid4().hex}", host_ref=host_id, risk=risk,
                proposed_by=Actor.extension("updates"), reason="Gast-Freigabe prüfen",
            ),
        )
        assert decision.outcome == GateOutcome.REQUIRE_CONFIRMATION
        action, moved = await gate.approve(session, decision.action_id, user_id="test-user")
        if errors:
            raise errors[0]
        assert moved and action.status == "succeeded"
    return results[0]


@pytest.mark.parametrize("method,args", CHANGES)
async def test_changes_without_approval_never_reach_provider(ops, method, args):
    provider, wrapped = ops
    result = await getattr(wrapped, method)(HOST, *args)
    assert isinstance(result, GuestResult) and result.success is False
    assert "Für diesen Gast fehlt eine aktive Aktionsfreigabe" in result.error
    getattr(provider, method).assert_not_awaited()


@pytest.mark.parametrize("method,args", CHANGES)
@pytest.mark.parametrize("host_id", ["another-guest", None])
async def test_approval_must_name_this_guest(db_session, ops, method, args, host_id):
    provider, wrapped = ops
    result = await _approved(
        db_session, lambda: getattr(wrapped, method)(HOST, *args), host_id=host_id,
    )
    assert result.success is False and "Aktionsfreigabe" in result.error
    getattr(provider, method).assert_not_awaited()


@pytest.mark.parametrize("method,args", CHANGES)
async def test_high_approval_allows_changes_and_expires_after_execution(db_session, ops, method, args):
    provider, wrapped = ops
    result = await _approved(db_session, lambda: getattr(wrapped, method)(HOST, *args))
    assert result.success is True
    getattr(provider, method).assert_awaited_once_with(HOST, *args)
    getattr(provider, method).reset_mock()
    assert (await getattr(wrapped, method)(HOST, *args)).success is False
    getattr(provider, method).assert_not_awaited()


@pytest.mark.parametrize("risk", [Risk.LOW, Risk.MEDIUM, Risk.CRITICAL])
async def test_rollback_requires_high_action(db_session, ops, risk):
    provider, wrapped = ops
    result = await _approved(
        db_session, lambda: wrapped.rollback_and_restore(HOST, "nodvard-upd-test", "running"), risk=risk,
    )
    assert result.success is False and "Risikostufe HIGH" in result.error
    provider.rollback_and_restore.assert_not_called()
    provider.rollback_and_restore.assert_not_awaited()


@pytest.mark.parametrize("method,args", CHANGES[:-1])
async def test_low_action_rejects_other_changes(db_session, ops, method, args):
    provider, wrapped = ops
    result = await _approved(db_session, lambda: getattr(wrapped, method)(HOST, *args), risk=Risk.LOW)
    assert result.success is False and "Risikostufe MEDIUM" in result.error
    getattr(provider, method).assert_not_called()
    getattr(provider, method).assert_not_awaited()


@pytest.mark.parametrize("method,args", CHANGES[:-1])
@pytest.mark.parametrize("risk", [Risk.MEDIUM, Risk.CRITICAL])
async def test_medium_and_critical_actions_allow_other_changes(db_session, ops, method, args, risk):
    provider, wrapped = ops
    result = await _approved(db_session, lambda: getattr(wrapped, method)(HOST, *args), risk=risk)
    assert result.success is True
    getattr(provider, method).assert_awaited_once_with(HOST, *args)


@pytest.mark.parametrize("method,args", CHANGES)
async def test_ssh_read_access_does_not_authorize_guest_changes(ops, method, args):
    provider, wrapped = ops
    with gate.authorized_ssh(HOST.id, operations=frozenset({"command"}), ext_id="updates"):
        result = await getattr(wrapped, method)(HOST, *args)
    assert result.success is False
    getattr(provider, method).assert_not_awaited()


@pytest.mark.parametrize("method,args", CHANGES)
async def test_background_task_cannot_keep_approval(db_session, ops, method, args):
    provider, wrapped = ops
    resume = asyncio.Event()

    async def delayed():
        await resume.wait()
        return await getattr(wrapped, method)(HOST, *args)

    async def execute():
        return asyncio.create_task(delayed())

    pending = await _approved(db_session, execute)
    resume.set()
    assert (await pending).success is False
    getattr(provider, method).assert_not_awaited()


@pytest.mark.parametrize("method", ["guest_info", "snapshots", "storage_free", "busy"])
async def test_reads_are_free_through_wrapper(ops, method):
    provider, wrapped = ops
    assert isinstance(wrapped, GuestOps) and wrapped is not provider
    assert await getattr(wrapped, method)(HOST) is getattr(provider, method).return_value
    getattr(provider, method).assert_awaited_once_with(HOST)


async def test_query_respects_requires_and_legacy_provider_ids(ops):
    provider, _ = ops
    runtime = ExtensionRuntime()
    runtime.capabilities.provide("hypervisor", GuestOps, provider)
    assert await CapabilitiesHandle(runtime, "updates", []).query(GuestOps) == []
    runtime.legacy_owner = {"old-hypervisor": "hypervisor"}
    [wrapped] = await CapabilitiesHandle(runtime, "updates", ["old-hypervisor"]).query(GuestOps)
    assert isinstance(wrapped, GuestOps) and wrapped is not provider


@pytest.mark.parametrize("requires", [["hypervisor"], ["old-hypervisor>=0.1"]])
async def test_query_wraps_guest_ops_and_hides_execution_protocols(ops, requires):
    from nodvard_sdk.capabilities import ActionExecutor, CommandRunner

    from nodvard_deck.ext.context import _DelegatedGuestOps

    provider, _ = ops
    executor = SimpleNamespace(action_types=frozenset({"test.change"}), execute=AsyncMock(), dry_run=AsyncMock())
    runner = SimpleNamespace(run=AsyncMock())
    runtime = ExtensionRuntime()
    runtime.legacy_owner = {"old-hypervisor": "hypervisor"}
    for protocol, implementation in ((GuestOps, provider), (ActionExecutor, executor), (CommandRunner, runner)):
        runtime.capabilities.provide("hypervisor", protocol, implementation)
        assert runtime.capabilities.query(protocol) == [implementation]
    handle = CapabilitiesHandle(runtime, "updates", requires)

    assert await CapabilitiesHandle(runtime, "updates", []).query(GuestOps) == []
    [wrapped] = await handle.query(GuestOps)
    assert isinstance(wrapped, _DelegatedGuestOps) and wrapped is not provider
    assert (await wrapped.power(HOST, "shutdown", 60)).success is False
    provider.power.assert_not_awaited()
    assert await handle.query(ActionExecutor) == []
    assert await handle.query(CommandRunner) == []
    executor.execute.assert_not_awaited()
    runner.run.assert_not_awaited()


async def test_execution_keeps_action_type_and_risk(db_session):
    async def inspect():
        execution = gate._execution.get()
        assert execution.action_type.startswith("test.guest_ops.")
        assert execution.risk == Risk.MEDIUM

    await _approved(db_session, inspect, risk=Risk.MEDIUM)
