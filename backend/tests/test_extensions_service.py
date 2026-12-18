"""services.extensions: Registry-Sync, Laden/Entladen, Fehler-Isolation.

Nutzt bewusst die ECHTE `extensions/hello-world`-Referenz-Extension (Repo-Pfad, nicht
`test_settings.extensions_dir`, das per Default isoliert/leer ist, siehe conftest.py)
-- sie IST der Integrationstest der Schnittstelle, ihn nur synthetisch nachzubauen
haette den eigentlichen Code nie ausgefuehrt.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import shutil
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_sdk import ConnectionReceiver
from nodvard_sdk.errors import PermissionDenied
from sqlalchemy import select, text

from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
from nodvard_deck.models import AuditEntry, ExtensionRecord, Job, Notification
from nodvard_deck.services import extensions as extensions_service
from nodvard_deck.services import settings as settings_service

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"


@pytest.fixture(autouse=True)
def _reset_runtime_and_sys_path():
    reset_extension_runtime()
    before = list(sys.path)
    yield
    reset_extension_runtime()
    sys.path[:] = before
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_", "lattice_ext_")):
            del sys.modules[name]


def _real_settings(test_settings):
    return test_settings.model_copy(update={"extensions_dir": REPO_EXTENSIONS_DIR})


def _as_pip(monkeypatch, *ext_ids: str) -> None:
    """Wie ein selbst installiertes Paket: Nur dann wartet der Start auf die Bestätigung neuer Rechte."""
    real = extensions_service.discover_all

    def discover(*args, **kwargs):
        found = [dataclasses.replace(d, source="pip") if d.id in ext_ids else d for d in real(*args, **kwargs)]
        for d in found:
            # Ein installiertes Paket liegt schon auf dem Suchpfad.
            if d.id in ext_ids and str(d.source_path / "src") not in sys.path:
                sys.path.insert(0, str(d.source_path / "src"))
        return found

    monkeypatch.setattr(extensions_service, "discover_all", discover)


@pytest.mark.parametrize("granted", [[], ["hosts.read"], ["secrets.read:hello-token"]])
async def test_boot_requires_confirmation_for_new_permissions(db_session, test_settings, monkeypatch, capsys, granted):
    settings = _real_settings(test_settings)
    _as_pip(monkeypatch, "hello-world")
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)
    await extensions_service.discover_and_sync(db_session, settings)
    record = await extensions_service.get_record(db_session, "hello-world")
    record.state = "enabled"
    record.granted_permissions = granted
    await db_session.commit()
    imports = []
    original = extensions_service.importlib.import_module

    def imported(name, package=None):
        imports.append(name)
        return original(name, package)

    monkeypatch.setattr(extensions_service.importlib, "import_module", imported)
    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    assert record.state == "enabled"
    assert record.granted_permissions == granted
    assert "erneut einschalten" in record.last_error
    assert "hello-world" not in get_extension_runtime().loaded
    assert "nodvard_deck_ext_hello_world" not in imports
    assert capsys.readouterr().out == "Erweiterungen geladen: (keine) | Berechtigungen offen: hello-world\n"

    await extensions_service.enable_extension(app, db_session, settings, "hello-world")
    assert record.state == "enabled", record.last_error
    assert record.granted_permissions == record.manifest["permissions"]
    await extensions_service.disable_extension(app, db_session, "hello-world")


async def test_boot_keeps_confirmed_scoped_permissions(db_session, test_settings):
    settings = _real_settings(test_settings)
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)
    await extensions_service.discover_and_sync(db_session, settings)
    record = await extensions_service.get_record(db_session, "hello-world")
    granted = ["hosts.read", "schedule.register", "audit.write", "secrets.read", "notify.send", "events.publish:hello.tick"]
    record.state = "enabled"
    record.granted_permissions = granted
    await db_session.commit()

    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    assert record.state == "enabled", record.last_error
    assert record.granted_permissions == granted
    loaded = get_extension_runtime().loaded["hello-world"]
    assert loaded.granted_permissions == record.manifest["permissions"]
    with pytest.raises(PermissionDenied):
        await loaded.ctx.secrets.exists("other-token")
    await extensions_service.disable_extension(app, db_session, "hello-world")


async def test_boot_requires_confirmation_after_invalid_http_scope(tmp_path, db_session, test_settings):
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    extension = _write_simple_extension(tmp_path)
    with (extension / "extension.toml").open("a", encoding="utf-8") as manifest:
        manifest.write('\npermissions = ["net.outbound"]\n')
    await extensions_service.discover_and_sync(db_session, settings)
    record = await extensions_service.get_record(db_session, "gone-ext")
    record.state = "enabled"
    record.granted_permissions = ["net.outbound:"]
    await db_session.commit()

    await extensions_service.load_enabled_from_registry(FastAPI(), db_session, settings)

    assert "gone-ext" not in get_extension_runtime().loaded
    assert extensions_service.pending_permissions(record) == ["net.outbound"]


async def test_old_manifest_with_unusable_scopes_keeps_loading(tmp_path, db_session, test_settings, caplog):
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    extension = _write_simple_extension(tmp_path)
    old = ["net.outbound:panel.example", "hosts.read:", "schedule.register"]
    with (extension / "extension.toml").open("a", encoding="utf-8") as manifest:
        manifest.write("\npermissions = " + json.dumps(old) + "\n")
    await extensions_service.discover_and_sync(db_session, settings)
    record = await extensions_service.get_record(db_session, "gone-ext")
    record.state = "enabled"
    # So hat eine ältere Version die Freigabe gespeichert: das ganze Manifest.
    record.granted_permissions = list(old)
    await db_session.commit()
    app = FastAPI()

    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    assert record.state == "enabled", record.last_error
    loaded = get_extension_runtime().loaded["gone-ext"]
    assert loaded.granted_permissions == ["schedule.register"]
    assert extensions_service.pending_permissions(record) == []
    with pytest.raises(PermissionDenied):
        await loaded.ctx.http.get("https://192.0.2.10/")
    notices = (await db_session.scalars(select(Notification))).all()
    assert [n.title for n in notices] == ["Modul Gone: Rechte ohne Wirkung"]
    assert "hosts.read:, net.outbound:panel.example" in notices[0].body
    assert "läuft ohne sie" in caplog.text
    await extensions_service.discover_and_sync(db_session, settings)
    await db_session.commit()
    assert len((await db_session.scalars(select(Notification))).all()) == 1
    await extensions_service.disable_extension(app, db_session, "gone-ext")


async def test_ignored_permissions_are_computed_and_shown_bounded(tmp_path, db_session, test_settings, caplog):
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    extension = _write_simple_extension(tmp_path)
    hosts = [f"net.outbound:host{n}.example" for n in range(7)]
    injected = "net.outbound:" + "a" * 500 + "\n\x1b[31mZEILE\u202e"
    with (extension / "extension.toml").open("a", encoding="utf-8") as manifest:
        manifest.write("\npermissions = " + json.dumps([injected, *hosts]) + "\n")
        manifest.write("ignored_permissions = " + json.dumps(["UNTERGESCHOBEN " * 200]) + "\n")

    await extensions_service.discover_and_sync(db_session, settings)
    await db_session.commit()

    (notice,) = (await db_session.scalars(select(Notification))).all()
    (warning,) = [r.getMessage() for r in caplog.records if "nichts freigeben" in r.getMessage()]
    for shown in (notice.body, warning):
        assert "UNTERGESCHOBEN" not in shown and "ZEILE" not in shown
        assert not any(ch in shown for ch in "\x1b\u202e\n")
    assert "net.outbound:" + "a" * 66 + "…, " in notice.body and "a" * 67 not in notice.body
    assert "host3.example, 3 weitere." in notice.body and "host4" not in notice.body
    assert len(notice.body) < 900
    record = await extensions_service.get_record(db_session, "gone-ext")
    assert "ignored_permissions" not in record.manifest


@pytest.mark.loopback_guard
@pytest.mark.parametrize(("granted", "requested", "covered"), [
    ("10.0.0.0/8", "10.1.0.0/16", True),
    ("10.1.0.1/16", "10.1.0.0/16", True),
    ("2001:0db8::/32", "2001:db8:1::/48", True),
    ("10.1.0.0/16", "10.0.0.0/8", False),
    ("::/0", "fe80::/10", False),
    ("0.0.0.0/0", "127.0.0.1/32", False),
])
def test_http_grants_compare_networks(granted, requested, covered):
    permission = f"net.outbound:{requested}"
    missing = extensions_service._uncovered([permission], [f"net.outbound:{granted}"])
    assert missing == ([] if covered else [permission])


@pytest.mark.parametrize("confirmed", [False, True])
async def test_boot_requires_confirmation_for_new_local_http_scope(
    tmp_path, db_session, test_settings, monkeypatch, confirmed,
):
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    _as_pip(monkeypatch, "gone-ext")
    extension = _write_simple_extension(tmp_path)
    manifest = extension / "extension.toml"
    local = "net.outbound:169.254.12.0/24"
    original = manifest.read_text(encoding="utf-8")
    granted = ["net.outbound", "net.outbound:169.254.0.0/16" if confirmed else "net.outbound:0.0.0.0/0"]
    manifest.write_text(original + f"\npermissions = {json.dumps(granted)}\n", encoding="utf-8")
    app = FastAPI()
    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "gone-ext")
    await db_session.commit()
    reset_extension_runtime()

    manifest.write_text(original + f'\npermissions = ["net.outbound", "{local}"]\n', encoding="utf-8")
    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    record = await extensions_service.get_record(db_session, "gone-ext")
    assert extensions_service.pending_permissions(record) == ([] if confirmed else [local])
    assert ("gone-ext" in get_extension_runtime().loaded) is confirmed
    assert record.granted_permissions == granted
    if not confirmed:
        await extensions_service.enable_extension(app, db_session, settings, "gone-ext")
        assert record.granted_permissions == ["net.outbound", local]
    assert extensions_service.pending_permissions(record) == []
    await extensions_service.disable_extension(app, db_session, "gone-ext")


PUSH_GRANTS = ["notify.send", "secrets.read:push-kanal:*"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("grants", "state", "last_error", "marker", "delivered", "expected"), [
    (PUSH_GRANTS, "error", "Import fehlgeschlagen", None, (), {"push-example"}),
    (PUSH_GRANTS, "enabled", "Import fehlgeschlagen", None, (), {"push-example"}),
    (PUSH_GRANTS, "disabled", "Import fehlgeschlagen", None, (), set()),
    (PUSH_GRANTS, "enabled", None, None, (), set()),
    (PUSH_GRANTS, "error", "Import fehlgeschlagen", False, (), set()),
    (["notify.send"], "error", "Import fehlgeschlagen", None, (), set()),
    ([], "error", "Import fehlgeschlagen", None, ("push-example",), {"push-example"}),
    ([], "error", "Import fehlgeschlagen", True, (), {"push-example"}),
])
async def test_removal_waits_for_channel_providers_before_first_registration(
    db_session, grants, state, last_error, marker, delivered, expected,
):
    db_session.add(ExtensionRecord(
        id="push-example", version="0.1.0", api_version="0.1.0", state=state,
        manifest={"id": "push-example", "permissions": grants}, granted_permissions=grants, last_error=last_error,
    ))
    if marker is not None:
        key = extensions_service.CHANNEL_PROVIDER_KEY_PREFIX + "push-example"
        await settings_service.set_global(db_session, key, marker)
    await db_session.commit()

    assert await extensions_service._failed_channel_providers(db_session, completed_providers=delivered) == expected


@pytest.mark.asyncio
async def test_discover_and_sync_creates_disabled_record_for_hello_world(db_session, test_settings):
    settings = _real_settings(test_settings)
    await extensions_service.discover_and_sync(db_session, settings)

    record = await db_session.get(ExtensionRecord, "hello-world")
    assert record is not None
    assert record.state == "disabled"
    assert record.source == "bundled"


def _fake_login(app: FastAPI) -> None:
    """Die Erweiterungsrouten verlangen eine Anmeldung. Diese Tests pruefen nur Einhaengen
    und Entfernen der Routen in einer eigenen App ohne Datenbank, also gilt jeder als angemeldet."""
    from nodvard_deck.api.deps import get_current_user

    app.dependency_overrides[get_current_user] = lambda: object()


@pytest.mark.parametrize(("permissions", "expected_state"), [
    ([], "enabled"),
    (["events.subscribe:action.*"], "enabled"),
    (["events.subscribe:host.*"], "error"),
])
async def test_boot_loads_extension_with_event_subscription(db_session, test_settings, permissions, expected_state):
    from nodvard_deck.core.events import get_event_bus
    from nodvard_sdk import Event

    ext_dir = test_settings.extensions_dir / "event-listener"
    package = ext_dir / "src" / "nodvard_deck_ext_event_listener"
    package.mkdir(parents=True)
    (ext_dir / "extension.toml").write_text(
        f"""
        [extension]
        id = "event-listener"
        name = "Event Listener"
        version = "0.1.0"
        api_version = "0.1"
        entrypoint = "nodvard_deck_ext_event_listener:Extension"
        {f"permissions = {permissions!r}" if permissions else ""}
        """,
        encoding="utf-8",
    )
    (package / "__init__.py").write_text(
        "from nodvard_sdk import NodvardExtension\n"
        "class Extension(NodvardExtension):\n"
        "    async def setup(self, ctx):\n"
        "        self.received = []\n"
        "        ctx.events.subscribe('action.*', self.receive)\n"
        "    async def receive(self, event):\n"
        "        self.received.append(event)\n",
        encoding="utf-8",
    )
    app = FastAPI()
    await extensions_service.discover_and_sync(db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "event-listener")
    record.state = "enabled"
    # Beim Start lädt nur ein Modul, dessen Rechte schon bestätigt sind.
    record.granted_permissions = permissions
    await db_session.commit()

    await extensions_service.load_enabled_from_registry(app, db_session, test_settings)

    assert record.state == expected_state, record.last_error
    assert record.granted_permissions == permissions
    runtime = get_extension_runtime()
    if expected_state == "error":
        assert "event-listener" not in runtime.loaded
        assert not get_event_bus().matching_handlers("action.executed")
        return
    loaded = runtime.loaded["event-listener"]
    event = Event(name="action.executed", payload={"action_id": "a1"})
    await get_event_bus().publish(event)
    assert loaded.instance.received == [event]
    await extensions_service.disable_extension(app, db_session, "event-listener")


@pytest.mark.asyncio
async def test_enable_hello_world_registers_page_widget_and_mounts_router(db_session, test_settings):
    settings = _real_settings(test_settings)
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "hello-world")

    record = await db_session.get(ExtensionRecord, "hello-world")
    assert record.state == "enabled", record.last_error
    assert record.granted_permissions == [
        "hosts.read", "schedule.register", "audit.write", "secrets.read:hello-*", "notify.send",
        "events.publish:hello.tick",
    ]

    runtime = get_extension_runtime()
    assert "hello-world" in runtime.loaded
    assert [p.id for _, p in runtime.ui.all_pages()] == ["hello"]
    assert [w.id for _, w in runtime.ui.all_widgets()] == ["hello"]

    # NICHT ueber `route.path` introspizieren: FastAPI 0.141 haelt inkludierte Router
    # als lazy `_IncludedRouter`-Platzhalter ohne eigenes `.path`-Attribut (dieselbe
    # Eigenheit, die schon beim ersten Boot-Test auffiel) -- der einzige verlaessliche
    # Nachweis, dass die Route wirklich dispatcht, ist eine echte Anfrage.
    _fake_login(app)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.get("/api/v1/ext/hello-world/widgets/hello")
    assert r.status_code == 200
    assert r.json()["data"][0]["title"] == "Hallo Welt"

    jobs = (await db_session.execute(select(Job).where(Job.ext_id == "hello-world"))).scalars().all()
    assert len(jobs) == 1
    assert jobs[0].name == "Hello-Ping"

    audit_rows = (
        await db_session.execute(select(AuditEntry).where(AuditEntry.action == "hello.started"))
    ).scalars().all()
    assert len(audit_rows) == 1

    await extensions_service.disable_extension(app, db_session, "hello-world")


@pytest.mark.asyncio
async def test_enable_and_disable_publish_events_for_live_catalog_refresh(db_session, test_settings):
    """Das Dashboard invalidiert seinen Seiten-/Widget-Katalog live ueber den
    "events"-WS-Kanal (core/events.py) statt zu pollen -- ohne dieses Event wuesste ein
    offener Tab erst nach einem manuellen Reload von einer Aktivierung/Deaktivierung."""
    from nodvard_deck.core.events import get_event_bus
    from nodvard_sdk.types import Event

    received: list[Event] = []

    async def _handler(event: Event) -> None:
        received.append(event)

    get_event_bus().subscribe("extension.*", _handler)
    try:
        settings = _real_settings(test_settings)
        app = FastAPI()
        app.state.ext_mount_index = len(app.router.routes)

        await extensions_service.discover_and_sync(db_session, settings)
        await extensions_service.enable_extension(app, db_session, settings, "hello-world")
        await extensions_service.disable_extension(app, db_session, "hello-world")

        assert [(e.name, e.payload) for e in received] == [
            ("extension.enabled", {"ext_id": "hello-world"}),
            ("extension.disabled", {"ext_id": "hello-world"}),
        ]
    finally:
        get_event_bus().unsubscribe("extension.*", _handler)


@pytest.mark.asyncio
async def test_disable_hello_world_unmounts_routes_and_clears_ui(db_session, test_settings):
    settings = _real_settings(test_settings)
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "hello-world")
    before_disable = len(app.router.routes)

    _fake_login(app)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        still_up = await ac.get("/api/v1/ext/hello-world/widgets/hello")
    assert still_up.status_code == 200

    await extensions_service.disable_extension(app, db_session, "hello-world")

    record = await db_session.get(ExtensionRecord, "hello-world")
    assert record.state == "disabled"
    assert len(app.router.routes) < before_disable
    assert get_extension_runtime().ui.all_pages() == []
    assert "hello-world" not in get_extension_runtime().loaded

    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        gone = await ac.get("/api/v1/ext/hello-world/widgets/hello")
    assert gone.status_code == 404, "die Route muss nach disable() tatsaechlich weg sein, nicht nur gezaehlt"


@pytest.mark.asyncio
async def test_enable_unknown_extension_raises(db_session, test_settings):
    with pytest.raises(extensions_service.ExtensionLoadError):
        await extensions_service.enable_extension(FastAPI(), db_session, test_settings, "does-not-exist")


@pytest.mark.asyncio
async def test_broken_extension_is_isolated_and_does_not_block_others(tmp_path, db_session, test_settings):
    """Docs/02 §1: eine kaputte Extension darf das Laden anderer nicht verhindern."""
    broken_dir = tmp_path / "extensions" / "broken-ext"
    (broken_dir / "src" / "broken_ext").mkdir(parents=True)
    (broken_dir / "extension.toml").write_text(
        """
        [extension]
        id = "broken-ext"
        name = "Broken"
        version = "0.1.0"
        api_version = "0.1"
        entrypoint = "broken_ext:Extension"
        """,
        encoding="utf-8",
    )
    (broken_dir / "src" / "broken_ext" / "__init__.py").write_text(
        "class Extension:\n"
        "    async def setup(self, ctx):\n"
        "        raise RuntimeError('absichtlich kaputt fuer den Isolationstest')\n"
        "    async def on_start(self, ctx):\n"
        "        pass\n"
        "    async def on_stop(self, ctx):\n"
        "        pass\n",
        encoding="utf-8",
    )

    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "broken-ext")

    record = await db_session.get(ExtensionRecord, "broken-ext")
    assert record.state == "error"
    assert re.fullmatch(r"setup\(\) fehlgeschlagen\. Fehlerkennung: [0-9a-f]{32}\.", record.last_error)
    assert "absichtlich kaputt" not in record.last_error
    assert "broken-ext" not in get_extension_runtime().loaded


@pytest.mark.asyncio
async def test_incompatible_api_version_is_rejected(tmp_path, db_session, test_settings):
    ext_dir = tmp_path / "extensions" / "future-ext"
    ext_dir.mkdir(parents=True)
    (ext_dir / "extension.toml").write_text(
        """
        [extension]
        id = "future-ext"
        name = "Future"
        version = "0.1.0"
        api_version = "9.9"
        entrypoint = "future_ext:Extension"
        """,
        encoding="utf-8",
    )

    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "future-ext")

    record = await db_session.get(ExtensionRecord, "future-ext")
    assert record.state == "incompatible"


@pytest.mark.asyncio
async def test_enable_extension_with_legacy_connection_receiver(tmp_path, db_session, test_settings, monkeypatch):
    ext_dir = tmp_path / "extensions" / "legacy-receiver"
    (ext_dir / "src").mkdir(parents=True)
    (ext_dir / "extension.toml").write_text(
        """
        [extension]
        id = "legacy-receiver"
        name = "Legacy receiver"
        version = "0.1.0"
        api_version = "0.1"
        entrypoint = "nodvard_deck_ext_legacy_receiver:Extension"
        """,
        encoding="utf-8",
    )
    (ext_dir / "src" / "nodvard_deck_ext_legacy_receiver.py").write_text(
        """
