from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
from nodvard_deck.models import AuditEntry, Host, Notification, NotificationDelivery
from nodvard_deck.services import (
    metrics_alerts,
    notification_types,
    settings,
)
from nodvard_sdk.capabilities import NotificationChannel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from window_helpers import window

T0 = 1_760_000_000


@pytest.fixture
def channel():
    reset_extension_runtime()
    channel = AsyncMock()
    channel.channel_id = "test-push"
    channel.uses_push_preferences = True
    get_extension_runtime().capabilities.provide("test", NotificationChannel, channel)
    yield channel
    reset_extension_runtime()


async def host(session, **fields):
    row = Host(name=fields.pop("name", "server1"), address="10.0.0.5", status=fields.pop("status", "up"), **fields)
    session.add(row)
    await session.commit()
    return row


async def check(session, row, now, *, success=False):
    await check_round(session, {row.id}, {row.id: now} if success else {}, now)


async def check_round(session, host_ids, successes, now):
    await metrics_alerts.check(session, host_ids, successes, now)
    await session.commit()
    lock = asyncio.Lock()
    while await metrics_alerts.deliver_next(session, lock):
        pass


async def notes(session):
    return list((await session.execute(select(Notification).order_by(Notification.ts))).scalars())


@pytest.mark.asyncio
async def test_alarm_and_recovery_with_open_ssh_port(db_session, channel):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    await check(db_session, row, T0 + 300)
    assert await notes(db_session) == []
    await check(db_session, row, T0 + 301)
    await check(db_session, row, T0 + 600)
    alarm, = await notes(db_session)
    assert alarm.title == "Server server1: keine Messwerte"
    assert alarm.severity == "warning"
    assert alarm.payload["host_id"] == row.id
    assert alarm.payload["notification_type"] == "host.metrics_missing"
    await db_session.refresh(row)
    assert row.status == "up"
    await check(db_session, row, T0 + 601, success=True)
    await check(db_session, row, T0 + 602, success=True)
    alarm, recovery = await notes(db_session)
    assert recovery.severity == "info"
    assert recovery.payload["notification_type"] == "host.metrics_recovered"
    assert recovery.correlation_id == alarm.correlation_id
    assert channel.send.await_count == 2


@pytest.mark.asyncio
async def test_missing_first_measurement_and_configured_timeout(db_session, channel):
    row = await host(db_session)
    await settings.set_global(db_session, metrics_alerts.KEY_MINUTES, 1)
    await check(db_session, row, T0)
    await check(db_session, row, T0 + 60)
    assert await notes(db_session) == []
    await check(db_session, row, T0 + 61)
    assert "mehr als einer Minute" in (await notes(db_session))[0].body
    assert channel.send.await_count == 1


@pytest.mark.asyncio
async def test_restart_keeps_last_success_and_does_not_repeat_alarm(db_session, channel):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with factory() as restarted:
        await check_round(restarted, {row.id}, {}, T0 + 301)
        await restarted.commit()
    async with factory() as restarted:
        await check_round(restarted, {row.id}, {}, T0 + 1000)
        await restarted.commit()
        await check_round(restarted, {row.id}, {row.id: T0 + 1001}, T0 + 1001)
        await restarted.commit()
    assert [n.severity for n in await notes(db_session)] == ["warning", "info"]
    assert channel.send.await_count == 2


