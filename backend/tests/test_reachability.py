"""Regelmaessige Erreichbarkeitspruefung (`services/reachability.py`, Kern-Job
`host-reachability`).

Geprueft wird unser Teil: Auswahl der Server, TCP-Pruefung gegen einen lokalen Server, Entprellung,
Meldungsregeln (erste Meldung, Wartungsfenster, Nachmeldung), Parallelitaet, Lock, Einstellungen
und Neuplanen. Kein Zugriff auf echte Netze: die Pruefung wird, wo noetig, durch eine Attrappe ersetzt."""

from __future__ import annotations

import asyncio
import errno
import socket
import sqlite3
import struct
import sys
import time
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nodvard_deck.core import demo_seed, metrics_history
from nodvard_deck.core.events import get_event_bus
from nodvard_deck.core.scheduler import get_scheduler_service
from nodvard_deck.db import utcnow
from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
from nodvard_deck.models import (
    AuditEntry,
    ExtensionRecord,
    Host,
    HostCredential,
    JobRun,
    Notification,
)
from nodvard_deck.services import icmp, reachability
from nodvard_deck.services import hosts as hosts_service
from nodvard_deck.services import jobs as jobs_service
from nodvard_deck.services import settings as settings_service
from nodvard_deck.services.icmp import probe as probe_icmp
from nodvard_sdk import Notification as SdkNotification
from nodvard_sdk.capabilities import HostReachabilityProvider, NotificationChannel
from sqlalchemy import select
from window_helpers import window


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    reset_extension_runtime()
    reachability.reset_state()
    collector = metrics_history.MetricsCollector(
        metrics_history.MetricsStore(tmp_path / "metrics.db"),
        interval_s=30, raw_retention_s=86400, rollup_retention_s=30 * 86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    monkeypatch.setattr(icmp, "probe", AsyncMock(return_value=None))
    yield
    collector.store.close()
    reachability.reset_state()
    reset_extension_runtime()


class _Channel:
    channel_id = "test-kanal"
    label = "Test"

    def __init__(self) -> None:
        self.received: list[SdkNotification] = []

    async def send(self, notification: SdkNotification) -> None:
        self.received.append(notification)

    async def test(self):
        raise NotImplementedError


@pytest.fixture
def channel() -> _Channel:
    ch = _Channel()
    get_extension_runtime().capabilities.provide("chan-ext", NotificationChannel, ch)
    return ch


@pytest.fixture
def reach(monkeypatch) -> dict[str, bool]:
    """Adresse -> antwortet (Standard: ja). Ersetzt die echte TCP-Pruefung."""
    answers: dict[str, bool] = {}

    async def fake(address: str, port: int, timeout_s: float = 3.0) -> bool:
        return answers.get(address, True)

    monkeypatch.setattr(reachability, "probe_tcp", fake)
    return answers


async def _host(session, name="pi", address="10.0.0.5", **fields) -> Host:
    host = Host(name=name, display_name=fields.pop("display_name", name.capitalize()), address=address, **fields)
    session.add(host)
    await session.commit()
    return host


async def _credential(session, host: Host, *, kind="ssh_key", port=22) -> None:
    session.add(HostCredential(host_id=host.id, kind=kind, username="root", port=port, secret_id="s", is_default=True))
    await session.commit()


async def _state(session, host: Host) -> Host:
    await session.refresh(host)
    return host


async def _notes(session) -> list[Notification]:
    session.expire_all()
    return list((await session.execute(select(Notification).order_by(Notification.ts))).scalars().all())


_PROXMOX_TEST_URL = "https://192.0.2.1:8006"
_PROXMOX_TEST_ENDPOINT = sha256(_PROXMOX_TEST_URL.encode()).hexdigest()


@pytest.fixture
async def proxmox_connection(db_session, monkeypatch):
    from nodvard_deck.ext.context import CapabilitiesHandle

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions/proxmox/src"))
    from nodvard_deck_ext_proxmox.capabilities import ProxmoxHostProvider

    CapabilitiesHandle(get_extension_runtime(), "proxmox", []).provide(ProxmoxHostProvider(None))
    db_session.add(ExtensionRecord(
        id="proxmox", version="1", api_version="1", state="enabled",
        settings={"connections": [{"name": "pve", "base_url": _PROXMOX_TEST_URL, "token_id": "test"}]},
    ))
    await db_session.commit()
    yield
    for name in list(sys.modules):
        if name == "nodvard_deck_ext_proxmox" or name.startswith("nodvard_deck_ext_proxmox."):
            del sys.modules[name]


def _guest_fields(address: str = "10.0.0.5", *, ref: str = "pve/qemu/node/100") -> dict:
    return {
        "provider_ext_id": "proxmox", "provider_ref": ref, "kind": "vm",
        "host_metadata": {
            "connection": "pve", "reachability_endpoint": _PROXMOX_TEST_ENDPOINT,
            "reachability_address": address, "manual_entry": {"address": address},
        },
    }


# ---------------------------------------------------------------------------
# TCP-Pruefung
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_tcp_true_for_an_open_port():
    async def _handle(reader, writer):
        writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        assert await reachability.probe_tcp("127.0.0.1", port) is True
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_probe_tcp_false_for_a_closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert await reachability.probe_tcp("127.0.0.1", port) is False


@pytest.mark.asyncio
async def test_probe_tcp_false_after_the_timeout(monkeypatch):
    async def _hang(*_a, **_k):
        await asyncio.sleep(30)

    monkeypatch.setattr(asyncio, "open_connection", _hang)
    started = asyncio.get_running_loop().time()
    assert await reachability.probe_tcp("10.255.255.1", 22, timeout_s=0.05) is False
    assert asyncio.get_running_loop().time() - started < 2


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["", "a" * 300, "nicht-aufloesbar.invalid"])
async def test_probe_tcp_false_for_unusable_addresses(address):
    assert await reachability.probe_tcp(address, 22, timeout_s=1.0) is False


# ---------------------------------------------------------------------------
# Welche Server geprueft werden
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_select_targets_takes_manual_hosts_with_the_credential_port(db_session):
    plain = await _host(db_session, "plain", "10.0.0.1")
    custom = await _host(db_session, "custom", "10.0.0.2")
    await _credential(db_session, custom, port=2222)

    targets = {t.host_id: t for t in await reachability.select_targets(db_session)}

    assert targets[plain.id].port == 22  # ohne Zugang gilt der Standard-SSH-Port
    assert (targets[custom.id].address, targets[custom.id].port) == ("10.0.0.2", 2222)


@pytest.mark.asyncio
async def test_select_targets_skips_module_maintained_hosts(db_session):
    manual = await _host(db_session, "manual", "10.0.0.1")
    await _host(db_session, "guest", "10.0.0.2", provider_ext_id="irgendein-modul", provider_ref="vm/100")

    assert [t.host_id for t in await reachability.select_targets(db_session)] == [manual.id]


@pytest.mark.asyncio
async def test_an_extension_can_confirm_and_approve_its_host_address(db_session):
    class Provider:
        def supports_reachability_confirmation(self, host):
            return True

        def reachability_targets(self, hosts, settings):
            return {
                host.id: settings["endpoint"] for host in hosts
                if host.metadata.get("manual_reachability_address") == host.address
            }

    record = ExtensionRecord(
        id="test-provider", version="1", api_version="1", state="enabled", settings={"endpoint": "first"},
    )
    db_session.add(record)
    host = await _host(db_session, provider_ext_id=record.id, provider_ref="machine")
    get_extension_runtime().capabilities.provide(record.id, HostReachabilityProvider, Provider())
    assert await reachability.select_targets(db_session) == []

    await hosts_service.update_host(db_session, host.id, address=host.address, confirm_reachability_address=True)
    target, = await reachability.select_targets(db_session)
    assert target.host_id == host.id and target.endpoint == "first"

    record.state = "disabled"
    await db_session.flush()
    assert await reachability.select_targets(db_session) == []


@pytest.mark.asyncio
async def test_select_targets_skips_demo_hosts(db_session):
    await demo_seed.seed_demo_data(db_session)
    await db_session.commit()
    assert await reachability.select_targets(db_session) == []

    real = await _host(db_session, "echt", "10.0.0.9")
    assert [t.host_id for t in await reachability.select_targets(db_session)] == [real.id]


@pytest.mark.asyncio
async def test_a_demo_host_turned_into_a_real_one_is_checked(db_session):
    await demo_seed.seed_demo_data(db_session)
    await db_session.commit()
    demo = (await db_session.execute(select(Host).where(Host.name == "demo-nas"))).scalar_one()
    demo.address = "10.0.0.77"
    await db_session.commit()

    assert [t.address for t in await reachability.select_targets(db_session)] == ["10.0.0.77"]


@pytest.mark.asyncio
async def test_select_targets_skips_disabled_maintenance_blank_address_and_api_access(db_session):
    await _host(db_session, "aus", "10.0.0.1", enabled=False)
    await _host(db_session, "wartung", "10.0.0.2", status="maintenance")
    await _host(db_session, "leer", "   ")
    api_host = await _host(db_session, "api", "10.0.0.4")
    await _credential(db_session, api_host, kind="api_token", port=8006)
    ok = await _host(db_session, "ok", "10.0.0.5")

    assert [t.host_id for t in await reachability.select_targets(db_session)] == [ok.id]


# ---------------------------------------------------------------------------
# Zustand und Entprellung
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_down_needs_two_failures_in_a_row_and_up_is_immediate(db_session, reach, channel):
    host = await _host(db_session, status="up", last_seen_at=utcnow() - timedelta(hours=1))
    reach["10.0.0.5"] = False

    first = await reachability.run_once()
    assert (await _state(db_session, host)).status == "up"  # ein Aussetzer reicht nicht
    assert first["changed"] == 0 and channel.received == []

    second = await reachability.run_once()
    assert (await _state(db_session, host)).status == "down"
    assert second["changed"] == 1 and second["down"] == 1

    reach["10.0.0.5"] = True
    await reachability.run_once()
    host = await _state(db_session, host)
    assert host.status == "up"  # sofort
    assert host.last_seen_at is not None and utcnow() - host.last_seen_at < timedelta(minutes=1)


