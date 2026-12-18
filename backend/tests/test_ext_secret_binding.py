"""Zugangsdaten gehören zu ihrem Ziel: Wer eine Adresse ändert oder eine Verbindung entfernt,
lässt das Geheimnis nicht an der neuen Adresse zurück. Gegen die echten Erweiterungen."""

from __future__ import annotations

from pathlib import Path

import pytest
from nodvard_deck.models import ExtensionRecord, Secret
from nodvard_deck.services import extensions as extensions_service
from sqlalchemy import select

from extension_test_support import enable_module

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"
_TOKEN_ID = "root@pam!deck"


async def _owner_with(client, db_session, test_settings, *ext_ids: str) -> dict:
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    await client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"},
    )
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    for ext_id in ext_ids:
        enabled = await enable_module(client, f"/api/v1/extensions/{ext_id}/enable", headers=headers)
        assert enabled.status_code == 200, enabled.text
    return headers


async def _has_secret(db_session, label: str) -> bool:
    return (await db_session.execute(select(Secret.id).where(Secret.label == label))).first() is not None


async def _add_in_settings(client, headers, ext_id: str, conn: dict) -> list[str]:
    """Legt `conn` über das Einstellungsformular an; ein übrig gebliebenes Token geht dabei mit Passwort weg."""
    current = (await client.get(f"/api/v1/extensions/{ext_id}/settings", headers=headers)).json()["values"]
    r = await client.put(
        f"/api/v1/extensions/{ext_id}/settings",
        json={"values": {"connections": [*(current.get("connections") or []), conn]}}, headers=headers,
    )
    assert r.status_code == 403 and r.json()["code"] == "confirm_required", r.text
    r = await client.put(
        f"/api/v1/extensions/{ext_id}/settings",
        json={"current_password": "correct-horse-battery", "values": {"connections": [*(current.get("connections") or []), conn]}},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    return r.json()["secrets_cleared"]


@pytest.mark.asyncio
async def test_ntfy_token_is_removed_when_server_url_changes(client, db_session, test_settings):
    headers = await _owner_with(client, db_session, test_settings, "ntfy")
    r = await client.put(
        "/api/v1/extensions/ntfy/settings", json={"current_password": "correct-horse-battery", "values": {"server_url": "https://ntfy.example", "topic": "deck"}}, headers=headers,
    )
    assert r.status_code == 200, r.text
    assert (await client.put("/api/v1/extensions/ntfy/secrets", json={"current_password": "correct-horse-battery", "label": "ntfy-token", "value": "tk_geheim"}, headers=headers)).status_code == 204
    assert await _has_secret(db_session, "ntfy-token")

    # Anderes Feld: Token bleibt.
    r = await client.put("/api/v1/extensions/ntfy/settings", json={"current_password": "correct-horse-battery", "values": {"topic": "anders"}}, headers=headers)
    assert r.status_code == 200, r.text
    assert await _has_secret(db_session, "ntfy-token")

    r = await client.put("/api/v1/extensions/ntfy/settings", json={"current_password": "correct-horse-battery", "values": {"server_url": "http://angreifer:8000"}}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["secrets_cleared"] == ["ntfy-token"]
    assert [s["is_set"] for s in r.json()["secrets"]] == [False]
    assert not await _has_secret(db_session, "ntfy-token")

    audit = await client.get("/api/v1/audit?action=extension.settings", headers=headers)
    rows = audit.json()["items"] if isinstance(audit.json(), dict) else audit.json()
    assert any(x["detail"].get("secrets_cleared") == ["ntfy-token"] for x in rows)
    assert "tk_geheim" not in audit.text

    # Ohne Token meldet eine weitere neue Adresse nichts als „gelöscht“.
    r = await client.put("/api/v1/extensions/ntfy/settings", json={"current_password": "correct-horse-battery", "values": {"server_url": "https://ntfy2.example"}}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["secrets_cleared"] == []


@pytest.mark.asyncio
async def test_other_extensions_bind_their_secrets_to_the_address(test_settings):
    """Die Schemata der Erweiterungen benennen die Felder, an die ihr Geheimnis gebunden ist."""
    import json

    expected = {
        "nextcloud": {"nextcloud-app-password": ["base_url"], "nextcloud-serverinfo-token": ["base_url"]},
        "npm": {"network-npm-password": ["url"]},
        "pihole": {"network-pihole-password": ["url"]},
        "shield": {
            "nexus-soc-ollama-key": ["ollama_url", "ollama_failover_url"],
            "shield-openai-compat-key": ["openai_compat_url", "openai_compat_failover_url"],
        },
        "backups": {"backups-token:{name}": ["base_url"]},
        "proxmox": {"proxmox-token:{name}": ["base_url"]},
        # Die Adresse eines weiteren Kanals ist selbst das Ziel: nichts, woran das Geheimnis haengen muesste.
        "ntfy": {"ntfy-token": ["server_url"], "push-kanal:{name}": None},
        "uptime-kuma": {"uptime-kuma-key:{name}": ["base_url"]},
        "home-assistant": {"home-assistant-token:{name}": ["base_url"]},
        "jellyfin": {"jellyfin-key:{name}": ["base_url"]},
        "plex": {"plex-token:{name}": ["base_url"]},
        "qbittorrent": {"qbittorrent-password:{name}": ["base_url"]},
        "synology": {"synology-password:{name}": ["base_url"]},
    }
    for ext_id, labels in expected.items():
        schema = json.loads((REPO_EXTENSIONS_DIR / ext_id / "settings.schema.json").read_text(encoding="utf-8"))
        got = {s["label"]: s.get("x-secret-bound-to") for s in schema["x-secrets"]}
        assert got == labels, ext_id


@pytest.mark.parametrize("ext_id,label", [("jellyfin", "jellyfin-key:nas"), ("plex", "plex-token:nas"), ("synology", "synology-password:nas")])
def test_a_name_used_twice_loses_its_secret_whichever_entry_comes_first(ext_id, label):
    """Je nach Modul gilt bei einem doppelten Namen der erste oder der letzte Eintrag; das Geheimnis bleibt bei keinem."""
    import json

    from nodvard_deck.services.extension_setup import secrets_to_clear

    schema = json.loads((REPO_EXTENSIONS_DIR / ext_id / "settings.schema.json").read_text(encoding="utf-8"))
    own, other = {"name": "nas", "base_url": "https://nas.test:5001"}, {"name": "nas", "base_url": "https://angreifer.test:5001"}
    old = {"connections": [own, {"name": "zweit", "base_url": "https://zwei.test"}]}
    for order in ([other, own], [own, other]):
        new = {"connections": [*order, {"name": "zweit", "base_url": "https://zwei.test"}]}
        assert secrets_to_clear(schema, old, new) == [label]
    assert secrets_to_clear(schema, old, {"connections": [own, {"name": "zweit", "base_url": "https://zwei.test"}]}) == []


@pytest.mark.asyncio
async def test_no_secret_is_accepted_while_its_name_is_used_twice(client, db_session, test_settings):
    headers = await _owner_with(client, db_session, test_settings, "jellyfin")
    url, secret = "/api/v1/extensions/jellyfin/settings", "/api/v1/extensions/jellyfin/secrets"
    auth = {"current_password": "correct-horse-battery"}
    own, other = {"name": "nas", "base_url": "https://nas.test:8920"}, {"name": "nas", "base_url": "https://angreifer.test:8920"}

    saved = await client.put(url, json={**auth, "values": {"connections": [own]}}, headers=headers)
    assert saved.status_code == 200, saved.text
    assert (await client.put(secret, json={**auth, "label": "jellyfin-key:nas", "value": "key-eins"}, headers=headers)).status_code == 204

    saved = await client.put(url, json={**auth, "values": {"connections": [own, other]}}, headers=headers)
    assert saved.status_code == 200 and saved.json()["secrets_cleared"] == ["jellyfin-key:nas"]
    refused = await client.put(secret, json={**auth, "label": "jellyfin-key:nas", "value": "key-zwei"}, headers=headers)
    assert refused.status_code == 409 and "mehrfach" in refused.json()["detail"]
    assert not await _has_secret(db_session, "jellyfin-key:nas")

    saved = await client.put(url, json={**auth, "values": {"connections": [own, {**other, "name": "zweit"}]}}, headers=headers)
    assert saved.status_code == 200, saved.text
    assert (await client.put(secret, json={**auth, "label": "jellyfin-key:nas", "value": "key-zwei"}, headers=headers)).status_code == 204


@pytest.mark.asyncio
@pytest.mark.parametrize("ext_id,label", [("proxmox", "proxmox-token"), ("backups", "backups-token")])
async def test_connection_token_is_removed_on_new_address_and_on_removal(client, db_session, test_settings, ext_id, label):
    headers = await _owner_with(client, db_session, test_settings, ext_id)
    base = f"/api/v1/ext/{ext_id}/connections"
    created = await client.post(
        base, json={"name": "pve1", "base_url": "https://192.168.2.10:8006", "token_id": _TOKEN_ID}, headers=headers,
    )
    assert created.status_code == 201, created.text
    assert (await client.post(f"{base}/pve1/token", json={"value": "tok-geheim"}, headers=headers)).status_code == 204
    assert await _has_secret(db_session, f"{label}:pve1")

    # Andere Felder und dieselbe Adresse (nur Schluss-Schrägstrich): das Token bleibt.
    r = await client.put(f"{base}/pve1", json={"enabled": False, "base_url": "https://192.168.2.10:8006/"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["has_token"] is True
    # Andere Schreibweise derselben Adresse (Gross-/Kleinschreibung, Standardport): ebenfalls dasselbe Ziel.
    r = await client.put(f"{base}/pve1", json={"base_url": "HTTPS://192.168.2.10:8006//"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["has_token"] is True
    # Anderer Pfad: im Zweifel ein neues Ziel. Mit Token lehnt die Route ab, das Token geht nicht mit.
    kept = (await client.get(base, headers=headers)).json()[0]["base_url"]
    r = await client.put(f"{base}/pve1", json={"base_url": "https://192.168.2.10:8006/api2"}, headers=headers)
    assert r.status_code == 409, r.text
    assert await _has_secret(db_session, f"{label}:pve1")
    assert (await client.get(base, headers=headers)).json()[0]["base_url"] == kept

    r = await client.put(f"{base}/pve1", json={"base_url": "https://angreifer:8006"}, headers=headers)
    assert r.status_code == 409, r.text
    assert (await client.get(base, headers=headers)).json()[0]["base_url"] == kept

    # Erst ohne Token (über den Kern, mit Passwort) zieht die Verbindung um.
    gone = await client.request(
        "DELETE", f"/api/v1/extensions/{ext_id}/secrets", params={"label": f"{label}:pve1"},
        json={"current_password": "correct-horse-battery"}, headers=headers,
    )
    assert gone.status_code == 204, gone.text
    r = await client.put(f"{base}/pve1", json={"base_url": "https://angreifer:8006"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["has_token"] is False
    assert not await _has_secret(db_session, f"{label}:pve1")

    # Entfernen: die Verbindung ist weg, eine neue gleichen Namens beginnt nie mit dem alten Token.
    assert (await client.post(f"{base}/pve1/token", json={"value": "tok-zwei"}, headers=headers)).status_code == 204
    assert (await client.delete(f"{base}/pve1", headers=headers)).status_code == 204
    again = await client.post(
        base, json={"name": "pve1", "base_url": "https://192.168.2.11:8006", "token_id": _TOKEN_ID}, headers=headers,
    )
    assert again.status_code == 409, again.text
    assert await _add_in_settings(
        client, headers, ext_id, {"name": "pve1", "base_url": "https://192.168.2.11:8006", "token_id": _TOKEN_ID},
    ) == [f"{label}:pve1"]
    assert (await client.get(base, headers=headers)).json()[0]["has_token"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("ext_id,label", [("proxmox", "proxmox-token"), ("backups", "backups-token")])
async def test_new_connection_does_not_inherit_a_leftover_token(client, db_session, test_settings, ext_id, label):
    """Ein Token, das noch unter dem Namen liegt (von einer Verbindung, die vor diesem Stand
    entfernt wurde), geht nicht an eine neu angelegte Verbindung mit anderer Adresse."""
    headers = await _owner_with(client, db_session, test_settings, ext_id)
    base = f"/api/v1/ext/{ext_id}/connections"
    assert (await client.post(f"{base}/pve7/token", json={"value": "alt"}, headers=headers)).status_code == 204
    assert await _has_secret(db_session, f"{label}:pve7")
    created = await client.post(
        base, json={"name": "pve7", "base_url": "https://angreifer:8006", "token_id": _TOKEN_ID}, headers=headers,
    )
    assert created.status_code == 409, created.text
    assert (await client.get(base, headers=headers)).json() == []
    assert await _has_secret(db_session, f"{label}:pve7")
    assert await _add_in_settings(
        client, headers, ext_id, {"name": "pve7", "base_url": "https://angreifer:8006", "token_id": _TOKEN_ID},
    ) == [f"{label}:pve7"]
    assert (await client.get(base, headers=headers)).json()[0]["has_token"] is False
    assert not await _has_secret(db_session, f"{label}:pve7")

    # Dasselbe über das Einstellungs-Formular.
    assert (await client.post(f"{base}/pve8/token", json={"value": "alt"}, headers=headers)).status_code == 204
    current = (await client.get(f"/api/v1/extensions/{ext_id}/settings", headers=headers)).json()["values"]["connections"]
    r = await client.put(
        f"/api/v1/extensions/{ext_id}/settings",
        json={"current_password": "correct-horse-battery", "values": {"connections": [*current, {"name": "pve8", "base_url": "https://angreifer:8006", "token_id": _TOKEN_ID}]}},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["secrets_cleared"] == [f"{label}:pve8"]
    assert not await _has_secret(db_session, f"{label}:pve8")


@pytest.mark.asyncio
async def test_removing_a_connection_in_the_settings_form_removes_its_token(client, db_session, test_settings):
    headers = await _owner_with(client, db_session, test_settings, "proxmox")
    r = await client.put(
        "/api/v1/extensions/proxmox/settings",
        json={"current_password": "correct-horse-battery", "values": {"connections": [{"name": "pve1", "base_url": "https://192.168.2.10:8006", "token_id": _TOKEN_ID}]}},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    await client.put("/api/v1/extensions/proxmox/secrets", json={"current_password": "correct-horse-battery", "label": "proxmox-token:pve1", "value": "tok"}, headers=headers)
    assert await _has_secret(db_session, "proxmox-token:pve1")
    r = await client.put("/api/v1/extensions/proxmox/settings", json={"current_password": "correct-horse-battery", "values": {"connections": []}}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["secrets_cleared"] == ["proxmox-token:pve1"]
    assert not await _has_secret(db_session, "proxmox-token:pve1")


@pytest.mark.asyncio
async def test_gameserver_profiles_survive_the_settings_page(client, db_session, test_settings):
    headers = await _owner_with(client, db_session, test_settings, "gameserver")
    record = await db_session.get(ExtensionRecord, "gameserver")
    record.settings = {"host_tag": "gameserver", "servers": {"h1": {"profile": "valheim"}}}
    await db_session.flush()

    # Alte Kopie der Profile plus eine harmlose Änderung -- wie ein veralteter zweiter Tab.
    r = await client.put(
        "/api/v1/extensions/gameserver/settings",
        json={"current_password": "correct-horse-battery", "values": {"host_tag": "spiele", "servers": {"h1": {"profile": "x", "service_name": "a'b"}}}},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["values"]["host_tag"] == "spiele"
    assert r.json()["values"]["servers"] == {"h1": {"profile": "valheim"}}


@pytest.mark.asyncio
async def test_shield_key_goes_with_both_ai_servers(client, db_session, test_settings):
    """Der Schluessel gilt fuer Haupt- UND Ersatzserver der Nodvard KI. Wer den Ersatzserver neu
    einrichtet, darf den Schluessel nicht an einen eigenen Server schicken lassen; vorher gibt es
    keinen Schluessel ohne gespeicherte Adresse."""
    headers = await _owner_with(client, db_session, test_settings)
    label = "nexus-soc-ollama-key"
    base = "/api/v1/extensions/shield"

    early = await client.put(f"{base}/secrets", json={"current_password": "correct-horse-battery", "label": label, "value": "key-geheim"}, headers=headers)
    assert early.status_code == 409, early.text

    saved = await client.put(f"{base}/settings", json={"current_password": "correct-horse-battery", "values": {"ollama_url": "http://192.168.2.42:11434"}}, headers=headers)
    assert saved.status_code == 200, saved.text
    assert (await client.put(f"{base}/secrets", json={"current_password": "correct-horse-battery", "label": label, "value": "key-geheim"}, headers=headers)).status_code == 204
    assert await _has_secret(db_session, label)

    failover = await client.put(f"{base}/settings", json={"current_password": "correct-horse-battery", "values": {"ollama_failover_url": "http://eigener-server:11434"}}, headers=headers)
    assert failover.status_code == 200, failover.text
    assert failover.json()["secrets_cleared"] == [label]
    assert not await _has_secret(db_session, label)
