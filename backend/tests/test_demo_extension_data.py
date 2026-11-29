"""Demo-Daten über die vorhandenen Lesepfade der Erweiterungen."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_deck.core.demo_seed import seed_demo_data
from nodvard_deck.ext.runtime import get_extension_runtime
from nodvard_deck.models import Host
from nodvard_deck.services import extensions as extensions_service
from nodvard_deck.services import hosts as hosts_service
from sqlalchemy import select

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"


@pytest.fixture(autouse=True)
def _extension_paths(monkeypatch):
    for extension_id in ("system", "proxmox", "backups"):
        monkeypatch.syspath_prepend(str(EXTENSIONS / extension_id / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_"):
            del sys.modules[name]


@pytest_asyncio.fixture
async def backup_read_client(db_session):
    from nodvard_deck_ext_backups import Extension

    app = FastAPI()

    async def list_hosts():
        return [hosts_service.host_to_sdk(host) for host in await hosts_service.list_hosts(db_session)]

    ctx = SimpleNamespace(
        hosts=SimpleNamespace(list=list_hosts),
        api=SimpleNamespace(
            current_actor=lambda: None,
            include_router=lambda router, **_: app.include_router(router),
        ),
        settings=SimpleNamespace(declare=Mock(), get=AsyncMock(return_value={})),
        capabilities=Mock(), actions=Mock(), ui=Mock(),
        scheduler=SimpleNamespace(register_job=AsyncMock()),
    )
    extension = Extension()
    await extension.setup(ctx)
    extension._provider._connectors_factory = AsyncMock(return_value={})
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client:
        yield client, extension._provider


@pytest.mark.asyncio
@pytest.mark.parametrize("last_status", ["ok", "unreachable"])
async def test_demo_jobs_do_not_replace_provider_rows(db_session, backup_read_client, last_status):
    from nodvard_deck_ext_backups.connector import ProxmoxBackupApiError

    await seed_demo_data(db_session)
    client, provider = backup_read_client
    connector = SimpleNamespace(
        list_jobs=AsyncMock(return_value=[{"id": "daily", "vmid": "100"}]),
        list_tasks=AsyncMock(return_value=[{
            "type": "vzdump", "id": "100", "starttime": 1000, "endtime": 1100, "status": "OK",
        }]),
    )
    if last_status == "unreachable":
        connector.list_jobs.side_effect = ProxmoxBackupApiError("Nicht erreichbar")
    provider._connectors_factory.return_value = {"primary": connector}
    response = await client.get("/jobs")
    assert response.status_code == 200, response.text
    real_rows = [row for row in response.json() if row["connection"] == "primary"]
    assert len(real_rows) == 1
    assert real_rows[0]["last_status"] == last_status
    connector.list_jobs.assert_awaited_once()


@pytest.mark.asyncio
async def test_demo_jobs_without_guest_are_empty(db_session, backup_read_client):
    await seed_demo_data(db_session)
    guest = (await db_session.execute(select(Host).where(Host.name == "demo-webserver"))).scalar_one()
    await hosts_service.delete_host(db_session, guest.id)
    client, provider = backup_read_client
    response = await client.get("/jobs")
    assert response.status_code == 200, response.text
    assert response.json() == []
    provider._connectors_factory.assert_awaited_once()


@pytest.mark.asyncio
async def test_demo_backup_list_widget_and_overview_agree(db_session, backup_read_client, monkeypatch):
    from nodvard_deck.api.v1 import overview

    await seed_demo_data(db_session)
    client, provider = backup_read_client
    monkeypatch.setattr(overview, "get_extension_runtime", lambda: SimpleNamespace(
        capabilities=SimpleNamespace(query=lambda _: [provider]),
    ))
    jobs = (await client.get("/jobs")).json()
    widget = await client.get("/widgets/summary")
    assert widget.status_code == 200, widget.text
    assert {row["job_ref"] for row in widget.json()["data"]} == {row["job_ref"] for row in jobs}
    assert len(jobs) == 2
    errors = []
    summary = await overview._collect_backups(errors)
    assert errors == []
    assert (summary.total, summary.ok, summary.failed) == (2, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("job_id,status", [("demo-taeglich", "ok"), ("demo-woechentlich", "failed")])
async def test_demo_backup_history_and_failure(db_session, backup_read_client, job_id, status):
    await seed_demo_data(db_session)
    client, provider = backup_read_client
    job_ref = f"Demo--{job_id}--101"
    job = next(row for row in (await client.get("/jobs")).json() if row["job_ref"] == job_ref)
    provider._connectors_factory.reset_mock()
    response = await client.get(f"/jobs/{job_ref}/history")
    assert response.status_code == 200, response.text
    history = response.json()
    assert len(history) == 2
    assert history[0]["status"] == status
    assert history[0]["started_at"] == job["last_run_at"]
    assert history[0]["started_at"] > history[1]["started_at"]
    latest_ok = history[1] if status == "failed" else history[0]
    assert latest_ok["finished_at"] == job["last_ok_at"]
    failure = await client.get(f"/jobs/{job_ref}/failure")
    if status == "failed":
        assert failure.status_code == 200, failure.text
        cause = failure.json()
        assert cause["upid"] == history[0]["upid"]
        assert cause["key"] == "no_space"
        assert cause["what"] and cause["todo"] and cause["detail"]
        selected = await client.get(f"/jobs/{job_ref}/failure", params={"upid": cause["upid"]})
        assert selected.json() == cause
    else:
        assert failure.status_code == 404, failure.text
    unknown = await client.get(f"/jobs/{job_ref}/failure", params={"upid": "unknown"})
    assert unknown.status_code == 404, unknown.text
    provider._connectors_factory.assert_not_awaited()


@pytest.mark.asyncio
async def test_demo_backup_actions_are_read_only(db_session, backup_read_client):
    await seed_demo_data(db_session)
    client, provider = backup_read_client
    jobs = (await client.get("/jobs")).json()
    assert len(jobs) == 2
    assert all(row.get("read_only") is True for row in jobs)
    widget = (await client.get("/widgets/summary")).json()
    assert len(widget["data"]) == 2
    assert all(not row["can_retry"] and not row["can_backup_now"] for row in widget["data"])
    provider._connectors_factory.reset_mock()
    for job in jobs:
        for suffix, body in (("retry", {}), ("edit", {"changes": {"enabled": False}})):
            response = await client.post(f"/jobs/{job['job_ref']}/{suffix}", json=body)
            assert response.status_code == 404, response.text
            assert "Beispieldaten" in response.json()["detail"]
    provider._connectors_factory.assert_not_awaited()


@pytest.mark.asyncio
async def test_demo_backup_watch_sends_no_notifications(db_session, backup_read_client, tmp_path):
    from nodvard_deck_ext_backups.watch import run_backup_watch

    await seed_demo_data(db_session)
    _, provider = backup_read_client
    ctx = provider._ctx
    ctx.data_dir = tmp_path
    ctx.notify = SimpleNamespace(send=AsyncMock(), would_suppress=AsyncMock(return_value=False))
    ctx.logger = Mock()
    result = await run_backup_watch(ctx, provider)
    assert result == {"checked": 0, "notified": 0}
    ctx.notify.send.assert_not_called()
    ctx.logger.warning.assert_not_called()


async def _setup(client, db_session, test_settings, *, legacy_demo=False) -> tuple[dict[str, str], str]:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"},
    )
    token = (await client.post(
        "/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"},
    )).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    await seed_demo_data(db_session)
    if legacy_demo:
        for host in (await db_session.execute(select(Host))).scalars():
            host.kind = None
            host.host_metadata = {}
        await db_session.commit()
        response = await client.post("/api/v1/demo/seed", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["created"] is False
    await db_session.flush()
    test_settings.extensions_dir = EXTENSIONS
    await extensions_service.discover_and_sync(db_session, test_settings)
    for extension_id in ("system", "proxmox", "backups"):
        response = await client.post(f"/api/v1/extensions/{extension_id}/enable", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "enabled", response.text
        assert extension_id in get_extension_runtime().loaded
    node = (await db_session.execute(select(Host).where(Host.name == "demo-heimserver"))).scalar_one()
    return headers, node.id


@pytest.mark.asyncio
async def test_adopted_demo_node_uses_real_read_paths(client, db_session, test_settings):
    headers, host_id = await _setup(client, db_session, test_settings)
    before = await client.get("/api/v1/ext/system/widgets/health", headers=headers)
    assert before.status_code == 200, before.text
    assert before.json()["data"][0]["host_id"] == host_id
    patched = await client.patch(
        f"/api/v1/hosts/{host_id}", json={"address": "10.0.0.50"}, headers=headers,
    )
    assert patched.status_code == 200, patched.text
    for remove_demo in (False, True):
        if remove_demo:
            removed = await client.delete("/api/v1/demo", headers=headers)
            assert removed.status_code == 200, removed.text
            assert removed.json()["kept_hosts"] == 1
        for suffix in ("info", "live"):
            response = await client.get(f"/api/v1/ext/system/hosts/{host_id}/{suffix}", headers=headers)
            assert response.status_code == 409, response.text
        widget = await client.get("/api/v1/ext/system/widgets/health", headers=headers)
        assert widget.status_code == 200, widget.text
        assert widget.json()["data"] == []


@pytest.mark.asyncio
async def test_backup_list_survives_deleted_demo_guest(client, db_session, test_settings):
    headers, _ = await _setup(client, db_session, test_settings)
    guest = (await db_session.execute(select(Host).where(Host.name == "demo-webserver"))).scalar_one()
    deleted = await client.delete(f"/api/v1/hosts/{guest.id}", headers=headers)
    assert deleted.status_code == 204, deleted.text
    response = await client.get("/api/v1/ext/backups/jobs", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == []


def test_demo_cpu_matches_live_fixture():
    from nodvard_deck_ext_system.demo import live_info, system_info

    assert system_info()["cpu_percent"] == live_info()["cpu"]["total"]["percent"] == 22.0


@pytest.mark.parametrize("address,provider,expected", [
    ("192.0.2.12", None, True),
    ("10.0.0.50", None, False),
    ("192.0.2.12", "proxmox", False),
    ("real.example", None, False),
])
def test_system_demo_detection_tracks_host_state(address, provider, expected):
    from nodvard_deck_ext_system.demo import is_demo_host
    from nodvard_sdk import Host as SdkHost

    host = SdkHost(
        id="adopted", name="adopted", display_name="Adopted", address=address, provider_ext_id=provider,
        metadata={"demo_fixture": "node"},
    )
    assert is_demo_host(host) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_demo", [False, True])
@pytest.mark.parametrize(
    ("path", "check"),
    [
        ("/api/v1/ext/proxmox/widgets/overview", lambda body: {row["kind"] for row in body["data"]} == {"hypervisor", "vm"}),
        ("/api/v1/ext/system/widgets/health", lambda body: body["data"][0]["cpu_percent"] == 22.0),
        ("/api/v1/ext/system/hosts/{host_id}/info", lambda body: body["running_units"] == ["beispiel-web.service", "cron.service"] and body["failed_units"] == ["beispiel-sync.service"]),
        ("/api/v1/ext/system/hosts/{host_id}/live", lambda body: body["cpu"]["total"]["percent"] == 22.0),
        ("/api/v1/ext/backups/jobs", lambda body: {row["last_status"] for row in body} == {"ok", "failed"}),
        ("/api/v1/ext/backups/widgets/summary", lambda body: {row["last_status"] for row in body["data"]} == {"ok", "failed"}),
        ("/api/v1/overview", lambda body: (body["backups"]["total"], body["backups"]["ok"], body["backups"]["failed"]) == (2, 1, 1)),
    ],
)
async def test_demo_read_paths_show_fixture_data(client, db_session, test_settings, path, check, legacy_demo):
    from nodvard_deck.api.v1 import overview

    headers, host_id = await _setup(client, db_session, test_settings, legacy_demo=legacy_demo)
    overview.reset_cache()
    try:
        response = await client.get(path.format(host_id=host_id), headers=headers)
    finally:
        overview.reset_cache()
    assert response.status_code == 200, response.text
    assert check(response.json())


@pytest.mark.asyncio
async def test_demo_read_paths_do_not_call_external_services(client, db_session, test_settings, monkeypatch):
    headers, host_id = await _setup(client, db_session, test_settings)

    runtime = get_extension_runtime()
    calls = []
    for loaded in runtime.loaded.values():
        for handle, methods in ((loaded.ctx.exec, ("run",)), (loaded.ctx.http, ("get", "post", "request"))):
            for method in methods:
                spy = AsyncMock(side_effect=AssertionError("Demo-Lesepfad darf keinen externen Dienst aufrufen"))
                monkeypatch.setattr(handle, method, spy)
                calls.append(spy)
    for path in (
        "/api/v1/ext/proxmox/widgets/overview",
        "/api/v1/ext/system/widgets/health",
        f"/api/v1/ext/system/hosts/{host_id}/info",
        f"/api/v1/ext/system/hosts/{host_id}/live",
        "/api/v1/ext/backups/jobs",
        "/api/v1/ext/backups/widgets/summary",
        "/api/v1/ext/backups/jobs/Demo--demo-taeglich--101/history",
        "/api/v1/ext/backups/jobs/Demo--demo-woechentlich--101/history",
        "/api/v1/ext/backups/jobs/Demo--demo-woechentlich--101/failure",
    ):
        response = await client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        if path.endswith("/widgets/health"):
            assert len(response.json()["data"]) == 1
            row = response.json()["data"][0]
            assert row["host_id"] == host_id
            assert row["reachable"] is True
            assert row["cpu_percent"] == 22.0
            assert row["mem_percent"] == 38
    for spy in calls:
        spy.assert_not_called()
