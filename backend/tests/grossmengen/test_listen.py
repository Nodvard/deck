from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import Response
from nodvard_deck.models import Host
from nodvard_deck.models.infra import HostTag
from nodvard_sdk import FileEntry, Page
from nodvard_sdk import Host as SdkHost
from sqlalchemy.ext.asyncio import AsyncSession
from test_api_files import _FakeFileSource, _register
from test_hosts_api import _auth_header, _bootstrap_owner


@pytest.fixture
def hosts():
    return [SdkHost(id=f"h{i:02}", name=f"server-{i:02}", display_name=f"Server {i:02}",
                    address=f"192.0.2.{i + 1}", os_family="linux", has_credential=True)
            for i in range(50)]


@pytest.mark.parametrize("ext_id", ["docker", "system"])
async def test_extension_settings_nutzen_testdatenbank(ext_id, extension_api, monkeypatch):
    from nodvard_deck.db import session

    def standarddatenbank():
        pytest.fail("Die Erweiterung darf die Standarddatenbank nicht öffnen.")

    monkeypatch.setattr(session, "get_settings", standarddatenbank)
    assert session.get_engine().url.database == ":memory:"
    _, _, ctx, _ = await extension_api(ext_id)
    assert isinstance(await ctx.settings.get(), dict)


async def test_hosts_und_500_gaeste(client, db_session, extension_api, measured_get, hosts):
    headers = _auth_header(await _bootstrap_owner(client))
    db_session.add_all([Host(id=h.id, name=h.name, address=h.address) for h in hosts])
    await db_session.commit()
    listed = await measured_get(client, "/api/v1/hosts", headers=headers)
    assert {h["id"] for h in listed} == {h.id for h in hosts}
    assert len(listed) == 50

    _, _, _, api = await extension_api("proxmox")
    guests = [Host(id=f"g{i:03}", name=f"gast-{i:03}", display_name=f"Gast {i:03}", address="",
                   kind="vm" if i % 2 == 0 else "lxc", provider_ext_id="proxmox",
                   provider_ref=f"test/{'qemu' if i % 2 == 0 else 'lxc'}/pve/{i + 100}",
                   tags=[HostTag(tag="proxmox", managed_by_ext_id="proxmox")])
              for i in range(500)]
    db_session.add_all(guests)
    await db_session.commit()
    listed = await measured_get(api, "/api/v1/ext/proxmox/hosts")
    widget = await measured_get(api, "/api/v1/ext/proxmox/widgets/overview")
    assert len(listed) == len(widget["data"]) == 500
    assert {h["id"] for h in listed} == {h.id for h in guests}
    assert {h["name"] for h in widget["data"]} == {h.display_name for h in guests}
    assert sum(h["kind"] == "vm" for h in listed) == 250
    assert sum(h["kind"] == "lxc" for h in listed) == 250


