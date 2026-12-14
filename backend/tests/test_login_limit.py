"""Drosselung fehlgeschlagener Anmeldungen (core/login_limit.py)."""

from __future__ import annotations

import asyncio
import hashlib
import time

import pyotp
import pytest
from httpx import ASGITransport, AsyncClient
from nodvard_deck.core import login_limit
from nodvard_deck.models import AuditEntry
from sqlalchemy import select
from totp_helpers import setup_confirm_code

PASSWORD = "correct-horse-battery"


def test_name_hash_uses_hmac_sha256(monkeypatch):
    monkeypatch.setattr(login_limit, "_PROCESS_KEY", b"\x0b" * 20)
    expected = "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
    assert login_limit._name_hash("Hi There").hex() == expected
    monkeypatch.setattr(login_limit, "_PROCESS_KEY", b"\x0c" * 20)
    assert login_limit._name_hash("Hi There").hex() != expected


def test_mfa_key_uses_hmac_sha256(monkeypatch):
    monkeypatch.setattr(login_limit, "_MFA_KEY", b"\x0b" * 20)
    assert login_limit._mfa_key("Hi There") == "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"


@pytest.mark.parametrize("username", ["nico", "ä\ud800"])
def test_name_hash_keeps_surrogates_and_distinguishes_names(username):
    assert login_limit._name_hash(username) == login_limit._name_hash(username)
    assert login_limit._name_hash(username) != login_limit._name_hash(username + "x")


def test_mfa_token_key_is_stable_and_process_secret_keyed(monkeypatch):
    token = "mfa-zwischentoken"

    monkeypatch.setattr(login_limit, "_MFA_KEY", b"first-process-key")
    first_key = login_limit._mfa_key(token)
    assert first_key == login_limit._mfa_key(token)

    monkeypatch.setattr(login_limit, "_MFA_KEY", b"second-process-key")
    assert login_limit._mfa_key(token) != first_key
    assert login_limit._mfa_key(token) == login_limit._mfa_key(token)
    assert login_limit._mfa_key(token) != hashlib.sha256(token.encode()).hexdigest()


@pytest.mark.parametrize("token", ["mfa-token", "ä\ud800"])
def test_mfa_key_is_stable_and_distinct(token):
    key = login_limit._mfa_key(token)
    assert login_limit._mfa_key(token) == key
    assert login_limit._mfa_key(token + "x") != key


def test_mfa_key_uses_the_process_secret(monkeypatch):
    monkeypatch.setattr(login_limit, "_MFA_KEY", b"a" * 32, raising=False)
    key = login_limit._mfa_key("mfa-token")
    monkeypatch.setattr(login_limit, "_MFA_KEY", b"b" * 32)
    assert login_limit._mfa_key("mfa-token") != key


async def _bootstrap(client, username="nico"):
    r = await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": PASSWORD, "setup_code": "TEST-CODE-2345"})
    assert r.status_code == 201


async def _login(client, username="nico", password=PASSWORD):
    return await client.post("/api/v1/auth/login", json={"username": username, "password": password})


