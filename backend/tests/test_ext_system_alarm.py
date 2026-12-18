"""Alarm-Regeln für Linux-Messwerte."""

import asyncio
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import test_ext_system_warnung as warn_tests
from nodvard_sdk import NotificationChannel, Severity
from test_ext_system_warnung import FakeCtx, _host, _role_headers

system = warn_tests.system
clock = warn_tests.clock
limit_api = warn_tests.limit_api


def output(cpu=95, load=1.2, ram=95, swap=90):
    return (
        f"@@stat0\ncpu 0 0 0 0 0\n@@stat1\ncpu {cpu} 0 0 {100 - cpu} 0\ncpu0 0 0 0 0 0\n"
        f"@@load\n{load} 0 0 1/100 1\n@@mem\nMemTotal: 1000 kB\nMemAvailable: {1000 - ram * 10} kB\n"
        f"SwapTotal: 1000 kB\nSwapFree: {1000 - swap * 10} kB\n@@end\n"
    )


def test_alarm_measurements_and_script(system):
    assert system.live.alarm_values(output()) == {"cpu": 95, "load": 120, "ram": 95, "swap": 90}
    four = output(load=4) + "@@stat1\ncpu1 0 0 0 0 0\ncpu2 0 0 0 0 0\ncpu3 0 0 0 0 0\n"
    assert system.live.alarm_values(four)["load"] == 100
    assert system.live.alarm_values(output() + "@@virt\nlxc\n") == {"ram": 95, "swap": 90}
    assert system.live.alarm_values(output().replace("SwapTotal: 1000", "SwapTotal: 0")) == {
        "cpu": 95, "load": 120, "ram": 95, "swap": 0,
    }
    assert system.live.alarm_values("@@mem\nMemTotal: 1000 kB\nSwapTotal: 1000 kB\n") == {}
    assert "sleep 1" in system.warnung.WARN_SCRIPT and "/proc/stat" in system.warnung.WARN_SCRIPT and "/proc/loadavg" in system.warnung.WARN_SCRIPT


@pytest.mark.parametrize("load", ["nan", "inf", "-1", "kaputt"])
def test_invalid_load_is_not_an_alarm(system, load):
    assert "load" not in system.live.alarm_values(output().replace("1.2 0 0", f"{load} 0 0"))


@pytest.mark.parametrize("name", ["cpufoo", "cpu²", "cpu12345678901"])
def test_alarm_load_ignores_invalid_cpu_names(system, name):
    text = output().replace("@@stat1\n", "cpu0 0 0 0 0 0\n@@stat1\n")
    text += f"@@stat1\n{name} 0 0 0 0 0\n"
    assert system.live.alarm_values(text) == {"cpu": 95, "load": 120, "ram": 95, "swap": 90}
    assert system.live.parse_live(text)["cpu"]["cores"] == 1


@pytest.mark.parametrize("counter", ["²", "９", "kaputt", "9" * 21])
def test_alarm_ignores_invalid_cpu_counters(system, counter):
    text = output().replace("cpu 95 0 0 5 0", f"cpu {counter} 0 0 5 0")
    assert system.live.alarm_values(text) == {"load": 120, "ram": 95, "swap": 90}
    assert system.live.parse_live(text)["cpu"]["total"] is None


@pytest.mark.parametrize("metric", ["cpu", "load", "ram", "swap"])
async def test_duration_recovery_and_restart(system, tmp_path, clock, metric):
    rules = {key: {**rule, "enabled": key == metric} for key, rule in system.alarm.template().items()}
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()}, {"warn_metric_rules": rules})
    await system.warnung.run_warnungen(ctx)
    assert ctx.sent == []
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    if metric == "swap":
        assert ctx.sent == []
        clock["now"] += 600
        await system.warnung.run_warnungen(ctx)
    assert len(ctx.sent) == 1
    assert ctx.sent[0].severity == Severity.WARNING
    assert ctx.sent[0].payload["notification_type"] == f"system.{metric}"
    assert ctx.sent[0].payload["host_id"] == "h"
    assert ctx.runs[0] == ("h", system.warnung.WARN_SCRIPT)
    restarted = FakeCtx(tmp_path, ctx._hosts, ctx.outputs, ctx._settings)
    clock["now"] += 600
    await system.warnung.run_warnungen(restarted)
    assert restarted.sent == []
    restarted.outputs["h"] = output(cpu=85, load=.9, ram=87, swap=70)
    clock["now"] += 600
    await system.warnung.run_warnungen(restarted)
    assert restarted.sent == []
    restarted.outputs["h"] = output(cpu=80, load=.8, ram=85, swap=60)
    clock["now"] += 600
    await system.warnung.run_warnungen(restarted)
    assert len(restarted.sent) == 1
    assert restarted.sent[0].severity == Severity.INFO
    assert restarted.sent[0].correlation_id == ctx.sent[0].correlation_id
    assert restarted.sent[0].title.startswith("Entwarnung:")


@pytest.mark.parametrize("interruption", [output(cpu=20), "@@end\n", TimeoutError(), "pause", "limit"])
async def test_spikes_missing_values_and_changes_restart_duration(system, tmp_path, clock, interruption):
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()}, {"warn_metric_rules": rules})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    if interruption == "pause":
        clock["now"] += 600
    elif interruption == "limit":
        rules["cpu"]["threshold"] = 92
    else:
        ctx.outputs["h"] = interruption
        await system.warnung.run_warnungen(ctx)
        clock["now"] += 600
    ctx.outputs["h"] = output()
    await system.warnung.run_warnungen(ctx)
    assert ctx.sent == []
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert len(ctx.sent) == 1