async def test_2000_container_teilfehler_und_neuer_abruf(extension_api, measured_get, hosts, monkeypatch):
    _, _, ctx, api = await extension_api("docker")
    ctx.hosts = SimpleNamespace(list=AsyncMock(side_effect=lambda **kw: hosts if kw.get("tag") == "docker" else []))
    failed = set()

    async def run(host, command, **kwargs):
        assert command.startswith("docker ps "), command
        if host.id in failed:
            raise ConnectionError("Server antwortet nicht")
        output = "\n".join(f"{n:012x}|container-{host.id}-{n:02}|running|Up 2 hours|nginx:stable|||"
                           for n in range(40))
        return SimpleNamespace(exit_code=0, stdout=output, stderr="")

    monkeypatch.setattr(ctx.exec, "run", run)
    monkeypatch.setattr(ctx.exec, "read_access", lambda host, **kwargs: nullcontext())
    route = "/api/v1/ext/docker/widgets/matrix"
    expected = {f"{h.id}:container-{h.id}-{n:02}" for h in hosts for n in range(40)}
    complete = await measured_get(api, route)
    assert len(complete["data"]) == len(expected) == 2000
    assert {row["id"] for row in complete["data"]} == expected

    failed_host = hosts[len(hosts) // 2]
    failed.add(failed_host.id)
    partial = (await measured_get(api, route))["data"]
    good = [row for row in partial if row["state"] != "error"]
    errors = [row for row in partial if row["state"] == "error"]
    assert len(good) == 1960
    assert {row["id"] for row in good} == {key for key in expected if not key.startswith(f"{failed_host.id}:")}
    assert len(errors) == 1
    assert errors[0]["id"] == f"{failed_host.id}:__error__"
    assert "Server antwortet nicht" in errors[0]["status"]
    failed.clear()
    resumed = (await measured_get(api, route))["data"]
    assert len(resumed) == len(expected)
    assert {row["id"] for row in resumed} == expected


async def test_100000_dateien_ueber_sftp(client, extension_api, measured_get, hosts, monkeypatch):
    headers = _auth_header(await _bootstrap_owner(client))
    _, instance, ctx, _ = await extension_api("terminal")
    host = hosts[0]
    ctx.hosts = SimpleNamespace(get=AsyncMock(return_value=host))
    source = instance.file_source_for(host.id)
    entries = [
        SimpleNamespace(filename=f"datei-{i:06}.txt", attrs=SimpleNamespace(permissions=None, size=i, mtime=None))
        for i in range(100_000)
    ]
    readdir = AsyncMock(return_value=entries)

    @asynccontextmanager
    async def sftp(target):
        assert target == host
        yield SimpleNamespace(readdir=readdir)

    monkeypatch.setattr(ctx.exec, "sftp", sftp)
    _register(source)
    result = await measured_get(client, f"/api/v1/files/{source.source_id}/list", budget=15,
                                params={"path": "/daten"}, headers=headers)
    readdir.assert_awaited_once_with("/daten")
    assert result["next_cursor"] is None
    assert [(row["path"], row["size"]) for row in result["items"]] == [
        (f"/daten/{entry.filename}", entry.attrs.size) for entry in entries
    ]


async def test_dateiroute_gibt_cursor_nach_abbruch_weiter(client, measured_get):
    headers = _auth_header(await _bootstrap_owner(client))

    class Files(_FakeFileSource):
        def __init__(self):
            super().__init__("gross")
            self.interrupt = False
            self.reached = asyncio.Event()
            self.first = FileEntry(name="erste.txt", path="/daten/erste.txt", is_dir=False)
            self.second = FileEntry(name="zweite.txt", path="/daten/zweite.txt", is_dir=False)

        async def list_dir(self, path, *, cursor=None):
            assert path == PurePosixPath("/daten")
            if cursor is None:
                return Page(items=[self.first], next_cursor="seite:zweite")
            assert cursor == "seite:zweite"
            if self.interrupt:
                self.reached.set()
                await asyncio.Future()
            return Page(items=[self.second])

    source = Files()
    _register(source)
    route = "/api/v1/files/gross/list"
    first = await measured_get(client, route, params={"path": "/daten"}, headers=headers)
    assert [row["path"] for row in first["items"]] == [source.first.path]
    cursor = first["next_cursor"]
    assert cursor == "seite:zweite"
    source.interrupt = True
    pending = asyncio.create_task(client.get(route, params={"path": "/daten", "cursor": cursor}, headers=headers))
    try:
        await asyncio.wait_for(source.reached.wait(), timeout=5)
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    source.interrupt = False
    resumed = await measured_get(client, route, params={"path": "/daten", "cursor": cursor}, headers=headers)
    assert [row["path"] for row in resumed["items"]] == [source.second.path]
    assert resumed["next_cursor"] is None


async def test_10000_pakete(extension_api, measured_get, hosts):
    _, _, ctx, api = await extension_api("system")
    ctx.hosts = SimpleNamespace(get=AsyncMock(return_value=hosts[0]))
    packages = [f"paket-{i:05}" for i in range(10_000)]
    output = "@@os\nDebian GNU/Linux 13\n@@updates\n" + "\n".join(
        f"{name}/stable{'-security' if i % 10 == 0 else ''}" for i, name in enumerate(packages)
    ) + "\n@@failed\n@@running\n@@end\n"
    ctx.exec = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(stdout=output, stderr="", exit_code=0)))
    info = await measured_get(api, f"/api/v1/ext/system/hosts/{hosts[0].id}/info")
    assert len(info["updates"]) == 10_000
    assert {row["package"] for row in info["updates"]} == set(packages)
    assert sum(row["security"] for row in info["updates"]) == 1000


