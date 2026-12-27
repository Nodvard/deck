"""Web-Anmeldungen erneuern und beenden nur mit Token und zweitem Wert (`refresh_key`)."""

from __future__ import annotations

import json
import time
from datetime import timedelta

import pyotp
import pytest
from nodvard_deck.core import security
from nodvard_deck.db import utcnow
from nodvard_deck.models import AuditEntry, RefreshToken
from nodvard_deck.services import auth as auth_service
from sqlalchemy import select
from totp_helpers import setup_confirm_code

COOKIE = "nodvard_deck_refresh"
API = "/api/v1/auth"
CREDENTIALS = {"username": "nico", "password": "correct-horse-battery"}

WAYS = ("cookie", "body")
ROUTES = ("refresh", "logout")
STATES = ("gültig", "Gnadenfrist", "danach", "abgelaufen", "erneuert und abgelaufen")
OLD_STATES = tuple(f"alt, {state}" for state in STATES)
"""Web-Zeilen von vor dem Update: gespeichert ist der Hash des Cookies allein."""
RENEWED = ("Gnadenfrist", "danach", "erneuert und abgelaufen")
WRONG_KEYS = ("fehlt", "leer", "falsch", "andere Anmeldung", "der Token selbst", "Surrogat")


async def _bootstrap(client) -> None:
    r = await client.post(f"{API}/bootstrap", json={**CREDENTIALS, "setup_code": "TEST-CODE-2345"})
    assert r.status_code == 201, r.text


async def _login(client, client_type: str = "web") -> tuple[str, str | None]:
    client.cookies.clear()
    r = await client.post(f"{API}/login", json={**CREDENTIALS, "client_type": client_type})
    assert r.status_code == 200, r.text
    raw = r.cookies[COOKIE] if client_type == "web" else r.json()["refresh_token"]
    return raw, r.json().get("refresh_key")


async def _send(client, route: str, way: str, raw: str, body: dict, headers: dict | None = None):
    client.cookies.clear()
    headers = {"Content-Type": "application/json", **(headers or {})}
    if way == "cookie":
        headers["Cookie"] = f"{COOKIE}={raw}"
    else:
        body = {"refresh_token": raw, **body}
    return await client.post(f"{API}/{route}", content=json.dumps(body), headers=headers)


def _sent(kind: str, raw: str, key: str, other_key: str) -> dict:
    return {
        "fehlt": {},
        "leer": {"refresh_key": ""},
        "falsch": {"refresh_key": "falsch"},
        "andere Anmeldung": {"refresh_key": other_key},
        "der Token selbst": {"refresh_key": raw},
        "Surrogat": {"refresh_key": "\ud800"},
        "eigener": {"refresh_key": key},
    }[kind]


def _web_hash(raw: str, key: str) -> str:
    return security.hash_opaque_token(security.hash_opaque_token(raw) + security.hash_opaque_token(key))


async def _row(db_session, raw: str, key: str | None) -> RefreshToken:
    stored = security.hash_opaque_token(raw) if key is None else _web_hash(raw, key)
    query = select(RefreshToken).where(RefreshToken.token_hash == stored)
    return (await db_session.execute(query.execution_options(populate_existing=True))).scalar_one()


async def _live(db_session) -> int:
    rows = await db_session.execute(select(RefreshToken.id).where(RefreshToken.revoked_at.is_(None)))
    return len(rows.all())


async def _stored(db_session) -> list[list[tuple]]:
    return [
        [tuple(row) for row in await db_session.execute(select(table).order_by(table.c.id))]
        for table in (RefreshToken.__table__, AuditEntry.__table__)
    ]


async def _put_in_state(client, db_session, state: str, raw: str, key: str) -> None:
    old, state = state.startswith("alt, "), state.removeprefix("alt, ")
    row = await _row(db_session, raw, key)
    if state in RENEWED:
        renewed = await _send(client, "refresh", "cookie", raw, {"refresh_key": key})
        assert renewed.status_code == 200, renewed.text
        if old:
            successor = await _row(db_session, renewed.cookies[COOKIE], key)
            successor.token_hash = security.hash_opaque_token(renewed.cookies[COOKIE])
        await db_session.refresh(row)
    if state in ("danach", "erneuert und abgelaufen"):
        row.revoked_at -= timedelta(seconds=31)
    if state in ("abgelaufen", "erneuert und abgelaufen"):
        row.expires_at = utcnow() - timedelta(seconds=1)
    if old:
        row.token_hash = security.hash_opaque_token(raw)
    await db_session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", WRONG_KEYS)
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("way", WAYS)
async def test_without_the_matching_key_nothing_happens(client, db_session, way, route, state, wrong):
    await _bootstrap(client)
    raw, key = await _login(client)
    _, other_key = await _login(client)
    await _put_in_state(client, db_session, state, raw, key)
    before = await _stored(db_session)

    r = await _send(client, route, way, raw, _sent(wrong, raw, key, other_key))

    assert r.status_code == (401 if route == "refresh" else 204), r.text
    assert "access_token" not in r.text
    assert route == "logout" or "set-cookie" not in r.headers
    assert await _stored(db_session) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", (*WRONG_KEYS, "eigener"))