@pytest.mark.parametrize("metadata", [{"power_state": "stopped"}, {"power_state": "paused"}, {"gone_since": "2026-12-01"}])
@pytest.mark.parametrize("disable", [False, True])
async def test_inactive_guest_preserves_or_disables_metric_alarm(system, tmp_path, clock, metadata, disable):
    guest = _host("gast", "Datenbank")
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    ctx = FakeCtx(tmp_path, [guest], {"gast": output()}, {"warn_metric_rules": rules})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1
    alarm = ctx.sent[0]

    guest.metadata = metadata
    ctx.outputs["gast"] = output(cpu=0)
    ctx.runs.clear()
    rules["cpu"]["enabled"] = not disable
    clock["now"] += 600
    assert await system.warnung.run_warnungen(ctx) == {"checked": 0, "unreachable": 0, "notified": int(disable)}
    assert ctx.runs == []
    state = json.loads((tmp_path / system.warnung.STATE_FILE).read_text(encoding="utf-8"))
    assert state["gast|metric|cpu"]["alerting"] is not disable

    if not disable:
        guest.metadata = {"power_state": "running"}
        clock["now"] += 600
        assert (await system.warnung.run_warnungen(ctx))["notified"] == 1
    assert len(ctx.sent) == 2
    assert ctx.sent[-1].severity is Severity.INFO
    assert ctx.sent[-1].correlation_id == alarm.correlation_id
    assert ("abgeschaltet" in ctx.sent[-1].body) is disable


def test_warn_parser_keeps_metrics_and_important_disks(system):
    text = output() + "@@disks\n/dev/sda1 ext4 1000 950 50 95% /\n/dev/sda2 vfat 1000 950 50 95% /boot/efi\n"
    parsed = system.warnung.parse_warn_output(text)
    assert parsed["metrics"] == {"cpu": 95, "load": 120, "ram": 95, "swap": 90}
    assert [disk["mount"] for disk in parsed["disks"]] == ["/"]


async def test_pending_duration_survives_restart(system, tmp_path, clock):
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()})
    await system.warnung.run_warnungen(ctx)
    restarted = FakeCtx(tmp_path, ctx._hosts, ctx.outputs)
    clock["now"] += 600
    await system.warnung.run_warnungen(restarted)
    assert {n.payload["notification_type"] for n in restarted.sent} == {"system.cpu", "system.load", "system.ram"}


async def test_maintenance_and_late_recovery_survive_restart(system, tmp_path, clock):
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output(swap=0)})
    ctx.suppressed = True
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert len(ctx.sent) == 3
    restarted = FakeCtx(tmp_path, ctx._hosts, ctx.outputs)
    clock["now"] += 600
    await system.warnung.run_warnungen(restarted)
    assert len(restarted.sent) == 3
    assert all("Wartungsfenster" in n.body for n in restarted.sent)
    restarted.suppressed = True
    restarted.outputs["h"] = output(cpu=0, load=0, ram=0, swap=0)
    clock["now"] += 600
    await system.warnung.run_warnungen(restarted)
    assert len(restarted.sent) == 6
    again = FakeCtx(tmp_path, ctx._hosts, restarted.outputs)
    clock["now"] += 600
    await system.warnung.run_warnungen(again)
    assert len(again.sent) == 3 and all(n.title.startswith("Entwarnung:") for n in again.sent)
    await system.warnung.run_warnungen(again)
    assert len(again.sent) == 3


async def test_host_rules_and_levels(system, tmp_path, clock):
    rules = system.alarm.template()
    rules["cpu"].update(threshold=50, duration_min=5, recovery=40, severity="critical")
    rules["load"]["severity"] = "info"
    settings = {"warn_metric_by_host": {"a": rules, "b": {k: {**v, "enabled": False} for k, v in rules.items()}}}
    ctx = FakeCtx(tmp_path, [_host("a", "A"), _host("b", "B"), _host("c", "C")],
                  {key: output(cpu=60, swap=0) for key in "abc"}, settings)
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert [(n.payload["host_id"], n.payload["notification_type"], n.severity) for n in ctx.sent] == [
        ("a", "system.cpu", Severity.CRITICAL), ("a", "system.load", Severity.INFO),
        ("a", "system.ram", Severity.WARNING), ("c", "system.load", Severity.WARNING), ("c", "system.ram", Severity.WARNING),
    ]


async def test_pending_recovery_is_delivered_before_a_new_alarm(system, tmp_path, clock):
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()}, {"warn_metric_rules": rules})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    ctx.suppressed = True
    ctx.outputs["h"] = output(cpu=80)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    ctx.outputs["h"] = output()
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert len(ctx.sent) == 2
    ctx.suppressed = False
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert len(ctx.sent) == 3 and ctx.sent[-1].title.startswith("Entwarnung:")
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert len(ctx.sent) == 4 and ctx.sent[-1].severity == Severity.WARNING


async def test_disabling_rules_closes_alarms_even_when_all_checks_are_off(system, tmp_path, clock):
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output(swap=0)})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    ctx._settings = {"warn_disk_enabled": False, "warn_temp_enabled": False, "warn_metrics_enabled": False}
    assert system._WarnJobSpec(ctx, ctx._settings).enabled is True
    ctx.suppressed = True
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 3
    ctx.suppressed = False
    ctx.sent.clear()
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 3
    assert all("abgeschaltet" in n.body for n in ctx.sent)
    assert system._WarnJobSpec(ctx, ctx._settings).enabled is False
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 0


async def test_send_failure_is_retried(system, tmp_path, clock):
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output(swap=0)})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    ctx.send_error = RuntimeError("Kanal nicht erreichbar")
    await system.warnung.run_warnungen(ctx)
    assert ctx.sent == []
    ctx.send_error = None
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert len(ctx.sent) == 3


@pytest.mark.parametrize("outcome", ["failed", "skipped", "no-channel"])
async def test_recovery_after_push_failure(system, db_session, limit_api, tmp_path, clock, outcome):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import NotificationDelivery
    from nodvard_sdk.errors import NotificationSkipped
    from sqlalchemy import select

    runtime = get_extension_runtime()
    channel = SimpleNamespace(channel_id="test-push", send=AsyncMock())
    runtime.capabilities.provide("test-push", NotificationChannel, channel)
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "Server")], {host_id: output()}, {"warn_metric_rules": rules})
    ctx.notify = runtime.loaded["system"].ctx.notify
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1

    if outcome == "no-channel":
        runtime.capabilities.clear_extension("test-push")
    else:
        channel.send.side_effect = RuntimeError("Kanal nicht erreichbar") if outcome == "failed" else NotificationSkipped("Mindeststufe")
    ctx.outputs[host_id] = output(cpu=80)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    statuses = (await db_session.execute(select(NotificationDelivery.status))).scalars().all()
    assert sorted(statuses) == sorted(["sent"] if outcome == "no-channel" else ["sent", outcome])
    channel.send.reset_mock(side_effect=True)
    if outcome == "no-channel":
        runtime.capabilities.provide("test-push", NotificationChannel, channel)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert channel.send.await_count == (1 if outcome == "failed" else 0)
    if outcome == "failed":
        assert channel.send.await_args.args[0].title.startswith("Entwarnung:")
        await system.warnung.run_warnungen(ctx)
        assert channel.send.await_count == 1


