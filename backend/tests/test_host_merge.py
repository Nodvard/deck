from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from nodvard_deck.api.v1 import hosts as hosts_api
from nodvard_deck.api.v1.hosts import (
    HostOut,
    get_host_metrics,
    get_host_metrics_history,
    get_hosts_latest_metrics,
)
from nodvard_deck.core import maintenance, metrics_history, ssh
from nodvard_deck.ext.runtime import ExtensionRuntime
from nodvard_deck.models import Action, AuditEntry, Host, HostMerge, KnownHostKey, User
from nodvard_deck.services import audit, hosts, settings
from nodvard_deck.services.host_merge import merge_discovered
from nodvard_deck.services.icmp import PingError
from nodvard_sdk import DiscoveredHost, HostStatus
from nodvard_sdk.capabilities import MetricsProvider
from sqlalchemy import select
from test_ext_context import _build
from window_helpers import window

pytestmark = pytest.mark.asyncio


def _discovered(address="192.0.2.20", *, kind="vm", identities=None, ref="node/100"):
    return DiscoveredHost(
        name=f"guest-{ref.replace('/', '-')}", display_name="Gast", address=address, address_verified=True,
        provider_ref=ref, kind=kind, status=HostStatus.UP, tags=["virtual"], power_state="running",
        metadata={"identity_addresses": identities if identities is not None else [address]},
    )


@pytest.mark.parametrize(("kind", "address", "identity"), [
    ("hypervisor", "192.0.2.20", "192.0.2.20"),
    ("vm", "DB.example.test.", "db.EXAMPLE.test"),
    ("lxc", "2001:0db8:0:0:0:0:0:20", "2001:db8::20"),
])
async def test_discovery_keeps_manual_id_access_tags_and_address(db_session, test_settings, tmp_path, kind, address, identity):
    host = await hosts.create_host(db_session, name="von-hand", display_name="Datenbank", address=address, tags=["wichtig"])
    credential = await hosts.add_credential(
        db_session, test_settings, host_id=host.id, kind="ssh_password", username="admin", port=2222, secret_value="test-password",
    )
    hosts.record_login_ok(host, credential)
    host_id, credential_id = host.id, credential.id
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    dh = _discovered(kind=kind, identities=[identity])
    result = await ctx.hosts.upsert_discovered([dh])
    assert [row.id for row in result] == [host_id]
    assert result[0].provider_ext_id == "test-ext"
    assert result[0].has_credential
    assert result[0].credential_username == "admin" and result[0].credential_port == 2222
    assert set(result[0].tags) == {"wichtig", "virtual"}
    assert result[0].address == address and result[0].display_name == "Datenbank"

    await db_session.refresh(host)
    response = HostOut.from_model(host)
    assert response.manual_entry.name == "von-hand"
    assert response.status == "up" and response.power_state == "running"
    assert response.credential.id == credential_id and response.login_ok_at is not None
    dh.status = HostStatus.DOWN
    dh.power_state = "stopped"
    dh.address = "192.0.2.99"
    again = await ctx.hosts.upsert_discovered([dh])
    assert again[0].id == host_id and again[0].status == HostStatus.DOWN
    assert again[0].address == address and again[0].has_credential
    assert again[0].metadata["manual_entry"]["name"] == "von-hand"
    assert len(await ctx.hosts.list()) == 1
    assert len((await db_session.execute(select(HostMerge))).scalars().all()) == 1


async def test_manual_host_added_after_discovery_inherits_existing_assignments(db_session, test_settings, tmp_path):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    source = (await ctx.hosts.upsert_discovered([_discovered()]))[0]
    credential = await hosts.add_credential(
        db_session, test_settings, host_id=source.id, kind="ssh_password", username="admin", port=22, secret_value="test-password",
    )
    await audit.log(
        db_session, actor_type="user", actor_id="u1", action="host.updated", outcome="success",
        target_type="host", target_id=source.id,
    )
    credential_id = credential.id
    await db_session.commit()
    host = await hosts.create_host(db_session, name="von-hand", address="192.0.2.20", tags=["wichtig"])
    assert host.provider_ref == "node/100"
    assert {tag.tag for tag in host.tags} == {"wichtig", "virtual"}
    assert host.credentials[0].id == credential_id and host.credentials[0].is_default
    assert len(await hosts.list_hosts(db_session)) == 1
    entries = await audit.list_entries(db_session, target_type="host", target_id=host.id)
    assert len(entries) == 1 and entries[0].target_id == source.id
    assert (await db_session.execute(select(AuditEntry.target_id))).scalar_one() == source.id
    merge = await db_session.get(HostMerge, source.id)
    assert merge.host_id == host.id
    assert merge.snapshot["source"]["name"] == source.name