@pytest.mark.asyncio
async def test_a_single_failure_between_successes_never_flips_the_state(db_session, reach, channel):
    host = await _host(db_session, status="up")
    for answer in (False, True, False, True, False):
        reach["10.0.0.5"] = answer
        await reachability.run_once()
    assert (await _state(db_session, host)).status == "up"
    assert await _notes(db_session) == []


@pytest.mark.asyncio
async def test_unknown_becomes_up_on_the_first_success_without_a_message(db_session, reach, channel):
    host = await _host(db_session)
    assert host.status == "unknown"
    await reachability.run_once()
    host = await _state(db_session, host)
    assert host.status == "up" and host.last_seen_at is not None
    assert channel.received == []


@pytest.mark.asyncio
async def test_last_seen_is_not_set_on_failure(db_session, reach):
    host = await _host(db_session)
    reach["10.0.0.5"] = False
    await reachability.run_once()
    await reachability.run_once()
    host = await _state(db_session, host)
    assert host.status == "down" and host.last_seen_at is None


@pytest.mark.asyncio
async def test_changing_the_address_restarts_the_failure_count(db_session, reach):
    host = await _host(db_session, status="up")
    reach["10.0.0.5"] = False
    reach["10.0.0.6"] = False
    await reachability.run_once()
    host.address = "10.0.0.6"
    await db_session.commit()
    await reachability.run_once()  # erster Fehlschlag fuer die NEUE Adresse
    assert (await _state(db_session, host)).status == "up"
    await reachability.run_once()
    assert (await _state(db_session, host)).status == "down"


# ---------------------------------------------------------------------------
# Meldungen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_outage_and_recovery_are_reported_once_each(db_session, reach, channel):
    host = await _host(db_session, "pi", "10.0.0.5", display_name="Bastel-Pi", status="up", last_seen_at=utcnow())
    host_id = host.id
    reach["10.0.0.5"] = False
    for _ in range(4):  # der Zustand bleibt "down", gemeldet wird nur der Wechsel
        await reachability.run_once()

    notes = await _notes(db_session)
    assert [n.title for n in notes] == ["Server Bastel-Pi ist nicht erreichbar"]
    assert notes[0].severity == "critical" and notes[0].source_ext_id is None
    assert notes[0].payload["path"] == f"/hosts/{host_id}" and notes[0].payload["host_id"] == host_id
    assert [n.title for n in channel.received] == ["Server Bastel-Pi ist nicht erreichbar"]

    reach["10.0.0.5"] = True
    await reachability.run_once()
    await reachability.run_once()

    notes = await _notes(db_session)
    assert [n.title for n in notes] == ["Server Bastel-Pi ist nicht erreichbar", "Server Bastel-Pi ist wieder erreichbar"]
    assert notes[1].severity == "info" and notes[1].payload["path"] == f"/hosts/{host_id}"
    assert len(channel.received) == 2


@pytest.mark.asyncio
async def test_a_never_seen_server_gets_the_state_but_no_message(db_session, reach, channel):
    host = await _host(db_session, "tippfehler", "10.9.9.9")  # unknown, last_seen_at leer
    reach["10.9.9.9"] = False
    await reachability.run_once()
    await reachability.run_once()
    assert (await _state(db_session, host)).status == "down"
    assert await _notes(db_session) == [] and channel.received == []

    # Wird er spaeter erreichbar, gibt es auch keine "wieder erreichbar"-Meldung (kein gemeldeter Ausfall).
    reach["10.9.9.9"] = True
    await reachability.run_once()
    assert (await _state(db_session, host)).status == "up"
    assert await _notes(db_session) == []


@pytest.mark.asyncio
async def test_unknown_with_an_earlier_sighting_is_reported_when_it_goes_down(db_session, reach, channel):
    await _host(db_session, "alt", "10.0.0.8", last_seen_at=utcnow() - timedelta(days=1))  # unknown, aber schon mal gesehen
    reach["10.0.0.8"] = False
    await reachability.run_once()
    await reachability.run_once()
    assert len(await _notes(db_session)) == 1


@pytest.mark.asyncio
async def test_a_down_state_set_elsewhere_is_not_announced_as_a_recovery(db_session, reach, channel):
    # z. B. durch "Verbindung pruefen" auf "down" gesetzt: wir haben keinen Ausfall gemeldet.
    host = await _host(db_session, status="down", last_seen_at=utcnow() - timedelta(hours=2))
    await reachability.run_once()
    assert (await _state(db_session, host)).status == "up"
    assert await _notes(db_session) == []


@pytest.mark.asyncio
async def test_maintenance_window_mutes_the_message_but_updates_the_state(db_session, reach, channel, window_clock):
    await settings_service.set_global(db_session, "maintenance.windows", [window(minutes_ago=10, duration=120)])
    host = await _host(db_session, status="up", last_seen_at=utcnow())
    host_id = host.id
    reach["10.0.0.5"] = False
    await reachability.run_once()
    await reachability.run_once()

    assert (await _state(db_session, host)).status == "down"  # Zustand stimmt trotzdem
    assert channel.received == []  # kein Push im Fenster ...
    assert len(await _notes(db_session)) == 1  # ... aber der Verlaufseintrag bleibt
    stored = await settings_service.get_global(db_session, reachability.KEY_STATE)
    assert stored == {host_id: {"muted": True}}


@pytest.mark.asyncio
async def test_a_muted_outage_is_announced_once_after_the_window(db_session, reach, channel):
    host = await _host(db_session, "pi", "10.0.0.5", display_name="Pi", status="down", last_seen_at=utcnow())
    await settings_service.set_global(db_session, reachability.KEY_STATE, {host.id: {"muted": True}})
    await db_session.commit()
    reach["10.0.0.5"] = False
    await reachability.run_once()  # kein Fenster mehr (nie eingestellt): Nachmeldung

    assert [n.title for n in channel.received] == ["Server Pi ist nicht erreichbar" + reachability.DOWN_AFTER_WINDOW]
    await reachability.run_once()
    assert len(channel.received) == 1  # nur einmal
    assert await settings_service.get_global(db_session, reachability.KEY_STATE) == {host.id: {"muted": False}}


@pytest.mark.asyncio
async def test_a_muted_outage_stays_quiet_while_the_window_runs(db_session, reach, channel, window_clock):
    await settings_service.set_global(db_session, "maintenance.windows", [window(minutes_ago=10, duration=120)])
    host = await _host(db_session, status="down", last_seen_at=utcnow())
    await settings_service.set_global(db_session, reachability.KEY_STATE, {host.id: {"muted": True}})
    await db_session.commit()
    reach["10.0.0.5"] = False
    await reachability.run_once()
    assert channel.received == [] and await _notes(db_session) == []


@pytest.mark.asyncio
async def test_state_of_deleted_hosts_is_cleaned_up(db_session, reach):
    await _host(db_session)
    await settings_service.set_global(db_session, reachability.KEY_STATE, {"weg": {"muted": False}})
    await db_session.commit()
    await reachability.run_once()
    assert await settings_service.get_global(db_session, reachability.KEY_STATE) == {}


@pytest.mark.asyncio
async def test_status_changes_are_published_on_the_event_bus(db_session, reach):
    seen = []

    async def _collect(event):
        seen.append(event)

    bus = get_event_bus()
    bus.subscribe("host.*", _collect)
    try:
        host = await _host(db_session)
        await reachability.run_once()  # unknown -> up
        await reachability.run_once()  # keine Aenderung, kein Ereignis
    finally:
        bus.unsubscribe("host.*", _collect)
    assert [(e.name, e.payload) for e in seen] == [
        ("host.status_changed", {"host_id": host.id, "status": "up", "previous": "unknown"})
    ]


@pytest.mark.asyncio
async def test_module_maintained_and_demo_hosts_keep_their_state(db_session, reach, channel):
    guest = await _host(db_session, "guest", "10.0.0.2", status="up", provider_ext_id="irgendein-modul", provider_ref="vm/1")
    reach["10.0.0.2"] = False
    for _ in range(3):
        await reachability.run_once()
    assert (await _state(db_session, guest)).status == "up"
    assert channel.received == []


@pytest.mark.asyncio
async def test_demo_hosts_keep_the_state_they_were_created_with(db_session, monkeypatch, channel):
    async def never(*_a, **_k):
        raise AssertionError("Beispiel-Server duerfen nicht geprueft werden")

    monkeypatch.setattr(reachability, "probe_tcp", never)
    await demo_seed.seed_demo_data(db_session)
    await db_session.commit()
    before = {h.name: h.status for h in (await db_session.execute(select(Host))).scalars()}
    for _ in range(3):
        result = await reachability.run_once()
    assert result["of"] == 0
    db_session.expire_all()
    assert {h.name: h.status for h in (await db_session.execute(select(Host))).scalars()} == before


# ---------------------------------------------------------------------------
# Parallelitaet, Lock, Zeitgrenze
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_at_most_ten_probes_run_at_the_same_time(db_session, monkeypatch):
    for i in range(25):
        db_session.add(Host(name=f"h{i:02d}", display_name=f"H{i}", address=f"10.1.0.{i + 1}"))
    await db_session.commit()
    running = peak = 0

    async def slow(address: str, port: int, timeout_s: float = 3.0) -> bool:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return True

    monkeypatch.setattr(reachability, "probe_tcp", slow)
    result = await reachability.run_once()
    assert result["checked"] == 25
    assert 1 < peak <= reachability.MAX_PARALLEL


