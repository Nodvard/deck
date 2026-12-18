import asyncio
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from nodvard_sdk import Severity
from system_test_helpers import FakeCtx, REPO_EXTENSIONS_DIR, _host, _role_headers
from system_test_helpers import limit_api as limit_api, system as system  # noqa: PLC0414


def test_collection_does_not_import_system_extension():
    result = subprocess.run(
        [sys.executable, "-c", "import sys; import test_ext_system_dienste, test_ext_system_warnung; "
         "assert 'nodvard_deck_ext_system' not in sys.modules"],
        cwd=Path(__file__).parent, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def dienste(system):
    return system.dienste


def output(state="failed", unit="nginx.service", load="loaded", rc=0):
    return f"@@unit:{unit}\nLoadState={load}\nActiveState={state}\n@@rc={rc}\n@@end\n"


def context(tmp_path, state="failed", **settings):
    return FakeCtx(tmp_path, [_host("h", "heimserver")], {"h": output(state)},
                   {"warn_services_by_host": {"h": ["nginx.service"]}, **settings})


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["failed", "inactive", "activating", "deactivating", "maintenance"])
async def test_initial_failure_recovery_and_next_failure(tmp_path, first, dienste):
    ctx = context(tmp_path, first)
    assert await dienste.run_dienste(ctx) == {"checked": 1, "unreachable": 0, "notified": 1}
    assert ctx.titles() == ["Dienst nginx.service auf heimserver läuft nicht"]
    down = ctx.sent[0]
    assert down.severity == Severity.CRITICAL
    assert down.payload == {"notification_type": "system.service", "host_id": "h", "unit": "nginx.service",
                            "path": "/ext/system/system?host=h"}
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 1
    ctx.outputs["h"] = output("active")
    await dienste.run_dienste(ctx)
    assert ctx.titles()[-1] == "Dienst nginx.service auf heimserver läuft wieder"
    assert ctx.sent[-1].severity == Severity.INFO
    assert ctx.sent[-1].correlation_id == down.correlation_id
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 2
    ctx.outputs["h"] = output("inactive")
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 3


@pytest.mark.asyncio
async def test_unit_deselected_during_another_push_is_not_reported(tmp_path, dienste):
    ctx = context(tmp_path, warn_services_by_host={"h": ["nginx.service", "ssh.service"]})
    ctx.outputs["h"] = output().removesuffix("@@end\n") + output(unit="ssh.service")
    send = ctx.notify.send

    async def send_and_deselect(notification, **kwargs):
        result = await send(notification, **kwargs)
        ctx._settings["warn_services_by_host"] = {"h": ["nginx.service"]}
        return result

    ctx.notify.send = send_and_deselect
    result = await dienste.run_dienste(ctx)

    assert result["notified"] == 1
    assert ctx.titles() == ["Dienst nginx.service auf heimserver läuft nicht"]


@pytest.mark.asyncio
async def test_running_service_has_no_recovery_without_alarm(tmp_path, dienste):
    ctx = context(tmp_path, "active")
    await dienste.run_dienste(ctx)
    ctx.outputs["h"] = output("reloading")
    await dienste.run_dienste(ctx)
    ctx.outputs["h"] = output("active", load="masked")
    await dienste.run_dienste(ctx)
    assert ctx.sent == []


@pytest.mark.asyncio
async def test_restart_keeps_alarm_and_recovery_state(tmp_path, dienste):
    await dienste.run_dienste(context(tmp_path))
    restarted = context(tmp_path)
    await dienste.run_dienste(restarted)
    assert restarted.sent == []
    restarted.outputs["h"] = output("active")
    await dienste.run_dienste(restarted)
    assert restarted.titles() == ["Dienst nginx.service auf heimserver läuft wieder"]
    again = context(tmp_path, "active")
    await dienste.run_dienste(again)
    assert again.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [0, 25 * 60 * 60])
async def test_failure_during_window_is_delivered_after_window_and_restart(tmp_path, dienste, monkeypatch, delay):
    ctx = context(tmp_path)
    ctx.suppressed = True
    await dienste.run_dienste(ctx)
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 1
    assert json.loads((tmp_path / dienste.STATE_FILE).read_text())["h|service|nginx.service"]["muted"] is True
    now = dienste.time.time() + delay
    monkeypatch.setattr(dienste.time, "time", lambda: now)
    restarted = context(tmp_path)
    await dienste.run_dienste(restarted)
    assert len(restarted.sent) == 1
    assert "Wartungsfenster" in restarted.sent[0].body
    await dienste.run_dienste(restarted)
    assert len(restarted.sent) == 1
    restarted.outputs["h"] = output("active")
    await dienste.run_dienste(restarted)
    assert restarted.titles()[-1].endswith("läuft wieder")