def _other_ip_client(ip: str) -> AsyncClient:
    from nodvard_deck.main import app

    transport = ASGITransport(app=app, client=(ip, 4711), raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://test")


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(login_limit, "_now", lambda: now[0])
    return now


async def _audit(db_session, action: str) -> list[AuditEntry]:
    result = await db_session.execute(select(AuditEntry).where(AuditEntry.action == action))
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_eleventh_attempt_is_429_even_with_correct_password(client, db_session, monkeypatch):
    await _bootstrap(client)
    for _ in range(login_limit.MAX_FAILURES_PER_USER):
        assert (await _login(client, password="falsch")).status_code == 401
    assert len(await _audit(db_session, "login.locked")) == 1

    from nodvard_deck.core import security

    calls = []
    real_verify = security.verify_password
    monkeypatch.setattr(
        security, "verify_password", lambda *a, **k: calls.append(1) or real_verify(*a, **k)
    )
    r = await _login(client)
    assert r.status_code == 429
    assert r.json()["detail"].startswith("Zu viele Fehlversuche. Bitte in ")
    assert r.json()["detail"].endswith("erneut versuchen.")
    assert 0 < int(r.headers["Retry-After"]) <= login_limit.WINDOW_SECONDS
    assert calls == []  # gesperrt, bevor Argon2 ueberhaupt laeuft

    assert (await _login(client, password="falsch")).status_code == 429
    # Genau ein Audit-Eintrag je Sperre, weitere 429er schreiben keinen neuen.
    assert len(await _audit(db_session, "login.locked")) == 1
    assert len(await _audit(db_session, "login.failed")) == login_limit.MAX_FAILURES_PER_USER


@pytest.mark.asyncio
async def test_lock_ends_after_the_window(client, clock):
    await _bootstrap(client)
    for _ in range(login_limit.MAX_FAILURES_PER_USER):
        assert (await _login(client, password="falsch")).status_code == 401
        clock[0] += 1
    r = await _login(client)
    assert r.status_code == 429
    # Aeltester Fehlversuch bei t=1000, jetzt t=1010 -> noch 290 s.
    assert r.headers["Retry-After"] == str(login_limit.WINDOW_SECONDS - 10)
    assert "in 5 Minuten" in r.json()["detail"]

    clock[0] += login_limit.WINDOW_SECONDS - 10
    assert (await _login(client)).status_code == 200


@pytest.mark.asyncio
async def test_successful_login_resets_the_counter(client):
    await _bootstrap(client)
    for _ in range(login_limit.MAX_FAILURES_PER_USER - 1):
        assert (await _login(client, password="falsch")).status_code == 401
    assert (await _login(client)).status_code == 200
    for _ in range(login_limit.MAX_FAILURES_PER_USER - 1):
        assert (await _login(client, password="falsch")).status_code == 401
    assert (await _login(client)).status_code == 200


@pytest.mark.asyncio
async def test_other_username_and_other_ip_are_not_locked(client):
    await _bootstrap(client)
    for _ in range(login_limit.MAX_FAILURES_PER_USER):
        await _login(client, password="falsch")
    assert (await _login(client)).status_code == 429
    # Anderer Name von derselben IP: normale Pruefung (401), keine Sperre.
    assert (await _login(client, username="anna", password="x")).status_code == 401
    # Derselbe Name von einem anderen Geraet: klappt.
    async with _other_ip_client("192.168.1.50") as other:
        assert (await _login(other)).status_code == 200


@pytest.mark.asyncio
async def test_many_usernames_from_one_ip_are_throttled(client, db_session):
    await _bootstrap(client)
    for i in range(login_limit.MAX_FAILURES_PER_IP):
        assert (await _login(client, username=f"user{i}", password="x")).status_code == 401
    r = await _login(client)
    assert r.status_code == 429
    assert "Retry-After" in r.headers
    locked = await _audit(db_session, "login.locked")
    assert [e.detail["scopes"] for e in locked] == [["ip"]]
    assert locked[0].detail["window_seconds"] == login_limit.WINDOW_SECONDS
    assert "account_window_seconds" not in locked[0].detail and "day_window_seconds" not in locked[0].detail
    async with _other_ip_client("192.168.1.50") as other:
        assert (await _login(other)).status_code == 200


@pytest.mark.asyncio
async def test_overlong_username_is_clipped_in_log_and_memory(client, db_session):
    await _bootstrap(client)
    huge = "x" * 300_000
    r = await _login(client, username=huge)
    assert r.status_code == 401
    assert r.json()["detail"] == (await _login(client, username="gibtsnicht", password="x")).json()["detail"]
    entries = await _audit(db_session, "login.failed")
    assert entries
    assert all(len(e.actor_id) <= 128 for e in entries)
    assert sum(len(e.actor_id) + len(e.reason or "") + len(str(e.detail)) for e in entries) < 2000
    assert all(len(user) <= 64 for _ip, user in login_limit._by_user)


@pytest.mark.asyncio
async def test_overlong_username_and_password_never_log_in(client, db_session):
    await _bootstrap(client)
    prefix_user = "nico" + "x" * 100
    assert (await _login(client, username=prefix_user)).status_code == 401
    assert (await _login(client, password=PASSWORD + "y" * 5000)).status_code == 401
    # Das eigene Konto bleibt davon unberuehrt.
    assert (await _login(client)).status_code == 200


@pytest.mark.asyncio
async def test_overlong_username_lockout_entry_is_short(client, db_session):
    await _bootstrap(client)
    for _ in range(login_limit.MAX_FAILURES_PER_USER):
        assert (await _login(client, username="y" * 200_000)).status_code == 401
    locked = await _audit(db_session, "login.locked")
    assert len(locked) == 1
    assert "username" not in locked[0].detail
    assert locked[0].detail["username_length"] == 200_000
    assert locked[0].actor_id == "unbekannt"


async def test_audit_entries_are_clipped(db_session):
    from nodvard_deck.core import audit

    entry = await audit.write_entry(
        db_session,
        actor_type="user",
        actor_id="a" * 5000,
        action="x.y",
        outcome="failure",
        reason="r" * 50_000,
        ip="1" * 500,
        user_agent="u" * 5000,
    )
    assert len(entry.actor_id) == 128
    assert len(entry.ip) == 64
    assert len(entry.user_agent) == 255
    # Begruendungen (z. B. beim Ablehnen einer Aktion) bleiben vollstaendig.
    assert entry.reason == "r" * 50_000


@pytest.mark.asyncio
async def test_argon2_runs_once_for_active_disabled_and_unknown_accounts(client, db_session, monkeypatch):
    """Die Antwortzeit darf nicht verraten, ob ein Konto existiert oder deaktiviert ist: in allen
    Faellen laeuft genau eine Argon2-Pruefung (auch bei richtigem Passwort eines deaktivierten Kontos)."""
    from nodvard_deck.core import security
    from nodvard_deck.models import User

    await _bootstrap(client)
    owner = (await _login(client)).json()["access_token"]
    roles = {r["name"]: r["id"] for r in (await client.get("/api/v1/roles", headers={"Authorization": f"Bearer {owner}"})).json()}
    created = await client.post(
        "/api/v1/users",
        json={"username": "gesperrt", "password": PASSWORD, "role_ids": [roles["viewer"]]},
        headers={"Authorization": f"Bearer {owner}"},
    )
    assert created.status_code == 201, created.text
    user = (await db_session.execute(select(User).where(User.username == "gesperrt"))).scalars().one()
    user.is_active = False
    await db_session.flush()

    calls: list[int] = []
    real_verify = security.verify_password
    monkeypatch.setattr(security, "verify_password", lambda *a, **k: calls.append(1) or real_verify(*a, **k))

    async def count(username: str, password: str) -> tuple[int, int]:
        calls.clear()
        r = await _login(client, username=username, password=password)
        return r.status_code, len(calls)

    assert await count("nico", "falsch") == (401, 1)  # aktiv, falsches Passwort
    assert await count("gesperrt", "falsch") == (401, 1)  # deaktiviert, falsches Passwort
    assert await count("gesperrt", PASSWORD) == (401, 1)  # deaktiviert, richtiges Passwort: trotzdem abgelehnt
    assert await count("gibtsnicht", "falsch") == (401, 1)  # unbekannt
    assert await count("x" * 500, "falsch") == (401, 1)  # zu lang, laeuft wie unbekannt
    assert await count("nico", PASSWORD) == (200, 1)  # aktiv, richtig


@pytest.mark.asyncio
async def test_typed_name_of_unknown_user_never_reaches_the_audit_log(client, db_session):
    """Wer sein Passwort ins Benutzerfeld tippt, findet es nicht im Protokoll: bei einem Namen, den es
    nicht gibt, steht als Akteur nur „unbekannt“ dort, dazu eine Kennung und die Laenge -- bei
    `login.failed` wie bei `login.locked`."""
    await _bootstrap(client)
    typed = "mein-geheimes-passwort-2026"
    for _ in range(login_limit.MAX_FAILURES_PER_USER):
        assert (await _login(client, username=typed, password="x")).status_code == 401

    failed = await _audit(db_session, "login.failed")
    locked = await _audit(db_session, "login.locked")
    assert len(failed) == login_limit.MAX_FAILURES_PER_USER
    assert len(locked) == 1
    everything = repr([(e.actor_id, e.reason, e.detail, e.target_id) for e in failed + locked])
    assert typed not in everything
    assert {(e.actor_type, e.actor_id) for e in failed + locked} == {("anonymous", "unbekannt")}
    assert "username" not in locked[0].detail
    refs = {e.detail["username_ref"] for e in failed + locked}
    assert len(refs) == 1  # gleicher Name, gleiche Kennung
    (ref,) = refs
    assert len(ref) == 12 and set(ref) <= set("0123456789abcdef")
    assert {e.detail["username_length"] for e in failed + locked} == {len(typed)}

    # Ein anderer Name bekommt eine andere Kennung; ein bekannter Name bleibt erkennbar.
    await _login(client, username="anderer-name", password="x")
    other = (await _audit(db_session, "login.failed"))[-1]
    assert other.actor_id == "unbekannt" and other.detail["username_ref"] != ref
    await _login(client, username="nico", password="falsch")
    last = (await _audit(db_session, "login.failed"))[-1]
    assert last.target_type == "user" and last.actor_id == last.target_id != "unbekannt"
    assert "username_ref" not in (last.detail or {})


def test_lockout_message_singular():
    assert login_limit.lockout_message(30) == "Zu viele Fehlversuche. Bitte in 1 Minute erneut versuchen."
    assert login_limit.lockout_message(61) == "Zu viele Fehlversuche. Bitte in 2 Minuten erneut versuchen."


# ---------------------------------------------------------------------------
# Zweiter Faktor
# ---------------------------------------------------------------------------


async def _enable_totp(client, now: float | None = None) -> str:
    """`now`: die feste TOTP-Uhr des Tests (`totp_clock`), sonst die echte. Sonst gehoerte der Code der Einrichtung an
    einer Schrittgrenze schon zum Schritt der Test-Uhr und gaelte dort als benutzt."""
    await _bootstrap(client)
    token = (await _login(client)).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    secret = (await client.post("/api/v1/me/totp/setup", json={"current_password": PASSWORD}, headers=headers)).json()["secret"]
    confirm = await client.post(
        "/api/v1/me/totp/confirm", json={"code": setup_confirm_code(secret, now)}, headers=headers
    )
    assert confirm.status_code == 200
    return secret


def _wrong_code(secret: str) -> str:
    totp = pyotp.TOTP(secret)
    now = time.time()
    valid = {totp.at(now + offset) for offset in (-30, 0, 30)}
    return next(c for c in (f"{n:06d}" for n in range(1000000)) if c not in valid)


async def _mfa_token(client) -> str:
    r = await _login(client)
    assert r.status_code == 202
    return r.json()["mfa_token"]


async def _mfa(client, mfa_token: str, code: str):
    return await client.post("/api/v1/auth/mfa", json={"mfa_token": mfa_token, "code": code})


@pytest.mark.asyncio
async def test_mfa_token_is_dead_after_five_wrong_codes(client):
    secret = await _enable_totp(client)
    wrong = _wrong_code(secret)
    mfa_token = await _mfa_token(client)

    for _ in range(login_limit.MAX_MFA_FAILURES - 1):
        r = await _mfa(client, mfa_token, wrong)
        assert r.status_code == 401
        assert r.json()["detail"] == "Ungültiger Zwei-Faktor-Code."
    r = await _mfa(client, mfa_token, wrong)
    assert r.status_code == 429
    assert "erneut an" in r.json()["detail"]

    # Auch der richtige Code hilft mit diesem Token nicht mehr.
    r = await _mfa(client, mfa_token, pyotp.TOTP(secret).now())
    assert r.status_code == 429
    assert "erneut an" in r.json()["detail"]

    # Neu anmelden -> neues Token -> klappt.
    fresh = await _mfa_token(client)
    assert (await _mfa(client, fresh, pyotp.TOTP(secret).now())).status_code == 200


@pytest.mark.asyncio
async def test_wrong_mfa_codes_count_towards_the_login_lock(client, db_session):
    """Sonst liesse sich mit dem richtigen Passwort ueber immer neue Tokens doch
    beliebig oft raten."""
    secret = await _enable_totp(client)
    wrong = _wrong_code(secret)
    per_token = login_limit.MAX_MFA_FAILURES
    for _ in range(login_limit.MAX_FAILURES_PER_USER // per_token):
        mfa_token = await _mfa_token(client)
        for _ in range(per_token):
            await _mfa(client, mfa_token, wrong)

    r = await _login(client)
    assert r.status_code == 429
    assert r.json()["detail"].startswith("Zu viele Fehlversuche.")

    # Von einer Adresse greifen beide Grenzen zugleich: die fuer (Adresse, Name) und die je Konto. Das Protokoll
    # nennt dann die Fenster beider Grenzen, nicht nur die 5 Minuten.
    (locked,) = await _audit(db_session, "login.locked")
    assert locked.detail["scopes"] == ["user", "account"]
    assert locked.detail["window_seconds"] == login_limit.WINDOW_SECONDS
    assert locked.detail["account_window_seconds"] == login_limit.ACCOUNT_WINDOW_SECONDS
    assert locked.detail["day_window_seconds"] == login_limit.ACCOUNT_DAY_SECONDS


# ---------------------------------------------------------------------------
# Code und mfa_token gelten nur einmal; Sperre je Konto
# ---------------------------------------------------------------------------


@pytest.fixture
def totp_clock(monkeypatch):
    """Die TOTP-Uhr des Servers; `now[0]` verschieben = naechster Zeitschritt."""
    from nodvard_deck.services import auth as auth_service

    now = [time.time()]
    monkeypatch.setattr(auth_service, "_totp_now", lambda: now[0])
    return now


@pytest.mark.asyncio
async def test_used_totp_code_is_rejected_for_the_same_and_for_a_new_token(client, totp_clock):
    secret = await _enable_totp(client, totp_clock[0])
    code = pyotp.TOTP(secret).at(totp_clock[0])
    first = await _mfa_token(client)
    assert (await _mfa(client, first, code)).status_code == 200

    # Derselbe Code mit einem neuen Anmeldeschritt: abgewiesen, mit klarem Hinweis.
    second = await _mfa_token(client)
    r = await _mfa(client, second, code)
    assert r.status_code == 401
    assert "schon benutzt" in r.json()["detail"]

    # Der Code des naechsten Zeitschritts geht (mit demselben Token, der Fehlversuch hat es nicht verbraucht).
    totp_clock[0] += 30
    assert (await _mfa(client, second, pyotp.TOTP(secret).at(totp_clock[0]))).status_code == 200


@pytest.mark.asyncio
async def test_older_step_than_the_last_used_is_rejected(client, totp_clock):
    secret = await _enable_totp(client, totp_clock[0])
    newer = pyotp.TOTP(secret).at(totp_clock[0] + 30)
    older = pyotp.TOTP(secret).at(totp_clock[0] - 30)
    assert (await _mfa(client, await _mfa_token(client), newer)).status_code == 200
    assert (await _mfa(client, await _mfa_token(client), older)).status_code == 401


@pytest.mark.asyncio
async def test_mfa_token_works_only_once(client, totp_clock):
    secret = await _enable_totp(client, totp_clock[0])
    token = await _mfa_token(client)
    assert (await _mfa(client, token, pyotp.TOTP(secret).at(totp_clock[0]))).status_code == 200
    totp_clock[0] += 30
    r = await _mfa(client, token, pyotp.TOTP(secret).at(totp_clock[0]))
    assert r.status_code == 401
    assert "erneut an" in r.json()["detail"]


@pytest.mark.asyncio
async def test_used_code_is_logged_as_replay(client, db_session, totp_clock):
    secret = await _enable_totp(client, totp_clock[0])
    code = pyotp.TOTP(secret).at(totp_clock[0])
    assert (await _mfa(client, await _mfa_token(client), code)).status_code == 200
    assert (await _mfa(client, await _mfa_token(client), code)).status_code == 401
    failed = await _audit(db_session, "mfa.failed")
    assert [e.detail for e in failed] == [{"replayed": True}]


@pytest.mark.asyncio
async def test_wrong_codes_from_many_addresses_lock_the_account(client, db_session, clock):
    from nodvard_deck.models import Notification

    secret = await _enable_totp(client)
    wrong = _wrong_code(secret)

    # Zwei fremde Adressen, je ein Token mit fuenf falschen Codes: je Adresse noch lange nicht gesperrt.
    for ip in ("192.168.2.60", "192.168.2.61"):
        async with _other_ip_client(ip) as other:
            token = await _mfa_token(other)
            for _ in range(login_limit.MAX_MFA_FAILURES):
                await _mfa(other, token, wrong)

    # Eine dritte Adresse mit dem richtigen Passwort UND dem richtigen Code: das Konto ist gesperrt.
    async with _other_ip_client("192.168.2.62") as third:
        token = await _mfa_token(third)
        r = await _mfa(third, token, pyotp.TOTP(secret).now())
        assert r.status_code == 429
        assert "Retry-After" in r.headers

    locked = await _audit(db_session, "login.locked")
    assert [e.detail["scopes"] for e in locked] == [["account"]]
    assert locked[0].detail["window_seconds"] == login_limit.ACCOUNT_WINDOW_SECONDS
    assert locked[0].detail["account_window_seconds"] == login_limit.ACCOUNT_WINDOW_SECONDS
    assert locked[0].detail["day_window_seconds"] == login_limit.ACCOUNT_DAY_SECONDS
    notes = (await db_session.execute(select(Notification))).scalars().all()
    assert [n.title for n in notes] == ["Zwei-Faktor-Code wird durchprobiert"]
    # Meldung und Protokoll sagen „Zwei-Faktor“, nicht „2FA“ (wie alle anderen Texte der Anmeldung).
    assert "2FA" not in notes[0].body
    # Das Passwort ändern verlangt jetzt einen Code, und der aus der App ist gesperrt: Die Meldung verspricht nur den
    # Weg, der geht (Wiederherstellungs-Code), nicht mehr „ändern geht auch während der Sperre“.
    assert "ändere gleich dein Passwort. Dafür und fürs Anmelden brauchst du in der Zeit einen Wiederherstellungs-Code" in notes[0].body
    assert "während der Sperre" not in notes[0].body
    assert "Bestätigungen mit dem Code aus der App" in notes[0].body
    assert "2FA" not in locked[0].reason

    # Nach dem Fenster geht es wieder.
    clock[0] += login_limit.ACCOUNT_WINDOW_SECONDS + 1
    async with _other_ip_client("192.168.2.63") as fourth:
        token = await _mfa_token(fourth)
        assert (await _mfa(fourth, token, pyotp.TOTP(secret).now())).status_code == 200


def test_account_day_limit_holds_beyond_the_short_window(clock):
    first = login_limit.begin("192.168.2.1", "nico", mfa_token="t0", account="u1")
    login_limit.failed(first)
    for i in range(1, login_limit.MAX_MFA_FAILURES_PER_ACCOUNT_DAY):
        clock[0] += login_limit.ACCOUNT_WINDOW_SECONDS  # nie mehr als 1 je Kurzfenster
        login_limit.failed(login_limit.begin(f"192.168.2.{i + 1}", "nico", mfa_token=f"t{i}", account="u1"))
    with pytest.raises(login_limit.Locked) as err:
        login_limit.begin("192.168.2.99", "nico", mfa_token="neu", account="u1")
    assert err.value.retry_after > login_limit.ACCOUNT_WINDOW_SECONDS
    # Ein anderes Konto ist nicht betroffen.
    login_limit.begin("192.168.2.99", "anna", mfa_token="neu2", account="u2")


@pytest.mark.asyncio
async def test_recovery_code_still_works_while_the_account_is_locked(client, db_session):
    """Wer das Passwort kennt, kann das Konto ueber falsche sechsstellige Codes sperren. Der
    Besitzer kommt dann mit einem Wiederherstellungs-Code trotzdem hinein, und falsche
    Wiederherstellungs-Codes zaehlen nicht zur Sperre je Konto."""
    await _bootstrap(client)
    token = (await _login(client)).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    secret = (await client.post("/api/v1/me/totp/setup", json={"current_password": PASSWORD}, headers=headers)).json()["secret"]
    confirm = await client.post("/api/v1/me/totp/confirm", json={"code": setup_confirm_code(secret)}, headers=headers)
    recovery_codes = confirm.json()["recovery_codes"]
    wrong = _wrong_code(secret)

    for ip in ("192.168.2.70", "192.168.2.71"):
        async with _other_ip_client(ip) as other:
            mfa_token = await _mfa_token(other)
            for _ in range(login_limit.MAX_MFA_FAILURES):
                await _mfa(other, mfa_token, wrong)

    async with _other_ip_client("192.168.2.72") as owner:
        mfa_token = await _mfa_token(owner)
        assert (await _mfa(owner, mfa_token, pyotp.TOTP(secret).now())).status_code == 429
        # Falsche Wiederherstellungs-Codes: 401, nicht 429, und sie verlaengern die Sperre nicht.
        assert (await _mfa(owner, mfa_token, "AAAAA-AAAAA")).status_code == 401
        assert (await _mfa(owner, mfa_token, recovery_codes[0])).status_code == 200


def test_used_mfa_tokens_are_swept_after_their_lifetime(clock):
    """Verbrauchte `mfa_token` werden nur aufgehoben, solange ein Token ueberhaupt gelten kann --
    auch wenn sonst kaum Eintraege anfallen (viele erfolgreiche Anmeldungen ueber Monate)."""
    for i in range(login_limit._SWEEP_THRESHOLD + 1):
        attempt = login_limit.begin("192.168.2.5", "nico", mfa_token=f"tok{i}", account="u1")
        assert login_limit.claim_success(attempt)
        login_limit.succeeded(attempt)
    clock[0] += login_limit.MFA_ENTRY_TTL_SECONDS + 1
    login_limit.begin("192.168.2.5", "nico", mfa_token="frisch", account="u1")
    assert len(login_limit._mfa_used) == 0


@pytest.mark.parametrize(("ip", "bucket"), [
    ("192.0.2.7", "192.0.2.7"),
    ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
    ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
    ("fe80::1%eth0", "fe80::/64"),
    ("::ffff:192.0.2.7", "192.0.2.7"),
    ("::1", "::/64"),
    (None, "unbekannt"),
    ("konto:u1", "konto:u1"),
])
def test_ip_bucket_counts_ipv6_per_64(ip, bucket):
    assert login_limit.ip_bucket(ip) == bucket


def test_ipv6_neighbours_in_one_64_share_the_lock_but_the_log_keeps_the_real_address(clock):
    """Nicos Entscheidung: Ein Anschluss bekommt meist ein ganzes /64 -- mit jeder neuen Adresse daraus faenge die Sperre
    sonst von vorn an."""
    for i in range(login_limit.MAX_FAILURES_PER_USER):
        attempt = login_limit.begin(f"2001:db8:1:2::{i + 1:x}", "nico")
        assert attempt.ip == f"2001:db8:1:2::{i + 1:x}"
        login_limit.failed(attempt)
    with pytest.raises(login_limit.Locked):
        login_limit.begin("2001:db8:1:2:ffff::99", "nico")
    # Ein anderes /64 ist nicht betroffen.
    login_limit.begin("2001:db8:1:3::1", "nico")


def test_ipv4_counts_per_address(clock):
    for _ in range(login_limit.MAX_FAILURES_PER_USER):
        login_limit.failed(login_limit.begin("192.0.2.7", "nico"))
    with pytest.raises(login_limit.Locked):
        login_limit.begin("::ffff:192.0.2.7", "nico")
    login_limit.begin("192.0.2.8", "nico")


@pytest.mark.asyncio
async def test_ipv6_lock_names_the_network_and_logs_the_real_address(client, db_session):
    await _bootstrap(client)
    for i in range(login_limit.MAX_FAILURES_PER_IP):
        async with _other_ip_client(f"2001:db8:5:6::{i + 1:x}") as neighbour:
            assert (await _login(neighbour, username=f"user{i}", password="x")).status_code == 401
    async with _other_ip_client("2001:db8:5:6::ffff") as same_net:
        assert (await _login(same_net)).status_code == 429
    async with _other_ip_client("2001:db8:5:7::1") as other_net:
        assert (await _login(other_net)).status_code == 200
    locked = await _audit(db_session, "login.locked")
    assert len(locked) == 1
    assert locked[0].detail["network"] == "2001:db8:5:6::/64"
    assert locked[0].ip == f"2001:db8:5:6::{login_limit.MAX_FAILURES_PER_IP:x}"
    assert "aus diesem Netz" in locked[0].reason


def test_name_wait_doubles_up_to_the_cap():
    assert [login_limit.name_wait(n) for n in range(5)] == [0, 2, 4, 8, 16]
    assert login_limit.name_wait(40) == 5 * 60


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "10.1.2.3", "172.20.0.5", "192.168.2.72", "169.254.1.1", "100.100.1.1", "::1", "fd00::1",
     "fe80::1%eth0", "::ffff:192.168.1.5"],
)
def test_local_networks_are_not_foreign(ip):
    assert not login_limit.is_foreign(ip)


