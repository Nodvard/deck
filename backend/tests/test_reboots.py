"""Ungeplante Neustarts und Entwarnungen über die vorhandenen Kanäle."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, timedelta
from types import SimpleNamespace

import pytest
from nodvard_deck.core import maintenance, metrics_history
from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
from nodvard_deck.models import Action, Host, HostCredential, Notification, NotificationDelivery
from nodvard_deck.services import metrics_alerts, reboots, settings
from nodvard_sdk import ActionResult, ActionSpec, HostStatus, Risk
from nodvard_sdk.capabilities import ActionExecutor, HostProvider, MetricsProvider, NotificationChannel
from sqlalchemy import select
from window_helpers import WINDOW_NOW, window

T0 = int(WINDOW_NOW.timestamp())


class Channel:
    channel_id = "test-neustarts"
    label = "Test"
    uses_push_preferences = True

    def __init__(self):
        self.sent = []

    async def send(self, message):
        self.sent.append(message)

    async def test(self):
        pass


@pytest.fixture
async def monitor(db_session, monkeypatch):
    reset_extension_runtime()
    channel = Channel()
    get_extension_runtime().capabilities.provide("push", NotificationChannel, channel)
    host = Host(name="server", display_name="Server", address="192.0.2.1", status="up")
    db_session.add(host)
    await db_session.commit()

    @asynccontextmanager
    async def scope():
        yield db_session
        await db_session.commit()

    monkeypatch.setattr(reboots, "session_scope", scope)
    monkeypatch.setattr("nodvard_deck.db.session.session_scope", scope)
    monkeypatch.setattr(maintenance, "utcnow", lambda: WINDOW_NOW)
    yield SimpleNamespace(host=host, channel=channel, session=db_session)
    reset_extension_runtime()


async def sample(monitor, seconds, uptime):
    await observe_and_deliver(monitor, {monitor.host.id: (T0 + seconds, uptime)})


async def observe_and_deliver(monitor, samples, **kwargs):
    if await reboots.observe(samples, **kwargs):
        lock = asyncio.Lock()
        while await metrics_alerts.deliver_next(monitor.session, lock):
            pass


async def messages(monitor):
    return list((await monitor.session.execute(select(Notification).order_by(Notification.ts, Notification.id))).scalars())


async def restart(monitor):
    await sample(monitor, 0, 10000)
    await sample(monitor, 30, 10)


@pytest.mark.asyncio
async def test_restart_warns_once_and_recovers_after_two_minutes(monitor):
    await restart(monitor)
    assert len(monitor.channel.sent) == 1
    warning = monitor.channel.sent[0]
    assert warning.title == "Ungeplanter Neustart von Server"
    assert warning.severity.value == "warning"
    assert warning.payload["notification_type"] == "host.reboot"
    assert warning.payload["host_id"] == monitor.host.id
    for seconds in (60, 90, 120):
        await sample(monitor, seconds, seconds - 20)
    assert len(monitor.channel.sent) == 1
    await sample(monitor, 150, 130)
    assert len(monitor.channel.sent) == 2
    recovery = monitor.channel.sent[-1]
    assert recovery.title == "Server läuft nach dem Neustart stabil"
    assert recovery.severity.value == "info"
    assert recovery.correlation_id == warning.correlation_id
    await sample(monitor, 180, 160)
    assert len(await messages(monitor)) == 2


@pytest.mark.asyncio
async def test_saved_state_survives_deck_restart_without_duplicate_alarm(monitor):
    await restart(monitor)
    await monitor.session.commit()
    monitor.session.expire_all()
    await monitor.session.refresh(monitor.host)
    await sample(monitor, 60, 40)
    assert len(monitor.channel.sent) == 1
    await sample(monitor, 150, 130)
    assert len(monitor.channel.sent) == 2
    await sample(monitor, 180, 160)
    assert len(monitor.channel.sent) == 2


@pytest.mark.asyncio
async def test_first_sample_and_small_time_differences_stay_quiet(monitor):
    await sample(monitor, 0, 20)
    await sample(monitor, 30, 45)
    await sample(monitor, 60, 80)
    assert await messages(monitor) == []


@pytest.mark.asyncio
async def test_restart_is_found_even_if_new_uptime_is_longer_after_a_gap(monitor):
    await sample(monitor, 0, 100)
    await sample(monitor, 3600, 500)
    assert len(monitor.channel.sent) == 1


@pytest.mark.asyncio
async def test_missing_readings_do_not_count_as_stable(monitor):
    await restart(monitor)
    await sample(monitor, 300, 280)
    assert len(monitor.channel.sent) == 1
    await sample(monitor, 420, 400)
    assert len(monitor.channel.sent) == 2


@pytest.mark.asyncio
async def test_window_at_boot_time_applies_even_if_first_reading_is_later(monitor):
    await settings.set_global(monitor.session, "maintenance.windows", [window(minutes_ago=20, duration=10)])
    await sample(monitor, -1800, 10000)
    await sample(monitor, 0, 900)
    await sample(monitor, 120, 1020)
    assert await messages(monitor) == []


@pytest.mark.asyncio
async def test_window_for_another_host_does_not_hide_restart(monitor):
    await settings.set_global(monitor.session, "maintenance.windows", [window(["other"])])
    await restart(monitor)
    assert len(monitor.channel.sent) == 1


@pytest.mark.asyncio
async def test_recovery_suppressed_in_window_is_delivered_afterwards(monitor):
    await restart(monitor)
    await settings.set_global(monitor.session, "maintenance.windows", [window()])
    await sample(monitor, 150, 130)
    assert len(monitor.channel.sent) == 1
    (recovery,) = [row for row in await messages(monitor) if row.severity == "info"]
    await settings.set_global(monitor.session, "maintenance.windows", [])
    await sample(monitor, 180, 160)
    assert len(monitor.channel.sent) == 2
    assert monitor.channel.sent[-1].severity.value == "info"
    assert {row.id for row in await messages(monitor) if row.severity == "info"} == {recovery.id}
    deliveries = await monitor.session.scalars(
        select(NotificationDelivery.status).where(NotificationDelivery.notification_id == recovery.id),
    )
    assert set(deliveries) == {"suppressed", "sent"}
    await sample(monitor, 210, 190)
    assert len(monitor.channel.sent) == 2


async def test_deferred_recovery_waits_until_the_host_is_stable_again(monitor, monkeypatch):
    await restart(monitor)
    await settings.set_global(monitor.session, "maintenance.windows", [window()])
    await sample(monitor, 150, 130)
    await sample(monitor, 180, 10)
    monkeypatch.setattr(maintenance, "utcnow", lambda: WINDOW_NOW + timedelta(minutes=10))
    await settings.set_global(monitor.session, "maintenance.windows", [])
    for seconds in (210, 240, 299):
        await sample(monitor, seconds, seconds - 170)
    assert len(monitor.channel.sent) == 1
    await sample(monitor, 300, 130)
    assert len(monitor.channel.sent) == 2
    assert len(await messages(monitor)) == 2


@pytest.mark.parametrize("window_before_recovery", [False, True])
async def test_waiting_reboot_push_respects_maintenance(monitor, window_before_recovery):
    await sample(monitor, 0, 10000)
    if window_before_recovery:
        await sample(monitor, 30, 10)
        assert await reboots.observe({monitor.host.id: (T0 + 150, 130)})
    else:
        assert await reboots.observe({monitor.host.id: (T0 + 30, 10)})

    await settings.set_global(monitor.session, "maintenance.windows", [window()])
    await metrics_alerts.deliver_next(monitor.session, asyncio.Lock())
    assert len(monitor.channel.sent) == int(window_before_recovery)
    assert "suppressed" in (await monitor.session.scalars(select(NotificationDelivery.status))).all()

    await settings.set_global(monitor.session, "maintenance.windows", [])
    await sample(monitor, 150 if not window_before_recovery else 180, 130 if not window_before_recovery else 160)
    assert len(monitor.channel.sent) == (2 if window_before_recovery else 0)
    assert len(await messages(monitor)) == 2


async def test_saved_recovery_without_id_reuses_its_history_entry(monitor):
    await restart(monitor)
    await settings.set_global(monitor.session, "maintenance.windows", [window()])
    await sample(monitor, 150, 130)
    history = await messages(monitor)
    recovery, = (row for row in history if row.severity == "info")
    recovery.payload = {key: value for key, value in recovery.payload.items() if key != "recovered"}
    state = await settings.get_global(monitor.session, reboots.KEY_STATE)
    entry = dict(state[monitor.host.id], heard=False)
    entry.pop("recovery_id")
    await settings.set_global(monitor.session, reboots.KEY_STATE, {monitor.host.id: entry})
    await settings.set_global(monitor.session, "maintenance.windows", [])
    await sample(monitor, 180, 160)
    assert len(monitor.channel.sent) == 2
    assert {row.id for row in await messages(monitor)} == {row.id for row in history}


async def test_recovery_stays_silent_if_restart_warning_was_muted(monitor, monkeypatch):
    await settings.set_global(monitor.session, "maintenance.windows", [window(minutes_ago=1, duration=2)])
    await sample(monitor, -120, 10000)
    await sample(monitor, 0, 90)
    (warning,) = await messages(monitor)
    assert warning.severity == "warning"
    assert monitor.channel.sent == []

    monkeypatch.setattr(maintenance, "utcnow", lambda: WINDOW_NOW + timedelta(minutes=2))
    await sample(monitor, 120, 210)
    await sample(monitor, 150, 240)
    assert {row.severity for row in await messages(monitor)} == {"warning", "info"}
    assert monitor.channel.sent == []
    assert (await monitor.session.scalars(select(NotificationDelivery.status))).all() == ["suppressed"] * 2


async def action(monitor, action_type="vm.reboot", status="succeeded", seconds=10, *, host_id=None, **extra):
    row = Action(ext_id="proxmox", action_type=action_type, host_id=host_id or monitor.host.id, status=status,
                 executed_at=WINDOW_NOW + timedelta(seconds=seconds), payload={},
                 proposed_by_type="user", proposed_by_id="test", reason="Server neu starten", **extra)
    monitor.session.add(row)
    await monitor.session.commit()
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["vm.reboot", "vm.reset", "node.reboot", "nexus_soc.reboot", "vm.snapshot_rollback", "nexus_soc.guest_rollback"])
async def test_executed_deck_restart_stays_quiet_and_is_only_used_once(monitor, kind):
    await action(monitor, action_type=kind)
    await restart(monitor)
    assert await messages(monitor) == []
    await sample(monitor, 60, 5)
    assert len(monitor.channel.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["proposed", "approved", "denied", "failed"])
async def test_unexecuted_or_failed_action_does_not_hide_restart(monitor, status):
    await action(monitor, status=status)
    await restart(monitor)
    assert len(monitor.channel.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["executing", "failed"])
async def test_running_action_and_uncertain_outcome_count_as_planned(monitor, status):
    await action(monitor, status=status, result={"detail": {"outcome_pending": True}})
    await restart(monitor)
    assert await messages(monitor) == []


@pytest.mark.asyncio
async def test_old_or_unrelated_actions_do_not_hide_restart(monitor):
    await action(monitor, seconds=-3600)
    await action(monitor, action_type="system.service_restart")
    await restart(monitor)
    assert len(monitor.channel.sent) == 1


@pytest.mark.parametrize("kind", ["vm.shutdown", "vm.stop"])
async def test_powering_off_does_not_explain_a_later_boot(monitor, kind):
    await action(monitor, action_type=kind)
    await restart(monitor)
    (notice,) = await messages(monitor)
    assert notice.payload["notification_type"] == "host.reboot"


async def test_two_planned_restarts_cannot_hide_a_third_restart(monitor):
    await sample(monitor, 0, 10000)
    await action(monitor, seconds=10)
    await sample(monitor, 30, 10)
    await action(monitor, seconds=50)
    await sample(monitor, 60, 5)
    assert await messages(monitor) == []
    await monitor.session.commit()
    monitor.session.expire_all()
    await monitor.session.refresh(monitor.host)
    await sample(monitor, 90, 2)
    (notice,) = await messages(monitor)
    assert notice.payload["host_id"] == monitor.host.id


@pytest.mark.parametrize(("node_at", "guest_at", "next_boot_planned"), [(5, 15, False), (25, 28, True)])
async def test_parent_reboot_and_guest_start_explain_only_their_boot(monitor, node_at, guest_at, next_boot_planned):
    node = Host(name="pve", address="192.0.2.2", provider_ext_id="proxmox", provider_ref="cluster/node/pve")
    monitor.host.provider_ext_id = node.provider_ext_id
    monitor.host.host_metadata = {"parent_ref": node.provider_ref}
    monitor.session.add(node)
    await monitor.session.commit()
    await action(monitor, action_type="node.reboot", host_id=node.id, seconds=node_at)
    await action(monitor, action_type="vm.start", seconds=guest_at)
    await restart(monitor)
    assert await messages(monitor) == []
    await sample(monitor, 60, 5)
    if next_boot_planned:
        assert await messages(monitor) == []
        await sample(monitor, 90, 2)
    (notice,) = await messages(monitor)
    assert notice.payload["host_id"] == monitor.host.id


@pytest.mark.parametrize(("parent_ref", "seconds", "expected"), [
    ("cluster/node/pve", 10, True),
    ("other/node/pve", 10, False),
    ("cluster/node/pve", -3600, False),
])
async def test_only_a_recent_reboot_of_the_parent_node_explains_guest_boots(monitor, parent_ref, seconds, expected):
    node = Host(name="pve", address="192.0.2.2", provider_ext_id="proxmox", provider_ref="cluster/node/pve")
    guest = Host(name="guest", address="192.0.2.3", provider_ext_id="proxmox", provider_ref="cluster/lxc/pve/101",
                 host_metadata={"parent_ref": parent_ref})
    monitor.host.provider_ext_id = guest.provider_ext_id
    monitor.host.provider_ref = "cluster/qemu/pve/100"
    monitor.host.host_metadata = {"parent_ref": parent_ref}
    monitor.session.add_all([node, guest])
    await monitor.session.commit()
    await action(monitor, action_type="node.reboot", host_id=node.id, seconds=seconds)
    ids = (monitor.host.id, guest.id)
    await reboots.observe({hid: (T0, 10000) for hid in ids})
    await reboots.observe({hid: (T0 + 30, 10) for hid in ids})
    assert {row.payload["host_id"] for row in await messages(monitor)} == (set() if expected else set(ids))
    if expected:
        await sample(monitor, 60, 5)
        (notice,) = await messages(monitor)
        assert notice.payload["host_id"] == monitor.host.id


class _NodeProvider:
    provider_id = "proxmox"

    async def discover_hosts(self):
        return []

    async def host_status(self, provider_ref):
        return HostStatus.UP

    async def host_actions(self, provider_ref):
        return [ActionSpec(action_type="node.reboot", label="Knoten neu starten", host_bound=True, default_risk=Risk.CRITICAL)]


class _NodeReboot:
    action_types = frozenset({"node.reboot"})

    async def execute(self, req):
        return ActionResult(success=True, output="Neustart angestoßen.")

    async def dry_run(self, req):
        return None


async def test_node_reboot_from_the_host_page_explains_guest_boots(client, db_session):
    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    node = Host(name="pve", address="192.0.2.2", provider_ext_id="proxmox", provider_ref="cluster/node/pve")
    guests = [
        Host(name=f"gast-{vmid}", address=f"192.0.2.{vmid - 90}", provider_ext_id="proxmox",
             provider_ref=f"cluster/{kind}/pve/{vmid}", host_metadata={"parent_ref": "cluster/node/pve"})
        for kind, vmid in (("qemu", 100), ("lxc", 101))
    ]
    db_session.add_all([node, *guests])
    await db_session.commit()
    capabilities = get_extension_runtime().capabilities
    capabilities.provide("proxmox", HostProvider, _NodeProvider())
    capabilities.provide("proxmox", ActionExecutor, _NodeReboot())

    proposed = await client.post(f"/api/v1/hosts/{node.id}/actions/node.reboot", json={"reason": "Kernel-Update"}, headers=headers)
    assert proposed.status_code == 202, proposed.text
    approved = await client.post(f"/api/v1/actions/{proposed.json()['id']}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "succeeded"
    row = await db_session.get(Action, proposed.json()["id"])
    await db_session.refresh(row)
    assert (row.ext_id, row.gate_decision["executor_ext_id"]) == ("core", "proxmox")

    executed = int(row.executed_at.replace(tzinfo=UTC).timestamp())
    ids = [guest.id for guest in guests]
    await reboots.observe({hid: (executed - 60, 10000) for hid in ids})
    await reboots.observe({hid: (executed + 30, 10) for hid in ids})
    assert (await db_session.scalars(select(Notification))).all() == []


async def test_core_node_reboot_run_by_another_extension_does_not_explain_guest_boots(monitor):
    node = Host(name="pve", address="192.0.2.2", provider_ext_id="proxmox", provider_ref="cluster/node/pve")
    monitor.host.provider_ext_id = node.provider_ext_id
    monitor.host.host_metadata = {"parent_ref": node.provider_ref}
    monitor.session.add(node)
    await monitor.session.commit()
    monitor.session.add(Action(
        ext_id="core", action_type="node.reboot", host_id=node.id, status="succeeded",
        executed_at=WINDOW_NOW + timedelta(seconds=10), payload={}, gate_decision={"executor_ext_id": "other"},
        proposed_by_type="user", proposed_by_id="test", reason="Server neu starten",
    ))
    await monitor.session.commit()
    await restart(monitor)
    assert len(monitor.channel.sent) == 1


async def test_out_of_range_uptime_does_not_interrupt_other_hosts(monitor):
    invalid = monitor.host
    invalid.provider_ext_id = "proxmox"
    other = Host(name="other", address="192.0.2.2", status="up")
    monitor.session.add(other)
    await monitor.session.commit()
    await reboots.observe({invalid.id: (T0, 1e30), other.id: (T0, 10000)})
    await reboots.observe({invalid.id: (T0 + 30, 1e20), other.id: (T0 + 30, 10)})
    (notice,) = await messages(monitor)
    assert notice.payload["host_id"] == other.id
    state = await settings.get_global(monitor.session, reboots.KEY_STATE)
    assert invalid.id not in state


async def test_regular_three_minute_samples_allow_recovery(monitor, monkeypatch):
    from nodvard_deck.config import get_settings

    monkeypatch.setattr(get_settings(), "metrics_interval_s", 180)
    await sample(monitor, 0, 10000)
    await sample(monitor, 180, 10)
    await sample(monitor, 360, 190)
    assert [notice.severity for notice in await messages(monitor)].count("info") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", ["info", "warning", "critical"])
async def test_selected_severity_and_push_preferences_use_notification_center(monitor, severity):
    await settings.set_global(monitor.session, reboots.KEY_SEVERITY, severity)
    await settings.set_global(monitor.session, "notifications.push_types", {"host.reboot": {"enabled": False}})
    await restart(monitor)
    (notice,) = await messages(monitor)
    assert notice.severity == severity
    assert monitor.channel.sent == []
    delivery = (await monitor.session.execute(select(NotificationDelivery))).scalar_one()
    assert delivery.status == "skipped"


@pytest.mark.asyncio
async def test_disabled_detection_keeps_baseline_current(monitor):
    await settings.set_global(monitor.session, reboots.KEY_ENABLED, False)
    await restart(monitor)
    await settings.set_global(monitor.session, reboots.KEY_ENABLED, True)
    await sample(monitor, 60, 40)
    assert await messages(monitor) == []
    await sample(monitor, 90, 10)
    assert len(monitor.channel.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, True, 0, -1, float("nan"), float("inf"), "20"])
async def test_invalid_uptime_leaves_baseline_untouched(monitor, invalid):
    await sample(monitor, 0, 10000)
    await sample(monitor, 30, invalid)
    await sample(monitor, 60, 10060)
    assert await messages(monitor) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("sample_method", [
    "sample_many", "sample_many_with_power_state", "sample_many_with_timestamps", "sample_many_with_observations",
])
async def test_guests_with_provider_history_are_checked_by_collector(monitor, monkeypatch, tmp_path, sample_method):
    class Provider:
        async def history(self, host, range_name):
            return {}

        async def sample_many(self, hosts):
            return {h.id: {"uptime_s": uptime[0]} for h in hosts}

    provider = Provider()
    monitor.host.provider_ext_id = "proxmox"
    await monitor.session.commit()
    uptime = [10000]
    now = [T0]
    monkeypatch.setattr(metrics_history.time, "time", lambda: now[0])

    if sample_method != "sample_many":
        async def sample_many(hosts):
            values = {h.id: {"uptime_s": uptime[0]} for h in hosts}
            power = {h.id: "running" for h in hosts}
            if sample_method == "sample_many_with_power_state":
                return values, power
            return values, power, {h.id: now[0] for h in hosts}

        provider.sample_many = None
        setattr(provider, sample_method, sample_many)

    async def resolve(*args):
        return provider

    monkeypatch.setattr(metrics_history, "resolve_metrics_provider", resolve)
    def collector():
        return metrics_history.MetricsCollector(metrics_history.MetricsStore(tmp_path / "metrics.db"),
                                               interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    first = collector()
    await first.collect_once()
    now[0], uptime[0] = T0 + 30, 10
    await first.collect_once()
    await first._delivery_task
    assert len(monitor.channel.sent) == 1
    state = await settings.get_global(monitor.session, metrics_alerts.KEY_STATE)
    assert state[monitor.host.id]["last_success"] == T0 + 30
    if sample_method != "sample_many":
        assert state[monitor.host.id]["power_state"] == "running"
    await first.stop()
    second = collector()
    now[0], uptime[0] = T0 + 60, 40
    await second.collect_once()
    assert len(monitor.channel.sent) == 1
    await second.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("guest_history", [False, True])
async def test_linux_ssh_samples_reach_detection(monitor, monkeypatch, tmp_path, guest_history):
    class Provider:
        async def sample(self, host):
            calls.append(host.id)
            return {"uptime_s": uptime[0]}

    class GuestProvider:
        async def history(self, host, range_name):
            return {}

        async def sample_many_with_power_state(self, hosts):
            return {}, {host.id: power[0] for host in hosts}

    provider = Provider()
    calls = []
    power = ["running"]
    uptime = [10000]
    now = [T0]
    if guest_history:
        monitor.host.kind = "vm"
        monitor.host.provider_ext_id = "proxmox"
        monitor.host.host_metadata = {"power_state": "stopped"}
        get_extension_runtime().capabilities.provide("proxmox", MetricsProvider, GuestProvider())
        await monitor.session.commit()
    monkeypatch.setattr(metrics_history.time, "time", lambda: now[0])
    monkeypatch.setattr(metrics_history, "metrics_provider_owner", lambda p: "system")

    async def resolve(*args):
        return provider

    monkeypatch.setattr(metrics_history, "resolve_metrics_provider", resolve)
    collector = metrics_history.MetricsCollector(metrics_history.MetricsStore(tmp_path / "metrics.db"),
                                                interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    await collector.collect_once()
    now[0], uptime[0] = T0 + 30, 10
    await collector.collect_once()
    await collector._delivery_task
    assert len(monitor.channel.sent) == 1
    state = await settings.get_global(monitor.session, metrics_alerts.KEY_STATE)
    assert state[monitor.host.id]["last_success"] == T0 + 30
    assert calls == [monitor.host.id, monitor.host.id]
    if guest_history:
        now[0], power[0] = T0 + 60, "stopped"
        assert await collector.collect_once() == 0
        assert calls == [monitor.host.id, monitor.host.id]
        assert len(monitor.channel.sent) == 1
    await collector.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["server", "vm"])
@pytest.mark.parametrize("missing", [None, "ssh", "uptime", "boot_time"])
async def test_guest_linux_boot_sample_survives_provider_fallback(monitor, monkeypatch, tmp_path, kind, missing):
    class Provider:
        async def history(self, host, range_name):
            return {}

        async def sample_many(self, hosts):
            return {host.id: {"uptime_s": 10000 + now[0] - T0} for host in hosts}

    class Reader:
        async def supports(self, host):
            return True

        async def boot_sample(self, host):
            if unavailable:
                raise TimeoutError()
            return (None if missing == "boot_time" else started, None if missing == "uptime" else uptime)

        async def sample(self, host):
            boot, age = await self.boot_sample(host)
            values = {"boot_time_s": boot, "uptime_s": age, "boot_uptime_s": age}
            return {key: value for key, value in values.items() if value is not None}

    registry = get_extension_runtime().capabilities
    registry.provide("system", MetricsProvider, Reader())
    registry.provide("proxmox", MetricsProvider, Provider())
    monitor.host.kind = kind
    monitor.host.provider_ext_id = "proxmox"
    monitor.session.add(HostCredential(host_id=monitor.host.id, kind="ssh_key", secret_id="test", is_default=True))
    await monitor.session.commit()
    collector = metrics_history.MetricsCollector(metrics_history.MetricsStore(tmp_path / "metrics.db"),
                                                interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    started, uptime, unavailable = T0 - 600, 600, False
    now = [T0]
    monkeypatch.setattr(metrics_history.time, "time", lambda: now[0])
    try:
        await collector.collect_once()
        now[0], uptime, unavailable = T0 + 30, 630, missing == "ssh"
        await collector.collect_once()
        assert await messages(monitor) == []
        now[0], started, uptime, unavailable = T0 + 60, T0 + 40, 20, False
        await collector.collect_once()
        if collector._delivery_task is not None:
            await collector._delivery_task
        (notice,) = await messages(monitor)
        assert notice.payload["host_id"] == monitor.host.id
    finally:
        await collector.stop()


async def test_linux_clock_step_does_not_restart_the_stability_timer(monitor, monkeypatch, tmp_path):
    class Provider:
        async def supports(self, host):
            return True

        async def sample(self, host):
            return {"boot_time_s": started, "uptime_s": uptime}

    get_extension_runtime().capabilities.provide("system", MetricsProvider, Provider())
    store = metrics_history.MetricsStore(tmp_path / "metrics.db")
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    now, started, uptime = T0, T0 - 600, 600.0
    monkeypatch.setattr(metrics_history.time, "time", lambda: now)
    try:
        assert await collector.collect_once() == 1
        now, started, uptime = T0 + 30, T0 + 20, 10.0
        assert await collector.collect_once() == 1
        await collector._delivery_task
        now, started, uptime = T0 + 60, T0 - 3580, 40.0
        assert await collector.collect_once() == 1
        now, uptime = T0 + 150, 130.0
        assert await collector.collect_once() == 1
        await collector._delivery_task
        assert [row.severity for row in await messages(monitor)] == ["warning", "info"]
    finally:
        await collector.stop()


async def test_boot_time_does_not_enter_metrics_history(monitor, monkeypatch, tmp_path):
    class Provider:
        async def supports(self, host):
            return True

        async def sample(self, host):
            return {"boot_time_s": T0 - 120, "uptime_s": 120.0}

    get_extension_runtime().capabilities.provide("system", MetricsProvider, Provider())
    store = metrics_history.MetricsStore(tmp_path / "metrics.db")
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history.time, "time", lambda: T0)
    try:
        assert await collector.collect_once() == 1
        history = store.query(monitor.host.id, "1h", T0, interval_s=30, raw_retention_s=3600)
        assert set(history["series"]) == {"uptime_s"}
        state = await settings.get_global(monitor.session, reboots.KEY_STATE)
        assert state[monitor.host.id]["started"] == T0 - 120
    finally:
        await collector.stop()


@pytest.mark.asyncio
async def test_settings_api_defaults_validation_and_audit(client, db_session):
    from nodvard_deck.models import AuditEntry

    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    response = await client.get("/api/v1/settings", headers=headers)
    values = {row["key"]: row["value"] for row in response.json()}
    assert values[reboots.KEY_ENABLED] is True
    assert values[reboots.KEY_SEVERITY] == "warning"
    assert values[metrics_alerts.KEY_ENABLED] is True
    assert values[metrics_alerts.KEY_MINUTES] == 5
    changes = [
        (reboots.KEY_ENABLED, False), (reboots.KEY_SEVERITY, "critical"),
        (metrics_alerts.KEY_ENABLED, False), (metrics_alerts.KEY_MINUTES, 3),
    ]
    for key, value in changes:
        saved = await client.put(f"/api/v1/settings/{key}", json={"value": value}, headers=headers)
        assert saved.status_code == 200, saved.text
        assert saved.json()["value"] == value
    for value in ("high", "Warnung", 3, True):
        assert (await client.put(f"/api/v1/settings/{reboots.KEY_SEVERITY}", json={"value": value}, headers=headers)).status_code == 422
    assert (await client.put(f"/api/v1/settings/{reboots.KEY_ENABLED}", json={"value": "false"}, headers=headers)).status_code == 422
    assert (await client.put(f"/api/v1/settings/{reboots.KEY_ENABLED}", json={"value": True})).status_code == 401
    rows = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "system.settings.changed"))).scalars().all()
    assert {row.target_id for row in rows} >= {key for key, _ in changes}
    types = (await client.get("/api/v1/settings/notification-types", headers=headers)).json()
    assert {row["id"] for row in types} >= {"host.reboot", "host.metrics_missing", "host.metrics_recovered"}


@pytest.mark.asyncio
async def test_committed_alarm_is_not_repeated_after_an_interrupted_delivery(monitor, monkeypatch):
    from nodvard_deck.services import notifications

    dispatch = notifications.dispatch

    async def interrupted(*args, **kwargs):
        await dispatch(*args, **kwargs)
        raise RuntimeError("Abbruch nach dem Speichern")

    await sample(monitor, 0, 10000)
    monkeypatch.setattr(notifications, "dispatch", interrupted)
    with pytest.raises(RuntimeError):
        await sample(monitor, 30, 10)
    monkeypatch.setattr(notifications, "dispatch", dispatch)
    await sample(monitor, 60, 40)
    assert len(await messages(monitor)) == 1
    await sample(monitor, 150, 130)
    assert len(await messages(monitor)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("metadata", "observed", "read_boot"), [
    pytest.param({"power_state": "stopped"}, None, False, id="stopped"),
    pytest.param({"power_state": "paused"}, None, False, id="paused"),
    pytest.param({"gone_since": T0}, None, False, id="gone"),
    pytest.param({"power_state": "running"}, "stopped", False, id="just-stopped"),
    pytest.param({"power_state": "stopped"}, "running", True, id="running-again"),
])
async def test_boot_time_read_respects_provider_power_state(monitor, tmp_path, metadata, observed, read_boot):
    class Provider:
        async def history(self, host, range_name):
            return {}

        async def sample_many_with_power_state(self, hosts):
            return {}, {host.id: observed for host in hosts} if observed else {}

    class Reader:
        async def supports(self, host):
            return host.has_credential and host.credential_kind == "ssh_key"

        async def boot_sample(self, host):
            calls.append(host.id)

    host = monitor.host
    host.kind = "server"
    host.provider_ext_id = "proxmox"
    host.host_metadata = metadata
    monitor.session.add(HostCredential(host_id=host.id, kind="ssh_key", secret_id="test", is_default=True))
    await monitor.session.commit()
    registry = get_extension_runtime().capabilities
    registry.provide("proxmox", MetricsProvider, Provider())
    registry.provide("system", MetricsProvider, Reader())
    calls = []
    collector = metrics_history.MetricsCollector(metrics_history.MetricsStore(tmp_path / "metrics.db"),
                                                interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    try:
        await collector.collect_once()
        assert calls == ([host.id] if read_boot else [])
    finally:
        await collector.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", [(1, 2), (1,), (2,)], ids=["both", "first", "second"])
async def test_proxmox_node_reboot_is_detected_during_ssh_outage(monitor, monkeypatch, tmp_path, outage):
    class Provider:
        async def history(self, host, range_name):
            return {}

        async def sample_many(self, hosts):
            return {host.id: {"uptime_s": uptime} for host in hosts}

    class Reader:
        async def supports(self, host):
            return True

        async def boot_sample(self, host):
            calls.append(host.id)
            if len(calls) in outage:
                raise TimeoutError()
            return now - uptime, uptime

    registry = get_extension_runtime().capabilities
    registry.provide("proxmox", MetricsProvider, Provider())
    registry.provide("system", MetricsProvider, Reader())
    host = monitor.host
    host.kind = "hypervisor"
    host.provider_ext_id = "proxmox"
    host.provider_ref = "cluster/node/pve"
    monitor.session.add(HostCredential(host_id=host.id, kind="ssh_key", secret_id="test", is_default=True))
    await monitor.session.commit()
    calls = []
    collector = metrics_history.MetricsCollector(metrics_history.MetricsStore(tmp_path / "metrics.db"),
                                                interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history.time, "time", lambda: now)
    try:
        now, uptime = T0, 10000
        await collector.collect_once()
        now, uptime = T0 + 30, 10
        await collector.collect_once()
        if collector._delivery_task is not None:
            await collector._delivery_task
        assert calls == [host.id, host.id]
        assert len(monitor.channel.sent) == 1
        now, uptime = T0 + 60, 40
        await collector.collect_once()
        if collector._delivery_task is not None:
            await collector._delivery_task
        assert len(monitor.channel.sent) == 1
    finally:
        await collector.stop()


@pytest.mark.asyncio
async def test_boot_time_read_failure_does_not_fall_back_to_vm_process_uptime(monitor, monkeypatch, tmp_path):
    class Reader:
        async def supports(self, host):
            return True

        async def boot_sample(self, host):
            raise TimeoutError()

    reader = Reader()
    get_extension_runtime().capabilities.provide("system", MetricsProvider, reader)
    monkeypatch.setattr(metrics_history, "metrics_provider_owner", lambda p: "system")
    collector = metrics_history.MetricsCollector(metrics_history.MetricsStore(tmp_path / "metrics.db"),
                                                interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    host = SimpleNamespace(id=monitor.host.id, kind="vm", has_credential=True, os_family="linux", metadata={})
    uptimes = {host.id: (T0, 10000)}
    await collector._read_boot_times([(host.id, host, "proxmox")], [object()], uptimes, asyncio.Semaphore(1))
    assert uptimes == {}
    await collector.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("uptime", [25, 28])
async def test_exact_linux_start_time_finds_two_close_boots(monitor, uptime):
    host_id = monitor.host.id
    await observe_and_deliver(monitor, {host_id: (T0, 20)}, boot_times={host_id: T0 - 20})
    await observe_and_deliver(monitor, {host_id: (T0 + 30, uptime)}, boot_times={host_id: T0 + 30 - uptime})
    assert len(monitor.channel.sent) == 1


@pytest.mark.asyncio
async def test_changing_from_provider_uptime_to_linux_start_time_sets_a_baseline(monitor):
    host_id = monitor.host.id
    await sample(monitor, 0, 10000)
    await reboots.observe({host_id: (T0 + 30, 500)}, boot_times={host_id: T0 - 470})
    assert await messages(monitor) == []


@pytest.mark.asyncio
async def test_all_hosts_in_one_round_keep_their_state(monitor):
    other = Host(name="gast", address="192.0.2.2", status="up", provider_ext_id="proxmox")
    monitor.session.add(other)
    await monitor.session.commit()
    ids = [monitor.host.id, other.id]
    await observe_and_deliver(monitor, {hid: (T0, 10000) for hid in ids})
    await observe_and_deliver(monitor, {hid: (T0 + 30, 10) for hid in ids})
    await monitor.session.commit()
    monitor.session.expire_all()
    await monitor.session.refresh(monitor.host)
    await reboots.observe({hid: (T0 + 60, 40) for hid in ids})
    assert len(monitor.channel.sent) == 2
    state = await settings.get_global(monitor.session, reboots.KEY_STATE)
    assert all(state[hid]["alerting"] for hid in ids)
