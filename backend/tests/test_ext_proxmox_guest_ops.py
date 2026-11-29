"""GuestOps im Proxmox-Modul: Prüfungen vor jedem Aufruf, Warten auf das Ende der Aufgabe, Rückweg mit Wiederherstellung."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from exec_gate_helpers import execute_approved
from nodvard_sdk import Actor, GuestOps
from nodvard_sdk.actions import ActionRequest
from nodvard_sdk.capabilities import ALL_CAPABILITIES
from nodvard_sdk.types import GuestReadError, GuestResult, Host

from nodvard_deck.ext.context import AuditHandle, CapabilitiesHandle, _PermissionChecker
from nodvard_deck.ext.runtime import ExtensionRuntime
from nodvard_deck.services import audit as audit_service

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "proxmox"
SNAP = "nodvard-upd-20261114-0300"


@pytest.fixture(autouse=True)
def _ext_on_path(monkeypatch):
    KNOWN.clear()
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_proxmox"):
            del sys.modules[name]


class FakeConnector:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.status = {"status": "running"}
        self.config: dict = {"agent": "1", "scsi0": "local-lvm:vm-100-disk-0,size=8G"}
        self.snapshots: list[dict] = [{"name": "current"}]
        self.pools = [{"storage": "local-lvm", "total": 1000, "avail": 400}]
        self.tasks: list[dict] = []
        self.task = {"status": "stopped", "exitstatus": "OK"}
        self.snapshot_appears = True

    async def qemu_status(self, node, vmid):
        return self.status

    lxc_status = qemu_status

    async def guest_config(self, node, kind, vmid):
        return self.config

    async def list_snapshots(self, node, kind, vmid):
        return self.snapshots

    async def node_storage(self, node):
        return self.pools

    async def node_tasks(self, node, *, limit=50, typefilter=None):
        return self.tasks

    async def qemu_snapshot(self, node, vmid, name):
        self.calls.append(("snapshot", name))
        if self.snapshot_appears:
            self.snapshots.append({"name": name, "snaptime": 1700000000})
        return "UPID:snap"

    lxc_snapshot = qemu_snapshot

    async def snapshot_delete(self, node, kind, vmid, name):
        self.calls.append(("delete", name))
        return "UPID:del"

    async def snapshot_rollback(self, node, kind, vmid, name):
        self.calls.append(("rollback", name))
        self.status = {"status": "stopped"}
        return "UPID:roll"

    async def qemu_action(self, node, vmid, action, params=None):
        self.calls.append((action, params))
        self.status = {"status": "running" if action == "start" else "stopped"}
        return "UPID:power"

    lxc_action = qemu_action

    async def wait_for_task(self, node, upid, *, timeout_s=30.0, poll_interval_s=1.0):
        self.calls.append(("wait", upid, timeout_s))
        return self.task


KNOWN: dict[str, Host] = {}


def host(ref="home/qemu/pve1/100", ext="proxmox"):
    made = Host(id=f"h-{ext}-{ref}", name="gast", display_name="gast", address="10.0.0.5", provider_ext_id=ext, provider_ref=ref)
    KNOWN[made.id] = made
    return made


class AuditLog:
    def __init__(self) -> None:
        self.entries: list[dict] = []
        self.fail = False

    async def log(self, **kw):
        if self.fail:
            raise RuntimeError("kaputt")
        self.entries.append(kw)


@pytest.fixture
def env(monkeypatch):
    from nodvard_deck_ext_proxmox import guest_ops

    connector = FakeConnector()

    async def connector_for(ctx, connection):
        return connector

    monkeypatch.setattr(guest_ops, "_connector_for", connector_for)
    audit = AuditLog()
    registry: dict = {}

    async def get(host_id):
        return registry[host_id] if host_id in registry else KNOWN.get(host_id)

    ctx = SimpleNamespace(ext_id="proxmox", hosts=SimpleNamespace(get=get), audit=audit)
    ops = guest_ops.ProxmoxGuestOps(ctx)
    connector.audit, connector.registry = audit, registry
    return ops, connector


def kinds(connector):
    return [c[0] for c in connector.calls]


def test_is_registered_capability(env):
    ops, _ = env
    assert isinstance(ops, GuestOps)
    assert GuestOps in ALL_CAPABILITIES


@pytest.mark.parametrize("ref", ["home/node/pve1", "home/qemu/pve1", "home/qemu/pve1/abc", "", "x"])
async def test_foreign_or_node_hosts_are_refused(env, ref):
    ops, connector = env
    h = host(ref)
    assert await ops.guest_info(h) is None
    assert await ops.snapshots(h) == []
    assert (await ops.power(h, "start", 10)).success is False
    assert (await ops.snapshot_and_wait(h, SNAP, 10)).success is False
    assert connector.calls == []


async def test_other_providers_host_is_refused(env):
    ops, connector = env
    h = host(ext="docker")
    assert (await ops.snapshot_and_wait(h, SNAP, 10)).success is False
    assert (await ops.rollback_and_restore(h, SNAP, "running")).success is False
    assert connector.calls == []


@pytest.mark.parametrize("name", ["manual", "nodvard-upd-", "nodvard-upd-../x", "nodvard-upd-a b", "x" * 41, "nodvard-upd-x\n"])
async def test_only_own_snapshot_names(env, name):
    ops, connector = env
    h = host()
    assert (await ops.snapshot_and_wait(h, name, 10)).success is False
    assert (await ops.delete_snapshot(h, name)).success is False
    assert (await ops.rollback_and_restore(h, name, "running")).success is False
    assert connector.calls == []


async def test_power_allows_only_start_and_shutdown(env):
    ops, connector = env
    for action in ("stop", "reboot", "reset", "suspend", ""):
        assert (await ops.power(host(), action, 10)).success is False
    assert connector.calls == []
    assert (await ops.power(host(), "start", 10)).success is True
    assert connector.calls[0][0] == "start"


async def test_shutdown_passes_timeout(env):
    ops, connector = env
    assert (await ops.power(host(), "shutdown", 90)).success is True
    assert connector.calls[0] == ("shutdown", {"timeout": 90})


@pytest.mark.parametrize("action", [None, 1, [], {}, True])
async def test_power_rejects_wrong_action_types_without_exception(env, action):
    ops, connector = env
    result = await ops.power(host(), action, 10)
    assert isinstance(result, GuestResult) and result.success is False
    assert "nicht erlaubt" in result.error
    assert connector.calls == []


@pytest.mark.parametrize("timeout", [None, "kaputt", "10", [], {}, True, float("nan"), float("inf"), 10**1000])
@pytest.mark.parametrize("method,subject", [("power", "shutdown"), ("snapshot_and_wait", SNAP)])
async def test_invalid_timeout_is_a_result_without_provider_call(env, timeout, method, subject):
    ops, connector = env
    result = await getattr(ops, method)(host(), subject, timeout)
    assert isinstance(result, GuestResult) and result.success is False
    assert "Wartezeit" in result.error
    assert connector.calls == []


async def test_snapshot_waits_for_task_end_and_checks_list(env):
    ops, connector = env
    result = await ops.snapshot_and_wait(host(), SNAP, 600)
    assert result.success is True
    assert ("wait", "UPID:snap", 600.0) in connector.calls


async def test_snapshot_still_running_is_error(env):
    ops, connector = env
    connector.task = {"status": "running"}
    result = await ops.snapshot_and_wait(host(), SNAP, 5)
    assert result.success is False
    assert "noch nicht fertig" in (result.error or "")


async def test_snapshot_task_failure_is_error(env):
    ops, connector = env
    connector.task = {"status": "stopped", "exitstatus": "ERROR: no space"}
    result = await ops.snapshot_and_wait(host(), SNAP, 5)
    assert result.success is False
    assert "no space" in (result.error or "")


async def test_snapshot_missing_from_list_is_error(env):
    ops, connector = env
    connector.snapshot_appears = False
    result = await ops.snapshot_and_wait(host(), SNAP, 5)
    assert result.success is False


async def test_timeout_is_capped(env):
    ops, connector = env
    await ops.snapshot_and_wait(host(), SNAP, 10**6)
    waits = [c for c in connector.calls if c[0] == "wait"]
    assert waits[0][2] <= 1800.0


async def test_snapshots_hide_current(env):
    ops, connector = env
    connector.snapshots = [{"name": "current"}, {"name": SNAP, "snaptime": 5}, {"name": "alt"}]
    assert [s.name for s in await ops.snapshots(host())] == [SNAP, "alt"]


async def test_rollback_restores_running_state(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})
    result = await ops.rollback_and_restore(host(), SNAP, "running")
    assert result.success is True
    assert kinds(connector)[-2:] == ["start", "wait"] or "start" in kinds(connector)
    assert connector.status == {"status": "running"}


async def test_rollback_restores_stopped_state(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})
    result = await ops.rollback_and_restore(host(), SNAP, "stopped")
    assert result.success is True
    assert "start" not in kinds(connector)
    assert connector.status == {"status": "stopped"}


async def test_rollback_start_failure_is_reported(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})
    original = connector.wait_for_task

    async def wait(node, upid, **kw):
        if upid == "UPID:power":
            return {"status": "stopped", "exitstatus": "ERROR: start failed"}
        return await original(node, upid, **kw)

    connector.wait_for_task = wait
    result = await ops.rollback_and_restore(host(), SNAP, "running")
    assert result.success is False and result.rolled_back is True
    assert "Zurückgerollt" in (result.error or "")


async def test_rollback_needs_existing_snapshot(env):
    ops, connector = env
    result = await ops.rollback_and_restore(host(), SNAP, "running")
    assert result.success is False and result.rolled_back is False
    assert "rollback" not in kinds(connector)


async def test_rollback_rejects_unknown_restore_state(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})
    assert (await ops.rollback_and_restore(host(), SNAP, "paused")).success is False
    assert "rollback" not in kinds(connector)


async def test_lxc_is_shut_down_before_rollback(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})
    result = await ops.rollback_and_restore(host("home/lxc/pve1/201"), SNAP, "running")
    assert result.success is True
    order = kinds(connector)
    assert order.index("shutdown") < order.index("rollback")


async def test_guest_info_reads_lock_agent_and_power(env):
    ops, connector = env
    connector.status = {"status": "running", "qmpstatus": "paused", "lock": "backup"}
    info = await ops.guest_info(host())
    assert (info.kind, info.vmid, info.node, info.power, info.locked, info.agent) == ("qemu", "100", "pve1", "paused", "backup", True)
    connector.status = {"status": "stopped"}
    connector.config = {}
    info = await ops.guest_info(host("home/lxc/pve1/201"))
    assert (info.power, info.locked, info.agent) == ("stopped", None, False)


async def test_storage_free_takes_tightest_pool(env):
    ops, connector = env
    connector.config = {
        "rootfs": "local-lvm:vm-1-disk-0,size=8G", "mp0": "big:vm-1-disk-1,size=1T",
        "ide2": "local:iso/x.iso,media=cdrom",
    }
    connector.pools = [
        {"storage": "local-lvm", "total": 1000, "avail": 100},
        {"storage": "big", "total": 1000, "avail": 900},
        {"storage": "local", "total": 10, "avail": 0},
    ]
    free = await ops.storage_free(host("home/lxc/pve1/201"))
    assert (free.storage, free.free_percent) == ("local-lvm", 10.0)


async def test_storage_free_unknown_is_none(env):
    ops, connector = env
    connector.pools = []
    assert await ops.storage_free(host()) is None
    connector.config = {"mp0": "/srv/data,mp=/data"}
    assert await ops.storage_free(host("home/lxc/pve1/201")) is None


async def test_busy_reports_backup_and_own_task_only(env):
    ops, connector = env
    connector.tasks = [{"type": "qmstart", "id": "100", "status": "OK", "endtime": 5}, {"type": "qmstart", "id": "999"}]
    assert await ops.busy(host()) is None
    connector.tasks.append({"type": "vzdump", "id": ""})
    assert "Sicherung" in await ops.busy(host())
    connector.tasks = [{"type": "qmsnapshot", "id": "100"}]
    assert await ops.busy(host()) is not None


@pytest.mark.parametrize("task", [
    {"type": "qmsnapshot", "id": "100", "status": "running"},
    {"type": "qmsnapshot", "id": "100", "status": "running", "endtime": 5},
    {"type": "vzdump", "id": "999", "status": "running"},
])
async def test_running_status_counts_as_busy(env, task):
    ops, connector = env
    connector.tasks = [task]
    assert isinstance(await ops.busy(host()), str)


@pytest.mark.parametrize("method,reader,message", [
    ("busy", "node_tasks", "Zustand des Knotens nicht lesbar."),
    ("snapshots", "list_snapshots", "Snapshot-Liste des Gasts nicht lesbar."),
])
@pytest.mark.parametrize("error_type", ["ProxmoxApiError", "RuntimeError"])
async def test_read_failure_is_an_explicit_error(env, method, reader, message, error_type):
    ops, connector = env
    error = (
        guest_ops_module().ProxmoxApiError("403 Forbidden")
        if error_type == "ProxmoxApiError" else RuntimeError("403 Forbidden")
    )
    setattr(connector, reader, AsyncMock(side_effect=error))
    result = await getattr(ops, method)(host())
    assert isinstance(result, GuestReadError) and result.error == message


async def test_delete_removes_only_checked_name(env):
    ops, connector = env
    assert (await ops.delete_snapshot(host(), SNAP)).success is True
    assert ("delete", SNAP) in connector.calls


def _request(payload):
    return ActionRequest(
        action_type="vm.snapshot", host_ref="h1", payload=payload, proposed_by=Actor.extension("test"), reason="Test",
    )


class _Ctx:
    ext_id = "proxmox"

    def __init__(self, h):
        self._h = h
        self.hosts = SimpleNamespace(get=self._get)

    async def _get(self, ref):
        return self._h


@pytest.mark.parametrize("name", ["../x", "1abc", "a", "x" * 41, "a b"])
async def test_executor_checks_name_when_creating_snapshot(monkeypatch, name):
    from nodvard_deck_ext_proxmox import capabilities

    connector = FakeConnector()

    async def connector_for(ctx, connection):
        return connector

    monkeypatch.setattr(capabilities, "_connector_for", connector_for)
    executor = capabilities.ProxmoxActionExecutor(_Ctx(host()))
    req = _request({"snapname": name})
    result = await executor.execute(req)
    assert result.success is False
    assert connector.calls == []


async def test_executor_still_creates_valid_snapshot(monkeypatch):
    from nodvard_deck_ext_proxmox import capabilities

    connector = FakeConnector()

    async def connector_for(ctx, connection):
        return connector

    monkeypatch.setattr(capabilities, "_connector_for", connector_for)
    executor = capabilities.ProxmoxActionExecutor(_Ctx(host()))
    for payload in ({"snapname": "mein-snap"}, {}):
        result = await executor.execute(_request(payload))
        assert result.success is True
    assert [c for c in connector.calls if c[0] == "snapshot"][0][1] == "mein-snap"


@pytest.mark.parametrize("ref", ["home/qemu/pve1?x=1/100", "home/qemu/../100", "home/qemu/pve1/\u0661\u0660\u0660", "a b/qemu/pve1/100"])
async def test_node_connection_and_unicode_vmid_are_checked(env, ref):
    ops, connector = env
    assert (await ops.power(host(ref), "start", 10)).success is False
    assert await ops.guest_info(host(ref)) is None
    assert connector.calls == []


async def test_host_must_match_the_registry(env):
    ops, connector = env
    mine = host()
    connector.registry[mine.id] = host("home/qemu/pve1/999")
    assert (await ops.power(mine, "start", 10)).success is False
    connector.registry[mine.id] = None
    assert (await ops.power(mine, "start", 10)).success is False
    assert connector.calls == []


async def test_every_change_is_logged(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})
    await ops.snapshot_and_wait(host(), "nodvard-upd-neu", 5)
    await ops.power(host(), "shutdown", 5)
    await ops.delete_snapshot(host(), SNAP)
    await ops.rollback_and_restore(host(), SNAP, "stopped")
    await ops.power(host(), "stop", 5)
    entries = connector.audit.entries
    assert [e["detail"]["operation"] for e in entries] == ["snapshot", "power", "snapshot_delete", "rollback", "power"]
    assert [e["outcome"] for e in entries] == ["success", "success", "success", "success", "failure"]
    assert all(e["action"] == "proxmox.guest_ops" and e["target_id"].startswith("h-") for e in entries)


async def test_reads_are_not_logged(env):
    ops, connector = env
    await ops.guest_info(host())
    await ops.snapshots(host())
    assert connector.audit.entries == []


async def test_failing_log_does_not_change_the_result(env):
    ops, connector = env
    connector.audit.fail = True
    assert (await ops.power(host(), "start", 5)).success is True


async def test_lxc_comes_back_when_rollback_fails_after_shutdown(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})

    async def failing_rollback(node, kind, vmid, name):
        raise guest_ops_module().ProxmoxApiError("kaputt")

    connector.snapshot_rollback = failing_rollback
    result = await ops.rollback_and_restore(host("home/lxc/pve1/201"), SNAP, "running")
    assert result.success is False and result.rolled_back is False
    assert "heruntergefahren und läuft wieder" in result.error
    assert connector.status == {"status": "running"}
    assert kinds(connector).count("shutdown") == 1 and "start" in kinds(connector)


async def test_lxc_rollback_task_failure_after_shutdown_is_reported(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})
    original = connector.wait_for_task

    async def wait(node, upid, **kw):
        if upid == "UPID:roll":
            return {"status": "stopped", "exitstatus": "ERROR: boom"}
        return await original(node, upid, **kw)

    connector.wait_for_task = wait
    result = await ops.rollback_and_restore(host("home/lxc/pve1/201"), SNAP, "stopped")
    assert result.success is False and result.rolled_back is False
    assert "boom" in result.error and "heruntergefahren" in result.error


def guest_ops_module():
    from nodvard_deck_ext_proxmox import guest_ops

    return guest_ops


async def test_lxc_shutdown_wait_error_says_state_is_unclear(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})

    async def wait(node, upid, **kw):
        raise guest_ops_module().ProxmoxApiError("Netz weg")

    connector.wait_for_task = wait
    result = await ops.rollback_and_restore(host("home/lxc/pve1/201"), SNAP, "running")
    assert result.success is False
    assert "unklar" in result.error
    assert "rollback" not in kinds(connector)


async def test_log_subject_is_shortened(env):
    ops, connector = env
    await ops.power(host(), "x" * 500, 5)
    assert len(connector.audit.entries[0]["detail"]["subject"]) <= 80


async def test_log_error_is_escaped_and_shortened(env):
    ops, connector = env
    connector.qemu_snapshot = AsyncMock(side_effect=guest_ops_module().ProxmoxApiError("Fehler\n" * 100))
    result = await ops.snapshot_and_wait(host(), SNAP, 5)
    error = connector.audit.entries[0]["detail"]["error"]
    assert error == repr(result.error)[:80]
    assert len(error) == 80 and "\n" not in error


async def test_wrapper_adds_calling_module_to_guest_ops_log(env, db_session, monkeypatch):
    provider, _ = env
    recorded = AsyncMock()
    monkeypatch.setattr(audit_service, "log", recorded)
    provider._ctx.audit = AuditHandle(_PermissionChecker("proxmox", ["audit.write"]), "proxmox")
    runtime = ExtensionRuntime()
    runtime.capabilities.provide("proxmox", GuestOps, provider)
    [wrapped] = await CapabilitiesHandle(runtime, "updates", ["proxmox"]).query(GuestOps)
    guest = host()
    result = await execute_approved(db_session, lambda: wrapped.power(guest, "start", 5), host_id=guest.id)
    assert result.success is True
    entries = [call.kwargs for call in recorded.await_args_list if call.kwargs.get("action") == "proxmox.guest_ops"]
    assert len(entries) == 1
    assert entries[0]["detail"]["caller_ext_id"] == "updates"
    assert entries[0]["actor_id"] == "proxmox"
    recorded.reset_mock()
    await provider.power(guest, "start", 5)
    assert "caller_ext_id" not in recorded.await_args.kwargs["detail"]


async def test_failed_restart_after_failed_rollback_keeps_both_messages(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})

    async def failing_rollback(node, kind, vmid, name):
        raise guest_ops_module().ProxmoxApiError("Rollback kaputt")

    async def failing_action(node, vmid, action, params=None):
        if action == "start":
            raise guest_ops_module().ProxmoxApiError("Start kaputt")
        connector.status = {"status": "stopped"}
        return "UPID:power"

    connector.snapshot_rollback = failing_rollback
    connector.lxc_action = failing_action
    result = await ops.rollback_and_restore(host("home/lxc/pve1/201"), SNAP, "running")
    assert result.success is False
    assert "Rollback kaputt" in result.error and "jetzt aus" in result.error


async def test_restore_error_after_successful_rollback_says_rolled_back(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})

    async def failing_action(node, vmid, action, params=None):
        raise guest_ops_module().ProxmoxApiError("Start kaputt")

    connector.qemu_action = failing_action
    result = await ops.rollback_and_restore(host(), SNAP, "running")
    assert result.success is False
    assert "Zurückgerollt auf" in result.error and "Start kaputt" in result.error


async def test_unreadable_state_after_rollback_still_says_rolled_back(env):
    ops, connector = env
    connector.snapshots.append({"name": SNAP})

    async def broken_status(node, vmid):
        raise guest_ops_module().ProxmoxApiError("Status kaputt")

    connector.qemu_status = broken_status
    result = await ops.rollback_and_restore(host(), SNAP, "running")
    assert result.success is False and result.rolled_back is True
    assert "Zurückgerollt auf" in result.error and "Status kaputt" in result.error


async def test_unexpected_exception_is_still_logged(env):
    ops, connector = env

    async def broken(node, vmid, name):
        raise KeyError("unerwartet")

    connector.qemu_snapshot = broken
    with pytest.raises(KeyError):
        await ops.snapshot_and_wait(host(), SNAP, 5)
    entry = connector.audit.entries[0]
    assert entry["outcome"] == "failure" and entry["detail"]["error"] == repr("KeyError")


async def test_host_list_is_refreshed_after_power_and_rollback(env, monkeypatch):
    from nodvard_deck_ext_proxmox import guest_ops

    ops, connector = env
    connector.snapshots.append({"name": SNAP})
    synced = []

    class Provider:
        def __init__(self, ctx):
            pass

        async def sync(self):
            synced.append(1)

    monkeypatch.setattr(guest_ops, "ProxmoxHostProvider", Provider)
    await ops.power(host(), "start", 5)
    await ops.rollback_and_restore(host(), SNAP, "running")
    await ops.snapshot_and_wait(host(), "nodvard-upd-x1", 5)
    assert len(synced) == 2
