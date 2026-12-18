"""Ausgabe Nodvard Deck oder Nodvard Dock: `GET /edition` und der Name im Branding."""

from __future__ import annotations

import pytest
from nodvard_deck import edition

_OWNER_PW = "correct-horse-battery"


async def _owner(client) -> dict:
    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": _OWNER_PW, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": _OWNER_PW})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.parametrize("value", [None, "", "Dock", "portainer"])
def test_without_a_known_edition_it_is_deck(value):
    class _Settings:
        edition = value

    assert edition.of(_Settings()) is edition.DECK


@pytest.mark.asyncio
async def test_deck_without_login(client):
    response = await client.get("/api/v1/edition")
    assert response.status_code == 200
    assert response.json() == {
        "id": "deck", "product_name": "Nodvard Deck", "service": "nodvard-deck", "image": "ghcr.io/nodvard/deck",
        "choose_modules": True, "repo_tools": True,
    }
    assert (await client.get("/api/v1/branding")).json()["product_name"] == "Nodvard Deck"


@pytest.mark.asyncio
async def test_dock_names_itself(client, test_settings, monkeypatch):
    monkeypatch.setattr(test_settings, "edition", "dock")
    assert (await client.get("/api/v1/edition")).json() == {
        "id": "dock", "product_name": "Nodvard Dock", "service": "nodvard-dock", "image": "ghcr.io/nodvard/dock",
        "choose_modules": False, "repo_tools": False,
    }
    branding = (await client.get("/api/v1/branding")).json()
    assert branding["product_name"] == "Nodvard Dock" and branding["short_name"] == "Nodvard Dock"
    manifest = (await client.get("/api/v1/app/manifest.webmanifest")).json()
    assert manifest["name"] == "Nodvard Dock"


@pytest.mark.asyncio
async def test_own_branding_beats_the_edition_name(client, test_settings, monkeypatch):
    monkeypatch.setattr(test_settings, "edition", "dock")
    owner = await _owner(client)
    current = (await client.get("/api/v1/branding")).json()
    response = await client.put("/api/v1/branding", json={**current, "product_name": "Container im Keller"}, headers=owner)
    assert response.status_code == 200, response.text
    assert (await client.get("/api/v1/branding")).json()["product_name"] == "Container im Keller"


@pytest.mark.asyncio
async def test_dock_names_itself_in_the_authenticator_app(client, test_settings, monkeypatch):
    monkeypatch.setattr(test_settings, "edition", "dock")
    owner = await _owner(client)
    response = await client.post("/api/v1/me/totp/setup", json={"current_password": _OWNER_PW}, headers=owner)
    assert response.status_code == 200, response.text
    assert "issuer=Nodvard%20Dock" in response.json()["otpauth_uri"]


def test_setup_code_banner_names_the_edition():
    from nodvard_deck.core import setup_code

    assert "Nodvard Dock: Ersteinrichtung" in setup_code.banner("K7MQ-X2VD-H9PA", "Nodvard Dock")
    assert "Nodvard Deck: Ersteinrichtung" in setup_code.banner("K7MQ-X2VD-H9PA")


@pytest.mark.asyncio
async def test_dock_notification_types_omit_deck_terms_and_non_dock_modules(client, test_settings, monkeypatch):
    import re
    from pathlib import Path

    monkeypatch.setattr(test_settings, "edition", "dock")
    monkeypatch.setattr(test_settings, "extensions_dir", Path(__file__).resolve().parents[2] / "extensions")
    owner = await _owner(client)
    response = await client.get("/api/v1/settings/notification-types", headers=owner)
    assert response.status_code == 200, response.text
    items = {item["id"]: item["label"] for item in response.json()}

    assert items["deck.backup_failed"] == "Dock-Sicherung fehlgeschlagen"
    assert items["deck.security_update"] == "Dock-Sicherheitsupdate verfügbar"
    assert "deck.update_result" not in items
    assert any(key.startswith("docker.") for key in items)
    assert not any(key.startswith(("shield.", "proxmox.", "backups.", "synology.")) for key in items)
    for label in items.values():
        assert not re.search(r"\bDeck\b", label, re.IGNORECASE), label


@pytest.mark.asyncio
async def test_dock_can_save_deck_push_rules_with_a_broken_catalog(client, test_settings, monkeypatch, tmp_path):
    extension = tmp_path / "example"
    extension.mkdir()
    (extension / "extension.toml").write_text('[extension]\neditions = ["deck"]\n', encoding="utf-8")
    (extension / "notification-types.json").write_bytes(b"\xff")
    monkeypatch.setattr(test_settings, "edition", "dock")
    monkeypatch.setattr(test_settings, "extensions_dir", tmp_path)
    owner = await _owner(client)
    preference = {"enabled": False, "priority": "low"}

    response = await client.put(
        "/api/v1/settings/notifications.push_types",
        headers=owner,
        json={"value": {"deck.update_result": preference}},
    )
    assert response.status_code == 200
    assert response.json()["value"]["deck.update_result"] == preference


@pytest.mark.asyncio
async def test_dock_boot_enables_disabled_edition_modules_with_confirmed_permissions(db_session, test_settings, monkeypatch):
    import sys
    from pathlib import Path

    from fastapi import FastAPI
    from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.services import extensions as extensions_service

    before = list(sys.path)
    original_routes = list(app.router.routes)
    boot_app = FastAPI()
    reset_extension_runtime()
    try:
        monkeypatch.setattr(test_settings, "edition", "dock")
        monkeypatch.setattr(test_settings, "extensions_dir", Path(__file__).resolve().parents[2] / "extensions")
        await extensions_service.discover_and_sync(db_session, test_settings)
        record = await extensions_service.get_record(db_session, "docker")
        assert record is not None and record.state == "disabled"
        record.granted_permissions = list(record.manifest["permissions"])
        await db_session.commit()

        await extensions_service.load_enabled_from_registry(boot_app, db_session, test_settings)
        record = await extensions_service.get_record(db_session, "docker")
        assert record is not None and record.state == "enabled"
        assert "docker" in get_extension_runtime().loaded
        assert "/api/v1/ext/docker/hosts" in boot_app.openapi()["paths"]
        other = await extensions_service.get_record(db_session, "proxmox")
        assert other is None or other.state == "disabled"
        assert "proxmox" not in get_extension_runtime().loaded
    finally:
        reset_extension_runtime()
        sys.path[:] = before
        for name in list(sys.modules):
            if name.startswith("nodvard_deck_ext_"):
                del sys.modules[name]
    assert app.router.routes == original_routes
