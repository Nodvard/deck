"""Proxmox-Dienste und Konfigurationsdateisystem im Server-Zustand."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import logging

import pytest
from fastapi import FastAPI
from nodvard_sdk import ActionRequest, Actor, GateDecision, GateOutcome, Host, Risk
from nodvard_sdk.actions import ActionStatus

from extension_test_support import enable_module

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "system"
UNITS = ["lxcfs.service", "pve-cluster.service", "pveproxy.service", "pvedaemon.service"]
REFUSAL = "Dieser Dienst gehört zur Virtualisierung oder Verwaltung des Servers und wird hier nicht neu gestartet."


@pytest.fixture
def system_ext(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_system import Extension, actions, live, sysinfo, warnung

    yield SimpleNamespace(Extension=Extension, actions=actions, live=live, sysinfo=sysinfo, warnung=warnung)
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_system"):
            del sys.modules[name]


@pytest.mark.asyncio
async def test_partial_provider_updates_keep_names_and_coverage(system_ext):
    from nodvard_deck_ext_system import apply_provider_updates

    class Packages(list):
        note = "Unvollständig, 1 von 10000 Paketen"

    provider = SimpleNamespace(provider_id="proxmox", host_updates=AsyncMock(return_value=Packages(["paket"])))
    ctx = SimpleNamespace(capabilities=SimpleNamespace(query=AsyncMock(return_value=[provider])))
    host = SimpleNamespace(provider_ext_id="proxmox", provider_ref="lab/node/pve")
    info = {"updates": []}
    await apply_provider_updates(ctx, host, info)
    assert info["updates"] == [{"package": "paket", "security": False}]
    assert info["updates_error"] == "Unvollständig, 1 von 10000 Paketen"


@pytest.mark.asyncio
async def test_health_widget_shares_one_refresh(system_ext, tmp_path):
    host = Host(
        id="pve", name="pve", display_name="Proxmox", address="192.0.2.10",
        provider_ext_id="proxmox", provider_ref="lab/node/pve",
    )
    started, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
    list_calls = 0

    async def hosts():
        nonlocal list_calls
        list_calls += 1
        if list_calls == 2:
            joined.set()
        return [host]

    async def packages(_ref):
        started.set()
        await release.wait()
        return []

    provider = SimpleNamespace(provider_id="proxmox", host_updates=AsyncMock(side_effect=packages))
    result = SimpleNamespace(stdout="@@os\nDebian\n@@updates\n@@end\n", stderr="", exit_code=0)
    app = FastAPI()
    ctx = SimpleNamespace(
        api=SimpleNamespace(
            include_router=lambda router, **_kwargs: app.include_router(router),
            current_actor=lambda: Actor.user("test", "test"),
        ),
        hosts=SimpleNamespace(list=hosts),
        exec=SimpleNamespace(run=AsyncMock(return_value=result), read_access=lambda _host: nullcontext()),
        capabilities=SimpleNamespace(provide=lambda _provider: None, query=AsyncMock(return_value=[provider])),
        actions=SimpleNamespace(register=lambda _spec: None),
        scheduler=SimpleNamespace(register_job=AsyncMock()),
        data_dir=tmp_path,
        logger=logging.getLogger("test"),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
        ui=Mock(),
    )
    await system_ext.Extension().setup(ctx)

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://system") as client,
        asyncio.timeout(5),
        asyncio.TaskGroup() as requests,
    ):
        first = requests.create_task(client.get("/widgets/health"))
        await started.wait()
        second = requests.create_task(client.get("/widgets/health"))
        await joined.wait()
        release.set()

    assert first.result().status_code == second.result().status_code == 200
    provider.host_updates.assert_awaited_once_with(host.provider_ref)
    ctx.exec.run.assert_awaited_once()
    assert first.result().json()["data"] == second.result().json()["data"]
    assert second.result().json()["meta"] == {"cached": True}


@pytest.mark.skipif(shutil.which("sh") is None, reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize("exit_code", [0, 100])
def test_ssh_package_query_distinguishes_empty_list_from_failure(system_ext, exit_code):
    script = system_ext.sysinfo.SCRIPT
    section = script[script.index("echo @@updates"):script.index("echo @@reboot")]
    apt = f"apt() {{ printf '%s\\n' 'Listing...'; return {exit_code}; }}\n"
    result = subprocess.run(
        [shutil.which("sh"), "-c", apt + section], capture_output=True, text=True, timeout=5, check=True,
    )
    info = system_ext.sysinfo.parse_system_info(result.stdout)

    if exit_code == 0:
        assert info["updates"] == []
        assert system_ext.sysinfo.summary_findings(info) == []
    else:
        assert info["updates"] is None
        assert system_ext.sysinfo.summary_findings(info) == [{"tone": "warn", "text": info["updates_error"]}]


@pytest.mark.parametrize("unit", UNITS)
@pytest.mark.parametrize("dashboard", [True, False, None])
def test_proxmox_services_are_not_restartable(system_ext, unit, dashboard):
    actions = system_ext.actions
    assert actions.deny_reason(unit, dashboard_host=dashboard) == REFUSAL
    assert actions.is_restartable(unit, dashboard_host=dashboard) is False


@pytest.fixture
def restart_ctx():
    host = Host(id="pve", name="pve", display_name="Proxmox", address="192.0.2.10", kind="node")
    result = SimpleNamespace(exit_code=0, stdout="@@rc=0\nactive\n", stderr="")
    return SimpleNamespace(
        hosts=SimpleNamespace(get=AsyncMock(return_value=host)),
        exec=SimpleNamespace(run=AsyncMock(return_value=result)),
        actions=SimpleNamespace(propose=AsyncMock(return_value=GateDecision(
            action_id="a1", outcome=GateOutcome.REQUIRE_CONFIRMATION, status=ActionStatus.PROPOSED, rule="test",
        ))),
        api=SimpleNamespace(current_actor=lambda: Actor.user("u1", "nico")),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", UNITS)
async def test_proxmox_restart_is_refused_before_execution(system_ext, restart_ctx, monkeypatch, unit):
    actions = system_ext.actions
    monkeypatch.setattr(actions, "check_after_restart", AsyncMock(return_value=(True, "läuft stabil.")))
    request = ActionRequest(
        action_type=actions.SERVICE_RESTART, payload={"host_id": "pve", "unit": unit},
        host_ref="pve", risk=Risk.MEDIUM, proposed_by=Actor.user("u1", "nico"), reason="Test",
    )
    executor = actions.SystemActionExecutor(restart_ctx)
    result = await executor.execute(request)
    assert result.success is False and result.error == REFUSAL
    report = await executor.dry_run(request)
    assert report.would_change is False and report.summary == REFUSAL
    restart_ctx.exec.run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", UNITS)
async def test_proxmox_restart_route_does_not_propose(system_ext, restart_ctx, unit):
    app = FastAPI()
    app.include_router(system_ext.actions.build_action_router(restart_ctx))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://system") as client:
        response = await client.post("/hosts/pve/services/restart", json={"unit": unit})
    assert response.status_code == 409
    assert response.json()["detail"] == REFUSAL
    restart_ctx.actions.propose.assert_not_awaited()
    restart_ctx.exec.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_info_keeps_proxmox_services_without_restart(client, db_session, test_settings, monkeypatch, system_ext):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.services import extensions as extensions_service

    test_settings.extensions_dir = EXT_DIR.parent
    await extensions_service.discover_and_sync(db_session, test_settings)
    await client.post("/api/v1/auth/bootstrap", json={
        "username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345",
    })
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    enabled = await enable_module(client, "/api/v1/extensions/system/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text
    created = await client.post("/api/v1/hosts", json={"name": "pve", "address": "192.0.2.10"}, headers=headers)
    assert created.status_code == 201, created.text
    host_id = created.json()["id"]
    access = await client.post(f"/api/v1/hosts/{host_id}/credentials", json={
        "kind": "ssh_password", "username": "root", "port": 22, "secret_value": "TEST-WERT", "is_default": True,
    }, headers=headers)
    assert access.status_code == 201, access.text
    output = "\n".join(["@@os", "Debian", "@@failed", *UNITS, "@@services", *UNITS, "cron.service", "@@end"])
    run = AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=output, stderr="", duration_ms=1))
    monkeypatch.setattr(get_extension_runtime().loaded["system"].ctx.exec, "run", run)
    response = await client.get(f"/api/v1/ext/system/hosts/{host_id}/info", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["failed_units"] == UNITS
    assert body["running_units"] == sorted([*UNITS, "cron.service"])
    assert body["restartable_units"] == ["cron.service"]


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize("unit", UNITS)
def test_root_helper_refuses_proxmox_services(tmp_path, unit):
    script = (EXT_DIR / "root-helper" / "system-root.sh").read_text(encoding="utf-8")
    calls = tmp_path / "calls"
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n', encoding="utf-8")
    systemctl.chmod(0o755)
    helper = tmp_path / "system-root"
    helper.write_text(script.replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"PATH={tmp_path}:/usr/bin:/bin"), encoding="utf-8")
    result = subprocess.run(["sh", str(helper), "service-restart", unit], capture_output=True, text=True, timeout=10)
    assert result.returncode == 77
    assert result.stderr.strip() == "system-root: dieser Dienst wird nicht neu gestartet"
    assert not calls.exists()


def _filesystems(system_ext, view, lines):
    if view == "live":
        return system_ext.live.parse_live("@@fs\n" + lines + "@@end\n")["filesystems"]
    if view == "warnung":
        return system_ext.warnung.parse_warn_output("@@disks\n" + lines + "@@end\n")["disks"]
    info = system_ext.sysinfo.parse_system_info("@@disks\n" + lines + "@@end\n")
    system_ext.sysinfo.apply_thresholds(info, 85, 75)
    assert system_ext.sysinfo.summary_findings(info) == [{"tone": "danger", "text": "/ zu 91 % voll"}]
    return info["disks"]


@pytest.mark.parametrize("view", ["info", "live", "warnung"])
@pytest.mark.parametrize("fstype", ["fuse", "fuse.pmxcfs", "pmxcfs"])
def test_pve_config_is_not_a_disk(system_ext, view, fstype):
    lines = (
        "/dev/mapper/pve-root ext4 1000000 910000 90000 91% /\n"
        f"/dev/fuse {fstype} 131072 125000 6072 96% /etc/pve\n"
    )
    disks = _filesystems(system_ext, view, lines)
    assert [(disk["mount"], disk["percent"]) for disk in disks] == [("/", 91.0)]


@pytest.mark.parametrize("view", ["info", "live", "warnung"])
def test_other_fuse_disks_and_real_pve_directory_stay_visible(system_ext, view):
    lines = (
        "/dev/mapper/pve-root ext4 1000000 910000 90000 91% /\n"
        "archive fuse 1000000 100000 900000 10% /mnt/archive\n"
        "mergerfs fuse.mergerfs 1000000 100000 900000 10% /mnt/data\n"
        "/dev/sdb1 ext4 1000000 100000 900000 10% /etc/pve\n"
    )
    assert {disk["mount"] for disk in _filesystems(system_ext, view, lines)} == {
        "/", "/mnt/archive", "/mnt/data", "/etc/pve",
    }