@pytest.mark.parametrize("ip", [None, "", "unbekannt", "testclient"])
def test_without_a_known_address_nobody_is_braked(ip):
    assert not login_limit.is_foreign(ip)


@pytest.mark.parametrize("ip", ["203.0.113.5", "8.8.8.8", "2001:db8::1", "::ffff:203.0.113.5"])
def test_other_networks_are_foreign(ip):
    assert login_limit.is_foreign(ip)


def test_name_brake_waits_per_network_and_forgets_after_a_day(clock):
    for i in range(login_limit.NAME_FREE_FAILURES):
        login_limit.failed(login_limit.begin(f"203.0.113.{i + 1}", "nico", brake_name=True))
    with pytest.raises(login_limit.Locked) as err:
        login_limit.begin("203.0.113.1", "nico", brake_name=True)
    assert err.value.retry_after == login_limit.NAME_FIRST_WAIT_SECONDS
    # Ein Netz, aus dem gerade niemand rät, kommt sofort dran.
    assert login_limit.begin("198.51.100.1", "nico", brake_name=True).braked
    assert not login_limit.begin("192.168.1.5", "nico").braked

    clock[0] += login_limit.NAME_WINDOW_SECONDS
    for _ in range(login_limit.NAME_FREE_FAILURES - 1):
        login_limit.failed(login_limit.begin("203.0.113.1", "nico", brake_name=True))
        clock[0] += login_limit.WINDOW_SECONDS
    assert login_limit.begin("203.0.113.1", "nico", brake_name=True).braked


