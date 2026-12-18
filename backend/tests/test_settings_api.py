"""GET /settings, PUT /settings/{key} -- Gap-Fill fuer das Gate, siehe
api/v1/settings.py Modul-Docstring fuer die volle Begruendung."""

from __future__ import annotations

import pytest
from nodvard_deck.services.notification_types import defaults as push_defaults


async def _bootstrap_owner(client, username="owner1", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_unauthenticated_request_is_rejected(client):
    assert (await client.get("/api/v1/settings")).status_code == 401


@pytest.mark.asyncio
async def test_list_settings_returns_defaults_when_unset(client):
    token = await _bootstrap_owner(client)
    r = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert r.status_code == 200
    by_key = {row["key"]: row["value"] for row in r.json()}
    assert by_key == {
        "autonomy.mode": "propose", "autonomy.max_risk": "low",
        "security.deny_patterns": [], "maintenance.windows": [],
        # Vorgaben aus der Umgebung: Europe/Berlin ohne NODVARD_DECK_TIMEZONE/TZ, 90 Tage.
        "system.timezone": "Europe/Berlin", "audit.retention_days": 90,
        # Job-Verlauf: 30 Tage.
        "jobs.run_retention_days": 30,
        # Meldungen: 90 Tage.
        "notifications.retention_days": 90,
        "notifications.push_types": push_defaults(),
        # Erreichbarkeitspruefung: an, alle 2 Minuten.
        "hosts.reboots.enabled": True, "hosts.reboots.severity": "warning",
        "hosts.reachability.enabled": True, "hosts.reachability.interval_minutes": 2,
        "hosts.reachability.ping_enabled": True, "hosts.reachability.loss_percent": 25,
        "hosts.metrics_alerts.enabled": True, "hosts.metrics_alerts.timeout_minutes": 5,
        # Nach Updates suchen: an, nur fertige Versionen.
        "system.update_check.enabled": True, "system.update_check.channel": "stable",
        "system.update_check.auto_security": False,
        # Neue Server-Schluessel bestaetigen: die Test-Einstellungen legen die Umgebungsvariable auf aus fest.
        "ssh.confirm_new_host_keys": False,
        # Vertrauenswuerdige Proxys: keine, wie vor der Einstellung.
        "system.trusted_proxies": [],
    }


@pytest.mark.asyncio
async def test_put_and_get_roundtrip(client):
    token = await _bootstrap_owner(client)
    put = await client.put(
        "/api/v1/settings/autonomy.mode", json={"value": "full", "current_password": "correct-horse-battery"}, headers=_auth_header(token)
    )
    assert put.status_code == 200
    assert put.json() == {"key": "autonomy.mode", "value": "full"}

    listed = await client.get("/api/v1/settings", headers=_auth_header(token))
    by_key = {row["key"]: row["value"] for row in listed.json()}
    assert by_key["autonomy.mode"] == "full"


@pytest.mark.asyncio
async def test_push_preferences_and_security_updates_roundtrip(client):
    token = await _bootstrap_owner(client)
    preferences = push_defaults()
    preferences["host.down"] = {"enabled": False, "priority": "high"}
    values = {
        "notifications.push_types": preferences,
        "system.update_check.auto_security": True,
    }
    for key, value in values.items():
        response = await client.put(
            f"/api/v1/settings/{key}",
            json={"value": value, "current_password": "correct-horse-battery"},
            headers=_auth_header(token),
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"key": key, "value": value}

    listed = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert listed.status_code == 200, listed.text
    by_key = {row["key"]: row["value"] for row in listed.json()}
    for key, value in values.items():
        assert by_key[key] == value


async def test_dock_accepts_saved_push_preferences_outside_its_catalog(client, test_settings, db_session, monkeypatch):
    from nodvard_deck.services import settings as store

    monkeypatch.setattr(test_settings, "edition", "dock")
    key = "notifications.push_types"
    saved = {
        "deck.update_result": {"enabled": False, "priority": "low"},
        "removed.module_event": {"enabled": True, "priority": None},
    }
    await store.set_global(db_session, key, saved)
    await db_session.commit()
    headers = _auth_header(await _bootstrap_owner(client))
    catalog = await client.get("/api/v1/settings/notification-types", headers=headers)
    assert catalog.status_code == 200
    assert saved.keys().isdisjoint(item["id"] for item in catalog.json())
    read = await client.get("/api/v1/settings", headers=headers)
    assert read.status_code == 200, read.text
    preferences = next(row["value"] for row in read.json() if row["key"] == key)
    assert {name: preferences[name] for name in saved} == saved
    preferences["host.down"] = {"enabled": False, "priority": "high"}
    url = f"/api/v1/settings/{key}"
    proof = {"current_password": "correct-horse-battery"}
    written = await client.put(url, json={"value": preferences, **proof}, headers=headers)
    assert written.status_code == 200, written.text
    assert written.json()["value"] == preferences
    reread = await client.get("/api/v1/settings", headers=headers)
    assert next(row["value"] for row in reread.json() if row["key"] == key) == preferences

    invalid = {**preferences, "unknown.event": {"enabled": True}}
    response = await client.put(url, json={"value": invalid, **proof}, headers=headers)
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_put_rejects_invalid_autonomy_mode(client):
    token = await _bootstrap_owner(client)
    r = await client.put(
        "/api/v1/settings/autonomy.mode", json={"value": "yolo"}, headers=_auth_header(token)
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_put_rejects_wrong_type(client):
    token = await _bootstrap_owner(client)
    r = await client.put(
        "/api/v1/settings/security.deny_patterns", json={"value": "not-a-list"}, headers=_auth_header(token)
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_put_rejects_non_string_list_items(client):
    token = await _bootstrap_owner(client)
    r = await client.put(
        "/api/v1/settings/security.deny_patterns", json={"value": [123]}, headers=_auth_header(token)
    )
    assert r.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("pattern", ["[", "(", "*", r"\q", "test{4294967296}"])
async def test_invalid_deny_pattern_keeps_saved_patterns(client, pattern):
    token = await _bootstrap_owner(client)
    headers = _auth_header(token)
    url = "/api/v1/settings/security.deny_patterns"
    confirmation = {"current_password": "correct-horse-battery"}
    saved = [r"systemctl\s+restart\s+database"]
    response = await client.put(url, json={**confirmation, "value": saved}, headers=headers)
    assert response.status_code == 200, response.text

    response = await client.put(url, json={**confirmation, "value": ["uptime", pattern]}, headers=headers)
    assert response.status_code == 422, response.text
    assert "security.deny_patterns" in response.json()["detail"]
    assert "2" in response.json()["detail"]
    listed = await client.get("/api/v1/settings", headers=headers)
    assert {row["key"]: row["value"] for row in listed.json()}["security.deny_patterns"] == saved


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "invalid", "valid"), [
    ("security.deny_patterns", ["(?<name>shutdown)"], ["(?P<name>shutdown)"]),
    ("maintenance.windows",
     [{"cron": "0 3 * * *", "duration_minutes": 10**14}],
     [{"cron": "0 3 * * *", "duration_minutes": 60}]),
])
async def test_settings_validate_before_saving(client, key, invalid, valid):
    headers = _auth_header(await _bootstrap_owner(client))
    url = f"/api/v1/settings/{key}"
    confirmation = {"current_password": "correct-horse-battery"}
    rejected = await client.put(url, json={**confirmation, "value": invalid}, headers=headers)
    assert rejected.status_code == 422, rejected.text
    listed = await client.get("/api/v1/settings", headers=headers)
    assert listed.status_code == 200, listed.text
    assert {row["key"]: row["value"] for row in listed.json()}[key] == []

    saved = await client.put(url, json={**confirmation, "value": valid}, headers=headers)
    assert saved.status_code == 200, saved.text
    listed = await client.get("/api/v1/settings", headers=headers)
    assert listed.status_code == 200, listed.text
    assert {row["key"]: row["value"] for row in listed.json()}[key] == valid


@pytest.mark.asyncio
async def test_put_maintenance_windows_roundtrip(client):
    token = await _bootstrap_owner(client)
    windows = [{"cron": "45 3 * * *", "duration_minutes": 60, "host_ids": "all"}]
    put = await client.put(
        "/api/v1/settings/maintenance.windows", json={"value": windows}, headers=_auth_header(token)
    )
    assert put.status_code == 200
    assert put.json()["value"] == windows

    listed = await client.get("/api/v1/settings", headers=_auth_header(token))
    by_key = {row["key"]: row["value"] for row in listed.json()}
    assert by_key["maintenance.windows"] == windows


@pytest.mark.asyncio
async def test_put_maintenance_windows_rejects_invalid_cron(client):
    token = await _bootstrap_owner(client)
    r = await client.put(
        "/api/v1/settings/maintenance.windows",
        json={"value": [{"cron": "not-a-cron", "duration_minutes": 60}]},
        headers=_auth_header(token),
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_put_maintenance_windows_rejects_missing_duration(client):
    token = await _bootstrap_owner(client)
    r = await client.put(
        "/api/v1/settings/maintenance.windows",
        json={"value": [{"cron": "0 3 * * *"}]},
        headers=_auth_header(token),
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_put_maintenance_windows_rejects_unrepresentable_duration(client):
    headers = _auth_header(await _bootstrap_owner(client))
    response = await client.put(
        "/api/v1/settings/maintenance.windows",
        headers=headers,
        json={"value": [{"cron": "0 2 * * 0", "duration_minutes": 10**14}]},
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_put_unknown_key_is_rejected(client):
    token = await _bootstrap_owner(client)
    r = await client.put(
        "/api/v1/settings/not.a.managed.key", json={"value": "x"}, headers=_auth_header(token)
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_settings_require_settings_write_permission(client, db_session):
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    await _bootstrap_owner(client)
    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username="viewer1", password_hash=security.hash_password("whatever123"), is_active=True)
    user.roles.append(roles["viewer"])
    db_session.add(user)
    await db_session.flush()

    login = await client.post("/api/v1/auth/login", json={"username": "viewer1", "password": "whatever123"})
    token = login.json()["access_token"]

    assert (await client.get("/api/v1/settings", headers=_auth_header(token))).status_code == 403
    assert (
        await client.put(
            "/api/v1/settings/autonomy.mode", json={"value": "full"}, headers=_auth_header(token)
        )
    ).status_code == 403


@pytest.mark.asyncio
async def test_list_settings_survives_saved_branding(client):
    """Branding legt rohe Werte in dieselbe Tabelle -- GET /settings lief danach auf 500."""
    token = await _bootstrap_owner(client)
    branding = (await client.get("/api/v1/branding")).json()
    assert (await client.put("/api/v1/branding", json={**branding, "product_name": "Muster"}, headers=_auth_header(token))).status_code == 200
    r = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert r.status_code == 200, r.text
    assert {row["key"] for row in r.json()} == {
        "autonomy.mode", "autonomy.max_risk", "security.deny_patterns", "maintenance.windows",
        "system.timezone", "audit.retention_days", "jobs.run_retention_days", "notifications.retention_days",
        "hosts.reboots.enabled", "hosts.reboots.severity",
        "hosts.reachability.enabled", "hosts.reachability.interval_minutes",
        "hosts.reachability.ping_enabled", "hosts.reachability.loss_percent",
        "hosts.metrics_alerts.enabled", "hosts.metrics_alerts.timeout_minutes",
        "system.update_check.enabled", "system.update_check.channel", "system.update_check.auto_security",
        "ssh.confirm_new_host_keys", "system.trusted_proxies", "notifications.push_types",
    }


def test_gate_errors_are_never_blank():
    import asyncio
    import re

    from nodvard_deck.core.gate import describe_error

    cases = [
        (asyncio.TimeoutError(), "Zeitüberschreitung. Der Befehl hat zu lange gebraucht."),
        (ConnectionResetError(), "Die Anfrage ist fehlgeschlagen."),
        (RuntimeError("kaputt"), "Die Anfrage ist fehlgeschlagen."),
        (KeyError(), "Die Anfrage ist fehlgeschlagen."),
    ]
    for error, message in cases:
        detail = describe_error(error)
        assert re.fullmatch(re.escape(message) + r" Fehlerkennung: [0-9a-f]{32}\.", detail)
        assert "kaputt" not in detail


@pytest.mark.asyncio
async def test_audit_can_hide_automatic_entries(client, db_session):
    from nodvard_deck.services import audit as audit_service

    token = await _bootstrap_owner(client)
    for action in ("secret.used", "secret.used", "login.succeeded"):
        await audit_service.log(db_session, actor_type="extension", actor_id="proxmox", action=action, outcome="success")
    await db_session.flush()
    r = await client.get("/api/v1/audit?exclude_action=secret.used", headers=_auth_header(token))
    assert r.status_code == 200, r.text
    assert "secret.used" not in {e["action"] for e in r.json()}
    assert "login.succeeded" in {e["action"] for e in r.json()}


@pytest.mark.asyncio
async def test_put_maintenance_windows_accepts_seven_as_sunday(client):
    token = await _bootstrap_owner(client)
    windows = [{"cron": "0 3 * * 7", "duration_minutes": 60, "host_ids": "all"}]
    r = await client.put(
        "/api/v1/settings/maintenance.windows", json={"value": windows}, headers=_auth_header(token)
    )
    assert r.status_code == 200
    assert r.json()["value"] == windows


@pytest.mark.asyncio
async def test_put_maintenance_windows_rejects_weekday_eight(client):
    token = await _bootstrap_owner(client)
    r = await client.put(
        "/api/v1/settings/maintenance.windows",
        json={"value": [{"cron": "0 3 * * 8", "duration_minutes": 60}]},
        headers=_auth_header(token),
    )
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# system.timezone und audit.retention_days
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_put_timezone_roundtrip_and_moves_jobs(client, db_session):
    from nodvard_deck.core.scheduler import get_scheduler_service
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.services import jobs as jobs_service

    token = await _bootstrap_owner(client)
    get_scheduler_service().start()

    async def handler(**_):
        return "ok"

    job = await jobs_service.upsert_job(
        db_session, ext_id="shield", ext_job_key="defender-briefing", name="Briefing", kind="ext",
        schedule="0 7 * * *", params={}, enabled=True,
    )
    get_extension_runtime().scheduler.register("shield", "defender-briefing", handler)
    await get_scheduler_service().schedule(job, handler)
    await db_session.refresh(job)
    before = job.next_run_at

    put = await client.put(
        "/api/v1/settings/system.timezone", json={"value": "Asia/Tokyo"}, headers=_auth_header(token)
    )
    assert put.status_code == 200, put.text
    assert put.json() == {"key": "system.timezone", "value": "Asia/Tokyo"}

    listed = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in listed.json()}["system.timezone"] == "Asia/Tokyo"
    await db_session.refresh(job)
    assert job.timezone == "Asia/Tokyo"
    assert job.next_run_at != before
    jobs = (await client.get("/api/v1/jobs", headers=_auth_header(token))).json()
    assert [j["timezone"] for j in jobs if j["id"] == job.id] == ["Asia/Tokyo"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["Mitteleuropa/Nirgendwo", "", "europe/berlin", 5, None, ["Europe/Berlin"]])
async def test_put_timezone_rejects_invalid_zone_with_422(client, bad):
    token = await _bootstrap_owner(client)
    r = await client.put("/api/v1/settings/system.timezone", json={"value": bad}, headers=_auth_header(token))
    assert r.status_code == 422
    listed = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {row["key"]: row["value"] for row in listed.json()}["system.timezone"] == "Europe/Berlin"


@pytest.mark.asyncio
async def test_timezone_default_comes_from_the_environment(client, test_settings, monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    test_settings.timezone = None
    monkeypatch.setattr("nodvard_deck.config._settings", test_settings)
    token = await _bootstrap_owner(client)
    listed = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {row["key"]: row["value"] for row in listed.json()}["system.timezone"] == "America/New_York"


@pytest.mark.asyncio
async def test_put_retention_roundtrip_overrides_environment_value(client, test_settings):
    test_settings.audit_retention_days = 45
    token = await _bootstrap_owner(client)
    before = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in before.json()}["audit.retention_days"] == 45

    put = await client.put("/api/v1/settings/audit.retention_days", json={"value": 365}, headers=_auth_header(token))
    assert put.status_code == 200, put.text
    assert put.json() == {"key": "audit.retention_days", "value": 365}
    after = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in after.json()}["audit.retention_days"] == 365


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, 6, -1, 3651, 100000, "90", 90.5, True, None])
async def test_put_retention_rejects_values_outside_the_limits_with_422(client, bad):
    token = await _bootstrap_owner(client)
    r = await client.put("/api/v1/settings/audit.retention_days", json={"value": bad}, headers=_auth_header(token))
    assert r.status_code == 422, (bad, r.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("good", [7, 3650])
async def test_put_retention_accepts_both_limits(client, good):
    token = await _bootstrap_owner(client)
    r = await client.put("/api/v1/settings/audit.retention_days", json={"value": good}, headers=_auth_header(token))
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_put_job_run_retention_roundtrip(client):
    token = await _bootstrap_owner(client)
    before = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in before.json()}["jobs.run_retention_days"] == 30

    put = await client.put("/api/v1/settings/jobs.run_retention_days", json={"value": 120}, headers=_auth_header(token))
    assert put.status_code == 200, put.text
    assert put.json() == {"key": "jobs.run_retention_days", "value": 120}
    after = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in after.json()}["jobs.run_retention_days"] == 120


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -1, 3651, 100000, "30", 30.5, True, False, None, [30]])
async def test_put_job_run_retention_rejects_invalid_values_with_422(client, bad):
    token = await _bootstrap_owner(client)
    r = await client.put("/api/v1/settings/jobs.run_retention_days", json={"value": bad}, headers=_auth_header(token))
    assert r.status_code == 422, (bad, r.text)
    after = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in after.json()}["jobs.run_retention_days"] == 30  # nichts gespeichert