@pytest.mark.parametrize("state", OLD_STATES)
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("way", WAYS)
async def test_an_old_web_login_is_refused_and_ends_alone(client, db_session, way, route, state, sent):
    await _bootstrap(client)
    raw, key = await _login(client)
    _, other_key = await _login(client)
    await _put_in_state(client, db_session, state, raw, key)
    before = await _stored(db_session)

    r = await _send(client, route, way, raw, _sent(sent, raw, key, other_key))

    assert r.status_code == (401 if route == "refresh" else 204), r.text
    assert "access_token" not in r.text
    assert route == "logout" or "set-cookie" not in r.headers
    if state == "alt, gültig":
        row = await _row(db_session, raw, None)
        assert row.revoked_at is not None
        row.revoked_at = None
        await db_session.commit()
    assert await _stored(db_session) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "status"), [("refresh", 401), ("logout", 204)])
async def test_an_old_web_login_stays_ended_after_the_answer(client, file_db, route, status):
    await _bootstrap(client)
    old, old_key = await _login(client)
    others = [await _login(client, kind) for kind in ("web", "android", "cli")]
    async with file_db() as session:
        (await _row(session, old, old_key)).token_hash = security.hash_opaque_token(old)
        await session.commit()

    assert (await _send(client, route, "cookie", old, {})).status_code == status

    async with file_db() as session:
        assert (await _row(session, old, None)).revoked_at is not None
        assert [(await _row(session, raw, key)).revoked_at for raw, key in others] == [None] * 3
    for raw, key in others:
        assert (await _send(client, "refresh", "body", raw, {"refresh_key": key})).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", ["fehlt", "falsch", "andere Anmeldung"])
@pytest.mark.parametrize("route", ROUTES)
async def test_a_wrong_key_never_ends_a_new_web_login(client, file_db, monkeypatch, route, wrong):
    ended = []

    async def end_chain(*args):
        ended.append(args)

    monkeypatch.setattr(auth_service, "_end_reused_chain", end_chain)
    await _bootstrap(client)
    _, other_key = await _login(client)
    first, key = await _login(client)
    second = (await _send(client, "refresh", "cookie", first, {"refresh_key": key})).cookies[COOKIE]
    async with file_db() as session:
        # Mit dem richtigen Wert wäre der erste Token jetzt eine Kopie und beendete die Kette.
        (await _row(session, first, key)).revoked_at -= timedelta(seconds=31)
        await session.commit()

    for raw in (first, second):
        r = await _send(client, route, "cookie", raw, _sent(wrong, raw, key, other_key))
        assert r.status_code == (401 if route == "refresh" else 204)

    assert ended == []
    async with file_db() as session:
        assert (await _row(session, second, key)).revoked_at is None
    assert (await _send(client, "refresh", "cookie", second, {"refresh_key": key})).status_code == 200
    assert (await _send(client, "refresh", "cookie", first, {"refresh_key": key})).status_code == 401
    assert len(ended) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "status", "live"), [
    ("gültig", 200, 1), ("Gnadenfrist", 200, 1), ("danach", 401, 0), ("abgelaufen", 401, 1),
    ("erneuert und abgelaufen", 401, 0),
])
@pytest.mark.parametrize("way", WAYS)
async def test_refresh_with_the_key(client, db_session, way, state, status, live):
    await _bootstrap(client)
    raw, key = await _login(client)
    await _put_in_state(client, db_session, state, raw, key)

    r = await _send(client, "refresh", way, raw, {"refresh_key": key})

    assert r.status_code == status, r.text
    assert ("access_token" in r.text) is (status == 200)
    assert ("set-cookie" in r.headers) is (state == "gültig")
    assert await _live(db_session) == live


