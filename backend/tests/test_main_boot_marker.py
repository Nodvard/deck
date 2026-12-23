"""`main.lifespan` und `nodvard_deck.boot`: die Anwendung haelt die Sperre und meldet `started_ok`."""

from __future__ import annotations

import pytest
import pytest_asyncio
from nodvard_deck import config
from nodvard_deck.core import bootstate


@pytest_asyncio.fixture
async def started_app(tmp_path, monkeypatch):
    """Liefert eine Funktion, die den echten Lifespan startet (leere Datei-Datenbank, eigener Datenordner)."""
    from nodvard_deck.core.events import reset_event_bus
    from nodvard_deck.core.metrics_history import reset_metrics_collector
    from nodvard_deck.core.scheduler import reset_scheduler_service
    from nodvard_deck.db.session import create_engine_for, reset_engine_cache, set_engine_for_testing
    from nodvard_deck.main import app, lifespan
    from nodvard_deck.models import Base

    settings = config.Settings(
        env="dev", data_dir=tmp_path, database_url=f"sqlite+aiosqlite:///{tmp_path / 'boot.db'}",
        master_key_path=tmp_path / "master.key", vault_keyring_path=tmp_path / "vault_keyring.json",
        jwt_secret_path=tmp_path / "jwt_secret.key", extensions_dir=tmp_path / "extensions", ext_data_dir=tmp_path / "ext-data",
        metrics_interval_s=0,
    )
    monkeypatch.setattr(config, "_settings", settings)
    engine = create_engine_for(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    set_engine_for_testing(engine)
    original_routes = list(app.router.routes)
    reset_metrics_collector()
    try:
        yield lambda: lifespan(app), tmp_path
    finally:
        app.router.routes[:] = original_routes
        await engine.dispose()
        reset_engine_cache()
        reset_scheduler_service()
        reset_metrics_collector()
        reset_event_bus()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_removal_push_is_bounded_after_startup(started_app, monkeypatch, restart):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient
    from nodvard_deck.db.session import session_scope
    from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
    from nodvard_deck.main import app
    from nodvard_deck.models import ExtensionRecord, NotificationDelivery
    from nodvard_deck.services import extensions, notifications
    from nodvard_sdk.capabilities import NotificationChannel
    from sqlalchemy import select

    make, data = started_app
    bundled = data / "extensions" / "other-ext"
    bundled.mkdir(parents=True)
    (bundled / "extension.toml").write_text(
        '[extension]\nid = "other-ext"\nname = "Anderes Modul"\nversion = "0.1.0"\n'
        'api_version = "0.1"\nentrypoint = "other:Extension"\n', encoding="utf-8",
    )
    async with session_scope() as session:
        session.add(ExtensionRecord(
            id="old-ext", version="0.1.0", api_version="0.1", state="enabled", source="bundled",
            manifest={"id": "old-ext"}, settings={},
        ))

    cancelled = asyncio.Event()
    started = asyncio.Event()
    resumed = asyncio.Event()
    received = []

    async def send_first(message):
        received.append(("first", message.payload["notification_type"]))

    async def send_slow(message):
        if cancelled.is_set():
            received.append(("slow", message.payload["notification_type"]))
            resumed.set()
            return
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def check_startup():
        async with make():
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.get("/api/v1/health")).json()["status"] == "ok"
            async with session_scope() as session:
                assert len(await notifications.list_notifications(session)) == 1
            await started.wait()
            if not restart:
                await cancelled.wait()
            assert received == [("first", "deck.extension_removed")]

    def register_channels():
        reset_extension_runtime()
        for channel_id, send in [("first", send_first), ("slow", send_slow)]:
            channel = SimpleNamespace(channel_id=channel_id, label=channel_id, send=send, test=AsyncMock())
            get_extension_runtime().capabilities.provide(channel_id, NotificationChannel, channel)

    register_channels()
    if not restart:
        monkeypatch.setattr(extensions, "REMOVAL_DELIVERY_TIMEOUT_S", 0.1)
    try:
        await asyncio.wait_for(check_startup(), timeout=6)
        assert cancelled.is_set()
        if restart:
            register_channels()
            async with make():
                await asyncio.wait_for(resumed.wait(), timeout=2)
                async with asyncio.timeout(2):
                    while True:
                        async with session_scope() as session:
                            logs = (await session.scalars(select(NotificationDelivery))).all()
                            if len(logs) >= 2:
                                assert sorted((row.channel_id, row.status) for row in logs) == [
                                    ("first", "sent"), ("slow", "sent"),
                                ]
                                assert len(await notifications.list_notifications(session)) == 1
                                break
                        await asyncio.sleep(0.01)
            assert received == [("first", "deck.extension_removed"), ("slow", "deck.extension_removed")]
    finally:
        reset_extension_runtime()