@pytest.mark.asyncio
@pytest.mark.parametrize("good", [1, 3650])
async def test_put_job_run_retention_accepts_both_limits(client, good):
    token = await _bootstrap_owner(client)
    r = await client.put("/api/v1/settings/jobs.run_retention_days", json={"value": good}, headers=_auth_header(token))
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_changing_job_run_retention_is_written_to_the_audit_log(client):
    token = await _bootstrap_owner(client)
    await client.put("/api/v1/settings/jobs.run_retention_days", json={"value": 14}, headers=_auth_header(token))
    await client.put("/api/v1/settings/jobs.run_retention_days", json={"value": 60}, headers=_auth_header(token))
    await client.put("/api/v1/settings/jobs.run_retention_days", json={"value": 0}, headers=_auth_header(token))  # 422
    entries = (await client.get("/api/v1/audit?action=system.settings.changed", headers=_auth_header(token))).json()
    details = [e["detail"] for e in entries if e["target_id"] == "jobs.run_retention_days"]
    assert sorted((d["old"], d["new"]) for d in details) == [(14, 60), (30, 14)]
    assert all(d["key"] == "jobs.run_retention_days" for d in details)
    assert all(e["outcome"] == "success" and e["target_type"] == "setting" for e in entries)


@pytest.mark.asyncio
async def test_put_notification_retention_roundtrip(client):
    token = await _bootstrap_owner(client)
    before = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in before.json()}["notifications.retention_days"] == 90

    put = await client.put("/api/v1/settings/notifications.retention_days", json={"value": 365}, headers=_auth_header(token))
    assert put.status_code == 200, put.text
    assert put.json() == {"key": "notifications.retention_days", "value": 365}
    after = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in after.json()}["notifications.retention_days"] == 365


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -1, 3651, 100000, "90", 90.5, True, False, None, [90]])
async def test_put_notification_retention_rejects_invalid_values_with_422(client, bad):
    token = await _bootstrap_owner(client)
    r = await client.put("/api/v1/settings/notifications.retention_days", json={"value": bad}, headers=_auth_header(token))
    assert r.status_code == 422, (bad, r.text)
    assert "notifications.retention_days" in r.json()["detail"]
    after = await client.get("/api/v1/settings", headers=_auth_header(token))
    assert {r["key"]: r["value"] for r in after.json()}["notifications.retention_days"] == 90  # nichts gespeichert