async def test_ambiguous_addresses_and_unverified_placeholders_stay_separate(db_session, tmp_path):
    manual = await hosts.create_host(db_session, name="von-hand", address="192.0.2.20")
    manual_id = manual.id
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    await ctx.hosts.upsert_discovered([
        _discovered(ref="node/100"), _discovered(ref="node/101"),
        _discovered(ref="node/102", identities=["unbekannter-gast"]),
    ])
    listed = await ctx.hosts.list()
    assert len(listed) == 4
    assert next(row for row in listed if row.id == manual_id).provider_ext_id is None


async def test_gone_guest_does_not_claim_reused_address(db_session, tmp_path):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    source = (await ctx.hosts.upsert_discovered([_discovered()]))[0]
    assert await ctx.hosts.mark_gone([source.provider_ref]) == 1
    host = await hosts.create_host(db_session, name="neu", address=source.address)
    host_id = host.id
    await db_session.commit()
    await ctx.hosts.upsert_discovered([_discovered(address="192.0.2.99", ref="node/101")])
    await db_session.refresh(host)
    assert host.provider_ext_id is None and host.provider_ref is None
    assert HostOut.from_model(host).gone_since is None
    listed = await ctx.hosts.list()
    assert len(listed) == 3
    assert next(row for row in listed if row.id == source.id).metadata["gone_since"]
    assert (await db_session.execute(select(HostMerge).where(HostMerge.host_id == host_id))).first() is None


@pytest.mark.parametrize("duplicate", [False, True])
async def test_merged_key_is_fully_forgotten_before_connecting(
    db_session, tmp_path, ssh_server_factory, ssh_server_stats, duplicate,
):
    address, port, username, password, fingerprints = await ssh_server_factory()
    key_type, fingerprint = next(iter(fingerprints.items()))
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    source = (await ctx.hosts.upsert_discovered([_discovered(address=address)]))[0]
    manual = await hosts.create_host(db_session, name="von-hand", address="192.0.2.99")
    host_id = manual.id
    for id_ in (source.id, host_id):
        db_session.add(KnownHostKey(host_id=id_, key_type=key_type, fingerprint=fingerprint))
    manual.address = address
    await db_session.flush()
    assert await merge_discovered(db_session) == {source.id: host_id}
    keys = (await db_session.execute(select(KnownHostKey).where(KnownHostKey.host_id == host_id))).scalars().all()
    assert len(keys) == 1 and keys[0].fingerprint == fingerprint
    if duplicate:
        db_session.add(KnownHostKey(host_id=host_id, key_type=key_type, fingerprint=fingerprint))
        await db_session.flush()
    assert await hosts.clear_known_host_key(db_session, host_id, key_type)
    await db_session.commit()
    target = ssh.ConnectionTarget(
        host_id=host_id, address=address, port=port, username=username,
        kind="ssh_password", secret_value=password, allow_tofu=False,
    )
    with pytest.raises(ssh.HostKeyUnknown):
        conn = await ssh.connect(db_session, target)
        conn.close()
        await conn.wait_closed()
    assert await ssh.load_known_fingerprints(db_session, host_id) == {}
    assert await ssh.host_key_confirm_pending(db_session, host_id)
    assert ssh_server_stats["begin_auth"] == 0
    assert ssh_server_stats["password_tries"] == 0


@pytest.mark.parametrize("allow_tofu", [False, True])
async def test_forgotten_key_defers_merge_until_confirmation(
    db_session, tmp_path, ssh_server_factory, ssh_server_stats, allow_tofu,
):
    address, port, username, password, fingerprints = await ssh_server_factory()
    key_type, fingerprint = next(iter(fingerprints.items()))
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    source = (await ctx.hosts.upsert_discovered([_discovered(address=address)]))[0]
    manual = await hosts.create_host(db_session, name="von-hand", address="192.0.2.99")
    host_id = manual.id
    for id_ in (source.id, host_id):
        db_session.add(KnownHostKey(host_id=id_, key_type=key_type, fingerprint=fingerprint))
    await db_session.flush()
    assert await hosts.clear_known_host_key(db_session, host_id, key_type)
    manual.address = address
    await db_session.commit()

    assert await merge_discovered(db_session) == {}
    await db_session.commit()
    target = ssh.ConnectionTarget(
        host_id=host_id, address=address, port=port, username=username,
        kind="ssh_password", secret_value=password, allow_tofu=allow_tofu,
    )
    with pytest.raises(ssh.HostKeyUnknown):
        conn = await ssh.connect(db_session, target)
        conn.close()
        await conn.wait_closed()
    assert await ssh.load_known_fingerprints(db_session, host_id) == {}
    assert await ssh.host_key_confirm_pending(db_session, host_id)
    assert ssh_server_stats["begin_auth"] == 0
    assert ssh_server_stats["password_tries"] == 0

    db_session.add(KnownHostKey(host_id=host_id, key_type=key_type, fingerprint=fingerprint))
    await hosts.host_key_was_confirmed(db_session, host_id)
    assert await merge_discovered(db_session) == {source.id: host_id}
    assert len(await hosts.list_hosts(db_session)) == 1
    assert await ssh.load_known_fingerprints(db_session, host_id) == fingerprints