@pytest.mark.asyncio
async def test_interrupted_push_retries_without_another_history_entry(db_session, channel):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    channel.send.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await check(db_session, row, T0 + 301)
    await db_session.rollback()
    channel.send.side_effect = None
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    row_id = (await notes(db_session))[0].payload["host_id"]
    async with factory() as restarted:
        await check_round(restarted, {row_id}, {}, T0 + 302)
        await restarted.commit()
        await check_round(restarted, {row_id}, {row_id: T0 + 303}, T0 + 303)
        await restarted.commit()
    assert [n.severity for n in await notes(db_session)] == ["warning", "info"]
    assert [call.args[0].severity.value for call in channel.send.await_args_list] == ["warning", "warning", "info"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovers_in_window", [False, True])
async def test_maintenance_records_both_directions_and_catches_up(db_session, channel, window_clock, recovers_in_window):
    row = await host(db_session)
    await settings.set_global(db_session, "maintenance.windows", [window(host_ids=[row.id])])
    await check(db_session, row, T0, success=True)
    await check(db_session, row, T0 + 301)
    assert len(await notes(db_session)) == 1
    assert channel.send.await_count == 0
    if recovers_in_window:
        await check(db_session, row, T0 + 302, success=True)
        assert len(await notes(db_session)) == 2
    await settings.set_global(db_session, "maintenance.windows", [])
    await check(db_session, row, T0 + 303)
    assert channel.send.await_count == (0 if recovers_in_window else 1)
    if not recovers_in_window:
        await check(db_session, row, T0 + 304, success=True)
        assert channel.send.await_count == 2
    deliveries = list((await db_session.execute(select(NotificationDelivery))).scalars())
    assert [d.status for d in deliveries].count("suppressed") == (2 if recovers_in_window else 1)


@pytest.mark.asyncio
async def test_recovery_in_window_is_delivered_after_restart(db_session, channel, window_clock):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    await check(db_session, row, T0 + 301)
    await settings.set_global(db_session, "maintenance.windows", [window(host_ids=[row.id])])
    await check(db_session, row, T0 + 302, success=True)
    assert channel.send.await_count == 1
    await settings.set_global(db_session, "maintenance.windows", [])
    await db_session.commit()
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with factory() as restarted:
        await check_round(restarted, {row.id}, {}, T0 + 303)
        assert channel.send.await_count == 1
        await check_round(restarted, {row.id}, {row.id: T0 + 304}, T0 + 304)
    assert channel.send.await_count == 2
    assert channel.send.call_args.args[0].severity.value == "info"


@pytest.mark.asyncio
async def test_repeated_outages_in_window_keep_the_pending_recovery(db_session, channel, window_clock):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    await check(db_session, row, T0 + 301)
    await settings.set_global(db_session, "maintenance.windows", [window(host_ids=[row.id])])
    await check(db_session, row, T0 + 302, success=True)
    await check(db_session, row, T0 + 603)
    await check(db_session, row, T0 + 604, success=True)
    assert channel.send.await_count == 1
    await settings.set_global(db_session, "maintenance.windows", [])
    await check(db_session, row, T0 + 605)
    await check(db_session, row, T0 + 606, success=True)
    assert channel.send.await_count == 2
    assert channel.send.call_args.args[0].severity.value == "info"


@pytest.mark.asyncio
async def test_recovery_waits_for_a_measurement_after_maintenance(db_session, channel, window_clock):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    await check(db_session, row, T0 + 301)
    await settings.set_global(db_session, "maintenance.windows", [window(host_ids=[row.id])])
    await check(db_session, row, T0 + 302, success=True)
    await check(db_session, row, T0 + 303)
    await settings.set_global(db_session, "maintenance.windows", [])
    await check(db_session, row, T0 + 304)
    assert [call.args[0].severity.value for call in channel.send.await_args_list] == ["warning"]
    assert len(await notes(db_session)) == 2
    await check(db_session, row, T0 + 305, success=True)
    await check(db_session, row, T0 + 306, success=True)
    assert [call.args[0].severity.value for call in channel.send.await_args_list] == ["warning", "info"]


@pytest.mark.asyncio
async def test_measurement_taken_in_maintenance_does_not_release_pending_recovery(
    db_session, channel, window_clock, monkeypatch,
):
    from nodvard_deck.core import maintenance

    clock = int(window_clock.timestamp())
    row = await host(db_session)
    await check(db_session, row, clock - 302, success=True)
    await check(db_session, row, clock - 1)
    await settings.set_global(db_session, "maintenance.windows", [window(host_ids=[row.id], duration=6)])
    await check(db_session, row, clock, success=True)
    monkeypatch.setattr(maintenance, "utcnow", lambda: window_clock + timedelta(minutes=2))
    await check_round(db_session, {row.id}, {row.id: clock + 1}, clock + 120)
    assert channel.send.await_count == 1
    await check(db_session, row, clock + 121, success=True)
    assert [call.args[0].severity.value for call in channel.send.await_args_list] == ["warning", "info"]


@pytest.mark.asyncio
async def test_recovery_waits_when_the_next_outage_outlasts_maintenance(db_session, channel, window_clock):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    await check(db_session, row, T0 + 301)
    await settings.set_global(db_session, "maintenance.windows", [window(host_ids=[row.id])])
    await check(db_session, row, T0 + 302, success=True)
    await check(db_session, row, T0 + 603)
    await settings.set_global(db_session, "maintenance.windows", [])
    await check(db_session, row, T0 + 604)
    assert [call.args[0].severity.value for call in channel.send.await_args_list] == ["warning", "warning"]
    await check(db_session, row, T0 + 605, success=True)
    assert [call.args[0].severity.value for call in channel.send.await_args_list] == ["warning", "warning", "info"]


@pytest.mark.asyncio
async def test_maintenance_decision_is_used_for_warning_state_and_delivery(db_session, channel, monkeypatch):
    from nodvard_deck.core import maintenance

    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    in_window = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(maintenance, "is_in_window", in_window)

    await check(db_session, row, T0 + 301)

    assert in_window.await_count == 2
    channel.send.assert_not_awaited()
    state = await settings.get_global(db_session, metrics_alerts.KEY_STATE)
    assert state[row.id]["muted"] is True
    assert [delivery.status for delivery in (await db_session.execute(select(NotificationDelivery))).scalars()] == ["suppressed"]


@pytest.mark.asyncio
async def test_success_in_a_slow_round_never_alarms(db_session, channel):
    row = await host(db_session)
    await check_round(db_session, {row.id}, {row.id: T0}, T0 + 301)
    assert await notes(db_session) == []
    await check(db_session, row, T0 + 302)
    assert [note.severity for note in await notes(db_session)] == ["warning"]


@pytest.mark.asyncio
async def test_switch_stops_new_alarms_but_preserves_recovery(db_session, channel):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    await settings.set_global(db_session, metrics_alerts.KEY_ENABLED, False)
    await check(db_session, row, T0 + 301)
    assert await notes(db_session) == []
    await settings.set_global(db_session, metrics_alerts.KEY_ENABLED, True)
    await check(db_session, row, T0 + 602)
    await settings.set_global(db_session, metrics_alerts.KEY_ENABLED, False)
    await check(db_session, row, T0 + 603, success=True)
    assert [n.severity for n in await notes(db_session)] == ["warning", "info"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"enabled": False}, {"status": "maintenance"}, {"host_metadata": {"power_state": "stopped"}},
    {"host_metadata": {"power_state": "paused"}}, {"host_metadata": {"gone_since": "2026-12-01"}},
])
async def test_inactive_hosts_do_not_alarm(db_session, channel, fields):
    row = await host(db_session, **fields)
    await check(db_session, row, T0)
    await check(db_session, row, T0 + 301)
    assert await notes(db_session) == []


