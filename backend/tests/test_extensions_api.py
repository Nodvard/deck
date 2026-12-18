"""Abnahmetest fuer den Extension-Host: `hello-world` aktivieren/deaktivieren ueber die API
aendert Navigation (`/pages`), Widget-Katalog (`/widgets`) und Routen
(`/api/v1/ext/hello-world/...`) zur Laufzeit, ohne Neustart.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from nodvard_deck.services import extensions as extensions_service

from extension_test_support import enable_module

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"


@pytest.fixture(autouse=True)
def _cleanup_sys_path():
    before = list(sys.path)
    yield
    sys.path[:] = before
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_", "lattice_ext_")):
            del sys.modules[name]


async def _bootstrap_owner(client, username="owner1", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


async def _create_user_with_role(db_session, *, username, password, role):
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username=username, password_hash=security.hash_password(password), is_active=True)
    user.roles.append(roles[role])
    db_session.add(user)
    await db_session.flush()
    return user


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _discover_real_hello_world(db_session, test_settings) -> None:
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)


async def test_extensions_show_new_permissions_until_confirmed(client, db_session, test_settings):
    headers = _auth_header(await _bootstrap_owner(client))
    await _discover_real_hello_world(db_session, test_settings)
    record = await extensions_service.get_record(db_session, "hello-world")
    record.granted_permissions = ["secrets.read", "hosts.read", "schedule.register", "audit.write"]
    await db_session.commit()

    listed = await client.get("/api/v1/extensions", headers=headers)
    assert listed.status_code == 200
    item = next(e for e in listed.json() if e["id"] == "hello-world")
    assert item["pending_permissions"] == ["notify.send", "events.publish:hello.tick"]
    assert item["granted_permissions"] == record.granted_permissions

    path = "/api/v1/extensions/hello-world/enable"
    assert (await client.post(path, headers=headers)).status_code == 409
    stale = await client.post(path, headers=headers, json={"confirmed_permissions": ["hosts.read"]})
    assert stale.status_code == 409
    unchanged = (await client.get("/api/v1/extensions/hello-world", headers=headers)).json()
    assert unchanged["state"] == "disabled"
    assert unchanged["granted_permissions"] == item["granted_permissions"]
    enabled = await client.post(path, headers=headers, json={"confirmed_permissions": item["pending_permissions"]})
    assert enabled.status_code == 200
    assert enabled.json()["pending_permissions"] == []
    assert (await client.post("/api/v1/extensions/hello-world/disable", headers=headers)).status_code == 200
    assert (await client.post(path, headers=headers)).status_code == 200


@pytest.mark.parametrize("invalid", [[25, "notify.send"], 25, "notify.send"])
async def test_boot_isolates_invalid_stored_permissions(client, db_session, test_settings, invalid):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.main import app

    headers = _auth_header(await _bootstrap_owner(client))
    await _discover_real_hello_world(db_session, test_settings)
    record = await extensions_service.get_record(db_session, "hello-world")
    record.state = "enabled"
    record.granted_permissions = invalid
    await db_session.commit()

    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    assert "hello-world" not in get_extension_runtime().loaded
    response = await client.get("/api/v1/extensions/hello-world", headers=headers)
    assert response.status_code == 200
    assert response.json()["granted_permissions"] == []
    assert response.json()["pending_permissions"] == record.manifest["permissions"]
    confirmed = await client.post(
        "/api/v1/extensions/hello-world/enable", headers=headers,
        json={"confirmed_permissions": response.json()["pending_permissions"]},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["state"] == "enabled"


@pytest.mark.asyncio
async def test_capabilities_is_public_and_starts_without_extensions(client):
    r = await client.get("/api/v1/capabilities")
    assert r.status_code == 200
    body = r.json()
    assert body["extensions"] == []
    assert "list" in body["view_types"]


@pytest.mark.asyncio
async def test_capabilities_reports_demo_mode_feature_flag(client, test_settings):
    off = await client.get("/api/v1/capabilities")
    assert off.json()["feature_flags"] == {"demo_mode": False, "terminal": False, "files": False}

    test_settings.demo_mode = True
    on = await client.get("/api/v1/capabilities")
    assert on.json()["feature_flags"] == {"demo_mode": True, "terminal": False, "files": False}


@pytest.mark.asyncio
async def test_capabilities_follow_terminal_and_file_providers(client, db_session, test_settings):
    token = await _bootstrap_owner(client)
    headers = _auth_header(token)
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)

    async def flags():
        response = await client.get("/api/v1/capabilities")
        assert response.status_code == 200
        return response.json()["feature_flags"]

    async def toggle(ext_id, action):
        path = f"/api/v1/extensions/{ext_id}/{action}"
        if action == "enable":
            response = await enable_module(client, path, headers=headers)
        else:
            response = await client.post(path, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["state"] == ("enabled" if action == "enable" else "disabled")

    assert await flags() == {"demo_mode": False, "terminal": False, "files": False}
    await toggle("terminal", "enable")
    assert await flags() == {"demo_mode": False, "terminal": True, "files": True}

    await toggle("nextcloud", "enable")
    await toggle("terminal", "disable")
    assert await flags() == {"demo_mode": False, "terminal": False, "files": True}

    await toggle("nextcloud", "disable")
    assert await flags() == {"demo_mode": False, "terminal": False, "files": False}

    await toggle("terminal", "enable")
    assert await flags() == {"demo_mode": False, "terminal": True, "files": True}
    await toggle("terminal", "disable")


@pytest.mark.asyncio
async def test_capabilities_recognize_other_terminal_providers(client):
    from nodvard_sdk.capabilities import TerminalTarget

    from nodvard_deck.ext.runtime import get_extension_runtime

    registry = get_extension_runtime().capabilities
    registry.provide("custom-shell", TerminalTarget, object())
    response = await client.get("/api/v1/capabilities")
    assert response.json()["feature_flags"]["terminal"] is True
    assert response.json()["feature_flags"]["files"] is False

    registry.clear_extension("custom-shell")
    response = await client.get("/api/v1/capabilities")
    assert response.json()["feature_flags"]["terminal"] is False


@pytest.mark.asyncio
async def test_full_enable_disable_cycle_changes_nav_widgets_and_routes_without_restart(
    client, db_session, test_settings
):
    token = await _bootstrap_owner(client)
    await _discover_real_hello_world(db_session, test_settings)

    listed = await client.get("/api/v1/extensions", headers=_auth_header(token))
    assert listed.status_code == 200
    by_id = {e["id"]: e for e in listed.json()}
    assert by_id["hello-world"]["state"] == "disabled"

    # VOR dem Aktivieren: weder Seite noch Widget noch eigene Route.
    pages_before = await client.get("/api/v1/pages", headers=_auth_header(token))
    widgets_before = await client.get("/api/v1/widgets", headers=_auth_header(token))
    assert pages_before.json() == []
    assert widgets_before.json() == []
    route_before = await client.get("/api/v1/ext/hello-world/widgets/hello", headers=_auth_header(token))
    assert route_before.status_code == 404

    enabled = await enable_module(client, "/api/v1/extensions/hello-world/enable", headers=_auth_header(token))
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["state"] == "enabled"

    # DANACH, OHNE NEUSTART: Navigation, Widget-Katalog und Route aendern sich.
    pages_after = await client.get("/api/v1/pages", headers=_auth_header(token))
    widgets_after = await client.get("/api/v1/widgets", headers=_auth_header(token))
    assert [p["id"] for p in pages_after.json()] == ["hello"]
    assert [w["id"] for w in widgets_after.json()] == ["hello"]

    route_after = await client.get("/api/v1/ext/hello-world/widgets/hello", headers=_auth_header(token))
    assert route_after.status_code == 200
    assert route_after.json()["data"][0]["title"] == "Hallo Welt"

    caps = await client.get("/api/v1/capabilities")
    assert any(e["id"] == "hello-world" for e in caps.json()["extensions"])

    # Deaktivieren macht ALLES davon wieder rueckgaengig -- immer noch ohne Neustart.
    disabled = await client.post("/api/v1/extensions/hello-world/disable", headers=_auth_header(token))
    assert disabled.status_code == 200
    assert disabled.json()["state"] == "disabled"

    assert (await client.get("/api/v1/pages", headers=_auth_header(token))).json() == []
    assert (await client.get("/api/v1/widgets", headers=_auth_header(token))).json() == []
    assert (
        await client.get("/api/v1/ext/hello-world/widgets/hello", headers=_auth_header(token))
    ).status_code == 404
    caps_after = await client.get("/api/v1/capabilities")
    assert caps_after.json()["extensions"] == []


@pytest.mark.asyncio
async def test_bundled_extension_shows_program_version_but_third_party_its_own(client, db_session, test_settings):
    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.version import __version__

    token = await _bootstrap_owner(client)
    await _discover_real_hello_world(db_session, test_settings)

    own = (await client.get("/api/v1/extensions/hello-world", headers=_auth_header(token))).json()
    assert own["bundled"] is True
    assert own["display_version"] == __version__
    record = await db_session.get(ExtensionRecord, "hello-world")
    assert own["version"] == record.version, "version bleibt die aus dem Manifest"

    record.source, record.version = "pip", "2.3.4"
    await db_session.flush()
    listed = {e["id"]: e for e in (await client.get("/api/v1/extensions", headers=_auth_header(token))).json()}
    assert listed["hello-world"]["bundled"] is False
    assert listed["hello-world"]["display_version"] == "2.3.4"
    assert listed["hello-world"]["version"] == "2.3.4"


@pytest.mark.asyncio
async def test_include_router_permission_param_protects_route_default_needs_login(
    client, db_session, test_settings
):
    """`ctx.api.include_router(..., permission=...)` verlangt Anmeldung UND Berechtigung.
    `/widgets/hello` ist der Default-Fall (kein `permission=`): auch er verlangt eine
    Anmeldung, keine bestimmte Berechtigung. `/protected-widget` verlangt zusaetzlich
    `hosts.read`."""
    await _discover_real_hello_world(db_session, test_settings)
    token = await _bootstrap_owner(client)
    await enable_module(client, "/api/v1/extensions/hello-world/enable", headers=_auth_header(token))

    unauthenticated = await client.get("/api/v1/ext/hello-world/protected-widget")
    assert unauthenticated.status_code == 401

    authenticated = await client.get(
        "/api/v1/ext/hello-world/protected-widget", headers=_auth_header(token)
    )
    assert authenticated.status_code == 200
    assert authenticated.json() == {"ok": True}

    # Der Default (kein permission=) verlangt eine Anmeldung, aber keine Berechtigung.
    default_anonymous = await client.get("/api/v1/ext/hello-world/widgets/hello")
    assert default_anonymous.status_code == 401
    default_logged_in = await client.get(
        "/api/v1/ext/hello-world/widgets/hello", headers=_auth_header(token)
    )
    assert default_logged_in.status_code == 200


@pytest.mark.asyncio
async def test_sdk_example_loads_and_serves_fixed_data_with_required_permission(
    client, db_session, test_settings
):
    from nodvard_deck.core import security
    from nodvard_deck.models import Role, RolePermission, User

    await _discover_real_hello_world(db_session, test_settings)
    owner_token = await _bootstrap_owner(client)
    await enable_module(client,
        "/api/v1/extensions/hello-world/enable", headers=_auth_header(owner_token)
    )

    viewer = await _create_user_with_role(
        db_session, username="sdk-viewer", password="correct-horse-battery", role="viewer"
    )
    viewer_token = await _bootstrap_owner(
        client, username=viewer.username, password="correct-horse-battery"
    )
    guest = User(
        username="sdk-guest",
        password_hash=security.hash_password("correct-horse-battery"),
        is_active=True,
        roles=[
            Role(
                name="sdk-guest",
                permissions=[RolePermission(permission="notifications.read")],
            )
        ],
    )
    db_session.add(guest)
    await db_session.flush()
    guest_login = await client.post(
        "/api/v1/auth/login",
        json={"username": "sdk-guest", "password": "correct-horse-battery"},
    )
    guest_token = guest_login.json()["access_token"]

    path = "/api/v1/ext/hello-world/examples"
    assert (await client.get(path)).status_code == 401
    assert (await client.get(path, headers=_auth_header(guest_token))).status_code == 403
    response = await client.get(path, headers=_auth_header(viewer_token))
    assert response.status_code == 200
    assert response.json() == {
        "examples": [
            {"id": "server-1", "name": "Beispielserver", "status": "online"},
            {"id": "server-2", "name": "Testsystem", "status": "offline"},
        ]
    }


@pytest.mark.asyncio
async def test_notify_test_endpoint_creates_a_real_notification(client, db_session, test_settings):
    """`ctx.notify.send()` ueber einen echten HTTP-Request -- das
    Notification-Center selbst ist absichtlich nur lesend ueber die API erreichbar."""
    token = await _bootstrap_owner(client)
    await _discover_real_hello_world(db_session, test_settings)
    await enable_module(client, "/api/v1/extensions/hello-world/enable", headers=_auth_header(token))

    # Ohne Anmeldung kommt nichts an und es entsteht keine Meldung.
    anonymous = await client.post("/api/v1/ext/hello-world/notify-test")
    assert anonymous.status_code == 401
    unlisted = await client.get("/api/v1/notifications", headers=_auth_header(token))
    assert not any(n["title"] == "Testmeldung von hello-world" for n in unlisted.json())

    r = await client.post("/api/v1/ext/hello-world/notify-test", headers=_auth_header(token))
    assert r.status_code == 200, r.text

    listed = await client.get("/api/v1/notifications", headers=_auth_header(token))
    assert any(n["title"] == "Testmeldung von hello-world" for n in listed.json())


@pytest.mark.asyncio
async def test_vault_use_isolation_survives_a_real_extension_request_failure(
    client, db_session, test_settings
):
    """Die Auflage aus Commit 1ee1dbe, jetzt gegen den echten Aufrufer: der
    Extension-Host ruft ctx.vault_use() ueber einen echten HTTP-Request auf, der
    danach absichtlich scheitert (500) -- der secret.used-Audit-Eintrag muss trotzdem
    stehen bleiben."""
    token = await _bootstrap_owner(client)
    await _discover_real_hello_world(db_session, test_settings)
    await enable_module(client, "/api/v1/extensions/hello-world/enable", headers=_auth_header(token))

    assert (await client.post("/api/v1/ext/hello-world/vault-use-and-fail")).status_code == 401

    r = await client.post("/api/v1/ext/hello-world/vault-use-and-fail", headers=_auth_header(token))
    assert r.status_code == 500

    audit = await client.get(
        "/api/v1/audit", params={"action": "secret.used"}, headers=_auth_header(token)
    )
    assert audit.status_code == 200
    entries = audit.json()
    assert len(entries) == 1
    assert entries[0]["actor_type"] == "extension"
    assert entries[0]["actor_id"] == "hello-world"
    assert entries[0]["detail"] == {"label": "hello-world-demo"}


@pytest.mark.asyncio
async def test_frontend_bundle_is_served_regardless_of_enabled_state(client, db_session, test_settings):
    """Das ESM-Bundle ist wie das Kern-Frontend selbst oeffentlich und haengt
    NICHT vom Ladezustand ab (docs/02 §5: der Kern liefert es unter
    `/api/v1/extensions/<id>/frontend/index.js`, ladbar per `import()` bevor die
    Seite ueberhaupt weiss, ob die Extension aktiv ist)."""
    await _discover_real_hello_world(db_session, test_settings)

    before_enable = await client.get("/api/v1/extensions/hello-world/frontend/index.js")
    assert before_enable.status_code == 200, before_enable.text
    assert before_enable.headers["content-type"].startswith("application/javascript")
    assert b"HelloPage" in before_enable.content

    token = await _bootstrap_owner(client)
    await enable_module(client, "/api/v1/extensions/hello-world/enable", headers=_auth_header(token))
    after_enable = await client.get("/api/v1/extensions/hello-world/frontend/index.js")
    assert after_enable.status_code == 200
    assert after_enable.content == before_enable.content


@pytest.mark.asyncio
async def test_frontend_bundle_must_be_revalidated_and_answers_304_when_unchanged(client, db_session, test_settings):
    """Live gefunden: nach einem Redeploy zeigte der Browser weiter das alte Bundle
    (fester URL ohne Inhaltshash, kein `Cache-Control` -> heuristisches Caching).
    `no-cache` zwingt zur Revalidierung; per ETag bleibt die ein billiges 304."""
    await _discover_real_hello_world(db_session, test_settings)

    first = await client.get("/api/v1/extensions/hello-world/frontend/index.js")
    assert first.headers["cache-control"] == "no-cache"
    etag = first.headers["etag"]

    revalidated = await client.get(
        "/api/v1/extensions/hello-world/frontend/index.js", headers={"If-None-Match": etag}
    )
    assert revalidated.status_code == 304


@pytest.mark.asyncio
async def test_frontend_bundle_404_for_unknown_extension_and_missing_manifest_field(
    client, db_session, test_settings
):
    missing_ext = await client.get("/api/v1/extensions/does-not-exist/frontend/index.js")
    assert missing_ext.status_code == 404

    # ntfy hat kein `frontend` in seiner extension.toml.
    await _discover_real_hello_world(db_session, test_settings)
    no_frontend_field = await client.get("/api/v1/extensions/ntfy/frontend/index.js")
    assert no_frontend_field.status_code == 404


@pytest.mark.asyncio
async def test_enable_requires_extensions_manage_permission(client, db_session, test_settings):
    await _create_user_with_role(db_session, username="viewer1", password="whatever123", role="viewer")
    await _discover_real_hello_world(db_session, test_settings)

    login = await client.post(
        "/api/v1/auth/login", json={"username": "viewer1", "password": "whatever123"}
    )
    token = login.json()["access_token"]

    r = await client.post("/api/v1/extensions/hello-world/enable", headers=_auth_header(token))
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_enable_unknown_extension_returns_404(client, db_session, test_settings):
    token = await _bootstrap_owner(client)
    r = await client.post("/api/v1/extensions/does-not-exist/enable", headers=_auth_header(token))
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_bundled_extension_missing_at_boot_is_reported_and_loads_if_restored(client, db_session, test_settings):
    from sqlalchemy import select

    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    token = await _bootstrap_owner(client)
    await _discover_real_hello_world(db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "hello-world")
    record.state = "enabled"
    record.granted_permissions = list(record.manifest["permissions"])
    await db_session.commit()

    async def stored() -> tuple[str, str | None]:
        await db_session.commit()
        row = (
            await db_session.execute(
                select(ExtensionRecord.state, ExtensionRecord.last_error).where(ExtensionRecord.id == "hello-world")
            )
        ).one()
        return row.state, row.last_error

    # Das Image enthält nur das andere Modul.
    network_manifest = test_settings.extensions_dir / "network" / "extension.toml"
    network = test_settings.data_dir / "ext" / "network"
    network.mkdir(parents=True)
    (network / "extension.toml").write_bytes(network_manifest.read_bytes())
    reset_extension_runtime()
    test_settings.extensions_dir = network.parent
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()

    state, last_error = await stored()
    assert (state, last_error) == ("enabled", None)

    one = await client.get("/api/v1/extensions/hello-world", headers=_auth_header(token))
    assert one.status_code == 200, one.text
    assert one.json()["state"] == "enabled"
    assert one.json()["unavailable"] is True
    assert one.json()["last_error"] == last_error
    assert one.json()["needs_setup"] is False
    listed = await client.get("/api/v1/extensions", headers=_auth_header(token))
    row = next(e for e in listed.json() if e["id"] == "hello-world")
    assert (row["state"], row["removal_reported"]) == ("enabled", True)
    assert (await client.get("/api/v1/pages", headers=_auth_header(token))).json() == []
    assert (
        await client.get("/api/v1/ext/hello-world/widgets/hello", headers=_auth_header(token))
    ).status_code == 404

    # Ausdrücklich einschalten: weiter 404, der gespeicherte Zustand bleibt.
    again = await enable_module(client, "/api/v1/extensions/hello-world/enable", headers=_auth_header(token))
    assert again.status_code == 404
    assert await stored() == (state, last_error)
    after = await client.get("/api/v1/extensions/hello-world", headers=_auth_header(token))
    assert after.json()["state"] == "enabled"
    assert after.json()["unavailable"] is True

    # Sobald das Modul zurück ist, greift die gespeicherte Einschaltentscheidung.
    reset_extension_runtime()
    await _discover_real_hello_world(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()

    assert await stored() == ("enabled", None)
    back = await client.get("/api/v1/extensions/hello-world", headers=_auth_header(token))
    assert back.json()["state"] == "enabled" and back.json()["last_error"] is None
    assert back.json()["unavailable"] is False
    assert back.json()["removal_reported"] is False

    assert [p["id"] for p in (await client.get("/api/v1/pages", headers=_auth_header(token))).json()] == ["hello"]
    assert (
        await client.get("/api/v1/ext/hello-world/widgets/hello", headers=_auth_header(token))
    ).status_code == 200

    disabled = await client.post("/api/v1/extensions/hello-world/disable", headers=_auth_header(token))
    assert disabled.json()["state"] == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["bundled", "pip"])
async def test_disabling_a_missing_extension_clears_the_error(client, db_session, test_settings, source):
    """Bewusstes Ausschalten einer fehlenden Erweiterung entfernt auch ihren Fehlerzustand."""
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    token = await _bootstrap_owner(client)
    await _discover_real_hello_world(db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "hello-world")
    record.state = "enabled"
    record.source = source
    await db_session.commit()
    reset_extension_runtime()
    test_settings.extensions_dir = Path(test_settings.data_dir) / "leer"
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()
    missing = await client.get("/api/v1/extensions/hello-world", headers=_auth_header(token))
    assert missing.json()["state"] == "error"
    assert missing.json()["unavailable"] is False
    assert "nicht gefunden" in missing.json()["last_error"]

    disabled = await client.post("/api/v1/extensions/hello-world/disable", headers=_auth_header(token))

    assert disabled.status_code == 200
    assert disabled.json()["state"] == "disabled"
    assert disabled.json()["last_error"] is None


@pytest.mark.asyncio
async def test_list_extensions_requires_authentication(client):
    r = await client.get("/api/v1/extensions")
    assert r.status_code == 401
