"""Automatisches Einschalten verlangt bestätigte Rechte und einen passenden Anlass im Manifest."""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from nodvard_deck.models import Setting
from nodvard_deck.services import extensions as extensions_service

from extension_test_support import enable_module

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"
GENERATE = "/api/v1/hosts/{}/credentials/generate-key"


@pytest.fixture(autouse=True)
def _cleanup_sys_path():
    before = list(sys.path)
    yield
    sys.path[:] = before
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_", "lattice_ext_")):
            del sys.modules[name]


async def _owner(client, username="owner1", password="correct-horse-battery") -> dict:
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _setup(client, db_session, test_settings, *, confirmed=False) -> dict:
    headers = await _owner(client)
    if not confirmed:
        test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    if confirmed:
        record = await extensions_service.get_record(db_session, "terminal")
        assert record.manifest["enable_on"] == ["host_credential"]
        record.granted_permissions = list(record.manifest["permissions"])
        assert record.granted_permissions
    await db_session.commit()
    return headers


@pytest.fixture
def auto_enable_terminal(tmp_path, test_settings):
    """Ein Modul mit Anlass im Manifest für Diensttests."""
    directory = tmp_path / "extensions"
    terminal = directory / "terminal"
    shutil.copytree(REPO_EXTENSIONS_DIR / "terminal", terminal, ignore=shutil.ignore_patterns("frontend"))
    manifest = terminal / "extension.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8") + '\nenable_on = ["host_credential"]\n', encoding="utf-8")
    test_settings.extensions_dir = directory


async def test_dock_auto_enable_leaves_module_without_dock_mark_alone(
    db_session, test_settings, monkeypatch, auto_enable_terminal,
):
    from fastapi import FastAPI

    app = FastAPI()
    monkeypatch.setattr(test_settings, "edition", "dock")
    await extensions_service.discover_and_sync(db_session, test_settings)
    record = await extensions_service.get_record(db_session, "terminal")
    assert record.manifest["enable_on"] == ["host_credential"]
    record.granted_permissions = list(record.manifest["permissions"])
    await db_session.commit()

    assert await extensions_service.auto_enable_for(app, db_session, test_settings, "host_credential") == []
    assert record.state == "disabled" and record.last_error is None
    monkeypatch.setattr(test_settings, "edition", "deck")
    assert await extensions_service.auto_enable_for(app, db_session, test_settings, "host_credential") == ["terminal"]
    assert record.state == "enabled"
    await extensions_service.disable_extension(app, db_session, "terminal")


@pytest.mark.parametrize("confirmed", [False, True])
async def test_service_auto_enable_requires_confirmed_permissions(db_session, test_settings, auto_enable_terminal, confirmed):
    from fastapi import FastAPI

    from nodvard_deck.ext.runtime import get_extension_runtime

    await extensions_service.discover_and_sync(db_session, test_settings)
    record = await extensions_service.get_record(db_session, "terminal")
    granted = list(record.manifest["permissions"]) if confirmed else ["hosts.read"]
    record.granted_permissions = granted
    await db_session.commit()

    app = FastAPI()
    enabled = await extensions_service.auto_enable_for(app, db_session, test_settings, "host_credential")

    assert record.granted_permissions == granted
    if confirmed:
        assert enabled == ["terminal"]
        assert record.state == "enabled"
        assert "terminal" in get_extension_runtime().loaded
        await extensions_service.disable_extension(app, db_session, "terminal")
    else:
        assert enabled == []
        assert record.state == "disabled"
        assert "terminal" not in get_extension_runtime().loaded


async def test_first_credential_keeps_unconfirmed_terminal_off(client, db_session, test_settings):
    headers = await _setup(client, db_session, test_settings)
    host_id = await _host(client, headers)

    assert await _password(client, headers, host_id) == 201
    assert await _terminal_state(client, headers) == "disabled"
    assert await _audit(client, headers, "extension.auto_enabled") == []