@pytest.mark.parametrize("kind", ["alarm", "recovery"])
async def test_push_retry_reuses_history_entry(system, db_session, limit_api, tmp_path, clock, kind):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from sqlalchemy import select

    runtime = get_extension_runtime()
    channel = SimpleNamespace(channel_id="test-push", send=AsyncMock())
    runtime.capabilities.provide("test-push", NotificationChannel, channel)
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "Server")], {host_id: output()}, {"warn_metric_rules": rules})
    ctx.notify = runtime.loaded["system"].ctx.notify

    async def check():
        clock["now"] += 600
        return (await system.warnung.run_warnungen(ctx))["notified"]

    assert await check() == 0
    if kind == "recovery":
        assert await check() == 1
        ctx.outputs[host_id] = output(cpu=80)

    history = select(Notification.id).where(
        Notification.correlation_id == f"system-alarm:{host_id}:cpu",
        Notification.severity == ("info" if kind == "recovery" else "warning"),
    )
    channel.send.side_effect = RuntimeError("Kanal nicht erreichbar")
    assert await check() == 0
    original_id = (await db_session.execute(history)).scalar_one()
    assert await check() == 0
    channel.send.side_effect = None
    assert await check() == 1
    assert await check() == 0
    assert (await db_session.execute(history)).scalars().all() == [original_id]
    statuses = await db_session.scalars(
        select(NotificationDelivery.status).where(NotificationDelivery.notification_id == original_id)
    )
    assert sorted(statuses.all()) == ["failed", "failed", "sent"]


async def test_failed_first_push_still_gets_a_recovery(system, db_session, limit_api, tmp_path, clock):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification
    from sqlalchemy import select

    runtime = get_extension_runtime()
    channel = SimpleNamespace(channel_id="test-push", send=AsyncMock(side_effect=RuntimeError("Kanal nicht erreichbar")))
    runtime.capabilities.provide("test-push", NotificationChannel, channel)
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "Server")], {host_id: output()}, {"warn_metric_rules": rules})
    ctx.notify = runtime.loaded["system"].ctx.notify

    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 0
    ctx.outputs[host_id] = output(cpu=80)
    channel.send.reset_mock(side_effect=True)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)

    history = await db_session.scalars(select(Notification.severity).where(
        Notification.correlation_id == f"system-alarm:{host_id}:cpu",
    ))
    assert sorted(history.all()) == ["info", "warning"]
    channel.send.assert_awaited_once()
    assert channel.send.await_args.args[0].severity == Severity.INFO


async def test_second_alarm_gets_its_own_recovery(system, db_session, limit_api, tmp_path, clock):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification
    from sqlalchemy import select

    runtime = get_extension_runtime()
    channel = SimpleNamespace(channel_id="test-push", send=AsyncMock(side_effect=RuntimeError("Kanal nicht erreichbar")))
    runtime.capabilities.provide("test-push", NotificationChannel, channel)
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "Server")], {host_id: output()}, {"warn_metric_rules": rules})
    ctx.notify = runtime.loaded["system"].ctx.notify

    for cpu in (95, 95, 80, 95, 95):
        ctx.outputs[host_id] = output(cpu=cpu)
        clock["now"] += 600
        assert (await system.warnung.run_warnungen(ctx))["notified"] == 0
    assert [call.args[0].severity for call in channel.send.await_args_list] == [
        Severity.WARNING, Severity.INFO, Severity.WARNING,
    ]

    channel.send.side_effect = None
    ctx.outputs[host_id] = output(cpu=70)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1
    assert "70,0 %" in channel.send.await_args.args[0].body
    bodies = await db_session.scalars(select(Notification.body).where(
        Notification.correlation_id == f"system-alarm:{host_id}:cpu", Notification.severity == "info",
    ))
    assert {body.split(" %")[0] for body in bodies} == {"CPU liegt bei 80,0", "CPU liegt bei 70,0"}


@pytest.mark.parametrize("stays_cool", [False, True])
async def test_cpu_after_a_failed_warning_and_recovery(system, tmp_path, clock, stays_cool):
    from nodvard_sdk.errors import NotificationNotDelivered

    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()}, {"warn_metric_rules": rules})
    send = AsyncMock(side_effect=[
        NotificationNotDelivered([], notification_id="old-warning"),
        NotificationNotDelivered([], notification_id="old-recovery"),
    ])
    ctx.notify.send = send

    async def check(cpu):
        ctx.outputs["h"] = output(cpu=cpu)
        clock["now"] += 600
        return (await system.warnung.run_warnungen(ctx))["notified"]

    assert await check(95) == 0
    assert await check(95) == 0
    assert await check(80) == 0
    assert [call.args[0].severity for call in send.await_args_list] == [Severity.WARNING, Severity.INFO]

    send.reset_mock(side_effect=True)
    if stays_cool:
        assert await check(80) == 1
        send.assert_awaited_once()
        assert send.await_args.kwargs["retry_notification_id"] == "old-recovery"
        return
    assert await check(95) == 0
    send.assert_not_awaited()
    assert await check(95) == 1
    send.assert_awaited_once()
    assert send.await_args.args[0].severity == Severity.WARNING
    assert "retry_notification_id" not in send.await_args.kwargs


async def test_failed_disabled_rule_recovery_is_attempted_once_per_run(system, tmp_path, clock):
    from nodvard_sdk.errors import NotificationNotDelivered

    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()}, {"warn_metric_rules": rules})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1

    rules["cpu"]["enabled"] = False
    send = AsyncMock(side_effect=NotificationNotDelivered([], notification_id="recovery"))
    ctx.notify.send = send
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 0
    send.assert_awaited_once()
    assert "abgeschaltet" in send.await_args.args[0].body


