from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def _proxmox(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions/proxmox/src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_proxmox"):
            del sys.modules[name]


@pytest.mark.parametrize(("size", "expected"), [
    (1024209543168, "953,9 GB"),
    (128035676160, "119,2 GB"),
    (1024**4, "1 TB"),
    (1536, "1,5 KB"),
    (1024, "1 KB"),
    (0, "0 B"),
])
def test_disk_sizes_use_the_same_units_as_storage(size, expected):
    from nodvard_deck_ext_proxmox.node_health import _format_size

    assert _format_size(size) == expected


@pytest.mark.parametrize("kind", ["qemu", "lxc"])
@pytest.mark.parametrize("template", [1, "1", 0, "0"])
def test_guest_details_recognize_templates_and_locks(kind, template):
    from nodvard_deck_ext_proxmox.guest_config import summarize_config

    details = summarize_config(kind, {"ostype": "debian" if kind == "lxc" else "l26", "template": template, "lock": "backup"})
    assert details["template"] is (str(template) == "1")
    assert details["lock"] == "backup"
    assert details["os"] == ("Debian" if kind == "lxc" else "Linux")
    assert details["os_label"] == ("Debian" if kind == "lxc" else "Linux")


@pytest.mark.parametrize("kind", ["qemu", "lxc"])
@pytest.mark.parametrize(("lock", "expected"), [
    ({"reason": "backup"}, None),
    (["backup"], None),
    (42, None),
    ("", None),
    (None, None),
    ("unbekannte-sperre", "unbekannte-sperre"),
    ("x" * 256, "x" * 128),
])
def test_guest_details_return_only_short_lock_text(kind, lock, expected):
    from nodvard_deck_ext_proxmox.guest_config import summarize_config

    assert summarize_config(kind, {"lock": lock})["lock"] == expected


@pytest.mark.parametrize("kind", ["qemu", "lxc"])
@pytest.mark.parametrize(("status_lock", "config", "expected"), [
    (None, {"lock": "backup"}, "backup"),
    ("backup", {}, "backup"),
    ("backup", {"lock": "suspended"}, "backup"),
    ("x" * 256, {}, "x" * 128),
    (42, {"lock": "backup"}, "backup"),
])
@pytest.mark.asyncio
async def test_guest_details_include_status_lock(monkeypatch, kind, status_lock, config, expected):
    from nodvard_deck_ext_proxmox import guest_config

    monkeypatch.setattr(guest_config, "time", SimpleNamespace(time=lambda: 120.5), raising=False)
    status = {"status": "stopped", "lock": status_lock}
    connector = SimpleNamespace(
        guest_config=AsyncMock(return_value=config),
        **{f"{kind}_status": AsyncMock(return_value=status)},
    )

    details = await guest_config.collect_guest_details(connector, kind, "pve", "100")

    assert details["lock"] == expected
    assert details["observed_at"] == 120.5
    template = details["template_observation"]
    lock = details["lock_observation"]
    assert lock["source"] == template["source"]
    if isinstance(status_lock, str):
        assert lock["order"] > template["order"]
    else:
        assert lock["order"] == template["order"]


@pytest.mark.asyncio
async def test_sync_orders_each_guest_list_despite_wall_clock_rollback(monkeypatch, db_session):
    from nodvard_deck.ext.context import HostsHandle, _PermissionChecker
    from nodvard_deck_ext_proxmox import capabilities, guest_config

    times = iter([100.0, 90.0, 110.0, 60.0, 50.0])

    def read_time():
        return next(times)

    async def list_guests(node):
        return [{"vmid": 100, "status": "stopped", "lock": "backup"}]

    async def qemu_status(node, vmid):
        await provider.sync()
        return {"status": "stopped"}

    connector = SimpleNamespace(
        host="192.0.2.1",
        endpoint_fingerprint="lab-endpoint",
        legacy_endpoint_fingerprint="lab-endpoint",
        list_nodes=AsyncMock(return_value=[{"node": "pve", "status": "online"}]),
        list_qemu=list_guests,
        list_lxc=list_guests,
        guest_config=AsyncMock(return_value={}),
        qemu_status=qemu_status,
    )
    monkeypatch.setattr(capabilities, "build_connectors", AsyncMock(return_value={"lab": connector}))
    monkeypatch.setattr(capabilities, "time", SimpleNamespace(monotonic=capabilities.time.monotonic, time=read_time))
    monkeypatch.setattr(guest_config, "time", SimpleNamespace(time=read_time))
    hosts = HostsHandle(_PermissionChecker("proxmox", ["hosts.read", "hosts.write"]), "proxmox")
    ctx = SimpleNamespace(ext_id="proxmox", hosts=hosts)
    provider = capabilities.ProxmoxHostProvider(ctx)

    details = await guest_config.collect_guest_details(connector, "qemu", "pve", "100")
    assert details["observed_at"] == 110.0
    assert details["lock"] is None
    previous = details["lock_observation"]
    for sync_again, qemu_observed_at, lxc_observed_at in [(False, 100.0, 90.0), (True, 60.0, 50.0)]:
        if sync_again:
            await provider.sync()
        guests = {host.provider_ref: host for host in await hosts.list()}
        for kind, expected_at in [("qemu", qemu_observed_at), ("lxc", lxc_observed_at)]:
            guest = guests[f"lab/{kind}/pve/100"]
            assert guest.metadata["lock"] == "backup"
            assert guest.metadata["guest_state_observed_at"] == expected_at
            observation = guest.metadata["guest_state_observation"]
            assert observation["source"] == previous["source"]
            assert observation["order"] > previous["order"]
            previous = observation


@pytest.mark.parametrize("kind", ["qemu", "lxc"])
@pytest.mark.parametrize(("old_lock", "new_lock"), [(None, "backup"), ("backup", None)])
@pytest.mark.asyncio
async def test_overlapping_syncs_keep_latest_guest_lock(monkeypatch, db_session, kind, old_lock, new_lock):
    from nodvard_deck.ext.context import HostsHandle, _PermissionChecker
    from nodvard_deck_ext_proxmox import capabilities

    first_read = asyncio.Event()
    resume_first = asyncio.Event()
    lock = old_lock

    async def list_qemu(node):
        if node == "other" and not first_read.is_set():
            first_read.set()
            await resume_first.wait()
        return guest_rows(node, "qemu")

    async def list_lxc(node):
        return guest_rows(node, "lxc")

    def guest_rows(node, guest_kind):
        if node == "pve" and guest_kind == kind:
            return [{"vmid": 100, "status": "stopped", "lock": lock}]
        return []

    connector = SimpleNamespace(
        host="192.0.2.1",
        endpoint_fingerprint="lab-endpoint",
        legacy_endpoint_fingerprint="lab-endpoint",
        list_nodes=AsyncMock(return_value=[{"node": node, "status": "online"} for node in ("pve", "other")]),
        list_qemu=list_qemu,
        list_lxc=list_lxc,
        guest_config=AsyncMock(return_value={}),
    )
    monkeypatch.setattr(capabilities, "build_connectors", AsyncMock(return_value={"lab": connector}))
    hosts = HostsHandle(_PermissionChecker("proxmox", ["hosts.read", "hosts.write"]), "proxmox")
    ctx = SimpleNamespace(ext_id="proxmox", hosts=hosts)

    async with asyncio.TaskGroup() as runs:
        runs.create_task(capabilities.ProxmoxHostProvider(ctx).sync())
        await asyncio.wait_for(first_read.wait(), timeout=5)
        lock = new_lock
        newer = runs.create_task(capabilities.ProxmoxHostProvider(ctx).sync())
        # Ohne Serialisierung kann der zweite Abgleich den ersten beim Speichern überholen.
        await asyncio.wait({newer}, timeout=1)
        resume_first.set()

    guest = next(host for host in await hosts.list() if host.provider_ref == f"lab/{kind}/pve/100")
    assert guest.metadata["lock"] == new_lock


@pytest.mark.parametrize("ostype,expected", [
    ("debian", "Debian"), ("ubuntu", "Ubuntu"), ("alpine", "Alpine Linux"),
    ("archlinux", "Arch Linux"), ("centos", "CentOS"), ("fedora", "Fedora"),
    ("opensuse", "openSUSE"), ("gentoo", "Gentoo"), ("nixos", "NixOS"),
    ("devuan", "Devuan"), ("unmanaged", "Nicht verwaltet"), ("other", "Andere"),
    ("neu", "neu"), (None, None),
])
def test_lxc_os_names(ostype, expected):
    from nodvard_deck_ext_proxmox.guest_config import summarize_config

    details = summarize_config("lxc", {"ostype": ostype})
    assert details["os"] == expected
    assert details["os_label"] == expected