async def _host(client, headers, name="bastel-pi") -> str:
    r = await client.post("/api/v1/hosts", json={"name": name, "address": "10.0.0.5"}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _terminal_state(client, headers) -> str:
    r = await client.get("/api/v1/extensions/terminal", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["state"]


async def _password(client, headers, host_id, kind="ssh_password") -> int:
    r = await client.post(
        f"/api/v1/hosts/{host_id}/credentials", headers=headers,
        json={"kind": kind, "username": "pi", "secret_value": "geheim-123"},
    )
    return r.status_code


async def _audit(client, headers, action: str) -> list[dict]:
    r = await client.get("/api/v1/audit", params={"action": action}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_terminal_requires_manual_enable_after_first_ssh_credential(client, db_session, test_settings):
    headers = await _setup(client, db_session, test_settings)
    assert await _terminal_state(client, headers) == "disabled"
    host_id = await _host(client, headers)

    assert await _password(client, headers, host_id) == 201
    assert await _terminal_state(client, headers) == "disabled"
    assert await _audit(client, headers, "extension.auto_enabled") == []

    result = await enable_module(client, "/api/v1/extensions/terminal/enable", headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["granted_permissions"] == ["hosts.read", "hosts.execute"]
    assert await _terminal_state(client, headers) == "enabled"
    assert await db_session.get(Setting, (extensions_service.UNTOUCHED_KEY_PREFIX + "terminal", "global", "")) is None


@pytest.mark.asyncio
async def test_generated_key_leaves_terminal_off(client, db_session, test_settings):
    headers = await _setup(client, db_session, test_settings)
    host_id = await _host(client, headers)

    r = await client.post(GENERATE.format(host_id), json={"username": "lattice"}, headers=headers)
    assert r.status_code == 201, r.text

    assert await _terminal_state(client, headers) == "disabled"


@pytest.mark.asyncio
async def test_other_extensions_without_enable_on_stay_off(client, db_session, test_settings):
    headers = await _setup(client, db_session, test_settings)
    host_id = await _host(client, headers)
    await _password(client, headers, host_id)

    states = {e["id"]: e["state"] for e in (await client.get("/api/v1/extensions", headers=headers)).json()}
    assert states["terminal"] == "disabled"
    assert states["hello-world"] == "disabled"
    assert states["system"] == "disabled"


@pytest.mark.asyncio
async def test_stays_off_when_user_switched_it_off(client, db_session, test_settings, auto_enable_terminal):
    headers = await _setup(client, db_session, test_settings, confirmed=True)
    assert (await enable_module(client, "/api/v1/extensions/terminal/enable", headers=headers)).status_code == 200
    assert (await client.post("/api/v1/extensions/terminal/disable", headers=headers)).status_code == 200
    host_id = await _host(client, headers)

    assert await _password(client, headers, host_id) == 201

    assert await _terminal_state(client, headers) == "disabled"
    assert await _audit(client, headers, "extension.auto_enabled") == []


@pytest.mark.asyncio
async def test_stays_off_when_user_switched_off_an_untouched_one(client, db_session, test_settings, auto_enable_terminal):
    headers = await _setup(client, db_session, test_settings, confirmed=True)
    assert (await client.post("/api/v1/extensions/terminal/disable", headers=headers)).status_code == 200
    host_id = await _host(client, headers)

    assert await _password(client, headers, host_id) == 201

    assert await _terminal_state(client, headers) == "disabled"


@pytest.mark.asyncio
async def test_installation_from_before_the_feature_is_left_alone(client, db_session, test_settings, auto_enable_terminal):
    headers = await _setup(client, db_session, test_settings, confirmed=True)
    row = await db_session.get(Setting, (extensions_service.UNTOUCHED_KEY_PREFIX + "terminal", "global", ""))
    assert row is not None  # neu entdeckt -> unberuehrt
    await db_session.delete(row)
    await db_session.commit()
    host_id = await _host(client, headers)

    assert await _password(client, headers, host_id) == 201

    assert await _terminal_state(client, headers) == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "state"), [("api_token", "disabled"), ("ssh_password", "enabled")])
async def test_only_ssh_credential_enables_terminal(client, db_session, test_settings, auto_enable_terminal, kind, state):
    headers = await _setup(client, db_session, test_settings, confirmed=True)
    host_id = await _host(client, headers)

    assert await _password(client, headers, host_id, kind=kind) == 201

    assert await _terminal_state(client, headers) == state


@pytest.mark.asyncio
async def test_manual_toggle_is_audited(client, db_session, test_settings):
    headers = await _setup(client, db_session, test_settings)
    await enable_module(client, "/api/v1/extensions/terminal/enable", headers=headers)
    await client.post("/api/v1/extensions/terminal/disable", headers=headers)

    enabled = await _audit(client, headers, "extension.enabled")
    disabled = await _audit(client, headers, "extension.disabled")
    assert [e["target_id"] for e in enabled] == ["terminal"]
    assert enabled[0]["detail"] == {"state": "enabled"}
    assert [e["target_id"] for e in disabled] == ["terminal"]
    assert disabled[0]["detail"] == {"state": "disabled"}


@pytest.mark.asyncio
async def test_untouched_marker_is_only_set_for_new_records(client, db_session, test_settings):
    await _setup(client, db_session, test_settings)
    keys = {
        row.key for row in (await db_session.execute(select(Setting).where(Setting.key.like("extension.untouched.%")))).scalars()
    }
    assert "extension.untouched.terminal" in keys

    # Ein zweiter Scan legt nichts neu an und stellt geloeschte Vermerke nicht wieder her.
    await db_session.delete(await db_session.get(Setting, ("extension.untouched.terminal", "global", "")))
    await db_session.commit()
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert await db_session.get(Setting, ("extension.untouched.terminal", "global", "")) is None


def test_manifest_enable_on_is_validated():
    from pydantic import ValidationError

    from nodvard_sdk import ExtensionManifest, load_manifest

    base = {"id": "demo", "name": "Demo", "version": "1", "api_version": "0.1.0", "entrypoint": "x:Y"}
    assert ExtensionManifest(**base).enable_on == []
    assert ExtensionManifest(**base, enable_on=["host_credential"]).enable_on == ["host_credential"]
    with pytest.raises(ValidationError, match="Unbekannter Anlass"):
        ExtensionManifest(**base, enable_on=["immer"])

    assert load_manifest(REPO_EXTENSIONS_DIR / "terminal" / "extension.toml").enable_on == []


@pytest.mark.asyncio
async def test_auto_enable_does_not_wait_for_the_module_lock_with_an_open_write(
    client, file_db, test_settings, auto_enable_terminal
):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.main import app

    async with file_db() as session:
        await extensions_service.discover_and_sync(session, test_settings)
        record = await extensions_service.get_record(session, "terminal")
        record.granted_permissions = list(record.manifest["permissions"])
        await session.commit()

    lock = get_extension_runtime().lock_for("terminal")
    await lock.acquire()  # eine andere Anfrage schaltet das Modul gerade ein
    blocked = file_db()
    async with blocked as waiting:
        waiting.add(Setting(key="test.offene-schreibung", scope="global", value={"v": 1}))
        await waiting.flush()
        task = asyncio.create_task(
            extensions_service.auto_enable_for(app, waiting, test_settings, "host_credential")
        )
        await asyncio.sleep(0.3)  # wartet jetzt auf die Sperre
        try:
            assert not task.done()
            async with file_db() as other:
                other.add(Setting(key="test.andere-schreibung", scope="global", value={"v": 2}))
                await asyncio.wait_for(other.commit(), timeout=2)  # die Sperre hält, wer sie braucht, muss schreiben können
        finally:
            lock.release()
            assert await asyncio.wait_for(task, timeout=20) == ["terminal"]


@pytest.mark.asyncio
async def test_waiting_disable_holds_no_pool_connection(client, file_db, test_settings):
    from nodvard_deck.main import app
    from nodvard_deck.ext.runtime import get_extension_runtime

    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    async with file_db() as session:
        await extensions_service.discover_and_sync(session, test_settings)
        await session.commit()

    lock = get_extension_runtime().lock_for("terminal")
    await lock.acquire()
    async with file_db() as waiting:
        await extensions_service.get_record(waiting, "terminal")
        waiting.add(Setting(key="test.offene-schreibung", scope="global", value={"v": 1}))
        await waiting.flush()
        task = asyncio.create_task(extensions_service.disable_extension(app, waiting, "terminal"))
        await asyncio.sleep(0.3)
        try:
            async with file_db() as other:
                other.add(Setting(key="test.andere-schreibung", scope="global", value={"v": 2}))
                await asyncio.wait_for(other.commit(), timeout=2)
        finally:
            lock.release()
            await asyncio.wait_for(task, timeout=20)


@pytest.mark.asyncio
async def test_waiting_enable_holds_no_pool_connection(client, file_db, test_settings):
    from nodvard_deck.main import app
    from nodvard_deck.ext.runtime import get_extension_runtime

    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    async with file_db() as session:
        await extensions_service.discover_and_sync(session, test_settings)
        await session.commit()

    lock = get_extension_runtime().lock_for("terminal")
    await lock.acquire()
    async with file_db() as waiting:
        await extensions_service.get_record(waiting, "terminal")
        waiting.add(Setting(key="test.offene-schreibung", scope="global", value={"v": 1}))
        await waiting.flush()
        task = asyncio.create_task(extensions_service.enable_extension(app, waiting, test_settings, "terminal"))
        await asyncio.sleep(0.3)
        try:
            async with file_db() as other:
                other.add(Setting(key="test.andere-schreibung", scope="global", value={"v": 2}))
                await asyncio.wait_for(other.commit(), timeout=2)
        finally:
            lock.release()
            await asyncio.wait_for(task, timeout=20)


@pytest.mark.asyncio
async def test_aborted_disable_leaves_no_untouched_disabled_module(
    client, file_db, test_settings, monkeypatch, auto_enable_terminal
):
    from nodvard_deck.main import app

    headers = await _owner(client)
    async with file_db() as session:
        await extensions_service.discover_and_sync(session, test_settings)
        await session.commit()
        await extensions_service.enable_extension(app, session, test_settings, "terminal")

    async def abort(*_a, **_kw):
        raise RuntimeError("Abbruch nach dem Schalten")

    monkeypatch.setattr(extensions_service, "get_record", _after_disable(extensions_service.get_record, abort))
    failed = await client.post("/api/v1/extensions/terminal/disable", headers=headers)
    assert failed.status_code == 500
    monkeypatch.undo()

    async with file_db() as session:
        await extensions_service.auto_enable_for(app, session, test_settings, "host_credential")
        record = await extensions_service.get_record(session, "terminal")
        untouched = await session.get(Setting, (extensions_service.UNTOUCHED_KEY_PREFIX + "terminal", "global", ""))
    assert record.state == "disabled"
    assert untouched is None


def _after_disable(real, abort):
    """Lässt `get_record` bis zum Schalten durch und bricht beim ersten Aufruf danach ab."""
    state = {"calls": 0}

    async def wrapper(session, ext_id):
        record = await real(session, ext_id)
        if record is not None and record.state == "disabled" and state["calls"] == 0 and not session.dirty:
            state["calls"] += 1
            await abort()
        return record

    return wrapper