async def test_changed_rule_does_not_retry_the_old_alarm(system, db_session, limit_api, tmp_path, clock):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification
    from sqlalchemy import select

    runtime = get_extension_runtime()
    channel = SimpleNamespace(channel_id="test-push", send=AsyncMock(side_effect=RuntimeError("Kanal nicht erreichbar")))
    runtime.capabilities.provide("test-push", NotificationChannel, channel)
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "Server")], {host_id: output()}, {"warn_metric_rules": rules})
    ctx.notify = runtime.loaded["system"].ctx.notify

    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 0
    rules["cpu"].update(threshold=70, recovery=60)
    ctx.outputs[host_id] = output(cpu=75)
    channel.send.reset_mock(side_effect=True)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    channel.send.assert_not_awaited()
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    channel.send.assert_awaited_once()
    assert "70 %" in channel.send.await_args.args[0].body
    history = await db_session.scalars(select(Notification.body).where(
        Notification.correlation_id == f"system-alarm:{host_id}:cpu",
    ))
    assert len(history.all()) == 2


async def test_pending_alarm_from_saved_state_restarts_changed_duration(system, tmp_path, clock):
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    rules["cpu"]["duration_min"] = 20
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()}, {"warn_metric_rules": rules})
    path = tmp_path / system.warnung.STATE_FILE
    path.write_text(json.dumps({"h|metric|cpu": {
        "since": clock["now"] - 1200, "sample_at": clock["now"] - 600, "value": 95,
        "config": [90, 10], "retries": {"warn": {"id": "old-warning", "severity": "warning"}},
    }}), encoding="utf-8")
    send = AsyncMock(wraps=ctx.notify.send)
    ctx.notify.send = send

    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    send.assert_not_awaited()
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    send.assert_awaited_once()
    assert "retry_notification_id" not in send.await_args.kwargs
    assert "20 Minuten" in send.await_args.args[0].body


async def test_overlapping_warning_runs_send_one_alarm(system, tmp_path, clock, monkeypatch):
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()}, {"warn_metric_rules": rules})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    reading, release, started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_read = system.warnung._read_host

    async def read(*args):
        reading.set()
        await release.wait()
        return await original_read(*args)

    async def second_run():
        started.set()
        return await system.warnung.run_warnungen(ctx)

    monkeypatch.setattr(system.warnung, "_read_host", read)
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(system.warnung.run_warnungen(ctx))
        try:
            await asyncio.wait_for(reading.wait(), timeout=5)
            second = tasks.create_task(second_run())
            await asyncio.wait_for(started.wait(), timeout=5)
        finally:
            release.set()

    assert sorted(result["notified"] for result in (first.result(), second.result())) == [0, 1]
    assert len(ctx.sent) == 1


async def test_push_retry_delivers_changed_severity(system, db_session, limit_api, tmp_path, clock):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from nodvard_sdk.errors import NotificationSkipped
    from sqlalchemy import select

    runtime = get_extension_runtime()
    channel = SimpleNamespace(channel_id="test-push", send=AsyncMock(side_effect=RuntimeError("Nicht eingerichtet")))
    runtime.capabilities.provide("test-push", NotificationChannel, channel)
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "Server")], {host_id: output()}, {"warn_metric_rules": rules})
    ctx.notify = runtime.loaded["system"].ctx.notify

    async def critical_only(notification):
        if notification.severity != Severity.CRITICAL:
            raise NotificationSkipped("Mindeststufe")

    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 0
    rules["cpu"]["severity"] = "critical"
    channel.send.side_effect = critical_only
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1
    assert channel.send.await_args.args[0].severity == Severity.CRITICAL

    deliveries = await db_session.execute(
        select(Notification.severity, NotificationDelivery.status)
        .join(NotificationDelivery, NotificationDelivery.notification_id == Notification.id)
        .where(Notification.correlation_id == f"system-alarm:{host_id}:cpu")
    )
    assert sorted(deliveries.all()) == [("critical", "sent"), ("warning", "failed")]


async def test_push_retry_keeps_history_when_readings_alternate(system, db_session, limit_api, tmp_path, clock):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from sqlalchemy import select

    runtime = get_extension_runtime()
    channel = SimpleNamespace(channel_id="test-push", send=AsyncMock())
    runtime.capabilities.provide("test-push", NotificationChannel, channel)
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "Server")], {host_id: output()}, {"warn_metric_rules": rules})
    ctx.notify = runtime.loaded["system"].ctx.notify

    async def check(cpu, seconds=600):
        ctx.outputs[host_id] = output(cpu=cpu)
        clock["now"] += seconds
        return (await system.warnung.run_warnungen(ctx))["notified"]

    assert await check(95) == 0
    assert await check(95) == 1
    channel.send.side_effect = RuntimeError("Kanal nicht erreichbar")
    assert await check(95, system.warnung.REMIND_S) == 0
    for cpu in (80, 95, 80):
        assert await check(cpu) == 0
    channel.send.side_effect = None
    assert await check(95) == 1
    assert await check(80) == 1

    history = select(Notification.id, Notification.title, Notification.body).where(
        Notification.correlation_id == f"system-alarm:{host_id}:cpu"
    )
    rows = (await db_session.execute(history)).all()
    assert len(rows) == 3
    reminder_id = next(row.id for row in rows if "Erinnerung" in row.body)
    recovery_id = next(row.id for row in rows if row.title.startswith("Entwarnung:"))
    for notification_id in (reminder_id, recovery_id):
        statuses = await db_session.scalars(
            select(NotificationDelivery.status).where(NotificationDelivery.notification_id == notification_id)
        )
        assert sorted(statuses.all()) == ["failed", "failed", "sent"]

    assert await check(95) == 0
    assert await check(95) == 1
    assert await check(80) == 1
    assert len((await db_session.execute(history)).all()) == 5


@pytest.mark.parametrize("metric", ["load", "ram", "swap"])
@pytest.mark.parametrize("threshold,recovery", [(57, 50), (60, 55)])
async def test_thresholds_include_exact_percent(system, tmp_path, clock, metric, threshold, recovery):
    rules = {key: {**rule, "enabled": key == metric} for key, rule in system.alarm.template().items()}
    rules[metric].update(threshold=threshold, recovery=recovery, duration_min=10)
    def measurement(percent):
        return output(**{metric: percent / 100 if metric == "load" else percent})

    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": measurement(threshold)}, {"warn_metric_rules": rules})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1
    ctx.outputs["h"] = measurement(recovery)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1
    assert ctx.sent[-1].title.startswith("Entwarnung:")