async def test_5000_shield_funde_zaehler_und_cursor(db_session, measured_get, hosts, tmp_path, extension_manifest):
    import importlib

    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(Path(__file__).resolve().parents[3] / "extensions/shield/src"))
        defender = importlib.import_module("nodvard_deck_ext_shield.defender")
        models = importlib.import_module("nodvard_deck_ext_shield.models")
        routers = importlib.import_module("nodvard_deck_ext_shield.defender_api")
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from test_ext_context import _build

        connection = await db_session.connection()
        await connection.run_sync(models.Base.metadata.create_all)
        await db_session.commit()
        manifest = extension_manifest("shield")
        _, _, ctx = _build(tmp_path, ext_id="shield", legacy_ids=manifest.get("legacy_ids"))
        ctx.hosts = SimpleNamespace(list=AsyncMock(return_value=hosts))
        ctx.api = SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)
        async with ctx.db.session() as db:
            db.add_all([models.FindingRecord(id=f"fund-{i:05}", host_id=hosts[i % 50].id,
                                             host_name=hosts[i % 50].name, path=f"/srv/datei-{i}",
                                             signature="Test.Signature", status="detected",
                                             detected_at=datetime(2026, 12, 1, tzinfo=UTC))
                        for i in range(5000)])
        service = defender.Defender(ctx)
        read, _ = routers.build_routers(ctx, service)
        app = FastAPI()
        app.include_router(read, prefix="/api/v1/ext/shield")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            route = "/api/v1/ext/shield/defender/findings/page"
            page = await measured_get(api, route, params={"active_only": True})
            assert page["total"] == 5000
            assert len(page["items"]) == 1000
            assert page["next_cursor"]
            items = page["items"]
            checkpoint = tmp_path / "cursor.json"
            checkpoint.write_text(json.dumps({"cursor": page["next_cursor"]}), encoding="utf-8")
            reached = asyncio.Event()
            execute = AsyncSession.execute
            interrupted_session = None

            async def interrupted(session, statement, *args, **kwargs):
                nonlocal interrupted_session
                result = await execute(session, statement, *args, **kwargs)
                assert result.scalar_one() == 5000
                assert session.in_transaction()
                interrupted_session = session
                reached.set()
                await asyncio.Future()

            with pytest.MonkeyPatch.context() as query_patch:
                query_patch.setattr(AsyncSession, "execute", interrupted)
                pending = asyncio.create_task(api.get(route, params={"active_only": True, "cursor": page["next_cursor"]}))
                try:
                    await asyncio.wait_for(reached.wait(), timeout=5)
                finally:
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
            assert interrupted_session is not None and not interrupted_session.in_transaction()
            cursor = json.loads(checkpoint.read_text(encoding="utf-8"))["cursor"]
            seen = set()
            while cursor:
                assert len(seen) < 5
                assert cursor not in seen
                seen.add(cursor)
                page = await measured_get(api, route, params={"active_only": True, "cursor": cursor})
                assert page["total"] == 5000
                items.extend(page["items"])
                cursor = page["next_cursor"]
            assert page["total"] == len(items) == len({row["id"] for row in items}) == 5000
            assert {row["id"] for row in items} == {f"fund-{i:05}" for i in range(5000)}
            selected = await measured_get(api, route, params={"host": hosts[-1].id})
            assert selected["total"] == len(selected["items"]) == 100
            assert {row["host_id"] for row in selected["items"]} == {hosts[-1].id}


async def test_10000_backup_laeufe(extension_api, measured_get):
    _, instance, ctx, api = await extension_api("backups")
    from nodvard_deck_ext_backups.capabilities import _job_ref
    from nodvard_deck_ext_backups.connector import ProxmoxBackupConnector

    # Jeder zweite Knoten hat mehr Läufe als eine Seite (500), damit auch die Folgeseiten durchlaufen werden.
    tasks_by_node = {
        f"pve-{node:02}": [
            {"upid": f"UPID:pve-{node:02}:{i:08x}", "type": "vzdump", "id": "100", "status": "OK",
             "starttime": 1_760_000_000 + node + i * 20, "endtime": 1_760_000_100 + node + i * 20}
            for i in range(749 if node % 2 else 249, -1, -1)
        ]
        for node in range(20)
    }
    reads: dict[str, list[int]] = {}

    async def request(method, url, *, params=None, **kwargs):
        assert method == "GET"
        path = url.removeprefix("https://pve.invalid/api2/json")
        if path == "/nodes":
            return Response(200, json={"data": [{"node": node} for node in tasks_by_node]})
        assert path == "/cluster/backup"
        return Response(200, json={"data": [{"id": "nacht", "vmid": "100"}]})

    @asynccontextmanager
    async def stream(method, url, *, params, **kwargs):
        # Wie Proxmox: `start` und `limit` wählen den Ausschnitt, `total` zählt alle Läufe des Knotens.
        assert method == "GET"
        _, _, node, endpoint = url.removeprefix("https://pve.invalid/api2/json").split("/")
        assert endpoint == "tasks"
        page = dict(params)
        start = page.pop("start")
        assert page == {"limit": 500, "source": "all", "typefilter": "vzdump"}
        reads.setdefault(node, []).append(start)
        rows = tasks_by_node[node]
        yield Response(200, json={"data": rows[start:start + page["limit"]], "total": len(rows)})

    ctx.http = SimpleNamespace(request=request, stream=stream)
    connector = ProxmoxBackupConnector(ctx, base_url="https://pve.invalid", token_id="test", token_secret="test")
    instance._provider._connectors_factory = AsyncMock(return_value={"test": connector})
    rows = await measured_get(api, f"/api/v1/ext/backups/jobs/{_job_ref('test', 'nacht', '100')}/history")
    tasks = [task for per_node in tasks_by_node.values() for task in per_node]
    assert len(tasks) == len(rows) == len({row["upid"] for row in rows}) == 10_000
    assert {row["upid"] for row in rows} == {task["upid"] for task in tasks}
    assert [row["started_at"] for row in rows] == sorted((task["starttime"] for task in tasks), reverse=True)
    # Eine Folgeseite beginnt beim zuletzt gelesenen Lauf, der Connector gleicht ihn ab.
    assert reads == {node: [0, 499] if len(per_node) > 500 else [0] for node, per_node in tasks_by_node.items()}