async def test_merge_keeps_selected_maintenance_hosts(db_session, tmp_path, window_clock):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    source = (await ctx.hosts.upsert_discovered([_discovered()]))[0]
    manual = await hosts.create_host(db_session, name="von-hand", address="192.0.2.99")
    host_id = manual.id
    windows = [window([source.id]), window(["other"], minutes_ago=120)]
    await settings.set_global(db_session, "maintenance.windows", windows)
    assert await maintenance.is_in_window(db_session, host_id=source.id)
    assert not await maintenance.is_in_window(db_session, host_id=host_id)

    manual.address = source.address
    await db_session.flush()
    assert await merge_discovered(db_session) == {source.id: host_id}
    assert await maintenance.is_in_window(db_session, host_id=host_id)
    assert await maintenance.is_in_window(db_session, host_id=source.id)
    assert await maintenance.is_in_window(db_session, host_id=None, host_ids=[source.id, host_id])
    assert not await maintenance.is_in_window(db_session, host_id="other")
    assert not await maintenance.is_in_window(db_session, host_id=None, host_ids=[host_id, "other"])
    assert await settings.get_global(db_session, "maintenance.windows") == windows


async def test_conflicting_keys_defer_merge(db_session, tmp_path):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    source = (await ctx.hosts.upsert_discovered([_discovered()]))[0]
    manual = await hosts.create_host(db_session, name="von-hand", address="192.0.2.99")
    for host_id in (source.id, manual.id):
        db_session.add(KnownHostKey(host_id=host_id, key_type="ssh-ed25519", fingerprint=f"SHA256:{host_id}"))
    manual.address = source.address
    await db_session.flush()
    assert await merge_discovered(db_session) == {}
    assert len(await hosts.list_hosts(db_session)) == 2
    assert len((await db_session.execute(select(KnownHostKey))).scalars().all()) == 2
    assert (await db_session.execute(select(HostMerge))).first() is None


@pytest.mark.parametrize("manual_keys", [[], [("ssh-rsa", "SHA256:eigen")]])
async def test_unknown_source_key_defers_merge(db_session, tmp_path, manual_keys):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    source = (await ctx.hosts.upsert_discovered([_discovered()]))[0]
    manual = await hosts.create_host(db_session, name="von-hand", address="192.0.2.99")
    db_session.add(KnownHostKey(host_id=source.id, key_type="ssh-ed25519", fingerprint="SHA256:fremd"))
    for key_type, fingerprint in manual_keys:
        db_session.add(KnownHostKey(host_id=manual.id, key_type=key_type, fingerprint=fingerprint))
    manual.address = source.address
    await db_session.flush()
    assert await merge_discovered(db_session) == {}
    assert len(await hosts.list_hosts(db_session)) == 2
    assert (await db_session.execute(select(HostMerge))).first() is None


async def test_active_action_defers_the_merge(db_session, tmp_path):
    manual = await hosts.create_host(db_session, name="von-hand", address="192.0.2.20")
    action = Action(
        host_id=manual.id, ext_id="test-ext", action_type="check", status="executing",
        proposed_by_type="user", proposed_by_id="u1", reason="Prüfung",
    )
    db_session.add(action)
    await db_session.commit()
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    await ctx.hosts.upsert_discovered([_discovered()])
    assert len(await ctx.hosts.list()) == 2
    action.status = "succeeded"
    await db_session.commit()
    assert await merge_discovered(db_session)
    assert len(await hosts.list_hosts(db_session)) == 1


class _SshMetrics:
    async def supports(self, host):
        return host.has_credential

    async def metric_names(self):
        return ["cpu_percent"]

    async def sample(self, host):
        return {"cpu_percent": 12.0}


class _ProviderMetrics:
    async def metric_names(self):
        return ["cpu_percent"]

    async def sample(self, host):
        return {"cpu_percent": 99.0}


class _GuestMetrics(_ProviderMetrics):
    power_state = "running"

    async def sample_many_with_observations(self, guests):
        values = {guest.id: await self.sample(guest) if self.power_state == "running" else {} for guest in guests}
        return values, dict.fromkeys(values, self.power_state), dict.fromkeys(values, time.time())

    async def history(self, host, range_name):
        return {"step_s": 60, "timestamps": [], "series": {}, "max": {}}


@pytest.fixture
def metrics_runtime(monkeypatch):
    runtime = ExtensionRuntime()
    monkeypatch.setattr("nodvard_deck.ext.runtime._runtime", runtime)
    return runtime


