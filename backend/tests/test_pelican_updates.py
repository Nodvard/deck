import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from nodvard_deck.core import release_signing, updates, vault
from nodvard_deck.models import AuditEntry, Notification, Secret, Setting
from nodvard_deck.services import pelican_updates as pelican
from nodvard_deck.services import settings as settings_service
from nodvard_deck.services import update_check
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from test_system_update_helper_api import app_db  # noqa: F401
from test_system_updates_api import OWNER_PW, _owner, _user_with_role

UUID = "8470e10b-6e59-4c8a-9b82-a151962bf14e"
API_KEY = "plcn_test_key_0123456789"
MANIFEST = (
    b'{"schemaVersion":2,"annotations":'
    b'{"io.nodvard.deck.release.kinds":"neu","org.opencontainers.image.version":"0.15.2"}}'
)
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()
PINNED_IMAGE = f"{pelican.IMAGE}@{DIGEST}"


@pytest.fixture
def registry(monkeypatch, test_settings):
    monkeypatch.setenv("P_SERVER_UUID", UUID)
    test_settings.image = updates.OFFICIAL_IMAGE
    test_settings.build = "0.15.0"
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    monkeypatch.setattr(release_signing, "TRUSTED_KEYS", (public,))
    grant = {"fmt": 1, "repo": pelican.IMAGE, "version": "0.15.2", "digest": DIGEST,
             "key_id": hashlib.sha256(public).hexdigest()[:16], "issued_at": int(time.time()) - 60,
             "expires_at": int(time.time()) + 3600}
    state = {"grant": grant, "bad_signature": False, "offline": False, "stable": MANIFEST, "paths": [],
             "tags": ["0.15.2", "0.16.0-rc1", "stable"]}

    async def handler(request):
        state["paths"].append(request.url.path)
        if state["offline"]:
            raise httpx.ConnectError("offline")
        filename = request.url.path.rsplit("/", 1)[-1]
        if filename in state.get("missing_assets", ()):
            return httpx.Response(404)
        if delay := state.get("asset_delay", {}).get(filename):
            await asyncio.sleep(delay)
        if delay := state.get("release_delay", {}).get(request.url.path.split("/")[-2]):
            await asyncio.sleep(delay)
        if request.url.path == "/token":
            assert "nodvard/deck-pelican" in request.url.params["scope"]
            return httpx.Response(200, json={"token": "t"})
        if request.url.path.endswith("/tags/list"):
            return httpx.Response(200, json={"tags": state["tags"]})
        if "/releases/download/" in request.url.path and "/v0.15.2/" not in request.url.path:
            return httpx.Response(404)
        if request.url.path.endswith("freigabe-pelican.json.sig"):
            raw = json.dumps(state["grant"], sort_keys=True, separators=(",", ":")).encode()
            return httpx.Response(200, text="ab" * 64 if state["bad_signature"] else key.sign(raw).hex())
        if request.url.path.endswith("freigabe-pelican.json"):
            return httpx.Response(200, json=state["grant"])
        if request.url.path.endswith("/manifests/stable"):
            return httpx.Response(200, content=state["stable"])
        assert "/v2/nodvard/deck-pelican/manifests/" in request.url.path
        tag = request.url.path.rsplit("/", 1)[-1]
        if delay := state.get("manifest_delay", {}).get(tag):
            await asyncio.sleep(delay)
        return httpx.Response(200, content=state.get("manifests", {}).get(tag, MANIFEST))

    real = updates._make_client
    monkeypatch.setattr(updates, "_make_client", lambda transport=None: real(httpx.MockTransport(handler)))
    return state


@pytest.fixture
def panel(monkeypatch):
    state = {"calls": [], "status": 204, "get_status": 200, "image": PINNED_IMAGE, "uuid": UUID, "error": None,
             "post_error": None}

    def handler(request):
        state["calls"].append(request)
        assert request.url.host == "panel.example"
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        assert request.extensions["timeout"]["read"] == pelican.TIMEOUT_S
        if state["error"]:
            raise state["error"]
        if request.method == "GET":
            assert request.url.path == f"/api/client/servers/{UUID}"
            if state["get_status"] != 200:
                return httpx.Response(state["get_status"], headers={"Location": "https://other.example/"},
                                      content=API_KEY.encode())
            return httpx.Response(200, json={"attributes": {"uuid": state["uuid"], "docker_image": state["image"]}})
        assert request.method == "POST"
        assert request.url.path == f"/api/client/servers/{UUID}/power"
        assert json.loads(request.content) == {"signal": "restart"}
        if state["post_error"]:
            raise state["post_error"]
        return httpx.Response(state["status"], headers={"Location": "https://other.example/"},
                              content=b"" if state["status"] == 204 else API_KEY.encode())

    real = pelican._client
    monkeypatch.setattr(pelican, "_client", lambda: real(httpx.MockTransport(handler)))
    return state


async def configure(client, owner, **changes):
    body = {"panel": "https://panel.example", "api_key": API_KEY, "current_password": OWNER_PW, **changes}
    return await client.put("/api/v1/system/updates/pelican", json=body, headers=owner)