@pytest.mark.asyncio
async def test_hosts_without_metrics_provider_do_not_alarm(db_session, channel):
    row = await host(db_session)
    await check_round(db_session, set(), {}, T0)
    await check_round(db_session, set(), {}, T0 + 301)
    assert await notes(db_session) == []
    assert row.id not in await settings.get_global(db_session, metrics_alerts.KEY_STATE)


@pytest.mark.asyncio
async def test_demo_hosts_do_not_alarm(db_session, channel, monkeypatch):
    row = await host(db_session)
    monkeypatch.setattr(metrics_alerts.demo_seed, "still_demo_host_ids", AsyncMock(return_value={row.id}))
    await check(db_session, row, T0)
    await check(db_session, row, T0 + 301)
    assert await notes(db_session) == []


@pytest.mark.asyncio
async def test_each_host_has_its_own_timer_and_removed_hosts_are_cleaned_up(db_session, channel):
    first = await host(db_session)
    second = await host(db_session, name="server2")
    await check_round(db_session, {first.id, second.id}, {first.id: T0, second.id: T0}, T0)
    await check_round(db_session, {first.id, second.id}, {second.id: T0 + 301}, T0 + 301)
    assert [n.payload["host_id"] for n in await notes(db_session)] == [first.id]
    first_id = first.id
    await db_session.delete(first)
    await db_session.commit()
    await check(db_session, second, T0 + 302, success=True)
    assert first_id not in await settings.get_global(db_session, metrics_alerts.KEY_STATE)


@pytest.mark.asyncio
async def test_push_preferences_apply_to_measurement_alerts(db_session, channel):
    row = await host(db_session)
    await settings.set_global(db_session, notification_types.SETTING_KEY, {"host.metrics_missing": {"enabled": False}})
    await check(db_session, row, T0)
    await check(db_session, row, T0 + 301)
    assert len(await notes(db_session)) == 1
    assert channel.send.await_count == 0
    assert {"host.metrics_missing", "host.metrics_recovered"} <= notification_types.TYPES.keys()