@pytest.mark.asyncio
@pytest.mark.parametrize("reminder", [False, True])
async def test_window_followup_preserves_its_note_on_retry(tmp_path, monkeypatch, dienste, reminder):
    from nodvard_sdk.errors import NotificationNotDelivered

    ctx = context(tmp_path)
    now = [100_000]
    monkeypatch.setattr(dienste, "time", type("Clock", (), {"time": lambda: now[0]}))
    if reminder:
        await dienste.run_dienste(ctx)
        now[0] += 86_400
    ctx.suppressed = True
    await dienste.run_dienste(ctx)

    ctx.suppressed = False
    failed = []

    async def fail(notification, **kwargs):
        failed.append(notification)
        raise NotificationNotDelivered([("channel", "offline")], notification_id="stored")

    ctx.notify.send = fail
    await dienste.run_dienste(ctx)

    retried = []

    async def retry(_id, **kwargs):
        retried.append(kwargs["body"])

    ctx.notify.retry = retry
    await dienste.run_dienste(ctx)

    [original] = failed
    assert "Wartungsfenster" in original.body
    assert ("Erinnerung" in original.body) is reminder
    assert ("begann" in original.body) is not reminder
    assert retried == [original.body]


@pytest.mark.asyncio
async def test_recovery_during_window_is_delivered_after_window_and_restart(tmp_path, dienste):
    ctx = context(tmp_path)
    await dienste.run_dienste(ctx)
    ctx.suppressed = True
    ctx.outputs["h"] = output("active")
    await dienste.run_dienste(ctx)
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 2
    restarted = context(tmp_path, "active")
    await dienste.run_dienste(restarted)
    assert restarted.titles() == ["Dienst nginx.service auf heimserver läuft wieder"]
    await dienste.run_dienste(restarted)
    assert len(restarted.sent) == 1


@pytest.mark.asyncio
async def test_repeated_outages_in_window_keep_the_pending_recovery(tmp_path, dienste):
    ctx = context(tmp_path)
    await dienste.run_dienste(ctx)
    ctx.suppressed = True
    for service_state in ("active", "failed", "active"):
        ctx.outputs["h"] = output(service_state)
        await dienste.run_dienste(ctx)

    restarted = context(tmp_path, "active")
    await dienste.run_dienste(restarted)
    await dienste.run_dienste(restarted)
    assert restarted.titles() == ["Dienst nginx.service auf heimserver läuft wieder"]


@pytest.mark.asyncio
async def test_entire_outage_inside_window_has_no_late_push(tmp_path, dienste):
    ctx = context(tmp_path)
    ctx.suppressed = True
    await dienste.run_dienste(ctx)
    ctx.outputs["h"] = output("active")
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 2
    ctx.suppressed = False
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [TimeoutError(), "", "@@end\n", output().replace("@@end\n", ""),
                                      output("", load="", rc=127), output("active", rc=1)])
async def test_unreadable_service_never_resolves_an_alarm(tmp_path, bad, dienste):
    ctx = context(tmp_path)
    await dienste.run_dienste(ctx)
    ctx.outputs["h"] = bad
    assert (await dienste.run_dienste(ctx))["unreachable"] == 1
    assert len(ctx.sent) == 1
    ctx.outputs["h"] = output("active")
    await dienste.run_dienste(ctx)
    assert ctx.titles()[-1].endswith("läuft wieder")


@pytest.mark.asyncio
@pytest.mark.parametrize(("load", "rc", "cause", "advice"), [
    ("not-found", 1, "existiert auf dem Server nicht", "Entferne ihn aus der Auswahl"),
    ("masked", 0, "ist maskiert", "Hebe die Maskierung"),
])
async def test_missing_and_masked_services_are_reported(tmp_path, dienste, load, rc, cause, advice):
    ctx = context(tmp_path)
    ctx.outputs["h"] = output("inactive", load=load, rc=rc)
    await dienste.run_dienste(ctx)
    assert ctx.titles() == ["Dienst nginx.service auf heimserver läuft nicht"]
    assert cause in ctx.sent[0].body
    assert advice in ctx.sent[0].body


@pytest.mark.asyncio
async def test_write_failure_keeps_checking_services_without_repeating_alerts(tmp_path, dienste, caplog):
    ctx = FakeCtx(tmp_path, [_host("a", "alpha"), _host("b", "beta")],
                  {"a": output(), "b": output(unit="ssh.service")},
                  {"warn_services_by_host": {"a": ["nginx.service"], "b": ["ssh.service"]}})
    path = tmp_path / dienste.STATE_FILE
    blocked = path.with_suffix(".tmp")
    blocked.mkdir()
    with caplog.at_level(logging.WARNING):
        assert await dienste.run_dienste(ctx) == {"checked": 2, "unreachable": 0, "notified": 2}
    assert [n.payload["unit"] for n in ctx.sent] == ["nginx.service", "ssh.service"]
    assert sum("Zustand konnte nicht gespeichert werden" in r.message for r in caplog.records) == 1
    assert (await dienste.run_dienste(ctx))["notified"] == 0
    blocked.rmdir()
    assert (await dienste.run_dienste(ctx))["notified"] == 0
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"a|service|nginx.service", "b|service|ssh.service"}


