"""Anzeigefälle aus dem vollständigen Seed."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nodvard_deck.core.demo_seed import seed_demo_data
from nodvard_deck.models import Host
from nodvard_deck.services.hosts import host_to_sdk
from sqlalchemy import select

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"


@pytest.fixture(autouse=True)
def extension_paths(monkeypatch):
    for extension in ("system", "proxmox", "backups", "docker"):
        monkeypatch.syspath_prepend(str(EXTENSIONS / extension / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_"):
            del sys.modules[name]


@pytest.mark.asyncio
async def test_seed_covers_server_and_guest_displays(db_session):
    from nodvard_deck_ext_system.demo import is_demo_host, live_info, system_info

    await seed_demo_data(db_session)
    hosts = {h.name: host_to_sdk(h) for h in (await db_session.execute(select(Host))).scalars()}
    expected = {
        "demo-nas": "server", "demo-heimserver": "hypervisor", "demo-webserver": "vm", "demo-lxc": "lxc",
        "demo-vm-aus": "vm", "demo-lxc-aus": "lxc", "demo-vorlage": "vm", "demo-pi": "server",
        "demo-sicherung": "server", "demo-testrechner": "server", "demo-helfer-alt": "server",
    }
    assert {name: h.kind for name, h in hosts.items()} == expected
    for name, host in hosts.items():
        assert is_demo_host(host)
        info, live = system_info(host), live_info(host)
        assert info["hostname"] == name
        for field in ("os", "kernel", "arch", "cpus", "cpu_percent", "mem_total", "mem_available", "uptime_s"):
            assert info[field] is not None, (name, field)
        assert live["cpu"]["total"]["percent"] == info["cpu_percent"]
        assert len(live["cpu"]["per_core"]) == info["cpus"]
        assert all(core["percent"] is not None for core in live["cpu"]["per_core"])
        assert live["memory"]["total"] > live["memory"]["used"] > 0
        assert live["network"][0]["rx_bps"] > 0
        assert live["disks"][0]["read_bps"] > 0
        assert live["filesystems"][0]["size"] > 0
        if host.kind in ("vm", "lxc"):
            assert live["temperatures"] == live["fans"] == []
            assert all(core["freq_mhz"] is None for core in live["cpu"]["per_core"])
            assert info["temperature_c"] is None
    assert hosts["demo-sicherung"].status.value == "down"
    assert hosts["demo-testrechner"].metadata["demo_helper"] == "missing"
    assert hosts["demo-helfer-alt"].metadata["demo_helper"] == "outdated"
    assert system_info(hosts["demo-pi"])["arch"] == "aarch64"
    assert live_info(hosts["demo-pi"])["temperatures"][0]["celsius"] > 0
    assert live_info(hosts["demo-pi"])["throttled"] == {"raw": "0x0", "flags": []}


@pytest.mark.asyncio
async def test_proxmox_seed_has_running_stopped_and_template_guests(db_session):
    from nodvard_deck_ext_proxmox import demo

    await seed_demo_data(db_session)
    hosts = [host_to_sdk(h) for h in (await db_session.execute(select(Host))).scalars()]
    guests = [h for h in hosts if demo.is_demo_host(h) and h.kind in ("vm", "lxc")]
    assert {(h.kind, h.status.value) for h in guests} == {
        ("vm", "up"), ("vm", "down"), ("lxc", "up"), ("lxc", "down"),
    }
    assert sum(bool(h.metadata.get("template")) for h in guests) == 1
    assert {bool(demo.snapshots(h)) for h in guests} == {True, False}
    for host in guests:
        details = demo.guest_details(host)
        assert details["cores"] > 0 and details["memory_mb"] > 0
        assert details["disks"][0]["size"] == "32G"
        assert details["networks"][0]["bridge"] == "vmbr0"
        assert details["running"] == (host.status.value == "up")
        assert demo.host_row(host)["provider_ref"].startswith("Demo/")
    assert {row["tone"] for row in demo.disks()} == {"good", "warn", "danger", "neutral"}
    assert demo.node_health()["cpu_cores"] > 0
    assert {r["tone"] for r in demo.storage()} == {"good", "warn", "danger"}
    assert {r["status"] for r in demo.tasks(100000)} == {None, "OK", "WARNINGS: 1", "No space left on device"}
    assert demo.updates(100000)["packages"][0]["version"]


@pytest.mark.asyncio
async def test_backup_demo_states_and_history(db_session):
    from nodvard_deck_ext_backups import demo

    await seed_demo_data(db_session)
    hosts = [host_to_sdk(h) for h in (await db_session.execute(select(Host))).scalars()]
    ctx = SimpleNamespace(hosts=SimpleNamespace(list=AsyncMock(return_value=hosts)))
    jobs = await demo.jobs(ctx)
    assert {j["last_status"] for j in jobs} == {"ok", "failed", "running", "unknown", "job_error"}
    assert any(j.get("last_warnings") for j in jobs)
    assert (await demo.inventory(ctx))[0]["count"] == 7
    assert (await demo.unprotected(ctx))[0]["display_vmid"] == "105"
    for job in jobs:
        assert job["read_only"] is True
        assert await demo.find_job(ctx, job["job_ref"]) == job
        history = demo.history(job)
        if job["last_status"] == "unknown":
            assert history == []
            assert demo.failure(job, None) is None
        elif job["last_status"] == "running":
            assert history[0]["finished_at"] is None


@pytest.mark.asyncio
async def test_docker_demo_has_problem_and_idle_states(db_session):
    from nodvard_deck_ext_docker import demo

    await seed_demo_data(db_session)
    host = host_to_sdk((await db_session.execute(select(Host).where(Host.name == "demo-webserver"))).scalar_one())
    rows = demo.containers(host)
    assert {r["state"] for r in rows} == {"running", "exited", "restarting", "paused", "created"}
    assert {r["tone"] for r in rows} == {"good", "warn", "danger", "neutral"}
    stack = demo.stack_overview()["stacks"][0]
    assert {r["name"] for r in rows} == {r["name"] for r in stack["containers"]}
    assert stack["total"] == len(rows)
    metrics = demo.stats(host)["data"]
    assert {r["id"] for r in rows} == set(metrics)
    for row in rows:
        if row["state"] == "running":
            assert metrics[row["id"]]["cpu_percent"] is not None
            assert metrics[row["id"]]["mem_used"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata,expanded", [
    (None, False), ({}, False), ({"demo_fixture": "server"}, False), ({"demo_fixture": "guest"}, True),
])
async def test_docker_demo_views_use_the_same_containers(metadata, expanded):
    from nodvard_deck_ext_docker import demo
    from nodvard_deck_ext_docker.stacks import DockerStacks

    host = SimpleNamespace(id="demo-web", name="demo-webserver", display_name=None, address="192.0.2.11",
                           tags=["demo", "web"], metadata=metadata)
    rows = demo.containers(host)
    expected = ["beispiel-web", "beispiel-datenbank", "beispiel-archiv"]
    if expanded:
        expected += ["beispiel-warnung", "beispiel-neustart", "beispiel-pause", "beispiel-neu"]
    assert [row["name"] for row in rows] == expected
    assert set(demo.stats(host)["data"]) == {row["id"] for row in rows}
    stacks = DockerStacks(SimpleNamespace())
    stack = (await stacks.overview(host))["stacks"][0]
    assert [row["name"] for row in stack["containers"]] == expected
    assert stack["total"] == len(expected)
    assert stack["running"] == (3 if expanded else 2)
    assert stack["problems"] == (2 if expanded else 0)
    assert await stacks.usage(host) == {
        "beispiel-stack": {"cpu_percent": 5.7 if expanded else 2.5, "mem_used": (640 if expanded else 480) * 1024**2},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("full_tag,operate_tag", [("docker", "docker-bedienen"), ("voll", "lesen")])
@pytest.mark.parametrize("mode", ["demo", "full", "operate", "both"])
async def test_seeded_docker_host_with_tags_appears_once(db_session, full_tag, operate_tag, mode):
    from nodvard_deck_ext_docker.capabilities import DockerServiceCatalog
    from nodvard_deck_ext_docker.operate import docker_hosts

    await seed_demo_data(db_session)
    hosts = [host_to_sdk(h) for h in (await db_session.execute(select(Host))).scalars()]
    host = next(h for h in hosts if h.name == "demo-webserver")
    host.tags.extend({"demo": [], "full": [full_tag], "operate": [operate_tag], "both": [full_tag, operate_tag]}[mode])

    async def list_hosts(*, tag):
        return [h for h in hosts if tag in h.tags]

    ctx = SimpleNamespace(
        settings=SimpleNamespace(get=AsyncMock(return_value={"docker_host_tag": full_tag, "docker_operate_tag": operate_tag})),
        hosts=SimpleNamespace(list=list_hosts),
    )
    assert [(h.id, operate) for h, operate in await docker_hosts(ctx)] == [(host.id, mode == "operate")]
    rows = await DockerServiceCatalog(ctx).list_services()
    assert len(rows) == len({row["id"] for row in rows}) == 7
    assert {row["host_id"] for row in rows} == {host.id}
    assert {row["state"] for row in rows} == {"running", "exited", "restarting", "paused", "created"}
    assert [row["operate_only"] for row in rows] == [mode == "operate"] * 7