class Receiver:
    connection_kind = "proxmox"

    async def connection_conflict(self, *, name, base_url):
        return None

    async def receive_connection(
        self, *, name, base_url, token_id, token_secret, tls_insecure_skip_verify, pinned_sha256=None,
    ):
        return {"name": name, "replaced_token_id": None}

    async def received_token_ids(self):
        return []


class Extension:
    async def setup(self, ctx):
        ctx.capabilities.provide(Receiver())

    async def on_start(self, ctx):
        pass

    async def on_stop(self, ctx):
        pass
""",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(ext_dir / "src"))
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "legacy-receiver")

    record = await db_session.get(ExtensionRecord, "legacy-receiver")
    assert record.state == "enabled", record.last_error
    runtime = get_extension_runtime()
    assert "legacy-receiver" in runtime.loaded
    (receiver,) = runtime.capabilities.query(ConnectionReceiver)
    assert receiver.connection_kind == "proxmox"


@pytest.mark.asyncio
async def test_enable_is_idempotent(db_session, test_settings):
    settings = _real_settings(test_settings)
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "hello-world")
    routes_after_first = len(app.router.routes)
    await extensions_service.enable_extension(app, db_session, settings, "hello-world")

    assert len(app.router.routes) == routes_after_first, "zweites enable() darf nicht doppelt mounten"

    await extensions_service.disable_extension(app, db_session, "hello-world")


def _write_flaky_extension(tmp_path: Path) -> Path:
    """Extension, deren on_start() fehlschlaegt, solange `fail.flag` existiert. Jeder
    Aufruf von on_start()/on_stop() landet in `calls.log` -- so sieht der Test, ob beim
    erneuten Einschalten wirklich sauber gestoppt und neu gestartet wurde."""
    ext_dir = tmp_path / "extensions" / "flaky-ext"
    (ext_dir / "src" / "nodvard_deck_ext_flaky").mkdir(parents=True)
    (ext_dir / "extension.toml").write_text(
        """
        [extension]
        id = "flaky-ext"
        name = "Flaky"
        version = "0.1.0"
        api_version = "0.1"
        entrypoint = "nodvard_deck_ext_flaky:Extension"
        """,
        encoding="utf-8",
    )
    flag = tmp_path / "fail.flag"
    log = tmp_path / "calls.log"
    (ext_dir / "src" / "nodvard_deck_ext_flaky" / "__init__.py").write_text(
        "from pathlib import Path\n"
        f"FLAG = Path({str(flag)!r})\n"
        f"LOG = Path({str(log)!r})\n"
        "def _note(what):\n"
        "    with LOG.open('a') as fh:\n"
        "        fh.write(what + '\\n')\n"
        "class Extension:\n"
        "    async def setup(self, ctx):\n"
        "        _note('setup')\n"
        "        ctx.events.subscribe('flaky.ping', self._on_ping)\n"
        "    async def _on_ping(self, event):\n"
        "        _note('ping')\n"
        "    async def on_start(self, ctx):\n"
        "        _note('start')\n"
        "        if FLAG.exists():\n"
        "            raise RuntimeError('Dienst gerade nicht erreichbar')\n"
        "    async def on_stop(self, ctx):\n"
        "        _note('stop')\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.asyncio
async def test_enable_after_on_start_crash_unloads_and_starts_again(tmp_path, db_session, test_settings):
    """Stuerzt on_start() ab, bleibt die Extension mit state=error geladen (damit
    disable() sie aufraeumen kann). Ein erneutes "Einschalten" darf dann nicht
    stillschweigend nichts tun: sie wird sauber entladen und neu gestartet."""
    _write_flaky_extension(tmp_path)
    flag = tmp_path / "fail.flag"
    log = tmp_path / "calls.log"
    flag.write_text("", encoding="utf-8")

    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "flaky-ext")

    record = await db_session.get(ExtensionRecord, "flaky-ext")
    assert record.state == "error"
    assert re.fullmatch(r"on_start\(\) fehlgeschlagen\. Fehlerkennung: [0-9a-f]{32}\.", record.last_error)
    assert "Dienst gerade nicht erreichbar" not in record.last_error
    assert "flaky-ext" in get_extension_runtime().loaded

    # Ursache behoben -> erneutes Einschalten startet wirklich neu.
    flag.unlink()
    await extensions_service.enable_extension(app, db_session, settings, "flaky-ext")

    record = await db_session.get(ExtensionRecord, "flaky-ext")
    assert record.state == "enabled"
    assert record.last_error is None
    assert record.last_error_at is None
    assert "flaky-ext" in get_extension_runtime().loaded
    assert log.read_text(encoding="utf-8").split() == ["setup", "start", "stop", "setup", "start"]

    await extensions_service.disable_extension(app, db_session, "flaky-ext")


@pytest.mark.asyncio
async def test_reenable_after_crash_and_disable_drop_old_event_handlers(tmp_path, db_session, test_settings):
    """`ctx.events.subscribe()` haengt am globalen Bus: beim Entladen muessen die
    Handler der alten Instanz weg, sonst reagiert jedes Ereignis nach dem erneuten
    Einschalten doppelt (und nach dem Ausschalten weiter)."""
    from nodvard_deck.core.events import get_event_bus
    from nodvard_sdk.types import Event

    _write_flaky_extension(tmp_path)
    flag = tmp_path / "fail.flag"
    log = tmp_path / "calls.log"
    flag.write_text("", encoding="utf-8")

    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "flaky-ext")  # stuerzt ab
    flag.unlink()
    await extensions_service.enable_extension(app, db_session, settings, "flaky-ext")  # startet neu

    await get_event_bus().publish(Event(name="flaky.ping", payload={}))
    assert log.read_text(encoding="utf-8").split().count("ping") == 1

    await extensions_service.disable_extension(app, db_session, "flaky-ext")
    await get_event_bus().publish(Event(name="flaky.ping", payload={}))
    assert log.read_text(encoding="utf-8").split().count("ping") == 1


@pytest.mark.asyncio
async def test_enable_after_on_start_crash_keeps_error_when_it_still_fails(tmp_path, db_session, test_settings):
    _write_flaky_extension(tmp_path)
    (tmp_path / "fail.flag").write_text("", encoding="utf-8")

    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "flaky-ext")
    await extensions_service.enable_extension(app, db_session, settings, "flaky-ext")

    record = await db_session.get(ExtensionRecord, "flaky-ext")
    assert record.state == "error"
    assert re.fullmatch(r"on_start\(\) fehlgeschlagen\. Fehlerkennung: [0-9a-f]{32}\.", record.last_error)
    assert "Dienst gerade nicht erreichbar" not in record.last_error
    # Weiterhin verfolgt, damit "Ausschalten" sie sauber entfernen kann -- und nicht doppelt.
    assert "flaky-ext" in get_extension_runtime().loaded

    await extensions_service.disable_extension(app, db_session, "flaky-ext")
    record = await db_session.get(ExtensionRecord, "flaky-ext")
    assert record.state == "disabled"
    assert "flaky-ext" not in get_extension_runtime().loaded


def _write_setup_flaky_extension(tmp_path: Path) -> Path:
    """Extension, deren setup() erst etwas anmeldet (Ereignis-Abo, Hintergrundaufgabe) und
    dann abstuerzt, solange `fail.flag` existiert."""
    ext_dir = tmp_path / "extensions" / "sflaky-ext"
    (ext_dir / "src" / "nodvard_deck_ext_sflaky").mkdir(parents=True)
    (ext_dir / "extension.toml").write_text(
        """
        [extension]
        id = "sflaky-ext"
        name = "SetupFlaky"
        version = "0.1.0"
        api_version = "0.1"
        entrypoint = "nodvard_deck_ext_sflaky:Extension"
        """,
        encoding="utf-8",
    )
    flag = tmp_path / "fail.flag"
    log = tmp_path / "calls.log"
    (ext_dir / "src" / "nodvard_deck_ext_sflaky" / "__init__.py").write_text(
        "import asyncio\n"
        "from pathlib import Path\n"
        f"FLAG = Path({str(flag)!r})\n"
        f"LOG = Path({str(log)!r})\n"
        "def _note(what):\n"
        "    with LOG.open('a') as fh:\n"
        "        fh.write(what + '\\n')\n"
        "class Extension:\n"
        "    async def setup(self, ctx):\n"
        "        ctx.events.subscribe('sflaky.ping', self._on_ping)\n"
        "        ctx.spawn(self._tick, name='tick')\n"
        "        if FLAG.exists():\n"
        "            raise RuntimeError('Datenbank gerade gesperrt')\n"
        "    async def _tick(self):\n"
        "        while True:\n"
        "            _note('tick')\n"
        "            await asyncio.sleep(0.02)\n"
        "    async def _on_ping(self, event):\n"
        "        _note('ping')\n"
        "    async def on_start(self, ctx):\n"
        "        pass\n"
        "    async def on_stop(self, ctx):\n"
        "        pass\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.asyncio
async def test_a_crashing_setup_leaves_no_half_registered_handlers_or_tasks(tmp_path, db_session, test_settings):
    """Stuerzt setup() nach dem ersten Anmelden ab, darf nichts davon liegen bleiben: sonst
    laeuft nach dem erneuten Einschalten jedes Ereignis doppelt, nach dem Ausschalten noch
    einmal, und die Hintergrundaufgabe laeuft unkuendbar weiter."""
    import asyncio

    from nodvard_deck.core.events import get_event_bus
    from nodvard_sdk.types import Event

    _write_setup_flaky_extension(tmp_path)
    flag = tmp_path / "fail.flag"
    log = tmp_path / "calls.log"
    flag.write_text("", encoding="utf-8")
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    def count(what: str) -> int:
        return log.read_text(encoding="utf-8").split().count(what) if log.exists() else 0

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "sflaky-ext")  # setup() stuerzt ab
    record = await db_session.get(ExtensionRecord, "sflaky-ext")
    assert record.state == "error" and "setup() fehlgeschlagen" in record.last_error
    assert "sflaky-ext" not in get_extension_runtime().loaded

    # Schon jetzt: kein verwaistes Abo, keine weiterlaufende Aufgabe.
    await get_event_bus().publish(Event(name="sflaky.ping", payload={}))
    await asyncio.sleep(0.1)
    ticks = count("tick")
    await asyncio.sleep(0.1)
    assert count("ping") == 0 and count("tick") == ticks

    flag.unlink()
    await extensions_service.enable_extension(app, db_session, settings, "sflaky-ext")
    assert (await db_session.get(ExtensionRecord, "sflaky-ext")).state == "enabled"
    await get_event_bus().publish(Event(name="sflaky.ping", payload={}))
    assert count("ping") == 1  # genau ein Handler

    await extensions_service.disable_extension(app, db_session, "sflaky-ext")
    await get_event_bus().publish(Event(name="sflaky.ping", payload={}))
    assert count("ping") == 1


@pytest.mark.asyncio
async def test_enable_extension_does_not_deadlock_with_caller_session_held_open(tmp_path, test_settings):
    """Live gefunden (proxmox-Extension) -- dieselbe Root-Cause wie der Fix in
    `core.gate.execute_action()`, siehe dortigen Docstring und docs/00-DECISIONS.md
    D-14: `enable_extension()` haelt `session` mit einem anstehenden Schreibvorgang
    (`record.granted_permissions`) offen, waehrend `instance.setup()`/`on_start()` --
    Extension-Code -- selbst unabhaengige Sessions oeffnen koennen. hello-worlds
    `on_start()` tut das bereits (`ctx.audit.log()`) -- kein synthetischer Doppelgaenger
    noetig. Gegen eine echte Datei-DB (die In-Memory-StaticPool-Fixture `db_session`
    teilt eine physische Verbindung und haette das nie gezeigt, siehe test_core_vault.py
    `test_vault_use_audit_survives_caller_session_rollback`) reproduzierte das
    zuverlaessig "database is locked" -- rueckwirkend die wahrscheinlichste Erklaerung
    fuer die wiederholt beobachteten, nie sicher diagnostizierten Vorfaelle
    beim Neustart."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from nodvard_deck.db.session import create_engine_for, reset_engine_cache, set_engine_for_testing
    from nodvard_deck.models import Base

    db_path = tmp_path / "enable-isolation.db"
    settings = test_settings.model_copy(
        update={"extensions_dir": REPO_EXTENSIONS_DIR, "database_url": f"sqlite+aiosqlite:///{db_path}"}
    )
    engine = create_engine_for(settings)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        set_engine_for_testing(engine)
        sessionmaker = async_sessionmaker(engine, expire_on_commit=False)

        app = FastAPI()
        app.state.ext_mount_index = len(app.router.routes)

        async with sessionmaker() as session:
            await extensions_service.discover_and_sync(session, settings)
            await extensions_service.enable_extension(app, session, settings, "hello-world")
            await session.commit()

        async with sessionmaker() as verify_session:
            record = await verify_session.get(ExtensionRecord, "hello-world")
            assert record.state == "enabled", record.last_error
            entries = (
                await verify_session.execute(select(AuditEntry).where(AuditEntry.action == "hello.started"))
            ).scalars().all()
            assert len(entries) == 1
    finally:
        await engine.dispose()
        reset_engine_cache()