def test_config_masks_the_api_key():
    from nodvard_deck.api.v1.system import PelicanConfigIn

    config = PelicanConfigIn(panel="https://panel.example", api_key=API_KEY)
    assert config.api_key.get_secret_value() == API_KEY
    assert API_KEY not in repr(config)
    assert API_KEY not in config.model_dump_json()


async def apply(client, owner, **changes):
    return await client.post("/api/v1/system/updates/apply", headers=owner,
                             json={"version": "0.15.2", "current_password": OWNER_PW, **changes})


@pytest.mark.parametrize("marker,uuid,expected", [(None, None, False), ("1", None, True), (None, UUID, True)])
def test_detection(monkeypatch, marker, uuid, expected):
    for name, value in (("NODVARD_DECK_PELICAN", marker), ("P_SERVER_UUID", uuid)):
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
    assert pelican.detected() is expected


def test_release_keys_match_the_updater():
    source = Path(__file__).parents[2] / "deploy/updater/nodvard_deck_updater/trust.py"
    import runpy

    keys = runpy.run_path(str(source))["TRUSTED_KEYS"]
    assert release_signing.TRUSTED_KEYS == tuple(key.public for key in keys)


async def test_key_is_encrypted_and_replaced_without_leaking(client, db_session, test_settings, registry, caplog):
    owner = await _owner(client)
    response = await configure(client, owner)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    secret = (await db_session.scalars(select(Secret))).one()
    secret_id = secret.id
    assert secret.ciphertext != API_KEY.encode() and API_KEY.encode() not in secret.ciphertext
    assert await vault.read_secret_plaintext(db_session, vault.load_keyring(test_settings), secret_id) == API_KEY
    assert (await configure(client, owner, api_key=API_KEY + "_new")).status_code == 200
    assert (await db_session.scalars(select(Secret))).one().id == secret_id
    for path in ("system/updates", "settings", "secrets"):
        view = await client.get("/api/v1/" + path, headers=owner)
        assert API_KEY not in view.text
    entries = (await db_session.scalars(select(AuditEntry))).all()
    assert API_KEY not in json.dumps([entry.detail for entry in entries])
    assert API_KEY not in caplog.text and API_KEY not in response.text


async def test_setup_with_an_existing_pelican_vault_label(client, db_session, test_settings, registry):
    owner = await _owner(client)
    keyring = vault.load_keyring(test_settings)
    existing = await vault.create_secret(db_session, keyring, label="Pelican-Updates", kind="api_token",
                                         plaintext="existing-test-value")
    await db_session.commit()

    response = await configure(client, owner)

    assert response.status_code == 200, response.text
    config = await settings_service.get_global(db_session, pelican.CONFIG_KEY)
    assert config["secret_id"] != existing.id
    assert await vault.read_secret_plaintext(db_session, keyring, existing.id) == "existing-test-value"


@pytest.mark.parametrize(
    "address",
    [
        "http://panel.example",
        "https://user:" + "pass@panel.example",
        "https://panel.example/path",
        "https://panel.example?key=secret",
        "https://panel.example/#x",
        "not a URL",
    ],
)
async def test_requires_an_https_origin(client, registry, address):
    owner = await _owner(client)
    response = await configure(client, owner, panel=address)
    assert response.status_code == 422 and response.json()["code"] == "pelican_panel_url"
    assert API_KEY not in response.text


async def test_status_uses_pelican_registry_and_checks_the_signature(client, db_session, test_settings, registry):
    owner = await _owner(client)
    await settings_service.set_global(db_session, update_check.KEY_CHANNEL, "beta")
    await db_session.commit()
    response = await client.post("/api/v1/system/updates/check", headers=owner)
    body = response.json()
    assert response.status_code == 200, response.text
    assert body["current"] == "0.15.0" and body["latest"] == "0.15.2"
    assert body["approved"] is True and body["official_image_name"] == pelican.IMAGE
    assert body["channel"] == "stable"
    assert body["pelican"]["configured"] is False
    assert any(path.endswith("freigabe-pelican.json") for path in registry["paths"])
    registry["bad_signature"] = True
    found = updates.load_cache(test_settings.data_dir)
    found["grant"]["sig"] = "ab" * 64
    updates.save_cache(test_settings.data_dir, found)
    body = (await client.get("/api/v1/system/updates", headers=owner)).json()
    assert body["approved"] is False and body["approved_key"] is None


async def test_apply_sends_restart_only_after_signed_release_check(client, db_session, test_settings, registry, panel):
    owner = await _owner(client)
    assert (await configure(client, owner)).status_code == 200
    response = await apply(client, owner)
    assert response.status_code == 202, response.text
    assert response.json()["to"] == "0.15.2" and response.json()["signed"] is True
    assert [r.method for r in panel["calls"]] == ["GET", "POST"]
    assert any(path.endswith("/manifests/stable") for path in registry["paths"])
    pending = await settings_service.get_global(db_session, pelican.PENDING_KEY)
    assert pending["to"] == "0.15.2" and pending["from"] == "0.15.0"
    assert API_KEY not in response.text
    assert (await apply(client, owner)).json()["code"] == "request_pending"
    assert len(panel["calls"]) == 2