async def test_disabling_swap_recovers_but_missing_measurement_does_not(system, tmp_path, clock):
    rules = {key: {**rule, "enabled": key == "swap", "duration_min": 10} for key, rule in system.alarm.template().items()}
    ctx = FakeCtx(tmp_path, [_host("h", "Server")], {"h": output()}, {"warn_metric_rules": rules})
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1
    ctx.outputs["h"] = "@@mem\nMemTotal: 1000 kB\n@@end\n"
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 0
    ctx.outputs["h"] = "@@mem\nSwapTotal: 0 kB\nSwapFree: 0 kB\n@@end\n"
    clock["now"] += 600
    assert (await system.warnung.run_warnungen(ctx))["notified"] == 1
    assert ctx.sent[-1].title.startswith("Entwarnung: Swap")


@pytest.mark.parametrize("disable_during_read", [True, False])
async def test_registered_warning_job_runs_until_recovery(client, db_session, limit_api, clock, monkeypatch, disable_during_read):
    from exec_gate_helpers import ReadingExec
    from nodvard_deck.core.scheduler import get_scheduler_service
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Job
    from sqlalchemy import select

    runtime = get_extension_runtime()
    scheduler = get_scheduler_service()._scheduler
    scheduler.start(paused=True)
    ctx = runtime.loaded["system"].ctx
    monkeypatch.setattr(ctx.hosts, "list", AsyncMock(return_value=[_host(limit_api.host.id, "Server")]))
    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(ctx.notify, "send", notify)
    reading = asyncio.Event()
    release = asyncio.Event()
    release.set()

    async def read(*args, **kwargs):
        reading.set()
        await release.wait()
        return SimpleNamespace(stdout=output(cpu=95, load=0, ram=0, swap=0))

    monkeypatch.setattr(ctx, "exec", ReadingExec(ext_id="system", run=read))

    async def enabled():
        row = (await db_session.execute(
            select(Job).where(Job.ext_id == "system", Job.ext_job_key == "warnung")
        )).scalar_one()
        assert (scheduler.get_job(row.id) is not None) is row.enabled
        return row.enabled

    async def disable():
        response = await client.put("/api/v1/extensions/system/settings", headers=limit_api.headers, json={"values": {
            "warn_disk_enabled": False, "warn_temp_enabled": False, "warn_metrics_enabled": False,
        }})
        assert response.status_code == 200, response.text

    await runtime.scheduler.get("system", "warnung")()
    clock["now"] += 600
    if disable_during_read:
        reading.clear()
        # Die erste Messung ist gespeichert, die zweite wartet beim Abschalten noch auf SSH.
        release.clear()
        async with asyncio.TaskGroup() as tasks:
            running = tasks.create_task(runtime.scheduler.get("system", "warnung")())
            try:
                await asyncio.wait_for(reading.wait(), timeout=5)
                await disable()
            finally:
                release.set()
        assert running.result()["notified"] == 1
    else:
        assert (await runtime.scheduler.get("system", "warnung")())["notified"] == 1
        await disable()
    assert await enabled() is True
    assert (await runtime.scheduler.get("system", "warnung")())["notified"] == 1
    assert notify.await_args.args[0].title.startswith("Entwarnung:")
    assert await enabled() is False


async def test_alarm_rules_follow_a_merged_host_id(system, client, db_session, limit_api):
    from nodvard_deck.models import AuditEntry, HostMerge
    from sqlalchemy import select

    host_id = limit_api.host.id
    db_session.add(HostMerge(source_id="old-host", host_id=host_id, snapshot={}))
    await db_session.commit()
    url = limit_api.url.replace("temp-limit", "alarm-rules")
    alias = url.replace(f"/{host_id}/", "/old-host/")
    rules = system.alarm.template()
    rules["cpu"]["threshold"] = 95
    saved = await client.put(alias, json={"rules": rules}, headers=limit_api.headers)
    assert saved.status_code == 200
    assert (await client.get(url, headers=limit_api.headers)).json() == saved.json()
    assert (await client.get(alias, headers=limit_api.headers)).json() == saved.json()
    entry = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "ext_system.alarm_rules_changed"))).scalar_one()
    assert entry.target_id == host_id
    assert (await client.put(alias, json={"rules": None}, headers=limit_api.headers)).json()["own"] is False
    assert (await client.get(url, headers=limit_api.headers)).json()["own"] is False


async def test_alarm_rules_ignore_invalid_host_settings(system, client, db_session, limit_api):
    from nodvard_deck.models import ExtensionRecord

    record = await db_session.get(ExtensionRecord, "system")
    record.settings = {**record.settings, "warn_metric_by_host": [limit_api.host.id]}
    await db_session.commit()

    response = await client.get(limit_api.url.replace("temp-limit", "alarm-rules"), headers=limit_api.headers)
    assert response.status_code == 200
    assert response.json() == {"rules": system.alarm.template(), "own": False, "enabled": True}


async def test_merge_excluded_host_keeps_alarm_settings(db_session):
    from nodvard_deck.db.host_merge_v1 import merge_matches, restore_merges
    from nodvard_deck.models import ExtensionRecord, Host, HostMerge

    rules = {"cpu": {"threshold": 95, "duration_min": 10, "recovery": 80}}
    original = {"warn_metric_by_host": {"source": rules}, "warn_temp_by_host": {"source": 85}}
    record = ExtensionRecord(id="system", version="1", api_version="1", settings=original)
    db_session.add_all([
        record,
        Host(id="target", name="manuell", address="192.0.2.10"),
        Host(id="source", name="entdeckt", address="192.0.2.10", provider_ext_id="test-ext",
             provider_ref="node/100", host_metadata={"identity_addresses": ["192.0.2.10"]}),
    ])
    await db_session.flush()
    connection = await db_session.connection()

    assert await connection.run_sync(merge_matches, excluded_host_ids={"target"}) == {}
    await db_session.refresh(record)
    assert record.settings == original
    assert await db_session.get(Host, "source") is not None
    assert await db_session.get(HostMerge, "source") is None

    assert await connection.run_sync(merge_matches) == {"source": "target"}
    await db_session.refresh(record)
    assert record.settings == {
        "warn_metric_by_host": {"target": rules}, "warn_temp_by_host": {"target": 85},
    }
    await connection.run_sync(restore_merges)
    await db_session.refresh(record)
    assert record.settings == original