@pytest.fixture
def metrics_owner():
    return User(is_owner=True)


@pytest.fixture
def ssh_metrics_provider(monkeypatch):
    modules_before = set(sys.modules)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions/system/src"))
    try:
        from nodvard_deck_ext_system import SshMetricsProvider

        yield SshMetricsProvider
    finally:
        for name in sys.modules.keys() - modules_before:
            if name == "nodvard_deck_ext_system" or name.startswith("nodvard_deck_ext_system."):
                del sys.modules[name]


@pytest.mark.parametrize("include_partial", [False, True])
@pytest.mark.parametrize("mode", ["provider_only", "combined", "provider_unavailable", "provider_slow"])
async def test_guest_history_keeps_provider_values(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, metrics_owner, mode, include_partial,
):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind="lxc")]))[0]
    await hosts.add_credential(
        db_session, test_settings, host_id=guest.id, kind="ssh_password", username="admin", port=22,
        secret_value="test-password",
    )
    await db_session.commit()
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    cancelled = asyncio.Event()
    monkeypatch.setattr(hosts_api, "_HISTORY_FALLBACK_TIMEOUT_S", 0.02, raising=False)

    class _ProviderWithHistory(_ProviderMetrics):
        async def history(self, host, range_name):
            assert host.id == guest.id and range_name == "1h"
            if mode == "provider_unavailable":
                raise TimeoutError
            if mode == "provider_slow":
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return {
                "step_s": 60, "timestamps": [now - 240, now - 180, now - 120, now - 60, now],
                "series": {"cpu_percent": [5.0, 6.0, 9.0, 10.0, 11.0], "disk_read_bps": [20.0] * 5},
                "max": {},
            }

    metrics_runtime.capabilities.provide("system", MetricsProvider, _SshMetrics())
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, _ProviderWithHistory())
    store = metrics_history.MetricsStore(tmp_path / "metrics.db")
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)
    try:
        if mode != "provider_only":
            for ts, value in [(now - 120, 30.0), (now - 90, 50.0), (now, 70.0)]:
                store.insert(guest.id, ts, {
                    "cpu_percent": value, "fs_used_percent:/": 80.0,
                    "ping_available": 0.0, "ping_error": 2.0, "port_down_percent": 0.0,
                })
        request = get_host_metrics_history(guest.id, db_session, metrics_owner, include_partial=include_partial)
        if mode == "provider_slow":
            history = await asyncio.wait_for(request, timeout=1)
            assert cancelled.is_set()
        else:
            history = await request
        failed = mode in ("provider_unavailable", "provider_slow")
        assert history.unavailable_sources == (["provider"] if failed else [])
        if mode == "provider_only":
            assert history.source == "provider"
            assert history.series["cpu_percent"] == [5.0, 6.0, 9.0, 10.0, 11.0]
        elif mode in ("provider_unavailable", "provider_slow"):
            assert history.source == "lattice"
            assert history.step_s == 30
            assert history.series["cpu_percent"][-5:] == [30.0, 50.0, None, None, 70.0]
        else:
            assert history.source == "lattice"
            assert history.includes_provider_history
            assert history.step_s == 30
            assert history.series["cpu_percent"][-9:] == [5.0, 5.0, 6.0, 6.0, 30.0, 50.0, None, None, 70.0]
            assert history.max["cpu_percent"][-5:] == [30.0, 50.0, None, None, 70.0]
            assert history.series["disk_read_bps"][-9:] == [20.0] * 9
            assert history.series["fs_used_percent:/"][-5:] == [80.0, 80.0, None, None, 80.0]
        if mode != "provider_only":
            assert history.ping_available_latest == 0.0
            assert history.ping_error_latest == "timeout"
            assert history.series["port_down_percent"][-5:] == [0.0, 0.0, None, None, 0.0]
            assert "ping_error" not in history.series
    finally:
        store.close()