def _write_simple_extension(tmp_path: Path) -> Path:
    """Kleinste lauffaehige Extension `gone-ext` -- fuer die Tests, in denen sie zwischen zwei
    "Starts" verschwindet und wiederkommt."""
    ext_dir = tmp_path / "extensions" / "gone-ext"
    (ext_dir / "src" / "nodvard_deck_ext_gone").mkdir(parents=True)
    (ext_dir / "extension.toml").write_text(
        """
        [extension]
        id = "gone-ext"
        name = "Gone"
        version = "0.1.0"
        api_version = "0.1"
        entrypoint = "nodvard_deck_ext_gone:Extension"
        """,
        encoding="utf-8",
    )
    (ext_dir / "src" / "nodvard_deck_ext_gone" / "__init__.py").write_text(
        "class Extension:\n"
        "    async def setup(self, ctx):\n"
        "        pass\n"
        "    async def on_start(self, ctx):\n"
        "        pass\n"
        "    async def on_stop(self, ctx):\n"
        "        pass\n",
        encoding="utf-8",
    )
    return ext_dir


@pytest.mark.parametrize("already_registered", [False, True])
async def test_scan_preserves_existing_table_ownership(tmp_path, db_session, test_settings, already_registered):
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    incumbent = _write_simple_extension(tmp_path)
    (incumbent / "src" / "nodvard_deck_ext_gone" / "__init__.py").write_text(
        "from sqlalchemy import Column, Integer, MetaData, Table\n"
        "class Extension:\n"
        "    async def setup(self, ctx):\n"
        "        metadata = MetaData()\n"
        "        Table('ext_gone_ext_archive_items', metadata, Column('id', Integer, primary_key=True))\n"
        "        ctx.db.declare_tables(metadata)\n"
        "    async def on_start(self, ctx):\n"
        "        pass\n"
        "    async def on_stop(self, ctx):\n"
        "        pass\n",
        encoding="utf-8",
    )
    await extensions_service.discover_and_sync(db_session, settings)
    await db_session.execute(text("CREATE TABLE ext_gone_ext_archive_items (id INTEGER PRIMARY KEY)"))
    record = await extensions_service.get_record(db_session, "gone-ext")
    record.state = "enabled"
    await db_session.commit()
    add_on = settings.extensions_dir / "gone-ext-archive"
    add_on.mkdir()
    (add_on / "extension.toml").write_text(
        (incumbent / "extension.toml").read_text(encoding="utf-8").replace('"gone-ext"', '"gone-ext-archive"'),
        encoding="utf-8",
    )
    if already_registered:
        db_session.add(ExtensionRecord(
            id="gone-ext-archive", version="0.1.0", api_version="0.1", state="disabled", source="bundled", manifest={},
        ))
        await db_session.commit()

    reset_extension_runtime()
    app = FastAPI()
    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.load_enabled_from_registry(app, db_session, settings)
    runtime = get_extension_runtime()
    assert list(runtime.loaded) == ["gone-ext"]
    assert "gone-ext-archive" in runtime.discovered
    assert runtime.table_owners["ext_gone_ext_archive_items"] == "ext_gone_ext_"
    async with runtime.loaded["gone-ext"].ctx.db.session() as db:
        assert await db.scalar(text("SELECT count(*) FROM ext_gone_ext_archive_items")) == 0
    await extensions_service.disable_extension(app, db_session, "gone-ext")