async def test_merge_skips_invalid_source_alarm_rules(system, client, db_session, limit_api):
    from nodvard_deck.db.host_merge_v1 import restore_merges
    from nodvard_deck.models import ExtensionRecord, Host
    from nodvard_deck.services.host_merge import merge_discovered

    target = limit_api.host
    source_id = "discovered-server"
    db_session.add(Host(id=source_id, name="entdeckt", address=target.address, provider_ext_id="test-ext",
                        provider_ref="node/100", host_metadata={"identity_addresses": [target.address]}))
    template = system.alarm.template()
    load = {**template["load"], "threshold": 110}
    ram = {**template["ram"], "threshold": 96}
    original = {source_id: {"cpu": {**template["cpu"], "threshold": 0}, "load": load}, target.id: {"ram": ram}}
    record = await db_session.get(ExtensionRecord, "system")
    record.settings = {**record.settings, "warn_metric_by_host": original}
    await db_session.commit()

    assert await merge_discovered(db_session) == {source_id: target.id}
    await db_session.commit()
    response = await client.get(limit_api.url.replace("temp-limit", "alarm-rules"), headers=limit_api.headers)
    assert response.status_code == 200
    assert response.json()["rules"] == {**template, "load": load, "ram": ram}
    await db_session.refresh(record)
    assert record.settings["warn_metric_by_host"] == {target.id: {"load": load, "ram": ram}}

    connection = await db_session.connection()
    await connection.run_sync(restore_merges)
    await db_session.refresh(record)
    assert record.settings["warn_metric_by_host"] == original


@pytest.mark.parametrize("target_has_rules", [False, True])
@pytest.mark.parametrize("after_merge", ["unchanged", "edited", "removed", "reset_and_saved", "edited_and_undone"])
async def test_merge_keeps_previously_saved_alarm_rules(system, client, db_session, limit_api, target_has_rules, after_merge):
    from nodvard_deck.db.host_merge_v1 import restore_merges
    from nodvard_deck.models import ExtensionRecord, Host
    from nodvard_deck.services.host_merge import merge_discovered

    host_id = limit_api.host.id
    source_id = "discovered-server"
    db_session.add(Host(id=source_id, name="entdeckt", address=limit_api.host.address, provider_ext_id="test-ext",
                        provider_ref="node/100", host_metadata={"identity_addresses": [limit_api.host.address]}))
    await db_session.commit()
    url = limit_api.url.replace("temp-limit", "alarm-rules")
    source_url = url.replace(f"/{host_id}/", f"/{source_id}/")
    rules = system.alarm.template()
    extra_rule = rules.pop("swap")
    rules["cpu"]["threshold"] = 95
    rules["load"]["threshold"] = 110
    saved = await client.put(source_url, json={"rules": rules}, headers=limit_api.headers)
    assert saved.status_code == 200
    target_rules = {"cpu": {**rules["cpu"], "threshold": 97}} if target_has_rules else {}
    if target_has_rules:
        saved = await client.put(url, json={"rules": target_rules}, headers=limit_api.headers)
        assert saved.status_code == 200
    global_url = "/api/v1/ext/system/alarm-rules"
    if after_merge == "reset_and_saved":
        saved = await client.put(global_url, json={"rules": {"cpu": rules["cpu"]}}, headers=limit_api.headers)
        assert saved.status_code == 200

    assert await merge_discovered(db_session) == {source_id: host_id}
    await db_session.commit()
    for endpoint in (url, source_url):
        current = await client.get(endpoint, headers=limit_api.headers)
        assert current.status_code == 200
        assert current.json()["own"] is True
        assert current.json()["rules"] == {"swap": extra_rule, **rules, **target_rules}

    edited = {"load": {**rules["load"], "threshold": 125}, "ram": rules["ram"], "swap": extra_rule}
    if after_merge == "reset_and_saved":
        reset = await client.put(url, json={"rules": None}, headers=limit_api.headers)
        assert reset.status_code == 200 and reset.json()["own"] is False
        own_rules = reset.json()["rules"]
        own_rules["ram"]["threshold"] = 96
        saved = await client.put(url, json={"rules": own_rules}, headers=limit_api.headers)
        assert saved.status_code == 200 and saved.json()["rules"]["cpu"]["threshold"] == 95
        saved = await client.put(global_url, json={"rules": None}, headers=limit_api.headers)
        assert saved.status_code == 200 and saved.json()["rules"]["cpu"]["threshold"] == 90
    elif after_merge == "edited_and_undone":
        merged_rules = {**rules, **target_rules}
        saved = await client.put(url, json={"rules": {**merged_rules, "swap": extra_rule}}, headers=limit_api.headers)
        assert saved.status_code == 200
        saved = await client.put(url, json={"rules": merged_rules}, headers=limit_api.headers)
        assert saved.status_code == 200
    elif after_merge != "unchanged":
        replacement = edited if after_merge == "edited" else None
        saved = await client.put(url, json={"rules": replacement}, headers=limit_api.headers)
        assert saved.status_code == 200

    record = await db_session.get(ExtensionRecord, "system")
    record.settings = {**record.settings, "warn_disk_percent": 92}
    await db_session.flush()
    connection = await db_session.connection()
    await connection.run_sync(restore_merges)
    await db_session.refresh(record)
    original = {source_id: rules}
    if after_merge == "edited":
        # Die nachträglich bearbeitete Last bleibt, die entfernte CPU-Regel kehrt nicht wieder.
        original[host_id] = {"load": edited["load"], "swap": extra_rule}
    elif after_merge == "reset_and_saved":
        original[host_id] = own_rules
    elif after_merge in {"unchanged", "edited_and_undone"} and target_has_rules:
        original[host_id] = target_rules
    assert record.settings["warn_metric_by_host"] == original
    assert record.settings["warn_disk_percent"] == 92