async def test_apply_requires_the_signed_digest_in_the_panel(client, registry, panel):
    owner = await _owner(client)
    assert (await configure(client, owner)).status_code == 200
    panel["image"] = f"{pelican.IMAGE}:stable"
    response = await apply(client, owner)
    assert response.status_code == 409
    assert response.json()["code"] == "pelican_image_pinned"
    assert PINNED_IMAGE in response.json()["detail"]
    assert [r.method for r in panel["calls"]] == ["GET"]


async def test_signed_stable_is_offered_with_a_higher_unsigned_tag(client, registry, panel):
    owner = await _owner(client)
    assert (await configure(client, owner)).status_code == 200
    registry["tags"].extend(f"0.16.{patch}" for patch in range(updates.MAX_KIND_LOOKUPS + 1))
    response = await client.post("/api/v1/system/updates/check", headers=owner)
    assert response.status_code == 200
    assert response.json()["latest"] == "0.15.2"
    assert response.json()["approved"] is True
    assert (await apply(client, owner)).status_code == 202


async def test_old_stable_index_can_use_a_matching_release_grant(client, registry):
    owner = await _owner(client)
    registry["stable"] = b'{"schemaVersion":2,"annotations":{"io.nodvard.deck.release.kinds":"neu"}}'
    registry["grant"]["digest"] = "sha256:" + hashlib.sha256(registry["stable"]).hexdigest()
    registry["tags"].append("0.16.0")
    response = await client.post("/api/v1/system/updates/check", headers=owner)
    assert response.status_code == 200
    assert response.json()["latest"] == "0.15.2" and response.json()["approved"] is True


@pytest.mark.parametrize("signed", [True, False])
async def test_lower_tag_on_the_same_stable_index_does_not_win_the_race(client, registry, signed):
    owner = await _owner(client)
    stable = b'{"schemaVersion":2,"annotations":{"io.nodvard.deck.release.kinds":"neu"}}'
    registry["stable"] = stable
    registry["grant"]["digest"] = "sha256:" + hashlib.sha256(stable).hexdigest()
    registry["bad_signature"] = not signed
    registry["tags"].append("0.15.1")
    registry["manifests"] = {"0.15.2": stable, "0.15.1": stable}
    registry["release_delay"] = {"v0.15.2": 0.2}

    response = await client.post("/api/v1/system/updates/check", headers=owner)
    assert response.status_code == 200
    assert response.json()["latest"] == "0.15.2" and response.json()["approved"] is signed


@pytest.mark.parametrize("signed", [True, False])
async def test_old_stable_search_passes_many_higher_tags(client, db_session, registry, signed):
    owner = await _owner(client)
    stable = b'{"schemaVersion":2,"annotations":{"io.nodvard.deck.release.kinds":"sicherheit"}}'
    registry["stable"] = stable
    registry["grant"]["digest"] = "sha256:" + hashlib.sha256(stable).hexdigest()
    registry["bad_signature"] = not signed
    registry["tags"].extend(f"0.16.{patch}" for patch in range(24))
    registry["manifests"] = {"0.15.2": stable}

    response = await client.post("/api/v1/system/updates/check", headers=owner)
    body = response.json()
    assert response.status_code == 200 and body["source"] == "live"
    assert body["latest"] == "0.15.2" and body["approved"] is signed
    assert body["kinds"] == ["sicherheit"]
    assert await db_session.scalar(select(Notification).where(Notification.title == update_check.SECURITY_TITLE))


@pytest.mark.parametrize("signed", [True, False])
@pytest.mark.parametrize("slot_frees_early", [False, True])
async def test_slow_higher_manifests_do_not_hide_old_stable(client, registry, monkeypatch, signed, slot_frees_early):
    owner = await _owner(client)
    stable = b'{"schemaVersion":2,"annotations":{"io.nodvard.deck.release.kinds":"sicherheit"}}'
    registry["stable"] = stable
    registry["grant"]["digest"] = "sha256:" + hashlib.sha256(stable).hexdigest()
    registry["bad_signature"] = not signed
    higher = [f"0.16.{patch}" for patch in range(updates.PELICAN_LOOKUP_CONCURRENCY)]
    registry["tags"].extend(higher)
    registry["manifest_delay"] = dict.fromkeys(higher, 1)
    registry["release_delay"] = dict.fromkeys((f"v{tag}" for tag in higher), 1)
    if slot_frees_early:
        del registry["manifest_delay"][higher[-1]]
        del registry["release_delay"][f"v{higher[-1]}"]
    registry["manifests"] = {"0.15.2": stable}
    monkeypatch.setattr(updates, "TIMEOUT_S", 0.3)
    monkeypatch.setattr(updates, "TOTAL_TIMEOUT_S", 0.25 if slot_frees_early else 0.55)

    response = await client.post("/api/v1/system/updates/check", headers=owner)
    body = response.json()
    assert response.status_code == 200 and body["source"] == "live"
    assert body["latest"] == "0.15.2" and body["approved"] is signed
    assert body["kinds"] == ["sicherheit"]