@pytest.mark.asyncio
async def test_deselecting_a_failed_service_reports_end_of_monitoring_once(tmp_path, dienste):
    ctx = context(tmp_path)
    await dienste.run_dienste(ctx)
    failure = ctx.sent[0]
    ctx._settings["warn_services_by_host"] = {}
    ctx.runs.clear()

    ctx.send_error = RuntimeError("nicht zugestellt")
    assert (await dienste.run_dienste(ctx))["notified"] == 0
    ctx.send_error = None
    assert await dienste.run_dienste(ctx) == {"checked": 0, "unreachable": 0, "notified": 1}
    assert ctx.runs == []
    ended = ctx.sent[-1]
    assert ended.correlation_id == failure.correlation_id
    assert ended.severity == Severity.INFO
    assert "nicht mehr überwacht" in ended.title
    assert (await dienste.run_dienste(ctx))["notified"] == 0
    ctx._settings["warn_services_by_host"] = {"h": ["nginx.service"]}
    assert (await dienste.run_dienste(ctx))["notified"] == 1
    assert ctx.sent[-1].title == failure.title


@pytest.mark.asyncio
async def test_end_of_monitoring_is_delivered_after_window_and_restart(tmp_path, dienste):
    ctx = context(tmp_path)
    await dienste.run_dienste(ctx)
    ctx._settings["warn_services_by_host"] = {}
    ctx.suppressed = True
    await dienste.run_dienste(ctx)
    await dienste.run_dienste(ctx)
    assert ctx.titles() == ["Dienst nginx.service auf heimserver läuft nicht",
                            "Dienst nginx.service auf heimserver wird nicht mehr überwacht"]

    restarted = context(tmp_path, warn_services_by_host={})
    await dienste.run_dienste(restarted)
    await dienste.run_dienste(restarted)
    assert restarted.titles() == ["Dienst nginx.service auf heimserver wird nicht mehr überwacht"]


@pytest.mark.asyncio
async def test_reselecting_during_ssh_keeps_the_existing_alarm(tmp_path, dienste, monkeypatch):
    ctx = FakeCtx(tmp_path, [_host("a", "alpha"), _host("b", "beta")],
                  {"a": output(), "b": output("active", unit="ssh.service")},
                  {"warn_services_by_host": {"a": ["nginx.service"], "b": ["ssh.service"]}})
    await dienste.run_dienste(ctx)
    del ctx._settings["warn_services_by_host"]["a"]
    run = ctx.exec.run

    async def reselect_during_read(host, command, **kwargs):
        ctx._settings["warn_services_by_host"]["a"] = ["nginx.service"]
        return await run(host, command, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ctx.exec, "run", reselect_during_read)
        await dienste.run_dienste(ctx)
    await dienste.run_dienste(ctx)
    assert ctx.titles() == ["Dienst nginx.service auf alpha läuft nicht"]


@pytest.mark.asyncio
async def test_reselecting_during_another_removal_keeps_the_alarm(tmp_path, dienste, monkeypatch):
    ctx = FakeCtx(tmp_path, [_host("a", "alpha"), _host("b", "beta")],
                  {"a": output(), "b": output()}, {"warn_services_by_host": {"a": ["nginx.service"], "b": ["nginx.service"]}})
    await dienste.run_dienste(ctx)
    ctx._settings["warn_services_by_host"] = {}
    send = ctx.notify.send

    async def reselect_during_send(notification, **kwargs):
        if notification.payload["host_id"] == "a":
            ctx._settings["warn_services_by_host"] = {"b": ["nginx.service"]}
        return await send(notification, **kwargs)

    monkeypatch.setattr(ctx.notify, "send", reselect_during_send)
    assert (await dienste.run_dienste(ctx))["notified"] == 1
    assert ctx.titles()[-1] == "Dienst nginx.service auf alpha wird nicht mehr überwacht"
    assert (await dienste.run_dienste(ctx))["notified"] == 0


@pytest.mark.asyncio
async def test_host_excluded_during_removal_does_not_fail_the_job(tmp_path, dienste, monkeypatch):
    ctx = FakeCtx(tmp_path, [_host("a", "alpha"), _host("b", "beta")],
                  {"a": output(), "b": TimeoutError()}, {"warn_services_by_host": {"a": ["nginx.service"]}})
    await dienste.run_dienste(ctx)
    ctx._settings["warn_services_by_host"] = {"b": ["nginx.service"]}
    send = ctx.notify.send

    async def exclude_during_send(notification, **kwargs):
        ctx._settings["warn_skip_hosts"] = ["beta"]
        return await send(notification, **kwargs)

    monkeypatch.setattr(ctx.notify, "send", exclude_during_send)
    result = await dienste.DiensteJobSpec(ctx, ctx._settings).handler()
    assert result == {"checked": 0, "unreachable": 0, "notified": 1}
    assert ctx.titles()[-1] == "Dienst nginx.service auf alpha wird nicht mehr überwacht"