async def test_alarm_rule_save_uses_host_merged_during_request(system, client, db_session, limit_api, monkeypatch):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import AuditEntry, Host
    from nodvard_deck.services.host_merge import merge_discovered
    from sqlalchemy import select

    target_id = limit_api.host.id
    source_id = "discovered-server"
    db_session.add(Host(id=source_id, name="entdeckt", address=limit_api.host.address, provider_ext_id="test-ext",
                        provider_ref="node/100", host_metadata={"identity_addresses": [limit_api.host.address]}))
    await db_session.commit()
    target_url = limit_api.url.replace("temp-limit", "alarm-rules")
    source_url = target_url.replace(f"/{target_id}/", f"/{source_id}/")
    ctx = get_extension_runtime().loaded["system"].ctx
    original_get = ctx.settings.get
    entered, release = asyncio.Event(), asyncio.Event()

    async def get():
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await original_get()

    monkeypatch.setattr(ctx.settings, "get", get)
    rules = system.alarm.template()
    rules["cpu"]["threshold"] = 95
    async with asyncio.TaskGroup() as tasks:
        request = tasks.create_task(client.put(source_url, json={"rules": rules}, headers=limit_api.headers))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert await merge_discovered(db_session) == {source_id: target_id}
            await db_session.commit()
        finally:
            release.set()

    assert request.result().status_code == 200, request.result().text
    current = await client.get(target_url, headers=limit_api.headers)
    assert current.json() == request.result().json() == {"rules": rules, "own": True, "enabled": True}
    assert (await original_get())["warn_metric_by_host"] == {target_id: rules}
    entry = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "ext_system.alarm_rules_changed"))).scalar_one()
    assert entry.target_id == target_id


async def test_merge_settings_reservation_uses_boolean_predicate(db_session, monkeypatch):
    from datetime import UTC, datetime

    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.services.extension_settings import reserve_merge_settings_write
    from sqlalchemy import Boolean
    from sqlalchemy.dialects import postgresql

    saved_at = datetime(2026, 1, 1, tzinfo=UTC)
    record = ExtensionRecord(id="system", version="1", api_version="1",
                             settings={"warn_disk_percent": 92}, updated_at=saved_at)
    db_session.add(record)
    await db_session.commit()
    execute = AsyncMock(wraps=db_session.execute)
    monkeypatch.setattr(db_session, "execute", execute)
    await reserve_merge_settings_write(db_session, "system")
    statement = execute.await_args.args[0]
    predicate = getattr(statement, "whereclause", None)
    assert isinstance(getattr(predicate, "type", None), Boolean)
    assert " WHERE " in str(statement.compile(dialect=postgresql.dialect()))
    await db_session.refresh(record)
    assert record.updated_at == saved_at
    assert record.settings == {"warn_disk_percent": 92}


async def test_concurrent_temperature_save_preserves_merged_alarm_rules(file_db):
    from nodvard_deck.ext.context import SettingsHandle
    from nodvard_deck.models import ExtensionRecord, Host
    from nodvard_deck.services.host_merge import merge_discovered
    from sqlalchemy import event

    rules = {"cpu": {"threshold": 95, "duration_min": 10, "recovery": 80}}
    handle = SettingsHandle(SimpleNamespace(instance=object()), "system")
    async with file_db() as session:
        session.add_all([
            ExtensionRecord(id="system", version="1", api_version="1",
                            settings={"warn_metric_by_host": {"source": rules}}),
            Host(id="target", name="manuell", address="192.0.2.10"),
            Host(id="source", name="entdeckt", address="192.0.2.10", provider_ext_id="test-ext",
                 provider_ref="node/100", host_metadata={"identity_addresses": ["192.0.2.10"]}),
        ])
        await session.commit()
        assert await merge_discovered(session) == {"source": "target"}
        writing = asyncio.Event()

        def before_write(conn, cursor, statement, params, context, executemany):
            if statement.startswith("UPDATE extensions SET "):
                writing.set()

        engine = session.bind.sync_engine
        event.listen(engine, "before_cursor_execute", before_write)
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(handle.update("warn_temp_by_host", lambda _: {"target": 85}))
                await asyncio.wait_for(writing.wait(), timeout=4)
                await session.commit()
        finally:
            event.remove(engine, "before_cursor_execute", before_write)

    assert await handle.get() == {
        "warn_metric_by_host": {"target": rules},
        "warn_temp_by_host": {"target": 85},
    }


@pytest.mark.parametrize("first_route,second_route", [
    ("alarm-rules", "alarm-rules"), ("temp-limit", "temp-limit"),
    ("alarm-rules", "temp-limit"), ("temp-limit", "alarm-rules"),
])
async def test_concurrent_settings_preserve_both_changes(
    system, client, db_session, limit_api, monkeypatch, first_route, second_route,
):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.services import hosts

    ctx = get_extension_runtime().loaded["system"].ctx
    entered, release = asyncio.Event(), asyncio.Event()

    def pause_first(update):
        async def paused(*args):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await update(*args)

        return paused

    monkeypatch.setattr(ctx.settings, "update", pause_first(ctx.settings.update))
    monkeypatch.setattr(ctx.settings, "update_for_host", pause_first(ctx.settings.update_for_host))
    url = limit_api.url.replace("temp-limit", first_route)
    rules = system.alarm.template()
    rules["cpu"]["threshold"] = 95
    payloads = {"alarm-rules": {"rules": rules}, "temp-limit": {"own_c": 90}}
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(client.put(url, json=payloads[first_route], headers=limit_api.headers))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            second = await hosts.create_host(db_session, name="server-b", address="192.0.2.11")
            await db_session.commit()
            second_url = f"/api/v1/ext/system/hosts/{second.id}/{second_route}"
            saved = await client.put(second_url, json=payloads[second_route], headers=limit_api.headers)
            assert saved.status_code == 200, saved.text
        finally:
            release.set()
    assert first.result().status_code == 200, first.result().text
    for route, endpoint in ((first_route, url), (second_route, second_url)):
        value = (await client.get(endpoint, headers=limit_api.headers)).json()
        if route == "alarm-rules":
            assert value["own"] is True and value["rules"] == rules
        else:
            assert value["own_c"] == 90