@pytest.mark.parametrize("annotated", [True, False])
@pytest.mark.parametrize("slow_intermediate", [True, False])
async def test_slow_pelican_requests_do_not_hide_intermediate_security_release(
    client, db_session, test_settings, registry, monkeypatch, annotated, slow_intermediate,
):
    owner = await _owner(client)
    stable = MANIFEST if annotated else b'{"annotations":{"io.nodvard.deck.release.kinds":"neu"}}'
    test_settings.build = "0.14.9"
    registry["stable"] = stable
    registry["grant"]["digest"] = "sha256:" + hashlib.sha256(stable).hexdigest()
    registry["tags"].extend(("0.15.0", "0.15.1", "0.16.0"))
    registry["manifests"] = {"0.15.0": MANIFEST.replace(b'"neu"', b'"sicherheit"'), "0.15.2": stable}
    registry["manifest_delay"] = {"0.15.0": 0.05, "0.15.1": 1 if slow_intermediate else 0, "0.16.0": 1}
    registry["release_delay"] = {"v0.15.2": 1} if annotated else {"v0.16.0": 1}
    monkeypatch.setattr(updates, "TIMEOUT_S", 0.5)
    monkeypatch.setattr(updates, "TOTAL_TIMEOUT_S", 0.35)

    response = await client.post("/api/v1/system/updates/check", headers=owner)
    body = response.json()
    assert response.status_code == 200 and body["latest"] == "0.15.2"
    assert body["kinds"] == ["sicherheit", "neu"]
    assert body["kinds_complete"] is not slow_intermediate
    assert await db_session.scalar(select(Notification).where(Notification.title == update_check.SECURITY_TITLE))


@pytest.mark.parametrize("signed", [True, False])
async def test_slow_pelican_grant_files_are_verified(client, registry, monkeypatch, signed):
    owner = await _owner(client)
    stable = b'{"annotations":{"io.nodvard.deck.release.kinds":"neu"}}'
    registry["stable"] = stable
    registry["grant"]["digest"] = "sha256:" + hashlib.sha256(stable).hexdigest()
    registry["bad_signature"] = not signed
    registry["release_delay"] = {"v0.15.2": 0.18}
    registry["manifests"] = {"0.15.2": stable}
    monkeypatch.setattr(updates, "TIMEOUT_S", 0.3)

    response = await client.post("/api/v1/system/updates/check", headers=owner)
    body = response.json()
    assert response.status_code == 200 and body["latest"] == "0.15.2"
    assert body["approved"] is signed


@pytest.mark.parametrize("missing", ["freigabe-pelican.json", "freigabe-pelican.json.sig"])
async def test_missing_pelican_grant_file_clears_approval_despite_a_slow_download(
    client, db_session, test_settings, registry, monkeypatch, missing,
):
    owner = await _owner(client)
    assert (await update_check.check_now(db_session, test_settings))["approved"] is True
    registry["missing_assets"] = {missing}
    other = "freigabe-pelican.json" if missing.endswith(".sig") else "freigabe-pelican.json.sig"
    registry["asset_delay"] = {other: 1}
    monkeypatch.setattr(updates, "TIMEOUT_S", 0.3)

    response = await client.post("/api/v1/system/updates/check", headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["latest"] == "0.15.2" and body["approved"] is False


async def test_unidentified_old_stable_keeps_the_last_known_result(db_session, test_settings, registry):
    first = await update_check.check_now(db_session, test_settings)
    assert first["latest"] == "0.15.2"
    registry["stable"] = b'{"schemaVersion":2}'
    registry["tags"] = ["0.16.0", "stable"]

    result = await update_check.check_now(db_session, test_settings)

    assert result["source"] == "offline" and result["latest"] == "0.15.2"


async def test_pelican_security_release_sends_a_notice(client, db_session, registry):
    owner = await _owner(client)
    registry["stable"] = MANIFEST.replace(b'"neu"', b'"sicherheit"')
    registry["grant"]["digest"] = "sha256:" + hashlib.sha256(registry["stable"]).hexdigest()
    response = await client.post("/api/v1/system/updates/check", headers=owner)
    assert response.status_code == 200 and response.json()["kinds"] == ["sicherheit"]
    notice = await db_session.scalar(select(Notification).where(Notification.title == update_check.SECURITY_TITLE))
    assert notice is not None


async def test_expired_pelican_grant_keeps_security_update_visible(client, db_session, registry, panel):
    owner = await _owner(client)
    await configure(client, owner)
    registry["stable"] = MANIFEST.replace(b'"neu"', b'"sicherheit"')
    registry["grant"].update(digest="sha256:" + hashlib.sha256(registry["stable"]).hexdigest(),
                             expires_at=int(time.time()) - 1)

    searched = await client.post("/api/v1/system/updates/check", headers=owner)
    cached = await client.get("/api/v1/system/updates", headers=owner)

    for response in (searched, cached):
        body = response.json()
        assert response.status_code == 200
        assert body["latest"] == "0.15.2" and body["available"] is True
        assert body["kinds"] == ["sicherheit"] and body["approved"] is False
    assert await db_session.scalar(select(Notification).where(Notification.title == update_check.SECURITY_TITLE))
    assert (await apply(client, owner)).json()["code"] == "not_released"
    assert not panel["calls"]


@pytest.mark.parametrize("failure", ["signature", "key", "expired", "future", "repository", "digest", "offline", "stable", "version", "pinned", "uuid", "custom"])
async def test_refused_updates_never_send_power(client, test_settings, registry, panel, failure):
    owner = await _owner(client)
    assert (await configure(client, owner)).status_code == 200
    if failure == "signature":
        registry["bad_signature"] = True
    elif failure == "key":
        registry["grant"]["key_id"] = "0" * 16
    elif failure == "expired":
        registry["grant"]["expires_at"] = int(time.time()) - 1
    elif failure == "future":
        registry["grant"].update(issued_at=int(time.time()) + 1000, expires_at=int(time.time()) + 2000)
    elif failure == "repository":
        registry["grant"]["repo"] = updates.OFFICIAL_IMAGE
    elif failure == "digest":
        registry["grant"]["digest"] = "sha256:" + "ab" * 32
    elif failure == "offline":
        registry["offline"] = True
    elif failure == "stable":
        registry["stable"] = b'{"schemaVersion":2}'
    elif failure == "pinned":
        panel["image"] = f"{pelican.IMAGE}:0.15.0"
    elif failure == "uuid":
        panel["uuid"] = str(uuid4())
    elif failure == "custom":
        test_settings.image = None
    response = await apply(client, owner, **({"version": "0.16.0-rc1"} if failure == "version" else {}))
    assert response.status_code == 409, response.text
    assert all(r.method != "POST" for r in panel["calls"])


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 429])
async def test_refused_restart_drops_the_request(client, db_session, registry, panel, caplog, status):
    owner = await _owner(client)
    await configure(client, owner)
    panel["status"] = status
    response = await apply(client, owner)
    assert response.status_code == 502 and response.json()["code"] == "pelican_api_failed"
    assert response.json()["detail"].startswith("Pelican hat die Anfrage abgelehnt:")
    assert "request_id" not in response.json()
    assert len(panel["calls"]) == 2
    assert await settings_service.get_global(db_session, pelican.PENDING_KEY) is None
    assert API_KEY not in response.text + caplog.text