@pytest.mark.parametrize(("archive_manifest", "owner"), [
    ({}, "ext_gone_ext_"),
    ({"name": "Archiv"}, "ext_gone_ext_"),
    ({"id": None}, "ext_gone_ext_"),
    ({"id": 42}, "ext_gone_ext_"),
    ({"id": "gone-ext-archive"}, ""),
])
async def test_table_ownership_requires_a_stored_manifest(tmp_path, db_session, archive_manifest, owner):
    from nodvard_deck.ext.discovery import scan_directory
    from nodvard_deck.ext.tables import TablePrefixViolation, validate_table_prefix

    incumbent = _write_simple_extension(tmp_path)
    add_on = incumbent.with_name("gone-ext-archive")
    add_on.mkdir()
    (add_on / "extension.toml").write_text(
        (incumbent / "extension.toml").read_text(encoding="utf-8").replace('"gone-ext"', '"gone-ext-archive"'),
        encoding="utf-8",
    )
    records = [
        ExtensionRecord(id="gone-ext", manifest={"id": "gone-ext"}),
        ExtensionRecord(id="gone-ext-archive", manifest=archive_manifest),
    ]
    table = "ext_gone_ext_archive_items"
    await db_session.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)"))
    found = scan_directory(incumbent.parent)

    owners = await extensions_service._protect_existing_tables(db_session, found, records)

    assert owners == {table: owner}
    for discovered in found:
        if discovered.id == "gone-ext" and owner:
            continue
        with pytest.raises(TablePrefixViolation):
            validate_table_prefix(
                discovered.id, [table], expected_prefix=discovered.manifest.table_prefixes, table_owners=owners,
            )