@pytest.mark.asyncio
async def test_host_excluded_during_ssh_is_not_evaluated(tmp_path, dienste, monkeypatch):
    ctx = context(tmp_path)
    run = ctx.exec.run

    async def exclude_during_read(host, command, **kwargs):
        ctx._settings["warn_skip_hosts"] = [host.display_name]
        return await run(host, command, **kwargs)

    monkeypatch.setattr(ctx.exec, "run", exclude_during_read)
    assert await dienste.run_dienste(ctx) == {"checked": 0, "unreachable": 0, "notified": 0}
    assert ctx.sent == []


@pytest.mark.asyncio
async def test_host_excluded_during_another_notification_is_not_notified(tmp_path, dienste, monkeypatch):
    ctx = FakeCtx(tmp_path, [_host("a", "alpha"), _host("b", "beta")],
                  {"a": output(), "b": output()}, {"warn_services_by_host": {"a": ["nginx.service"], "b": ["nginx.service"]}})
    send = ctx.notify.send

    async def exclude_during_send(notification, **kwargs):
        ctx._settings["warn_skip_hosts"] = ["beta"]
        return await send(notification, **kwargs)

    monkeypatch.setattr(ctx.notify, "send", exclude_during_send)
    await dienste.run_dienste(ctx)
    assert [n.payload["host_id"] for n in ctx.sent] == ["a"]


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["ungültig", {"alerting": True, "last_sent": [1]}])
async def test_invalid_saved_state_does_not_stop_later_services(tmp_path, dienste, broken):
    ctx = context(tmp_path, warn_services_by_host={"h": ["nginx.service", "ssh.service"]})
    ctx.outputs["h"] = output() + output("active", unit="ssh.service")
    path = tmp_path / dienste.STATE_FILE
    path.write_text(json.dumps({
        "h|service|nginx.service": broken,
        "h|service|ssh.service": {"alerting": True, "last_sent": 1},
    }), encoding="utf-8")

    assert (await dienste.run_dienste(ctx))["checked"] == 2
    assert ctx.titles() == ["Dienst nginx.service auf heimserver läuft nicht", "Dienst ssh.service auf heimserver läuft wieder"]


@pytest.mark.asyncio
async def test_send_failure_is_retried(tmp_path, dienste):
    ctx = context(tmp_path)
    ctx.send_error = RuntimeError("nicht zugestellt")
    await dienste.run_dienste(ctx)
    ctx.send_error = None
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 1
    ctx.outputs["h"] = output("active")
    ctx.send_error = RuntimeError("nicht zugestellt")
    await dienste.run_dienste(ctx)
    ctx.send_error = None
    await dienste.run_dienste(ctx)
    assert len(ctx.sent) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", ["info", "warning", "critical"])
async def test_configured_severity_only_applies_to_failure(tmp_path, severity, dienste):
    ctx = context(tmp_path, warn_services_severity=severity)
    await dienste.run_dienste(ctx)
    assert ctx.sent[0].severity == Severity(severity)
    ctx.outputs["h"] = output("active")
    await dienste.run_dienste(ctx)
    assert ctx.sent[-1].severity == Severity.INFO


@pytest.mark.asyncio
async def test_only_selected_units_on_eligible_hosts_are_checked(tmp_path, dienste):
    hosts = [_host("a", "alpha"), _host("b", "beta"), _host("c", "ohne-zugang", credential=False),
             _host("d", "windows", os_family="windows"), _host("e", "aus", status="down"), _host("f", "ohne-auswahl")]
    ctx = FakeCtx(tmp_path, hosts, {"a": output(unit="ssh.service")},
                  {"warn_services_by_host": {h.id: ["ssh.service"] for h in hosts[:-1]}, "warn_skip_hosts": ["beta"]})
    result = await dienste.run_dienste(ctx)
    assert result["checked"] == 1
    assert [hid for hid, _ in ctx.runs] == ["a"]
    assert "ssh.service" in ctx.runs[0][1]
    assert "nginx.service" not in ctx.runs[0][1]
    assert len(ctx.sent) == 1