@pytest.mark.asyncio
async def test_put_notification_retention_range_error_is_a_german_sentence(client):
    token = await _bootstrap_owner(client)
    r = await client.put("/api/v1/settings/notifications.retention_days", json={"value": 0}, headers=_auth_header(token))
    assert r.status_code == 422
    assert r.json()["detail"] == "notifications.retention_days muss zwischen 1 und 3650 Tagen liegen."


@pytest.mark.asyncio
@pytest.mark.parametrize("good", [1, 3650])
async def test_put_notification_retention_accepts_both_limits(client, good):
    token = await _bootstrap_owner(client)
    r = await client.put("/api/v1/settings/notifications.retention_days", json={"value": good}, headers=_auth_header(token))
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_changing_notification_retention_is_written_to_the_audit_log(client):
    token = await _bootstrap_owner(client)
    await client.put("/api/v1/settings/notifications.retention_days", json={"value": 30}, headers=_auth_header(token))
    await client.put("/api/v1/settings/notifications.retention_days", json={"value": 180}, headers=_auth_header(token))
    await client.put("/api/v1/settings/notifications.retention_days", json={"value": 0}, headers=_auth_header(token))  # 422
    entries = (await client.get("/api/v1/audit?action=system.settings.changed", headers=_auth_header(token))).json()
    details = [e["detail"] for e in entries if e["target_id"] == "notifications.retention_days"]
    assert sorted((d["old"], d["new"]) for d in details) == [(30, 180), (90, 30)]
    assert all(d["key"] == "notifications.retention_days" for d in details)
    assert all(e["outcome"] == "success" and e["target_type"] == "setting" for e in entries)