@pytest.mark.parametrize("status", [200, 301, 302, 307, 500, 502, 503, 504])
async def test_unclear_restart_answer_keeps_the_request(client, db_session, registry, panel, caplog, status):
    owner = await _owner(client)
    await configure(client, owner)
    panel["status"] = status
    response = await apply(client, owner)
    body = response.json()
    assert response.status_code == 502 and body["code"] == "pelican_restart_unclear"
    assert body["detail"] == f"Das Panel antwortet mit HTTP {status}. Der Neustart kann trotzdem laufen. Prüfe den Server im Panel."
    pending = await settings_service.get_global(db_session, pelican.PENDING_KEY)
    assert body["request_id"] == pending["id"]
    view = (await client.get("/api/v1/system/updates", headers=owner)).json()["pelican"]
    assert view["pending"] is True and view["pending_id"] == pending["id"]
    assert (await apply(client, owner)).json()["code"] == "request_pending"
    db_session.expire_all()
    entries = (await db_session.scalars(select(AuditEntry).where(AuditEntry.action.like("system.update.%"))
                                        .order_by(AuditEntry.ts))).all()
    assert [(e.action, e.detail.get("code"), e.detail.get("request_id")) for e in entries] == [
        ("system.update.requested", None, None),
        ("system.update.request_unclear", "pelican_restart_unclear", pending["id"]),
        ("system.update.request_refused", "request_pending", None),
    ]
    assert API_KEY not in response.text + caplog.text


@pytest.mark.parametrize("status,code", [(301, "pelican_redirect"), (308, "pelican_redirect"),
                                         (401, "pelican_api_failed"), (500, "pelican_api_failed")])
async def test_failed_server_lookup_sends_no_restart(client, db_session, registry, panel, caplog, status, code):
    owner = await _owner(client)
    await configure(client, owner)
    panel["get_status"] = status
    response = await apply(client, owner)
    assert response.status_code == 502 and response.json()["code"] == code
    assert [r.method for r in panel["calls"]] == ["GET"]
    assert await settings_service.get_global(db_session, pelican.PENDING_KEY) is None
    assert API_KEY not in response.text + caplog.text


@pytest.mark.parametrize("error,code", [(httpx.ReadTimeout(API_KEY), "pelican_timeout"),
                                      (httpx.ConnectError(API_KEY), "pelican_connection")])
async def test_network_errors_are_safe(client, registry, panel, error, code):
    owner = await _owner(client)
    await configure(client, owner)
    panel["error"] = error
    response = await apply(client, owner)
    assert response.status_code == 502 and response.json()["code"] == code
    assert API_KEY not in response.text


async def test_uncertain_power_result_keeps_the_request_for_the_next_boot(client, db_session, registry, panel):
    owner = await _owner(client)
    await configure(client, owner)
    panel["post_error"] = httpx.ReadTimeout(API_KEY)
    response = await apply(client, owner)
    assert response.status_code == 502 and response.json()["code"] == "pelican_timeout"
    pending = await settings_service.get_global(db_session, pelican.PENDING_KEY)
    assert pending["to"] == "0.15.2"
    assert response.json()["request_id"] == pending["id"]
    status = (await client.get("/api/v1/system/updates", headers=owner)).json()
    assert status["pelican"]["pending_id"] == pending["id"]


