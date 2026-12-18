"""Deck-Update mit neuen Modulrechten.

Mitgelieferte Module kommen mit dem Image: Neue Rechte aus genau diesem Image gelten mit dem Update als bestätigt,
der Start vermerkt sie im Protokoll. Ein selbst installiertes Modul wartet dagegen auf die Bestätigung des Eigentümers,
und Deck legt dazu eine Meldung an. Das gilt auch für ein Paket mit dem Namen oder der Kennung eines mitgelieferten
Moduls.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from nodvard_sdk import load_manifest
from nodvard_sdk.capabilities import NotificationChannel
from sqlalchemy import select

from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
from nodvard_deck.models import AuditEntry, ExtensionRecord, Notification, NotificationDelivery, Setting
from nodvard_deck.services import extensions as extensions_service

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"

_CODE = """
class Extension:
    async def setup(self, ctx):
        pass

    async def on_start(self, ctx):
        pass

    async def on_stop(self, ctx):
        pass
"""


@pytest.fixture(autouse=True)
def _clean_runtime():
    reset_extension_runtime()
    before = list(sys.path)
    modules = {name: module for name, module in sys.modules.items() if name.startswith("nodvard_deck_ext_")}
    yield
    reset_extension_runtime()
    sys.path[:] = before
    for name in [name for name in sys.modules if name.startswith("nodvard_deck_ext_")]:
        del sys.modules[name]
    sys.modules.update(modules)


def _write_ext(
    root: Path, ext_id: str, *, name: str, permissions: list[str], legacy_ids: tuple[str, ...] = (),
    code: str = _CODE,
) -> None:
    module = "nodvard_deck_ext_" + ext_id.replace("-", "_")
    ext_dir = root / ext_id
    (ext_dir / "src" / module).mkdir(parents=True, exist_ok=True)
    listed = ", ".join(f'"{p}"' for p in permissions)
    old = ", ".join(f'"{x}"' for x in legacy_ids)
    (ext_dir / "extension.toml").write_text(
        f'[extension]\nid = "{ext_id}"\nname = "{name}"\nversion = "0.2.0"\napi_version = "0.1"\n'
        f'entrypoint = "{module}:Extension"\npermissions = [{listed}]\nlegacy_ids = [{old}]\n',
        encoding="utf-8",
    )
    (ext_dir / "src" / module / "__init__.py").write_text(code, encoding="utf-8")


def _as_pip(monkeypatch, root: Path, *ext_ids: str) -> None:
    real = extensions_service.discover_all

    def discover(*args, **kwargs):
        return [dataclasses.replace(d, source="pip") if d.id in ext_ids else d for d in real(*args, **kwargs)]

    monkeypatch.setattr(extensions_service, "discover_all", discover)
    for ext_id in ext_ids:  # ein installiertes Paket liegt schon auf dem Suchpfad
        sys.path.insert(0, str(root / ext_id / "src"))


async def _boot(db_session, settings) -> tuple[FastAPI, list[str]]:
    reset_extension_runtime()
    for name in [name for name in sys.modules if name.startswith("nodvard_deck_ext_")]:
        del sys.modules[name]
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)
    await extensions_service.discover_and_sync(db_session, settings)
    notices = await extensions_service.load_enabled_from_registry(app, db_session, settings)
    await db_session.commit()
    return app, notices


async def _audit(db_session, action: str) -> list[AuditEntry]:
    return list((await db_session.execute(select(AuditEntry).where(AuditEntry.action == action))).scalars())


async def _notices(db_session) -> list[Notification]:
    rows = (await db_session.execute(select(Notification))).scalars()
    return [row for row in rows if row.payload.get("notification_type") == "deck.extension_permissions"]


async def _check_delivery(db_session, notice, key):
    received = []

    async def send(message):
        received.append(message.title)

    channel = SimpleNamespace(channel_id="push", send=send)
    get_extension_runtime().capabilities.provide("push", NotificationChannel, channel)
    await extensions_service.dispatch_removal_notices([key])
    assert received == [notice.title]
    [delivery] = (await db_session.scalars(select(NotificationDelivery).where(
        NotificationDelivery.notification_id == notice.id,
    ))).all()
    assert (delivery.channel_id, delivery.status) == ("push", "sent")
    assert await db_session.scalar(select(Setting.key).where(Setting.key == key)) is None


async def test_removal_does_not_wait_for_paused_notification_sender(db_session, test_settings):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    for ext_id in ("hello-world", "entfallen"):
        db_session.add(ExtensionRecord(
            id=ext_id, version="0.1.0", api_version="0.1", state="enabled", source="bundled",
            manifest={"id": ext_id}, granted_permissions=["*"],
        ))
    await db_session.commit()
    _, notices = await _boot(db_session, test_settings)
    assert "hello-world" in get_extension_runtime().awaiting_permissions
    [removed] = [row for row in await db_session.scalars(select(Notification))
                 if row.payload.get("notification_type") == "deck.extension_removed"]
    key = extensions_service.REMOVAL_DELIVERY_KEY_PREFIX + removed.id
    assert key in notices
    await _check_delivery(db_session, removed, key)


async def test_removal_waits_for_previously_registered_channel(db_session, test_settings, tmp_path):
    root = tmp_path / "extensions"
    test_settings.extensions_dir = root
    _write_ext(root, "push", name="Push", permissions=["notify.send"], code="""