@pytest.mark.parametrize("name", ["test_ext_system_warnung.py", "test_ext_system_alarm.py"])
def test_system_test_module_does_not_import_extension_on_collection(monkeypatch, name):
    path = list(sys.path)
    monkeypatch.setattr(sys, "path", path.copy())
    prefix = "nodvard_deck_ext_system"
    for module in list(sys.modules):
        if module == prefix or module.startswith(f"{prefix}."):
            monkeypatch.delitem(sys.modules, module)
    runpy.run_path(str(Path(__file__).with_name(name)))
    assert sys.path == path
    assert not any(module == prefix or module.startswith(f"{prefix}.") for module in sys.modules)


async def test_alarm_uses_notification_center_push_and_maintenance(system, db_session, limit_api, tmp_path, clock):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from nodvard_deck.services import settings as settings_service
    from sqlalchemy import select

    runtime = get_extension_runtime()
    channel = SimpleNamespace(channel_id="test-push", send=AsyncMock(), uses_push_preferences=True)
    runtime.capabilities.provide("test-push", NotificationChannel, channel)
    rules = {key: {**rule, "enabled": key == "cpu"} for key, rule in system.alarm.template().items()}
    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "Server")], {host_id: output()}, {"warn_metric_rules": rules})
    ctx.notify = runtime.loaded["system"].ctx.notify
    await settings_service.set_global(db_session, "maintenance.windows", [
        {"cron": "* * * * *", "duration_minutes": 60, "host_ids": [host_id]},
    ])
    await db_session.commit()
    await system.warnung.run_warnungen(ctx)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    channel.send.assert_not_awaited()
    rows = (await db_session.execute(select(Notification).where(Notification.correlation_id == f"system-alarm:{host_id}:cpu"))).scalars().all()
    assert len(rows) == 1 and rows[0].source_ext_id == "system"
    deliveries = (await db_session.execute(select(NotificationDelivery).where(NotificationDelivery.notification_id == rows[0].id))).scalars().all()
    assert len(deliveries) == 1 and deliveries[0].status == "suppressed"
    await settings_service.set_global(db_session, "maintenance.windows", [])
    await db_session.commit()
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert channel.send.await_count == 1
    ctx.outputs[host_id] = output(cpu=80)
    clock["now"] += 600
    await system.warnung.run_warnungen(ctx)
    assert channel.send.await_count == 2
    assert channel.send.await_args.args[0].severity == Severity.INFO
    assert channel.send.await_args.args[0].correlation_id == rows[0].correlation_id
    await system.warnung.run_warnungen(ctx)
    assert channel.send.await_count == 2


async def test_rules_api_validation_inheritance_and_permissions(system, client, db_session, limit_api):
    from nodvard_deck.models import AuditEntry
    from sqlalchemy import select

    headers = limit_api.headers
    url = limit_api.url.replace("temp-limit", "alarm-rules")
    global_url = "/api/v1/ext/system/alarm-rules"
    assert (await client.get(url, headers=headers)).json() == {"rules": system.alarm.template(), "own": False, "enabled": True}
    rules = system.alarm.template()
    rules["cpu"]["threshold"] = 95
    assert (await client.put(global_url, json={"rules": rules}, headers=headers)).status_code == 200
    assert (await client.get(url, headers=headers)).json()["rules"]["cpu"]["threshold"] == 95
    rules["cpu"]["enabled"] = False
    saved = await client.put(url, json={"rules": rules}, headers=headers)
    assert saved.status_code == 200 and saved.json()["own"] is True
    assert saved.json()["rules"]["cpu"]["enabled"] is False
    assert (await client.get(global_url, headers=headers)).json()["rules"]["cpu"]["enabled"] is True
    for bad in ({}, {"rules": {"other": rules["cpu"]}}, {"rules": {"cpu": {**rules["cpu"], "recovery": 95}}},
                {"rules": {"cpu": {**rules["cpu"], "threshold": 101}}},
                {"rules": {"cpu": {**rules["cpu"], "duration_min": True}}}):
        assert (await client.put(url, json=bad, headers=headers)).status_code == 422
    assert (await client.put(url, json={"rules": None}, headers=headers)).json()["own"] is False
    assert (await client.put(global_url, json={"rules": None}, headers=headers)).json()["rules"] == system.alarm.template()
    audits = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "ext_system.alarm_rules_changed"))).scalars().all()
    assert len(audits) == 4
    assert any(entry.target_id == limit_api.host.id and entry.detail["after"]["own"] is True for entry in audits)
    assert (await client.put(global_url, json={"rules": None}, headers=headers)).status_code == 200
    assert len((await db_session.execute(select(AuditEntry).where(AuditEntry.action == "ext_system.alarm_rules_changed"))).scalars().all()) == 4
    assert (await client.get(url)).status_code == 401
    assert (await client.put(url, json={"rules": None})).status_code == 401
    assert (await client.get("/api/v1/ext/system/hosts/unknown/alarm-rules", headers=headers)).status_code == 404
    for role in ("viewer", "operator"):
        role_headers = await _role_headers(client, db_session, role)
        assert (await client.get(url, headers=role_headers)).status_code == 200
        assert (await client.put(url, json={"rules": None}, headers=role_headers)).status_code == 403
        assert (await client.put(global_url, json={"rules": None}, headers=role_headers)).status_code == 403


def test_defaults_schema_and_push_types(system):
    from test_ext_system_warnung import REPO_EXTENSIONS_DIR

    props = json.loads((REPO_EXTENSIONS_DIR / "system/settings.schema.json").read_text(encoding="utf-8"))["properties"]
    assert props["warn_metrics_enabled"]["default"] is True
    assert system._WarnJobSpec(None, {"warn_disk_enabled": False, "warn_temp_enabled": False}).enabled is True
    assert props["warn_metric_rules"]["x-hidden"] is True
    assert props["warn_metric_by_host"]["x-hidden"] is True
    types = json.loads((REPO_EXTENSIONS_DIR / "system/notification-types.json").read_text(encoding="utf-8"))
    assert all(f"system.{metric}" in types for metric in system.alarm.template())
    assert system.alarm.rules_for({"warn_metric_rules": {"cpu": {"threshold": "falsch"}}}) == system.alarm.template()
    assert system.alarm.AlarmRulesIn(rules=system.alarm.template()).rules["swap"].duration_min == 20