@pytest.mark.parametrize("local, provider_result", [
    ("ping_timeout", "available"),
    ("ping_disabled", "available"),
    ("unreadable", "available"),
    ("unreadable", "empty"),
    ("unreadable", "failed"),
])
async def test_guest_history_falls_back_without_local_series(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, metrics_owner, local, provider_result,
):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind="lxc")]))[0]
    await hosts.add_credential(
        db_session, test_settings, host_id=guest.id, kind="ssh_password", username="admin", port=22,
        secret_value="test-password",
    )
    await db_session.commit()
    now = 1_800_000_060
    monkeypatch.setattr(time, "time", lambda: now)
    calls = []

    class Provider(_ProviderMetrics):
        async def history(self, host, range_name):
            calls.append((host.id, range_name))
            if provider_result == "failed":
                raise TimeoutError
            return {
                "step_s": 1800, "timestamps": [now - 60],
                "series": {} if provider_result == "empty" else {"cpu_percent": [12.0]},
                "max": {},
            }

    metrics_runtime.capabilities.provide("system", MetricsProvider, _SshMetrics())
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, Provider())
    path = tmp_path / "metrics.db"
    store = metrics_history.MetricsStore(path)
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)
    state, reason = None, None
    if local == "unreadable":
        path.write_bytes(b"keine SQLite-Datenbank")
    else:
        state, code, reason = (0.0, PingError.TIMEOUT.value, "timeout") if local == "ping_timeout" else (-1.0, 0.0, None)
        store.insert(guest.id, now - 1, {"ping_available": state, "ping_error": code})
    try:
        if provider_result != "available":
            with pytest.raises(sqlite3.DatabaseError):
                await get_host_metrics_history(guest.id, db_session, metrics_owner, range="7d", include_partial=True)
            assert calls == [(guest.id, "7d")]
            return
        history = await get_host_metrics_history(guest.id, db_session, metrics_owner, range="7d", include_partial=True)
        assert calls == [(guest.id, "7d")]
        assert history.source == "provider"
        assert history.series == {"cpu_percent": [12.0]}
        assert (history.ping_available_latest, history.ping_error_latest) == (state, reason)
        assert history.unavailable_sources == (["lattice"] if local == "unreadable" else [])
    finally:
        store.close()


# Der Gast hat SSH, Proxmox ergänzt nur: Fällt es aus, kommt auch ohne include_partial kein 502.
# Den 502 ohne eigene Messung als Hauptquelle prüft test_reachability.py.
# Beide Fälle am selben Gast stellt test_failed_provider_is_502_only_as_main_source gegenüber.
@pytest.mark.parametrize("include_partial", [False, True])
@pytest.mark.parametrize("local_values, local_sources, provider_result, unavailable", [
    ([], None, "failed", ["provider"]),
    ([30.0], None, "empty", []),
    ([30.0], None, "nothing_new", []),
    ([30.0], ["lattice"], "failed", ["provider", "lattice"]),
    ([30.0], ["provider"], "failed", ["provider"]),
])
async def test_guest_history_names_only_a_failed_provider(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, metrics_owner,
    local_values, local_sources, provider_result, unavailable, include_partial,
):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind="lxc")]))[0]
    await hosts.add_credential(
        db_session, test_settings, host_id=guest.id, kind="ssh_password", username="admin", port=22,
        secret_value="test-password",
    )
    await db_session.commit()
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)

    class Provider(_ProviderMetrics):
        async def history(self, host, range_name):
            if provider_result == "failed":
                raise TimeoutError
            series = {} if provider_result == "empty" else {"cpu_percent": [None]}
            return {"step_s": 60, "timestamps": [now - 60], "series": series, "max": {}}

    metrics_runtime.capabilities.provide("system", MetricsProvider, _SshMetrics())
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, Provider())
    store = metrics_history.MetricsStore(tmp_path / "metrics.db")
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)
    if local_sources:
        query = store.query_hosts
        monkeypatch.setattr(
            store, "query_hosts",
            lambda *args, **kwargs: {**query(*args, **kwargs), "unavailable_sources": local_sources},
        )
    try:
        for value in local_values:
            store.insert(guest.id, now, {"cpu_percent": value})
        history = await get_host_metrics_history(guest.id, db_session, metrics_owner, include_partial=include_partial)
        assert history.source == "lattice"
        assert not history.includes_provider_history
        assert [v for v in history.series.get("cpu_percent", []) if v is not None] == local_values
        assert history.unavailable_sources == unavailable
    finally:
        store.close()


@pytest.mark.parametrize("has_ssh", [True, False])
async def test_failed_provider_is_502_only_as_main_source(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, metrics_owner, has_ssh,
):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind="lxc")]))[0]
    if has_ssh:
        await hosts.add_credential(
            db_session, test_settings, host_id=guest.id, kind="ssh_password", username="admin", port=22,
            secret_value="test-password",
        )
    await db_session.commit()
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)

    class Provider(_ProviderMetrics):
        async def history(self, host, range_name):
            raise TimeoutError

    metrics_runtime.capabilities.provide("system", MetricsProvider, _SshMetrics())
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, Provider())
    store = metrics_history.MetricsStore(tmp_path / "metrics.db")
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)
    try:
        store.insert(guest.id, now, {"cpu_percent": 30.0})
        request = get_host_metrics_history(guest.id, db_session, metrics_owner, include_partial=False)
        if has_ssh:
            history = await request
            assert history.source == "lattice"
            assert [v for v in history.series["cpu_percent"] if v is not None] == [30.0]
            assert history.unavailable_sources == ["provider"]
        else:
            with pytest.raises(HTTPException) as failed:
                await request
            assert failed.value.status_code == 502
    finally:
        store.close()