@pytest.mark.parametrize("broken_state", [["ungültig"], {"since": "unbekannt"}])
async def test_bad_saved_alarm_state_does_not_stop_healthy_hosts(db_session, channel, broken_state):
    row = await host(db_session)
    monitored = {row.id}
    end = T0 + 302
    if isinstance(broken_state, dict):
        broken = await host(db_session, name="defekt")
        monitored.add(broken.id)
        broken_state = {broken.id: broken_state, row.id: {"since": T0}}
        end = T0 + 301
    await settings.set_global(db_session, metrics_alerts.KEY_STATE, broken_state)
    await check_round(db_session, monitored, {}, T0 + 1)
    await check(db_session, row, end)

    alarm, = await notes(db_session)
    assert alarm.payload["host_id"] == row.id
    assert channel.send.await_count == 1


@pytest.mark.parametrize("broken_job", ["defekt", {"id": "defekt", "message": {"title": "unvollständig"}}])
async def test_bad_saved_job_does_not_block_the_next_push(db_session, channel, broken_job):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    assert await metrics_alerts.check(db_session, {row.id}, {}, T0 + 301)
    pending = await settings.get_global(db_session, metrics_alerts.KEY_DELIVERIES)
    await settings.set_global(db_session, metrics_alerts.KEY_DELIVERIES, [broken_job, *pending])
    await db_session.commit()

    lock = asyncio.Lock()
    while await metrics_alerts.deliver_next(db_session, lock):
        pass
    assert channel.send.await_count == 1
    assert await settings.get_global(db_session, metrics_alerts.KEY_DELIVERIES) == []


async def test_bad_saved_window_does_not_block_an_alarm(db_session, channel):
    row = await host(db_session)
    await settings.set_global(db_session, "maintenance.windows", [window(duration=10**14)])
    await check(db_session, row, T0, success=True)
    await check(db_session, row, T0 + 301)
    assert channel.send.await_count == 1


async def test_maintenance_start_between_channels_mutes_second_push(db_session, channel, window_clock):
    row = await host(db_session)
    second = AsyncMock()
    second.channel_id = "second-push"
    second.uses_push_preferences = True
    get_extension_runtime().capabilities.provide("second", NotificationChannel, second)

    async def start_maintenance(message):
        await settings.set_global(db_session, "maintenance.windows", [window()])
        await db_session.commit()

    channel.send.side_effect = start_maintenance
    await check(db_session, row, T0, success=True)
    await check(db_session, row, T0 + 301)

    channel.send.assert_awaited_once()
    second.send.assert_not_awaited()
    logs = (await db_session.scalars(select(NotificationDelivery))).all()
    assert {log.channel_id: log.status for log in logs} == {"test-push": "sent", "second-push": "suppressed"}


@pytest.mark.parametrize("rule", [{"enabled": False}, {"priority": "low"}])
async def test_pending_push_uses_current_preferences_after_restart(db_session, channel, rule):
    row = await host(db_session)
    await check(db_session, row, T0, success=True)
    assert await metrics_alerts.check(db_session, {row.id}, {}, T0 + 301)
    await settings.set_global(db_session, notification_types.SETTING_KEY, {"host.metrics_missing": rule})
    await db_session.commit()

    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with factory() as restarted:
        assert await metrics_alerts.deliver_next(restarted, asyncio.Lock())

    if rule.get("enabled") is False:
        channel.send.assert_not_awaited()
    else:
        channel.send.assert_awaited_once()
        assert channel.send.await_args.args[0].payload["_push_priority"] == "low"


@pytest.mark.asyncio
async def test_settings_defaults_validation_and_audit(client, db_session):
    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    response = await client.get("/api/v1/settings", headers=headers)
    stored = {r["key"]: r["value"] for r in response.json()}
    assert stored[metrics_alerts.KEY_ENABLED] is True
    assert stored[metrics_alerts.KEY_MINUTES] == 5
    for value in (0, 61, True, 1.5, "5"):
        response = await client.put(f"/api/v1/settings/{metrics_alerts.KEY_MINUTES}", headers=headers, json={"value": value})
        assert response.status_code == 422
    for key, value in ((metrics_alerts.KEY_MINUTES, 1), (metrics_alerts.KEY_ENABLED, False)):
        response = await client.put(f"/api/v1/settings/{key}", headers=headers, json={"value": value})
        assert response.status_code == 200, response.text
        assert response.json()["value"] == value
    entries = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "system.settings.changed"))).scalars().all()
    assert {entry.detail["key"] for entry in entries} >= {metrics_alerts.KEY_ENABLED, metrics_alerts.KEY_MINUTES}