def test_correct_password_does_not_count_for_the_name(clock):
    for i in range(login_limit.NAME_FREE_FAILURES - 1):
        login_limit.failed(login_limit.begin(f"203.0.113.{i + 1}", "nico", brake_name=True))
    login_limit.succeeded(login_limit.begin("203.0.113.40", "nico", brake_name=True))
    login_limit.release(login_limit.begin("203.0.113.41", "nico", brake_name=True))

    login_limit.begin("203.0.113.1", "nico", brake_name=True)
    assert login_limit.begin("203.0.113.40", "nico", brake_name=True).braked
    assert login_limit.begin("203.0.113.41", "nico", brake_name=True).braked
    with pytest.raises(login_limit.Locked):
        login_limit.begin("203.0.113.2", "nico", brake_name=True)


def test_taking_back_an_attempt_keeps_the_later_one_from_the_same_network(clock):
    key = (login_limit._name_slot("nico"), "203.0.113.50")
    first = login_limit.begin("203.0.113.50", "nico", brake_name=True)
    clock[0] += 1
    second = login_limit.begin("203.0.113.50", "nico", brake_name=True)

    login_limit.release(first)
    assert login_limit._name_net(key, clock[0]) == (second.ts, 1)
    login_limit.release(second)
    assert login_limit._name_net(key, clock[0]) is None


