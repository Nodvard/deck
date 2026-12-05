"""GET /notifications, POST /notifications/read -- docs/04-API.md."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nodvard_deck.services import notifications as notifications_service


async def _bootstrap_owner(client, username="owner1", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_unauthenticated_request_is_rejected(client):
    assert (await client.get("/api/v1/notifications")).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-1, 2**63, 10**100])
async def test_list_rejects_offset_outside_sqlite_range(client, offset):
    token = await _bootstrap_owner(client)
    response = await client.get(
        "/api/v1/notifications", params={"offset": str(offset)}, headers=_auth_header(token)
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["query", "offset"]


@pytest.mark.asyncio
@pytest.mark.parametrize("offset, expected_count", [(0, 1), (1, 0), (2**63 - 1, 0)])
async def test_list_accepts_offset_within_sqlite_range(client, db_session, offset, expected_count):
    token = await _bootstrap_owner(client)
    note = await notifications_service.send(db_session, title="Meldung", body="Test")
    response = await client.get(
        "/api/v1/notifications", params={"offset": str(offset), "limit": 1}, headers=_auth_header(token)
    )
    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()] == [note.id] * expected_count


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [
    {"before_ts": "2026-09-24T12:00:00Z"},
    {"before_id": "note"},
    {"before_ts": "2026-09-24T12:00:00Z", "before_id": "note", "offset": 1},
    {"before_ts": "invalid", "before_id": "note"},
    {"before_ts": "2026-09-24T12:00:00Z", "before_id": ""},
    {"before_ts": "2026-09-24T12:00:00Z", "before_id": "x" * 37},
])
async def test_list_rejects_invalid_cursor(client, params):
    token = await _bootstrap_owner(client)
    response = await client.get("/api/v1/notifications", params=params, headers=_auth_header(token))
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_list_get_and_mark_read(client, db_session):
    token = await _bootstrap_owner(client)
    a = await notifications_service.send(db_session, title="A", body="x")
    b = await notifications_service.send(db_session, title="B", body="y", severity="critical")

    listed = await client.get("/api/v1/notifications", headers=_auth_header(token))
    assert listed.status_code == 200
    assert {n["id"] for n in listed.json()} == {a.id, b.id}

    unread_only = await client.get("/api/v1/notifications", params={"unread": True}, headers=_auth_header(token))
    assert {n["id"] for n in unread_only.json()} == {a.id, b.id}

    got = await client.get(f"/api/v1/notifications/{a.id}", headers=_auth_header(token))
    assert got.status_code == 200
    assert got.json()["severity"] == "info"

    missing = await client.get("/api/v1/notifications/does-not-exist", headers=_auth_header(token))
    assert missing.status_code == 404

    marked = await client.post("/api/v1/notifications/read", json={"ids": [a.id]}, headers=_auth_header(token))
    assert marked.status_code == 200
    assert marked.json() == {"marked": 1}

    still_unread = await client.get("/api/v1/notifications", params={"unread": True}, headers=_auth_header(token))
    assert {n["id"] for n in still_unread.json()} == {b.id}


@pytest.mark.asyncio
async def test_large_unread_list_matches_counter_and_reports_pages(client, db_session):
    from nodvard_deck.models import Notification

    token = await _bootstrap_owner(client)
    now = datetime.now(UTC)
    active = [
        Notification(ts=now - timedelta(days=2, seconds=i), title=f"Offen {i}", body="", read_at=None)
        for i in range(7)
    ]
    done = [
        Notification(ts=now - timedelta(seconds=i), title=f"Erledigt {i}", body="", read_at=now)
        for i in range(1001)
    ]
    db_session.add_all(active + done)
    await db_session.commit()

    headers = _auth_header(token)
    count = (await client.get("/api/v1/notifications/unread-count", headers=headers)).json()["unread"]
    reached: list[dict] = []
    offset = 0
    while True:
        page = await client.get(
            "/api/v1/notifications", params={"unread": True, "limit": 3, "offset": offset}, headers=headers
        )
        assert page.headers["x-total-count"] == str(count)
        reached.extend(page.json())
        if page.headers["x-has-more"] == "false":
            break
        offset += len(page.json())

    assert count == len(active) == len(reached)
    assert {row["id"] for row in reached} == {row.id for row in active}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["read", "delete", "delete_cursor"])
@pytest.mark.parametrize("same_ts", [False, True])
async def test_cursor_reaches_remaining_notification_after_another_user_changes_list(
    client, db_session, change, same_ts,
):
    from httpx import ASGITransport, AsyncClient

    from nodvard_deck.main import app
    from nodvard_deck.models import Notification

    token = await _bootstrap_owner(client)
    now = datetime.now(UTC)
    notes = [
        Notification(
            id=f"{201 - i:036d}", ts=now if same_ts else now - timedelta(seconds=i),
            title=f"Meldung {i}", body="",
        )
        for i in range(201)
    ]
    db_session.add_all(notes)
    await db_session.commit()
    first = await client.get(
        "/api/v1/notifications", params={"unread": True, "limit": 200}, headers=_auth_header(token),
    )
    assert first.status_code == 200, first.text
    assert [row["id"] for row in first.json()] == [note.id for note in notes[:200]]
    assert first.headers["x-has-more"] == "true"
    boundary = first.json()[-1]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
        operator = await _role_header(other, db_session, "operator")
        if change == "read":
            changed = await other.post("/api/v1/notifications/read", json={"ids": [notes[0].id]}, headers=operator)
            assert changed.json() == {"marked": 1}
        else:
            target = boundary["id"] if change == "delete_cursor" else notes[0].id
            assert (await other.delete(f"/api/v1/notifications/{target}", headers=operator)).status_code == 204

    second = await client.get(
        "/api/v1/notifications",
        params={"unread": True, "limit": 200, "before_ts": boundary["ts"], "before_id": boundary["id"]},
        headers=_auth_header(token),
    )
    assert second.status_code == 200, second.text
    assert [row["id"] for row in second.json()] == [notes[-1].id]
    assert second.headers["x-total-count"] == "200"
    assert second.headers["x-has-more"] == "false"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["read", "delete"])
@pytest.mark.parametrize("limit", [200, 1000])
async def test_cursor_has_more_survives_change_between_list_and_count(client, file_db, monkeypatch, change, limit):
    from httpx import ASGITransport, AsyncClient

    from nodvard_deck.main import app
    from nodvard_deck.models import Notification

    token = await _bootstrap_owner(client)
    now = datetime.now(UTC)
    notes = [
        Notification(id=f"{limit + 2 - i:036d}", ts=now, title=f"Meldung {i}", body="")
        for i in range(limit + 2)
    ]
    async with file_db() as session:
        session.add_all(notes)
        await session.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
            operator = await _role_header(other, session, "operator")
            real_list = notifications_service.list_notifications

            async def list_then_change(*args, **kwargs):
                rows = await real_list(*args, **kwargs)
                if change == "read":
                    changed = await other.post(
                        "/api/v1/notifications/read", json={"ids": [notes[1].id]}, headers=operator,
                    )
                    assert changed.status_code == 200, changed.text
                    assert changed.json() == {"marked": 1}
                else:
                    changed = await other.delete(f"/api/v1/notifications/{notes[1].id}", headers=operator)
                    assert changed.status_code == 204, changed.text
                return rows

            with monkeypatch.context() as patch:
                patch.setattr(notifications_service, "list_notifications", list_then_change)
                page = await client.get(
                    "/api/v1/notifications",
                    params={"unread": True, "limit": limit, "before_ts": now.isoformat(), "before_id": notes[0].id},
                    headers=_auth_header(token),
                )

    assert page.status_code == 200, page.text
    assert [row["id"] for row in page.json()] == [note.id for note in notes[1:limit + 1]]
    assert page.headers["x-total-count"] == str(limit + 2)
    assert page.headers["x-has-more"] == "true"
    boundary = page.json()[-1]
    last = await client.get(
        "/api/v1/notifications",
        params={"unread": True, "limit": limit, "before_ts": boundary["ts"], "before_id": boundary["id"]},
        headers=_auth_header(token),
    )
    assert last.status_code == 200, last.text
    assert [row["id"] for row in last.json()] == [notes[-1].id]
    assert last.headers["x-total-count"] == str(limit + 1)
    assert last.headers["x-has-more"] == "false"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 1000])
@pytest.mark.parametrize("offset", [0, 1])
@pytest.mark.parametrize("extra", [0, 1])
async def test_list_has_more_at_page_boundary(client, db_session, limit, offset, extra):
    from nodvard_deck.models import Notification

    token = await _bootstrap_owner(client)
    now = datetime.now(UTC)
    notes = [
        Notification(ts=now - timedelta(seconds=i), title=f"Meldung {i}", body="")
        for i in range(offset + limit + extra)
    ]
    db_session.add_all(notes)
    await db_session.commit()

    page = await client.get(
        "/api/v1/notifications", params={"limit": limit, "offset": offset}, headers=_auth_header(token),
    )
    assert page.status_code == 200, page.text
    assert [row["id"] for row in page.json()] == [note.id for note in notes[offset:offset + limit]]
    assert page.headers["x-total-count"] == str(len(notes))
    assert page.headers["x-has-more"] == ("true" if extra else "false")


@pytest.mark.asyncio
async def test_viewer_can_read_notifications(client, db_session):
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username="viewer1", password_hash=security.hash_password("whatever123"), is_active=True)
    user.roles.append(roles["viewer"])
    db_session.add(user)
    await db_session.flush()

    login = await client.post("/api/v1/auth/login", json={"username": "viewer1", "password": "whatever123"})
    token = login.json()["access_token"]

    r = await client.get("/api/v1/notifications", headers=_auth_header(token))
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_unread_count_and_mark_all_read(client, db_session):
    """Benachrichtigungs-Center: Zaehler fuer das Menue und "Alle gelesen"."""
    token = await _bootstrap_owner(client)
    for i in range(3):
        await notifications_service.send(db_session, title=f"N{i}", body="x")

    count = await client.get("/api/v1/notifications/unread-count", headers=_auth_header(token))
    assert count.status_code == 200, count.text
    assert count.json() == {"unread": 3}

    marked = await client.post("/api/v1/notifications/read-all", headers=_auth_header(token))
    assert marked.json() == {"marked": 3}
    assert (await client.get("/api/v1/notifications/unread-count", headers=_auth_header(token))).json() == {"unread": 0}
    assert (await client.post("/api/v1/notifications/read-all", headers=_auth_header(token))).json() == {"marked": 0}
    assert (await client.get("/api/v1/notifications/unread-count")).status_code == 401


async def _role_header(client, db_session, role: str) -> dict:
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username=f"u-{role}", password_hash=security.hash_password("whatever123"), is_active=True)
    user.roles.append(roles[role])
    db_session.add(user)
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": user.username, "password": "whatever123"})
    assert login.status_code == 200, login.text
    return _auth_header(login.json()["access_token"])


async def _notifications_writer(client, db_session):
    from nodvard_deck.core import security
    from nodvard_deck.models import Role, RolePermission, User

    role = Role(
        name="meldungen-schreiben",
        permissions=[
            RolePermission(permission="notifications.read"),
            RolePermission(permission="notifications.write"),
        ],
    )
    user = User(username="writer", password_hash=security.hash_password("whatever123"), is_active=True, roles=[role])
    db_session.add(user)
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": user.username, "password": "whatever123"})
    assert login.status_code == 200, login.text
    return _auth_header(login.json()["access_token"]), user


@pytest.mark.asyncio
@pytest.mark.parametrize("source,correlation_id,payload,hidden", [
    ("scripts", "scripts-failed:sicherung", {"path": "/ext/scripts/scripts"}, True),
    ("scripts", "scripts-failed:sicherung", {}, True),
    ("scripts", None, {"notification_type": "scripts.failed"}, True),
    ("scripts", "scripts-skip:sicherung", {}, False),
    ("scripts", None, {}, False),
    ("other", "scripts-failed:sicherung", {"notification_type": "scripts.failed"}, False),
])
async def test_script_failure_body_in_list_and_detail(client, db_session, source, correlation_id, payload, hidden):
    from nodvard_deck.models import Notification

    viewer = await _role_header(client, db_session, "viewer")
    original = "Parameter 'ziel' fehlt."
    note = Notification(
        title="Meldung zum Skriptlauf", body=original, source_ext_id=source,
        correlation_id=correlation_id, payload=payload,
    )
    db_session.add(note)
    await db_session.commit()

    listed = await client.get("/api/v1/notifications", headers=viewer)
    detail = await client.get(f"/api/v1/notifications/{note.id}", headers=viewer)
    assert listed.status_code == detail.status_code == 200
    assert listed.json() == [detail.json()]
    hint = (
        "Ein geplanter Skriptlauf ist fehlgeschlagen. Den Grund siehst du in den Laufdetails, "
        "wenn du Serverbefehle ausführen darfst."
    )
    assert detail.json()["body"] == (hint if hidden else original)


@pytest.mark.asyncio
async def test_viewer_can_read_but_not_mark_as_read(client, db_session):
    """Der Lesestatus gilt fuer alle: wer nur lesen darf, blendet keine Meldung fuer andere aus."""
    owner = await _bootstrap_owner(client)
    note = await notifications_service.send(db_session, title="Neue Login-IP", body="x", severity="critical")
    viewer = await _role_header(client, db_session, "viewer")

    assert (await client.get("/api/v1/notifications", headers=viewer)).status_code == 200
    assert (await client.get("/api/v1/notifications/unread-count", headers=viewer)).json() == {"unread": 1}

    all_ = await client.post("/api/v1/notifications/read-all", headers=viewer)
    assert all_.status_code == 403
    assert "notifications.write" in all_.json()["detail"]
    one = await client.post("/api/v1/notifications/read", json={"ids": [note.id]}, headers=viewer)
    assert one.status_code == 403

    # Beim Owner bleibt die Meldung ungelesen.
    assert (await client.get("/api/v1/notifications/unread-count", headers=_auth_header(owner))).json() == {"unread": 1}


@pytest.mark.asyncio
async def test_operator_can_mark_as_read(client, db_session):
    note = await notifications_service.send(db_session, title="A", body="x")
    operator = await _role_header(client, db_session, "operator")

    assert (await client.post("/api/v1/notifications/read", json={"ids": [note.id]}, headers=operator)).json() == {"marked": 1}
    assert (await client.post("/api/v1/notifications/read-all", headers=operator)).json() == {"marked": 0}


@pytest.mark.asyncio
async def test_writer_cannot_change_or_count_foreign_account_notifications(client, db_session):
    from nodvard_deck.db import utcnow

    writer, user = await _notifications_writer(client, db_session)
    own = await notifications_service.send(
        db_session, title="Eigene Kontomeldung", body="x",
        payload={"notification_type": "account.changed", "account_id": user.id},
    )
    foreign = await notifications_service.send(
        db_session, title="Fremde Kontomeldung", body="y",
        payload={"notification_type": "account.changed", "account_id": "fremdes-konto"},
    )

    marked = await client.post(
        "/api/v1/notifications/read", json={"ids": [own.id, foreign.id]}, headers=writer
    )
    assert marked.json() == {"marked": 1}
    await db_session.refresh(foreign)
    assert foreign.read_at is None

    another_own = await notifications_service.send(
        db_session, title="Noch eine eigene Kontomeldung", body="z",
        payload={"notification_type": "account.changed", "account_id": user.id},
    )
    another_foreign = await notifications_service.send(
        db_session, title="Noch eine fremde Kontomeldung", body="w",
        payload={"notification_type": "account.changed", "account_id": "fremdes-konto"},
    )
    marked_all = await client.post("/api/v1/notifications/read-all", headers=writer)
    assert marked_all.json() == {"marked": 1}
    await db_session.refresh(another_own)
    await db_session.refresh(another_foreign)
    assert another_own.read_at is not None
    assert another_foreign.read_at is None

    foreign.read_at = utcnow()
    await db_session.commit()
    deleted = await client.post("/api/v1/notifications/delete-read", headers=writer)
    assert deleted.json() == {"deleted": 2}
    assert await notifications_service.get_notification(db_session, foreign.id) is not None

    direct = await client.delete(f"/api/v1/notifications/{foreign.id}", headers=writer)
    assert direct.status_code == 404
    assert await notifications_service.get_notification(db_session, foreign.id) is not None


async def _deleted_entries(client, token: str) -> list[dict]:
    return (await client.get("/api/v1/audit?action=notifications.deleted", headers=_auth_header(token))).json()


@pytest.mark.asyncio
async def test_delete_one_notification_returns_204_then_404_and_removes_its_deliveries(client, db_session):
    from nodvard_sdk.capabilities import NotificationChannel
    from sqlalchemy import select

    from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
    from nodvard_deck.models import NotificationDelivery

    class _Channel:
        channel_id = "kanal"
        label = "Kanal"

        async def send(self, notification) -> None:
            return None

        async def test(self):
            raise NotImplementedError

    reset_extension_runtime()
    get_extension_runtime().capabilities.provide("chan-ext", NotificationChannel, _Channel())
    token = await _bootstrap_owner(client)
    keep = await notifications_service.send(db_session, title="Bleibt", body="x")
    gone = await notifications_service.send(db_session, title="Lagebericht vom Montag", body="y")
    assert len((await db_session.execute(select(NotificationDelivery))).scalars().all()) == 2

    first = await client.delete(f"/api/v1/notifications/{gone.id}", headers=_auth_header(token))
    assert first.status_code == 204, first.text
    assert first.content == b""
    again = await client.delete(f"/api/v1/notifications/{gone.id}", headers=_auth_header(token))
    assert again.status_code == 404
    assert (await client.delete("/api/v1/notifications/gibt-es-nicht", headers=_auth_header(token))).status_code == 404
    assert (await client.get(f"/api/v1/notifications/{gone.id}", headers=_auth_header(token))).status_code == 404

    listed = await client.get("/api/v1/notifications", headers=_auth_header(token))
    assert [n["id"] for n in listed.json()] == [keep.id]
    assert (await client.get("/api/v1/notifications/unread-count", headers=_auth_header(token))).json() == {"unread": 1}
    left = (await db_session.execute(select(NotificationDelivery.notification_id))).scalars().all()
    assert left == [keep.id]
    reset_extension_runtime()


@pytest.mark.asyncio
async def test_deleting_one_notification_is_written_to_the_audit_log_with_id_and_title(client, db_session):
    token = await _bootstrap_owner(client)
    note = await notifications_service.send(db_session, title="Neue Login-IP auf pve1", body="x", severity="critical")

    assert (await client.delete(f"/api/v1/notifications/{note.id}", headers=_auth_header(token))).status_code == 204
    assert (await client.delete(f"/api/v1/notifications/{note.id}", headers=_auth_header(token))).status_code == 404

    entries = await _deleted_entries(client, token)
    assert len(entries) == 1  # der Fehlversuch (404) hinterlaesst nichts
    entry = entries[0]
    assert entry["target_type"] == "notification" and entry["target_id"] == note.id
    assert entry["outcome"] == "success" and entry["actor_type"] == "user"
    assert entry["detail"] == {"title": "Neue Login-IP auf pve1"}


@pytest.mark.asyncio
async def test_delete_read_removes_only_read_notifications_and_counts_them(client, db_session):
    token = await _bootstrap_owner(client)
    a = await notifications_service.send(db_session, title="A", body="x")
    b = await notifications_service.send(db_session, title="B", body="y")
    c = await notifications_service.send(db_session, title="C", body="z")
    d = await notifications_service.send(db_session, title="D", body="w")
    await client.post("/api/v1/notifications/read", json={"ids": [a.id, b.id]}, headers=_auth_header(token))

    response = await client.post("/api/v1/notifications/delete-read", headers=_auth_header(token))
    assert response.status_code == 200, response.text
    assert response.json() == {"deleted": 2}

    listed = await client.get("/api/v1/notifications", headers=_auth_header(token))
    assert {n["id"] for n in listed.json()} == {c.id, d.id}  # ungelesene bleiben
    assert (await client.get("/api/v1/notifications/unread-count", headers=_auth_header(token))).json() == {"unread": 2}
    assert (await client.post("/api/v1/notifications/delete-read", headers=_auth_header(token))).json() == {"deleted": 0}


@pytest.mark.asyncio
async def test_delete_read_is_written_to_the_audit_log_with_the_count_but_not_when_nothing_went(client, db_session):
    token = await _bootstrap_owner(client)
    for i in range(3):
        await notifications_service.send(db_session, title=f"N{i}", body="x")
    await client.post("/api/v1/notifications/read-all", headers=_auth_header(token))

    assert (await client.post("/api/v1/notifications/delete-read", headers=_auth_header(token))).json() == {"deleted": 3}
    assert (await client.post("/api/v1/notifications/delete-read", headers=_auth_header(token))).json() == {"deleted": 0}

    entries = await _deleted_entries(client, token)
    assert len(entries) == 1
    assert entries[0]["target_type"] == "notification" and entries[0]["target_id"] is None
    assert entries[0]["detail"] == {"count": 3}


def _fail_on_chunk(monkeypatch, number: int, *, chunk_size: int = 2) -> None:
    """`delete_read` in kleinen Haeppchen; das `number`-te scheitert (der Rest geht normal)."""
    import functools

    real_delete = notifications_service.delete_notifications
    calls = 0

    async def flaky(session, ids):
        nonlocal calls
        calls += 1
        if calls == number:
            raise RuntimeError("Festplatte voll")
        return await real_delete(session, ids)

    monkeypatch.setattr(notifications_service, "delete_notifications", flaky)
    monkeypatch.setattr(
        notifications_service, "delete_read", functools.partial(notifications_service.delete_read, chunk_size=chunk_size, pause=0)
    )


@pytest.mark.asyncio
async def test_a_later_chunk_failing_still_writes_what_was_deleted_to_the_audit_log(client, db_session, monkeypatch):
    token = await _bootstrap_owner(client)
    for i in range(5):
        await notifications_service.send(db_session, title=f"N{i}", body="x")
    await client.post("/api/v1/notifications/read-all", headers=_auth_header(token))
    await db_session.commit()  # wie im Betrieb: das Lesen ist schon festgeschrieben, bevor es ans Loeschen geht
    with monkeypatch.context() as faulty:
        _fail_on_chunk(faulty, 2)
        failed = await client.post("/api/v1/notifications/delete-read", headers=_auth_header(token))
    assert failed.status_code == 500, "der Fehler geht weiter"

    assert len((await client.get("/api/v1/notifications", headers=_auth_header(token))).json()) == 3, "ein Haeppchen war weg"
    entries = await _deleted_entries(client, token)
    assert len(entries) == 1, "die schon geloeschten stehen im Protokoll, auch wenn ein spaeteres Haeppchen scheiterte"
    assert entries[0]["target_type"] == "notification" and entries[0]["target_id"] is None
    assert entries[0]["outcome"] == "failure" and entries[0]["actor_type"] == "user"
    assert entries[0]["detail"] == {"count": 2, "interrupted": True}

    # Ein neuer Versuch (jetzt ohne Fehler) loescht den Rest und schreibt den ueblichen Eintrag.
    assert (await client.post("/api/v1/notifications/delete-read", headers=_auth_header(token))).json() == {"deleted": 3}
    entries = await _deleted_entries(client, token)
    assert sorted((e["outcome"], e["detail"].get("count"), e["detail"].get("interrupted")) for e in entries) == [
        ("failure", 2, True), ("success", 3, None),
    ]


@pytest.mark.asyncio
async def test_the_first_chunk_failing_deletes_nothing_and_writes_nothing(client, db_session, monkeypatch):
    token = await _bootstrap_owner(client)
    for i in range(3):
        await notifications_service.send(db_session, title=f"N{i}", body="x")
    await client.post("/api/v1/notifications/read-all", headers=_auth_header(token))
    await db_session.commit()
    with monkeypatch.context() as faulty:
        _fail_on_chunk(faulty, 1)
        assert (await client.post("/api/v1/notifications/delete-read", headers=_auth_header(token))).status_code == 500

    assert len((await client.get("/api/v1/notifications", headers=_auth_header(token))).json()) == 3
    assert await _deleted_entries(client, token) == []


@pytest.mark.asyncio
async def test_viewer_cannot_delete_notifications_but_operator_can(client, db_session):
    owner = await _bootstrap_owner(client)
    a = await notifications_service.send(db_session, title="A", body="x")
    b = await notifications_service.send(db_session, title="B", body="y")
    await client.post("/api/v1/notifications/read", json={"ids": [b.id]}, headers=_auth_header(owner))
    viewer = await _role_header(client, db_session, "viewer")

    one = await client.delete(f"/api/v1/notifications/{a.id}", headers=viewer)
    assert one.status_code == 403
    assert "notifications.write" in one.json()["detail"]
    many = await client.post("/api/v1/notifications/delete-read", headers=viewer)
    assert many.status_code == 403
    assert "notifications.write" in many.json()["detail"]
    # Ohne Anmeldung gar nicht.
    assert (await client.delete(f"/api/v1/notifications/{a.id}")).status_code == 401
    assert (await client.post("/api/v1/notifications/delete-read")).status_code == 401
    # Und es ist nichts verloren gegangen.
    assert {n["id"] for n in (await client.get("/api/v1/notifications", headers=_auth_header(owner))).json()} == {a.id, b.id}
    assert await _deleted_entries(client, owner) == []

    operator = await _role_header(client, db_session, "operator")
    assert (await client.delete(f"/api/v1/notifications/{a.id}", headers=operator)).status_code == 204
    assert (await client.post("/api/v1/notifications/delete-read", headers=operator)).json() == {"deleted": 1}