@pytest.mark.asyncio
async def test_selection_is_independent_per_host(tmp_path, dienste):
    ctx = FakeCtx(tmp_path, [_host("a", "alpha"), _host("b", "beta")],
                  {"a": output("active"), "b": output("failed", unit="ssh.service")},
                  {"warn_services_by_host": {"a": ["nginx.service"], "b": ["ssh.service"]}})
    await dienste.run_dienste(ctx)
    assert ctx.titles() == ["Dienst ssh.service auf beta läuft nicht"]
    ctx.outputs["b"] = output("active", unit="ssh.service")
    await dienste.run_dienste(ctx)
    assert ctx.titles()[-1] == "Dienst ssh.service auf beta läuft wieder"


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [{"warn_services_enabled": False}, {"warn_services_by_host": {}}])
async def test_disabled_or_empty_selection_runs_no_commands(tmp_path, settings, dienste):
    ctx = context(tmp_path, **settings)
    assert await dienste.run_dienste(ctx) == {"checked": 0, "unreachable": 0, "notified": 0}
    assert ctx.runs == []


@pytest.mark.asyncio
async def test_overlapping_run_is_skipped(tmp_path, dienste):
    ctx = context(tmp_path)
    async with dienste._run_lock:
        assert (await dienste.run_dienste(ctx))["checked"] == 0
    assert ctx.runs == []


def test_unit_names_are_filtered_and_safely_quoted(dienste):
    valid = ["nginx.service", "backup@home.service", r"mnt-data\x2dhome.service"]
    invalid = ["--all", "*.service", "a.timer", "$(id).service", "a.service\n", "a;id.service"]
    assert dienste.selected_units({"warn_services_by_host": {"h": valid + invalid}}) == {"h": sorted(valid)}
    assert dienste.selected_units({"warn_services_by_host": []}) == {}
    script = dienste.service_script(valid)
    assert "sudo" not in script and "restart" not in script
    assert "--property=LoadState,ActiveState -- nginx.service" in script
    assert "'mnt-data\\x2dhome.service'" in script
    assert "printf '%s\\n' '@@unit:mnt-data\\x2dhome.service'" in script


def test_job_and_schema_defaults(dienste):
    spec = dienste.DiensteJobSpec(None, {})
    assert (spec.id, spec.enabled, spec.schedule) == ("dienste", True, "*/2 * * * *")
    for interval in dienste.INTERVALS:
        assert dienste.DiensteJobSpec(None, {"warn_services_interval_min": interval}).schedule == f"*/{interval} * * * *"
    assert dienste.DiensteJobSpec(None, {"warn_services_enabled": False}).enabled is False
    assert dienste.interval_min({"warn_services_interval_min": True}) == 2
    props = json.loads((REPO_EXTENSIONS_DIR / "system/settings.schema.json").read_text(encoding="utf-8"))["properties"]
    assert props["warn_services_enabled"]["default"] is True
    assert props["warn_services_interval_min"]["default"] == 2
    assert props["warn_services_interval_min"]["enum"] == list(dienste.INTERVALS)
    assert props["warn_services_severity"]["default"] == "critical"
    assert props["warn_services_by_host"]["x-hidden"] is True
    kinds = json.loads((REPO_EXTENSIONS_DIR / "system/notification-types.json").read_text(encoding="utf-8"))
    assert "system.service" in kinds


def test_binary_state_recovers_at_zero(system):
    assert system.warnung.decide(None, 1, 1, 100, hysteresis=1) == "warn"
    assert system.warnung.decide({"alerting": True, "last_sent": 100}, 0, 1, 200, hysteresis=1) == "recover"


@pytest.mark.asyncio
async def test_service_watch_api_and_permissions(client, db_session, limit_api):
    url = limit_api.url.replace("temp-limit", "service-watch")
    headers = limit_api.headers
    assert (await client.get(url, headers=headers)).json() == {
        "units": [], "enabled": True, "interval_min": 2, "excluded": False,
    }
    selected = ["nginx.service", "ssh.service"]
    response = await client.put(url, headers=headers, json={"units": selected + [selected[0]]})
    assert response.status_code == 200, response.text
    assert response.json()["units"] == selected
    for body in ({}, {"units": ["*.service"]}, {"units": ["nginx.service\n"]}, {"units": ["ssh.timer"]},
                 {"units": [1]}, {"units": ["a.service"] * 51}, {"units": [], "extra": True}):
        assert (await client.put(url, headers=headers, json=body)).status_code == 422
        assert (await client.get(url, headers=headers)).json()["units"] == selected
    for role in ("viewer", "operator"):
        role_headers = await _role_headers(client, db_session, role)
        assert (await client.get(url, headers=role_headers)).status_code == 200
        assert (await client.put(url, headers=role_headers, json={"units": []})).status_code == 403
    assert (await client.get(url)).status_code == 401
    assert (await client.put(url, json={"units": []})).status_code == 401
    assert (await client.get(url.replace(limit_api.host.id, "unbekannt"), headers=headers)).status_code == 404
    assert (await client.put(url, headers=headers, json={"units": []})).json()["units"] == []