@pytest.mark.parametrize("error", [httpx.ConnectError(API_KEY), httpx.ConnectTimeout(API_KEY)])
async def test_restart_that_never_reached_the_panel_can_be_retried(client, db_session, registry, panel, caplog, error):
    owner = await _owner(client)
    await configure(client, owner)
    panel["post_error"] = error
    response = await apply(client, owner)
    body = response.json()
    assert response.status_code == 502 and body["code"] == "pelican_connection"
    assert body["detail"] == "Pelican ist nicht erreichbar. Prüfe Panel-Adresse und TLS-Zertifikat."
    assert "request_id" not in body
    assert await settings_service.get_global(db_session, pelican.PENDING_KEY) is None
    panel["post_error"] = None
    assert (await apply(client, owner)).status_code == 202
    assert API_KEY not in response.text + caplog.text


@pytest.mark.parametrize("error", [httpx.ReadError(API_KEY), httpx.RemoteProtocolError(API_KEY), httpx.WriteError(API_KEY)])
async def test_connection_lost_after_sending_keeps_the_restart(client, db_session, registry, panel, caplog, error):
    owner = await _owner(client)
    await configure(client, owner)
    panel["post_error"] = error
    response = await apply(client, owner)
    body = response.json()
    assert response.status_code == 502 and body["code"] == "pelican_restart_unclear"
    assert body["detail"] == ("Die Verbindung zum Panel ist abgebrochen. Der Neustart kann trotzdem laufen. "
                              "Prüfe den Server im Panel.")
    pending = await settings_service.get_global(db_session, pelican.PENDING_KEY)
    assert body["request_id"] == pending["id"]
    panel["post_error"] = None
    assert (await apply(client, owner)).json()["code"] == "request_pending"
    assert API_KEY not in response.text + caplog.text


async def test_panel_and_stable_recheck_run_without_database_transaction(db_session, test_settings, monkeypatch, registry, panel):
    await pelican.configure(db_session, test_settings, panel="https://panel.example", api_key=API_KEY, user_id=UUID)
    original_api = pelican._api
    original_check = pelican._check_stable
    transactions = []

    async def api(*args, **kwargs):
        transactions.append((args[1], db_session.in_transaction()))
        return await original_api(*args, **kwargs)

    async def check(*args, **kwargs):
        transactions.append(("stable", db_session.in_transaction()))
        return await original_check(*args, **kwargs)

    monkeypatch.setattr(pelican, "_api", api)
    monkeypatch.setattr(pelican, "_check_stable", check)
    await pelican.apply(db_session, test_settings, version="0.15.2")
    assert transactions == [("GET", False), ("stable", False), ("POST", False)]


async def test_panel_request_ignores_environment_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:1234")
    async with pelican._client() as client:
        assert not any(client._mounts.values())
        assert client.follow_redirects is False


async def test_panel_response_has_a_total_deadline(monkeypatch):
    import asyncio

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"attributes":'
            await asyncio.sleep(1)
            yield b"{}}"

    monkeypatch.setattr(pelican, "TIMEOUT_S", 0.01)
    async with pelican._client(httpx.MockTransport(lambda r: httpx.Response(200, stream=SlowBody()))) as client:
        with pytest.raises(pelican.HelperRefused, match="pelican_timeout"):
            await pelican._api(client, "GET", "https://panel.example", API_KEY)


async def test_missing_key_and_uuid_give_instructions(client, registry, monkeypatch):
    owner = await _owner(client)
    response = await apply(client, owner)
    assert response.status_code == 409 and response.json()["code"] == "pelican_key_missing"
    assert "Hinterlege ihn unter Pelican-Zugang" in response.json()["detail"]
    monkeypatch.setenv("P_SERVER_UUID", "../other")
    assert (await apply(client, owner)).json()["code"] == "pelican_uuid_missing"


async def test_owner_password_and_totp_are_required(client, db_session, registry, panel):
    from totp_helpers import setup_confirm_code

    owner = await _owner(client)
    for role in ("viewer", "admin"):
        user = await _user_with_role(client, db_session, role, role + "1")
        assert (await configure(client, user)).status_code == 403
        assert (await apply(client, user)).status_code == 403
    assert (await configure(client, owner, current_password="")).status_code == 403
    assert (await apply(client, owner, current_password="")).status_code == 403
    assert (await configure(client, owner, current_password="wrong")).status_code == 400
    setup = await client.post("/api/v1/me/totp/setup", headers=owner, json={"current_password": OWNER_PW})
    assert setup.status_code == 200, setup.text
    confirmed = await client.post("/api/v1/me/totp/confirm", headers=owner,
                                  json={"code": setup_confirm_code(setup.json()["secret"])})
    assert confirmed.status_code == 200, confirmed.text
    assert (await configure(client, owner)).json()["code"] == "totp_missing"
    assert (await apply(client, owner)).json()["code"] == "totp_missing"
    assert not panel["calls"]


async def test_pelican_mutations_require_login(client, registry):
    assert (await configure(client, {})).status_code == 401
    assert (await apply(client, {})).status_code == 401


