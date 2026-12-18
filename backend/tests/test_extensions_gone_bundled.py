"""Reste ausgelieferter Erweiterungen, die das Image nicht mehr mitbringt."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from nodvard_deck.services import extensions as extensions_service

from extension_test_support import enable_module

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
    """Start mit Registry-Zeile für hello-world, aber einem Image ohne das Modul."""
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    (await db_session.get(ExtensionRecord, "hello-world")).state = state
    await db_session.commit()
    reset_extension_runtime()
    test_settings.extensions_dir = _image_with(test_settings.data_dir / "ext", "network")
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()


def _image_with(path: Path, ext_id: str) -> Path:
    module = path / ext_id
    module.mkdir(parents=True)
    (module / "extension.toml").write_bytes((EXTENSIONS_DIR / ext_id / "extension.toml").read_bytes())
    return path


@pytest.mark.asyncio
async def test_empty_folder_does_not_hide_manifest(client, db_session, test_settings, tmp_path):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    (await db_session.get(ExtensionRecord, "network")).state = "enabled"
    await db_session.commit()

    path = tmp_path / "ext"
    shutil.copytree(EXTENSIONS_DIR / "network", path / "z-network")
    (path / "network").mkdir()
    reset_extension_runtime()
    test_settings.extensions_dir = path
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)

    pages = (await client.get("/api/v1/pages", headers=headers)).json()
    assert any(page["ext_id"] == "network" and page["component"] == "NetworkPage" for page in pages)


@pytest.mark.asyncio
async def test_missing_bundled_module_loads_again_when_it_returns(client, db_session, test_settings, tmp_path):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    network = await db_session.get(ExtensionRecord, "network")
    network.state = "enabled"
    await db_session.commit()

    reset_extension_runtime()
    test_settings.extensions_dir = _image_with(tmp_path / "ext", "hello-world")
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)

    reset_extension_runtime()
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    pages = (await client.get("/api/v1/pages", headers=headers)).json()
    assert any(page["ext_id"] == "network" and page["component"] == "NetworkPage" for page in pages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem",
    [
        "missing", "empty", "unreadable", "broken_manifest", "unknown_legacy_id", "known_legacy_id",
        "missing_manifest", "unidentified_module",
    ],
)
async def test_incomplete_bundled_scan_keeps_choice_and_does_not_report_removal(
    client, db_session, test_settings, tmp_path, monkeypatch, problem,
):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    network = await db_session.get(ExtensionRecord, "network")
    network.state = "enabled"
    if problem == "known_legacy_id":
        network.manifest = {**network.manifest, "legacy_ids": ["old-network"]}
    await db_session.commit()

    path = tmp_path / "ext"
    if problem == "empty":
        path.mkdir()
    elif problem == "missing_manifest":
        _image_with(path, "hello-world")
        (path / "network").mkdir()
    elif problem == "unidentified_module":
        _image_with(path, "hello-world")
        (path / "wegweiser" / "src").mkdir(parents=True)
    elif problem == "unreadable":
        path.mkdir()
        iterdir = Path.iterdir

        def iterdir_with_error(self):
            if self == path:
                raise PermissionError("Lesen verweigert")
            return iterdir(self)

        monkeypatch.setattr(Path, "iterdir", iterdir_with_error)
    elif problem in ("broken_manifest", "unknown_legacy_id", "known_legacy_id"):
        _image_with(path, "hello-world")
        renamed = path / "wegweiser"
        renamed.mkdir()
        manifests = {
            "broken_manifest": '[extension]\nid = "network"\nname = [\n',
            "unknown_legacy_id": '[extension]\nlegacy_ids = ["unknown-ext"]\n',
            "known_legacy_id": '[extension]\nlegacy_ids = ["old-network"]\n',
        }
        (renamed / "extension.toml").write_text(manifests[problem], encoding="utf-8")

    reset_extension_runtime()
    test_settings.extensions_dir = path
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()

    await db_session.refresh(network)
    assert network.state == "enabled"
    listed = (await client.get("/api/v1/extensions", headers=headers)).json()
    one = next(row for row in listed if row["id"] == "network")
    assert one["state"] == "error" and one["unavailable"] is False and one["last_error"]
    if problem in ("known_legacy_id", "missing_manifest"):
        assert extensions_service.BROKEN_MANIFEST in one["last_error"]
    assert (await client.get("/api/v1/notifications", headers=headers)).json() == []


@pytest.mark.asyncio
async def test_removal_notification_retries_after_insert_failure(
    client, db_session, test_settings, tmp_path, monkeypatch, caplog,
):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.services import notifications

    headers = await _owner_header(client)
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    (await db_session.get(ExtensionRecord, "network")).state = "enabled"
    await db_session.commit()
    test_settings.extensions_dir = _image_with(tmp_path / "ext", "hello-world")
    prepare = notifications.prepare_delivery

    async def fail_after_insert(session, **kwargs):
        await prepare(session, **kwargs)
        raise RuntimeError("Meldung konnte nicht angelegt werden")

    async def boot():
        reset_extension_runtime()
        await extensions_service.discover_and_sync(db_session, test_settings)
        await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
        await db_session.commit()

    with monkeypatch.context() as patch:
        patch.setattr(notifications, "prepare_delivery", fail_after_insert)
        await boot()
    assert "Meldung zur entfallenen Erweiterung 'network' fehlgeschlagen" in caplog.text
    assert "Traceback" not in caplog.text
    assert (await client.get("/api/v1/notifications", headers=headers)).json() == []
    listed = (await client.get("/api/v1/extensions", headers=headers)).json()
    row = next(row for row in listed if row["id"] == "network")
    assert row["removal_reported"] is False

    await boot()
    await boot()
    notes = (await client.get("/api/v1/notifications", headers=headers)).json()
    assert [note["payload"]["notification_type"] for note in notes] == ["deck.extension_removed"]


@pytest.mark.asyncio
async def test_removal_push_survives_a_later_insert_failure(db_session, test_settings, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from nodvard_deck.db.session import session_scope
    from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.services import notifications
    from nodvard_sdk.capabilities import NotificationChannel

    reset_extension_runtime()
    received = []

    async def send(message):
        received.append(message.title)

    get_extension_runtime().capabilities.provide("push", NotificationChannel, SimpleNamespace(channel_id="push", send=send))
    test_settings.extensions_dir = _image_with(tmp_path / "ext", "hello-world")
    prepare = notifications.prepare_delivery

    async def fail_second(session, **kwargs):
        delivery = await prepare(session, **kwargs)
        if kwargs["title"].startswith("Erweiterung Zweites "):
            raise RuntimeError("Meldung konnte nicht angelegt werden")
        return delivery

    monkeypatch.setattr(notifications, "prepare_delivery", fail_second)
    try:
        async with session_scope() as session:
            for ext_id, name in [("first-ext", "Erstes"), ("second-ext", "Zweites")]:
                session.add(ExtensionRecord(
                    id=ext_id, version="0.1.0", api_version="0.1", state="enabled", source="bundled",
                    manifest={"id": ext_id, "name": name},
                ))
            await session.commit()
            await extensions_service.discover_and_sync(session, test_settings)
            notices = await extensions_service.load_enabled_from_registry(app, session, test_settings)
        await extensions_service.dispatch_removal_notices(notices)
        assert received == ["Erweiterung Erstes beim Start nicht verfügbar"]
        assert len(await notifications.list_notifications(db_session)) == 1
    finally:
        reset_extension_runtime()


@pytest.mark.asyncio
async def test_reported_removal_keeps_its_api_state_and_data(client, db_session, test_settings, tmp_path):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    network = await db_session.get(ExtensionRecord, "network")
    network.state = "enabled"
    network.settings = {"hinweis_gelesen": True}
    await db_session.commit()

    reset_extension_runtime()
    test_settings.extensions_dir = _image_with(tmp_path / "ext", "hello-world")
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()

    listed = (await client.get("/api/v1/extensions", headers=headers)).json()
    row = next(row for row in listed if row["id"] == "network")
    assert (row["state"], row["unavailable"], row["removal_reported"]) == ("enabled", True, True)
    assert network.settings == {"hinweis_gelesen": True}
    one = (await client.get("/api/v1/extensions/network", headers=headers)).json()
    assert (one["state"], one["unavailable"], one["removal_reported"]) == ("enabled", True, True)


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
    test_settings.extensions_dir = EXTENSIONS_DIR if present else _image_with(test_settings.data_dir / "ext", "hello-world")
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()

    response = await client.get("/api/v1/extensions/network", headers=headers)
    assert response.status_code == 200
    network = response.json()
    assert (network["state"], network["last_error"], network["unavailable"]) == (
        "enabled",
        None,
        not present,
    )
    record = await db_session.get(ExtensionRecord, "network")
    assert record.last_error_at is None
    assert record.settings == saved
    pages = (await client.get("/api/v1/pages", headers=headers)).json()
    assert any(page["ext_id"] == "network" and page["component"] == "NetworkPage" for page in pages) is present
    notes = (await client.get("/api/v1/notifications", headers=headers)).json()
    assert len(notes) == (0 if present else 1)


@pytest.mark.asyncio
async def test_switched_off_leftover_is_not_listed_and_comes_back_with_the_module(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import reset_extension_runtime

    headers = await _owner_header(client)
    await _start_without(db_session, test_settings, "disabled")

    listed = await client.get("/api/v1/extensions", headers=headers)
    assert "hello-world" not in {e["id"] for e in listed.json()}
    assert (await client.get("/api/v1/notifications", headers=headers)).json() == []

    reset_extension_runtime()
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    listed = await client.get("/api/v1/extensions", headers=headers)
    assert "hello-world" in {e["id"] for e in listed.json()}


@pytest.mark.asyncio
async def test_missing_bundled_extension_is_reported_once_and_keeps_data(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    saved = {"hinweis_gelesen": True, "url": "http://pi.hole"}
    db_session.add(ExtensionRecord(
        id="network", version="0.1.0", api_version="0.1.0", state="enabled", source="bundled",
        manifest={"id": "network", "name": "Netzwerk"}, settings=saved,
    ))
    await db_session.commit()
    data_file = test_settings.ext_data_dir / "network" / "state.json"
    data_file.parent.mkdir(parents=True)
    data_file.write_text('{"kept": true}\n', encoding="utf-8")

    test_settings.extensions_dir = _image_with(test_settings.data_dir / "ext", "hello-world")

    async def boot_without_network():
        reset_extension_runtime()
        await extensions_service.discover_and_sync(db_session, test_settings)
        await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
        await db_session.commit()

    await boot_without_network()

    record = await db_session.get(ExtensionRecord, "network")
    assert (record.state, record.last_error, record.last_error_at) == ("enabled", None, None)
    assert record.settings == saved
    assert data_file.read_text(encoding="utf-8") == '{"kept": true}\n'

    one = (await client.get("/api/v1/extensions/network", headers=headers)).json()
    assert (one["state"], one["unavailable"], one["last_error"]) == ("enabled", True, None)

    notes = (await client.get("/api/v1/notifications", headers=headers)).json()
    assert len(notes) == 1
    assert notes[0]["severity"] == "info"
    assert notes[0]["body"] == (
        "Beim Start war die Erweiterung Netzwerk in der installierten Version nicht enthalten. "
        "Ihre Daten bleiben erhalten."
    )
    assert notes[0]["payload"]["notification_type"] == "deck.extension_removed"
    assert notes[0]["payload"]["path"] == "/settings/extensions"

    await boot_without_network()

    record = await db_session.get(ExtensionRecord, "network")
    assert (record.state, record.last_error, record.settings) == ("enabled", None, saved)
    assert len((await client.get("/api/v1/notifications", headers=headers)).json()) == 1
    listed_again = (await client.get("/api/v1/extensions", headers=headers)).json()
    assert next(e for e in listed_again if e["id"] == "network")["removal_reported"] is True


@pytest.mark.asyncio
async def test_missing_bundled_extension_in_error_state_is_reported_once(client, db_session, test_settings):
    from nodvard_deck.db import utcnow
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    saved = {"hinweis_gelesen": True}
    db_session.add(ExtensionRecord(
        id="network", version="0.1.0", api_version="0.1.0", state="error", source="bundled",
        manifest={"id": "network", "name": "Netzwerk"}, settings=saved,
        last_error="on_start() fehlgeschlagen: boom", last_error_at=utcnow(),
    ))
    await db_session.commit()

    test_settings.extensions_dir = _image_with(test_settings.data_dir / "ext", "hello-world")
    for _ in range(2):
        reset_extension_runtime()
        await extensions_service.discover_and_sync(db_session, test_settings)
        await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
        await db_session.commit()

    record = await db_session.get(ExtensionRecord, "network")
    assert (record.state, record.last_error, record.settings) == ("error", "on_start() fehlgeschlagen: boom", saved)
    notes = (await client.get("/api/v1/notifications", headers=headers)).json()
    assert len(notes) == 1
    assert "Netzwerk" in notes[0]["body"]


@pytest.mark.asyncio
async def test_present_bundled_extension_stays_untouched_while_missing_one_is_reported(
    client, db_session, test_settings
):
    from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    hello = await db_session.get(ExtensionRecord, "hello-world")
    hello.state = "enabled"
    hello.granted_permissions = list(hello.manifest["permissions"])
    hello.settings = {"message": "Bleibt aktiv"}
    db_session.add(ExtensionRecord(
        id="entfallenes-modul", version="0.1.0", api_version="0.1.0", state="enabled", source="bundled",
        manifest={"id": "entfallenes-modul", "name": "Altes Modul"}, settings={"wert": 1},
    ))
    await db_session.commit()

    reset_extension_runtime()
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    await db_session.commit()

    hello = await db_session.get(ExtensionRecord, "hello-world")
    assert (hello.state, hello.last_error, hello.settings) == ("enabled", None, {"message": "Bleibt aktiv"})
    assert "hello-world" in get_extension_runtime().loaded
    gone = await db_session.get(ExtensionRecord, "entfallenes-modul")
    assert (gone.state, gone.last_error, gone.settings) == ("enabled", None, {"wert": 1})

    rows = {row["id"]: row for row in (await client.get("/api/v1/extensions", headers=headers)).json()}
    assert (rows["hello-world"]["state"], rows["hello-world"]["unavailable"]) == ("enabled", False)
    assert rows["hello-world"]["removal_reported"] is False
    assert rows["entfallenes-modul"]["removal_reported"] is True

    notes = (await client.get("/api/v1/notifications", headers=headers)).json()
    assert len(notes) == 1
    assert notes[0]["body"] == (
        "Beim Start war die Erweiterung Altes Modul in der installierten Version nicht enthalten. "
        "Ihre Daten bleiben erhalten."
    )


@pytest.mark.asyncio
async def test_disabled_leftover_stays_off_when_the_module_returns(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord

    headers = await _owner_header(client)
    await _start_without(db_session, test_settings, "enabled")

    listed = await client.get("/api/v1/extensions", headers=headers)
    assert listed.status_code == 200
    row = next(e for e in listed.json() if e["id"] == "hello-world")
    assert (row["state"], row["removal_reported"]) == ("enabled", True)

    disabled = await client.post(f"/api/v1/extensions/{row['id']}/disable", headers=headers)
    assert disabled.status_code == 200
    assert (disabled.json()["state"], disabled.json()["unavailable"], disabled.json()["last_error"]) == (
        "disabled", False, None,
    )
    listed = await client.get("/api/v1/extensions", headers=headers)
    assert row["id"] not in {e["id"] for e in listed.json()}

    reset_extension_runtime()
    test_settings.extensions_dir = EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "hello-world")
    assert record.state == "disabled"
    back = (await client.get("/api/v1/extensions/hello-world", headers=headers)).json()
    assert (back["state"], back["unavailable"]) == ("disabled", False)
    assert (await client.get("/api/v1/pages", headers=headers)).json() == []


@pytest.mark.asyncio
async def test_update_from_013_reports_missing_examples_without_errors(client, db_session, test_settings):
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
    test_settings.extensions_dir = _image_with(test_settings.data_dir / "image-ohne-beispiele", "system")
    await extensions_service.discover_and_sync(db_session, test_settings)
    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)

    rows = {row["id"]: row for row in (await client.get("/api/v1/extensions", headers=headers)).json()}
    for ext_id, expected in settings.items():
        assert (rows[ext_id]["state"], rows[ext_id]["removal_reported"]) == ("enabled", True)
        record = await db_session.get(ExtensionRecord, ext_id)
        assert (record.state, record.last_error, record.settings) == ("enabled", None, expected)
    notes = (await client.get("/api/v1/notifications", headers=headers)).json()
    assert len(notes) == 2


@pytest.mark.asyncio
async def test_enabling_a_leftover_names_the_version_as_reason(client, db_session, test_settings):
    headers = await _owner_header(client)
    await _start_without(db_session, test_settings, "disabled")

    r = await enable_module(client, "/api/v1/extensions/hello-world/enable", headers=headers)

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
    r = await enable_module(client, "/api/v1/extensions/hello-world/enable", headers=headers)
    detail = r.json()["detail"]
    assert r.status_code == 404 and extensions_service.BROKEN_MANIFEST in detail
    assert "kaputt" not in detail and "Expected" not in detail