@pytest.mark.asyncio
async def test_pending_push_starts_when_the_boot_lock_is_released(started_app, monkeypatch):
    import asyncio

    from nodvard_deck import main

    make, _ = started_app
    queued = ["extension.removal_delivery.meldung"]
    sent = asyncio.Event()
    retried = asyncio.Event()
    occupied = True
    lock = bootstate.Lock(None, False)

    async def load(*_args):
        return queued

    async def dispatch(notices):
        assert notices == queued
        assert lock.held
        sent.set()

    def acquire(*_args, wait_s=0, **_kwargs):
        if occupied:
            if wait_s == 0:
                retried.set()
            raise bootstate.LockHeld
        lock.held = True
        return lock

    monkeypatch.setattr(main, "load_enabled_from_registry", load)
    monkeypatch.setattr(main, "dispatch_removal_notices", dispatch)
    monkeypatch.setattr(bootstate, "acquire_lock", acquire)
    async with make():
        await asyncio.wait_for(retried.wait(), timeout=3)
        assert not sent.is_set()
        occupied = False
        await asyncio.wait_for(sent.wait(), timeout=3)
    assert not lock.held


@pytest.mark.asyncio
async def test_a_good_start_sets_started_ok_and_holds_the_lock_while_running(started_app):
    make, data = started_app
    bootstate.write_state(data, {"app_version": "0.6.0", "started_ok": False})
    async with make():
        assert bootstate.read_state(data)["started_ok"] is True
        assert bootstate.read_state(data)["started_at"]
        assert bootstate.is_locked(data) is True, "boot und admin sehen: die Anwendung laeuft"
    assert bootstate.is_locked(data) is False, "nach dem Ende ist die Sperre frei"


@pytest.mark.asyncio
async def test_without_a_boot_state_nothing_is_written_but_the_lock_still_works(started_app):
    make, data = started_app
    async with make():
        assert bootstate.is_locked(data) is True
    assert bootstate.read_state(data) == {}, "kein Zustand, wenn `boot` nie lief (Entwicklung, Tests)"


@pytest.mark.asyncio
async def test_started_ok_is_not_set_before_the_application_is_fully_up(started_app, monkeypatch):
    from nodvard_deck import main

    make, data = started_app
    bootstate.write_state(data, {"app_version": "0.6.0", "started_ok": False})
    seen = []
    real = main.register_core_jobs

    async def spy(runs_dir):
        seen.append(bootstate.read_state(data)["started_ok"])  # mitten im Start
        await real(runs_dir)

    monkeypatch.setattr(main, "register_core_jobs", spy)
    async with make():
        pass
    assert seen == [False], "erst ganz am Ende des Starts, nicht frueher"


@pytest.mark.asyncio
async def test_a_failing_state_write_never_stops_the_application(started_app, monkeypatch):
    make, data = started_app
    bootstate.write_state(data, {"app_version": "0.6.0", "started_ok": False})
    monkeypatch.setattr(bootstate, "mark_started_ok", lambda *a, **k: (_ for _ in ()).throw(OSError(30, "Nur lesbar")))
    async with make():
        pass


@pytest.mark.asyncio
async def test_a_failed_state_write_is_tried_again_until_it_works(started_app, monkeypatch):
    # Fund: Ein einziger gescheiterter Versuch liess `started_ok=false` stehen. Eine spaeter zurueckgestellte aeltere Version
    # haette die neue dann fuer "nie gestartet" gehalten und die Daten seit dem Update automatisch verworfen.
    import asyncio

    from nodvard_deck import main

    make, data = started_app
    bootstate.write_state(data, {"app_version": "0.6.0", "started_ok": False})
    monkeypatch.setattr(main, "STARTED_OK_RETRY_S", 0.05)
    real = bootstate.mark_started_ok
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OSError(28, "Kein Platz")
        return real(*args, **kwargs)

    monkeypatch.setattr(bootstate, "mark_started_ok", flaky)
    async with make():
        for _ in range(100):
            if bootstate.read_state(data).get("started_ok"):
                break
            await asyncio.sleep(0.02)
        assert bootstate.read_state(data)["started_ok"] is True
    assert calls["n"] == 3, "danach nicht weiter versucht"


@pytest.mark.asyncio
async def test_a_lock_held_by_someone_else_is_reported_but_does_not_stop_the_application(started_app, monkeypatch, caplog):
    from nodvard_deck import main

    make, data = started_app
    monkeypatch.setattr(main, "APP_LOCK_WAIT_S", 0.2)
    other = bootstate.acquire_lock(data, purpose="boot")
    try:
        with caplog.at_level("ERROR"):
            async with make():
                pass
        assert any("Sperre" in r.getMessage() or "lock" in r.getMessage().lower() for r in caplog.records)
    finally:
        other.release()