def test_many_names_and_networks_fill_fixed_tables(clock, monkeypatch):
    monkeypatch.setattr(login_limit, "_SWEEP_THRESHOLD", 10**9)
    monkeypatch.setattr(login_limit, "MAX_TRACKED_PASSWORD_ATTEMPTS", 2 * login_limit.NAME_NETWORKS)
    for i in range(3 * login_limit.NAME_NETWORKS):
        try:
            login_limit.begin(f"2001:db8:{i // 65536:x}:{i % 65536:x}::1", f"name{i}", brake_name=True)
        except login_limit.Locked:
            pass
    assert len(login_limit._pending_by_name) <= login_limit.NAME_SLOTS
    assert len(login_limit._name_attempts) == login_limit.MAX_TRACKED_PASSWORD_ATTEMPTS
    for attempt in list(login_limit._name_attempts):
        login_limit.failed(attempt)
    assert len(login_limit._by_name) <= login_limit.NAME_SLOTS
    assert len(login_limit._name_nets) == login_limit.NAME_NETWORKS


async def _login_from(ip: str, username="nico", password=PASSWORD):
    async with _other_ip_client(ip) as other:
        return await _login(other, username=username, password=password)


@pytest.mark.parametrize("network", ["2001:db8:42:{:x}::1", "198.51.100.{}"])
@pytest.mark.parametrize("account_state", ["active", "unknown", "disabled"])
@pytest.mark.asyncio
async def test_password_limit_blocks_rotating_networks(client, db_session, clock, monkeypatch, network, account_state):
    from nodvard_deck.core import security
    from nodvard_deck.models import User

    await _bootstrap(client)
    username = "niemand" if account_state == "unknown" else "nico"
    if account_state == "disabled":
        user = (await db_session.execute(select(User))).scalars().one()
        user.is_active = False
        await db_session.commit()

    for i in range(30):
        typed = username if i % 2 else f" {username.upper()} "
        r = await _login_from(network.format(i + 1), username=typed, password="falsch")
        assert r.status_code == 401
        clock[0] += 1

    calls = []
    real_verify = security.verify_password
    monkeypatch.setattr(security, "verify_password", lambda *a, **k: calls.append(1) or real_verify(*a, **k))
    r = await _login_from(network.format(100), username=username)
    assert r.status_code == 429
    assert r.headers["Retry-After"] == "270"
    assert calls == []
    # Aus dem Heimnetz gilt die Grenze nicht: Raten aus fremden Netzen sperrt dort niemanden aus.
    assert (await _login(client, username=username)).status_code == (200 if account_state == "active" else 401)
    locked = [e for e in await _audit(db_session, "login.locked") if "password" in e.detail["scopes"]]
    assert len(locked) == 1
    assert locked[0].detail["window_seconds"] == 300
    assert "über alle Adressen" in locked[0].reason
    assert len(await _audit(db_session, "login.failed")) == (30 if account_state == "active" else 31)

    clock[0] += 270
    r = await _login_from(network.format(100), username=username)
    assert r.status_code == (200 if account_state == "active" else 401)