@pytest.mark.parametrize("metadata", [{"power_state": "stopped"}, {"power_state": "paused"}, {"gone_since": "2026-12-01T00:00:00Z"}])
async def test_off_guest_is_absent_from_latest_metrics(db_session, test_settings, tmp_path, monkeypatch, metadata):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind="lxc")]))[0]
    host = await db_session.get(Host, guest.id)
    db_session.add(HostMerge(source_id="old-host", host_id=guest.id, snapshot={}))
    await db_session.commit()
    store = metrics_history.MetricsStore(tmp_path / "metrics.db")
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)
    try:
        now = int(time.time())
        store.insert(guest.id, now, {"cpu_percent": 12.0})
        store.insert("old-host", now, {"mem_used_bytes": 30.0, "mem_total_bytes": 100.0})
        latest = await get_hosts_latest_metrics(db_session)
        assert latest.hosts[guest.id].cpu == 12.0
        assert latest.hosts[guest.id].mem == 30.0
        host.host_metadata = {**host.host_metadata, **metadata}
        await db_session.commit()
        assert guest.id not in (await get_hosts_latest_metrics(db_session)).hosts
        assert store.latest([guest.id], now, max_age_s=600)[guest.id]["cpu_percent"][1] == 12.0
    finally:
        store.close()


