"""Update eines Proxmox-Gasts mit Snapshot vorher und der Rückweg auf diesen Snapshot."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from shield_test_helpers import FakeActions
from fastapi import FastAPI, HTTPException
from nodvard_deck.core import gate
from nodvard_deck.core.cron import cron_trigger
from nodvard_deck.ext.context import CapabilitiesHandle
from nodvard_deck.ext.runtime import ExtensionRuntime
from nodvard_sdk import ActionRequest, Actor, GateDecision, GateOutcome, GuestOps, GuestResult, Host, Risk
from nodvard_sdk.actions import ActionStatus
from nodvard_sdk.types import GuestInfo, GuestReadError, GuestSnapshot, StorageFree
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"
LEAK = "pve-task-text-7731"
OLD = "nodvard-upd-20260101-030000"


@pytest.fixture
def gr(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_shield import guest_runs

    yield guest_runs
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def _guest(vmid="101", *, kind="lxc", cred=True, tags=(), node="pve", provider="proxmox") -> Host:
    return Host(
        id=f"g{vmid}", name=f"proxmox-a-{kind}-{vmid}", display_name=f"gast-{vmid}", address="192.0.2.5",
        os_family="linux", kind=kind, provider_ext_id=provider, provider_ref=f"a/{kind}/{node}/{vmid}",
        has_credential=cred, tags=list(tags), metadata={"connection": "a", "node": node, "vmid": vmid},
    )


class FakeOps:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.info: GuestInfo | None = GuestInfo(kind="lxc", vmid="101", node="pve", power="running")
        self.info_after: GuestInfo | None | str = "same"
        self.node_busy: str | GuestReadError | None = None
        self.free: StorageFree | None = StorageFree(storage="local", free_bytes=50, total_bytes=100, free_percent=50.0)
        self.present: list[str] | GuestReadError = []
        self.results: dict[str, GuestResult] = {}
        self.snapshot_gate: asyncio.Event | None = None
        self.left_after_failure = False
        self.snapshot_entered = asyncio.Event()

    def _result(self, method: str) -> GuestResult:
        return self.results.get(method, GuestResult(success=True))

    async def guest_info(self, host):
        self.calls.append(("info", host.id))
        after = any(call[0] == "snapshot" for call in self.calls)
        return self.info if not after or self.info_after == "same" else self.info_after

    async def busy(self, host):
        self.calls.append(("busy", host.id))
        return self.node_busy

    async def storage_free(self, host):
        self.calls.append(("free", host.id))
        return self.free

    async def snapshots(self, host):
        self.calls.append(("snapshots", host.id))
        if isinstance(self.present, GuestReadError):
            return self.present
        return [GuestSnapshot(name=name) for name in self.present]

    async def snapshot_and_wait(self, host, name, timeout_s):
        self.calls.append(("snapshot", host.id, name, timeout_s))
        self.snapshot_entered.set()
        if self.snapshot_gate is not None:
            await self.snapshot_gate.wait()
        result = self._result("snapshot")
        if (result.success or self.left_after_failure) and isinstance(self.present, list):
            self.present.append(name)
        return result

    async def delete_snapshot(self, host, name):
        self.calls.append(("delete", host.id, name))
        return self._result("delete")

    async def power(self, host, action, timeout_s):
        self.calls.append(("power", host.id, action))
        return self._result("power")

    async def rollback_and_restore(self, host, name, restore_power):
        self.calls.append(("rollback", host.id, name, restore_power))
        return self._result("rollback")

    def did(self, kind: str) -> list[tuple]:
        return [call for call in self.calls if call[0] == kind]


class FakeUpdates:
    def __init__(self, gr_module, ops: FakeOps) -> None:
        from nodvard_deck_ext_shield import updates as up

        self._up = up
        self._ops = ops
        self.busy_hosts: set[str] = set()
        self.executed: list[tuple] = []
        self.result = up.UpgradeResult(ok=True, upgraded=3, summary="3 Pakete aktualisiert.")
        self.blocked: dict[str, str] = {}
        self.dashboard: bool | None = False
        self.plan_error: Exception | None = None
        self.held: dict[str, str] = {}
        self.provisional_runs: set[str] = set()
        self.forgotten: list[tuple[str, bool]] = []
        self.forget_error: Exception | None = None

    def busy(self, host_id):
        return host_id in self.busy_hosts or host_id in self.held

    def hold(self, host_id, label):
        if self.busy(host_id):
            return False
        self.held[host_id] = label
        return True

    def release(self, host_id, label):
        if self.held.get(host_id) == label:
            del self.held[host_id]

    def provisional(self, run_id):
        return run_id in self.provisional_runs

    async def execute_run(self, run_id, host, mode, *, command, held, plan=None):
        assert self.held.get(host.id) == held
        self._ops.calls.append(("update", host.id))
        self.executed.append((run_id, host.id, mode, command, plan))
        return self.result, "ausgabe", 0 if self.result.ok else 1

    async def blocked_packages(self, host):
        return self.blocked

    async def forget_status(self, host, *, recheck):
        if self.forget_error is not None:
            raise self.forget_error
        self.forgotten.append((host.id, recheck))

    async def may_run_dashboard(self, host):
        return self.dashboard

    async def plan(self, host, mode):
        if self.plan_error is not None:
            raise self.plan_error
        return "apt", ["openssl"] if mode == "security" else []


class Env:
    def __init__(self, gr_module, hosts: list[Host]) -> None:
        from nodvard_deck_ext_shield.defender_api import ActionCommands

        self.gr = gr_module
        self.hosts = {h.id: h for h in hosts}
        self.ops: FakeOps | None = FakeOps()
        self.audit: list[dict] = []
        self.proposals: list[ActionRequest] = []
        self.settings: dict = {}
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.updates = FakeUpdates(gr_module, self.ops)
        self.commands = ActionCommands(SimpleNamespace())
        self.ctx = SimpleNamespace(
            db=SimpleNamespace(session=self._session),
            hosts=SimpleNamespace(get=self._get),
            capabilities=SimpleNamespace(query=self._query),
            audit=SimpleNamespace(log=self._log),
            ws=SimpleNamespace(broadcast=AsyncMock()),
            settings=SimpleNamespace(get=self._settings),
            actions=FakeActions(propose=self._propose),
            api=SimpleNamespace(current_actor=lambda: Actor.user("u1", "nico"), require_permission=lambda _p: lambda: None),
        )
        self.runs = gr_module.GuestRuns(self.ctx, self.updates, self.commands)
        self.tasks: set[asyncio.Task] = set()

    def background(self, coroutine):
        task = asyncio.ensure_future(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def close(self):
        tasks = {*self.tasks, *self.runs._follows,
                 *getattr(self.updates, "_late", ()), *getattr(self.updates, "_running", ())}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.engine.dispose()

    async def start(self) -> None:
        from nodvard_deck_ext_shield.models import Base

        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    @asynccontextmanager
    async def _session(self):
        async with self._sessions() as db:
            yield db
            await db.commit()

    async def _get(self, host_id):
        return self.hosts.get(host_id)

    async def _query(self, protocol):
        assert protocol is GuestOps
        return [self.ops] if self.ops is not None else []

    async def _log(self, **entry):
        self.audit.append(entry)

    async def _settings(self):
        return self.settings

    async def _propose(self, req, *, wait_s=None):
        self.proposals.append(req)
        return GateDecision(action_id=f"a{len(self.proposals)}", outcome=GateOutcome.REQUIRE_CONFIRMATION,
                            status=ActionStatus.PROPOSED, rule="autonomy:propose")

    async def payload(self, host: Host, mode: str = "all", **extra) -> dict:
        from nodvard_deck_ext_shield.ids import ACTION_UPGRADE

        fields = {"mode": mode, "manager": "apt", "packages": ["openssl"] if mode == "security" else [], **extra}
        return {**fields, "command": await self.commands.build(ACTION_UPGRADE, host, fields)}

    async def upgrade(self, host: Host, payload: dict | None = None, risk: Risk = Risk.MEDIUM):
        from nodvard_deck_ext_shield.ids import ACTION_GUEST_UPGRADE

        return await self.runs.upgrade(host, ActionRequest(
            action_type=ACTION_GUEST_UPGRADE, host_ref=host.id, payload=payload or await self.payload(host), risk=risk,
            proposed_by=Actor.user("u1", "nico"), reason="Test",
        ))

    async def rollback(self, host: Host, payload: dict, risk: Risk = Risk.HIGH):
        from nodvard_deck_ext_shield.ids import ACTION_GUEST_ROLLBACK

        return await self.runs.rollback(host, ActionRequest(
            action_type=ACTION_GUEST_ROLLBACK, host_ref=host.id, payload=payload, risk=risk,
            proposed_by=Actor.user("u1", "nico"), reason="Test",
        ))

    async def discard(self, host: Host, payload: dict, risk: Risk = Risk.MEDIUM):
        from nodvard_deck_ext_shield.ids import ACTION_GUEST_DISCARD

        return await self.runs.discard(host, ActionRequest(
            action_type=ACTION_GUEST_DISCARD, host_ref=host.id, payload=payload, risk=risk,
            proposed_by=Actor.user("u1", "nico"), reason="Test",
        ))

    async def rows(self) -> list:
        from nodvard_deck_ext_shield.models import GuestRunRecord
        from sqlalchemy import select

        async with self._session() as db:
            return list((await db.execute(select(GuestRunRecord).order_by(GuestRunRecord.started_at))).scalars())

    async def add_run(self, host: Host, *, status="ok", snapshot: str | None = OLD, age_h: float = 1.0,
                      update_run_id: str | None = None, run_id: str | None = None) -> str:
        from nodvard_deck_ext_shield.models import GuestRunRecord

        run_id = run_id or f"gst_{status}_{int(age_h * 100)}"
        async with self._session() as db:
            db.add(GuestRunRecord(
                id=run_id, host_id=host.id, host_name=host.name, connection="a", node="pve", kind="lxc", vmid="101",
                way="ssh", was_running=True, snapshot=snapshot, status=status, upgraded=0,
                update_run_id=update_run_id, started_at=datetime.now(UTC) - timedelta(hours=age_h),
            ))
        return run_id

    async def add_update_run(self, run_id: str, host: Host, status: str, upgraded: int = 0) -> None:
        from nodvard_deck_ext_shield.models import UpdateRunRecord

        async with self._session() as db:
            db.add(UpdateRunRecord(id=run_id, host_id=host.id, host_name=host.name, mode="all", trigger="manual",
                                   status=status, upgraded=upgraded, started_at=datetime.now(UTC)))


@pytest.fixture
async def env(gr):
    env = Env(gr, [_guest("101"), _guest("102"), _guest("201", node="berg")])
    await env.start()
    try:
        yield env
    finally:
        await env.close()


G1 = _guest("101")


async def test_env_closes_background_tasks_before_disposing_the_engine(env, monkeypatch):
    finished = asyncio.Event()
    entered = asyncio.Event()

    async def follow():
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            finished.set()

    task = env.background(follow())
    env.runs._follows.add(task)
    await entered.wait()
    dispose = env.engine.dispose

    async def checked_dispose(engine):
        assert task.done() and finished.is_set()
        await dispose()

    monkeypatch.setattr(type(env.engine), "dispose", checked_dispose)
    await env.close()


async def test_wait_until_waits_for_a_delayed_state():
    ready = asyncio.Event()
    handle = asyncio.get_running_loop().call_later(0.15, ready.set)
    try:
        await _wait_until(ready.is_set, "Zustand wurde nicht erreicht")
        assert ready.is_set()
    finally:
        handle.cancel()


async def test_wait_until_reports_the_missing_state():
    with pytest.raises(AssertionError, match="Zustand wurde nicht erreicht"):
        await _wait_until(lambda: False, "Zustand wurde nicht erreicht", timeout=0)


async def test_wait_for_status_waits_for_the_update_hold():
    ready = asyncio.Event()
    row = SimpleNamespace(status="updating")
    env = SimpleNamespace(rows=AsyncMock(return_value=[row]), updates=SimpleNamespace(busy=lambda _: ready.is_set()))
    handle = asyncio.get_running_loop().call_later(0.15, ready.set)
    try:
        assert await _wait_for_status(env, "updating", busy=True) is row
        assert ready.is_set()
    finally:
        handle.cancel()


# --- Ablauf ----------------------------------------------------------------------------------------


async def test_snapshot_comes_before_the_update_and_the_run_is_recorded(env, gr):
    result = await env.upgrade(G1)
    assert result.success, result.error
    assert [call[0] for call in env.ops.calls] == ["info", "busy", "free", "snapshot", "update", "info"]
    _, host_id, name, timeout_s = env.ops.did("snapshot")[0]
    assert host_id == "g101" and gr.SNAPSHOT_RE.fullmatch(name) and timeout_s == gr.SNAPSHOT_TIMEOUT_S
    [row] = await env.rows()
    assert (row.status, row.snapshot, row.upgraded, row.way, row.node, row.vmid) == ("ok", name, 3, "ssh", "pve", "101")
    assert row.update_run_id == env.updates.executed[0][0] and row.finished_at is not None
    assert row.proposed_by == "nico"
    payload = await env.payload(G1)
    assert env.updates.executed[0][2:4] == ("all", payload["command"])
    steps = [(entry["action"], entry["detail"]["step"], entry["outcome"]) for entry in env.audit]
    assert steps == [("shield.guest_update", "snapshot", "success"), ("shield.guest_update", "done", "success")]
    assert all(entry["target_id"] == "g101" and entry["correlation_id"] == row.id for entry in env.audit)


@pytest.mark.parametrize("error", [f"Snapshot fehlgeschlagen: {LEAK}", "Snapshot ist nach 600s noch nicht fertig."])
async def test_failed_or_unfinished_snapshot_means_no_update(env, gr, error):
    env.ops.results["snapshot"] = GuestResult(success=False, error=error)
    result = await env.upgrade(G1)
    assert not result.success and result.error.startswith(gr.SNAPSHOT_FAILED.split('{')[0])
    assert env.ops.did('snapshot')[0][2] in result.error
    assert env.updates.executed == []
    [row] = await env.rows()
    assert (row.status, row.snapshot, row.summary) == ("error", None, result.error)
    assert (await env.runs.list(show_output=True))[0]["can_rollback"] is False
    assert LEAK not in str(result) + str(env.audit) + str(row.summary)


async def test_failed_update_keeps_the_snapshot_and_never_rolls_back_by_itself(env, gr):
    from nodvard_deck_ext_shield import updates as up

    env.updates.result = up.UpgradeResult(ok=False, summary=f"E: dpkg {LEAK}", public_summary="Update fehlgeschlagen.")
    result = await env.upgrade(G1)
    name = env.ops.did("snapshot")[0][2]
    assert not result.success and name in result.error
    assert env.ops.did("rollback") == [] and env.ops.did("delete") == [] and env.ops.did("power") == []
    [row] = await env.rows()
    assert (row.status, row.snapshot) == ("error", name)
    assert (await env.runs.list(show_output=True))[0]["can_rollback"] is True
    assert LEAK not in str(result.error) + str(env.audit) + str(row.summary)


@pytest.mark.parametrize("after", [None, GuestInfo(kind="lxc", vmid="101", node="pve", power="stopped")])
async def test_guest_not_running_after_the_update_is_an_error(env, gr, after):
    env.ops.info_after = after
    result = await env.upgrade(G1)
    [row] = await env.rows()
    assert not result.success and row.status == "error" and row.snapshot is not None
    assert env.ops.did("rollback") == []


async def test_update_still_running_keeps_the_run_open_and_is_followed(env, gr, monkeypatch):
    from nodvard_deck_ext_shield import updates as up

    monkeypatch.setattr(gr, "FOLLOW_INTERVAL_S", 0.01)
    env.updates.result = up.UpgradeResult(ok=False, summary="Keine Rückmeldung mehr", timed_out=True)
    result = await env.upgrade(G1)
    [row] = await env.rows()
    assert not result.success and row.status == "updating"
    await env.add_update_run(row.update_run_id, G1, "ok", upgraded=5)
    for _ in range(100):
        await asyncio.sleep(0.01)
        [row] = await env.rows()
        if row.status != "updating":
            break
    assert (row.status, row.upgraded) == ("ok", 5)


# --- Vorprüfung ------------------------------------------------------------------------------------


@pytest.mark.parametrize(("change", "message"), [
    (lambda ops: setattr(ops, "info", None), "UNREADABLE"),
    (lambda ops: setattr(ops, "info", GuestInfo(kind="lxc", vmid="101", node="pve", power="running", locked="backup")), "LOCKED"),
    (lambda ops: setattr(ops, "info", GuestInfo(kind="lxc", vmid="101", node="pve", power="stopped")), "NOT_RUNNING"),
    (lambda ops: setattr(ops, "node_busy", "Auf dem Knoten läuft eine Sicherung."), "NODE_BUSY"),
    (lambda ops: setattr(ops, "node_busy", GuestReadError(error=LEAK)), "UNREADABLE"),
    (lambda ops: setattr(ops, "free", StorageFree(storage="s", free_bytes=149, total_bytes=1000, free_percent=14.9)), "LOW_SPACE"),
])
async def test_precheck_stops_before_anything_changes(env, gr, change, message):
    change(env.ops)
    result = await env.upgrade(G1)
    assert not result.success and result.error == getattr(gr, message)
    assert env.ops.did("snapshot") == [] and env.updates.executed == []
    [row] = await env.rows()
    assert row.status == "error" and row.snapshot is None


@pytest.mark.parametrize("free", [None, StorageFree(storage="s", free_bytes=15, total_bytes=100, free_percent=15.0)])
async def test_unknown_or_sufficient_space_goes_ahead(env, free):
    env.ops.free = free
    assert (await env.upgrade(G1)).success


async def test_provider_exception_in_precheck_is_contained(env, gr):
    env.ops.guest_info = AsyncMock(side_effect=RuntimeError(LEAK))
    result = await env.upgrade(G1)
    assert result.error == gr.UNREADABLE and env.ops.did("snapshot") == []


# --- Bindung an den Gast und an den freigegebenen Befehl -------------------------------------------


@pytest.mark.parametrize(("host", "message"), [
    (_guest("101", provider="docker"), "NOT_A_GUEST"),
    (Host(id="n1", name="pve", display_name="pve", address="192.0.2.2", kind="proxmox", provider_ext_id="proxmox", provider_ref="a/node/pve",
          has_credential=True), "NOT_A_GUEST"),
    (_guest("101", cred=False), "NO_DIRECT_ACCESS"),
])
async def test_only_guests_with_direct_access_are_updated(env, gr, host, message):
    result = await env.upgrade(host, await env.payload(G1))
    assert result.error == getattr(gr, message)
    assert env.ops.calls == [] and env.updates.executed == [] and await env.rows() == []


async def test_changed_command_is_refused(env):
    from nodvard_deck_ext_shield.defender_api import STALE_MESSAGE

    payload = {**await env.payload(G1), "command": "apt-get -y dist-upgrade"}
    result = await env.upgrade(G1, payload)
    assert result.error == STALE_MESSAGE and env.ops.calls == [] and await env.rows() == []


async def test_cleanup_mode_is_not_a_guest_run(env):
    from nodvard_deck_ext_shield.defender_api import STALE_MESSAGE

    result = await env.upgrade(G1, await env.payload(G1, mode="cleanup"))
    assert result.error == STALE_MESSAGE and env.ops.calls == []


async def test_missing_fields_are_refused(env):
    result = await env.upgrade(G1, {"mode": "all", "command": "x"})
    assert not result.success and env.ops.calls == []


async def test_without_the_proxmox_module_nothing_runs(env, gr):
    env.ops = None
    result = await env.upgrade(G1)
    assert result.error == gr.NO_PROXMOX and env.updates.executed == []


async def test_busy_update_center_is_refused_before_the_snapshot(env):
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    env.updates.busy_hosts.add("g101")
    result = await env.upgrade(G1)
    assert result.error == BUSY_MESSAGE and env.ops.calls == []


async def test_second_run_for_the_same_guest_is_refused(env, gr):
    await env.add_run(G1, status="updating")
    result = await env.upgrade(G1)
    assert result.error == gr.RUN_ACTIVE and env.ops.calls == []


async def test_held_back_security_package_is_refused_before_the_snapshot(env):
    env.updates.blocked = {"openssl": "zurückgehalten"}
    result = await env.upgrade(G1, await env.payload(G1, mode="security"))
    assert not result.success and "openssl" in result.error
    assert env.ops.calls == [] and env.updates.executed == []


async def test_two_approvals_for_one_guest_make_one_run(env, gr):
    env.ops.snapshot_gate = asyncio.Event()
    first = asyncio.ensure_future(env.upgrade(G1))
    second = asyncio.ensure_future(env.upgrade(G1))
    await asyncio.wait_for(env.ops.snapshot_entered.wait(), 5)
    assert (await asyncio.wait_for(second, 5)).error == gr.RUN_ACTIVE
    env.ops.snapshot_gate.set()
    results = await asyncio.gather(first, second)
    assert sorted(r.success for r in results) == [False, True]
    assert [r.error for r in results if not r.success] == [gr.RUN_ACTIVE]
    assert len(env.ops.did("snapshot")) == 1 and len(env.updates.executed) == 1 and len(await env.rows()) == 1


@pytest.mark.parametrize(("gate_at", "status"), [("snapshot", "error"), ("update", "updating")])
async def test_cancelled_run_does_not_keep_the_guest_locked(env, gr, monkeypatch, gate_at, status):
    monkeypatch.setattr(gr, "FOLLOW_INTERVAL_S", 0.01)
    hold = asyncio.Event()
    if gate_at == "snapshot":
        env.ops.snapshot_gate = hold
    else:
        entered = asyncio.Event()

        async def execute_run(run_id, host, mode, *, command, held, plan=None):
            await env.add_update_run(run_id, host, "running")
            entered.set()
            await hold.wait()

        env.updates.execute_run = execute_run
    task = asyncio.ensure_future(env.upgrade(G1))
    await asyncio.wait_for((env.ops.snapshot_entered if gate_at == "snapshot" else entered).wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [row] = await env.rows()
    assert row.status == status
    if status == "error":
        assert row.summary.startswith(gr.CANCELLED) and row.snapshot is None and not await env.runs.active_run("g101")
    else:
        # Das Einspielen läuft auf dem Server weiter; sein Ergebnis schließt den Lauf.
        from nodvard_deck_ext_shield.models import UpdateRunRecord

        async with env._session() as db:
            (await db.get(UpdateRunRecord, row.update_run_id)).status = "error"
        row = await _wait_for_status(env, "error")
        assert row.status == "error" and row.snapshot is not None
    assert "g101" not in env.runs._claimed


async def test_following_gives_up_with_an_error_instead_of_hanging(env, gr, monkeypatch):
    monkeypatch.setattr(gr, "FOLLOW_INTERVAL_S", 0.01)
    monkeypatch.setattr(gr, "FOLLOW_MAX_S", 0.03)
    await env.add_run(G1, status="updating", update_run_id="upd_lang", run_id="r-lang")
    await env.add_update_run("upd_lang", G1, "running")
    await env.runs.resume_interrupted()
    # Unter Last braucht das Nachverfolgen länger als feste 0,2 s: warten, bis der Lauf aufgegeben hat
    async with asyncio.timeout(10):
        while True:
            [row] = await env.rows()
            if row.status != "updating":
                break
            await asyncio.sleep(0.05)
    assert row.status == "error" and OLD in row.summary


# --- Reihenfolge je Knoten -------------------------------------------------------------------------


async def test_guests_on_one_node_run_one_after_another(env):
    env.ops.snapshot_gate = asyncio.Event()
    first = asyncio.ensure_future(env.upgrade(_guest("101")))
    second = asyncio.ensure_future(env.upgrade(_guest("102")))
    other_node = asyncio.ensure_future(env.upgrade(_guest("201", node="berg")))
    async with asyncio.timeout(5):
        while len(env.ops.did("snapshot")) < 2:
            await asyncio.sleep(0.01)
    assert {call[1] for call in env.ops.did("snapshot")} == {"g101", "g201"}
    assert {row.host_id: row.status for row in await env.rows()}["g102"] == "queued"
    env.ops.snapshot_gate.set()
    assert all(result.success for result in await asyncio.gather(first, second, other_node))
    order = [call for call in env.ops.calls if call[1] in ("g101", "g102") and call[0] in ("snapshot", "update")]
    assert [(call[0], call[1]) for call in order] == [("snapshot", "g101"), ("update", "g101"), ("snapshot", "g102"), ("update", "g102")]


async def test_waiting_for_the_node_has_a_limit(env, gr, monkeypatch):
    monkeypatch.setattr(gr, "QUEUE_WAIT_S", 0.05)
    env.ops.snapshot_gate = asyncio.Event()
    first = asyncio.ensure_future(env.upgrade(_guest("101")))
    await asyncio.wait_for(env.ops.snapshot_entered.wait(), 5)
    result = await env.upgrade(_guest("102"))
    assert result.error == gr.QUEUE_TIMEOUT
    assert {call[1] for call in env.ops.did("snapshot")} == {"g101"}
    env.ops.snapshot_gate.set()
    assert (await first).success


# --- Aufräumen -------------------------------------------------------------------------------------


async def test_cleanup_removes_only_snapshots_of_own_finished_runs(env):
    failed = "nodvard-upd-20260102-030000"
    await env.add_run(G1, status="error", snapshot=failed, age_h=72)
    await env.add_run(G1, status="ok", snapshot=OLD, age_h=48)
    await env.add_run(_guest("102"), status="ok", snapshot="nodvard-upd-20260103-030000", age_h=12)
    env.ops.present = [OLD, failed, "nodvard-upd-20260103-030000", "nodvard-upd-fremd", "vor-umbau"]
    assert (await env.upgrade(G1)).success
    assert [call[2] for call in env.ops.did("delete")] == [OLD]
    by_snapshot = {row.snapshot for row in await env.rows() if row.host_id == "g101"}
    assert failed in by_snapshot and OLD not in by_snapshot
    assert ("shield.guest_update", "cleanup") in {(e["action"], e["detail"]["step"]) for e in env.audit}


async def test_cleanup_ignores_names_outside_the_pattern(env):
    await env.add_run(G1, status="ok", snapshot="vor-umbau", age_h=48)
    env.ops.present = ["vor-umbau"]
    assert (await env.upgrade(G1)).success
    assert env.ops.did("delete") == []


async def test_cleanup_failure_does_not_fail_the_run(env):
    await env.add_run(G1, status="ok", snapshot=OLD, age_h=48)
    env.ops.present = [OLD]
    env.ops.results["delete"] = GuestResult(success=False, error=LEAK)
    assert (await env.upgrade(G1)).success
    assert OLD in {row.snapshot for row in await env.rows()}


async def test_unreadable_snapshot_list_deletes_nothing(env):
    await env.add_run(G1, status="ok", snapshot=OLD, age_h=48)
    env.ops.present = GuestReadError(error=LEAK)
    assert (await env.upgrade(G1)).success
    assert env.ops.did("delete") == []


async def test_next_run_cleans_up_after_an_update_that_ended_late(env, gr, gated):
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_GUEST_UPGRADE

    late = "nodvard-upd-20260110-030000"
    await env.add_run(G1, status="ok", snapshot=OLD, age_h=48)
    await env.add_run(G1, status="ok", snapshot=late, age_h=24, update_run_id="upd_spaet")
    env.ops.present = [OLD, late]
    env.updates.result = up.UpgradeResult(ok=False, summary="kaputt", public_summary="Update fehlgeschlagen.")
    assert (await gated(ACTION_GUEST_UPGRADE, await env.payload(G1), Risk.MEDIUM)).status == "failed"
    assert [call[2] for call in env.ops.did("delete")] == [OLD]
    snapshots = {row.snapshot for row in await env.rows()}
    assert late in snapshots and OLD not in snapshots


async def test_cleanup_before_the_snapshot_keeps_the_newest_way_back(env):
    await env.add_run(G1, status="ok", snapshot=OLD, age_h=24)
    env.ops.present = [OLD]
    env.ops.results["snapshot"] = GuestResult(success=False, error=LEAK)
    assert not (await env.upgrade(G1)).success
    assert env.ops.did("delete") == [] and OLD in {row.snapshot for row in await env.rows()}


# --- Nach einem fehlgeschlagenen Lauf erst entscheiden ---------------------------------------------


async def _failed_first_run(env) -> str:
    from nodvard_deck_ext_shield import updates as up

    env.updates.result = up.UpgradeResult(ok=False, summary="kaputt", public_summary="Update fehlgeschlagen.")
    assert not (await env.upgrade(G1)).success
    env.updates.result = up.UpgradeResult(ok=True, upgraded=1, summary="1 Paket aktualisiert.")
    return env.ops.did("snapshot")[0][2]


async def test_second_try_after_a_failed_update_keeps_the_way_back(env, gr):
    good = await _failed_first_run(env)
    again = await env.upgrade(G1)
    assert again.error == gr.PENDING.format(snapshot=good)
    assert len(env.ops.did("snapshot")) == 1 and len(env.updates.executed) == 1 and len(await env.rows()) == 1
    [row] = await env.rows()
    assert (await env.rollback(G1, _rollback_payload(row.id, snapshot=good))).success
    assert env.ops.did("rollback") == [("rollback", "g101", good, "running")]
    assert (await env.upgrade(G1)).success


async def test_discarding_the_snapshot_allows_a_new_update(env, gr):
    good = await _failed_first_run(env)
    [row] = await env.rows()
    result = await env.discard(G1, {"run_id": row.id, "snapshot": good})
    assert result.success, result.error
    assert env.ops.did("delete") == [("delete", "g101", good)]
    [row] = await env.rows()
    assert (row.status, row.snapshot) == ("error", None)
    assert ("shield.guest_discard", "success") in {(e["action"], e["outcome"]) for e in env.audit}
    assert (await env.runs.list(show_output=True))[0]["can_rollback"] is False
    assert (await env.upgrade(G1)).success


async def test_upgrade_route_refuses_while_a_failed_run_keeps_its_snapshot(env, gr, api):
    client, *_ = api
    good = await _failed_first_run(env)
    response = await client.post("/defender/guests/g101/upgrade", json={"mode": "all"})
    assert response.status_code == 409 and good in response.json()["detail"] and env.proposals == []


def test_snapshot_names_differ_within_one_minute(gr):
    first = gr.snapshot_name(datetime(2026, 11, 14, 21, 30, 5, tzinfo=UTC))
    second = gr.snapshot_name(datetime(2026, 11, 14, 21, 30, 6, tzinfo=UTC))
    assert first != second and gr.SNAPSHOT_RE.fullmatch(first) and len(first) <= 40


async def test_failed_snapshot_that_exists_anyway_stays_with_the_run(env, gr):
    env.ops.results["snapshot"] = GuestResult(success=False, error="Zeit abgelaufen")
    env.ops.left_after_failure = True
    result = await env.upgrade(G1)
    name = env.ops.did("snapshot")[0][2]
    [row] = await env.rows()
    assert row.snapshot == name and env.updates.executed == []
    assert "dort löschen" not in result.error and "Verwirf ihn hier" in result.error
    assert (await env.upgrade(G1)).error == gr.PENDING.format(snapshot=name)
    assert (await env.discard(G1, {"run_id": row.id, "snapshot": name})).success
    assert env.ops.did("delete") == [("delete", "g101", name)]


async def test_delete_hint_only_for_a_name_no_run_holds(env, gr):
    env.ops.results["snapshot"] = GuestResult(success=False, error="kaputt")
    result = await env.upgrade(G1)
    [row] = await env.rows()
    assert row.snapshot is None and "dort löschen" in result.error


@pytest.mark.parametrize("change", [
    {"snapshot": "nodvard-upd-20260909-090000"}, {"run_id": "gibt-es-nicht"}, {"run_id": None},
])
async def test_discard_payload_must_match_the_run(env, change):
    from nodvard_deck_ext_shield.defender_api import STALE_MESSAGE

    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD, "nodvard-upd-20260909-090000"]
    result = await env.discard(G1, {"run_id": run_id, "snapshot": OLD, **change})
    assert result.error == STALE_MESSAGE and env.ops.did("delete") == []


@pytest.mark.parametrize(("status", "snapshot", "newer"), [
    ("ok", OLD, False), ("updating", OLD, False), ("error", None, False), ("error", "vor-umbau", False), ("error", OLD, True),
])
async def test_discard_only_for_the_newest_failed_run_with_an_own_snapshot(env, gr, status, snapshot, newer):
    run_id = await env.add_run(G1, status=status, snapshot=snapshot, age_h=5)
    if newer:
        await env.add_run(G1, status="rolled_back", snapshot="nodvard-upd-20260105-030000", age_h=1)
    env.ops.present = [OLD, "vor-umbau"]
    result = await env.discard(G1, {"run_id": run_id, "snapshot": snapshot})
    assert result.error == gr.NO_DISCARD and env.ops.did("delete") == []


async def test_discard_refuses_a_host_that_now_points_to_another_guest(env, gr):
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    moved = G1.model_copy(update={"metadata": {"connection": "a", "node": "pve", "vmid": "999"}})
    assert (await env.discard(moved, {"run_id": run_id, "snapshot": OLD})).error == gr.NOT_A_GUEST
    assert env.ops.did("delete") == []


async def test_failed_run_with_a_name_without_seconds_can_still_be_decided(env, gr):
    short = "nodvard-upd-20260101-0300"
    run_id = await env.add_run(G1, status="error", snapshot=short)
    env.ops.present = [short]
    assert await env.runs.pending("g101") == gr.PENDING.format(snapshot=short)
    assert (await env.discard(G1, {"run_id": run_id, "snapshot": short})).success


async def test_failed_run_with_a_foreign_snapshot_name_does_not_lock_the_guest(env, gr):
    await env.add_run(G1, status="error", snapshot="vor-umbau")
    assert await env.runs.pending("g101") is None
    assert (await env.upgrade(G1)).success


async def test_discard_only_for_the_guest_of_the_run(env, gr):
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    result = await env.discard(_guest("102"), {"run_id": run_id, "snapshot": OLD})
    assert result.error == gr.NOT_A_GUEST and env.ops.did("delete") == []


async def test_discard_of_a_snapshot_that_is_gone_just_clears_the_run(env):
    run_id = await env.add_run(G1, status="error")
    [listed] = await env.runs.list(show_output=True)
    assert listed["can_discard"] and env.ops.did("snapshots") == []
    assert (await env.discard(G1, {"run_id": run_id, "snapshot": OLD})).success
    [row] = await env.rows()
    assert row.snapshot is None and env.ops.did("delete") == []
    [listed] = await env.runs.list(show_output=True)
    assert not listed["can_discard"]


async def test_failed_or_unreadable_discard_keeps_the_snapshot(env, gr):
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    env.ops.results["delete"] = GuestResult(success=False, error=LEAK)
    result = await env.discard(G1, {"run_id": run_id, "snapshot": OLD})
    assert result.error == gr.DISCARD_FAILED and LEAK not in str(result) + str(env.audit)
    env.ops.present = GuestReadError(error=LEAK)
    assert (await env.discard(G1, {"run_id": run_id, "snapshot": OLD})).error == gr.UNREADABLE
    [row] = await env.rows()
    assert row.snapshot == OLD


async def test_discard_waits_for_a_running_update(env):
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    env.updates.busy_hosts.add("g101")
    assert (await env.discard(G1, {"run_id": run_id, "snapshot": OLD})).error == BUSY_MESSAGE
    env.updates.busy_hosts.clear()
    env.runs._claimed.add("g101")
    assert (await env.discard(G1, {"run_id": run_id, "snapshot": OLD})).error == BUSY_MESSAGE
    assert env.ops.did("delete") == []


# --- Stufe der Freigabe prüft der Ausführer selbst -------------------------------------------------


async def test_dist_upgrade_below_high_is_refused(env, gr):
    payload = await env.payload(G1, dist_upgrade=True)
    assert (await env.upgrade(G1, payload, Risk.MEDIUM)).error == gr.RISK_TOO_LOW
    assert env.ops.calls == [] and await env.rows() == []
    assert (await env.upgrade(G1, payload, Risk.HIGH)).success


async def test_upgrade_below_medium_is_refused(env, gr):
    assert (await env.upgrade(G1, risk=Risk.LOW)).error == gr.RISK_TOO_LOW
    assert env.ops.calls == []


@pytest.mark.parametrize("risk", [Risk.LOW, Risk.MEDIUM, Risk.CRITICAL])
async def test_rollback_outside_high_is_refused_by_the_executor(env, gr, risk):
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    assert (await env.rollback(G1, _rollback_payload(run_id), risk)).error == gr.RISK_TOO_LOW
    assert env.ops.did("rollback") == []


async def test_discard_below_medium_is_refused(env, gr):
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    assert (await env.discard(G1, {"run_id": run_id, "snapshot": OLD}, Risk.LOW)).error == gr.RISK_TOO_LOW
    assert env.ops.did("delete") == []


# --- Rückweg ---------------------------------------------------------------------------------------


def _rollback_payload(run_id: str, snapshot: str = OLD, restore: str = "running") -> dict:
    return {"run_id": run_id, "snapshot": snapshot, "restore_power": restore}


@pytest.mark.parametrize("status", ["ok", "error"])
async def test_rollback_restores_the_snapshot_and_the_power_state(env, status):
    run_id = await env.add_run(G1, status=status)
    env.ops.present = [OLD]
    result = await env.rollback(G1, _rollback_payload(run_id))
    assert result.success, result.error
    assert env.ops.did("rollback") == [("rollback", "g101", OLD, "running")]
    [row] = await env.rows()
    assert row.status == "rolled_back"
    assert [(e["action"], e["outcome"]) for e in env.audit] == [("shield.guest_rollback", "success")]


@pytest.mark.parametrize(("was_running", "restore", "recheck"), [(True, "running", True), (False, "stopped", False)])
async def test_rollback_forgets_the_package_status(env, was_running, restore, recheck):
    from nodvard_deck_ext_shield.models import GuestRunRecord

    run_id = await env.add_run(G1)
    async with env._session() as db:
        (await db.get(GuestRunRecord, run_id)).was_running = was_running
    env.ops.present = [OLD]
    assert (await env.rollback(G1, _rollback_payload(run_id, restore=restore))).success
    assert env.updates.forgotten == [("g101", recheck)]


async def test_failed_rollback_keeps_the_package_status(env):
    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    env.ops.results["rollback"] = GuestResult(success=False, error=LEAK)
    assert not (await env.rollback(G1, _rollback_payload(run_id))).success
    assert env.updates.forgotten == []


async def test_rollback_with_failed_start_still_forgets_the_package_status(env, gr):
    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    env.ops.results["rollback"] = GuestResult(success=False, error=LEAK, rolled_back=True)
    result = await env.rollback(G1, _rollback_payload(run_id))
    assert result.error == gr.ROLLBACK_FAILED and LEAK not in str(result)
    assert env.updates.forgotten == [("g101", False)]


async def test_rollback_stays_done_when_forgetting_the_status_fails(env):
    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    env.updates.forget_error = RuntimeError(LEAK)
    result = await env.rollback(G1, _rollback_payload(run_id))
    assert result.success and LEAK not in (result.output or "")
    [row] = await env.rows()
    assert row.status == "rolled_back"


@pytest.mark.parametrize("payload", [
    {"snapshot": "nodvard-upd-20260909-090000"},
    {"restore_power": "stopped"},
    {"run_id": "gibt-es-nicht"},
    {"run_id": None},
])
async def test_rollback_payload_must_match_the_run(env, payload):
    from nodvard_deck_ext_shield.defender_api import STALE_MESSAGE

    run_id = await env.add_run(G1)
    env.ops.present = [OLD, "nodvard-upd-20260909-090000"]
    result = await env.rollback(G1, {**_rollback_payload(run_id), **payload})
    assert result.error == STALE_MESSAGE and env.ops.did("rollback") == []


async def test_rollback_only_for_the_guest_of_the_run(env, gr):
    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    result = await env.rollback(_guest("102"), _rollback_payload(run_id))
    assert result.error == gr.NOT_A_GUEST and env.ops.did("rollback") == []


@pytest.mark.parametrize(("status", "snapshot"), [
    ("updating", OLD), ("rolled_back", OLD), ("ok", None), ("ok", "vor-umbau"),
])
async def test_rollback_needs_a_finished_run_with_an_own_snapshot(env, gr, status, snapshot):
    run_id = await env.add_run(G1, status=status, snapshot=snapshot)
    env.ops.present = [OLD, "vor-umbau"]
    result = await env.rollback(G1, _rollback_payload(run_id, snapshot=snapshot))
    assert result.error == gr.NO_ROLLBACK and env.ops.did("rollback") == []


async def test_rollback_refuses_a_host_that_now_points_to_another_guest(env, gr):
    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    moved = G1.model_copy(update={"metadata": {"connection": "a", "node": "pve", "vmid": "999"}})
    assert (await env.rollback(moved, _rollback_payload(run_id))).error == gr.NOT_A_GUEST
    assert env.ops.did("rollback") == []


async def test_second_rollback_or_update_during_a_rollback_is_refused(env, gr):
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    hold = asyncio.Event()
    original = env.ops.rollback_and_restore

    entered = asyncio.Event()

    async def slow(host, name, restore_power):
        entered.set()
        await hold.wait()
        return await original(host, name, restore_power)

    env.ops.rollback_and_restore = slow
    first = asyncio.ensure_future(env.rollback(G1, _rollback_payload(run_id)))
    await asyncio.wait_for(entered.wait(), 5)
    second = await asyncio.wait_for(env.rollback(G1, _rollback_payload(run_id)), 1)
    assert second.error == BUSY_MESSAGE
    assert (await asyncio.wait_for(env.upgrade(G1), 1)).error == gr.RUN_ACTIVE
    hold.set()
    assert (await first).success
    assert len(env.ops.did("rollback")) == 1 and env.ops.did("snapshot") == []


async def test_rollback_only_to_the_newest_run(env, gr):
    old_id = await env.add_run(G1, snapshot=OLD, age_h=48)
    await env.add_run(G1, snapshot="nodvard-upd-20260105-030000", age_h=1)
    env.ops.present = [OLD, "nodvard-upd-20260105-030000"]
    result = await env.rollback(G1, _rollback_payload(old_id))
    assert result.error == gr.NOT_LATEST and env.ops.did("rollback") == []


async def test_run_stopped_before_any_change_keeps_the_way_back_to_the_last_one(env, gr, api):
    client, *_ = api
    good = await env.add_run(G1, snapshot=OLD, age_h=2, run_id="gut")
    env.ops.present = [OLD]
    env.ops.node_busy = "Auf dem Knoten läuft eine Sicherung."
    assert (await env.upgrade(G1)).error == gr.NODE_BUSY
    runs = (await client.get("/defender/guests/runs")).json()["runs"]
    assert [(run["id"] == good, run["can_rollback"]) for run in runs] == [(False, False), (True, True)]
    assert (await env.rollback(G1, _rollback_payload(good))).success
    assert env.ops.did("rollback") == [("rollback", "g101", OLD, "running")]


@pytest.mark.parametrize(("status", "snapshot", "update_run_id"), [
    ("error", None, "upd_1"), ("error", "nodvard-upd-20260105-030000", None), ("ok", None, None),
])
async def test_newer_run_that_changed_something_still_blocks_the_older_way_back(env, gr, status, snapshot, update_run_id):
    old_id = await env.add_run(G1, snapshot=OLD, age_h=48)
    await env.add_run(G1, status=status, snapshot=snapshot, update_run_id=update_run_id, age_h=1, run_id="neu")
    env.ops.present = [OLD, "nodvard-upd-20260105-030000"]
    result = await env.rollback(G1, _rollback_payload(old_id))
    assert result.error == gr.NOT_LATEST and env.ops.did("rollback") == []


async def test_run_list_finds_the_way_back_behind_many_stopped_runs(env, gr, api, monkeypatch):
    client, *_ = api
    monkeypatch.setattr(gr, "RUNS_LIMIT", 2)
    await env.add_run(G1, snapshot=OLD, age_h=50, run_id="gut")
    for index in range(3):
        await env.add_run(G1, status="error", snapshot=None, age_h=index + 1, run_id=f"leer-{index}")
    runs = (await client.get("/defender/guests/runs")).json()["runs"]
    assert [(run["id"], run["can_rollback"]) for run in runs] == [("leer-0", False), ("leer-1", False), ("gut", True)]


async def test_rollback_checks_that_the_snapshot_still_exists(env, gr):
    run_id = await env.add_run(G1)
    env.ops.present = ["nodvard-upd-20260105-030000"]
    result = await env.rollback(G1, _rollback_payload(run_id))
    assert result.error == gr.SNAPSHOT_GONE and env.ops.did("rollback") == []
    env.ops.present = GuestReadError(error=LEAK)
    result = await env.rollback(G1, _rollback_payload(run_id))
    assert result.error == gr.UNREADABLE and env.ops.did("rollback") == []


async def test_rollback_never_for_the_guest_running_deck(env, gr):
    tagged = _guest("101", tags=("nodvard-deck",))
    run_id = await env.add_run(tagged)
    env.ops.present = [OLD]
    assert (await env.rollback(tagged, _rollback_payload(run_id))).error == gr.OWN_GUEST
    env.updates.dashboard = True
    assert (await env.rollback(G1, _rollback_payload(run_id))).error == gr.OWN_GUEST
    env.updates.dashboard = None
    assert (await env.rollback(G1, _rollback_payload(run_id))).error == gr.OWN_UNKNOWN
    assert env.ops.did("rollback") == [] and env.updates.held == {}


async def test_rollback_waits_for_a_running_update(env):
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    env.updates.busy_hosts.add("g101")
    assert (await env.rollback(G1, _rollback_payload(run_id))).error == BUSY_MESSAGE
    assert env.ops.did("rollback") == []


async def test_failed_rollback_keeps_the_run_and_hides_the_provider_text(env, gr):
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    env.ops.results["rollback"] = GuestResult(success=False, error=LEAK)
    result = await env.rollback(G1, _rollback_payload(run_id))
    [row] = await env.rows()
    assert result.error == gr.ROLLBACK_FAILED and row.status == "error" and row.snapshot == OLD
    assert LEAK not in str(result) + str(env.audit)


# --- Mit der echten Update-Zentrale -----------------------------------------------------------------

NONE = "@@none\n@@end\n"
TRACE = "@@trace=path\n@@end\n"
LAUNCH_OK = "@@launch\n@@method=systemd\n@@pid=42\n"
POLL_RUNNING = "@@running\n@@tail\nUnpacking openssl ...\n"
POLL_DONE = ("@@rc=0\n@@summary\n2 upgraded, 0 newly installed, 0 to remove\n@@tail\nSetting up openssl ...\n"
             "2 upgraded, 0 newly installed, 0 to remove\n@@upgrade-done\n")


@pytest.fixture
async def real(env, gr, monkeypatch):
    """Dieselbe Umgebung, aber mit der echten Update-Zentrale über einem Server, der nur Antworten spielt."""
    from exec_gate_helpers import ReadingExec
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender

    for name in ("POLL_INTERVAL_S", "RESUME_DELAY_S"):
        monkeypatch.setattr(patching, name, 0)
    monkeypatch.setattr(patching, "LATE_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(gr, "FOLLOW_INTERVAL_S", 0.01)
    server = SimpleNamespace(poll=POLL_DONE, probes=["@@unknown", NONE], commands=[])

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        server.commands.append(command)
        if "docker inspect" in command:
            return SimpleNamespace(exit_code=0, stdout=server.probes[0], stderr="", duration_ms=1)
        if "@@trace" in command:
            return SimpleNamespace(exit_code=0, stdout=server.probes[1], stderr="", duration_ms=1)
        text = LAUNCH_OK if "@@launch" in command else server.poll if "@@running" in command else ""
        return SimpleNamespace(exit_code=0, stdout=text, stderr="", duration_ms=1)

    env.ctx.exec = ReadingExec(ext_id="shield", run=run)
    env.ctx.notify = SimpleNamespace(send=AsyncMock())
    env.ctx.settings.core = AsyncMock(return_value=None)
    center = patching.UpdateCenter(env.ctx, Defender(env.ctx))
    env.updates = center
    env.runs = gr.GuestRuns(env.ctx, center, env.commands)
    return center, server


async def _wait_until(check, message: str, *, timeout=5):
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, message
        await asyncio.sleep(0.02)


async def _wait_for_status(env, wanted: str, *, busy=None) -> object:
    deadline = asyncio.get_running_loop().time() + 5
    while True:
        [row] = await env.rows()
        if row.status == wanted and (busy is None or env.updates.busy("g101") == busy):
            return row
        assert asyncio.get_running_loop().time() < deadline, (
            f"Lauf steht auf {row.status}, erwartet {wanted}, busy={busy}"
        )
        await asyncio.sleep(0.02)


async def test_update_that_outlasts_the_wait_limit_and_then_succeeds_ends_ok(env, gr, real, monkeypatch):
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.models import UpdateRunRecord

    center, server = real
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 3600)
    server.poll = POLL_RUNNING
    result = await env.upgrade(G1)
    assert not result.success
    [row] = await env.rows()
    async with env._session() as db:
        update = await db.get(UpdateRunRecord, row.update_run_id)
    # Die Update-Zentrale führt die Zeile nach ihrer Wartezeit vorläufig als Fehler und fragt weiter nach.
    assert update.status == "error" and center.provisional(row.update_run_id) and center.busy("g101")
    row = await _wait_for_status(env, "updating")
    assert row.status == "updating"
    server.poll = POLL_DONE
    row = await _wait_for_status(env, "ok")
    assert row.upgraded == 2 and not center.busy("g101") and await env.runs.pending("g101") is None


async def test_update_that_outlasts_the_wait_limit_and_then_fails_ends_as_error(env, gr, real, monkeypatch):
    from nodvard_deck_ext_shield import patching

    center, server = real
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 3600)
    server.poll = POLL_RUNNING
    await env.upgrade(G1)
    server.poll = "@@rc=100\n@@summary\n@@tail\nE: dpkg was interrupted\n@@upgrade-done\n"
    row = await _wait_for_status(env, "error")
    assert row.snapshot is not None and await env.runs.pending("g101") is not None


async def _late_update(env, real, monkeypatch):
    from nodvard_deck_ext_shield import patching

    _center, server = real
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 3600)
    server.poll = POLL_RUNNING
    await env.upgrade(G1)
    [row] = await env.rows()
    return row


async def _update_row(env, run_id: str):
    from nodvard_deck_ext_shield.models import UpdateRunRecord

    async with env._session() as db:
        return await db.get(UpdateRunRecord, run_id)


async def _restart(env, gr, center):
    """Neuer Prozess: Was nur im Speicher lag, ist weg; die Datenbank bleibt."""
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender

    # Erst ins Warten laufen lassen: Ein Abbruch mitten in einer Abfrage nähme die Datenbank im Speicher mit.
    intervals = gr.FOLLOW_INTERVAL_S, patching.LATE_POLL_INTERVAL_S
    gr.FOLLOW_INTERVAL_S = patching.LATE_POLL_INTERVAL_S = 60
    await asyncio.sleep(0.1)
    tasks = [*center._late, *center._running, *env.runs._follows]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    gr.FOLLOW_INTERVAL_S, patching.LATE_POLL_INTERVAL_S = intervals
    center = patching.UpdateCenter(env.ctx, Defender(env.ctx))
    env.updates = center
    env.runs = gr.GuestRuns(env.ctx, center, env.commands)
    return center


async def test_late_update_survives_a_restart_and_then_ends_ok(env, gr, real, monkeypatch):
    center, server = real
    row = await _late_update(env, real, monkeypatch)
    assert (await _update_row(env, row.update_run_id)).late_until is not None
    center = await _restart(env, gr, center)
    await env.runs.resume_interrupted()
    # Auch bevor die Update-Zentrale wieder nachfragt, gilt der Fehler an der Zeile nur vorläufig.
    await _wait_for_status(env, "updating")
    resume = env.background(center.resume_interrupted())
    await _wait_for_status(env, "updating", busy=True)
    assert (await env.rows())[0].status == "updating" and center.busy("g101")
    server.poll = POLL_DONE
    row = await _wait_for_status(env, "ok")
    assert await asyncio.wait_for(resume, 5) == 1
    update = await _update_row(env, row.update_run_id)
    assert (update.status, update.late_until, row.upgraded) == ("ok", None, 2) and not center.busy("g101")


async def test_late_update_that_fails_after_a_restart_ends_as_error(env, gr, real, monkeypatch):
    center, server = real
    await _late_update(env, real, monkeypatch)
    center = await _restart(env, gr, center)
    resume = env.background(center.resume_interrupted())
    await env.runs.resume_interrupted()
    server.poll = "@@rc=100\n@@summary\n@@tail\nE: dpkg was interrupted\n@@upgrade-done\n"
    row = await _wait_for_status(env, "error")
    await asyncio.wait_for(resume, 5)
    assert row.summary == gr.UPDATE_FAILED.format(snapshot=row.snapshot) and not center.busy("g101")
    assert (await _update_row(env, row.update_run_id)).late_until is None


async def test_restart_after_the_late_deadline_keeps_the_outcome_unknown(env, gr, real, monkeypatch):
    center, server = real
    row = await _late_update(env, real, monkeypatch)
    center = await _restart(env, gr, center)
    async with env._session() as db:
        (await db.get(type(await _update_row(env, row.update_run_id)), row.update_run_id)).late_until = (
            datetime.now(UTC) - timedelta(minutes=1)
        )
    polled = len(server.commands)
    await center.resume_interrupted()
    update = await _update_row(env, row.update_run_id)
    assert update.status == "error" and update.late_until is None
    await env.runs.resume_interrupted()
    row = await _wait_for_status(env, "error")
    assert row.summary == gr.FOLLOW_GAVE_UP.format(snapshot=row.snapshot)
    assert len(server.commands) == polled and not center.busy("g101")


async def test_restart_without_the_server_ends_the_late_follow(env, gr, real, monkeypatch):
    center, _server = real
    row = await _late_update(env, real, monkeypatch)
    center = await _restart(env, gr, center)
    del env.hosts["g101"]
    await center.resume_interrupted()
    assert (await _update_row(env, row.update_run_id)).late_until is None and not center.busy("g101")
    await env.runs.resume_interrupted()
    assert (await _wait_for_status(env, "error")).summary == gr.FOLLOW_GAVE_UP.format(snapshot=row.snapshot)


async def test_late_follow_that_runs_out_makes_the_error_final(env, gr, real, monkeypatch):
    from nodvard_deck_ext_shield import patching

    center, server = real
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 0.05)
    server.poll = POLL_RUNNING
    await env.upgrade(G1)
    row = await _wait_for_status(env, "error")
    assert (await _update_row(env, row.update_run_id)).late_until is None and not center.busy("g101")
    assert row.summary == gr.FOLLOW_GAVE_UP.format(snapshot=row.snapshot)
    [hidden] = await env.runs.list(show_output=False)
    assert "Ausgang ist unklar" in hidden["summary"] and hidden["can_rollback"]


@pytest.mark.parametrize("broken", ["check_host", "audit"])
async def test_failed_closing_of_a_late_update_keeps_following(env, gr, real, monkeypatch, broken):
    from nodvard_deck_ext_shield import patching

    center, server = real
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 3600)
    if broken == "check_host":
        monkeypatch.setattr(center, "check_host", AsyncMock(side_effect=RuntimeError("weg")))
    else:
        monkeypatch.setattr(env.ctx.audit, "log", AsyncMock(side_effect=RuntimeError("weg")))
    server.poll = POLL_RUNNING
    result = await env.upgrade(G1)
    assert not result.success
    [row] = await env.rows()
    assert row.status == "updating" and center.busy("g101") and center.provisional(row.update_run_id)
    await _wait_for_status(env, "updating")
    assert (await env.rows())[0].status == "updating" and await env.runs.pending("g101") is None
    server.poll = POLL_DONE
    row = await _wait_for_status(env, "ok")
    assert (await _update_row(env, row.update_run_id)).late_until is None and not center.busy("g101")


async def _status_of(env, host_id: str, wanted: str) -> None:
    for _ in range(500):
        if {row.host_id: row.status for row in await env.rows()}.get(host_id) == wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{host_id} steht nicht auf {wanted}")


async def test_late_update_keeps_its_node_until_it_really_ends(env, gr, real, monkeypatch):
    from nodvard_deck_ext_shield import patching

    _center, server = real
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 3600)
    monkeypatch.setattr(gr, "QUEUE_WAIT_S", 0.05)
    server.poll = POLL_RUNNING
    await env.upgrade(G1)
    assert (await env.upgrade(_guest("102"))).error == gr.QUEUE_TIMEOUT
    assert [call[1] for call in env.ops.did("snapshot")] == ["g101"]
    server.poll = POLL_DONE
    await _status_of(env, "g101", "ok")
    monkeypatch.setattr(gr, "QUEUE_WAIT_S", 5)
    assert (await env.upgrade(_guest("102"))).success


async def test_late_update_keeps_its_node_after_a_restart(env, gr, real, monkeypatch):
    center, server = real
    await _late_update(env, real, monkeypatch)
    center = await _restart(env, gr, center)
    monkeypatch.setattr(gr, "QUEUE_WAIT_S", 0.05)
    await env.runs.resume_interrupted()
    resume = env.background(center.resume_interrupted())
    assert (await env.upgrade(_guest("102"))).error == gr.QUEUE_TIMEOUT
    server.poll = POLL_DONE
    await _status_of(env, "g101", "ok")
    await asyncio.wait_for(resume, 5)
    monkeypatch.setattr(gr, "QUEUE_WAIT_S", 5)
    assert (await env.upgrade(_guest("102"))).success


async def test_gate_time_limit_leaves_the_update_running_with_its_hold(env, gr, real, gated, monkeypatch):
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.ids import ACTION_GUEST_UPGRADE

    center, server = real
    monkeypatch.setattr(patching, "POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(gate, "EXECUTE_TIMEOUT_S", 0.3)
    server.poll = POLL_RUNNING
    action = await gated(ACTION_GUEST_UPGRADE, await env.payload(G1), Risk.MEDIUM)
    assert action.status == "failed" and action.result["error"] == gate.EXECUTE_TIMEOUT_ERROR
    [row] = await env.rows()
    assert row.status == "updating" and center.busy("g101")
    polled = len(server.commands)
    await _wait_until(lambda: len(server.commands) > polled, "Update wird nicht erneut abgefragt")
    assert len(server.commands) > polled
    server.poll = POLL_DONE
    row = await _wait_for_status(env, "ok")
    update = await _update_row(env, row.update_run_id)
    assert (update.status, row.upgraded) == ("ok", 2) and not center.busy("g101") and not center._running


async def test_real_update_center_runs_the_guest_update(env, real):
    center, server = real
    result = await env.upgrade(G1)
    assert result.success, result.error
    [row] = await env.rows()
    assert (row.status, row.upgraded) == ("ok", 2) and not center.busy("g101")


APT_TWO = ("@@pm\napt\n@@refresh\nrc refresh 0\n@@list\nopenssl/stable-security 3.0.14-1 amd64 [upgradable from: 3.0.13-1]\n"
           "libssl3/stable-security 3.0.14-1 amd64 [upgradable from: 3.0.13-1]\nrc list 0\n@@reboot\nno\n@@end\n")


async def test_rollback_drops_the_package_status_and_checks_again(env, gr, real, monkeypatch):
    from nodvard_deck_ext_shield import patching

    center, _server = real
    monkeypatch.setattr(patching, "RECHECK_AFTER_ROLLBACK_S", 0.2)
    await patching.save_baseline(env.ctx, "g101", "updates", {"manager": "apt", "count": 0, "checked_at": 1.0})
    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    reads = []
    earlier = env.ctx.exec.run

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@pm" not in command:
            return await earlier(host, command, timeout_s, terminal_controls=terminal_controls)
        reads.append(command)
        return SimpleNamespace(exit_code=0, stdout=APT_TWO, stderr="", duration_ms=1)

    env.ctx.exec.run = run
    assert (await env.rollback(G1, _rollback_payload(run_id))).success
    assert await patching.load_baseline(env.ctx, "g101", "updates") is None and reads == []
    await asyncio.wait_for(asyncio.gather(*list(center._rechecks)), timeout=5)
    assert len(reads) == 1 and "@@refresh" in reads[0]
    status = await patching.load_baseline(env.ctx, "g101", "updates")
    assert status["count"] == 2 and status["checked_at"]


async def test_rollback_to_a_stopped_guest_drops_the_status_without_a_check(env, gr, real, monkeypatch):
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.models import GuestRunRecord

    center, _server = real
    await patching.save_baseline(env.ctx, "g101", "updates", {"manager": "apt", "count": 0, "checked_at": 1.0})
    run_id = await env.add_run(G1)
    async with env._session() as db:
        (await db.get(GuestRunRecord, run_id)).was_running = False
    env.ops.present = [OLD]
    assert (await env.rollback(G1, _rollback_payload(run_id, restore="stopped"))).success
    assert await patching.load_baseline(env.ctx, "g101", "updates") is None and not center._rechecks


async def test_rollback_with_failed_start_drops_the_status_without_a_check(env, gr, real):
    from nodvard_deck_ext_shield import patching

    center, _server = real
    await patching.save_baseline(env.ctx, "g101", "updates", {"manager": "apt", "count": 0, "checked_at": 1.0})
    run_id = await env.add_run(G1)
    env.ops.present = [OLD]
    env.ops.results["rollback"] = GuestResult(success=False, error=LEAK, rolled_back=True)
    assert not (await env.rollback(G1, _rollback_payload(run_id))).success
    assert await patching.load_baseline(env.ctx, "g101", "updates") is None and not center._rechecks


async def test_normal_update_cannot_start_during_a_rollback(env, gr, real):
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    center, server = real
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    hold, entered = asyncio.Event(), asyncio.Event()
    original = env.ops.rollback_and_restore

    async def slow(host, name, restore_power):
        entered.set()
        await hold.wait()
        return await original(host, name, restore_power)

    env.ops.rollback_and_restore = slow
    rollback = asyncio.ensure_future(env.rollback(G1, _rollback_payload(run_id)))
    await asyncio.wait_for(entered.wait(), 5)
    before = len(server.commands)
    ok, summary, _out, _rc = await center.execute(G1, "all", command=up.upgrade_command("apt", "all"), trigger="schedule")
    assert (ok, summary) == (False, BUSY_MESSAGE) and len(server.commands) == before
    hold.set()
    assert (await rollback).success and not center.busy("g101")


async def test_normal_update_cannot_start_while_the_snapshot_is_taken(env, gr, real):
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    center, server = real
    env.ops.snapshot_gate = asyncio.Event()
    run = asyncio.ensure_future(env.upgrade(G1))
    await asyncio.wait_for(env.ops.snapshot_entered.wait(), 5)
    ok, summary, _out, _rc = await center.execute(G1, "reboot", command=up.REBOOT_COMMAND, trigger="schedule")
    assert (ok, summary) == (False, BUSY_MESSAGE)
    env.ops.snapshot_gate.set()
    assert (await run).success and not center.busy("g101")


async def test_guest_run_does_not_start_during_a_normal_update(env, gr, real):
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    center, _server = real
    center._busy["g101"] = "all"
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    assert (await env.rollback(G1, _rollback_payload(run_id))).error == BUSY_MESSAGE
    assert (await env.discard(G1, {"run_id": run_id, "snapshot": OLD})).error == BUSY_MESSAGE
    assert env.ops.did("rollback") == [] and env.ops.did("delete") == [] and center._busy == {"g101": "all"}


@pytest.mark.parametrize(("probes", "expected"), [
    (["@@own", TRACE], True), (["@@other", TRACE], False), (["@@unknown", NONE], False),
    (["@@unknown", TRACE], None), (["", ""], None),
    (["@@unknown", "@@none\n"], None), (["@@unknown", "@@none"], None), (["@@unknown", "@@end\n"], None),
    (["@@unknown", "@@trace=process\n@@none\n@@end\n"], None), (["@@unknown", "@@unclear\n@@none\n@@end\n"], None),
    (["@@unknown", "@@unclear\n@@end\n"], None), (["@@unknown", "x@@none\n@@end\n"], None),
    (["@@unknown", "@@none\n@@end\nsh: 1: Syntax error\n"], None),
])
async def test_own_guest_detection_is_only_a_no_when_it_is_certain(env, real, monkeypatch, probes, expected):
    from nodvard_deck_ext_shield import patching

    center, server = real
    monkeypatch.setattr(patching.socket, "gethostname", lambda: "abc123def456")
    server.probes = probes
    assert await center.may_run_dashboard(G1) is expected


async def test_own_guest_detection_is_unclear_when_the_probe_fails(env, real, monkeypatch):
    from exec_gate_helpers import ReadingExec
    from nodvard_deck_ext_shield import patching

    center, _server = real
    monkeypatch.setattr(patching.socket, "gethostname", lambda: "abc123def456")

    async def run(host, command, timeout_s=60):
        if "@@trace" in command:
            raise OSError("Verbindung getrennt")
        return SimpleNamespace(exit_code=0, stdout="@@unknown", stderr="", duration_ms=1)

    env.ctx.exec = ReadingExec(ext_id="shield", run=run)
    assert await center.may_run_dashboard(G1) is None


async def test_tagged_server_counts_as_own_without_asking_it(env, real):
    center, server = real
    assert await center.may_run_dashboard(_guest("101", tags=("dashboard",))) is True
    assert server.commands == []


async def test_rollback_with_unclear_own_guest_is_refused_through_the_real_probe(env, gr, real, monkeypatch):
    from nodvard_deck_ext_shield import patching

    center, server = real
    monkeypatch.setattr(patching.socket, "gethostname", lambda: "abc123def456")
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    server.probes = ["@@unknown", TRACE]
    assert (await env.rollback(G1, _rollback_payload(run_id))).error == gr.OWN_UNKNOWN
    assert env.ops.did("rollback") == []
    server.probes = ["@@unknown", NONE]
    assert (await env.rollback(G1, _rollback_payload(run_id))).success


@pytest.mark.parametrize("runtime", [TRACE, NONE, TimeoutError()], ids=["container", "kein-container", "zeitlimit"])
async def test_rollback_checks_container_traces_after_a_dashboard_timeout(env, gr, real, monkeypatch, runtime):
    from nodvard_deck_ext_shield import patching

    center, _server = real
    monkeypatch.setattr(patching.socket, "gethostname", lambda: "abc123def456")
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    run = AsyncMock(side_effect=[
        TimeoutError(), runtime if isinstance(runtime, Exception) else SimpleNamespace(stdout=runtime),
    ])
    env.ctx.exec.run = run
    monkeypatch.setattr(center, "_recheck_later", MagicMock())

    result = await env.rollback(G1, _rollback_payload(run_id))

    assert run.await_count == 2
    assert "docker inspect" in run.await_args_list[0].args[1]
    assert "@@trace" in run.await_args_list[1].args[1]
    assert all(call.kwargs["timeout_s"] == patching.PROBE_TIMEOUT_S for call in run.await_args_list)
    if runtime == NONE:
        assert result.success and env.ops.did("rollback") == [("rollback", "g101", OLD, "running")]
    else:
        assert not result.success and result.error == gr.OWN_UNKNOWN
        assert env.ops.did("rollback") == []
    assert not center.busy(G1.id)


# --- Spuren einer Container-Umgebung, mit einer echten Shell auf einem nachgebauten Dateibaum ------------

posix_shell = pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")


@pytest.fixture
def tree(env, real, monkeypatch, tmp_path):
    """Ein leerer Server als Ordner; die echte Update-Zentrale fragt ihn über `/bin/sh` ab."""
    import functools
    import subprocess

    from exec_gate_helpers import ReadingExec
    from nodvard_deck_ext_shield import patching

    center, _server = real
    root = tmp_path / "gast"
    for name, comm in (("1", "systemd"), ("77", "sshd"), ("78", "docker-gen")):
        (root / "proc" / name).mkdir(parents=True)
        (root / "proc" / name / "comm").write_text(comm + "\n")
    (root / "path").mkdir()
    (root / "home" / "me").mkdir(parents=True)
    shell_env = {"PATH": str(root / "path"), "HOME": str(root / "home" / "me")}
    monkeypatch.setattr(patching.socket, "gethostname", lambda: "abc123def456")
    monkeypatch.setattr(patching, "container_runtime_probe",
                        functools.partial(patching.container_runtime_probe, root=str(root)))

    async def run(host, command, timeout_s=60):
        done = await asyncio.to_thread(subprocess.run, ["/bin/sh", "-c", command], capture_output=True, text=True,
                                       env=shell_env, timeout=30, check=False)
        return SimpleNamespace(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr, duration_ms=1)

    env.ctx.exec = ReadingExec(ext_id="shield", run=run)
    return SimpleNamespace(root=root, center=center, env=shell_env)


def _put(tree, where: str, *, kind: str = "file") -> None:
    target = tree.root / where.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind == "dir":
        target.mkdir()
    elif kind == "dangling":
        target.symlink_to(tree.root / "gibt-es-nicht")
    else:
        target.write_text("#!/bin/sh\necho 'permission denied' >&2\nexit 1\n")
        target.chmod(0o755)


@posix_shell
async def test_server_without_any_trace_is_a_certain_no(tree):
    assert await tree.center.may_run_dashboard(G1) is False


@posix_shell
@pytest.mark.parametrize("name", ["docker", "dockerd", "podman", "nerdctl", "containerd", "k3s"])
async def test_program_in_the_search_path_prevents_the_no(tree, name):
    _put(tree, f"/path/{name}")
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
@pytest.mark.parametrize("where", [
    "/usr/bin/docker", "/usr/local/bin/docker", "/usr/sbin/dockerd", "/usr/local/sbin/dockerd", "/bin/podman", "/sbin/k3s",
    "/snap/bin/docker", "/opt/bin/nerdctl", "/usr/bin/dockerd", "/usr/bin/podman", "/usr/bin/nerdctl",
    "/usr/bin/containerd", "/usr/local/bin/k3s",
])
async def test_program_at_a_fixed_place_outside_the_search_path_prevents_the_no(tree, where):
    _put(tree, where)
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
async def test_dangling_link_at_a_fixed_place_prevents_the_no(tree):
    _put(tree, "/snap/bin/docker", kind="dangling")
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
@pytest.mark.parametrize("where", [
    "/home/me/bin/docker", "/home/me/bin/dockerd", "/home/me/.local/bin/podman", "/home/andere/bin/dockerd",
    "/home/andere/.local/bin/nerdctl", "/root/bin/docker", "/root/.local/bin/k3s",
])
async def test_rootless_program_in_a_home_folder_prevents_the_no(tree, where):
    _put(tree, where)
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
async def test_home_folder_of_the_login_outside_home_is_searched(tree):
    tree.env["HOME"] = str(tree.root / "srv" / "konto")
    _put(tree, "/srv/konto/bin/docker")
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
@pytest.mark.parametrize("where", [
    "/var/run/docker.sock", "/run/docker.sock", "/run/docker", "/var/run/podman", "/run/podman", "/run/containerd",
    "/run/libpod", "/run/containers", "/run/runc", "/run/crun", "/run/k3s", "/var/lib/docker", "/var/lib/containerd", "/var/lib/containers", "/var/lib/rancher", "/snap/docker",
    "/var/snap/docker", "/run/user/1000/docker.sock", "/run/user/1000/podman", "/run/user/1000/containerd",
    "/home/andere/.local/share/docker", "/home/andere/.local/share/containers", "/root/.local/share/docker",
    "/root/.local/share/containers",
])
async def test_socket_or_data_folder_prevents_the_no(tree, where):
    _put(tree, where, kind="dir")
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
@pytest.mark.parametrize("comm", [
    "dockerd", "docker-proxy", "containerd", "containerd-shim", "podman", "podman pause", "conmon", "k3s-server",
    "k3s-agent", "nerdctl", "crio", "runc", "runc:[2:INIT]", "crun", "rootlesskit", "rootlesskit-doc",
])
async def test_running_process_prevents_the_no(tree, comm):
    (tree.root / "proc" / "4242").mkdir()
    (tree.root / "proc" / "4242" / "comm").write_text(comm + "\n")
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
async def test_hidden_process_list_is_unclear(tree):
    (tree.root / "proc" / "1" / "comm").unlink()
    (tree.root / "proc" / "1").rmdir()
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
async def test_unreadable_process_is_unclear(tree):
    (tree.root / "proc" / "4242").mkdir()
    assert await tree.center.may_run_dashboard(G1) is None


@posix_shell
async def test_rollback_is_refused_for_a_guest_with_docker_only_under_snap(tree, env, gr):
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    _put(tree, "/snap/bin/docker")
    assert (await env.rollback(G1, _rollback_payload(run_id))).error == gr.OWN_UNKNOWN
    assert env.ops.did("rollback") == []
    (tree.root / "snap" / "bin" / "docker").unlink()
    assert (await env.rollback(G1, _rollback_payload(run_id))).success


def test_runtime_probe_is_fixed_text_within_the_ssh_limit(gr):
    from nodvard_deck_ext_shield import patching

    from nodvard_deck.core import ssh

    command = patching.container_runtime_probe()
    assert command == patching.container_runtime_probe() and "sudo" not in command
    assert len(command.encode()) < ssh.INLINE_COMMAND_MAX


# --- Nach einem Neustart ---------------------------------------------------------------------------


async def test_interrupted_runs_are_closed_at_start(env, gr, monkeypatch):
    monkeypatch.setattr(gr, "FOLLOW_INTERVAL_S", 0.01)
    await env.add_run(G1, status="queued", snapshot=None, run_id="r-queued")
    await env.add_run(G1, status="snapshotting", snapshot=OLD, run_id="r-snap")
    await env.add_run(G1, status="checking", snapshot=OLD, run_id="r-check")
    await env.add_run(G1, status="updating", snapshot=OLD, update_run_id="upd_ok", run_id="r-ok")
    await env.add_run(G1, status="updating", snapshot=OLD, update_run_id="upd_bad", run_id="r-bad")
    await env.add_run(G1, status="updating", snapshot=OLD, update_run_id="upd_weg", run_id="r-weg")
    await env.add_run(G1, status="ok", snapshot=OLD, run_id="r-done")
    await env.add_update_run("upd_ok", G1, "ok", upgraded=4)
    await env.add_update_run("upd_bad", G1, "error")
    assert await env.runs.resume_interrupted() == 6
    await _wait_until(lambda: not env.runs._follows, "Gastläufe wurden nicht abgeschlossen")
    rows = {row.id: row for row in await env.rows()}
    assert {key: row.status for key, row in rows.items()} == {
        "r-queued": "error", "r-snap": "error", "r-check": "error", "r-ok": "ok", "r-bad": "error", "r-weg": "error",
        "r-done": "ok",
    }
    assert rows["r-snap"].snapshot is None and rows["r-check"].snapshot == OLD and rows["r-ok"].upgraded == 4
    assert env.ops.did("snapshot") == [] and env.ops.did("delete") == [] and env.updates.executed == []


async def test_snapshot_finished_during_a_restart_stays_with_the_run(env, gr):
    run_id = await env.add_run(G1, status="snapshotting", snapshot=OLD)
    env.ops.present = [OLD]
    await env.runs.resume_interrupted()
    [row] = await env.rows()
    assert (row.status, row.snapshot) == ("error", OLD) and "Verwirf ihn hier" in row.summary
    assert (await env.upgrade(G1)).error == gr.PENDING.format(snapshot=OLD)
    assert (await env.discard(G1, {"run_id": run_id, "snapshot": OLD})).success


@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("power", [None, "unknown", "stopped"])
async def test_guest_check_after_update_distinguishes_unreadable_from_stopped(env, gr, real, follow, power):
    def denied():
        raise HTTPException(status_code=403)

    env.ctx.api.require_permission = lambda _permission: denied
    after = GuestInfo(kind="lxc", vmid="101", node="pve", power=power) if power else None
    if follow:
        env.ops.info = after
        await env.add_run(G1, status="updating", update_run_id="upd_ok")
        await env.add_update_run("upd_ok", G1, "ok", upgraded=2)
        await env.runs.resume_interrupted()
    else:
        env.ops.info_after = after
        assert not (await env.upgrade(G1)).success
    row = await _wait_for_status(env, "error")
    assert row.upgraded == 2 and row.snapshot and row.snapshot in row.summary
    assert env.ops.did("info") and not env.ops.did("rollback")
    read, _ = gr.build_routers(env.ctx, env.runs, env.updates, env.commands)
    app = FastAPI()
    app.include_router(read)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/defender/guests/runs")
    assert response.status_code == 200
    [run] = response.json()["runs"]
    assert run["output_hidden"] and run["can_rollback"]
    reason = ("Nach dem Update läuft der Gast nicht mehr." if power == "stopped"
              else "Nach dem Update ist der Zustand des Gasts unbekannt.")
    assert run["summary"] == f"{reason} Prüfe den Gast und den Snapshot in Proxmox."
    assert row.summary.startswith(reason)


# --- Durch das echte Gate --------------------------------------------------------------------------


@pytest.fixture
async def gated(env, gr, db_session, monkeypatch):
    """Der Ausführer hinter dem echten Gate, `GuestOps` über die Hülle des Kerns."""
    provider = env.ops
    runtime = ExtensionRuntime()
    runtime.capabilities.provide("proxmox", GuestOps, provider)
    handle = CapabilitiesHandle(runtime, "shield", ["proxmox"])
    env.ctx.capabilities = SimpleNamespace(query=handle.query)
    executor = gr.GuestRunExecutor(env.ctx, env.runs)
    monkeypatch.setattr(gate, "find_executor", AsyncMock(return_value=executor))

    async def run(action_type: str, payload: dict, risk: Risk, *, host_id: str = "g101"):
        decision = await gate.propose(db_session, ext_id="shield", command_field=None, request=ActionRequest(
            action_type=action_type, host_ref=host_id, payload=payload, risk=risk,
            proposed_by=Actor.extension("shield"), reason="Gast-Lauf prüfen",
        ))
        assert decision.outcome == GateOutcome.REQUIRE_CONFIRMATION
        action, _ = await gate.approve(db_session, decision.action_id, user_id="test-user")
        return action

    return run


async def test_approved_upgrade_reaches_the_provider_through_the_core_wrapper(env, gated):
    from nodvard_deck_ext_shield.ids import ACTION_GUEST_UPGRADE

    action = await gated(ACTION_GUEST_UPGRADE, await env.payload(G1), Risk.MEDIUM)
    assert action.status == "succeeded"
    assert len(env.ops.did("snapshot")) == 1 and len(env.updates.executed) == 1


async def test_without_approval_the_core_refuses_the_snapshot_and_nothing_is_updated(env, gr, gated):
    result = await env.upgrade(G1)
    assert result.error.startswith(gr.SNAPSHOT_FAILED.split('{')[0])
    assert env.ops.did("snapshot") == [] and env.updates.executed == []


async def test_approval_for_another_guest_does_not_cover_this_one(env, gr, gated, monkeypatch):
    from nodvard_deck_ext_shield.ids import ACTION_GUEST_UPGRADE

    # Der Ausführer bekäme hier einen anderen Gast untergeschoben als den der Freigabe.
    monkeypatch.setattr(env.ctx.hosts, "get", AsyncMock(return_value=_guest("102")))
    action = await gated(ACTION_GUEST_UPGRADE, await env.payload(G1), Risk.MEDIUM)
    assert action.status == "failed"
    assert env.ops.did("snapshot") == [] and env.updates.executed == []


async def test_approved_rollback_at_high_reaches_the_provider(env, gated):
    from nodvard_deck_ext_shield.ids import ACTION_GUEST_ROLLBACK

    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    action = await gated(ACTION_GUEST_ROLLBACK, _rollback_payload(run_id), Risk.HIGH)
    assert action.status == "succeeded" and len(env.ops.did("rollback")) == 1


async def test_whole_chain_through_the_gate_update_fails_then_rollback(env, gr, gated):
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.ids import ACTION_GUEST_DISCARD, ACTION_GUEST_ROLLBACK, ACTION_GUEST_UPGRADE

    env.updates.result = up.UpgradeResult(ok=False, summary="kaputt", public_summary="Update fehlgeschlagen.")
    failed = await gated(ACTION_GUEST_UPGRADE, await env.payload(G1), Risk.MEDIUM)
    [row] = await env.rows()
    name = env.ops.did("snapshot")[0][2]
    assert failed.status == "failed" and (row.status, row.snapshot) == ("error", name)
    payload = _rollback_payload(row.id, snapshot=name)
    assert (await gated(ACTION_GUEST_ROLLBACK, payload, Risk.MEDIUM)).status == "failed"
    assert env.ops.did("rollback") == []
    assert (await gated(ACTION_GUEST_ROLLBACK, payload, Risk.HIGH)).status == "succeeded"
    assert env.ops.did("rollback") == [("rollback", "g101", name, "running")]
    [row] = await env.rows()
    assert row.status == "rolled_back"
    # Ein zweiter Lauf scheitert wieder; diesmal wird der Snapshot verworfen.
    assert (await gated(ACTION_GUEST_UPGRADE, await env.payload(G1), Risk.MEDIUM)).status == "failed"
    second = [r for r in await env.rows() if r.status == "error"][0]
    done = await gated(ACTION_GUEST_DISCARD, {"run_id": second.id, "snapshot": second.snapshot}, Risk.MEDIUM)
    assert done.status == "succeeded" and [c[2] for c in env.ops.did("delete")] == [second.snapshot]


async def test_discard_without_approval_never_reaches_the_provider(env, gr, gated):
    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    result = await env.discard(G1, {"run_id": run_id, "snapshot": OLD})
    assert result.error == gr.DISCARD_FAILED and env.ops.did("delete") == []
    [row] = await env.rows()
    assert row.snapshot == OLD


async def test_rollback_below_high_never_reaches_the_provider(env, gated):
    from nodvard_deck_ext_shield.ids import ACTION_GUEST_ROLLBACK

    run_id = await env.add_run(G1, status="error")
    env.ops.present = [OLD]
    action = await gated(ACTION_GUEST_ROLLBACK, _rollback_payload(run_id), Risk.MEDIUM)
    assert action.status == "failed" and env.ops.did("rollback") == []
    [row] = await env.rows()
    assert row.status == "error"


# --- Aktionen und Routen ---------------------------------------------------------------------------


def test_action_specs(gr):
    from nodvard_deck_ext_shield import ids

    specs = {spec.action_type: spec for spec in gr.ACTION_SPECS}
    upgrade, rollback = specs[ids.ACTION_GUEST_UPGRADE], specs[ids.ACTION_GUEST_ROLLBACK]
    assert ids.ACTION_GUEST_UPGRADE.endswith(".guest_upgrade") and ids.ACTION_GUEST_ROLLBACK.endswith(".guest_rollback")
    assert upgrade.default_risk == Risk.MEDIUM and upgrade.command_field == "command"
    assert rollback.default_risk == Risk.HIGH and "geht verloren" in rollback.confirm_text
    assert "wird sein eigener Stand mit zurückgesetzt" in rollback.confirm_text
    assert all(not spec.host_bound and spec.permissions == ["hosts.execute"] for spec in specs.values())
    assert gr.GuestRunExecutor.action_types == set(specs)


@pytest.fixture
async def api(env, gr):
    read, manage = gr.build_routers(env.ctx, env.runs, env.updates, env.commands)
    app = FastAPI()
    app.include_router(read)
    app.include_router(manage)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, read, manage


async def test_only_the_run_list_is_on_the_read_router(api):
    _client, read, manage = api
    assert {(route.path, *route.methods) for route in read.routes} == {("/defender/guests/runs", "GET")}
    assert {(route.path, *route.methods) for route in manage.routes} == {
        ("/defender/guests/{host_id}/upgrade", "POST"), ("/defender/guests/runs/{run_id}/rollback", "POST"),
        ("/defender/guests/runs/{run_id}/discard", "POST"),
    }


async def test_upgrade_route_proposes_one_action_for_this_guest(env, gr, api):
    client, *_ = api
    response = await client.post("/defender/guests/g101/upgrade", json={"mode": "all"})
    assert response.status_code == 200 and response.json() == {"action_id": "a1", "status": "proposed", "risk": "medium"}
    [req] = env.proposals
    assert (req.action_type, req.host_ref, req.risk) == (gr.ACTION_GUEST_UPGRADE, "g101", Risk.MEDIUM)
    assert req.payload == await env.payload(G1)
    assert "Snapshot" in req.reason and "nicht von selbst zurückgesetzt" in req.reason
    assert env.ops.did("snapshot") == [] and env.updates.executed == []


async def test_upgrade_route_raises_the_risk_for_dist_upgrade(env, api):
    client, *_ = api
    env.settings = {"proxmox_dist_upgrade": True}
    response = await client.post("/defender/guests/g101/upgrade", json={"mode": "all"})
    assert response.json()["risk"] == "high"
    assert env.proposals[0].risk == Risk.HIGH and env.proposals[0].payload["dist_upgrade"] is True


@pytest.mark.parametrize(("setup", "host_id", "code"), [
    (lambda env: None, "gibt-es-nicht", 404),
    (lambda env: env.hosts.__setitem__("x", _guest("900", cred=False)), "x", 409),
    (lambda env: env.hosts.__setitem__("x", _guest("900", provider="docker")), "x", 409),
    (lambda env: setattr(env.ops, "node_busy", "Sicherung"), "g101", 409),
    (lambda env: setattr(env, "ops", None), "g101", 409),
    (lambda env: env.updates.busy_hosts.add("g101"), "g101", 409),
    (lambda env: setattr(env.updates, "plan_error", ValueError("Keine Updates offen.")), "g101", 409),
])
async def test_upgrade_route_refuses_without_proposing(env, api, setup, host_id, code):
    client, *_ = api
    setup(env)
    response = await client.post(f"/defender/guests/{host_id}/upgrade", json={"mode": "all"})
    assert response.status_code == code and env.proposals == []


async def test_upgrade_route_rejects_unknown_modes_and_fields(env, api):
    client, *_ = api
    for body in ({"mode": "cleanup"}, {"mode": "all", "command": "id"}):
        assert (await client.post("/defender/guests/g101/upgrade", json=body)).status_code == 422
    assert env.proposals == []


async def test_rollback_route_proposes_high_with_the_data_of_the_run(env, gr, api):
    client, *_ = api
    run_id = await env.add_run(G1, status="error")
    response = await client.post(f"/defender/guests/runs/{run_id}/rollback")
    assert response.status_code == 200 and response.json()["risk"] == "high"
    [req] = env.proposals
    assert (req.action_type, req.host_ref, req.risk) == (gr.ACTION_GUEST_ROLLBACK, "g101", Risk.HIGH)
    assert req.payload == _rollback_payload(run_id)
    assert "geht verloren" in req.reason and env.ops.did("rollback") == []
    assert "wird sein eigener Stand mit zurückgesetzt" in req.reason


async def test_rollback_route_refuses_without_proposing(env, api):
    client, *_ = api
    assert (await client.post("/defender/guests/runs/gibt-es-nicht/rollback")).status_code == 404
    old_id = await env.add_run(G1, snapshot=OLD, age_h=48)
    await env.add_run(G1, status="rolled_back", snapshot="nodvard-upd-20260105-030000", age_h=1)
    assert (await client.post(f"/defender/guests/runs/{old_id}/rollback")).status_code == 409
    assert env.proposals == []


async def test_run_list_always_contains_the_newest_run_of_every_guest(env, gr, api, monkeypatch):
    client, *_ = api
    monkeypatch.setattr(gr, "RUNS_LIMIT", 3)
    await env.add_run(G1, status="error", snapshot=OLD, age_h=100, run_id="offen")
    await env.add_run(G1, status="ok", snapshot=None, age_h=200, run_id="uralt")
    for index in range(5):
        await env.add_run(_guest("102"), status="ok", snapshot=None, age_h=index + 1, run_id=f"neu-{index}")
    runs = (await client.get("/defender/guests/runs")).json()["runs"]
    assert [run["id"] for run in runs] == ["neu-0", "neu-1", "neu-2", "offen"]
    assert runs[-1]["can_rollback"] is True and runs[-1]["can_discard"] is True


async def test_discard_route_proposes_medium_with_the_data_of_the_run(env, gr, api):
    client, *_ = api
    run_id = await env.add_run(G1, status="error")
    response = await client.post(f"/defender/guests/runs/{run_id}/discard")
    assert response.status_code == 200 and response.json()["risk"] == "medium"
    [req] = env.proposals
    assert (req.action_type, req.host_ref, req.risk) == (gr.ACTION_GUEST_DISCARD, "g101", Risk.MEDIUM)
    assert req.payload == {"run_id": run_id, "snapshot": OLD} and "nicht mehr" in req.reason
    assert env.ops.did("delete") == []


async def test_discard_route_refuses_without_proposing(env, api):
    client, *_ = api
    assert (await client.post("/defender/guests/runs/gibt-es-nicht/discard")).status_code == 404
    run_id = await env.add_run(G1, status="ok")
    assert (await client.post(f"/defender/guests/runs/{run_id}/discard")).status_code == 409
    assert env.proposals == []


async def test_run_list_marks_only_the_newest_run_with_snapshot(env, api):
    client, *_ = api
    await env.add_run(G1, snapshot=OLD, age_h=48, run_id="alt")
    await env.add_run(G1, status="error", snapshot="nodvard-upd-20260105-030000", age_h=1, run_id="neu")
    runs = (await client.get("/defender/guests/runs")).json()["runs"]
    assert [(run["id"], run["can_rollback"], run["can_discard"]) for run in runs] == [("neu", True, True), ("alt", False, False)]
    assert "output_tail" not in runs[0]


# --- Die Erweiterung lädt weiter -------------------------------------------------------------------


async def test_extension_setup_registers_guest_runs(gr, monkeypatch):
    import nodvard_deck_ext_shield as shield

    monkeypatch.setattr(shield.UpdateCenter, "schedule_catch_up", lambda _: None)
    ctx = MagicMock()
    ctx.settings.get = AsyncMock(return_value={})
    ctx.scheduler.validate_schedule.side_effect = cron_trigger
    ctx.scheduler.register_job = AsyncMock()
    await shield.Extension().setup(ctx)
    routes = {
        (route.path, *route.methods): call.kwargs["permission"]
        for call in ctx.api.include_router.call_args_list for route in call.args[0].routes
    }
    assert routes[("/defender/guests/runs", "GET")] == "soc.read"
    assert routes[("/defender/guests/{host_id}/upgrade", "POST")] == "soc.manage"
    assert routes[("/defender/guests/runs/{run_id}/rollback", "POST")] == "soc.manage"
    assert routes[("/defender/guests/runs/{run_id}/discard", "POST")] == "soc.manage"
    assert routes[("/defender/guests", "GET")] == "soc.read"
    registered = {call.args[0].action_type for call in ctx.actions.register.call_args_list}
    assert {gr.ACTION_GUEST_UPGRADE, gr.ACTION_GUEST_ROLLBACK, gr.ACTION_GUEST_DISCARD, gr.ACTION_UPGRADE} <= registered
    provided = [call.args[0] for call in ctx.capabilities.provide.call_args_list]
    assert any(isinstance(item, gr.GuestRunExecutor) for item in provided)
    assert callable(shield.guests.is_guest) and shield.guest_runs is gr