@pytest.mark.asyncio
async def test_password_limit_keeps_failures_after_success(client, clock, monkeypatch):
    monkeypatch.setattr(login_limit, "_PROCESS_KEY", b"password-limit-test")
    await _bootstrap(client)
    for i in range(30):
        assert (await _login_from(f"2001:db8:43:{i + 1:x}::1", password="falsch")).status_code == 401
        if i in (8, 17, 26):
            assert (await _login_from("198.51.100.43")).status_code == 200
    assert (await _login_from("198.51.100.44")).status_code == 429
    assert (await _login_from("198.51.100.44", username="anderer-name", password="x")).status_code == 401
    assert (await _login_from("192.168.43.2")).status_code == 200


@pytest.mark.asyncio
async def test_password_limit_releases_mfa_and_busy_hashing(client, clock, monkeypatch):
    from nodvard_deck.core import security

    await _enable_totp(client)
    for i in range(29):
        assert (await _login_from(f"2001:db8:44:{i + 1:x}::1", password="falsch")).status_code == 401
    for _ in range(3):
        assert (await _login_from("198.51.100.41")).status_code == 202

    async def busy(*_, **__):
        raise security.HashingBusy

    with monkeypatch.context() as m:
        m.setattr(security, "verify_password_async", busy)
        assert (await _login_from("198.51.100.42", password="falsch")).status_code == 503
    assert (await _login_from("198.51.100.43", password="falsch")).status_code == 401
    assert (await _login_from("198.51.100.44")).status_code == 429
    assert (await _login_from("192.168.44.4")).status_code == 202


async def _fill_known_password_share(clock):
    for i in range(1, 6):
        ip = f"2001:db8:47:{i:x}::1"
        for tries in range(5):
            clock[0] += login_limit.name_wait(tries)
            assert (await _login_from(ip, password="falsch")).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(("failures", "status"), [(1, 200), (2, 429)])
async def test_password_reserve_after_old_failures(client, clock, failures, status):
    await _bootstrap(client)
    ip = "198.51.100.55"
    for _ in range(failures):
        assert (await _login_from(ip, password="falsch")).status_code == 401
    clock[0] += 3600
    await _fill_known_password_share(clock)
    assert (await _login_from("2001:db8:47:1::1")).status_code == 429
    assert (await _login_from(ip)).status_code == status


@pytest.mark.asyncio
async def test_busy_hashing_keeps_password_networks_when_history_is_full(client, clock, monkeypatch):
    from nodvard_deck.core import security

    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 6)
    monkeypatch.setattr(login_limit, "_PASSWORD_HISTORY_SHARDS", 1)
    await _bootstrap(client)
    ip = "198.51.100.55"
    for _ in range(2):
        assert (await _login_from(ip, password="falsch")).status_code == 401
    clock[0] += 3600
    await _fill_known_password_share(clock)
    assert len(login_limit._repeated_password_nets[0]) == login_limit.NAME_NETWORKS

    async def busy(*_, **__):
        raise security.HashingBusy

    with monkeypatch.context() as m:
        m.setattr(security, "verify_password_async", busy)
        assert (await _login_from("198.51.100.56")).status_code == 503
    assert (await _login_from(ip)).status_code == 429