async def _stored(db_session, ext_id: str) -> tuple[str, str | None]:
    """`state` und `last_error` so, wie sie in der Datenbank stehen (nicht aus der Identity Map)."""
    await db_session.commit()
    row = (
        await db_session.execute(
            select(ExtensionRecord.state, ExtensionRecord.last_error).where(ExtensionRecord.id == ext_id)
        )
    ).one()
    return row.state, row.last_error


@pytest.mark.asyncio
async def test_extension_missing_at_boot_stays_enabled_and_loads_again_when_back(tmp_path, db_session, test_settings):
    """Fehlende mitgelieferte Module behalten ihre Aktivierung ohne Fehler bis zur Rückkehr."""
    ext_dir = _write_simple_extension(tmp_path)
    other = ext_dir.with_name("hello-world")
    other.mkdir()
    shutil.copyfile(REPO_EXTENSIONS_DIR / "hello-world" / "extension.toml", other / "extension.toml")
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "gone-ext")
    assert await _stored(db_session, "gone-ext") == ("enabled", None)
    assert "gone-ext" in get_extension_runtime().loaded

    # Neuer Prozess, Ordner ist weg.
    reset_extension_runtime()
    away = tmp_path / "weg"
    shutil.move(str(ext_dir), str(away))
    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    state, last_error = await _stored(db_session, "gone-ext")
    assert state == "enabled"
    assert last_error is None
    record = await db_session.get(ExtensionRecord, "gone-ext")
    assert record.last_error_at is None
    assert "gone-ext" not in get_extension_runtime().loaded

    # Ein weiterer Start ohne den Ordner ändert daran nichts.
    reset_extension_runtime()
    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.load_enabled_from_registry(app, db_session, settings)
    assert await _stored(db_session, "gone-ext") == ("enabled", None)

    # Ordner ist zurück: der nächste Start lädt sie wieder.
    shutil.move(str(away), str(ext_dir))
    reset_extension_runtime()
    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    assert await _stored(db_session, "gone-ext") == ("enabled", None)
    assert (await db_session.get(ExtensionRecord, "gone-ext")).last_error_at is None
    assert "gone-ext" in get_extension_runtime().loaded

    await extensions_service.disable_extension(app, db_session, "gone-ext")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["bundled", "pip"])