async def test_latest_metrics_uses_newest_guest_state(db_session, test_settings, tmp_path, monkeypatch, metrics_runtime):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind="lxc")]))[0]
    host = await db_session.get(Host, guest.id)
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    host.host_metadata = {**host.host_metadata, "power_state": "stopped", "guest_state_observed_at": now - 1}
    await db_session.commit()

    class _ProviderWithHistory(_ProviderMetrics):
        async def sample_many_with_observations(self, guests):
            assert [item.id for item in guests] == [guest.id]
            return {guest.id: {"cpu_percent": 25.0}}, {guest.id: "running"}, {guest.id: now + 0.25}

        async def history(self, host, range_name):
            raise AssertionError("Der Abruf darf keine Historie anfordern.")

    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, _ProviderWithHistory())
    collector = metrics_history.MetricsCollector(
        metrics_history.MetricsStore(tmp_path / "metrics.db"), interval_s=30,
        raw_retention_s=3600, rollup_retention_s=86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    try:
        assert guest.id not in (await get_hosts_latest_metrics(db_session)).hosts
        await collector.collect_once()
        assert (await get_hosts_latest_metrics(db_session)).hosts[guest.id].cpu == 25.0

        await db_session.refresh(host)
        host.host_metadata = {**host.host_metadata, "power_state": "paused", "guest_state_observed_at": now + 0.5}
        await db_session.commit()
        assert guest.id not in (await get_hosts_latest_metrics(db_session)).hosts
    finally:
        await collector.stop()


async def test_linked_host_shows_provider_state_with_ssh_metrics_and_existing_history(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, metrics_owner,
):
    host = await hosts.create_host(db_session, name="von-hand", address="192.0.2.20")
    await hosts.add_credential(
        db_session, test_settings, host_id=host.id, kind="ssh_password", username="admin", port=22, secret_value="test-password",
    )
    host_id = host.id
    await db_session.commit()
    ssh, provider = _SshMetrics(), _ProviderMetrics()
    metrics_runtime.capabilities.provide("system", MetricsProvider, ssh)
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, provider)
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    await ctx.hosts.upsert_discovered([_discovered()])
    await db_session.refresh(host)
    assert HostOut.from_model(host).power_state == "running"
    assert (await get_host_metrics(host_id, db_session, metrics_owner)).values == {"cpu_percent": 12.0}

    collector = metrics_history.MetricsCollector(
        metrics_history.MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    now = int(time.time()) // 30 * 30
    collector.store.insert(host_id, now - 30, {"cpu_percent": 7.0})
    source_id = (await db_session.execute(select(HostMerge.source_id))).scalar_one()
    collector.store.insert(source_id, now - 60, {"cpu_percent": 5.0, "root_used_bytes": 20.0, "root_total_bytes": 100.0})
    assert await collector.collect_once() == 1
    history = await get_host_metrics_history(host_id, db_session, metrics_owner)
    assert history.source == "lattice"
    assert 7.0 in history.series["cpu_percent"]
    assert 5.0 in history.series["cpu_percent"]
    assert 12.0 in history.series["cpu_percent"]
    latest = await get_hosts_latest_metrics(db_session)
    assert set(latest.hosts) == {host_id}
    assert latest.hosts[host_id].disk == 20.0
    sdk_host = hosts.host_to_sdk(host)
    sdk_host.has_credential = False
    assert await metrics_history.resolve_metrics_provider(sdk_host, "test-ext") is provider
    collector.store.close()


@pytest.mark.parametrize("kind", ["vm", "lxc"])
async def test_guest_with_existing_access_uses_linux_metrics(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, metrics_owner, ssh_metrics_provider, kind,
):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind=kind)]))[0]
    credential = await hosts.add_credential(
        db_session, test_settings, host_id=guest.id, kind="ssh_password", username="admin", port=22,
        secret_value="test-password",
    )
    await db_session.commit()
    host = await db_session.get(Host, guest.id)
    assert "manual_entry" not in host.host_metadata
    output = "@@fs\n/dev/vda1 ext4 1000 910 90 91% /\n/dev/vdb1 ext4 1000 600 400 60% /srv\n@@dfstatus\nok\n@@dfcomplete\n@@end\n"
    run = AsyncMock(return_value=SimpleNamespace(stdout=output))
    provider = _ProviderMetrics()
    linux = ssh_metrics_provider(SimpleNamespace(exec=SimpleNamespace(run=run)))
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, provider)
    metrics_runtime.capabilities.provide("system", MetricsProvider, linux)
    assert await metrics_history.resolve_metrics_provider(hosts.host_to_sdk(host), "test-ext") is linux
    values = (await get_host_metrics(host.id, db_session, metrics_owner)).values
    assert values["fs_used_percent:/"] == 91.0
    assert values["fs_used_percent:/srv"] == 60.0

    @asynccontextmanager
    async def same_session():
        yield db_session

    monkeypatch.setattr("nodvard_deck.db.session.session_scope", same_session)
    collector = metrics_history.MetricsCollector(
        metrics_history.MetricsStore(tmp_path / "metrics.db"), interval_s=30,
        raw_retention_s=48 * 3600, rollup_retention_s=35 * 86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    try:
        assert await collector.collect_once() == 1
        assert collector.store.latest([host.id], now, max_age_s=600)[host.id]["root_used_bytes"] == (now, 910 * 1024)
        now += metrics_history.ROLLUP_S
        collector.store.maintain(now, raw_retention_s=collector.raw_retention_s, rollup_retention_s=collector.rollup_retention_s)
        history = await get_host_metrics_history(host.id, db_session, metrics_owner, range="7d")
        assert history.source == "lattice"
        assert [(ts, value) for ts, value in zip(history.timestamps, history.series["fs_used_percent:/"]) if value is not None] == [
            (now - metrics_history.ROLLUP_S, 91.0),
        ]
        assert [(ts, value) for ts, value in zip(history.timestamps, history.series["fs_used_percent:/srv"]) if value is not None] == [
            (now - metrics_history.ROLLUP_S, 60.0),
        ]
        assert all(call.args[0].id == guest.id for call in run.await_args_list)
        assert host.credentials[0].id == credential.id and len(host.credentials) == 1
        sdk_host = hosts.host_to_sdk(host)
        sdk_host.has_credential = False
        assert await metrics_history.resolve_metrics_provider(sdk_host, "test-ext") is provider
    finally:
        collector.store.close()


@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_filesystem_metrics_require_hosts_execute(client, db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, role):
    from nodvard_deck.core import security
    from nodvard_deck.services import auth

    roles = await auth.ensure_builtin_roles(db_session)
    password = "metrics-test-password"
    user = User(username=f"metrics-{role}", password_hash=security.hash_password(password), is_active=True)
    user.roles.append(roles[role])
    db_session.add(user)
    host = await hosts.create_host(db_session, name="messwerte", address="192.0.2.20")
    await hosts.add_credential(
        db_session, test_settings, host_id=host.id, kind="ssh_password",
        username="admin", port=22, secret_value="test-password",
    )
    await db_session.commit()
    login = await client.post("/api/v1/auth/login", json={"username": user.username, "password": password})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    class _FilesystemMetrics(_SshMetrics):
        async def sample(self, host):
            return {"cpu_percent": 12.0, "fs_used_percent:/srv/example": 30.0}

    metrics_runtime.capabilities.provide("system", MetricsProvider, _FilesystemMetrics())
    collector = metrics_history.MetricsCollector(
        metrics_history.MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    try:
        collector.store.insert(host.id, int(time.time()), {"cpu_percent": 12.0, "fs_used_percent:/srv/old-example": 45.0})
        url = f"/api/v1/hosts/{host.id}/metrics"
        live = await client.get(url, headers=headers)
        history = await client.get(f"{url}/history", headers=headers)
        assert live.status_code == history.status_code == 200
        live_keys = {"cpu_percent", "fs_used_percent:/srv/example"} if role == "operator" else {"cpu_percent"}
        history_keys = {"cpu_percent", "fs_used_percent:/srv/old-example"} if role == "operator" else {"cpu_percent"}
        assert (set(live.json()["values"]), set(history.json()["series"]), set(history.json()["max"])) == (
            live_keys, history_keys, history_keys,
        )
    finally:
        await collector.stop()


@pytest.mark.parametrize("credential_kind", ["api_token", "ssh_password"])
async def test_guest_uses_provider_when_ssh_is_unavailable(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, metrics_owner, ssh_metrics_provider, credential_kind,
):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind="lxc")]))[0]
    await hosts.add_credential(
        db_session, test_settings, host_id=guest.id, kind=credential_kind, username="admin", port=22,
        secret_value="test-password",
    )
    await db_session.commit()
    run = AsyncMock(side_effect=ssh.SshAuthError("Anmeldung abgelehnt"))
    metrics_runtime.capabilities.provide("system", MetricsProvider, ssh_metrics_provider(SimpleNamespace(exec=SimpleNamespace(run=run))))
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, _GuestMetrics())
    collector = metrics_history.MetricsCollector(
        metrics_history.MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    try:
        await collector.collect_once()
        assert (await get_hosts_latest_metrics(db_session)).hosts[guest.id].cpu == 99.0
        assert (await get_host_metrics(guest.id, db_session, metrics_owner)).values == {"cpu_percent": 99.0}
        assert run.await_count == (0 if credential_kind == "api_token" else 2)
    finally:
        await collector.stop()


@pytest.fixture
async def stopped_guest_with_ssh(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime, ssh_metrics_provider,
):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    discovered = _discovered(kind="lxc")
    discovered.power_state, discovered.status = "stopped", HostStatus.DOWN
    guest = (await ctx.hosts.upsert_discovered([discovered]))[0]
    await hosts.add_credential(
        db_session, test_settings, host_id=guest.id, kind="ssh_password", username="admin", port=22, secret_value="test-password",
    )
    await db_session.commit()
    run = AsyncMock(return_value=SimpleNamespace(stdout="@@t1\n120.0\n@@end\n"))
    metrics_runtime.capabilities.provide("system", MetricsProvider, ssh_metrics_provider(SimpleNamespace(exec=SimpleNamespace(run=run))))
    provider = _GuestMetrics()
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, provider)
    collector = metrics_history.MetricsCollector(
        metrics_history.MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    try:
        yield guest, run, provider, collector
    finally:
        await collector.stop()


async def test_guest_latest_combines_partial_ssh_values_with_provider_metrics(db_session, stopped_guest_with_ssh):
    guest, run, provider, collector = stopped_guest_with_ssh
    await collector.collect_once()
    latest = (await get_hosts_latest_metrics(db_session)).hosts[guest.id]
    assert latest.uptime_s == 120.0
    assert latest.cpu == 99.0
    provider.power_state = "stopped"
    await collector.collect_once()
    assert guest.id not in (await get_hosts_latest_metrics(db_session)).hosts
    run.assert_awaited_once()


async def test_guest_live_metrics_follow_power_state_without_discovery(db_session, metrics_owner, stopped_guest_with_ssh):
    guest, run, provider, collector = stopped_guest_with_ssh
    assert (await get_host_metrics(guest.id, db_session, metrics_owner)).values == {}
    run.assert_not_awaited()

    await collector.collect_once()
    assert (await get_host_metrics(guest.id, db_session, metrics_owner)).values == {"uptime_s": 120.0}

    provider.power_state = "stopped"
    await collector.collect_once()
    assert (await get_host_metrics(guest.id, db_session, metrics_owner)).values == {}
    run.assert_awaited_once()


async def test_latest_switches_to_newer_provider_values_after_ssh_removal(
    db_session, test_settings, tmp_path, monkeypatch, metrics_runtime,
):
    _, _, ctx = _build(tmp_path, permissions=["hosts.write", "hosts.read"])
    guest = (await ctx.hosts.upsert_discovered([_discovered(kind="lxc")]))[0]
    credential = await hosts.add_credential(
        db_session, test_settings, host_id=guest.id, kind="ssh_password", username="admin", port=22, secret_value="test-password",
    )
    await db_session.commit()
    metrics_runtime.capabilities.provide("system", MetricsProvider, _SshMetrics())
    metrics_runtime.capabilities.provide("test-ext", MetricsProvider, _GuestMetrics())
    collector = metrics_history.MetricsCollector(
        metrics_history.MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    try:
        await collector.collect_once()
        assert (await get_hosts_latest_metrics(db_session)).hosts[guest.id].cpu == 12.0
        assert await hosts.delete_credential(db_session, guest.id, credential.id)
        await db_session.commit()
        now += 30
        await collector.collect_once()
        latest = (await get_hosts_latest_metrics(db_session)).hosts[guest.id]
        assert latest.cpu == 99.0 and latest.age_s == 0
    finally:
        await collector.stop()