@pytest.mark.asyncio
async def test_busy_hashing_keeps_the_name_brake_at_capacity(client, clock, monkeypatch):
    from nodvard_deck.core import security

    monkeypatch.setattr(login_limit, "NAME_NETWORKS", 1)
    monkeypatch.setattr(login_limit, "NAME_FREE_FAILURES", 1)
    await _bootstrap(client)
    ip = "198.51.100.55"
    assert (await _login_from(ip, password="falsch")).status_code == 401

    async def busy(*_, **__):
        raise security.HashingBusy

    with monkeypatch.context() as m:
        m.setattr(security, "verify_password_async", busy)
        assert (await _login_from("198.51.100.56")).status_code == 503
    response = await _login_from(ip)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == str(login_limit.NAME_FIRST_WAIT_SECONDS)


@pytest.mark.asyncio
async def test_password_limit_blocks_before_database_access(client, test_settings, clock):
    from nodvard_deck.services import auth as auth_service

    class NoDatabase:
        def __getattr__(self, name):
            raise AssertionError(f"Datenbank benutzt: {name}")

    await _bootstrap(client)
    for i in range(30):
        assert (await _login_from(f"2001:db8:46:{i:x}::1", password="falsch")).status_code == 401
    with pytest.raises(auth_service.TooManyAttempts):
        await auth_service.login(NoDatabase(), test_settings, username="nico", password=PASSWORD, ip="198.51.100.46")


async def _guess(count: int, username="nico", first: int = 1):
    for i in range(first, first + count):
        assert (await _login_from(f"203.0.113.{i}", username=username, password="falsch")).status_code == 401


@pytest.mark.asyncio
async def test_guessing_from_many_networks_brakes_each_of_them(client, db_session, clock):
    from nodvard_deck.models import Notification

    await _bootstrap(client)
    await _guess(login_limit.NAME_FREE_FAILURES)

    r = await _login_from("203.0.113.1")
    assert r.status_code == 429
    assert r.headers["Retry-After"] == str(login_limit.NAME_FIRST_WAIT_SECONDS)
    locked = await _audit(db_session, "login.locked")
    assert [e.detail["scopes"] for e in locked] == [["name"]]
    assert locked[0].detail["window_seconds"] == login_limit.NAME_WINDOW_SECONDS
    assert locked[0].reason.startswith("Anmeldung gebremst: ")
    notes = (await db_session.execute(select(Notification))).scalars().all()
    assert [n.title for n in notes] == ["Passwort wird durchprobiert"]
    assert "schalte Zwei-Faktor ein" in notes[0].body
    assert "Nach 20 Fehlversuchen aus bekannten Netzen in 5 Minuten" in notes[0].body
    assert "Für Netze ohne kürzliche oder wiederholte Fehlversuche bleiben Plätze frei" in notes[0].body
    assert "Nach 30 falschen Passwörtern in 5 Minuten" in notes[0].body
    assert "alle fremden Netze" in notes[0].body
    assert "auch mit dem richtigen Passwort" in notes[0].body

    clock[0] += login_limit.NAME_FIRST_WAIT_SECONDS
    assert (await _login_from("203.0.113.1", password="falsch")).status_code == 401
    r = await _login_from("203.0.113.1")
    assert r.status_code == 429
    assert r.headers["Retry-After"] == str(2 * login_limit.NAME_FIRST_WAIT_SECONDS)
    # Ein Eintrag und eine Meldung je Bremse, nicht je Versuch; nach dem Zeitfenster gibt es beides neu.
    assert len(await _audit(db_session, "login.locked")) == 1
    clock[0] += login_limit.NAME_WINDOW_SECONDS
    await _guess(login_limit.NAME_FREE_FAILURES, first=120)
    assert len(await _audit(db_session, "login.locked")) == 2
    assert len((await db_session.execute(select(Notification))).scalars().all()) == 2


@pytest.mark.asyncio
async def test_nobody_can_lock_the_owner_out(client, clock):
    await _bootstrap(client)
    await _guess(login_limit.NAME_FREE_FAILURES)
    for i in range(1, login_limit.NAME_FREE_FAILURES + 1):
        assert (await _login_from(f"203.0.113.{i}")).status_code == 429

    assert (await _login_from("198.51.100.7")).status_code == 200
    assert (await _login_from("192.168.2.20")).status_code == 200
    assert (await _login(client)).status_code == 200
    # Vertippt er sich im fremden Netz, wartet er nur so lange, wie es seine eigenen Versuche dort ergeben.
    assert (await _login_from("198.51.100.8", password="falsch")).status_code == 401
    r = await _login_from("198.51.100.8")
    assert r.status_code == 429
    assert r.headers["Retry-After"] == str(login_limit.NAME_FIRST_WAIT_SECONDS)
    clock[0] += login_limit.NAME_FIRST_WAIT_SECONDS
    assert (await _login_from("198.51.100.8")).status_code == 200


@pytest.mark.asyncio
async def test_local_networks_are_never_braked(client, db_session, clock):
    await _bootstrap(client)
    for i in range(1, login_limit.NAME_FREE_FAILURES + 2):
        assert (await _login_from(f"192.168.2.{i}", password="falsch")).status_code == 401
    assert (await _login_from("192.168.2.1", password="falsch")).status_code == 401
    assert (await _login_from("192.168.2.1")).status_code == 200
    assert await _audit(db_session, "login.locked") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_network", [False, True])
async def test_a_login_with_the_second_factor_clears_its_network(client, totp_clock, clock, monkeypatch, changed_network):
    secret = await _enable_totp(client, totp_clock[0])
    ip = "203.0.113.30"
    mfa_ip = "203.0.113.31" if changed_network else ip
    key = (login_limit._name_slot("nico"), login_limit.ip_bucket(ip))
    for _ in range(3):
        assert (await _login_from(ip, password="falsch")).status_code == 401
    if changed_network:
        for _ in range(2):
            assert (await _login_from(mfa_ip, password="falsch")).status_code == 401
    clock[0] += login_limit.WINDOW_SECONDS

    async with _other_ip_client(ip) as other:
        mfa_token = await _mfa_token(other)
    assert login_limit._name_nets[key][1] == 3
    async with _other_ip_client(mfa_ip) as other:
        assert (await _mfa(other, mfa_token, pyotp.TOTP(secret).at(totp_clock[0]))).status_code == 200

    monkeypatch.setattr(login_limit, "MAX_PASSWORD_FAILURES_KNOWN_NETS", 1)
    for _ in range(2):
        assert (await _login_from("198.51.100.55", password="falsch")).status_code == 401
    assert (await _login_from(ip)).status_code == 202
    if changed_network:
        assert (await _login_from(mfa_ip)).status_code == 429
    assert key not in login_limit._name_nets