async def test_boot_with_missing_extension_does_not_stop_the_others(db_session, test_settings, source):
    """Eine fehlende Erweiterung bricht den Start der anderen nicht ab."""
    settings = _real_settings(test_settings)
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    db_session.add(
        ExtensionRecord(
            id="gone-ext", version="0.1.0", api_version="0.1", state="enabled", source=source, manifest={}
        )
    )
    record = await db_session.get(ExtensionRecord, "hello-world")
    record.state = "enabled"
    record.granted_permissions = list(record.manifest["permissions"])
    await db_session.commit()

    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    assert (await _stored(db_session, "hello-world")) == ("enabled", None)
    assert "hello-world" in get_extension_runtime().loaded
    state, last_error = await _stored(db_session, "gone-ext")
    assert state == "enabled"
    record = await db_session.get(ExtensionRecord, "gone-ext")
    if source == "pip":
        assert last_error is not None and "nicht gefunden" in last_error
        assert record.last_error_at is not None
    else:
        assert last_error is None
        assert record.last_error_at is None

    await extensions_service.disable_extension(app, db_session, "hello-world")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["disabled", "enabled", "error"])
async def test_explicit_enable_of_missing_extension_raises_and_changes_nothing(db_session, test_settings, state):
    """Wer eine fehlende Erweiterung ausdruecklich einschaltet, bekommt einen Fehler (die API
    antwortet 404) -- `state` und `last_error` bleiben, wie sie waren."""
    db_session.add(
        ExtensionRecord(
            id="gone-ext", version="0.1.0", api_version="0.1", state=state, source="bundled", manifest={},
            last_error="alte Meldung" if state == "error" else None,
        )
    )
    await db_session.commit()

    with pytest.raises(extensions_service.ExtensionLoadError, match="gone-ext"):
        await extensions_service.enable_extension(FastAPI(), db_session, test_settings, "gone-ext")

    assert await _stored(db_session, "gone-ext") == (state, "alte Meldung" if state == "error" else None)
    assert (await db_session.get(ExtensionRecord, "gone-ext")).last_error_at is None


