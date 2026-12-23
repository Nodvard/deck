"""TOTP-Grundgeruest: Setup -> Confirm -> aktiv -> Disable, plus der Login-Umweg ueber
/auth/mfa. Spielt exakt den Flow nach, der beim manuellen Boot-Test verifiziert wurde.
"""

from __future__ import annotations

import pyotp
import pytest
from totp_helpers import setup_confirm_code


async def _bootstrap_and_login(client, username="nico", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    return login.json()["access_token"]


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_totp_setup_returns_secret_and_uri(client):
    token = await _bootstrap_and_login(client)
    r = await client.post("/api/v1/me/totp/setup", json={"current_password": "correct-horse-battery"}, headers=_auth_header(token))
    assert r.status_code == 200
    body = r.json()
    assert len(body["secret"]) >= 16
    assert body["otpauth_uri"].startswith("otpauth://totp/")
    assert "issuer=Nodvard%20Deck" in body["otpauth_uri"]


@pytest.mark.asyncio
async def test_totp_confirm_wrong_code_rejected(client):
    token = await _bootstrap_and_login(client)
    await client.post("/api/v1/me/totp/setup", json={"current_password": "correct-horse-battery"}, headers=_auth_header(token))
    r = await client.post(
        "/api/v1/me/totp/confirm", json={"code": "000000"}, headers=_auth_header(token)
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_totp_full_lifecycle(client):
    """Setup -> Confirm -> totp_enabled=true -> Login verlangt jetzt MFA -> Disable ->
    Login geht wieder ohne MFA. Identisch zum manuell verifizierten Boot-Test-Ablauf."""
    token = await _bootstrap_and_login(client)

    setup = (await client.post("/api/v1/me/totp/setup", json={"current_password": "correct-horse-battery"}, headers=_auth_header(token))).json()
    secret = setup["secret"]
    code = setup_confirm_code(secret)

    confirm = await client.post(
        "/api/v1/me/totp/confirm", json={"code": code}, headers=_auth_header(token)
    )
    assert confirm.status_code == 200
    assert len(confirm.json()["recovery_codes"]) == 10
    recovery_code = confirm.json()["recovery_codes"][0]

    me = await client.get("/api/v1/me", headers=_auth_header(token))
    assert me.json()["totp_enabled"] is True

    login = await client.post(
        "/api/v1/auth/login",
        json={"username": "nico", "password": "correct-horse-battery"},
    )
    assert login.status_code == 202
    assert login.json()["mfa_required"] is True
    mfa_token = login.json()["mfa_token"]

    mfa_wrong = await client.post(
        "/api/v1/auth/mfa", json={"mfa_token": mfa_token, "code": "000000"}
    )
    assert mfa_wrong.status_code == 401

    fresh_code = pyotp.TOTP(secret).now()
    mfa_ok = await client.post(
        "/api/v1/auth/mfa", json={"mfa_token": mfa_token, "code": fresh_code}
    )
    assert mfa_ok.status_code == 200
    assert mfa_ok.json()["access_token"]
    new_token = mfa_ok.json()["access_token"]

    # Abschalten verlangt ausser dem Passwort einen Code; der App-Code von eben gilt nur einmal, also ein
    # Wiederherstellungs-Code.
    disable = await client.request(
        "DELETE", "/api/v1/me/totp", json={"current_password": "correct-horse-battery", "totp_code": recovery_code},
        headers=_auth_header(new_token),
    )
    assert disable.status_code == 204

    me2 = await client.get("/api/v1/me", headers=_auth_header(new_token))
    assert me2.json()["totp_enabled"] is False

    login_again = await client.post(
        "/api/v1/auth/login",
        json={"username": "nico", "password": "correct-horse-battery"},
    )
    assert login_again.status_code == 200, "nach Disable darf kein MFA mehr verlangt werden"


@pytest.mark.asyncio
async def test_totp_activation_permanently_completes_the_setup_reminder(client):
    token = await _bootstrap_and_login(client)
    headers = _auth_header(token)
    await client.patch("/api/v1/me/preferences", json={"totp_setup_skipped": True}, headers=headers)

    setup = await client.post(
        "/api/v1/me/totp/setup", json={"current_password": "correct-horse-battery"}, headers=headers
    )
    assert setup.status_code == 200, setup.text
    assert (await client.get("/api/v1/me/preferences", headers=headers)).json()["totp_reminder_dismissed"] is False

    # Ein begonnener oder falsch bestätigter Versuch reicht noch nicht.
    wrong = await client.post("/api/v1/me/totp/confirm", json={"code": "abcdef"}, headers=headers)
    assert wrong.status_code == 400, wrong.text
    assert (await client.get("/api/v1/me/preferences", headers=headers)).json()["totp_reminder_dismissed"] is False

    confirm = await client.post(
        "/api/v1/me/totp/confirm", json={"code": setup_confirm_code(setup.json()["secret"])}, headers=headers
    )
    assert confirm.status_code == 200, confirm.text
    assert (await client.get("/api/v1/me", headers=headers)).json()["totp_enabled"] is True
    completed = (await client.get("/api/v1/me/preferences", headers=headers)).json()
    assert completed["totp_setup_skipped"] is True
    assert completed["totp_reminder_dismissed"] is True

    disable = await client.request(
        "DELETE", "/api/v1/me/totp",
        json={"current_password": "correct-horse-battery", "totp_code": confirm.json()["recovery_codes"][0]},
        headers=headers,
    )
    assert disable.status_code == 204, disable.text
    assert (await client.get("/api/v1/me", headers=headers)).json()["totp_enabled"] is False
    assert (await client.get("/api/v1/me/preferences", headers=headers)).json()["totp_reminder_dismissed"] is True


@pytest.mark.asyncio
async def test_mfa_token_cannot_be_used_as_access_token(client):
    """Der `typ`-Claim (docs/00 D-07-Praezisierung) verhindert, dass ein kurzlebiges
    MFA-Zwischentoken faelschlich als Bearer-Access-Token akzeptiert wird."""
    token = await _bootstrap_and_login(client)
    setup = (await client.post("/api/v1/me/totp/setup", json={"current_password": "correct-horse-battery"}, headers=_auth_header(token))).json()
    code = setup_confirm_code(setup["secret"])
    await client.post("/api/v1/me/totp/confirm", json={"code": code}, headers=_auth_header(token))

    login = await client.post(
        "/api/v1/auth/login",
        json={"username": "nico", "password": "correct-horse-battery"},
    )
    mfa_token = login.json()["mfa_token"]

    r = await client.get("/api/v1/me", headers=_auth_header(mfa_token))
    assert r.status_code == 401


async def _two_sessions(client):
    await client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "nico", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"},
    )
    phone = await client.post(
        "/api/v1/auth/login",
        json={"username": "nico", "password": "correct-horse-battery", "client_type": "android"},
    )
    web = await client.post("/api/v1/auth/login", json={"username": "nico", "password": "correct-horse-battery"})
    return phone.json(), web.json()["access_token"], {"refresh_key": web.json()["refresh_key"]}


async def _start(client, token):
    setup = await client.post(
        "/api/v1/me/totp/setup", json={"current_password": "correct-horse-battery"}, headers=_auth_header(token)
    )
    return setup.json()["secret"]


@pytest.mark.asyncio
async def test_enabling_2fa_signs_out_other_sessions(client):
    phone, web, _ = await _two_sessions(client)
    secret = await _start(client, web)
    confirm = await client.post(
        "/api/v1/me/totp/confirm", json={"code": setup_confirm_code(secret)}, headers=_auth_header(web)
    )
    assert confirm.status_code == 200
    refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": phone["refresh_token"]})
    assert refreshed.status_code == 401
    assert (await client.get("/api/v1/me", headers=_auth_header(phone["access_token"]))).status_code == 401


@pytest.mark.asyncio
async def test_enabling_2fa_keeps_the_current_session(client):
    _, web, key = await _two_sessions(client)
    secret = await _start(client, web)
    await client.post("/api/v1/me/totp/confirm", json={"code": setup_confirm_code(secret)}, headers=_auth_header(web))
    assert (await client.get("/api/v1/me", headers=_auth_header(web))).status_code == 200
    assert (await client.post("/api/v1/auth/refresh", json=key)).status_code == 200


@pytest.mark.asyncio
async def test_enabling_2fa_logs_the_signed_out_sessions(client, db_session):
    from nodvard_deck.models import AuditEntry
    from sqlalchemy import select

    _, web, _ = await _two_sessions(client)
    secret = await _start(client, web)
    await client.post("/api/v1/me/totp/confirm", json={"code": setup_confirm_code(secret)}, headers=_auth_header(web))
    entry = (
        await db_session.execute(
            select(AuditEntry).where(AuditEntry.action == "auth.recovery_codes_generated")
        )
    ).scalar_one()
    assert entry.detail == {"reason": "2fa_enabled", "signed_out_sessions": 1}


@pytest.mark.asyncio
async def test_failed_2fa_confirm_signs_out_nobody(client):
    phone, web, _ = await _two_sessions(client)
    await _start(client, web)
    wrong = await client.post("/api/v1/me/totp/confirm", json={"code": "000000"}, headers=_auth_header(web))
    assert wrong.status_code == 400
    assert (await client.get("/api/v1/me", headers=_auth_header(phone["access_token"]))).status_code == 200
    refreshed = await client.post("/api/v1/auth/refresh", json={"refresh_token": phone["refresh_token"]})
    assert refreshed.status_code == 200
