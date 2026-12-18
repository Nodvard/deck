"""Tests für `services.secret_expiry`."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from nodvard_deck import config
from nodvard_deck.config import Settings
from nodvard_deck.core import vault
from nodvard_deck.core.scheduler import (
    CORE_SCHEDULER_EXT_ID,
    get_scheduler_service,
    register_core_jobs,
)
from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
from nodvard_deck.models import Host, HostCredential, Notification, Secret
from nodvard_deck.services import jobs as jobs_service
from nodvard_deck.services import notifications as notifications_service
from nodvard_deck.services import secret_expiry
from nodvard_deck.services import settings as settings_service

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 10, 12, 6, 7, tzinfo=UTC)  # 08:07 in Berlin, wann der Job läuft


@pytest.fixture(autouse=True)
async def _berlin(db_session):
    await settings_service.set_global(db_session, "system.timezone", "Europe/Berlin")
    await db_session.commit()


def _keyring() -> vault.Keyring:
    from cryptography.fernet import Fernet

    return {1: Fernet.generate_key()}


async def _secret(db_session, label="proxmox-token", *, expires_at, owner=None, description="") -> Secret:
    secret = await vault.create_secret(
        db_session, _keyring(), label=label, kind="api_token", plaintext="tok_geheim",
        description=description, owner_ext_id=owner, expires_at=expires_at,
    )
    await db_session.commit()
    return secret


async def _notes(db_session) -> list[Notification]:
    db_session.expire_all()
    return list((await db_session.execute(select(Notification).order_by(Notification.ts))).scalars().all())


def _day(n: int, hour: int = 12) -> datetime:
    """n Tage nach heute (Berliner Kalender) zur Berliner Uhrzeit `hour`, in UTC."""
    local = NOW.astimezone(BERLIN)
    return (datetime(local.year, local.month, local.day, hour, tzinfo=BERLIN) + timedelta(days=n)).astimezone(UTC)


@pytest.mark.parametrize("days", [14, 3, -1])
async def test_expiry_delivery_contains_no_vault_details(db_session, monkeypatch, days):
    secret = await _secret(db_session, "interner-zugang", expires_at=_day(days), owner="internes-modul", description="interne-beschreibung")
    sent = []
    deliver = notifications_service.deliver

    async def capture(session, **kwargs):
        sent.append(kwargs)
        return await deliver(session, **kwargs)

    monkeypatch.setattr(notifications_service, "deliver", capture)
    assert (await secret_expiry.run_check(now=NOW))["sent"] == 1
    assert len(sent) == 1
    shown = str(sent[0])
    for hidden in (secret.label, secret.description, secret.owner_ext_id, secret.id,
                   secret.expires_at.isoformat(), secret.expires_at.astimezone(BERLIN).strftime("%d.%m.%Y"),
                   "14 Tagen", "3 Tagen"):
        assert hidden not in shown
    assert sent[0]["payload"]["path"] == "/settings/vault"
    assert "Tresor" in sent[0]["body"]


def test_stages_count_calendar_days_in_the_dashboard_zone():
    assert secret_expiry.stage_for(_day(15), NOW, BERLIN) is None
    assert secret_expiry.stage_for(_day(14, hour=23), NOW, BERLIN) is secret_expiry.SOON
    assert secret_expiry.stage_for(_day(4), NOW, BERLIN) is secret_expiry.SOON
    assert secret_expiry.stage_for(_day(3, hour=0), NOW, BERLIN) is secret_expiry.DUE
    assert secret_expiry.stage_for(_day(0, hour=23), NOW, BERLIN) is secret_expiry.DUE  # heute, noch nicht vorbei
    assert secret_expiry.stage_for(NOW, NOW, BERLIN) is secret_expiry.EXPIRED
    assert secret_expiry.stage_for(NOW - timedelta(days=40), NOW, BERLIN) is secret_expiry.EXPIRED
    # 00:30 Berliner Zeit am 15. Tag ist in UTC noch der 14.: es zählt der Berliner Kalender.
    late = _day(15, hour=0) + timedelta(minutes=30)
    assert late.astimezone(UTC).date() < late.astimezone(BERLIN).date()
    assert secret_expiry.stage_for(late, NOW, BERLIN) is None


@pytest.mark.parametrize("stage,title", [
    (secret_expiry.SOON, "Zugang läuft bald ab"),
    (secret_expiry.DUE, "Zugang läuft bald ab"),
    (secret_expiry.EXPIRED, "Zugang abgelaufen"),
])
def test_message_points_to_the_vault_without_entry_details(stage, title):
    assert secret_expiry.message(stage) == (
        title, "Bitte den Ablauf der Zugänge im Tresor prüfen und betroffene Zugänge ersetzen.",
    )


@pytest.mark.asyncio
async def test_each_stage_comes_once_and_far_or_missing_dates_stay_quiet(db_session):
    secret = await _secret(db_session, expires_at=_day(20))
    await _secret(db_session, "ohne-datum", expires_at=None)
    await _secret(db_session, "weit-weg", expires_at=_day(200))

    assert await secret_expiry.run_check(now=NOW) == {"checked": 0, "sent": 0, "failed": 0}
    assert await _notes(db_session) == []

    for day, expected in ((5, 0), (6, 1), (7, 1), (16, 1), (17, 2), (20, 2), (21, 3), (60, 3)):
        await secret_expiry.run_check(now=NOW + timedelta(days=day))
        await secret_expiry.run_check(now=NOW + timedelta(days=day, hours=2))  # zweiter Lauf am selben Tag
        assert len(await _notes(db_session)) == expected, day

    notes = await _notes(db_session)
    assert [(n.severity, n.title) for n in notes] == [
        ("info", "Zugang läuft bald ab"),
        ("warning", "Zugang läuft bald ab"),
        ("warning", "Zugang abgelaufen"),
    ]
    assert all(n.body == "Bitte den Ablauf der Zugänge im Tresor prüfen und betroffene Zugänge ersetzen." for n in notes)
    assert [n.payload["tags"] for n in notes] == [["key"], ["warning", "key"], ["warning", "key"]]
    assert [n.payload["notification_type"] for n in notes] == ["secret.soon", "secret.due", "secret.expired"]
    assert all(n.source_ext_id is None for n in notes)

    await db_session.refresh(secret)
    assert secret.secret_metadata["expiry_notice"] == {"for": secret.expires_at.isoformat(), "stage": "expired"}


@pytest.mark.asyncio
async def test_a_missed_window_sends_only_the_most_urgent_stage(db_session):
    await _secret(db_session, expires_at=_day(2))

    assert (await secret_expiry.run_check(now=NOW))["sent"] == 1
    assert [n.severity for n in await _notes(db_session)] == ["warning"]  # keine nachgeholte 14-Tage-Meldung

    await secret_expiry.run_check(now=NOW + timedelta(days=3))
    assert [n.title for n in await _notes(db_session)][-1] == "Zugang abgelaufen"
    assert len(await _notes(db_session)) == 2


@pytest.mark.asyncio
async def test_a_new_expiry_date_starts_the_reminders_again(db_session):
    secret = await _secret(db_session, expires_at=_day(-1))
    await secret_expiry.run_check(now=NOW)
    assert len(await _notes(db_session)) == 1

    # Token erneuert, neues Datum eingetragen: erst still, dann wieder 14 Tage vorher.
    await db_session.refresh(secret)
    secret.expires_at = _day(30)
    await db_session.commit()
    await secret_expiry.run_check(now=NOW)
    assert len(await _notes(db_session)) == 1
    await secret_expiry.run_check(now=NOW + timedelta(days=16))
    notes = await _notes(db_session)
    assert len(notes) == 2 and notes[-1].severity == "info" and notes[-1].title == "Zugang läuft bald ab"

    await db_session.refresh(secret)
    assert secret.secret_metadata["expiry_notice"]["stage"] == "soon"


@pytest.mark.asyncio
async def test_other_metadata_of_the_secret_stays(db_session):
    secret = await _secret(db_session, expires_at=_day(1))
    secret.secret_metadata = {"fingerprint": "SHA256:abc"}
    await db_session.commit()

    await secret_expiry.run_check(now=NOW)

    await db_session.refresh(secret)
    assert secret.secret_metadata["fingerprint"] == "SHA256:abc"
    assert secret.secret_metadata["expiry_notice"]["stage"] == "due"


async def _bound_secrets(db_session, monkeypatch):
    from types import SimpleNamespace

    runtime = get_extension_runtime()
    monkeypatch.setitem(runtime.discovered, "proxmox", SimpleNamespace(manifest=SimpleNamespace(name="Proxmox Modul")))
    await _secret(db_session, "modul-token", expires_at=_day(1), owner="proxmox", description="Beschreibung-eins")
    await _secret(db_session, "altes-modul-token", expires_at=_day(1, hour=12), owner="gibt-es-nicht")
    one = await _secret(db_session, "server-schluessel", expires_at=_day(1, hour=13), description="Beschreibung-zwei")
    shared = await _secret(db_session, "geteilter-schluessel", expires_at=_day(-1, hour=14))
    await _secret(db_session, "frei", expires_at=_day(1, hour=15))
    hosts = [
        Host(name="zeta-intern", display_name="", address="203.0.113.10"),
        Host(name="b-intern", display_name="Alpha-Anzeige", address="203.0.113.11"),
    ]
    db_session.add_all(hosts)
    await db_session.flush()
    db_session.add_all([
        HostCredential(host_id=hosts[0].id, kind="ssh_key", username="admin", secret_id=one.id),
        HostCredential(host_id=hosts[0].id, kind="ssh_key", username="admin", secret_id=shared.id),
        HostCredential(host_id=hosts[1].id, kind="ssh_key", username="admin", secret_id=shared.id),
    ])
    await db_session.commit()
    return [str(h.id) for h in hosts]


@pytest.mark.asyncio
async def test_the_notice_leaves_out_the_entry_and_the_date(db_session, monkeypatch):
    await _bound_secrets(db_session, monkeypatch)

    await secret_expiry.run_check(now=NOW)

    notes = await _notes(db_session)
    assert len(notes) == 5
    assert sorted(n.title for n in notes) == ["Zugang abgelaufen", *["Zugang läuft bald ab"] * 4]
    for note in notes:
        assert note.body == "Bitte den Ablauf der Zugänge im Tresor prüfen und betroffene Zugänge ersetzen."
        for hidden in ("modul-token", "server-schluessel", "geteilter-schluessel", "frei", "11.10.2026", "13.10.2026"):
            assert hidden not in f"{note.title} {note.body} {note.payload}"


@pytest.mark.asyncio
async def test_the_notice_leaves_out_the_description(db_session, monkeypatch):
    await _bound_secrets(db_session, monkeypatch)

    await secret_expiry.run_check(now=NOW)

    for note in await _notes(db_session):
        assert "Beschreibung" not in f"{note.title} {note.body} {note.payload}"


@pytest.mark.asyncio
async def test_the_notice_does_not_say_what_the_entry_belongs_to(db_session, monkeypatch):
    host_ids = await _bound_secrets(db_session, monkeypatch)

    await secret_expiry.run_check(now=NOW)

    notes = await _notes(db_session)
    assert len(notes) == 5
    for note in notes:
        shown = f"{note.title} {note.body} {note.payload}"
        for hidden in ("Proxmox Modul", "proxmox\"", "gibt-es-nicht", "zeta-intern", "Alpha-Anzeige", "Gehört", "Server", *host_ids):
            assert hidden not in shown, (note.title, hidden)


@pytest.mark.asyncio
async def test_the_notice_links_to_the_vault_page(db_session, monkeypatch):
    await _bound_secrets(db_session, monkeypatch)

    await secret_expiry.run_check(now=NOW)

    assert {n.payload.get("path") for n in await _notes(db_session)} == {"/settings/vault"}


@pytest.fixture
async def notice_accounts(client):
    password = "correct-horse-battery"

    async def login(username: str, secret: str) -> dict:
        r = await client.post("/api/v1/auth/login", json={"username": username, "password": secret})
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    await client.post(
        "/api/v1/auth/bootstrap", json={"username": "owner1", "password": password, "setup_code": "TEST-CODE-2345"}
    )
    owner = await login("owner1", password)
    roles = {r["name"]: r["id"] for r in (await client.get("/api/v1/roles", headers=owner)).json()}
    created = await client.post(
        "/api/v1/users",
        json={"username": "leser", "password": password, "role_ids": [roles["viewer"]], "current_password": password},
        headers=owner,
    )
    assert created.status_code in (200, 201), created.text
    return owner, await login("leser", password)


@pytest.fixture
def viewer_headers(notice_accounts):
    return notice_accounts[1]


@pytest.mark.asyncio
async def test_a_viewer_reads_no_vault_details(client, db_session, monkeypatch, viewer_headers):
    await _bound_secrets(db_session, monkeypatch)
    await secret_expiry.run_check(now=NOW)

    response = await client.get("/api/v1/notifications", headers=viewer_headers)

    assert response.status_code == 200, response.text
    text = response.text
    assert len(response.json()) == 5 and "Tresor" in text
    for hidden in ("modul-token", "13.10.2026", "Beschreibung", "Proxmox Modul", "zeta-intern", "Alpha-Anzeige", "Gehört", "/settings/hosts", "/settings/extensions"):
        assert hidden not in text, hidden


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["secret.soon", "secret.due", "secret.expired"])
@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize("typed", [False, True])
async def test_a_viewer_cannot_read_details_in_old_notices(client, db_session, viewer_headers, kind, read, typed):
    assert (await client.get("/api/v1/secrets", headers=viewer_headers)).status_code == 403
    notes = []
    for path in (None, "/settings/vault", "/settings/extensions/proxmox", "/settings/hosts/old-host-id"):
        payload = {"tags": ["key"] if kind == "secret.soon" else ["warning", "key"], "secret_id": "alter-zugang"}
        if typed:
            payload["notification_type"] = kind
        if path is not None:
            payload["path"] = path
        note = Notification(
            title="Zugang abgelaufen: alter-zugang" if kind == "secret.expired" else "Zugang läuft bald ab: alter-zugang",
            body=(
                "„alter-zugang“ (Interne Beschreibung) läuft morgen ab (am 13.10.2026). "
                "Bitte vorher einen neuen Zugang erzeugen und im Dashboard ersetzen. "
                "Gehört zum Modul „Proxmox Modul“. Zugang für den Server „interner-server“."
            ),
            payload=payload, read_at=NOW if read else None,
        )
        db_session.add(note)
        notes.append(note)
    await db_session.commit()

    response = await client.get("/api/v1/notifications", headers=viewer_headers, params={"unread": not read})
    assert response.status_code == 200, response.text
    listed = {n["id"]: n for n in response.json()}
    assert set(listed) == {n.id for n in notes}
    for note in notes:
        detail = await client.get(f"/api/v1/notifications/{note.id}", headers=viewer_headers)
        assert detail.status_code == 200, detail.text
        assert detail.json() == listed[note.id]
        shown = detail.json()
        assert shown["title"] == ("Zugang abgelaufen" if kind == "secret.expired" else "Zugang läuft bald ab")
        assert (shown["read_at"] is not None) == read
        assert shown["payload"] == {k: v for k, v in {**note.payload, "path": "/settings/vault"}.items() if k != "secret_id"}
        assert "Tresor" in shown["body"]
        for hidden in ("alter-zugang", "13.10.2026", "morgen", "Interne Beschreibung", "Proxmox Modul", "interner-server", "/settings/hosts", "/settings/extensions"):
            assert hidden not in detail.text, hidden


@pytest.mark.parametrize("typed", [False, True])
async def test_old_expiry_titles_stay_out_of_the_start_page(client, db_session, viewer_headers, typed):
    from nodvard_deck.api.v1 import overview as overview_api

    payload = {"tags": ["warning", "key"], "path": "/settings/vault"}
    if typed:
        payload["notification_type"] = "secret.expired"
    db_session.add(Notification(
        title="Zugang abgelaufen: interner-zugang", body="Interne Beschreibung", severity="warning", payload=payload,
    ))
    await db_session.commit()
    overview_api.reset_cache()
    try:
        response = await client.get("/api/v1/overview", headers=viewer_headers)
    finally:
        overview_api.reset_cache()
    assert response.status_code == 200, response.text
    assert [item["title"] for item in response.json()["attention"]] == ["Zugang abgelaufen"]
    assert "interner-zugang" not in response.text


@pytest.mark.parametrize("typed", [False, True])
async def test_deleting_an_old_expiry_notice_records_a_neutral_title(client, db_session, notice_accounts, typed):
    from nodvard_deck.models import AuditEntry

    owner, _ = notice_accounts
    note = Notification(
        title="Zugang läuft bald ab: interner-zugang",
        body="Bitte Zugang ersetzen.",
        payload={"tags": ["key"], **({"notification_type": "secret.soon"} if typed else {})},
    )
    db_session.add(note)
    await db_session.commit()
    response = await client.delete(f"/api/v1/notifications/{note.id}", headers=owner)
    assert response.status_code == 204, response.text
    entry = (await db_session.scalars(select(AuditEntry).where(AuditEntry.target_id == note.id))).one()
    assert entry.action == "notifications.deleted"
    assert entry.detail["title"] == "Zugang läuft bald ab"


async def test_an_old_delete_title_is_neutral_in_the_audit_list_and_export(client, db_session, notice_accounts):
    from nodvard_deck.services import audit

    owner, viewer = notice_accounts
    for title in ("Zugang abgelaufen: interner-zugang", "Allgemeine Meldung"):
        await audit.log(
            db_session, actor_type="system", actor_id="test", action="notifications.deleted",
            outcome="success", target_type="notification", detail={"title": title},
        )
    await db_session.commit()

    for headers in (viewer, owner):
        listed = await client.get("/api/v1/audit", headers=headers, params={"action": "notifications.deleted"})
        exported = await client.get("/api/v1/audit/export", headers=headers, params={"action": "notifications.deleted"})
        assert listed.status_code == exported.status_code == 200
        for entries in (listed.json(), [json.loads(line) for line in exported.text.splitlines()]):
            assert {entry["detail"]["title"] for entry in entries} == {"Zugang abgelaufen", "Allgemeine Meldung"}


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"source_ext_id": "proxmox"},
    {"title": "Andere Meldung"},
    {"payload": {"notification_type": "secret.other", "tags": ["key"]}},
    {"payload": {}},
])
async def test_unrelated_notices_keep_their_body_and_payload(client, db_session, viewer_headers, changes):
    values = {
        "title": "Zugang läuft bald ab: anderer-zugang",
        "body": "Unveränderter Meldungstext",
        "payload": {"tags": ["key"], "path": "/settings/extensions/proxmox"},
    }
    note = Notification(**{**values, **changes})
    db_session.add(note)
    await db_session.commit()

    response = await client.get(f"/api/v1/notifications/{note.id}", headers=viewer_headers)

    assert response.status_code == 200, response.text
    assert response.json()["body"] == note.body
    assert response.json()["payload"] == note.payload


@pytest.mark.asyncio
async def test_a_failure_after_the_notice_was_saved_never_sends_it_twice(db_session, monkeypatch):
    # `deliver` speichert die Meldung vor den Kanälen; der Merker muss dabei schon mitgespeichert sein.
    secret = await _secret(db_session, expires_at=_day(1))

    async def broken_log(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(notifications_service, "_log_deliveries", broken_log)
    assert await secret_expiry.run_check(now=NOW) == {"checked": 1, "sent": 0, "failed": 1}
    monkeypatch.undo()

    await db_session.refresh(secret)
    assert secret.secret_metadata["expiry_notice"]["stage"] == "due"
    assert (await secret_expiry.run_check(now=NOW + timedelta(hours=1)))["sent"] == 0
    assert len(await _notes(db_session)) == 1


@pytest.mark.asyncio
async def test_the_last_hour_of_the_fourteenth_day_is_within_the_window(db_session):
    # Die Vorauswahl läuft in UTC (`expires_at <= now + 15 Tage`), ein Eintrag spät am 14. Tag Ortszeit muss drin sein.
    await _secret(db_session, expires_at=_day(14, hour=23) + timedelta(minutes=30))
    await _secret(db_session, "einen-tag-spaeter", expires_at=_day(15, hour=0) + timedelta(minutes=30))

    assert (await secret_expiry.run_check(now=NOW))["sent"] == 1
    (note,) = await _notes(db_session)
    assert (note.title, note.body) == secret_expiry.message(secret_expiry.SOON)


@pytest.mark.asyncio
async def test_an_unusable_zone_counts_in_utc_and_says_so(db_session, monkeypatch, caplog):
    async def broken_zone(_session):
        return "Keine/Zone"

    monkeypatch.setattr(secret_expiry, "get_timezone", broken_zone)
    await _secret(db_session, expires_at=_day(1))

    with caplog.at_level("WARNING", logger="nodvard_deck.secret_expiry"):
        assert (await secret_expiry.run_check(now=NOW))["sent"] == 1
    assert "secret_expiry_timezone_unusable" in caplog.text


@pytest.mark.asyncio
async def test_a_failing_entry_does_not_stop_the_others_and_is_tried_again(db_session, monkeypatch, caplog):
    broken = await _secret(db_session, "kaputt", expires_at=_day(1))
    await _secret(db_session, "heil", expires_at=_day(1, hour=13))

    real = notifications_service.deliver

    async def deliver(session, **kwargs):
        current = await session.get(Secret, broken.id)
        if current.secret_metadata.get("expiry_notice"):
            raise RuntimeError("Datenbank gesperrt")
        return await real(session, **kwargs)

    monkeypatch.setattr(notifications_service, "deliver", deliver)
    with caplog.at_level("ERROR", logger="nodvard_deck.secret_expiry"):
        assert await secret_expiry.run_check(now=NOW) == {"checked": 2, "sent": 1, "failed": 1}
    # Im Protokoll steht nur die Kennung des Eintrags, nie der Inhalt.
    assert f"secret_expiry_reminder_failed secret_id={broken.id}" in caplog.text
    assert "tok_geheim" not in caplog.text
    await db_session.refresh(broken)
    assert "expiry_notice" not in broken.secret_metadata

    monkeypatch.setattr(notifications_service, "deliver", real)
    assert await secret_expiry.run_check(now=NOW + timedelta(hours=1)) == {"checked": 2, "sent": 1, "failed": 0}
    assert sorted(n.title for n in await _notes(db_session)) == [
        "Zugang läuft bald ab", "Zugang läuft bald ab",
    ]


@pytest.mark.asyncio
async def test_an_expired_entry_shows_on_the_start_page(client, db_session):
    from nodvard_deck.api.v1 import overview as overview_api

    await client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"},
    )
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    await _secret(db_session, expires_at=_day(-1))
    await secret_expiry.run_check(now=NOW)

    overview_api.reset_cache()
    try:
        response = await client.get("/api/v1/overview", headers=headers)
    finally:
        overview_api.reset_cache()
    assert response.status_code == 200, response.text
    assert [a["title"] for a in response.json()["attention"]] == ["Zugang abgelaufen"]


@pytest.mark.asyncio
async def test_the_core_job_is_registered_daily_in_the_morning(db_session, tmp_path, monkeypatch):
    reset_extension_runtime()
    monkeypatch.setattr(config, "_settings", Settings(data_dir=tmp_path))
    try:
        await register_core_jobs(tmp_path / "runs")

        job = await jobs_service.get_job_by_key(db_session, ext_id=None, ext_job_key=secret_expiry.JOB_KEY)
        assert job is not None and job.kind == "core" and job.enabled
        assert job.schedule == secret_expiry.SCHEDULE == "7 8 * * *"
        assert job.timezone == "Europe/Berlin"
        assert get_scheduler_service()._scheduler.get_job(job.id) is not None
        handler = get_extension_runtime().scheduler.get(CORE_SCHEDULER_EXT_ID, secret_expiry.JOB_KEY)
        assert handler is not None

        await _secret(db_session, expires_at=datetime.now(UTC) - timedelta(days=1))
        assert (await handler())["sent"] == 1
    finally:
        reset_extension_runtime()
