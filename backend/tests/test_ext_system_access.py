import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nodvard_deck.services import extensions as extensions_service
from test_ext_system_lxc_cpu import LXC_CPU_SOURCE, lxc_stat  # noqa: F401

from extension_test_support import enable_module

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"


@pytest.fixture(autouse=True)
def system_path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXTENSIONS / "system" / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_system"):
            del sys.modules[name]


def test_reachability_depends_on_the_query_not_on_findings():
    from nodvard_deck_ext_system import widget_row

    host = SimpleNamespace(id="h1", name="heimserver", display_name="Heimserver")
    assert widget_row(host, None, "Anmeldung abgelehnt")["reachable"] is False
    for findings in ([], [{"tone": "danger", "text": "Dienst ausgefallen"}]):
        assert widget_row(host, {"findings": findings}, None)["reachable"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["live", "info"])
async def test_missing_access_returns_conflict_without_ssh(client, db_session, test_settings, monkeypatch, endpoint):
    from nodvard_deck.ext.runtime import get_extension_runtime

    await client.post("/api/v1/auth/bootstrap", json={
        "username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345",
    })
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    test_settings.extensions_dir = EXTENSIONS
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/system/enable", headers=headers)).status_code == 200
    ctx = get_extension_runtime().loaded["system"].ctx
    host = SimpleNamespace(id="h1", name="heimserver", display_name="Heimserver", os_family="linux", has_credential=False)
    monkeypatch.setattr(ctx.hosts, "get", AsyncMock(return_value=host))
    run = AsyncMock(side_effect=RuntimeError("Kein SSH-Zugang"))
    monkeypatch.setattr(ctx.exec, "run", run)

    response = await client.get(f"/api/v1/ext/system/hosts/h1/{endpoint}", headers=headers)

    assert response.status_code == 409
    assert "Heimserver" in response.json()["detail"]
    assert "SSH-Zugang" in response.json()["detail"]
    assert "Einstellungen → Server & Zugänge" in response.json()["detail"]
    run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["info", "live", "widgets/health"])
@pytest.mark.parametrize("guest_cpu", [False, True])
async def test_lxc_assignment_filters_node_values(
    client, db_session, test_settings, monkeypatch, endpoint, guest_cpu, lxc_stat,
):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck_ext_system.live import parse_live
    from nodvard_deck_ext_system.sysinfo import parse_system_info
    from test_ext_system import PI
    from test_ext_system_live import PI_LIVE

    await client.post("/api/v1/auth/bootstrap", json={
        "username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345",
    })
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    test_settings.extensions_dir = EXTENSIONS
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/system/enable", headers=headers)).status_code == 200
    ctx = get_extension_runtime().loaded["system"].ctx
    host = SimpleNamespace(
        id="ct", name="container", display_name="Container", address="192.0.2.10", kind="lxc",
        metadata={}, os_family="linux", has_credential=True,
    )
    monkeypatch.setattr(ctx.hosts, "get", AsyncMock(return_value=host))
    monkeypatch.setattr(ctx.hosts, "list", AsyncMock(return_value=[host]))
    output = PI_LIVE if endpoint == "live" else PI
    if guest_cpu:
        if endpoint == "live":
            for n, sample in enumerate(lxc_stat):
                stat = f"@@stat{n}"
                replacement = "\n".join([LXC_CPU_SOURCE, stat, *sample, ""])
                output = re.sub(rf"(?m)^{stat}\n(?:cpu.*\n)+", replacement, output)
        else:
            replacement = "\n".join([LXC_CPU_SOURCE, "@@cpu", lxc_stat[0][0], LXC_CPU_SOURCE, "@@cpu", lxc_stat[1][0], ""])
            output = re.sub(r"(?m)^@@cpu\n(?:cpu.*\n)+", replacement, output)
    if endpoint == "live":
        node = parse_live(output)
        assert node["temperatures"] and node["disks"] and node["cpu"]["load"]
    elif endpoint == "info":
        node = parse_system_info(output)
        assert node["temperature_c"] is not None and node["load"]
    monkeypatch.setattr(ctx.exec, "run", AsyncMock(return_value=SimpleNamespace(stdout=output, stderr="", exit_code=0)))
    path = endpoint if endpoint == "widgets/health" else f"hosts/ct/{endpoint}"

    response = await client.get(f"/api/v1/ext/system/{path}", headers=headers)

    assert response.status_code == 200
    data = response.json()
    if endpoint == "widgets/health":
        assert data["data"][0]["cpu_percent"] == (45.0 if guest_cpu else None)
    elif endpoint == "info":
        assert data["temperature_c"] is None
        assert data["load"] == []
        assert data["disks"][0]["mount"] == "/"
        assert data["cpu_percent"] == (45.0 if guest_cpu else None)
    else:
        assert data["temperatures"] == []
        assert data["disks"] == []
        assert data["filesystems"][0]["mount"] == "/"
        assert data["cpu"]["load"] == []
        if guest_cpu:
            assert data["cpu"]["total"]["percent"] == 45.0
            assert data["cpu"]["per_core"][0]["percent"] == 10.0
        else:
            assert data["cpu"]["total"] is None
            assert [core["percent"] for core in data["cpu"]["per_core"]] == [None, None]


@pytest.mark.asyncio
async def test_health_widget_keeps_other_servers_when_lxc_cpu_is_invalid(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from test_ext_system import PI

    await client.post("/api/v1/auth/bootstrap", json={
        "username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345",
    })
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    test_settings.extensions_dir = EXTENSIONS
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/system/enable", headers=headers)).status_code == 200
    ctx = get_extension_runtime().loaded["system"].ctx
    container = SimpleNamespace(
        id="ct", name="container", display_name="Container", address="192.0.2.10", kind="lxc",
        metadata={}, os_family="linux", has_credential=True,
    )
    server = SimpleNamespace(
        id="pi", name="pi", display_name="Pi", address="192.0.2.11", kind="server",
        metadata={}, os_family="linux", has_credential=True,
    )
    monkeypatch.setattr(ctx.hosts, "list", AsyncMock(return_value=[container, server]))

    async def ssh_output(host, script, *, timeout_s):
        output = f"{LXC_CPU_SOURCE}\n{LXC_CPU_SOURCE}\n{PI.replace('1215487', '²')}" if host is container else PI
        return SimpleNamespace(stdout=output, stderr="", exit_code=0)

    monkeypatch.setattr(ctx.exec, "run", ssh_output)
    response = await client.get("/api/v1/ext/system/widgets/health", headers=headers)

    assert response.status_code == 200
    rows = {row["host_id"]: row for row in response.json()["data"]}
    assert rows["ct"]["reachable"] is True
    assert rows["ct"]["cpu_percent"] is None
    assert rows["pi"]["reachable"] is True
    assert rows["pi"]["cpu_percent"] == 3.0