@pytest.mark.asyncio
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("way", WAYS)
async def test_logout_with_the_key(client, db_session, way, state):
    await _bootstrap(client)
    raw, key = await _login(client)
    await _put_in_state(client, db_session, state, raw, key)

    assert (await _send(client, "logout", way, raw, {"refresh_key": key})).status_code == 204

    assert await _live(db_session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("way", WAYS)
async def test_logout_finds_the_login_of_the_cookie_with_the_previous_key(client, db_session, way, state):
    # Zwei Tabs haben sich fast gleichzeitig angemeldet: Das Cookie gehört zur ersten Anmeldung, der aktuelle Wert zur
    # zweiten.
    await _bootstrap(client)
    raw, key = await _login(client)
    other, other_key = await _login(client)
    await _put_in_state(client, db_session, state, raw, key)

    r = await _send(client, "logout", way, raw, {"refresh_key": other_key, "previous_refresh_key": key})

    assert r.status_code == 204, r.text
    assert await _live(db_session) == 1
    assert (await _row(db_session, other, other_key)).revoked_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("current", "previous"), [
    ("fehlt", "falsch"), ("falsch", "andere Anmeldung"), ("andere Anmeldung", "der Token selbst"), ("leer", "Surrogat"),
])
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("way", WAYS)
async def test_logout_with_two_wrong_keys_ends_nothing(client, db_session, way, state, current, previous):
    await _bootstrap(client)
    raw, key = await _login(client)
    _, other_key = await _login(client)
    await _put_in_state(client, db_session, state, raw, key)
    before = await _stored(db_session)
    sent = _sent(current, raw, key, other_key)
    sent["previous_refresh_key"] = _sent(previous, raw, key, other_key)["refresh_key"]

    r = await _send(client, "logout", way, raw, sent)

    assert r.status_code == 204, r.text
    assert await _stored(db_session) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("client_type", ["android", "cli"])
@pytest.mark.parametrize("extra", [
    {"previous_refresh_key": "überflüssig"},
    {"refresh_key": "überflüssig", "previous_refresh_key": "auch überflüssig"},
])
async def test_app_and_cli_log_out_as_before_even_with_a_previous_key(client, db_session, client_type, way, extra):
    await _bootstrap(client)
    raw, _ = await _login(client, client_type)
    other, _ = await _login(client, client_type)

    assert (await _send(client, "logout", way, raw, extra)).status_code == 204

    assert (await _row(db_session, raw, None)).revoked_at is not None
    assert (await _row(db_session, other, None)).revoked_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("client_type", ["android", "cli"])
