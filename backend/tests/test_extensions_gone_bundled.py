"""Reste ausgelieferter Erweiterungen, die das Image nicht mehr mitbringt."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from nodvard_deck.services import extensions as extensions_service

EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"


@pytest.fixture(autouse=True)
def _cleanup_sys_path():
    before = list(sys.path)
    yield
    sys.path[:] = before
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_", "lattice_ext_")):
            del sys.modules[name]


async def _owner_header(client):
    await client.post("/api/v1/auth/bootstrap", json={
        "username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _start_without(db_session, test_settings, state: str):
    """Registry kennt hello-world als `state`, der Start findet aber keine Erweiterungen."""
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    (await db_session.get(ExtensionRecord, "hello-world")).state = state
    await db_session.commit()
    reset_extension_runtime()
    test_settings.extensions_dir = Path(test_settings.data_dir) / "leer"
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("present", [True, False])
async def test_network_clears_an_old_not_found_error(client, db_session, test_settings, present):
    from nodvard_deck.db import utcnow
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    saved = {"hinweis_gelesen": True}
    db_session.add(ExtensionRecord(
        id="network", version="0.1.0", api_version="0.1.0", state="enabled", source="bundled",
        manifest={"id": "network", "name": "Netzwerk"}, settings=saved,
        last_error="Die Erweiterung wurde nicht gefunden.", last_error_at=utcnow(),
    ))
    await db_session.commit()
    reset_extension_runtime()
    test_settings.extensions_dir = EXTENSIONS_DIR if present else Path(test_settings.data_dir) / "leer"
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()

    response = await client.get("/api/v1/extensions", headers=headers)
    assert response.status_code == 200
    network = next(row for row in response.json() if row["id"] == "network")
    assert (network["state"], network["last_error"], network["unavailable"]) == ("enabled", None, not present)
    record = await db_session.get(ExtensionRecord, "network")
    assert record.last_error_at is None
    assert record.settings == saved
    pages = (await client.get("/api/v1/pages", headers=headers)).json()
    assert any(page["ext_id"] == "network" and page["component"] == "NetworkPage" for page in pages) is present


@pytest.mark.asyncio
async def test_switched_off_leftover_is_not_listed_and_comes_back_with_the_module(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import reset_extension_runtime

    headers = await _owner_header(client)
    await _start_without(db_session, test_settings, "disabled")

    listed = await client.get("/api/v1/extensions", headers=headers)
    assert "hello-world" not in {e["id"] for e in listed.json()}

    reset_extension_runtime()
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    listed = await client.get("/api/v1/extensions", headers=headers)
    assert "hello-world" in {e["id"] for e in listed.json()}


@pytest.mark.asyncio
async def test_legacy_client_can_disable_a_missing_bundled_module(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    await _start_without(db_session, test_settings, "enabled")

    listed = await client.get("/api/v1/extensions", headers=headers)
    assert listed.status_code == 200
    one = next(e for e in listed.json() if e["id"] == "hello-world")
    # Der bisherige Client wählt den Ausschaltweg allein anhand von state.
    assert one["state"] == "enabled"
    assert one["unavailable"] is True
    action = "disable" if one["state"] in ("enabled", "error") else "enable"
    disabled = await client.post(f"/api/v1/extensions/hello-world/{action}", headers=headers)
    assert disabled.status_code == 200
    assert disabled.json()["state"] == "disabled"
    assert disabled.json()["unavailable"] is False
    assert disabled.json()["last_error"] is None

    reset_extension_runtime()
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "hello-world")
    assert record.state == "disabled"
    assert (await client.get("/api/v1/pages", headers=headers)).json() == []


@pytest.mark.asyncio
async def test_switched_on_leftover_stays_listed_as_no_longer_available_and_can_be_switched_off(
    client, db_session, test_settings
):
    headers = await _owner_header(client)
    await _start_without(db_session, test_settings, "enabled")

    one = next(e for e in (await client.get("/api/v1/extensions", headers=headers)).json() if e["id"] == "hello-world")
    assert one["state"] == "enabled"
    assert one["unavailable"] is True
    assert one["last_error"] is None

    assert (await client.post("/api/v1/extensions/hello-world/disable", headers=headers)).status_code == 200
    listed = await client.get("/api/v1/extensions", headers=headers)
    assert "hello-world" not in {e["id"] for e in listed.json()}


@pytest.mark.asyncio
async def test_update_from_013_keeps_enabled_leftovers_without_errors(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    settings = {
        "network": {"hinweis_gelesen": True},
        "hello-world": {"message": "Bleibt erhalten"},
    }
    for ext_id in ("network", "hello-world"):
        db_session.add(ExtensionRecord(
            id=ext_id,
            version="0.1.0",
            api_version="0.1.0",
            state="enabled",
            source="bundled",
            manifest={"id": ext_id, "name": ext_id},
            settings=settings[ext_id],
        ))
    await db_session.commit()

    reset_extension_runtime()
    test_settings.extensions_dir = Path(test_settings.data_dir) / "image-ohne-beispiele"
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)

    rows = {row["id"]: row for row in (await client.get("/api/v1/extensions", headers=headers)).json()}
    assert {ext_id: (rows[ext_id]["state"], rows[ext_id]["unavailable"], rows[ext_id]["last_error"]) for ext_id in settings} == {
        "network": ("enabled", True, None),
        "hello-world": ("enabled", True, None),
    }
    for ext_id, expected in settings.items():
        record = await db_session.get(ExtensionRecord, ext_id)
        assert record.state == "enabled" and record.settings == expected


@pytest.mark.asyncio
async def test_enabling_a_leftover_names_the_version_as_reason(client, db_session, test_settings):
    headers = await _owner_header(client)
    await _start_without(db_session, test_settings, "disabled")

    r = await client.post("/api/v1/extensions/hello-world/enable", headers=headers)

    assert r.status_code == 404
    assert "nicht vorhanden" in r.json()["detail"]


@pytest.mark.asyncio
async def test_a_refused_leftover_stays_in_the_list(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime

    headers = await _owner_header(client)
    await _start_without(db_session, test_settings, "disabled")
    get_extension_runtime().refused["hello-world"] = "Das Manifest ist ungültig."

    listed = await client.get("/api/v1/extensions", headers=headers)
    assert "hello-world" in {e["id"] for e in listed.json()}


@pytest.mark.asyncio
async def test_a_leftover_with_a_waiting_takeover_stays_listed(client, db_session, test_settings):
    import dataclasses

    from nodvard_deck.ext.runtime import get_extension_runtime

    headers = await _owner_header(client)
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    found = get_extension_runtime().discovered["hello-world"]
    await _start_without(db_session, test_settings, "disabled")
    get_extension_runtime().awaiting_consent[("neue-erweiterung", "hello-world")] = dataclasses.replace(
        found, id="neue-erweiterung", source="pip")

    listed = await client.get("/api/v1/extensions", headers=headers)
    one = next(e for e in listed.json() if e["id"] == "hello-world")
    assert [r["id"] for r in one["takeover_requests"]] == ["neue-erweiterung"]


@pytest.mark.asyncio
async def test_a_module_with_a_broken_manifest_stays_listed_with_its_reason(client, db_session, test_settings, tmp_path):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    (await db_session.get(ExtensionRecord, "hello-world")).state = "disabled"
    await db_session.commit()
    broken = tmp_path / "ext" / "hello-world"
    broken.mkdir(parents=True)
    (broken / "extension.toml").write_text("id = [kaputt\n")
    reset_extension_runtime()
    test_settings.extensions_dir = broken.parent
    await extensions_service.discover_and_sync(db_session, test_settings)

    listed = await client.get("/api/v1/extensions", headers=headers)
    assert "hello-world" in {e["id"] for e in listed.json()}
    r = await client.post("/api/v1/extensions/hello-world/enable", headers=headers)
    detail = r.json()["detail"]
    assert r.status_code == 404 and extensions_service.BROKEN_MANIFEST in detail
    assert "kaputt" not in detail and "Expected" not in detail