@pytest.mark.asyncio
async def test_the_start_checks_the_old_place_of_the_module_data_once(started_app, monkeypatch):
    from nodvard_deck import main

    make, _ = started_app
    seen = []
    monkeypatch.setattr(main, "_log_legacy_ext_data_dir", seen.append)
    async with make():
        assert seen == [config.get_settings()]


@pytest.mark.asyncio
async def test_the_start_remembers_the_place_of_the_module_data(started_app, monkeypatch):
    from nodvard_deck import main

    make, _ = started_app
    order = []
    monkeypatch.setattr(main, "_remember_ext_data_dir", lambda s: order.append(("merken", s)))
    monkeypatch.setattr(main, "_log_legacy_ext_data_dir", lambda s: order.append(("hinweis", s)))
    async with make():
        assert order == [("merken", config.get_settings()), ("hinweis", config.get_settings())]


async def _open_logins() -> set[str]:
    from nodvard_deck.db.session import session_scope
    from nodvard_deck.models import RefreshToken
    from sqlalchemy import select

    async with session_scope() as session:
        return set(await session.scalars(select(RefreshToken.token_hash).where(RefreshToken.revoked_at.is_(None))))


async def _add_logins(*logins: tuple[str, str]) -> None:
    from datetime import timedelta

    from nodvard_deck.db import utcnow
    from nodvard_deck.db.session import session_scope
    from nodvard_deck.models import RefreshToken, User

    async with session_scope() as session:
        user = User(username=f"konto-{logins[0][0]}", password_hash="x")
        session.add(user)
        await session.flush()
        session.add_all(
            RefreshToken(user_id=user.id, token_hash=name, client_type=kind, expires_at=utcnow() + timedelta(days=9))
            for name, kind in logins
        )


@pytest.mark.asyncio
async def test_old_web_logins_end_at_the_first_start_only(started_app):
    make, _ = started_app
    await _add_logins(("alt", "web"), ("app", "android"), ("skript", "cli"))

    async with make():
        assert await _open_logins() == {"app", "skript"}
        await _add_logins(("neu", "web"))
    async with make():
        assert await _open_logins() == {"app", "skript", "neu"}


async def _web_key_since() -> str | None:
    from nodvard_deck.db.session import session_scope
    from nodvard_deck.services import settings as settings_service

    async with session_scope() as session:
        return await settings_service.get_global(session, "auth.web_key_since")


@pytest.mark.asyncio
async def test_a_late_end_of_old_web_logins_spares_the_new_ones(started_app, monkeypatch):
    from nodvard_deck.db.session import session_scope
    from nodvard_deck.services import auth as auth_service
    from nodvard_deck.services import settings as settings_service

    make, _ = started_app
    settings = config.get_settings()
    account = {"username": "nico", "password": "correct-horse-battery"}
    async with session_scope() as session:
        await auth_service.bootstrap_owner(session, **account)
    await _add_logins(("alt", "web"), ("app", "android"), ("skript", "cli"))
    set_global = settings_service.set_global

    async def broken(session, key, value, **kwargs):
        if key == "auth.old_web_logins_ended":
            raise RuntimeError("Datenbank gesperrt")
        await set_global(session, key, value, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(settings_service, "set_global", broken)
        async with make():
            assert await _open_logins() == {"alt", "app", "skript"}
            async with session_scope() as session:
                new = await auth_service.login(session, settings, **account)
            since = await _web_key_since()
    async with make():
        async with session_scope() as session:
            renewed = await auth_service.refresh_access_token(
                session, settings, raw_refresh_token=new.refresh_token, refresh_key=new.refresh_key,
            )
        assert renewed.refresh_token
        still_open = await _open_logins()
        assert len(still_open) == 3 and still_open > {"app", "skript"}
        assert since is not None and await _web_key_since() == since


@pytest.mark.asyncio
async def test_a_web_login_from_a_downgrade_ends_when_it_is_shown(started_app):
    from nodvard_deck.core import security
    from nodvard_deck.db.session import session_scope
    from nodvard_deck.services import auth as auth_service

    make, _ = started_app
    async with make():
        pass
    cookie = security.generate_opaque_token()
    stored = security.hash_opaque_token(cookie)
    await _add_logins((stored, "web"), ("andere", "web"))

    async with make():
        assert await _open_logins() == {stored, "andere"}
        with pytest.raises(auth_service.InvalidCredentials):
            async with session_scope() as session:
                await auth_service.refresh_access_token(session, config.get_settings(), raw_refresh_token=cookie)
        assert await _open_logins() == {"andere"}