@pytest.mark.parametrize("extra", [{}, {"refresh_key": "überflüssig"}])
async def test_app_and_cli_need_no_key(client, db_session, client_type, way, extra):
    await _bootstrap(client)
    raw, key = await _login(client, client_type)
    assert key is None
    assert (await _row(db_session, raw, None)).client_type == client_type

    renewed = await _send(client, "refresh", way, raw, extra)

    assert renewed.status_code == 200, renewed.text
    assert "refresh_key" not in renewed.json()
    raw = renewed.json()["refresh_token"]
    assert (await _send(client, "logout", way, raw, extra)).status_code == 204
    assert await _live(db_session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", [{}, {"client_type": "android"}, {"client_type": "cli"}])
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("way", WAYS)
async def test_a_web_login_cannot_pose_as_the_app(client, db_session, way, route, claim):
    await _bootstrap(client)
    raw, _ = await _login(client)
    before = await _stored(db_session)

    r = await _send(client, route, way, raw, claim, {"User-Agent": "okhttp/4.12", "X-Client-Type": "android"})

    assert r.status_code in (204, 401, 422)
    assert "access_token" not in r.text
    assert await _stored(db_session) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_both_values_in_one_field_are_no_way_around(client, db_session, route):
    await _bootstrap(client)
    raw, key = await _login(client)
    before = await _stored(db_session)

    # Der zweite Versuch ergibt genau den gespeicherten Hash.
    for joined in (raw + key, security.hash_opaque_token(raw) + security.hash_opaque_token(key)):
        r = await _send(client, route, "body", joined, {})
        assert r.status_code == (401 if route == "refresh" else 204)
    assert await _stored(db_session) == before


@pytest.mark.asyncio
async def test_an_unknown_client_type_is_no_exception(client, db_session):
    await _bootstrap(client)
    raw, _ = await _login(client, "cli")
    (await _row(db_session, raw, None)).client_type = "fernseher"
    await db_session.commit()

    assert (await _send(client, "refresh", "body", raw, {})).status_code == 401


@pytest.mark.asyncio
async def test_the_key_stays_the_same_along_the_chain(client, db_session):
    await _bootstrap(client)
    first, key = await _login(client)

    second = await _send(client, "refresh", "cookie", first, {"refresh_key": key})
    # Der andere Tab hat noch das alte Cookie, aber denselben Wert.
    late = await _send(client, "refresh", "cookie", first, {"refresh_key": key})
    third = await _send(client, "refresh", "cookie", second.cookies[COOKIE], {"refresh_key": key})

    for answer in (second, late, third):
        assert answer.status_code == 200, answer.text
        assert "refresh_key" not in answer.json()
    for cookie in (first, second.cookies[COOKIE], third.cookies[COOKIE]):
        assert (await _row(db_session, cookie, key)).client_type == "web"
    assert await _live(db_session) == 1


@pytest.mark.asyncio
async def test_each_web_login_has_its_own_key_and_no_value_is_stored(client, db_session):
    await _bootstrap(client)
    raw, key = await _login(client)
    _, other_key = await _login(client)

    assert key and other_key and len({raw, key, other_key}) == 3
    stored = str(await _stored(db_session))
    assert _web_hash(raw, key) in stored
    for value in (raw, key, security.hash_opaque_token(raw), security.hash_opaque_token(key)):
        assert value not in stored


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type", ["web", "android", "cli"])
async def test_two_factor_login_hands_the_key_to_web_only(client, client_type):
    await _bootstrap(client)
    access = (await client.post(f"{API}/login", json=CREDENTIALS)).json()["access_token"]
    headers = {"Authorization": f"Bearer {access}"}
    setup = await client.post(
        "/api/v1/me/totp/setup", json={"current_password": CREDENTIALS["password"]}, headers=headers
    )
    secret = setup.json()["secret"]
    confirmed = await client.post(
        "/api/v1/me/totp/confirm", json={"code": setup_confirm_code(secret)}, headers=headers
    )
    assert confirmed.status_code == 200, confirmed.text
    client.cookies.clear()

    asked = await client.post(f"{API}/login", json={**CREDENTIALS, "client_type": client_type})
    assert asked.status_code == 202 and "refresh_key" not in asked.json()
    done = await client.post(
        f"{API}/mfa", json={"mfa_token": asked.json()["mfa_token"], "code": pyotp.TOTP(secret).now()}
    )

    assert done.status_code == 200, done.text
    assert ("refresh_key" in done.json()) is (client_type == "web")
    if client_type == "web":
        raw = done.cookies[COOKIE]
        assert (await _send(client, "refresh", "cookie", raw, {})).status_code == 401
        key = done.json()["refresh_key"]
        assert (await _send(client, "refresh", "cookie", raw, {"refresh_key": key})).status_code == 200


@pytest.mark.asyncio
async def test_old_web_logins_end_exactly_once(client, db_session):
    await _bootstrap(client)
    now = utcnow()
    await _login(client)
    app, _ = await _login(client, "android")
    script, _ = await _login(client, "cli")
    user_id = (await _row(db_session, app, None)).user_id
    since = await auth_service.web_key_since(db_session)
    late, late_key = await _login(client)
    yesterday = now - timedelta(days=1)
    db_session.add_all([
        RefreshToken(user_id=user_id, token_hash="beendet", expires_at=now + timedelta(days=1), revoked_at=yesterday),
        RefreshToken(user_id=user_id, token_hash="abgelaufen", expires_at=yesterday),
    ])
    await db_session.commit()

    assert await auth_service.end_old_web_logins(db_session, created_before=since) == 1

    rows = (await db_session.execute(select(RefreshToken).execution_options(populate_existing=True))).scalars().all()
    revoked = {row.token_hash: row.revoked_at for row in rows}
    assert (revoked["beendet"], revoked["abgelaufen"]) == (yesterday, None)
    live = [row.client_type for row in rows if row.revoked_at is None and row.expires_at > now]
    assert sorted(live) == ["android", "cli", "web"]
    for raw, key in ((app, None), (script, None), (late, late_key)):
        assert (await _send(client, "refresh", "body", raw, {"refresh_key": key})).status_code == 200

    assert await auth_service.web_key_since(db_session) == since
    assert await auth_service.end_old_web_logins(db_session, created_before=utcnow()) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("zone", ["UTC", "Pacific/Auckland", "America/Los_Angeles"])
async def test_the_old_web_logins_are_compared_in_utc(client, db_session, monkeypatch, zone):
    monkeypatch.setenv("TZ", zone)
    if hasattr(time, "tzset"):
        time.tzset()
    await _bootstrap(client)
    app, _ = await _login(client, "android")
    user_id = (await _row(db_session, app, None)).user_id
    since = await auth_service.web_key_since(db_session)
    step = timedelta(microseconds=1)
    for name, created_at in (("davor", since - step), ("genau", since), ("danach", since + step)):
        db_session.add(RefreshToken(
            user_id=user_id, token_hash=name, created_at=created_at, expires_at=since + timedelta(days=1),
        ))
    await db_session.commit()
    db_session.expire_all()

    since = await auth_service.web_key_since(db_session)
    assert await auth_service.end_old_web_logins(db_session, created_before=since) == 1

    ended = await db_session.scalars(select(RefreshToken.token_hash).where(RefreshToken.revoked_at.is_not(None)))
    assert ended.all() == ["davor"]