@pytest.mark.asyncio
async def test_temperature_limit_keeps_a_selection_saved_during_host_lookup(client, limit_api, monkeypatch):
    from nodvard_deck.ext.runtime import get_extension_runtime

    ctx = get_extension_runtime().loaded["system"].ctx
    service_url = limit_api.url.replace("temp-limit", "service-watch")
    list_hosts = ctx.hosts.list
    lookup_started = asyncio.Event()
    resume_lookup = asyncio.Event()
    response = await client.put(limit_api.url, headers=limit_api.headers, json={"own_c": 80})
    assert response.status_code == 200, response.text

    async def pause_first_lookup(*args, **kwargs):
        if not lookup_started.is_set():
            lookup_started.set()
            await asyncio.wait_for(resume_lookup.wait(), timeout=10)
        return await list_hosts(*args, **kwargs)

    monkeypatch.setattr(ctx.hosts, "list", pause_first_lookup)
    async with asyncio.TaskGroup() as tasks:
        limit = tasks.create_task(client.put(limit_api.url, headers=limit_api.headers, json={"own_c": 90}))
        await asyncio.wait_for(lookup_started.wait(), timeout=10)
        try:
            response = await client.put(service_url, headers=limit_api.headers, json={"units": ["nginx.service"]})
            assert response.status_code == 200, response.text
        finally:
            resume_lookup.set()

    assert limit.result().json()["own_c"] == 90
    response = await client.get(service_url, headers=limit_api.headers)
    assert response.json()["units"] == ["nginx.service"]


@pytest.mark.asyncio
async def test_service_watch_reports_host_excluded_from_warnings(client, limit_api):
    response = await client.put("/api/v1/extensions/system/settings", headers=limit_api.headers,
                                json={"values": {"warn_skip_hosts": [" SERVER-A "]}})
    assert response.status_code == 200, response.text
    url = limit_api.url.replace("temp-limit", "service-watch")
    response = await client.put(url, headers=limit_api.headers, json={"units": ["nginx.service"]})
    assert response.status_code == 200, response.text
    expected = {"units": ["nginx.service"], "enabled": True, "interval_min": 2, "excluded": True}
    assert response.json() == expected
    assert (await client.get(url, headers=limit_api.headers)).json() == expected


@pytest.mark.asyncio
async def test_service_watch_prunes_only_deleted_hosts(client, db_session, limit_api):
    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.services.hosts import create_host

    other = await create_host(db_session, name="server-b", address="192.0.2.11")
    record = await db_session.get(ExtensionRecord, "system")
    record.settings = {**record.settings, "warn_services_by_host": {other.id: ["ssh.service"], "weg": ["alt.service"]}}
    await db_session.commit()
    url = limit_api.url.replace("temp-limit", "service-watch")
    response = await client.put(url, headers=limit_api.headers, json={"units": ["nginx.service"]})
    assert response.status_code == 200, response.text
    await db_session.refresh(record)
    assert record.settings["warn_services_by_host"] == {other.id: ["ssh.service"], limit_api.host.id: ["nginx.service"]}


@pytest.mark.asyncio
async def test_service_watch_audits_changes_with_actor_and_previous_selection(client, db_session, limit_api):
    from nodvard_deck.models import AuditEntry, User
    from sqlalchemy import select

    url = limit_api.url.replace("temp-limit", "service-watch")
    owner = (await db_session.execute(select(User).where(User.username == "owner1"))).scalar_one()
    for units in (["nginx.service"], ["nginx.service", "nginx.service"], []):
        response = await client.put(url, headers=limit_api.headers, json={"units": units})
        assert response.status_code == 200, response.text
    entries = (await db_session.scalars(select(AuditEntry).where(AuditEntry.action == "ext_system.service_watch_changed"))).all()
    assert len(entries) == 2
    assert all((e.actor_type, e.actor_id, e.outcome, e.target_type, e.target_id) ==
               ("user", owner.id, "success", "host", limit_api.host.id) for e in entries)
    assert {tuple(e.detail["units"]): e.detail for e in entries} == {
        ("nginx.service",): {"units_before": [], "units": ["nginx.service"], "via": "system"},
        (): {"units_before": ["nginx.service"], "units": [], "via": "system"},
    }


@pytest.mark.asyncio
async def test_service_watch_rejects_non_linux_hosts(client, db_session, limit_api):
    from nodvard_deck.services.hosts import create_host

    windows = await create_host(db_session, name="windows", address="192.0.2.11", os_family="windows")
    await db_session.commit()
    url = limit_api.url.replace(limit_api.host.id, windows.id).replace("temp-limit", "service-watch")
    response = await client.put(url, headers=limit_api.headers, json={"units": ["nginx.service"]})
    assert response.status_code == 400
    assert (await client.get(url, headers=limit_api.headers)).json()["units"] == []