@pytest.mark.parametrize("method,suffix,body", [
    ("PUT", "/value", {"value": "replacement_value", "current_password": "whatever-1234"}),
    ("PATCH", "", {"description": "changed"}),
    ("DELETE", "", {"current_password": "whatever-1234"}),
])
async def test_pelican_key_is_protected_in_the_vault(client, db_session, registry, method, suffix, body):
    owner = await _owner(client)
    admin = await _user_with_role(client, db_session, "admin", "pelican-admin")
    assert (await configure(client, owner)).status_code == 200
    secret_id = (await settings_service.get_global(db_session, pelican.CONFIG_KEY))["secret_id"]
    response = await client.request(method, f"/api/v1/secrets/{secret_id}{suffix}", headers=admin, json=body)
    assert response.status_code == 409


async def test_configuration_requires_pelican(client, monkeypatch):
    monkeypatch.delenv("P_SERVER_UUID", raising=False)
    monkeypatch.delenv("NODVARD_DECK_PELICAN", raising=False)
    owner = await _owner(client)
    assert (await configure(client, owner)).json()["code"] == "pelican_missing"


async def test_invalid_key_does_not_appear_in_validation_errors(client, registry):
    owner = await _owner(client)
    for key in (API_KEY + "\n", API_KEY * 100):
        response = await configure(client, owner, api_key=key)
        assert response.status_code == 422
        assert API_KEY not in str(response.json())


@pytest.mark.parametrize("pending", [{"id": UUID}, ["invalid"], {"id": UUID, "boot_id": "old-boot", "at": "invalid"}])
async def test_invalid_pending_restart_is_discarded(db_session, test_settings, registry, pending):
    await settings_service.set_global(db_session, pelican.PENDING_KEY, pending)
    await db_session.commit()
    await pelican.record_result(test_settings)
    assert await settings_service.get_global(db_session, pelican.PENDING_KEY) is None
    entries = (await db_session.scalars(select(AuditEntry).where(AuditEntry.actor_id == "pelican-updates"))).all()
    assert len(entries) == 1 and entries[0].action == "system.update.failed"
    assert entries[0].reason == "pelican_pending_invalid"


async def test_undecodable_pending_restart_from_a_backup_is_discarded(db_session, test_settings, registry):
    await settings_service.set_global(db_session, pelican.PENDING_KEY, {"id": UUID})
    await db_session.execute(text("UPDATE settings SET value = CAST(X'7B2276616C7565223A22FF227D' AS TEXT) WHERE key = :key"),
                             {"key": pelican.PENDING_KEY})
    await db_session.commit()
    await pelican.record_result(test_settings)
    await pelican.record_result(test_settings)
    assert not await db_session.scalar(select(func.count()).select_from(Setting).where(Setting.key == pelican.PENDING_KEY))
    entries = (await db_session.scalars(select(AuditEntry).where(AuditEntry.actor_id == "pelican-updates"))).all()
    assert [entry.reason for entry in entries] == ["pelican_pending_invalid"]


def _fail_pending_reads(monkeypatch, message):
    execute = AsyncSession.execute

    async def failing(session, statement, *args, **kwargs):
        if getattr(statement, "is_select", False) and pelican.PENDING_KEY in statement.compile().params.values():
            raise OperationalError(str(statement), {}, sqlite3.OperationalError(message))
        return await execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", failing)
    return lambda: monkeypatch.setattr(AsyncSession, "execute", execute)


@pytest.mark.parametrize("message", ["database is locked", "disk I/O error"])
async def test_other_database_errors_keep_the_pending_restart(db_session, test_settings, registry, monkeypatch, message):
    entry = {"id": UUID, "from": "0.15.0", "to": "0.15.2", "at": int(time.time()), "boot_id": str(uuid4())}
    await settings_service.set_global(db_session, pelican.PENDING_KEY, entry)
    await db_session.commit()
    restore = _fail_pending_reads(monkeypatch, message)
    with pytest.raises(OperationalError, match=message):
        await pelican.record_result(test_settings)
    restore()
    assert await settings_service.get_global(db_session, pelican.PENDING_KEY) == entry
    assert not (await db_session.scalars(select(AuditEntry).where(AuditEntry.actor_id == "pelican-updates"))).all()


async def test_start_with_a_locked_database_keeps_the_restart(app_db, test_settings, registry, monkeypatch,  # noqa: F811
                                                              caplog):
    from nodvard_deck.main import app, lifespan

    entry = {"id": UUID, "from": "0.15.0", "to": "0.15.2", "at": int(time.time()), "boot_id": str(uuid4())}
    async with app_db() as session:
        await settings_service.set_global(session, pelican.PENDING_KEY, entry)
        await session.commit()
    restore = _fail_pending_reads(monkeypatch, "database is locked")
    with caplog.at_level(logging.WARNING, logger="nodvard_deck.boot"):
        async with lifespan(app):
            pass
    restore()
    assert "pelican_record_result_failed" in caplog.text and "database is locked" in caplog.text
    async with app_db() as session:
        assert await settings_service.get_global(session, pelican.PENDING_KEY) == entry
        view = await pelican.status_view(session, test_settings, {"latest": None})
    assert view["pelican"]["last_result"]["request_id"] == UUID