@pytest.mark.asyncio
async def test_a_second_run_is_skipped_while_one_is_running(db_session, monkeypatch):
    await _host(db_session)
    gate = asyncio.Event()
    started = asyncio.Event()

    async def blocked(address: str, port: int, timeout_s: float = 3.0) -> bool:
        started.set()
        await gate.wait()
        return True

    monkeypatch.setattr(reachability, "probe_tcp", blocked)
    first = asyncio.create_task(reachability.run_once())
    await started.wait()

    assert await reachability.run_once() == {"skipped": True}

    gate.set()
    assert (await first)["checked"] == 1
    assert (await reachability.run_once()).get("skipped") is None  # danach laeuft es wieder


@pytest.mark.asyncio
async def test_probing_never_waits_longer_than_the_budget():
    async def forever(*_a, **_k):
        await asyncio.sleep(30)

    original = reachability.probe_tcp
    reachability.probe_tcp = forever  # type: ignore[assignment]
    try:
        targets = [reachability.Target("h1", "H1", "10.0.0.1", 22)]
        started = asyncio.get_running_loop().time()
        assert await reachability._probe_all(targets, budget_s=0.05) == {}
        assert asyncio.get_running_loop().time() - started < 2
    finally:
        reachability.probe_tcp = original  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_an_unanswered_probe_counts_as_neither_up_nor_down(db_session, monkeypatch):
    host = await _host(db_session, status="up")

    async def forever(*_a, **_k):
        await asyncio.sleep(30)

    async def quick_budget(targets, budget_s):
        return await original(targets, 0.05)

    original = reachability._probe_all
    monkeypatch.setattr(reachability, "probe_tcp", forever)
    monkeypatch.setattr(reachability, "_probe_all", quick_budget)
    for _ in range(3):
        result = await reachability.run_once()
    assert result["checked"] == 0
    assert (await _state(db_session, host)).status == "up"


# ---------------------------------------------------------------------------
# Kern-Job, Einstellungen
# ---------------------------------------------------------------------------


def test_cron_for_the_interval():
    assert reachability.cron_for(1) == "*/1 * * * *"
    assert reachability.cron_for(2) == "*/2 * * * *"
    assert reachability.cron_for(45) == "*/45 * * * *"
    assert reachability.cron_for(60) == "0 * * * *"


@pytest.mark.asyncio
async def test_sync_job_creates_the_core_job_with_defaults(db_session):
    await reachability.sync_job()
    job = await jobs_service.get_job_by_key(db_session, ext_id=None, ext_job_key=reachability.JOB_KEY)
    assert job is not None and job.kind == "core"
    assert job.enabled is True and job.schedule == "*/2 * * * *"
    assert get_scheduler_service()._scheduler.get_job(job.id) is not None
    assert get_extension_runtime().scheduler.get("__core__", reachability.JOB_KEY) is not None


@pytest.mark.asyncio
async def test_unusable_stored_values_fall_back_to_the_defaults(db_session):
    await settings_service.set_global(db_session, reachability.KEY_ENABLED, "ja")
    await settings_service.set_global(db_session, reachability.KEY_INTERVAL, 999)
    config = await reachability.load_config(db_session)
    assert (config.enabled, config.interval_minutes) == (True, 2)


async def _owner_token(client) -> dict:
    await client.post(
        "/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"}
    )
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.asyncio
async def test_settings_list_shows_the_defaults(client):
    headers = await _owner_token(client)
    rows = {r["key"]: r["value"] for r in (await client.get("/api/v1/settings", headers=headers)).json()}
    assert rows["hosts.reachability.enabled"] is True
    assert rows["hosts.reachability.interval_minutes"] == 2
    assert "hosts.reachability.state" not in rows  # interner Merker


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -1, 61, 1000, 2.5, "5", None, True, [2]])
async def test_interval_rejects_invalid_values_with_422(client, value):
    headers = await _owner_token(client)
    r = await client.put("/api/v1/settings/hosts.reachability.interval_minutes", json={"value": value}, headers=headers)
    assert r.status_code == 422
    rows = {x["key"]: x["value"] for x in (await client.get("/api/v1/settings", headers=headers)).json()}
    assert rows["hosts.reachability.interval_minutes"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["true", 1, 0, None, "an"])
async def test_enabled_rejects_non_booleans_with_422(client, value):
    headers = await _owner_token(client)
    r = await client.put("/api/v1/settings/hosts.reachability.enabled", json={"value": value}, headers=headers)
    assert r.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [1, 2, 30, 60])
async def test_interval_accepts_the_whole_range(client, value):
    headers = await _owner_token(client)
    r = await client.put("/api/v1/settings/hosts.reachability.interval_minutes", json={"value": value}, headers=headers)
    assert r.status_code == 200 and r.json()["value"] == value


@pytest.mark.asyncio
async def test_changing_the_interval_reschedules_the_job(client, db_session):
    headers = await _owner_token(client)
    get_scheduler_service().start()  # laeuft der Scheduler nicht, merkt er sich "ersetzen" erst beim Start
    await reachability.sync_job()
    job = await jobs_service.get_job_by_key(db_session, ext_id=None, ext_job_key=reachability.JOB_KEY)
    scheduler = get_scheduler_service()._scheduler
    before = str(scheduler.get_job(job.id).trigger)

    r = await client.put("/api/v1/settings/hosts.reachability.interval_minutes", json={"value": 7}, headers=headers)
    assert r.status_code == 200

    await db_session.refresh(job)
    assert job.schedule == "*/7 * * * *" and job.enabled is True
    assert job.next_run_at is not None
    assert str(scheduler.get_job(job.id).trigger) != before
    assert "7" in str(scheduler.get_job(job.id).trigger)


@pytest.mark.asyncio
async def test_switching_it_off_and_on_unschedules_and_reschedules(client, db_session):
    headers = await _owner_token(client)
    get_scheduler_service().start()
    await reachability.sync_job()
    job = await jobs_service.get_job_by_key(db_session, ext_id=None, ext_job_key=reachability.JOB_KEY)
    scheduler = get_scheduler_service()._scheduler

    assert (await client.put("/api/v1/settings/hosts.reachability.enabled", json={"value": False}, headers=headers)).status_code == 200
    await db_session.refresh(job)
    assert job.enabled is False and job.next_run_at is None
    assert scheduler.get_job(job.id) is None

    assert (await client.put("/api/v1/settings/hosts.reachability.enabled", json={"value": True}, headers=headers)).status_code == 200
    await db_session.refresh(job)
    assert job.enabled is True and scheduler.get_job(job.id) is not None


@pytest.mark.asyncio
async def test_setting_changes_are_audited(client, db_session):
    headers = await _owner_token(client)
    await client.put("/api/v1/settings/hosts.reachability.interval_minutes", json={"value": 10}, headers=headers)
    await client.put("/api/v1/settings/hosts.reachability.enabled", json={"value": False}, headers=headers)

    db_session.expire_all()
    rows = (await db_session.execute(select(AuditEntry).where(AuditEntry.action == "system.settings.changed"))).scalars().all()
    by_key = {r.target_id: r.detail for r in rows}
    assert by_key["hosts.reachability.interval_minutes"]["old"] == 2 and by_key["hosts.reachability.interval_minutes"]["new"] == 10
    assert by_key["hosts.reachability.enabled"]["old"] is True and by_key["hosts.reachability.enabled"]["new"] is False


@pytest.mark.asyncio
async def test_settings_need_the_settings_permission(client):
    r = await client.put("/api/v1/settings/hosts.reachability.enabled", json={"value": False})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_the_jobs_api_leaves_the_switch_to_the_setting(client, db_session):
    headers = await _owner_token(client)
    await reachability.sync_job()
    job = await jobs_service.get_job_by_key(db_session, ext_id=None, ext_job_key=reachability.JOB_KEY)
    for call in (
        client.patch(f"/api/v1/jobs/{job.id}", json={"enabled": False}, headers=headers),
        client.delete(f"/api/v1/jobs/{job.id}", headers=headers),
    ):
        r = await call
        assert r.status_code == 409 and "Server & Zugänge" in r.json()["detail"]


# ---------------------------------------------------------------------------
# Protokoll aufraeumen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prune_runs_removes_only_old_finished_runs(db_session):
    job = await jobs_service.upsert_job(
        db_session, ext_id=None, ext_job_key="x", name="X", kind="core", schedule="* * * * *", params={}, enabled=True,
    )
    old = utcnow() - timedelta(days=3)
    db_session.add_all([
        JobRun(job_id=job.id, trigger="schedule", status="succeeded", started_at=old, output_ref="/a/alt.log"),
        JobRun(job_id=job.id, trigger="schedule", status="running", started_at=old),
        JobRun(job_id=job.id, trigger="schedule", status="succeeded", started_at=utcnow()),
    ])
    await db_session.commit()

    refs = await jobs_service.prune_runs(db_session, job_id=job.id, older_than=utcnow() - timedelta(days=1))
    await db_session.commit()

    assert refs == ["/a/alt.log"]
    left = (await db_session.execute(select(JobRun.status))).scalars().all()
    assert sorted(left) == ["running", "succeeded"]


@pytest.mark.asyncio
async def test_the_job_handler_prunes_its_own_old_runs_and_logs(db_session, tmp_path, reach):
    runs_dir = tmp_path / "runs"
    get_scheduler_service().configure(runs_dir)
    await reachability.sync_job()
    job = await jobs_service.get_job_by_key(db_session, ext_id=None, ext_job_key=reachability.JOB_KEY)
    log = Path(runs_dir / "alt.log")
    log.write_text("alt", encoding="utf-8")
    db_session.add(JobRun(
        job_id=job.id, trigger="schedule", status="succeeded", started_at=utcnow() - timedelta(days=2), output_ref=str(log),
    ))
    await db_session.commit()

    await reachability._job_handler()

    assert not log.exists()
    assert (await db_session.execute(select(JobRun))).scalars().all() == []


