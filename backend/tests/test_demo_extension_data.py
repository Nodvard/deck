"""Demo-Daten über die vorhandenen Lesepfade der Erweiterungen."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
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

from extension_test_support import enable_module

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
        settings=SimpleNamespace(declare=Mock(), get=AsyncMock(return_value={}), set=AsyncMock()),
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
    from nodvard_deck_ext_backups.connector import ProxmoxBackupApiError, TaskReadResult

    await seed_demo_data(db_session)
    client, provider = backup_read_client
    tasks = TaskReadResult()
    tasks.append({"type": "vzdump", "id": "100", "starttime": 1000, "endtime": 1100, "status": "OK"})
    tasks.loaded = tasks.total = len(tasks)
    connector = SimpleNamespace(
        list_jobs=AsyncMock(return_value=[{"id": "daily", "vmid": "100"}]),
        list_tasks=AsyncMock(return_value=tasks),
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
    assert {row["job_ref"] for row in widget.json()["data"] if row["job_ref"]} == {row["job_ref"] for row in jobs}
    assert {row["last_status"] for row in widget.json()["data"]} == {
        "ok", "failed", "running", "unknown", "job_error", "unprotected",
    }
    assert len(jobs) == 6
    errors = []
    summary = await overview._collect_backups(errors)
    assert errors == []
    assert (summary.total, summary.ok, summary.failed) == (6, 2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(("job_id", "status", "warnings"), [
    ("demo-taeglich", "ok", None), ("demo-woechentlich", "failed", None), ("demo-warnung", "ok", 1),
])
async def test_demo_backup_history_and_failure(db_session, backup_read_client, job_id, status, warnings):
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
    assert history[0].get("warnings") == warnings
    assert "warnings" not in history[1]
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
    assert len(jobs) == 6
    assert all(row.get("read_only") is True for row in jobs)
    widget = (await client.get("/widgets/summary")).json()
    assert len(widget["data"]) == 7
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


@pytest.mark.asyncio
async def test_demo_inventory_does_not_hide_an_old_real_backup(db_session, backup_read_client, tmp_path):
    from nodvard_deck_ext_backups import watch
    from nodvard_deck_ext_backups.connector import TaskReadResult

    await seed_demo_data(db_session)
    real = await hosts_service.create_host(db_session, name="echter-gast", address="real.example", kind="vm")
    real.provider_ext_id = "proxmox"
    real.provider_ref = "Demo/qemu/pve1/101"
    await db_session.commit()
    client, provider = backup_read_client
    ctx = provider._ctx
    ctx.data_dir = tmp_path
    ctx.settings.get.return_value = {"backup_max_age_days": 2, "connections": [{"name": "Demo"}]}
    ctx.notify = SimpleNamespace(send=AsyncMock(), would_suppress=AsyncMock(return_value=False))
    ctx.logger = Mock()
    old = int(watch._now()) - 10 * 86400
    tasks = TaskReadResult()
    tasks.append({"type": "vzdump", "id": "101", "starttime": old, "status": "OK", "endtime": old + 300})
    tasks.loaded = tasks.total = len(tasks)
    provider._connectors_factory.return_value = {"Demo": SimpleNamespace(
        list_jobs=AsyncMock(return_value=[{"id": "daily", "vmid": "101"}]),
        list_tasks=AsyncMock(return_value=tasks),
        not_backed_up=AsyncMock(return_value=[]),
        list_nodes=AsyncMock(return_value=[{"node": "pve1"}]),
        backup_storages=AsyncMock(return_value=[{"storage": "echter-speicher"}]),
        backup_files=AsyncMock(return_value=[{"vmid": 101, "subtype": "qemu", "volid": "backup/vzdump-qemu-101", "ctime": old}]),
    )}

    assert await watch.run_backup_watch(ctx, provider) == {"checked": 1, "notified": 1}
    ctx.notify.send.assert_awaited_once()
    inventory = await client.get("/inventory")
    assert inventory.status_code == 200, inventory.text
    assert {bool(row.get("read_only")): row["storages"] for row in inventory.json()["guests"]} == {
        False: ["echter-speicher"], True: ["demo-speicher"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_demo_unprotected_acknowledgement_is_read_only(db_session, backup_read_client, method):
    await seed_demo_data(db_session)
    client, provider = backup_read_client
    guest = (await client.get("/unprotected")).json()["guests"][0]
    path = f"/unprotected/{guest['connection']}/{guest['vmid']}/acknowledged"
    response = await client.request(method, path, **({"json": {"note": "gewollt"}} if method == "PUT" else {}))
    assert response.status_code == 404, response.text
    provider._ctx.settings.set.assert_not_awaited()
    if method == "PUT":
        provider._connectors_factory.return_value = {"Demo": SimpleNamespace(not_backed_up=AsyncMock(
            return_value=[{"vmid": 105, "name": "echter Gast", "type": "lxc"}],
        ))}
        rows = (await client.get("/unprotected")).json()["guests"]
        assert [(row["vmid"], bool(row.get("read_only"))) for row in rows] == [("105", False), (guest["vmid"], True)]
        real = await client.put("/unprotected/Demo/105/acknowledged", json={"note": "gewollt"})
        assert real.status_code == 204, real.text
        provider._ctx.settings.set.assert_awaited_once_with({
            "acknowledged_unprotected": [{"connection": "Demo", "vmid": "105", "note": "gewollt"}],
        })


async def _setup(client, db_session, test_settings, *, legacy_demo=False) -> tuple[dict[str, str], str]:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"},
    )
    token = (await client.post(
        "/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"},
    )).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    if legacy_demo:
        from nodvard_deck.core.demo_seed import DEMO_SETTING_KEY
        from nodvard_deck.services import settings as settings_service

        host_ids = []
        for i, name, state in (
            (10, "nas", "up"), (11, "webserver", "up"), (12, "heimserver", "up"),
            (13, "sicherung", "down"), (14, "testrechner", "unknown"),
        ):
            host = await hosts_service.create_host(db_session, name=f"demo-{name}", address=f"192.0.2.{i}", tags=["demo"])
            host.status = state
            host_ids.append(host.id)
        await settings_service.set_global(db_session, DEMO_SETTING_KEY, {"host_ids": host_ids})
        await db_session.commit()
        _, created = await seed_demo_data(db_session, upgrade_existing=True)
        assert created is False
    else:
        await seed_demo_data(db_session)
    await db_session.flush()
    test_settings.extensions_dir = EXTENSIONS
    await extensions_service.discover_and_sync(db_session, test_settings)
    for extension_id in ("system", "proxmox", "backups"):
        response = await enable_module(client, f"/api/v1/extensions/{extension_id}/enable", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "enabled", response.text
        assert extension_id in get_extension_runtime().loaded
    node = (await db_session.execute(select(Host).where(Host.name == "demo-heimserver"))).scalar_one()
    return headers, node.id


@pytest.mark.asyncio
async def test_seed_api_leaves_legacy_demo_hosts_unchanged(client, db_session):
    from nodvard_deck.core.demo_seed import DEMO_SETTING_KEY
    from nodvard_deck.services import settings as settings_service

    await client.post(
        "/api/v1/auth/bootstrap",
        json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"},
    )
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    host_ids = []
    for i, name in enumerate(("nas", "webserver", "heimserver", "sicherung", "testrechner"), start=10):
        host = await hosts_service.create_host(db_session, name=f"demo-{name}", address=f"192.0.2.{i}")
        host_ids.append(host.id)
    record = {"host_ids": host_ids}
    await settings_service.set_global(db_session, DEMO_SETTING_KEY, record)
    await db_session.commit()

    response = await client.post("/api/v1/demo/seed", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["created"] is False
    assert response.json()["hosts"] == len(host_ids)
    rows = (await db_session.execute(select(Host))).scalars().all()
    assert {host.id for host in rows} == set(host_ids)
    assert all(host.kind is None and not host.host_metadata for host in rows)
    assert await settings_service.get_global(db_session, DEMO_SETTING_KEY) == record
    audit = await client.get("/api/v1/audit", params={"action": "system.demo.seeded"}, headers=headers)
    assert audit.status_code == 200 and audit.json() == []


@pytest.mark.asyncio
async def test_legacy_demo_hosts_are_added_once(client, db_session, test_settings):
    headers, _ = await _setup(client, db_session, test_settings, legacy_demo=True)
    status = await client.get("/api/v1/demo", headers=headers)
    assert status.json()["hosts"] == 11
    hosts = (await client.get("/api/v1/hosts", headers=headers)).json()
    new_host = next(row for row in hosts if row["name"] == "demo-pi")
    assert (await client.delete(f"/api/v1/hosts/{new_host['id']}", headers=headers)).status_code == 204
    status_, created = await seed_demo_data(db_session, upgrade_existing=True)
    assert status_.hosts == 10 and created is False
    assert (await client.post("/api/v1/demo/seed", headers=headers)).json()["hosts"] == 10
    assert (await client.delete("/api/v1/demo", headers=headers)).json()["removed_hosts"] == 10


@pytest.mark.asyncio
async def test_proxmox_hosts_use_public_guest_observations(client, db_session, test_settings):
    headers, _ = await _setup(client, db_session, test_settings)
    guest = await hosts_service.create_host(db_session, name="echte-vm", address="real.example", kind="vm", tags=["proxmox"])
    guest.provider_ext_id = "proxmox"
    guest.provider_ref = "primary/qemu/pve1/201"
    guest.host_metadata = {
        "lock": "backup", "guest_state_observed_at": 1700000000.5,
        "guest_state_observation": {"source": "pve1", "order": 15},
    }
    await db_session.commit()

    core = await client.get(f"/api/v1/hosts/{guest.id}", headers=headers)
    assert core.status_code == 200, core.text
    assert core.json()["metadata"] == {
        "template": False, "lock": "backup", "observed_at": 1700000000.5,
        "observation": {"source": "pve1", "order": 15},
    }
    response = await client.get("/api/v1/ext/proxmox/hosts", headers=headers)
    assert response.status_code == 200, response.text
    row = next(item for item in response.json() if item["id"] == guest.id)
    assert row["metadata"] == core.json()["metadata"]


@pytest.mark.asyncio
async def test_proxmox_examples_do_not_use_the_real_task_limit(client, db_session, test_settings, monkeypatch):
    from nodvard_deck_ext_proxmox import tasks

    headers, _ = await _setup(client, db_session, test_settings)
    upid = "UPID:demo-heimserver:0002:B:2:vzdump:101:root@pam:"
    connector = SimpleNamespace(
        list_nodes=AsyncMock(return_value=[{"node": "demo-heimserver"}]),
        node_tasks=AsyncMock(return_value=[
            {"upid": upid, "type": "vzdump", "id": "101", "status": "OK", "starttime": 1, "endtime": 2},
        ]),
    )
    monkeypatch.setattr(tasks, "build_connectors", AsyncMock(return_value={"Demo": connector}))

    response = await client.get("/api/v1/ext/proxmox/tasks", headers=headers, params={"limit": 1})
    assert response.status_code == 200, response.text
    assert [task["upid"] for task in response.json()["tasks"]] == [upid]

    response = await client.get("/api/v1/ext/proxmox/tasks", headers=headers, params={"limit": 2})
    assert response.status_code == 200, response.text
    example, real = response.json()["tasks"]
    assert example["example"] is True
    assert example["guest_id"] == real["guest_id"] == "101"
    assert real["upid"] == upid and not real.get("example")


@pytest.mark.asyncio
async def test_proxmox_task_log_supports_a_connection_named_demo(client, db_session, test_settings, monkeypatch):
    from nodvard_deck_ext_proxmox import config, tasks

    headers, _ = await _setup(client, db_session, test_settings)
    upid = "UPID:pve1:0002:B:2:qmstart:100:root@pam:"
    connector = SimpleNamespace(
        list_nodes=AsyncMock(return_value=[{"node": "pve1"}]),
        node_tasks=AsyncMock(return_value=[{"upid": upid, "type": "qmstart", "status": "OK", "starttime": 1, "endtime": 2}]),
        task_log=AsyncMock(return_value=[{"n": 1, "t": "echtes Protokoll"}]),
    )
    connectors = AsyncMock(return_value={"Demo": connector})
    monkeypatch.setattr(config, "build_connectors", connectors)
    monkeypatch.setattr(tasks, "build_connectors", connectors)
    listed = (await client.get("/api/v1/ext/proxmox/tasks", headers=headers)).json()["tasks"]
    assert any(task["upid"] == upid and task["connection"] == "Demo" for task in listed)
    response = await client.get("/api/v1/ext/proxmox/tasks/Demo/pve1/log", headers=headers, params={"upid": upid})
    assert response.status_code == 200, response.text
    assert response.json() == {"lines": ["echtes Protokoll"]}
    connector.task_log.assert_awaited_once_with("pve1", upid)

    example = next(task for task in listed if task["node"] == "demo-heimserver")
    log = await client.get(
        f"/api/v1/ext/proxmox/tasks/{example['connection']}/{example['node']}/log",
        headers=headers, params={"upid": example["upid"]},
    )
    assert log.status_code == 200, log.text
    assert log.json()["lines"][0] == "Beispiel-Sicherung gestartet"
    connector.task_log.assert_awaited_once()


@pytest.mark.asyncio
async def test_proxmox_updates_distinguish_example_and_real_node(client, db_session, test_settings, monkeypatch):
    from nodvard_deck_ext_proxmox import updates
    from nodvard_deck_ext_proxmox.connector import ProxmoxApiError

    headers, _ = await _setup(client, db_session, test_settings)
    connector = SimpleNamespace(
        list_nodes=AsyncMock(side_effect=ProxmoxApiError("Verbindung unterbrochen")),
        apt_updates=AsyncMock(return_value=[]),
        node_status=AsyncMock(return_value={}),
        apt_versions=AsyncMock(return_value=[]),
        node_tasks=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(updates, "build_connectors", AsyncMock(return_value={"Demo": connector}))

    widget = await client.get("/api/v1/ext/proxmox/widgets/updates", headers=headers)
    assert widget.status_code == 200, widget.text
    assert {bool(row.get("example")): row["badge"] for row in widget.json()["data"]} == {
        True: "1", False: "nicht erreichbar",
    }

    connector.list_nodes.side_effect = None
    connector.list_nodes.return_value = [{"node": "demo-heimserver", "status": "online"}]
    response = await client.get("/api/v1/ext/proxmox/updates", headers=headers)
    assert response.status_code == 200, response.text
    rows = response.json()["nodes"]
    assert {(row["connection"], row["node"]) for row in rows} == {("Demo", "demo-heimserver")}
    assert {bool(row.get("example")): row["count"] for row in rows} == {True: 1, False: 0}


@pytest.mark.asyncio
async def test_latest_metrics_include_running_demo_guests_without_ssh(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.core import metrics_history

    headers, _ = await _setup(client, db_session, test_settings)
    hosts = {h.name: h.id for h in (await db_session.execute(select(Host))).scalars()}
    store = metrics_history.MetricsStore(test_settings.data_dir / "latest-test.db")
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)
    run = AsyncMock(side_effect=AssertionError("Beispielmesswerte brauchen keinen SSH-Zugang"))
    monkeypatch.setattr(get_extension_runtime().loaded["system"].ctx.exec, "run", run)

    @asynccontextmanager
    async def same_session():
        yield db_session

    monkeypatch.setattr("nodvard_deck.db.session.session_scope", same_session)
    try:
        assert await collector.collect_once() == 0
        response = await client.get("/api/v1/hosts/metrics/latest", headers=headers)
        assert response.status_code == 200, response.text
        latest = response.json()["hosts"]
        for name in ("demo-webserver", "demo-lxc"):
            assert latest[hosts[name]]["cpu"] == 22.0
            assert latest[hosts[name]]["mem"] == 37.5
        assert hosts["demo-lxc-aus"] not in latest
        assert store.latest(hosts.values(), int(metrics_history.time.time()), max_age_s=600) == {}
        adopted = await client.patch(f"/api/v1/hosts/{hosts['demo-webserver']}", headers=headers, json={"address": "real.example"})
        assert adopted.status_code == 200, adopted.text
        response = await client.get("/api/v1/hosts/metrics/latest", headers=headers)
        assert response.status_code == 200, response.text
        assert hosts["demo-webserver"] not in response.json()["hosts"]
        run.assert_not_awaited()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_adopted_demo_node_history_only_has_real_samples(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.core import metrics_history

    headers, host_id = await _setup(client, db_session, test_settings)
    await db_session.commit()
    clock = SimpleNamespace(time=lambda: 1700000010, monotonic=metrics_history.time.monotonic)
    monkeypatch.setattr(metrics_history, "time", clock)
    store = metrics_history.MetricsStore(test_settings.data_dir / "history-test.db")
    collector = metrics_history.MetricsCollector(store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)

    @asynccontextmanager
    async def same_session():
        yield db_session

    monkeypatch.setattr("nodvard_deck.db.session.session_scope", same_session)
    metrics_path = f"/api/v1/hosts/{host_id}/metrics"
    try:
        live = await client.get(metrics_path, headers=headers)
        assert live.json()["values"]["cpu_percent"] == 22.0
        await collector.collect_once()
        assert (await client.patch(f"/api/v1/hosts/{host_id}", headers=headers, json={"address": "real.example"})).status_code == 200
        credential = await client.post(f"/api/v1/hosts/{host_id}/credentials", headers=headers, json={
            "kind": "ssh_password", "username": "test", "secret_value": "example-password", "port": 22,
        })
        assert credential.status_code == 201, credential.text
        ctx = get_extension_runtime().loaded["system"].ctx
        stdout = "@@stat0\ncpu 100 0 0 900 0\n@@stat1\ncpu 163 0 0 937 0\n@@end\n"
        run = AsyncMock(return_value=SimpleNamespace(stdout=stdout))
        monkeypatch.setattr(ctx.exec, "run", run)
        now = int(metrics_history.time.time()) + 60
        clock.time = lambda: now
        monkeypatch.setattr("time.time", lambda: now)
        stored = await collector.collect_once()
        response = await client.get(f"{metrics_path}/history", headers=headers)
        assert response.status_code == 200, response.text
        assert [v for v in response.json()["series"]["cpu_percent"] if v is not None] == [63.0]
        assert stored == 1
        run.assert_awaited_once()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_overview_shows_both_example_helper_states(client, db_session, test_settings):
    headers, _ = await _setup(client, db_session, test_settings)
    response = await client.get("/api/v1/overview", headers=headers)
    assert response.status_code == 200, response.text
    hints = {row["host_name"]: row["example_note"] for row in response.json()["helper_hints"]}
    assert hints == {
        "Beispiel-Testrechner": "Hilfsskript fehlt. Lesende Systemabfragen sind ohne Hilfsskript möglich.",
        "Beispiel mit altem Hilfsskript": "Hilfsskript ist veraltet. Lesende Systemabfragen sind weiterhin möglich.",
    }
    host_id = next(row["host_id"] for row in response.json()["helper_hints"] if row["host_name"] == "Beispiel-Testrechner")
    adopted = await client.patch(f"/api/v1/hosts/{host_id}", headers=headers, json={"address": "real.example"})
    assert adopted.status_code == 200, adopted.text
    response = await client.get("/api/v1/overview", headers=headers)
    assert [row["host_name"] for row in response.json()["helper_hints"]] == ["Beispiel mit altem Hilfsskript"]


@pytest.mark.asyncio
async def test_overview_prefers_saved_helper_check_over_example_hint(client, db_session, test_settings):
    from nodvard_deck.services import helper_hints

    headers, _ = await _setup(client, db_session, test_settings)
    host = (await db_session.execute(select(Host).where(Host.name == "demo-testrechner"))).scalar_one()
    await helper_hints.record(db_session, host.id, {}, removable=True)
    await db_session.commit()

    response = await client.get("/api/v1/overview", headers=headers)
    assert response.status_code == 200, response.text
    hints = [row for row in response.json()["helper_hints"] if row["host_id"] == host.id]
    assert len(hints) == 1
    assert hints[0]["full_rule_removable"] is True
    assert hints[0]["example_note"] is None

    assert await helper_hints.dismiss(db_session, host.id)
    await db_session.commit()
    response = await client.get("/api/v1/overview", headers=headers)
    assert host.id not in {row["host_id"] for row in response.json()["helper_hints"]}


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
        assert host_id not in {row["host_id"] for row in widget.json()["data"]}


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
        ("/api/v1/ext/proxmox/widgets/overview", lambda body: {row["kind"] for row in body["data"]} == {"hypervisor", "vm", "lxc"}),
        ("/api/v1/ext/system/widgets/health", lambda body: body["data"][0]["cpu_percent"] == 22.0),
        ("/api/v1/ext/system/hosts/{host_id}/info", lambda body: body["running_units"] == ["beispiel-web.service", "cron.service"] and body["failed_units"] == ["beispiel-sync.service"]),
        ("/api/v1/ext/system/hosts/{host_id}/live", lambda body: body["cpu"]["total"]["percent"] == 22.0),
        ("/api/v1/ext/backups/jobs", lambda body: {row["last_status"] for row in body} == {"ok", "failed", "running", "unknown", "job_error"}),
        ("/api/v1/ext/backups/widgets/summary", lambda body: {row["last_status"] for row in body["data"]} == {"ok", "failed", "running", "unknown", "job_error", "unprotected"}),
        ("/api/v1/overview", lambda body: (body["backups"]["total"], body["backups"]["ok"], body["backups"]["failed"]) == (6, 2, 1)),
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
        "/api/v1/ext/proxmox/hosts",
        "/api/v1/ext/proxmox/widgets/overview",
        "/api/v1/ext/proxmox/widgets/disks",
        "/api/v1/ext/proxmox/widgets/node-load",
        "/api/v1/ext/proxmox/storage",
        "/api/v1/ext/proxmox/updates",
        "/api/v1/ext/proxmox/tasks",
        f"/api/v1/ext/proxmox/nodes/{host_id}/health",
        "/api/v1/ext/system/widgets/health",
        f"/api/v1/ext/system/hosts/{host_id}/info",
        f"/api/v1/ext/system/hosts/{host_id}/live",
        "/api/v1/ext/backups/jobs",
        "/api/v1/ext/backups/widgets/summary",
        "/api/v1/ext/backups/inventory",
        "/api/v1/ext/backups/unprotected",
        "/api/v1/ext/backups/jobs/Demo--demo-taeglich--101/history",
        "/api/v1/ext/backups/jobs/Demo--demo-woechentlich--101/history",
        "/api/v1/ext/backups/jobs/Demo--demo-woechentlich--101/failure",
    ):
        response = await client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        if path.endswith("/widgets/health"):
            assert len(response.json()["data"]) == 11
            row = response.json()["data"][0]
            assert row["host_id"] == host_id
            assert row["reachable"] is True
            assert row["cpu_percent"] == 22.0
            assert row["mem_percent"] == 38
    for spy in calls:
        spy.assert_not_called()


@pytest.mark.asyncio
async def test_demo_guest_pages_use_the_seeded_guest_kind(client, db_session, test_settings, monkeypatch):
    headers, _ = await _setup(client, db_session, test_settings)
    ctx = get_extension_runtime().loaded["system"].ctx
    transport = AsyncMock(side_effect=AssertionError("Beispiel-Server braucht keinen SSH-Zugriff"))
    monkeypatch.setattr(ctx.exec, "run", transport)
    response = await client.get("/api/v1/ext/proxmox/hosts", headers=headers)
    assert response.status_code == 200, response.text
    hosts = response.json()
    assert len(hosts) == 6
    assert {h["kind"] for h in hosts} == {"hypervisor", "vm", "lxc"}
    for host in hosts:
        if host["kind"] not in ("vm", "lxc"):
            continue
        details = await client.get(f"/api/v1/ext/proxmox/guests/{host['id']}/details", headers=headers)
        assert details.status_code == 200, details.text
        assert details.json()["kind"] == ("lxc" if host["kind"] == "lxc" else "qemu")
        live = await client.get(f"/api/v1/ext/system/hosts/{host['id']}/live", headers=headers)
        if host["status"] == "down":
            assert live.status_code == 502
            continue
        assert live.status_code == 200, live.text
        assert len(live.json()["cpu"]["per_core"]) == 4
        assert live.json()["temperatures"] == []
        metrics = await client.get(f"/api/v1/hosts/{host['id']}/metrics", headers=headers)
        assert metrics.status_code == 200, metrics.text
        values = metrics.json()["values"]
        for field in ("cpu_percent", "mem_used_bytes", "mem_total_bytes", "root_used_bytes", "root_total_bytes",
                      "net_in_bps", "net_out_bps", "uptime_s"):
            assert values[field] > 0, (host["name"], field)
    transport.assert_not_called()