class Extension:
    channel_id = "push"
    label = "Push"

    async def setup(self, ctx):
        ctx.capabilities.provide(self)

    async def send(self, notification):
        pass

    async def test(self):
        pass

    async def on_start(self, ctx):
        pass

    async def on_stop(self, ctx):
        pass
""")
    _write_ext(root, "weiteres-modul", name="Weiteres Modul", permissions=[])
    app, _ = await _boot(db_session, test_settings)
    await extensions_service.enable_extension(app, db_session, test_settings, "push", confirmed_permissions=["notify.send"])
    assert get_extension_runtime().capabilities.provided_by(NotificationChannel, "push") is not None
    (root / "push" / "extension.toml").write_text("[", encoding="utf-8")
    db_session.add(ExtensionRecord(
        id="entfallen", version="0.1.0", api_version="0.1", state="enabled", source="bundled",
    ))
    await db_session.commit()
    _, notices = await _boot(db_session, test_settings)
    [key] = notices
    await extensions_service.dispatch_removal_notices(notices)
    assert await db_session.scalar(select(Setting.key).where(Setting.key == key)) == key
    [notice] = (await db_session.scalars(select(Notification))).all()
    await _check_delivery(db_session, notice, key)


@pytest.mark.parametrize("resolution", ["confirm", "disable", "rollback"])
async def test_resolution_cancels_only_its_pending_push(db_session, test_settings, tmp_path, monkeypatch, resolution):
    root = tmp_path / "extensions"
    test_settings.extensions_dir = root
    _write_ext(root, "eigenes-modul", name="Eigenes Modul", permissions=["hosts.read"])
    _as_pip(monkeypatch, root, "eigenes-modul")
    _write_ext(root, "weiteres-modul", name="Weiteres Modul", permissions=[])
    provider = load_manifest(REPO_EXTENSIONS_DIR / "ntfy" / "extension.toml")
    (root / "ntfy").mkdir()
    (root / "ntfy" / "extension.toml").write_text("[", encoding="utf-8")
    db_session.add(ExtensionRecord(
        id="ntfy", version=provider.version, api_version=provider.api_version, state="enabled", source="bundled",
        manifest=provider.model_dump(mode="json"), granted_permissions=provider.permissions,
    ))
    for ext_id, source in (("eigenes-modul", "pip"), ("entfallen", "bundled")):
        db_session.add(ExtensionRecord(
            id=ext_id, version="0.1.0", api_version="0.1", state="enabled", source=source, manifest={"id": ext_id},
        ))
    await db_session.commit()

    app, notices = await _boot(db_session, test_settings)
    [notice] = await _notices(db_session)
    key = extensions_service.REMOVAL_DELIVERY_KEY_PREFIX + notice.id
    assert len(notices) == 2 and key in notices
    await extensions_service.dispatch_removal_notices(notices)
    assert await db_session.scalar(select(Setting.key).where(Setting.key == key)) == key
    if resolution == "confirm":
        await extensions_service.enable_extension(
            app, db_session, test_settings, "eigenes-modul", confirmed_permissions=["hosts.read"],
        )
    elif resolution == "disable":
        await extensions_service.disable_extension(app, db_session, "eigenes-modul")
        assert await db_session.scalar(select(Setting.key).where(Setting.key == key)) is None
    else:
        _write_ext(root, "eigenes-modul", name="Eigenes Modul", permissions=[])
    _, remaining = await _boot(db_session, test_settings)
    assert ("eigenes-modul" in get_extension_runtime().loaded) == (resolution != "disable")
    assert remaining == [other for other in notices if other != key]


async def test_pending_push_survives_temporarily_missing_module(db_session, test_settings, tmp_path, monkeypatch):
    root = tmp_path / "extensions"
    test_settings.extensions_dir = root
    _write_ext(root, "eigenes-modul", name="Eigenes Modul", permissions=["hosts.read"])
    _as_pip(monkeypatch, root, "eigenes-modul")
    for ext_id in ("eigenes-modul", "push"):
        db_session.add(ExtensionRecord(
            id=ext_id, version="1", api_version="0.1", state="enabled", source="pip", granted_permissions=[],
        ))
    db_session.add(Setting(
        key=extensions_service.CHANNEL_PROVIDER_KEY_PREFIX + "push", scope="global", user_id="", value={"value": True},
    ))
    await db_session.commit()

    _, [key] = await _boot(db_session, test_settings)
    [notice] = await _notices(db_session)
    assert key == extensions_service.REMOVAL_DELIVERY_KEY_PREFIX + notice.id
    await extensions_service.dispatch_removal_notices([key])

    module = root / "eigenes-modul"
    absent = module.rename(tmp_path / module.name)
    _, notices = await _boot(db_session, test_settings)
    assert notices == [key]
    assert module.name not in get_extension_runtime().discovered
    received = []

    async def send(message):
        received.append(message.title)

    get_extension_runtime().capabilities.provide("push", NotificationChannel, SimpleNamespace(channel_id="push", send=send))
    await extensions_service.dispatch_removal_notices(notices)
    assert received == []

    absent.rename(module)
    _, notices = await _boot(db_session, test_settings)
    assert notices == [key]
    assert [row.id for row in await _notices(db_session)] == [notice.id]
    await _check_delivery(db_session, notice, key)


async def test_dispatch_drops_outdated_permission_list(db_session, test_settings, tmp_path, monkeypatch):
    root = tmp_path / "extensions"
    test_settings.extensions_dir = root
    _write_ext(root, "eigenes-modul", name="Eigenes Modul", permissions=["hosts.read", "notify.send"])
    _as_pip(monkeypatch, root, "eigenes-modul")
    record = ExtensionRecord(
        id="eigenes-modul", version="1", api_version="0.1", state="enabled", source="pip", granted_permissions=[],
    )
    db_session.add(record)
    await db_session.commit()
    _, [key] = await _boot(db_session, test_settings)
    record.granted_permissions = ["hosts.read"]
    await db_session.commit()
    received = []

    async def send(message):
        received.append(message.title)

    get_extension_runtime().capabilities.provide("push", NotificationChannel, SimpleNamespace(channel_id="push", send=send))
    await extensions_service.dispatch_removal_notices([key])
    assert received == []
    assert await db_session.scalar(select(Setting.key).where(Setting.key == key)) is None


async def test_registry_table_owner_survives_two_starts(db_session, test_settings, tmp_path):
    from sqlalchemy import text

    root = tmp_path / "extensions"
    test_settings.extensions_dir = root
    _write_ext(root, "sample-archive", name="Archiv", permissions=[])
    app, _ = await _boot(db_session, test_settings)
    await extensions_service.enable_extension(app, db_session, test_settings, "sample-archive")
    await db_session.execute(text("CREATE TABLE ext_sample_archive_items (id INTEGER PRIMARY KEY)"))
    await db_session.commit()
    _write_ext(root, "sample", name="Sammlung", permissions=[])

    for _ in range(2):
        await _boot(db_session, test_settings)
        runtime = get_extension_runtime()
        assert "sample" in runtime.discovered
        async with runtime.loaded["sample-archive"].ctx.db.session() as db:
            assert await db.scalar(text("SELECT count(*) FROM ext_sample_archive_items")) == 0


@pytest.mark.parametrize("ext_id", ["shield", "scripts", "documents"])
async def test_update_keeps_bundled_module_with_new_event_permissions(ext_id, db_session, test_settings, tmp_path):
    """Stand 0.15.3: Modul eingeschaltet, die neuen Ereignisrechte fehlen in der Freigabe."""
    settings = test_settings.model_copy(
        update={"extensions_dir": REPO_EXTENSIONS_DIR, "ext_data_dir": tmp_path / "ext-data"},
    )
    manifest = load_manifest(REPO_EXTENSIONS_DIR / ext_id / "extension.toml")
    new = [p for p in manifest.permissions if p.startswith("events.")]
    assert new, "das Modul fordert Ereignisrechte an"
    db_session.add(ExtensionRecord(
        id=ext_id, version="0.15.3", api_version=manifest.api_version, state="enabled", source="bundled",
        settings={}, manifest={"id": ext_id, "name": manifest.name},
        granted_permissions=[p for p in manifest.permissions if p not in new],
    ))
    await db_session.commit()

    app, _ = await _boot(db_session, settings)

    record = await extensions_service.get_record(db_session, ext_id)
    assert ext_id in get_extension_runtime().loaded, record.last_error
    assert (record.state, record.last_error) == ("enabled", None)
    assert record.granted_permissions == manifest.permissions
    assert extensions_service.pending_permissions(record) == []
    [entry] = await _audit(db_session, "extension.permissions_updated")
    assert (entry.actor_type, entry.target_id, entry.outcome) == ("system", ext_id, "success")
    assert entry.detail["permissions"] == new
    assert await _notices(db_session) == []
    await extensions_service._unload_extension(app, db_session, ext_id)


async def test_update_pauses_self_installed_module_with_a_notice(db_session, test_settings, tmp_path, monkeypatch):
    settings = test_settings.model_copy(
        update={"extensions_dir": tmp_path / "extensions", "ext_data_dir": tmp_path / "ext-data"},
    )
    _write_ext(settings.extensions_dir, "eigenes-modul", name="Eigenes Modul", permissions=["schedule.register", "notify.send"])
    _as_pip(monkeypatch, settings.extensions_dir, "eigenes-modul")
    db_session.add(ExtensionRecord(
        id="eigenes-modul", version="0.1.0", api_version="0.1", state="enabled", source="pip", settings={},
        manifest={"id": "eigenes-modul", "name": "Eigenes Modul"}, granted_permissions=["schedule.register"],
    ))
    await db_session.commit()

    app, notices = await _boot(db_session, settings)

    record = await extensions_service.get_record(db_session, "eigenes-modul")
    assert "eigenes-modul" not in get_extension_runtime().loaded
    assert record.state == "enabled"
    assert record.granted_permissions == ["schedule.register"]
    assert "Einstellungen → Erweiterungen" in record.last_error
    assert await _audit(db_session, "extension.permissions_updated") == []
    [notice] = await _notices(db_session)
    assert notice.severity == "warning"
    assert notice.payload["path"] == "/settings/extensions"
    assert "Eigenes Modul" in notice.title
    assert "notify.send" in notice.body and "Einstellungen → Erweiterungen" in notice.body
    assert notices == [extensions_service.REMOVAL_DELIVERY_KEY_PREFIX + notice.id]
    await _check_delivery(db_session, notice, notices[0])

    # Ein weiterer Start mit denselben offenen Rechten meldet nicht noch einmal.
    await _boot(db_session, settings)
    assert len(await _notices(db_session)) == 1

    await extensions_service.enable_extension(
        app, db_session, settings, "eigenes-modul", confirmed_permissions=["notify.send"],
    )
    record = await extensions_service.get_record(db_session, "eigenes-modul")
    assert "eigenes-modul" in get_extension_runtime().loaded, record.last_error
    assert record.granted_permissions == ["schedule.register", "notify.send"]
    marker = await db_session.get(
        Setting, (extensions_service.PERMISSION_NOTICE_KEY_PREFIX + "eigenes-modul", "global", ""),
    )
    assert marker is None
    await extensions_service.disable_extension(app, db_session, "eigenes-modul")


async def test_self_installed_module_named_like_a_bundled_one_needs_confirmation(
    db_session, test_settings, tmp_path, monkeypatch,
):
    settings = test_settings.model_copy(
        update={"extensions_dir": tmp_path / "extensions", "ext_data_dir": tmp_path / "ext-data"},
    )
    shield = load_manifest(REPO_EXTENSIONS_DIR / "shield" / "extension.toml")
    _write_ext(settings.extensions_dir, "shield-plus", name=shield.name, permissions=["schedule.register", "hosts.read"])
    _as_pip(monkeypatch, settings.extensions_dir, "shield-plus")
    db_session.add(ExtensionRecord(
        id="shield-plus", version="0.1.0", api_version="0.1", state="enabled", source="pip", settings={},
        manifest={"id": "shield-plus", "name": shield.name}, granted_permissions=["schedule.register"],
    ))
    await db_session.commit()

    await _boot(db_session, settings)

    record = await extensions_service.get_record(db_session, "shield-plus")
    assert "shield-plus" not in get_extension_runtime().loaded
    assert record.granted_permissions == ["schedule.register"]
    assert await _audit(db_session, "extension.permissions_updated") == []
    assert len(await _notices(db_session)) == 1


async def test_self_installed_module_with_the_id_of_a_bundled_one_needs_confirmation(
    db_session, test_settings, tmp_path,
):
    """Ein selbst installiertes Modul, dessen Kennung das neue Image als mitgeliefertes Modul enthält: Die Zeile
    gehörte vor dem Update dem Paket, deshalb bestätigt das Update die Rechte nicht, auch nicht beim nächsten Start."""
    settings = test_settings.model_copy(
        update={"extensions_dir": tmp_path / "extensions", "ext_data_dir": tmp_path / "ext-data"},
    )
    _write_ext(settings.extensions_dir, "gleiche-id", name="Gleiche ID", permissions=["schedule.register", "hosts.read"])
    db_session.add(ExtensionRecord(
        id="gleiche-id", version="0.1.0", api_version="0.1", state="enabled", source="pip", settings={},
        manifest={"id": "gleiche-id", "name": "Gleiche ID"}, granted_permissions=["schedule.register"],
    ))
    await db_session.commit()

    for _ in range(2):
        app, _ = await _boot(db_session, settings)
        record = await extensions_service.get_record(db_session, "gleiche-id")
        assert record.source == "bundled"
        assert "gleiche-id" not in get_extension_runtime().loaded
        assert record.granted_permissions == ["schedule.register"]
        assert await _audit(db_session, "extension.permissions_updated") == []
        assert len(await _notices(db_session)) == 1

    await extensions_service.enable_extension(
        app, db_session, settings, "gleiche-id", confirmed_permissions=["hosts.read"],
    )
    assert "gleiche-id" in get_extension_runtime().loaded
    await extensions_service.disable_extension(app, db_session, "gleiche-id")


async def test_bundled_module_taking_over_a_self_installed_one_needs_confirmation(db_session, test_settings, tmp_path):
    """Ein mitgeliefertes Modul übernimmt mit Erlaubnis die Zeile eines selbst installierten Pakets (`legacy_ids`).
    Die Rechte der Zeile hat das Paket bekommen, nicht das mitgelieferte Modul: Das Update bestätigt nichts."""
    settings = test_settings.model_copy(
        update={"extensions_dir": tmp_path / "extensions", "ext_data_dir": tmp_path / "ext-data"},
    )
    permissions = ["schedule.register", "hosts.read"]
    _write_ext(
        settings.extensions_dir, "neues-modul", name="Neues Modul", permissions=permissions, legacy_ids=("fremd-alt",),
    )
    db_session.add(ExtensionRecord(
        id="fremd-alt", version="0.1.0", api_version="0.1", state="enabled", source="pip", settings={},
        manifest={"id": "fremd-alt", "name": "Fremdes Modul"}, granted_permissions=["schedule.register"],
    ))
    db_session.add(Setting(
        key=extensions_service.TAKEOVER_KEY_PREFIX + "neues-modul:fremd-alt", scope="global", user_id="",
        value={"value": {"source": "bundled", "permissions": permissions}},
    ))
    await db_session.commit()

    for _ in range(2):
        await _boot(db_session, settings)
        record = await extensions_service.get_record(db_session, "neues-modul")
        assert record.id == "fremd-alt" and record.source == "bundled"
        assert get_extension_runtime().loaded == {}
        assert record.granted_permissions == ["schedule.register"]
        assert extensions_service.pending_permissions(record) == ["hosts.read"]
        assert await _audit(db_session, "extension.permissions_updated") == []
        assert len(await _notices(db_session)) == 1