@pytest.mark.asyncio
async def test_pruning_skips_unusable_paths_and_never_leaves_runs_dir(db_session, tmp_path, reach):
    runs_dir = tmp_path / "runs"
    get_scheduler_service().configure(runs_dir)
    await reachability.sync_job()
    job = await jobs_service.get_job_by_key(db_session, ext_id=None, ext_job_key=reachability.JOB_KEY)
    outside = tmp_path / "draussen.log"
    outside.write_text("bleibt", encoding="utf-8")
    log = runs_dir / "alt.log"
    log.write_text("alt", encoding="utf-8")
    old = utcnow() - timedelta(days=2)
    for ref in (str(runs_dir / "a\x00b.log"), str(runs_dir / ".." / "draussen.log"), str(log)):
        db_session.add(JobRun(job_id=job.id, trigger="schedule", status="succeeded", started_at=old, output_ref=ref))
    await db_session.commit()

    await reachability._prune_own_runs()

    assert not log.exists() and outside.read_text(encoding="utf-8") == "bleibt"


@pytest.mark.asyncio
@pytest.mark.parametrize("port_reached", [True, False], ids=["ping-blocked", "total-outage"])
async def test_manual_server_uses_port_outage_alerts(db_session, reach, channel, port_reached):
    host = await _host(db_session, status="up")
    reach[host.address] = port_reached
    icmp.probe.return_value = 100.0
    for _ in range(3):
        await reachability.run_once()

    expected = [] if port_reached else ["host.down"]
    assert [n.payload["notification_type"] for n in await _notes(db_session)] == expected
    assert [n.payload["notification_type"] for n in channel.received] == expected
    assert (await _state(db_session, host)).status == ("up" if port_reached else "down")

    reach[host.address] = True
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    if not port_reached:
        expected.append("host.up")
    assert [n.payload["notification_type"] for n in await _notes(db_session)] == expected
    assert [n.payload["notification_type"] for n in channel.received] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("loss", "kind", "severity", "guest"), [
    (33.3, "packet_loss", "warning", False),
    (33.3, "packet_loss", "warning", True),
    (100.0, "ping_down", "critical", True),
])
async def test_ping_alarm_and_recovery_survive_restarts(
    db_session, reach, channel, proxmox_connection, loss, kind, severity, guest,
):
    fields = _guest_fields() if guest else {}
    host = await _host(db_session, status="up", **fields)
    icmp.probe.return_value = loss
    await reachability.run_once()
    assert await _notes(db_session) == []
    reachability.reset_state()
    await reachability.run_once()
    notes = await _notes(db_session)
    assert [(n.payload["notification_type"], n.severity) for n in notes] == [(f"host.{kind}", severity)]
    assert len(channel.received) == 1
    assert (await _state(db_session, host)).status == "up"
    reachability.reset_state()
    await reachability.run_once()
    await reachability.run_once()
    assert len(await _notes(db_session)) == 1
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    notes = await _notes(db_session)
    recovery = "packet_loss_up" if kind == "packet_loss" else "ping_up"
    assert notes[-1].payload["notification_type"] == f"host.{recovery}"
    assert notes[-1].severity == "info"
    assert notes[0].correlation_id == notes[1].correlation_id
    reachability.reset_state()
    await reachability.run_once()
    assert len(await _notes(db_session)) == len(channel.received) == 2


@pytest.fixture
async def named_node(db_session, proxmox_connection, monkeypatch):
    name = "pve.example.test"
    record = await db_session.get(ExtensionRecord, "proxmox")
    record.settings = {"connections": [{"name": "pve", "base_url": f"https://{name}:8006", "token_id": "test"}]}
    await _host(
        db_session, name="pve-pve-node", address=name, status="up", kind="hypervisor",
        provider_ext_id="proxmox", provider_ref="pve/node/node",
        host_metadata={"connection": "pve", "node": "node", "reachability_address": name},
    )

    async def resolve(address, port, *, type):
        assert address == name
        return [(socket.AF_INET, type, 0, "", (ip, 0)) for ip in ("192.0.2.1", "192.0.2.2")]

    monkeypatch.setattr(icmp, "probe", probe_icmp)
    monkeypatch.setattr(icmp.sys, "platform", "linux")
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)


@pytest.mark.asyncio
@pytest.mark.parametrize("other_loss,expected", [(0.0, []), (100.0, ["host.ping_down"])], ids=["answers", "silent"])
async def test_name_with_a_silent_first_address_alarms_only_if_all_are_silent(
    db_session, reach, channel, named_node, monkeypatch, other_loss, expected,
):
    losses = {"192.0.2.1": 100.0, "192.0.2.2": other_loss}
    monkeypatch.setattr(icmp, "_datagram", AsyncMock(side_effect=lambda _family, endpoint: losses[endpoint[0]]))
    for _ in range(2):
        await reachability.run_once()
    assert [n.payload["notification_type"] for n in await _notes(db_session)] == expected


@pytest.mark.asyncio
async def test_reply_before_send_error_keeps_the_host_up_without_loss(
    db_session, reach, channel, named_node, monkeypatch,
):
    loop = asyncio.get_running_loop()
    packets = {}

    async def connect(sock, endpoint):
        sock.address = endpoint[0]

    async def send(sock, packet):
        if sock.address == "192.0.2.2" and sock in packets:
            raise PermissionError(errno.EPERM, "EPERM")
        packets[sock] = packet

    async def receive(sock, size):
        if sock.address == "192.0.2.1":
            raise TimeoutError
        return struct.pack("!BBHHH", 0, 0, 0, 123, 0) + packets[sock][8:]

    monkeypatch.setattr(icmp.socket, "socket", lambda *_: MagicMock())
    monkeypatch.setattr(loop, "sock_connect", connect)
    monkeypatch.setattr(loop, "sock_sendall", send)
    monkeypatch.setattr(loop, "sock_recv", receive)
    for _ in range(2):
        await reachability.run_once()
    assert await _notes(db_session) == []
    assert channel.received == []
    host_id = await db_session.scalar(select(Host.id).where(Host.name == "pve-pve-node"))
    data = metrics_history.get_metrics_collector().store.latest(
        [host_id], int(utcnow().timestamp()), max_age_s=600, metrics=("ping_loss_percent", "ping_down_percent"),
    )[host_id]
    assert data["ping_loss_percent"][1] == 0.0
    assert data["ping_down_percent"][1] == 0.0


@pytest.mark.asyncio
async def test_loss_and_outage_have_separate_recoveries(db_session, reach, channel, proxmox_connection):
    await _host(db_session, status="up", **_guest_fields())
    for loss in (33.3, 33.3, 100.0, 100.0, 33.3, 0.0):
        icmp.probe.return_value = loss
        await reachability.run_once()
    notes = await _notes(db_session)
    assert [n.payload["notification_type"] for n in notes] == [
        "host.packet_loss", "host.ping_down", "host.ping_up", "host.packet_loss_up",
    ]
    assert [n.severity for n in notes] == ["warning", "critical", "info", "info"]


@pytest.mark.asyncio
async def test_total_outage_breaks_a_partial_loss_streak(db_session, reach, channel):
    await _host(db_session)
    for loss in (33.3, 100.0, 33.3):
        icmp.probe.return_value = loss
        await reachability.run_once()
    assert await _notes(db_session) == []
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in await _notes(db_session)] == ["host.packet_loss"]


@pytest.mark.asyncio
async def test_ping_and_fallback_alarms_require_their_own_recovery(db_session, reach, channel, proxmox_connection):
    host = await _host(db_session, status="up", **_guest_fields())
    await _credential(db_session, host)
    address = host.address
    icmp.probe.return_value = 100.0
    for _ in range(2):
        await reachability.run_once()
    icmp.probe.return_value = None
    await reachability.run_once()
    assert [n.severity for n in await _notes(db_session)] == ["critical"]

    reach[address] = False
    for _ in range(2):
        await reachability.run_once()
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    ping_down, port_down, ping_up = await _notes(db_session)
    assert ping_up.correlation_id == ping_down.correlation_id != port_down.correlation_id

    port_alarm_id = port_down.correlation_id
    reach[address] = True
    await reachability.run_once()
    notes = await _notes(db_session)
    assert [n.severity for n in notes] == ["critical", "critical", "info", "info"]
    assert notes[-1].correlation_id == port_alarm_id


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", [33.3, 100.0])
async def test_ping_window_keeps_history_and_announces_once_afterwards(
    db_session, reach, channel, window_clock, loss, proxmox_connection,
):
    await _host(db_session, status="up", **(_guest_fields() if loss == 100 else {}))
    await settings_service.set_global(db_session, "maintenance.windows", [window(minutes_ago=10, duration=120)])
    await db_session.commit()
    icmp.probe.return_value = loss
    await reachability.run_once()
    await reachability.run_once()
    assert len(await _notes(db_session)) == 1 and channel.received == []
    reachability.reset_state()
    await reachability.run_once()
    assert len(await _notes(db_session)) == 1
    await settings_service.set_global(db_session, "maintenance.windows", [])
    await db_session.commit()
    await reachability.run_once()
    reachability.reset_state()
    await reachability.run_once()
    assert len(await _notes(db_session)) == 2 and len(channel.received) == 1
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    assert len(channel.received) == 2 and channel.received[-1].severity.value == "info"