@pytest.mark.asyncio
async def test_right_password_of_a_2fa_account_and_busy_hashing_do_not_count(client, monkeypatch, clock):
    from nodvard_deck.core import security

    await _enable_totp(client)
    await _guess(login_limit.NAME_FREE_FAILURES - 1)
    assert (await _login_from("203.0.113.50")).status_code == 202

    async def _busy(*_, **__):
        raise security.HashingBusy

    with monkeypatch.context() as m:
        m.setattr(security, "verify_password_async", _busy)
        assert (await _login_from("203.0.113.51", password="falsch")).status_code == 503
    assert (await _login_from("203.0.113.52", password="falsch")).status_code == 401
    assert (await _login_from("203.0.113.52")).status_code == 429
    assert (await _login_from("203.0.113.50")).status_code == 202


@pytest.mark.asyncio
async def test_unknown_names_are_braked_the_same_way(client, db_session, clock):
    from nodvard_deck.models import Notification

    await _bootstrap(client)
    await _guess(login_limit.NAME_FREE_FAILURES, username="niemand")
    r = await _login_from("203.0.113.1", username="niemand", password="x")
    assert r.status_code == 429
    assert r.headers["Retry-After"] == str(login_limit.NAME_FIRST_WAIT_SECONDS)
    assert (await db_session.execute(select(Notification))).scalars().all() == []


@pytest.mark.asyncio
async def test_the_guessing_notice_comes_after_the_answer(client, db_session, test_settings, clock):
    from nodvard_deck.models import Notification
    from nodvard_deck.services import auth as auth_service

    await _bootstrap(client)
    await _guess(login_limit.NAME_FREE_FAILURES - 1)
    with pytest.raises(auth_service.InvalidCredentials) as err:
        await auth_service.login(db_session, test_settings, username="nico", password="falsch", ip="203.0.113.60")
    assert (await db_session.execute(select(Notification))).scalars().all() == []
    await err.value.after()
    assert [n.title for n in (await db_session.execute(select(Notification))).scalars().all()] == [
        "Passwort wird durchprobiert"
    ]


@pytest.mark.asyncio
async def test_the_answer_is_sent_before_the_guessing_notice(client, monkeypatch, clock):
    from nodvard_deck.main import app
    from nodvard_deck.services import notifications

    await _bootstrap(client)
    await _guess(login_limit.NAME_FREE_FAILURES - 1)
    events: list = []

    async def _notify(*_, **__):
        events.append("meldung")

    monkeypatch.setattr(notifications, "send", _notify)
    body = b'{"username": "nico", "password": "falsch"}'
    answered = asyncio.Event()
    requests = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if requests:
            return requests.pop()
        await answered.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            events.append(message["status"])
        elif message["type"] == "http.response.body" and not message.get("more_body"):
            events.append("antwort")
            answered.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/api/v1/auth/login", "raw_path": b"/api/v1/auth/login", "root_path": "", "query_string": b"",
        "headers": [(b"host", b"test"), (b"content-type", b"application/json"), (b"content-length", b"%d" % len(body))],
        "client": ("203.0.113.60", 4711), "server": ("test", 80),
    }
    await app(scope, receive, send)
    assert events == [401, "antwort", "meldung"]


@pytest.mark.asyncio
async def test_a_failing_guessing_notice_does_not_break_anything(monkeypatch):
    from nodvard_deck.services import auth as auth_service

    def _no_database():
        raise RuntimeError("Datenbank weg")

    monkeypatch.setattr(auth_service, "session_scope", _no_database)
    await auth_service._report_password_guessing("irgendwer")


@pytest.mark.asyncio
async def test_a_braked_attempt_does_not_touch_the_database(client, test_settings, clock):
    from nodvard_deck.services import auth as auth_service

    class _NoDatabase:
        def __getattr__(self, name):
            raise AssertionError(f"Datenbank benutzt: {name}")

    await _bootstrap(client)
    for name, first in (("nico", 1), ("niemand", 30)):
        await _guess(login_limit.NAME_FREE_FAILURES, username=name, first=first)
        with pytest.raises(auth_service.TooManyAttempts):
            await auth_service.login(
                _NoDatabase(), test_settings, username=name, password="x", ip=f"203.0.113.{first}"
            )


@pytest.mark.asyncio
async def test_guessing_from_few_foreign_addresses_does_not_lock_out_the_owner_at_home(client, db_session, clock):
    """30 falsche Passwörter aus fremden Adressen sperren den Besitzer nicht im Heimnetz aus."""
    await _bootstrap(client)
    # Die Bremse je Name lässt jedes fremde Netz ab dem zweiten Versuch warten, deshalb je Versuch eine neue Adresse.
    ips = ["203.0.113.71"] * login_limit.NAME_FREE_FAILURES + [f"203.0.113.{100 + i}" for i in range(20)]
    for ip in ips:
        assert (await _login_from(ip, password="falsch")).status_code == 401
        clock[0] += 1
    # Aus fremden Netzen geht es nicht weiter, auch nicht mit dem richtigen Passwort.
    assert (await _login_from("203.0.113.74")).status_code == 429
    assert (await _login_from("2001:db8:74::1")).status_code == 429
    # Aus dem Heimnetz, über VPN und auf dem Gerät selbst kommt der Besitzer hinein.
    for ip in ("192.168." + "178.20", "100.101.102.103", "fd00::20", "127.0.0.1"):
        assert (await _login_from(ip)).status_code == 200, ip
    locked = [e for e in await _audit(db_session, "login.locked") if "password" in e.detail["scopes"]]
    assert len(locked) == 1


@pytest.mark.asyncio
async def test_failures_from_home_do_not_count_for_the_limit_across_addresses(client, clock):
    await _bootstrap(client)
    for i in range(login_limit.MAX_PASSWORD_FAILURES_PER_NAME):
        assert (await _login_from(f"192.168.45.{i + 1}", password="falsch")).status_code == 401
    assert (await _login_from("198.51.100.45")).status_code == 200