@pytest.mark.asyncio
async def test_auto_enable_skips_missing_extension_and_keeps_its_marker(db_session, test_settings):
    """Eine fehlende, noch unberuehrte Erweiterung wird vom automatischen Einschalten
    uebergangen: kein `error`, und der Anlass bleibt fuer spaeter vorgemerkt."""
    from nodvard_deck.models import Setting
    from nodvard_deck.services import settings as settings_service

    db_session.add(
        ExtensionRecord(
            id="gone-ext", version="0.1.0", api_version="0.1", state="disabled", source="bundled",
            manifest={"enable_on": ["host_credential"]},
        )
    )
    await settings_service.set_global(db_session, extensions_service.UNTOUCHED_KEY_PREFIX + "gone-ext", True)
    await db_session.commit()

    enabled = await extensions_service.auto_enable_for(FastAPI(), db_session, test_settings, "host_credential")

    assert enabled == []
    assert await _stored(db_session, "gone-ext") == ("disabled", None)
    assert await db_session.get(Setting, (extensions_service.UNTOUCHED_KEY_PREFIX + "gone-ext", "global", "")) is not None
    assert (
        await db_session.execute(select(AuditEntry).where(AuditEntry.action == "extension.auto_enabled"))
    ).scalars().all() == []


@pytest.mark.asyncio
async def test_boot_keeps_intentionally_disabled_extensions_off(db_session, test_settings):
    """Wer eine Erweiterung bewusst ausgeschaltet hat, bei der bleibt sie aus -- ob der Ordner da ist
    oder fehlt. Der Start fasst `disabled` weder an noch merkt er sich einen Fehler."""
    settings = _real_settings(test_settings)
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.enable_extension(app, db_session, settings, "hello-world")
    await extensions_service.disable_extension(app, db_session, "hello-world")  # bewusst ausgeschaltet
    db_session.add(
        ExtensionRecord(
            id="gone-ext", version="0.1.0", api_version="0.1", state="disabled", source="bundled", manifest={}
        )
    )
    await db_session.commit()

    # Neuer Start: hello-world ist da, gone-ext fehlt.
    reset_extension_runtime()
    await extensions_service.discover_and_sync(db_session, settings)
    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    assert await _stored(db_session, "hello-world") == ("disabled", None)
    assert await _stored(db_session, "gone-ext") == ("disabled", None)
    assert get_extension_runtime().loaded == {}
    assert (await db_session.get(ExtensionRecord, "gone-ext")).last_error_at is None


@pytest.mark.asyncio
async def test_boot_reconciliation_twice_does_not_register_twice(db_session, test_settings):
    """Wird die Boot-Abstimmung ein zweites Mal im selben Prozess aufgerufen, laedt sie nichts doppelt:
    keine zweite Route, keine zweite Seite, kein zweiter Job."""
    settings = _real_settings(test_settings)
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    record = await db_session.get(ExtensionRecord, "hello-world")
    record.state = "enabled"
    record.granted_permissions = list(record.manifest["permissions"])
    await db_session.commit()

    await extensions_service.load_enabled_from_registry(app, db_session, settings)
    routes_after_first = len(app.router.routes)
    await extensions_service.load_enabled_from_registry(app, db_session, settings)

    assert await _stored(db_session, "hello-world") == ("enabled", None)
    assert len(app.router.routes) == routes_after_first
    runtime = get_extension_runtime()
    assert [p.id for _, p in runtime.ui.all_pages()] == ["hello"]
    assert [w.id for _, w in runtime.ui.all_widgets()] == ["hello"]
    jobs = (await db_session.execute(select(Job).where(Job.ext_id == "hello-world"))).scalars().all()
    assert len(jobs) == 1

    await extensions_service.disable_extension(app, db_session, "hello-world")