@pytest.mark.asyncio
async def test_ping_recovery_in_window_stays_quiet_after_window(
    db_session, reach, channel, window_clock, proxmox_connection,
):
    await _host(db_session, status="up", **_guest_fields())
    await settings_service.set_global(db_session, "maintenance.windows", [window(minutes_ago=10, duration=120)])
    await db_session.commit()
    icmp.probe.return_value = 100.0
    await reachability.run_once()
    await reachability.run_once()
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    assert [n.severity for n in await _notes(db_session)] == ["critical", "info"]
    assert channel.received == []
    await settings_service.set_global(db_session, "maintenance.windows", [])
    await db_session.commit()
    reachability.reset_state()
    await reachability.run_once()
    assert len(await _notes(db_session)) == 2 and channel.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("signal", "next_loss", "next_port", "in_window", "recovered"),
    [
        ("ping_down", 100.0, False, False, False),
        ("ping_down", 0.0, True, True, False),
        ("ping_down", 0.0, True, False, True),
        ("port_down", 0.0, True, False, True),
        ("port_down", 0.0, False, False, False),
        ("loss", 100.0, False, False, False),
    ],
)
async def test_interrupted_recovery_requires_current_evidence_and_respects_maintenance(
    db_session, reach, channel, window_clock, monkeypatch, proxmox_connection,
    signal, next_loss, next_port, in_window, recovered,
):
    host = await _host(db_session, **_guest_fields())
    await _credential(db_session, host)
    address = host.address
    outage = {"ping_down": 100.0, "port_down": None, "loss": 33.3}[signal]
    recovery = None if signal == "port_down" else 0.0
    kind = "packet_loss" if signal == "loss" else "ping_down"
    recovery_kind = "packet_loss_up" if signal == "loss" else "ping_up"
    if in_window:
        await settings_service.set_global(db_session, "maintenance.windows", [window(minutes_ago=10, duration=120)])
        await db_session.commit()
    reach[address] = False
    icmp.probe.return_value = outage
    await reachability.run_once()
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in channel.received] == ([] if in_window else [f"host.{kind}"])

    async def cancel_before_dispatch(delivery):
        raise asyncio.CancelledError

    reach[address] = True
    icmp.probe.return_value = recovery
    with monkeypatch.context() as patch:
        patch.setattr(reachability, "_dispatch_probe_notification", cancel_before_dispatch)
        with pytest.raises(asyncio.CancelledError):
            await reachability.run_once()
    notes = await _notes(db_session)
    assert [n.payload["notification_type"] for n in notes] == [f"host.{kind}", f"host.{recovery_kind}"]
    if in_window:
        await settings_service.set_global(db_session, "maintenance.windows", [])
        await db_session.commit()

    reachability.reset_state()
    reach[address] = next_port
    icmp.probe.return_value = next_loss
    await reachability.run_once()
    expected = [] if in_window else [f"host.{kind}"]
    if recovered:
        expected.append(f"host.{recovery_kind}")
    assert [n.payload["notification_type"] for n in channel.received] == expected
    assert [n.payload["notification_type"] for n in await _notes(db_session)] == [
        f"host.{kind}", f"host.{recovery_kind}",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [True, False], ids=["job-abort", "window-start"])
async def test_waiting_ping_push_follows_delivery_and_maintenance(
    db_session, reach, window_clock, monkeypatch, proxmox_connection, interrupt,
):
    server = await _host(db_session, name="server", status="up")
    guest = await _host(db_session, name="gast", address="192.0.2.10", status="up", **_guest_fields("192.0.2.10"))
    reach[server.address] = False
    icmp.probe.return_value = 100.0
    channel = _Channel()
    port_push = asyncio.Event()

    async def send(notification):
        if notification.payload["notification_type"] == "host.down":
            port_push.set()
            if interrupt:
                await asyncio.Future()
            await settings_service.set_global(db_session, "maintenance.windows", [window(
                minutes_ago=10, duration=120, host_ids=[guest.id],
            )])
            await db_session.commit()
        channel.received.append(notification)

    monkeypatch.setattr(channel, "send", send)
    get_extension_runtime().capabilities.provide("chan-ext", NotificationChannel, channel)
    await reachability.run_once()
    job = asyncio.create_task(reachability.run_once())
    if interrupt:
        await asyncio.wait_for(port_push.wait(), timeout=3)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    else:
        await job
        assert [n.payload["notification_type"] for n in channel.received] == ["host.down"]
        await settings_service.set_global(db_session, "maintenance.windows", [])
        await db_session.commit()
    reachability.reset_state()
    await reachability.run_once()
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in channel.received].count("host.ping_down") == 1
    notes = await _notes(db_session)
    assert [n.payload["notification_type"] for n in notes].count("host.ping_down") == (1 if interrupt else 2)


@pytest.mark.asyncio
async def test_stopped_guest_keeps_its_open_ping_alarm(db_session, reach, channel, proxmox_connection):
    guest = await _host(db_session, status="up", **_guest_fields())
    icmp.probe.return_value = 100.0
    await reachability.run_once()
    await reachability.run_once()
    await db_session.refresh(guest)
    guest.host_metadata = {**guest.host_metadata, "power_state": "stopped"}
    await db_session.commit()
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in channel.received] == ["host.ping_down"]

    guest.host_metadata = {**guest.host_metadata, "power_state": "running"}
    await db_session.commit()
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in channel.received] == ["host.ping_down", "host.ping_up"]


@pytest.mark.asyncio
async def test_guest_recovers_from_a_saved_proxmox_ping_alarm(db_session, reach, channel, proxmox_connection):
    guest = await _host(db_session, status="up", **_guest_fields())
    await settings_service.set_global(db_session, reachability.KEY_PING_STATE, {
        guest.id: {
            "address": guest.address, "proxmox_endpoint": _PROXMOX_TEST_ENDPOINT,
            "ping_down": {"active": True, "muted": False, "streak": 2},
        },
    })
    await db_session.commit()
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in channel.received] == ["host.ping_up"]


@pytest.mark.asyncio
async def test_disabling_host_breaks_its_loss_streak(db_session, reach, channel):
    host = await _host(db_session, status="up")
    icmp.probe.return_value = 33.3
    await reachability.run_once()
    host.enabled = False
    await db_session.commit()
    await reachability.run_once()
    host.enabled = True
    await db_session.commit()
    await reachability.run_once()
    assert channel.received == []
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in channel.received] == ["host.packet_loss"]


@pytest.mark.asyncio
async def test_ping_samples_keep_loss_outage_and_port_separate(db_session, reach, monkeypatch):
    host = await _host(db_session, status="up")
    start = utcnow().replace(microsecond=0)
    for index, loss in enumerate((33.3, 100.0, None)):
        monkeypatch.setattr(reachability, "utcnow", lambda i=index: start + timedelta(seconds=30 * i))
        icmp.probe.return_value = loss
        await reachability.run_once()
    data = metrics_history.get_metrics_collector().store.query(
        host.id, "1h", int(start.timestamp()) + 90, interval_s=30, raw_retention_s=86400,
    )
    assert [v for v in data["series"]["ping_loss_percent"] if v is not None] == [33.3, 100.0]
    assert [v for v in data["series"]["ping_down_percent"] if v is not None] == [0.0, 100.0]
    assert [v for v in data["series"]["port_down_percent"] if v is not None] == [0.0, 0.0, 0.0]
    assert [v for v in data["series"]["ping_available"] if v is not None] == [1.0, 1.0, 0.0]


@pytest.mark.asyncio
async def test_guest_falls_back_to_port_without_changing_provider_status(db_session, reach, channel, proxmox_connection):
    host = await _host(db_session, status="up", **_guest_fields())
    await _credential(db_session, host, port=2222)
    address = host.address
    reach[address] = False
    await reachability.run_once()
    await reachability.run_once()
    assert (await _state(db_session, host)).status == "up"
    notes = await _notes(db_session)
    assert len(notes) == 1 and f"{address}:2222" in notes[0].body
    reachability.reset_state()
    await reachability.run_once()
    assert len(await _notes(db_session)) == 1
    reach[address] = True
    await reachability.run_once()
    assert [n.severity for n in await _notes(db_session)] == ["critical", "info"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ping_enabled", [True, False])
async def test_guest_without_ssh_has_no_port_fallback(
    db_session, channel, proxmox_connection, monkeypatch, ping_enabled,
):
    host = await _host(db_session, status="up", **_guest_fields())
    port_probe = AsyncMock(return_value=False)
    monkeypatch.setattr(reachability, "probe_tcp", port_probe)
    await settings_service.set_global(db_session, reachability.KEY_PING_ENABLED, ping_enabled)
    await db_session.commit()
    await reachability.run_once()
    await reachability.run_once()
    assert await _notes(db_session) == []
    port_probe.assert_not_awaited()
    assert (await _state(db_session, host)).status == "up"
    assert icmp.probe.await_count == (2 if ping_enabled else 0)


@pytest.mark.asyncio
async def test_ping_target_marker_must_match_the_actual_address(db_session, proxmox_connection):
    valid = await _host(db_session, "vm", "10.0.0.1", **_guest_fields("10.0.0.1"))
    await _host(db_session, "platzhalter", "10.0.0.2", kind="vm", provider_ext_id="proxmox", provider_ref="vm/2")
    await _host(db_session, "alt", "10.0.0.3", **_guest_fields("10.0.0.9", ref="pve/lxc/node/3"))
    assert [t.host_id for t in await reachability.select_targets(db_session)] == [valid.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    None,
    {"name": ["pve"], "base_url": "https://192.0.2.2", "token_id": "test"},
    {"name": "kaputt", "base_url": "https://\ud800.example", "token_id": "test"},
])
async def test_invalid_stored_connection_does_not_stop_probes(db_session, reach, proxmox_connection, invalid):
    record = await db_session.get(ExtensionRecord, "proxmox")
    record.settings = {"connections": [invalid, *record.settings["connections"]]}
    manual = await _host(db_session)
    guest = await _host(db_session, name="vm", address="192.0.2.10", **_guest_fields("192.0.2.10"))
    result = await reachability.run_once()
    assert result["checked"] == 1
    assert (await _state(db_session, manual)).status == "up"
    assert {call.args[0] for call in icmp.probe.await_args_list} == {manual.address, guest.address}