async def test_restart_timeout_is_recorded(db_session, test_settings, registry):
    await settings_service.set_global(db_session, pelican.PENDING_KEY, {
        "id": UUID, "from": "0.15.0", "to": "0.15.2", "at": int(time.time()) - 1801, "boot_id": pelican.BOOT_ID})
    await pelican.status_view(db_session, test_settings, {"latest": None})
    assert await settings_service.get_global(db_session, pelican.PENDING_KEY) is None
    assert (await settings_service.get_global(db_session, pelican.RESULT_KEY))["success"] is False


@pytest.mark.parametrize("wall_shift", [-3600, 3600])
async def test_restart_expires_by_elapsed_time(client, registry, panel, monkeypatch, wall_shift):
    owner = await _owner(client)
    assert (await configure(client, owner)).status_code == 200
    wall, elapsed = int(time.time()), 100
    registry["grant"].update(issued_at=wall - 7200, expires_at=wall + 7200)
    monkeypatch.setattr(pelican, "time", SimpleNamespace(time=lambda: wall, monotonic=lambda: elapsed))
    requested = await apply(client, owner)
    assert requested.status_code == 202
    wall += wall_shift
    elapsed += 1799

    before = await client.get("/api/v1/system/updates", headers=owner)
    assert before.json()["pelican"]["pending"] is True
    elapsed += 1
    after = await client.get("/api/v1/system/updates", headers=owner)
    view = after.json()["pelican"]
    assert view["pending"] is False
    assert view["last_result"]["request_id"] == requested.json()["request_id"]
    assert view["last_result"]["success"] is False
    retry = await apply(client, owner)
    assert retry.status_code == 202, retry.json().get("code")


async def test_clock_rollback_keeps_restart_until_the_next_boot(db_session, test_settings, registry, monkeypatch):
    await settings_service.set_global(db_session, pelican.PENDING_KEY, {
        "id": UUID, "from": "0.15.0", "to": "0.15.2", "at": int(time.time()) + 600, "boot_id": pelican.BOOT_ID,
    })
    await db_session.commit()

    view = await pelican.status_view(db_session, test_settings, {"latest": None})
    assert view["pelican"]["pending"] is True
    monkeypatch.setattr(pelican, "BOOT_ID", str(uuid4()))
    test_settings.build = "0.15.2"

    view = await pelican.status_view(db_session, test_settings, {"latest": None})
    assert view["pelican"]["pending"] is False
    assert view["pelican"]["last_result"]["success"] is True
    assert view["pelican"]["last_result"]["request_id"] == UUID


async def test_parallel_status_requests_record_one_result(tmp_path, test_settings, registry, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'updates.db').as_posix()}")
    sessions = async_sessionmaker(engine)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Setting.__table__.create)
            await conn.run_sync(AuditEntry.__table__.create)
        async with sessions.begin() as session:
            await settings_service.set_global(session, pelican.PENDING_KEY, {
                "id": UUID, "from": "0.15.0", "to": "0.15.2",
                "at": int(time.time()) - 1801, "boot_id": pelican.BOOT_ID,
            })

        execute = AsyncSession.execute
        both_read = asyncio.Barrier(2)
        reads = 0

        async def execute_together(session, statement, *args, **kwargs):
            nonlocal reads
            result = await execute(session, statement, *args, **kwargs)
            if reads < 2 and statement.is_select and pelican.PENDING_KEY in statement.compile().params.values():
                reads += 1
                await both_read.wait()
            return result

        monkeypatch.setattr(AsyncSession, "execute", execute_together)

        async def status():
            async with sessions.begin() as session:
                await pelican.status_view(session, test_settings, {"latest": None})

        await asyncio.wait_for(asyncio.gather(status(), status()), 10)
        async with sessions() as session:
            entries = (await session.scalars(select(AuditEntry))).all()
            assert [entry.target_id for entry in entries] == [UUID]
            assert await settings_service.get_global(session, pelican.PENDING_KEY) is None
    finally:
        await engine.dispose()


@pytest.mark.parametrize("current,success", [("0.15.2", True), ("0.15.0", False), ("0.15.3", False)])
async def test_restart_result_is_recorded_once(db_session, test_settings, registry, monkeypatch, current, success):
    await settings_service.set_global(db_session, pelican.PENDING_KEY, {
        "id": UUID, "from": "0.15.0", "to": "0.15.2", "at": int(time.time()), "boot_id": str(uuid4())})
    await db_session.commit()
    test_settings.build = current

    @asynccontextmanager
    async def scope():
        yield db_session
        await db_session.commit()

    monkeypatch.setattr(pelican, "session_scope", scope)
    await pelican.record_result(test_settings)
    await pelican.record_result(test_settings)
    result = await settings_service.get_global(db_session, pelican.RESULT_KEY)
    assert result == {"request_id": UUID, "from": "0.15.0", "to": "0.15.2", "current": current, "success": success}
    entries = (await db_session.scalars(select(AuditEntry).where(AuditEntry.actor_id == "pelican-updates"))).all()
    assert len(entries) == 1 and entries[0].outcome == ("success" if success else "failure")


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"attributes":null}', b"x" * (pelican.MAX_BODY_BYTES + 1)])
async def test_invalid_panel_response_is_refused(body):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))) as client:
        with pytest.raises(pelican.HelperRefused, match="pelican_response"):
            await pelican._api(client, "GET", "https://panel.example/api/client/servers/" + UUID, API_KEY)