@pytest.mark.asyncio
async def test_settings_update_preserves_selection_and_reschedules_job(client, db_session, limit_api):
    from nodvard_deck.models import Job
    from sqlalchemy import select

    url = limit_api.url.replace("temp-limit", "service-watch")
    headers = limit_api.headers
    initial = (await db_session.execute(select(Job).where(Job.ext_id == "system", Job.ext_job_key == "dienste"))).scalar_one()
    assert (initial.schedule, initial.enabled) == ("*/2 * * * *", True)
    await client.put(url, headers=headers, json={"units": ["nginx.service"]})
    response = await client.put("/api/v1/extensions/system/settings", headers=headers, json={"values": {
        "warn_services_interval_min": 5, "warn_services_enabled": False,
        "warn_services_by_host": {limit_api.host.id: []},
    }})
    assert response.status_code == 200, response.text
    assert (await client.get(url, headers=headers)).json() == {
        "units": ["nginx.service"], "enabled": False, "interval_min": 5, "excluded": False,
    }
    db_session.expire_all()
    job = (await db_session.execute(select(Job).where(Job.ext_id == "system", Job.ext_job_key == "dienste"))).scalar_one()
    assert job.enabled is False
    response = await client.put("/api/v1/extensions/system/settings", headers=headers,
                                json={"values": {"warn_services_enabled": True}})
    assert response.status_code == 200
    await db_session.refresh(job)
    assert (job.schedule, job.enabled) == ("*/5 * * * *", True)


@pytest.mark.asyncio
async def test_service_and_metric_jobs_keep_their_own_schedule(client, db_session, limit_api):
    from nodvard_deck.models import Job
    from sqlalchemy import select

    response = await client.put("/api/v1/extensions/system/settings", headers=limit_api.headers, json={"values": {
        "warn_interval_min": 6, "warn_metrics_enabled": True,
        "warn_disk_enabled": False, "warn_temp_enabled": False,
        "warn_services_interval_min": 5, "warn_services_enabled": True,
    }})
    assert response.status_code == 200, response.text
    db_session.expire_all()
    jobs = (await db_session.scalars(select(Job).where(Job.ext_id == "system"))).all()
    by_key = {job.ext_job_key: job for job in jobs}
    assert (by_key["warnung"].schedule, by_key["warnung"].enabled) == ("*/6 * * * *", True)
    assert (by_key["dienste"].schedule, by_key["dienste"].enabled) == ("*/5 * * * *", True)


@pytest.mark.asyncio
async def test_real_notification_center_suppresses_push_in_both_directions(
    db_session, limit_api, tmp_path, window_clock, dienste,
):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from nodvard_deck.services import settings as settings_service
    from sqlalchemy import select
    from test_services_notifications import _provide, _RecordingChannel
    from window_helpers import window

    host_id = limit_api.host.id
    ctx = FakeCtx(tmp_path, [_host(host_id, "heimserver")], {host_id: output()},
                  {"warn_services_by_host": {host_id: ["nginx.service"]}})
    ctx.notify = get_extension_runtime().loaded["system"].ctx.notify
    channel = _RecordingChannel("dienst-push")
    _provide(channel)

    async def window_on(enabled):
        await settings_service.set_global(db_session, "maintenance.windows", [window([host_id])] if enabled else [])
        await db_session.commit()

    await window_on(True)
    await dienste.run_dienste(ctx)
    assert channel.received == []
    await window_on(False)
    await dienste.run_dienste(ctx)
    assert [n.severity for n in channel.received] == [Severity.CRITICAL]
    await window_on(True)
    ctx.outputs[host_id] = output("active")
    await dienste.run_dienste(ctx)
    assert len(channel.received) == 1
    await window_on(False)
    await dienste.run_dienste(ctx)
    assert [n.severity for n in channel.received] == [Severity.CRITICAL, Severity.INFO]
    messages = (await db_session.execute(select(Notification).where(Notification.correlation_id == f"system-dienst:{host_id}:nginx.service"))).scalars().all()
    assert len(messages) == 4
    deliveries = (await db_session.execute(select(NotificationDelivery).where(
        NotificationDelivery.notification_id.in_([n.id for n in messages]),
        NotificationDelivery.channel_id == "dienst-push",
    ))).scalars().all()
    assert sorted(d.status for d in deliveries) == ["sent", "sent", "suppressed", "suppressed"]