@pytest.mark.asyncio
async def test_ping_alarm_retries_when_notification_cannot_be_saved(
    db_session, reach, channel, monkeypatch, proxmox_connection,
):
    host = await _host(db_session, status="up", **_guest_fields())
    host_id = host.id
    icmp.probe.return_value = 100.0
    await reachability.run_once()
    get_global = settings_service.get_global

    async def fail_preparing_notification(session, key, *args):
        if key == "notifications.push_types":
            raise OSError("Meldung konnte nicht gespeichert werden")
        return await get_global(session, key, *args)

    with monkeypatch.context() as patch:
        patch.setattr(settings_service, "get_global", fail_preparing_notification)
        await reachability.run_once()

    assert await _notes(db_session) == [] and channel.received == []
    await reachability.run_once()
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    assert [row.payload["notification_type"] for row in await _notes(db_session)] == [
        "host.ping_down", "host.ping_up",
    ]
    assert [notice.payload["host_id"] for notice in channel.received] == [host_id, host_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["vm", "lxc"])
@pytest.mark.parametrize("already_entered", [False, True])
async def test_guest_probe_requires_manually_set_and_verified_address(
    client, db_session, proxmox_connection, kind, already_entered,
):
    from nodvard_deck.ext.context import HostsHandle, _PermissionChecker
    from nodvard_sdk import DiscoveredHost

    discovery = HostsHandle(_PermissionChecker("proxmox", ["hosts.write"]), "proxmox")
    placeholder = "192.0.2.1"
    address = "192.0.2.10"

    def guest_at(address, verified=False):
        return DiscoveredHost(
            provider_ref=f"pve/{'qemu' if kind == 'vm' else 'lxc'}/node/100", name="gast", kind=kind,
            address=address, address_verified=verified,
            metadata={
                "connection": "pve", "reachability_endpoint": _PROXMOX_TEST_ENDPOINT,
                "reachability_address": address if verified else None,
            },
        )

    (guest,) = await discovery.upsert_discovered([guest_at(address if already_entered else placeholder)])
    headers = await _owner_token(client)
    endpoint = f"/api/v1/hosts/{guest.id}"
    response = await client.patch(endpoint, headers=headers, json={"address": address})
    assert response.status_code == 200, response.text
    assert response.json()["address"] == address
    await db_session.commit()
    assert await reachability.select_targets(db_session) == []

    await discovery.upsert_discovered([guest_at(address, verified=True)])
    if already_entered:
        assert await reachability.select_targets(db_session) == []
        response = await client.patch(
            endpoint, headers=headers, json={"address": address, "confirm_reachability_address": True},
        )
        assert response.status_code == 200, response.text
    targets = await reachability.select_targets(db_session)
    assert [(target.host_id, target.address) for target in targets] == [(guest.id, address)]
    changes = (await db_session.execute(select(AuditEntry).where(
        AuditEntry.action == "host.updated", AuditEntry.target_id == guest.id,
    ))).scalars().all()
    assert len(changes) == 1
    assert changes[0].detail["changed"]["manual_reachability_address"] == {"from": None, "to": address}

    response = await client.patch(
        endpoint, headers=headers, json={"address": address, "confirm_reachability_address": True},
    )
    assert response.status_code == 200, response.text
    changes = (await db_session.execute(select(AuditEntry).where(
        AuditEntry.action == "host.updated", AuditEntry.target_id == guest.id,
    ))).scalars().all()
    assert len(changes) == 2
    assert any(row.detail.get("confirmed_reachability_address") == address and not row.detail["changed"] for row in changes)

    changed = "192.0.2.20"
    await discovery.upsert_discovered([guest_at(changed, verified=True)])
    assert (await client.get(endpoint, headers=headers)).json()["address"] == changed
    assert await reachability.select_targets(db_session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("old_kind", "new_kind", "status"), [("server", "vm", 200), ("vm", "server", 400)])
async def test_confirmation_uses_the_patched_host_kind(client, db_session, proxmox_connection, old_kind, new_kind, status):
    fields = _guest_fields()
    fields["kind"] = old_kind
    fields["host_metadata"].pop("manual_entry")
    guest = await _host(db_session, **fields)
    await db_session.refresh(guest, ["tags", "credentials"])
    address = guest.address
    response = await client.patch(
        f"/api/v1/hosts/{guest.id}", headers=await _owner_token(client),
        json={"address": address, "kind": new_kind, "confirm_reachability_address": True},
    )
    assert response.status_code == status, response.text
    await db_session.refresh(guest)
    assert guest.kind == (new_kind if status == 200 else old_kind)
    assert guest.host_metadata.get(hosts_service.MANUAL_REACHABILITY_ADDRESS_KEY) == (
        address if status == 200 else None
    )


@pytest.mark.asyncio
async def test_confirmation_reports_an_unavailable_guest_provider(client, db_session):
    guest = await _host(db_session, kind="vm", provider_ext_id="proxmox", provider_ref="pve/qemu/node/100")
    db_session.add(ExtensionRecord(id="proxmox", version="1", api_version="1", state="disabled", settings={}))
    await db_session.commit()
    await db_session.refresh(guest, ["tags", "credentials"])
    headers = await _owner_token(client)
    url = f"/api/v1/hosts/{guest.id}"
    response = await client.patch(url, headers=headers, json={
        "address": guest.address, "confirm_reachability_address": True, "display_name": "Neuer Name",
    })
    assert response.status_code == 400
    assert "Adresse" in response.json()["detail"]
    await db_session.refresh(guest)
    assert guest.display_name == "Pi"
    assert not (guest.host_metadata or {}).get(hosts_service.MANUAL_REACHABILITY_ADDRESS_KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize(("old_hostname", "legacy"), [
    ("pve.example.test", False), ("Pve.Example.Test", False), ("Pve.Example.Test", True),
])
async def test_proxmox_hostname_case_keeps_the_approved_guest_address(
    proxmox_connection, monkeypatch, old_hostname, legacy,
):
    from nodvard_deck_ext_proxmox import capabilities
    from nodvard_deck_ext_proxmox.connector import ProxmoxConnector, fingerprint_endpoint
    from nodvard_sdk import Host as SdkHost

    scheme, port_path = "https://", ":8006/Proxy"
    old_url = scheme + old_hostname + port_path
    new_url = scheme + old_hostname.swapcase() + port_path
    saved = sha256(old_url.encode()).hexdigest() if legacy else fingerprint_endpoint(old_url)
    metadata = {
        "connection": "pve", "reachability_endpoint": saved,
        "reachability_address": "192.0.2.10", "manual_reachability_address": "192.0.2.10",
    }
    if legacy:
        metadata["reachability_endpoint_canonical"] = fingerprint_endpoint(old_url)
    guest = SdkHost(
        id="gast", name="gast", display_name="Gast", kind="vm", address="192.0.2.10",
        provider_ext_id="proxmox", provider_ref="pve/qemu/node/100", metadata=metadata,
    )
    ctx = SimpleNamespace(ext_id="proxmox", hosts=SimpleNamespace(list=AsyncMock(return_value=[guest])))
    provider = capabilities.ProxmoxHostProvider(ctx)
    api = ProxmoxConnector(ctx, base_url=new_url, token_id="test", token_secret="testwert")
    monkeypatch.setattr(api, "list_nodes", AsyncMock(return_value=[{"node": "node", "status": "online"}]))
    monkeypatch.setattr(api, "list_qemu", AsyncMock(return_value=[{"vmid": 100, "status": "running"}]))
    monkeypatch.setattr(api, "list_lxc", AsyncMock(return_value=[]))
    monkeypatch.setattr(capabilities, "build_connectors", AsyncMock(return_value={"pve": api}))
    monkeypatch.setattr(capabilities, "_guest_address", AsyncMock(return_value=None))
    monkeypatch.setattr(capabilities, "_guest_os_family", AsyncMock(return_value=None))
    discovered_guest = (await provider.discover_hosts())[1]
    assert discovered_guest.metadata["reachability_address"] == guest.address
    settings = {"connections": [{"name": "pve", "base_url": new_url, "token_id": "test"}]}
    assert provider.reachability_targets([guest], settings) == {guest.id: saved}
    settings["connections"][0]["base_url"] = new_url.replace("/Proxy", "/proxy")
    assert provider.reachability_targets([guest], settings) == {}


@pytest.mark.asyncio
async def test_guest_address_can_be_confirmed_again_after_the_legacy_endpoint_changed(
    client, db_session, proxmox_connection, monkeypatch,
):
    from nodvard_deck.ext.context import HostsHandle, _PermissionChecker
    from nodvard_deck_ext_proxmox import capabilities
    from nodvard_deck_ext_proxmox.connector import ProxmoxConnector

    address = "192.0.2.10"
    new_url = "https://pve.example.test:8006/Proxy"
    fields = _guest_fields(address)
    fields["host_metadata"].pop("manual_entry")
    fields["host_metadata"].update(
        reachability_endpoint=sha256(b"https://Pve.Example.Test:8006/Proxy").hexdigest(),
        manual_reachability_address=address,
    )
    guest = await _host(db_session, address=address, **fields)
    guest_id = guest.id
    extension = await db_session.get(ExtensionRecord, "proxmox")
    extension.settings = {"connections": [{"name": "pve", "base_url": new_url, "token_id": "test"}]}
    await db_session.commit()

    hosts = HostsHandle(_PermissionChecker("proxmox", ["hosts.read", "hosts.write"]), "proxmox")
    ctx = SimpleNamespace(ext_id="proxmox", hosts=hosts)
    provider = capabilities.ProxmoxHostProvider(ctx)
    api = ProxmoxConnector(ctx, base_url=new_url, token_id="test", token_secret="testwert")
    monkeypatch.setattr(api, "list_nodes", AsyncMock(return_value=[{"node": "node", "status": "online"}]))
    monkeypatch.setattr(api, "list_qemu", AsyncMock(return_value=[{"vmid": 100, "status": "running"}]))
    monkeypatch.setattr(api, "list_lxc", AsyncMock(return_value=[]))
    monkeypatch.setattr(capabilities, "build_connectors", AsyncMock(return_value={"pve": api}))
    monkeypatch.setattr(capabilities, "_guest_address", AsyncMock(return_value=None))
    monkeypatch.setattr(capabilities, "_guest_os_family", AsyncMock(return_value=None))

    async def guest_targets():
        db_session.expire_all()
        targets = await reachability.select_targets(db_session)
        await db_session.commit()
        return [target.address for target in targets if target.host_id == guest_id]

    await provider.sync()
    assert await guest_targets() == []
    headers = await _owner_token(client)
    response = await client.patch(f"/api/v1/hosts/{guest_id}", headers=headers, json={
        "address": address, "confirm_reachability_address": True,
    })
    assert response.status_code == 200, response.text
    await db_session.commit()
    assert await guest_targets() == [address]
    await provider.sync()
    assert await guest_targets() == [address]

    other_url = new_url.replace("/Proxy", "/Other")
    extension = await db_session.get(ExtensionRecord, "proxmox")
    extension.settings = {"connections": [{"name": "pve", "base_url": other_url, "token_id": "test"}]}
    await db_session.commit()
    assert await guest_targets() == []


@pytest.mark.asyncio
async def test_switching_off_ping_keeps_port_checks(db_session, reach):
    host = await _host(db_session)
    await settings_service.set_global(db_session, reachability.KEY_PING_ENABLED, False)
    await db_session.commit()
    await reachability.run_once()
    icmp.probe.assert_not_awaited()
    assert (await _state(db_session, host)).status == "up"
    data = metrics_history.get_metrics_collector().store.latest(
        [host.id], int(utcnow().timestamp()), max_age_s=600, metrics=("ping_available", "port_down_percent"),
    )[host.id]
    assert data["ping_available"][1] == -1.0
    assert data["port_down_percent"][1] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [True, False])