@pytest.mark.asyncio
async def test_changing_system_settings_is_written_to_the_audit_log(client):
    token = await _bootstrap_owner(client)
    await client.put("/api/v1/settings/audit.retention_days", json={"value": 30}, headers=_auth_header(token))
    await client.put("/api/v1/settings/system.timezone", json={"value": "UTC"}, headers=_auth_header(token))
    entries = (await client.get("/api/v1/audit?action=system.settings.changed", headers=_auth_header(token))).json()
    by_key = {e["target_id"]: e["detail"] for e in entries}
    assert by_key["audit.retention_days"]["old"] == 90 and by_key["audit.retention_days"]["new"] == 30
    assert by_key["system.timezone"]["old"] == "Europe/Berlin" and by_key["system.timezone"]["new"] == "UTC"


@pytest.mark.asyncio
async def test_system_settings_keep_the_settings_write_permission(client, db_session):
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    await _bootstrap_owner(client)
    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username="viewer2", password_hash=security.hash_password("whatever123"), is_active=True)
    user.roles.append(roles["viewer"])
    db_session.add(user)
    await db_session.flush()
    login = await client.post("/api/v1/auth/login", json={"username": "viewer2", "password": "whatever123"})
    token = login.json()["access_token"]
    for key, value in (
        ("system.timezone", "UTC"), ("audit.retention_days", 30), ("jobs.run_retention_days", 10),
        ("notifications.retention_days", 10),
    ):
        r = await client.put(f"/api/v1/settings/{key}", json={"value": value}, headers=_auth_header(token))
        assert r.status_code == 403