@pytest.mark.asyncio
async def test_failed_push_channel_is_retried_on_the_next_check(db_session, limit_api, tmp_path, dienste):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from sqlalchemy import select
    from test_services_notifications import _provide, _RecordingChannel

    ctx = context(tmp_path)
    ctx.notify = get_extension_runtime().loaded["system"].ctx.notify
    channel = _RecordingChannel("dienst-push", fail=True)
    _provide(channel)
    await dienste.run_dienste(ctx)
    assert channel.received == []

    channel.fail = False
    await dienste.run_dienste(ctx)
    await dienste.run_dienste(ctx)
    assert [n.title for n in channel.received] == ["Dienst nginx.service auf heimserver läuft nicht"]

    ctx.outputs["h"] = output("active")
    channel.fail = True
    await dienste.run_dienste(ctx)
    assert len(channel.received) == 1
    channel.fail = False
    await dienste.run_dienste(ctx)
    await dienste.run_dienste(ctx)
    assert [n.title for n in channel.received] == [
        "Dienst nginx.service auf heimserver läuft nicht",
        "Dienst nginx.service auf heimserver läuft wieder",
    ]
    rows = (await db_session.scalars(select(Notification).where(
        Notification.correlation_id == "system-dienst:h:nginx.service",
    ))).all()
    assert len(rows) == 2
    for row in rows:
        deliveries = (await db_session.scalars(select(NotificationDelivery.status).where(
            NotificationDelivery.notification_id == row.id,
            NotificationDelivery.channel_id == "dienst-push",
        ))).all()
        assert sorted(deliveries) == ["failed", "sent"]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_preferences", [False, True])
async def test_push_retry_uses_the_current_failure_cause(db_session, limit_api, tmp_path, dienste, invalid_preferences):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification
    from nodvard_deck.services import notification_types, settings as settings_service
    from sqlalchemy import select
    from test_services_notifications import _provide, _RecordingChannel

    ctx = context(tmp_path)
    ctx.notify = get_extension_runtime().loaded["system"].ctx.notify
    channel = _RecordingChannel("dienst-push", fail=True)
    channel.uses_push_preferences = True
    _provide(channel)
    ctx.outputs["h"] = output("inactive", load="not-found", rc=1)
    assert (await dienste.run_dienste(ctx))["notified"] == 0
    if invalid_preferences:
        await settings_service.set_global(db_session, notification_types.SETTING_KEY, [])
        await db_session.commit()

    ctx.outputs["h"] = output("inactive", load="masked")
    channel.fail = False
    assert (await dienste.run_dienste(ctx))["notified"] == 1
    (notice,) = channel.received
    assert "ist maskiert" in notice.body
    stored = (await db_session.scalars(select(Notification).where(
        Notification.correlation_id == notice.correlation_id,
    ))).one()
    assert stored.body == notice.body
    assert (await dienste.run_dienste(ctx))["notified"] == 0


@pytest.mark.asyncio
async def test_recovery_is_recorded_after_a_failed_warning(db_session, limit_api, tmp_path, dienste):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification
    from sqlalchemy import select
    from test_services_notifications import _provide, _RecordingChannel

    ctx = context(tmp_path)
    ctx.notify = get_extension_runtime().loaded["system"].ctx.notify
    channel = _RecordingChannel("dienst-push", fail=True)
    _provide(channel)
    await dienste.run_dienste(ctx)
    await dienste.run_dienste(ctx)

    restarted = context(tmp_path, "active")
    restarted.notify = ctx.notify
    channel.fail = False
    await dienste.run_dienste(restarted)
    assert [n.title for n in channel.received] == ["Dienst nginx.service auf heimserver läuft wieder"]
    titles = (await db_session.scalars(select(Notification.title).where(
        Notification.correlation_id == "system-dienst:h:nginx.service",
    ))).all()
    assert sorted(titles) == ["Dienst nginx.service auf heimserver läuft nicht", "Dienst nginx.service auf heimserver läuft wieder"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("reading", "units", "expected"), [
    ("@@end\n", ["ssh.service"], "failed"),
    (output("active"), ["nginx.service"], "succeeded"),
    (output("active"), ["nginx.service", "ssh.service"], "succeeded"),
])
async def test_scheduler_records_whether_any_services_were_checked(
    db_session, tmp_path, dienste, reading, units, expected,
):
    from nodvard_deck.core.scheduler import SchedulerService
    from nodvard_deck.services import jobs

    ctx = context(tmp_path, warn_services_by_host={"h": units})
    ctx.outputs["h"] = reading
    spec = dienste.DiensteJobSpec(ctx, ctx._settings)
    job = await jobs.upsert_job(db_session, ext_id="system", ext_job_key=spec.id, name=spec.name,
                               kind="ext", schedule=spec.schedule, params={}, enabled=spec.enabled)
    await db_session.commit()
    scheduler = SchedulerService()
    scheduler.configure(tmp_path / "runs")
    run_id = await scheduler.trigger_now(job, spec.handler)
    run = await jobs.get_run(db_session, run_id)
    assert run.status == expected
    log = Path(run.output_ref).read_text(encoding="utf-8")
    if expected == "failed":
        assert run.error == "Kein ausgewählter Dienst konnte geprüft werden."
        assert run.error in log
    if "ssh.service" in units:
        assert "heimserver: Keine Messung für ssh.service" in log
    else:
        assert "Keine Messung" not in log