@pytest.mark.asyncio
async def test_switching_on_and_off_does_not_run_in_the_admins_name(tmp_path, db_session, test_settings):
    from nodvard_deck.core import known_actors

    ext_dir = tmp_path / "extensions" / "seen-ext"
    (ext_dir / "src" / "nodvard_deck_ext_seen").mkdir(parents=True)
    (ext_dir / "extension.toml").write_text(
        """
        [extension]
        id = "seen-ext"
        name = "Seen"
        version = "0.1.0"
        api_version = "0.1"
        entrypoint = "nodvard_deck_ext_seen:Extension"
        """,
        encoding="utf-8",
    )
    (ext_dir / "src" / "nodvard_deck_ext_seen" / "__init__.py").write_text(
        "import asyncio\n"
        "from nodvard_deck.core import known_actors\n"
        "SEEN = []\n"
        "def _note(what):\n"
        "    SEEN.append((what, known_actors.is_known('user', 'u-admin')))\n"
        "class Extension:\n"
        "    async def setup(self, ctx):\n"
        "        _note('setup')\n"
        "        async def later():\n"
        "            _note('task')\n"
        "        self.task = asyncio.create_task(later())\n"
        "    async def on_start(self, ctx):\n"
        "        await self.task\n"
        "        _note('start')\n"
        "    async def on_stop(self, ctx):\n"
        "        _note('stop')\n",
        encoding="utf-8",
    )
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)

    await extensions_service.discover_and_sync(db_session, settings)
    with known_actors.known_while([("user", "u-admin")]):
        await extensions_service.enable_extension(app, db_session, settings, "seen-ext")
        await extensions_service.disable_extension(app, db_session, "seen-ext")
        assert known_actors.is_known("user", "u-admin")

    assert sys.modules["nodvard_deck_ext_seen"].SEEN == [
        ("setup", False), ("task", False), ("start", False), ("stop", False),
    ]


@pytest.mark.asyncio
async def test_concurrent_enable_starts_the_extension_once(tmp_path, file_db, test_settings):
    ext_dir = _write_simple_extension(tmp_path)
    module = ext_dir / "src" / "nodvard_deck_ext_gone" / "__init__.py"
    log = tmp_path / "calls.log"
    module.write_text(
        "import asyncio\n"
        "class Extension:\n"
        "    async def setup(self, ctx):\n"
        "        pass\n"
        "    async def on_start(self, ctx):\n"
        "        await asyncio.sleep(0.05)\n"
        f"        open({str(log)!r}, 'a').write('start\\n')\n"
        "    async def on_stop(self, ctx):\n"
        f"        open({str(log)!r}, 'a').write('stop\\n')\n",
        encoding="utf-8",
    )
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)
    async with file_db() as session:
        await extensions_service.discover_and_sync(session, settings)
        await session.commit()

    async def enable() -> None:
        async with file_db() as session:
            await extensions_service.enable_extension(app, session, settings, "gone-ext")

    await asyncio.gather(enable(), enable())
    assert log.read_text().splitlines() == ["start"]

    async with file_db() as session:
        await extensions_service.disable_extension(app, session, "gone-ext")
    assert log.read_text().splitlines() == ["start", "stop"]
    assert "gone-ext" not in get_extension_runtime().loaded


@pytest.mark.asyncio
async def test_disable_after_a_concurrent_enable_saves_disabled(tmp_path, file_db, test_settings):
    _write_simple_extension(tmp_path)
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)
    async with file_db() as first:
        await extensions_service.discover_and_sync(first, settings)
        await first.commit()

    async with file_db() as disabler, file_db() as enabler:
        stale = await extensions_service.get_record(disabler, "gone-ext")  # lädt state=disabled vor dem Einschalten
        assert stale.state == "disabled"
        await extensions_service.enable_extension(app, enabler, settings, "gone-ext")
        await enabler.commit()

        await extensions_service.disable_extension(app, disabler, "gone-ext")
        await disabler.commit()

    async with file_db() as check:
        assert (await extensions_service.get_record(check, "gone-ext")).state == "disabled"
    assert "gone-ext" not in get_extension_runtime().loaded


@pytest.mark.asyncio
async def test_enable_commits_before_releasing_the_lock(tmp_path, file_db, test_settings):
    started = tmp_path / "started.flag"
    ext_dir = _write_simple_extension(tmp_path)
    (ext_dir / "src" / "nodvard_deck_ext_gone" / "__init__.py").write_text(
        "import asyncio\n"
        "class Extension:\n"
        "    async def setup(self, ctx):\n"
        "        pass\n"
        "    async def on_start(self, ctx):\n"
        f"        open({str(started)!r}, 'w').write('x')\n"
        "        await asyncio.sleep(0.1)\n"
        "    async def on_stop(self, ctx):\n"
        "        pass\n",
        encoding="utf-8",
    )
    settings = test_settings.model_copy(update={"extensions_dir": tmp_path / "extensions"})
    app = FastAPI()
    app.state.ext_mount_index = len(app.router.routes)
    async with file_db() as first:
        await extensions_service.discover_and_sync(first, settings)
        await first.commit()

    async with file_db() as enabler, file_db() as disabler:
        await extensions_service.get_record(disabler, "gone-ext")

        async def enable():
            await extensions_service.enable_extension(app, enabler, settings, "gone-ext")
            await asyncio.sleep(0.2)  # der Aufrufer committet erst später
            await enabler.commit()

        async def disable():
            while not started.exists():  # on_start läuft, das Einschalten hält die Sperre
                await asyncio.sleep(0.01)
            await extensions_service.disable_extension(app, disabler, "gone-ext")
            await disabler.commit()

        await asyncio.gather(enable(), disable())

    async with file_db() as check:
        assert (await extensions_service.get_record(check, "gone-ext")).state == "disabled"
    assert "gone-ext" not in get_extension_runtime().loaded


def test_lock_for_keeps_no_lock_for_unknown_ids():
    runtime = get_extension_runtime()
    runtime.lock_for("gibt-es-nicht")
    assert "gibt-es-nicht" not in runtime.locks


async def test_scan_reserves_table_prefixes_of_disabled_and_missing_modules(db_session, test_settings):
    db_session.add(ExtensionRecord(
        id="demo-tools", version="1", api_version="0.1", state="disabled", source="pip",
        manifest={"id": "demo-tools", "legacy_ids": ["old-tools"]},
    ))
    await db_session.commit()
    await extensions_service.discover_and_sync(db_session, _real_settings(test_settings))

    prefixes = get_extension_runtime().table_prefixes
    assert {"ext_demo_tools_", "ext_old_tools_", "ext_hello_world_"} <= prefixes