@pytest.mark.parametrize("loss,signal", [(100.0, "ping_down"), (33.3, "packet_loss")])
async def test_ping_alarm_waits_for_a_measured_recovery(
    db_session, reach, channel, disabled, loss, signal, proxmox_connection,
):
    await _host(db_session, status="up", **(_guest_fields() if loss == 100 else {}))
    icmp.probe.return_value = loss
    await reachability.run_once()
    await reachability.run_once()
    icmp.probe.return_value = None
    if disabled:
        await settings_service.set_global(db_session, reachability.KEY_PING_ENABLED, False)
        await db_session.commit()
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in await _notes(db_session)] == [f"host.{signal}"]

    if disabled:
        await settings_service.set_global(db_session, reachability.KEY_PING_ENABLED, True)
        await db_session.commit()
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    recovery = f"host.{signal.removesuffix('_down')}_up"
    assert [n.payload["notification_type"] for n in await _notes(db_session)] == [f"host.{signal}", recovery]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason", [(socket.gaierror, "unresolved"), (TimeoutError, "timeout")])
async def test_ping_failure_reason_reaches_the_history(client, db_session, reach, monkeypatch, failure, reason):
    headers = await _owner_token(client)
    host = await _host(db_session)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(side_effect=failure))
    monkeypatch.setattr(icmp, "probe", probe_icmp)
    await reachability.run_once()
    host_id = host.id
    db_session.expunge(host)
    response = await client.get(f"/api/v1/hosts/{host_id}/metrics/history", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ping_error_latest"] == reason
    assert body["ping_available_latest"] == 0
    assert "ping_loss_percent" not in body["series"]


@pytest.mark.asyncio
async def test_ping_threshold_and_config_defaults(client, db_session):
    headers = await _owner_token(client)
    rows = {r["key"]: r["value"] for r in (await client.get("/api/v1/settings", headers=headers)).json()}
    assert rows[reachability.KEY_PING_ENABLED] is True
    assert rows[reachability.KEY_LOSS_PERCENT] == 25
    assert {"host.ping_down", "host.ping_up", "host.packet_loss", "host.packet_loss_up"} <= rows["notifications.push_types"].keys()
    assert reachability.KEY_PING_STATE not in rows
    for key, invalid in ((reachability.KEY_LOSS_PERCENT, [0, 100, True, 2.5, "25"]),
                         (reachability.KEY_PING_ENABLED, [1, "ja", None])):
        for value in invalid:
            response = await client.put(f"/api/v1/settings/{key}", headers=headers, json={"value": value})
            assert response.status_code == 422
    for value in (1, 50, 99):
        response = await client.put(f"/api/v1/settings/{reachability.KEY_LOSS_PERCENT}", headers=headers, json={"value": value})
        assert response.status_code == 200
    response = await client.put(f"/api/v1/settings/{reachability.KEY_PING_ENABLED}", headers=headers, json={"value": False})
    assert response.status_code == 200
    audits = (await db_session.execute(select(AuditEntry).where(
        AuditEntry.target_id.in_([reachability.KEY_PING_ENABLED, reachability.KEY_LOSS_PERCENT]),
    ))).scalars().all()
    assert any(row.detail["old"] == 50 and row.detail["new"] == 99 for row in audits)
    assert any(row.target_id == reachability.KEY_PING_ENABLED and row.detail["new"] is False for row in audits)
    await settings_service.set_global(db_session, reachability.KEY_PING_ENABLED, "ja")
    await settings_service.set_global(db_session, reachability.KEY_LOSS_PERCENT, False)
    config = await reachability.load_config(db_session)
    assert config.ping_enabled is True and config.loss_percent == 25


@pytest.mark.asyncio
async def test_loss_below_custom_threshold_does_not_warn(db_session, reach, channel):
    await _host(db_session, status="up")
    await settings_service.set_global(db_session, reachability.KEY_LOSS_PERCENT, 50)
    await db_session.commit()
    icmp.probe.return_value = 33.3
    await reachability.run_once()
    await reachability.run_once()
    assert await _notes(db_session) == [] and channel.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_mode", ["none", "history", "empty", "offset", "late"])
async def test_ping_history_is_visible_with_or_without_provider(client, db_session, reach, monkeypatch, provider_mode):
    from nodvard_sdk.capabilities import MetricsProvider

    headers = await _owner_token(client)
    host = await _host(db_session)
    now = utcnow()
    start = now - timedelta(seconds=int(now.timestamp()) % 60 + 180, microseconds=now.microsecond)
    timestamp = int(start.timestamp())
    monkeypatch.setattr(reachability, "utcnow", lambda: start + timedelta(seconds=90))
    icmp.probe.return_value = 33.3
    await reachability.run_once()

    provider_times = {
        "none": [], "history": [timestamp + 60], "empty": [],
        "offset": [timestamp + 15, timestamp + 75], "late": [timestamp],
    }[provider_mode]

    class Provider:
        async def supports(self, host):
            return True

        async def history(self, host, range_name):
            return {
                "step_s": 60, "timestamps": provider_times,
                "series": {"cpu_percent": [12.0] * len(provider_times)},
                "max": {"cpu_percent": [15.0] * len(provider_times)},
            }

    if provider_mode != "none":
        get_extension_runtime().capabilities.provide("provider", MetricsProvider, Provider())
    host_id = host.id
    db_session.expunge(host)
    response = await client.get(f"/api/v1/hosts/{host_id}/metrics/history", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert 33.3 in body["series"]["ping_loss_percent"]
    assert body["ping_available_latest"] == 1
    assert 0.0 in body["series"]["ping_down_percent"]
    assert 0.0 in body["series"]["port_down_percent"]
    if provider_mode != "none":
        assert {
            ts: value for ts, value in zip(body["timestamps"], body["series"]["cpu_percent"], strict=True)
            if value is not None
        } == dict.fromkeys(provider_times, 12.0)
        assert [value for value in body["max"]["cpu_percent"] if value is not None] == [15.0] * len(provider_times)
        point = body["series"]["ping_loss_percent"].index(33.3)
        assert body["max"]["ping_loss_percent"][point] == 33.3
        assert abs(body["timestamps"][point] - timestamp - 90) < 60
        if provider_mode == "empty":
            assert body["timestamps"][point + 1] == timestamp + 120
            assert body["series"]["ping_loss_percent"][point + 1] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_source", ["provider", "lattice", "both"])
async def test_history_source_failure_keeps_available_data(client, db_session, reach, monkeypatch, failed_source):
    from nodvard_sdk.capabilities import MetricsProvider

    headers = await _owner_token(client)
    host = await _host(db_session)
    icmp.probe.return_value = 33.3
    await reachability.run_once()

    class Provider:
        async def supports(self, host):
            return True

        async def history(self, host, range_name):
            if failed_source in ("provider", "both"):
                raise OSError("Anbieter antwortet nicht")
            return {"step_s": 60, "timestamps": [100], "series": {"cpu_percent": [12.0]}}

    get_extension_runtime().capabilities.provide("provider", MetricsProvider, Provider())
    if failed_source in ("lattice", "both"):
        def unreadable(*args, **kwargs):
            raise sqlite3.DatabaseError("Ungültige Metrik-Datenbank")

        monkeypatch.setattr(metrics_history.get_metrics_collector().store, "query_hosts", unreadable)
    url = f"/api/v1/hosts/{host.id}/metrics/history"
    db_session.expunge(host)
    response = await client.get(url, headers=headers)
    if failed_source in ("provider", "both"):
        assert response.status_code == 502
    else:
        assert response.status_code == 200 and response.json()["series"]["cpu_percent"] == [12.0]

    partial = await client.get(f"{url}?include_partial=true", headers=headers)
    if failed_source == "both":
        assert partial.status_code == 502
    else:
        assert partial.status_code == 200
        body = partial.json()
        assert body["unavailable_sources"] == [failed_source]
        if failed_source == "provider":
            assert 33.3 in body["series"]["ping_loss_percent"]
        else:
            assert body["series"]["cpu_percent"] == [12.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_provider", [True, False])
@pytest.mark.parametrize("availability, error, reason", [
    (0.0, icmp.PingError.TIMEOUT.value, "timeout"),
    (1.0, 0.0, None),
    (-1.0, 0.0, None),
    (None, None, None),
])
async def test_history_keeps_ping_state_before_rollup(
    client, db_session, monkeypatch, has_provider, availability, error, reason,
):
    from nodvard_sdk.capabilities import MetricsProvider

    headers = await _owner_token(client)
    host = await _host(db_session)
    now = 1_800_000_060
    monkeypatch.setattr(time, "time", lambda: now)

    class Provider:
        async def supports(self, host):
            return True

        async def history(self, host, range_name):
            raise OSError("Anbieter antwortet nicht")

    if has_provider:
        get_extension_runtime().capabilities.provide("provider", MetricsProvider, Provider())
    store = metrics_history.get_metrics_collector().store
    if availability is not None:
        store.insert(host.id, now - 1, {"ping_available": availability, "ping_error": error})
    url = f"/api/v1/hosts/{host.id}/metrics/history?range=7d"
    db_session.expunge(host)

    expected_error = 502 if has_provider else 404
    if has_provider or availability is None:
        assert (await client.get(url, headers=headers)).status_code == expected_error
    partial = await client.get(f"{url}&include_partial=true", headers=headers)
    if availability is None:
        assert partial.status_code == expected_error
        return
    assert partial.status_code == 200, partial.text
    body = partial.json()
    assert body["source"] == "lattice"
    assert body["series"] == {}
    assert body["unavailable_sources"] == (["provider"] if has_provider else [])
    assert (body["ping_available_latest"], body["ping_error_latest"]) == (availability, reason)


@pytest.mark.asyncio
async def test_many_addresses_leave_time_for_the_next_server(monkeypatch):
    targets = [reachability.Target(str(n), f"pve{n:02}", f"pve{n:02}.example", None) for n in range(11)]
    started = asyncio.Event()

    async def resolve(name, port, *, type):
        if name == targets[-1].address:
            return [(socket.AF_INET, type, 0, "", ("192.0.2.21", 0))]
        return [(socket.AF_INET, type, 0, "", (f"192.0.2.{n}", 0)) for n in range(1, 21)]

    async def datagram(family, endpoint):
        if endpoint[0] not in ("192.0.2.1", "192.0.2.21"):
            started.set()
            await asyncio.sleep(30)
        return 100.0

    monkeypatch.setattr(icmp, "probe", probe_icmp)
    monkeypatch.setattr(icmp.sys, "platform", "linux")
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(icmp, "_datagram", datagram)
    assert await reachability._probe_pings(targets, budget_s=0.1) == {targets[-1].host_id: 100.0}
    assert started.is_set()


@pytest.mark.asyncio
async def test_ping_budget_cancels_unfinished_probes(monkeypatch):
    cancelled = asyncio.Event()

    async def blocked(address):
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.set()

    monkeypatch.setattr(icmp, "probe", blocked)
    targets = [reachability.Target("h", "Host", "192.0.2.1", 22)]
    assert await reachability._probe_pings(targets, 0.01) == {}
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_job_abort_cancels_unfinished_ping_probes(db_session, reach, monkeypatch):
    await _host(db_session)
    started, cancelled = asyncio.Event(), asyncio.Event()
    probes = []

    async def blocked(address):
        probes.append(asyncio.current_task())
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(icmp, "probe", blocked)
    job = asyncio.create_task(reachability.run_once())
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert cancelled.is_set()
    finally:
        for probe in probes:
            probe.cancel()
        await asyncio.gather(*probes, return_exceptions=True)


@pytest.mark.asyncio
async def test_ping_uses_existing_push_preferences(db_session, reach, channel):
    await _host(db_session, status="up")
    channel.uses_push_preferences = True
    await settings_service.set_global(db_session, "notifications.push_types", {
        "host.packet_loss": {"enabled": False}, "host.packet_loss_up": {"enabled": False},
    })
    await db_session.commit()
    icmp.probe.return_value = 33.3
    await reachability.run_once()
    await reachability.run_once()
    icmp.probe.return_value = 0.0
    await reachability.run_once()
    assert [n.severity for n in await _notes(db_session)] == ["warning", "info"]
    assert channel.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("alarm", ["ping", "port"])
async def test_slow_channel_keeps_all_round_samples_in_rollup(
    db_session, reach, channel, monkeypatch, alarm, proxmox_connection,
):
    host = await _host(db_session, status="up", **(_guest_fields() if alarm == "ping" else {}))
    if alarm == "ping":
        await _credential(db_session, host)
    other = await _host(db_session, name="zweiter", address="192.0.2.20", status="up")
    collector = metrics_history.get_metrics_collector()
    store = collector.store
    step = metrics_history.ROLLUP_S
    now = utcnow().replace(microsecond=0)
    bucket = int(now.timestamp()) // step * step
    start = now - timedelta(seconds=int(now.timestamp()) - bucket)
    measured = start - timedelta(seconds=1)
    monkeypatch.setattr(reachability, "utcnow", lambda: measured)
    reach[host.address] = alarm != "port"
    icmp.probe.side_effect = lambda address: 100.0 if address == host.address and alarm == "ping" else 0.0
    await reachability.run_once()
    assert channel.received == []

    send = channel.send

    async def close_bucket(notification):
        nonlocal measured
        measured = start + timedelta(seconds=step)
        await asyncio.to_thread(
            store.maintain, bucket + step,
            raw_retention_s=collector.raw_retention_s, rollup_retention_s=collector.rollup_retention_s,
        )
        await send(notification)

    monkeypatch.setattr(channel, "send", close_bucket)
    measured += timedelta(seconds=step)
    await reachability.run_once()
    assert [n.payload["notification_type"] for n in channel.received] == [
        "host.ping_down" if alarm == "ping" else "host.down",
    ]
    for host_id, loss, port_down in ((host.id, 100.0 if alarm == "ping" else 0.0,
                                     100.0 if alarm == "port" else 0.0), (other.id, 0.0, 0.0)):
        data = store.query(host_id, "24h", bucket + step, interval_s=30, raw_retention_s=3600)
        index = data["timestamps"].index(bucket)
        assert data["series"]["ping_loss_percent"][index] == loss
        assert data["series"]["port_down_percent"][index] == port_down


@pytest.mark.asyncio
async def test_history_failure_does_not_lose_ping_alarm(db_session, reach, channel, monkeypatch, proxmox_connection):
    await _host(db_session, status="up", **_guest_fields())
    store = metrics_history.get_metrics_collector().store

    def failed(*args):
        raise OSError("Speicher nicht verfügbar")

    monkeypatch.setattr(store, "insert", failed)
    icmp.probe.return_value = 100.0
    await reachability.run_once()
    await reachability.run_once()
    assert len(channel.received) == 1
    assert len(await _notes(db_session)) == 1


@pytest.mark.asyncio
async def test_history_cancellation_does_not_lose_ping_alarm(db_session, reach, channel, monkeypatch, proxmox_connection):
    await _host(db_session, status="up", **_guest_fields())
    store = metrics_history.get_metrics_collector().store
    icmp.probe.return_value = 100.0
    await reachability.run_once()

    def cancelled(*args):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(store, "insert", cancelled)
        with pytest.raises(asyncio.CancelledError):
            await reachability.run_once()
    assert len(await _notes(db_session)) == 1
    reachability.reset_state()
    await reachability.run_once()
    assert len(await _notes(db_session)) == 1
    assert len(channel.received) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_ping_history_is_pruned_with_metrics_collection_disabled(db_session, reach, monkeypatch, tmp_path, enabled):
    host = await _host(db_session, enabled=enabled)
    now = int(utcnow().timestamp())
    store = metrics_history.MetricsStore(tmp_path / "reachability.db")
    collector = metrics_history.MetricsCollector(store, interval_s=0, raw_retention_s=86400, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)
    store.insert(host.id, now - 2 * 86400, {"ping_loss_percent": 99.0})
    store.maintain(now - 86400 - 600, raw_retention_s=86400, rollup_retention_s=86400)
    try:
        history_options = {"interval_s": 30, "raw_retention_s": 86400}
        assert 99.0 in store.query(host.id, "7d", now, **history_options)["series"]["ping_loss_percent"]
        result = await reachability.run_once()
        assert result["checked"] == int(enabled)
        assert store.latest([host.id], now, max_age_s=3 * 86400, metrics=("ping_loss_percent",)) == {}
        assert store.query(host.id, "7d", now, **history_options)["series"] == {}
        assert (host.id in store.latest([host.id], now, max_age_s=600, metrics=("ping_available",))) == enabled
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("address", "192.0.2.9"), ("enabled", False),
                                         ("status", "maintenance"), ("host_metadata", {})])
async def test_changed_guest_is_not_reported_from_stale_probe(db_session, channel, proxmox_connection, field, value):
    host = await _host(db_session, status="up", **_guest_fields())
    targets = await reachability.select_targets(db_session)
    assert len(targets) == 1
    host_id = host.id
    setattr(host, field, value)
    await db_session.commit()
    for _ in range(2):
        await reachability._apply_pings(targets, {host_id: 100.0}, {host_id: True}, reachability.Config(True, 2))
    assert await _notes(db_session) == [] and channel.received == []
