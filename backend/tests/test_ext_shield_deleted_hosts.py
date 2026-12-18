from __future__ import annotations

import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_deck.models import Host
from nodvard_sdk import Host as SdkHost
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_ext_context import _build
from test_hosts_api import _auth_header, _bootstrap_owner

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"


@pytest.fixture
def shield(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_shield import defender, defender_api, models, reports

    yield SimpleNamespace(defender=defender, defender_api=defender_api, models=models, reports=reports)
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.fixture
def shield_context(tmp_path):
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    _, _, context = _build(
        tmp_path, ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"], permissions=["hosts.read"],
    )
    return context


@pytest.mark.asyncio
async def test_findings_survive_removing_the_last_ssh_credential(client, db_session, shield, shield_context):
    token = await _bootstrap_owner(client)
    headers = _auth_header(token)
    created = await client.post("/api/v1/hosts", headers=headers,
                                json={"name": "server", "address": "192.0.2.10"})
    assert created.status_code == 201, created.text
    host_id = created.json()["id"]
    credential = await client.post(f"/api/v1/hosts/{host_id}/credentials", headers=headers,
                                   json={"kind": "ssh_password", "username": "root", "secret_value": "test"})
    assert credential.status_code == 201, credential.text
    unmanaged = Host(name="unverwaltet", address="192.0.2.11", is_managed=False)
    db_session.add(unmanaged)
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db, hosts=shield_context.hosts,
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    service = shield.defender.Defender(ctx)
    service.host_status = AsyncMock(return_value={"reachable": True, "clamav_installed": True})
    async with ctx.db.session() as db:
        for status in ("detected", "quarantined", "deleted"):
            db.add(shield.models.FindingRecord(
                id=status, host_id=host_id, host_name="server", path=f"/tmp/{status}",
                signature="Test.Signature", status=status, detected_at=datetime.now(UTC),
            ))
    overview = await service.overview(show_output=True)
    assert overview["open_findings_by_host"] == {host_id: 1}
    before = overview["summary"]
    assert before["open_threats"] == before["quarantined"] == 1
    deleted = await client.request(
        "DELETE", f"/api/v1/hosts/{host_id}/credentials/{credential.json()['id']}", headers=headers,
        json={"current_password": "correct-horse-battery"},
    )
    assert deleted.status_code == 204, deleted.text
    assert await service.target_hosts() == []
    assert {host.id for host in await ctx.hosts.list()} == {host_id, unmanaged.id}
    service.host_status.reset_mock()
    overview = await service.overview(show_output=True)
    assert overview["hosts"] == []
    assert overview["open_findings_by_host"] == {host_id: 1}
    after = overview["summary"]
    for key in ("open_threats", "quarantined", "neutralized_total", "findings_30d"):
        assert after[key] == before[key]
    service.host_status.assert_not_awaited()
    assert {row["id"] for row in await service.list_findings()} == {"detected", "quarantined", "deleted"}
    for host in (None, host_id):
        page = await service.findings_page(active=True, host=host)
        assert page["total"] == 2
        assert {row["id"] for row in page["items"]} == {"detected", "quarantined"}
    assert (await service.findings_page(active=False))["total"] == 3
    assert (await service.findings_page(active=True, host="removed"))["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", [False, True], ids=["server-loeschen", "server-entfernen"])
async def test_deleted_host_leaves_shield_lists_score_and_reports(client, db_session, shield, shield_context, gone):
    token = await _bootstrap_owner(client)
    headers = _auth_header(token)
    created = await client.post("/api/v1/hosts", headers=headers,
                                json={"name": "server-alt", "address": "192.0.2.10", "tags": ["shield"]})
    assert created.status_code == 201, created.text
    host_id = created.json()["id"]
    credential = await client.post(f"/api/v1/hosts/{host_id}/credentials", headers=headers,
                                   json={"kind": "ssh_password", "username": "root", "secret_value": "test"})
    assert credential.status_code == 201, credential.text
    now = datetime.now(UTC)
    if gone:
        host = await db_session.get(Host, host_id)
        host.host_metadata = {**host.host_metadata, "gone_since": now.isoformat()}
        host.provider_ext_id = "proxmox"
        host.provider_ref = "qemu/100"
        await db_session.commit()

    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db, hosts=shield_context.hosts,
        settings=SimpleNamespace(get=AsyncMock(return_value={}), core=AsyncMock(return_value="UTC")),
        notify=SimpleNamespace(send=AsyncMock()),
    )
    service = shield.defender.Defender(ctx)
    service.host_status = AsyncMock(return_value={"reachable": False, "clamav_installed": False})
    reports = shield.reports.WeeklyReports(ctx)
    async with ctx.db.session() as db:
        db.add_all([
            shield.models.ScanRecord(id="scan", host_id=host_id, host_name="server-alt", kind="quick",
                                     trigger="manual", status="infected", infected=1,
                                     started_at=now - timedelta(days=1)),
            shield.models.AuditRecord(id="audit", host_id=host_id, host_name="server-alt", status="ok",
                                      hardening_index=30, created_at=now - timedelta(days=1)),
            shield.models.BaselineRecord(id=f"{host_id}:updates", host_id=host_id, kind="updates",
                                         data={"count": 12, "security_count": 4}, updated_at=now),
        ])
        for status in ("detected", "quarantined", "deleted"):
            db.add(shield.models.FindingRecord(
                id=status, scan_id="scan", host_id=host_id, host_name="server-alt", path=f"/tmp/{status}",
                signature="Test.Signature", status=status, detected_at=now - timedelta(hours=1),
                status_changed_at=now - timedelta(minutes=30),
            ))
    before = await service.overview(show_output=True)
    assert [row["host_id"] for row in before["hosts"]] == [host_id]
    assert before["summary"]["open_threats"] == 1
    saved = await reports.generate(now=now)
    assert saved["host_count"] == 1 and saved["summary"]["updates"] == 12

    deleted = await client.request("DELETE", f"/api/v1/hosts/{host_id}", headers=headers,
                                   json={"current_password": "correct-horse-battery"})
    assert deleted.status_code == 204, deleted.text
    assert await ctx.hosts.list(tag="shield") == []
    after = await service.overview(show_output=True)
    assert after["hosts"] == [] and after["attention"] == []
    assert after["open_findings_by_host"] == {}
    assert after["summary"]["hosts"] == after["summary"]["hosts_known"] == 0
    for key in ("open_threats", "quarantined", "neutralized_total", "findings_30d"):
        assert after["summary"][key] == 0
    assert after["summary"]["score"] == 0
    assert after["summary"]["score_reasons"] == []
    assert await service.list_scans(show_output=True) == []
    assert await service.list_scans(host=host_id, show_output=True) == []
    assert await service.list_findings() == []
    assert await service.latest_audits(show_output=True) == []

    for report in (await reports.get(saved["id"], now=now), await reports.generate(now=now)):
        assert report["hosts"] == [] and report["host_count"] == 0
        assert all(value == 0 for value in report["summary"].values())
    listing = await reports.list(now=now)
    assert listing["items"][0]["host_count"] == 0
    assert all(value == 0 for value in listing["items"][0]["summary"].values())
    next_week = await reports.generate(now=now + timedelta(weeks=1))
    assert next_week["hosts"] == [] and next_week["host_count"] == 0
    assert ctx.notify.send.await_count == 2
    assert ctx.notify.send.call_args.args[0].body.startswith("0 Server:")
    async with ctx.db.session() as db:
        assert (await db.scalars(select(shield.models.ScanRecord))).all()
        assert (await db.get(shield.models.WeeklyReportRecord, saved["id"])).data == saved


@pytest.mark.asyncio
async def test_orphaned_results_do_not_displace_current_hosts_or_lower_their_score(db_session, shield, shield_context):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db,
        hosts=SimpleNamespace(list=AsyncMock(return_value=[SdkHost(id="pi", name="pi", display_name="Pi", address="pi")])),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    now = datetime.now(UTC)

    def scan(ident, host_id, started_at):
        return shield.models.ScanRecord(id=ident, host_id=host_id, host_name=host_id, kind="quick",
                                         trigger="manual", status="clean", started_at=started_at)

    def audit(ident, host_id, created_at):
        return shield.models.AuditRecord(id=ident, host_id=host_id, host_name=host_id, status="ok",
                                          hardening_index=80, created_at=created_at)

    async with ctx.db.session() as db:
        db.add_all([
            scan("scan-pi", "pi", now - timedelta(days=1)),
            audit("audit-pi", "pi", now - timedelta(days=1)),
            shield.models.FindingRecord(id="finding-pi", host_id="pi", host_name="Pi", path="/tmp/test",
                                         signature="Test.Signature", status="quarantined", detected_at=now),
        ])
    service = shield.defender.Defender(ctx)
    service.host_status = AsyncMock(return_value={"reachable": True, "clamav_installed": True,
                                                  "signature_ts": now.timestamp()})
    before = await service.overview(show_output=True)
    async with ctx.db.session() as db:
        for i in range(501):
            db.add(scan(f"scan-gone-{i}", "gone", now))
            db.add(audit(f"audit-gone-{i}", "gone", now))
        db.add(shield.models.FindingRecord(id="finding-gone", host_id="gone", host_name="server-alt", path="/tmp/test",
                                           signature="Test.Signature", status="detected", detected_at=now + timedelta(minutes=1)))
    after = await service.overview(show_output=True)
    assert after["hosts"] == before["hosts"]
    assert after["summary"] == before["summary"]
    assert [r["id"] for r in await service.list_scans(limit=1, show_output=True)] == ["scan-pi"]
    assert [r["id"] for r in await service.list_findings(limit=1)] == ["finding-pi"]
    assert await service.list_findings(status="detected") == []
    assert [r["id"] for r in await service.latest_audits(show_output=True)] == ["audit-pi"]
    ctx.hosts.list.side_effect = [ctx.hosts.list.return_value, []]
    service.host_status.reset_mock()
    removed = await service.overview(show_output=True)
    assert removed["hosts"] == []
    assert removed["summary"]["hosts"] == removed["summary"]["hosts_known"] == 0
    assert removed["summary"]["score_reasons"] == []
    service.host_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_findings_stay_listed_behind_many_newer_resolved_ones(client, db_session, shield, shield_context):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    token = await _bootstrap_owner(client)
    created = await client.post("/api/v1/hosts", headers=_auth_header(token),
                                json={"name": "server-viel", "address": "192.0.2.20", "tags": ["shield"]})
    assert created.status_code == 201, created.text
    host_id = created.json()["id"]
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db, hosts=shield_context.hosts,
        settings=SimpleNamespace(get=AsyncMock(return_value={}), core=AsyncMock(return_value="UTC")),
        notify=SimpleNamespace(send=AsyncMock()),
        api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None),
    )
    service = shield.defender.Defender(ctx)
    service.host_status = AsyncMock(return_value={"reachable": False, "clamav_installed": False})
    now = datetime.now(UTC)

    def finding(name: str, status: str, age: timedelta):
        return shield.models.FindingRecord(
            id=name, scan_id="scan", host_id=host_id, host_name="server-viel", path=f"/srv/{name}",
            signature="Test.Signature", status=status, detected_at=now - age, status_changed_at=now - age,
        )

    async with ctx.db.session() as db:
        db.add(shield.models.ScanRecord(id="scan", host_id=host_id, host_name="server-viel", kind="deep",
                                        trigger="manual", status="infected", infected=345, started_at=now - timedelta(days=9)))
        db.add(finding("offen-0", "detected", timedelta(seconds=30)))
        db.add(finding("tresor-0", "quarantined", timedelta(seconds=90)))
        db.add_all([finding(f"offen-{i}", "detected", timedelta(days=8, minutes=i)) for i in range(1, 75)])
        db.add_all([finding(f"tresor-{i}", "quarantined", timedelta(days=7, minutes=i)) for i in range(1, 5)])
        db.add_all([finding(f"weg-{i}", "deleted", timedelta(minutes=i)) for i in range(265)])
        db.add(shield.models.FindingRecord(id="removed", host_id="removed", host_name="Entfernt", path="/tmp/removed",
                                          signature="Test.Signature", status="detected", detected_at=now))

    overview = await service.overview(show_output=True)
    assert overview["summary"]["open_threats"] == 75
    listed = await service.list_findings()
    assert sum(1 for f in listed if f["status"] == "detected") == 75
    assert sum(1 for f in listed if f["status"] == "quarantined") == 5
    # Erledigtes bleibt begrenzt, die Reihenfolge bleibt „neueste zuerst“.
    assert sum(1 for f in listed if f["status"] == "deleted") == 200
    stamps = [f["detected_at"] for f in listed]
    assert stamps == sorted(stamps, reverse=True)
    assert len(await service.list_findings(status="detected")) == 75

    from nodvard_deck_ext_shield.defender_api import build_routers

    ctx.api = SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)
    read, _ = build_routers(ctx, service)
    app = FastAPI()
    for ext_id in ("shield", "nexus-soc"):
        app.include_router(read, prefix=f"/api/v1/ext/{ext_id}")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        for ext_id in ("shield", "nexus-soc"):
            url = f"/api/v1/ext/{ext_id}/defender/findings"
            response = await api.get(url)
            assert response.status_code == 200, response.text
            assert response.json() == listed
            for status in ("detected", "quarantined", "deleted"):
                response = await api.get(url, params={"status_filter": status})
                assert response.status_code == 200, response.text
                assert response.json() == [row for row in listed if row["status"] == status]

    read, _ = shield.defender_api.build_routers(ctx, service)
    app = FastAPI()
    app.include_router(read)
    detected = [f"offen-{i}" for i in range(75)]
    quarantined = [f"tresor-{i}" for i in range(5)]
    deleted = [f"weg-{i}" for i in range(200)]
    active_ids = [detected[0], *quarantined, *detected[1:]]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        active = await api.get("/defender/findings-page")
        assert active.status_code == 200
        page = active.json()
        assert page["total"] == 80
        assert sum(1 for f in page["items"] if f["status"] == "detected") == 75
        assert sum(1 for f in page["items"] if f["status"] == "quarantined") == 5
        assert [f["id"] for f in page["items"]] == active_ids

        listed = await api.get("/defender/findings")
        assert listed.status_code == 200
        rows = listed.json()
        assert [f["id"] for f in rows] == [
            deleted[0], detected[0], deleted[1], quarantined[0], *deleted[2:], *active_ids[2:],
        ]
        for items in (page["items"], rows):
            stamps = [f["detected_at"] for f in items]
            assert stamps == sorted(stamps, reverse=True)

        for status, expected in (("detected", detected), ("quarantined", quarantined), ("deleted", deleted)):
            assert [f["id"] for f in rows if f["status"] == status] == expected
            filtered = await api.get("/defender/findings", params={"status_filter": status})
            assert filtered.status_code == 200
            assert [f["id"] for f in filtered.json()] == expected


@pytest.mark.asyncio
async def test_overview_counts_agree_when_a_finding_arrives(file_db, shield, shield_context, monkeypatch):
    async with file_db.begin() as db:
        connection = await db.connection()
        await connection.run_sync(shield.models.Base.metadata.create_all)
    host = SdkHost(id="pi", name="pi", display_name="Pi", address="192.0.2.10")
    ctx = SimpleNamespace(
        db=shield_context.db, hosts=SimpleNamespace(list=AsyncMock(return_value=[host])),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    service = shield.defender.Defender(ctx)
    service.host_status = AsyncMock(return_value={"reachable": False, "clamav_installed": False})
    execute = AsyncSession.execute
    inserted = False

    async def execute_and_insert(session, statement, *args, **kwargs):
        nonlocal inserted
        result = await execute(session, statement, *args, **kwargs)
        sql = str(statement)
        if not inserted and "ext_nexus_soc_findings" in sql and "GROUP BY" in sql:
            inserted = True
            async with file_db.begin() as writer:
                writer.add(shield.models.FindingRecord(
                    id="new", host_id=host.id, host_name=host.name, path="/tmp/test",
                    signature="Test.Signature", status="detected", detected_at=datetime.now(UTC),
                ))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "execute", execute_and_insert)
        before = await service.overview(show_output=True)
    assert inserted
    assert before["summary"]["open_threats"] == before["open_findings_by_host"].get(host.id, 0) == 0
    assert before["hosts"][0]["open_findings"] == 0

    after = await service.overview(show_output=True)
    assert after["summary"]["open_threats"] == after["open_findings_by_host"][host.id] == 1
    assert after["hosts"][0]["open_findings"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("same_time", [False, True], ids=["verschiedene-zeiten", "gleiche-zeit"])
@pytest.mark.parametrize("ignored_id", ["finding-000", "finding-199"], ids=["erster-fund", "letzter-geladener-fund"])
async def test_findings_cursor_survives_ignoring_a_loaded_finding(db_session, shield, shield_context, same_time, ignored_id):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db,
        hosts=SimpleNamespace(list=AsyncMock(return_value=[
            SdkHost(id="pi", name="pi", display_name="Pi", address="192.0.2.10"),
            SdkHost(id="other", name="other", display_name="Other", address="192.0.2.11"),
        ])),
        api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None),
        audit=SimpleNamespace(log=AsyncMock()),
    )
    now = datetime(2026, 11, 1, 12, 0, 0, 123456, tzinfo=UTC)
    async with ctx.db.session() as db:
        for i in range(201):
            db.add(shield.models.FindingRecord(
                id=f"finding-{i:03}", host_id="pi", host_name="pi", path=f"/tmp/{i}",
                signature="Test.Signature", status="detected",
                detected_at=now if same_time else now - timedelta(microseconds=i),
            ))
        for host_id in ("other", "removed"):
            db.add(shield.models.FindingRecord(
                id=f"{host_id}-finding", host_id=host_id, host_name=host_id, path="/tmp/other",
                signature="Test.Signature", status="detected", detected_at=now - timedelta(days=1),
            ))
    service = shield.defender.Defender(ctx)
    read, manage = shield.defender_api.build_routers(ctx, service)
    app = FastAPI()
    app.include_router(read)
    app.include_router(manage)
    params = {"active": "true", "host": "pi", "limit": 200}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        response = await api.get("/defender/findings-page", params=params)
        assert response.status_code == 200
        first = response.json()
        assert first["total"] == 201
        assert [row["id"] for row in first["items"]] == [f"finding-{i:03}" for i in range(200)]
        cursor = first["next_cursor"]
        assert cursor
        ignored = await api.post(f"/defender/findings/{ignored_id}/ignore")
        assert ignored.status_code == 200
        response = await api.get("/defender/findings-page", params={**params, "offset": 200, "cursor": cursor})
        assert response.status_code == 200
        second = response.json()
        assert second["total"] == 200
        assert [row["id"] for row in second["items"]] == ["finding-200"]
        assert second["next_cursor"] is None
        offset_page = await api.get("/defender/findings-page", params={**params, "offset": 199})
        assert offset_page.status_code == 200
        assert [row["id"] for row in offset_page.json()["items"]] == ["finding-200"]


@pytest.mark.asyncio
async def test_findings_page_revision_detects_replacement_without_total_change(db_session, shield, shield_context):
    finding = shield.models.FindingRecord
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db,
        hosts=SimpleNamespace(list=AsyncMock(return_value=[
            SdkHost(id="pi", name="pi", display_name="Pi", address="192.0.2.10"),
        ])),
    )
    service = shield.defender.Defender(ctx)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    async with ctx.db.session() as db:
        db.add_all([
            finding(id=id_, host_id="pi", host_name="pi", path=f"/tmp/{id_}", signature="Test.Signature",
                    status="detected", detected_at=detected_at)
            for id_, detected_at in (("first", now), ("older", now - timedelta(seconds=1)))
        ])

    first = await service.findings_page(active=True, limit=1)
    before = await service.findings_page(active=True, limit=1, cursor=first["next_cursor"])
    assert [row["id"] for row in before["items"]] == ["older"]
    assert before["revision"] == first["revision"]

    async with ctx.db.session() as db:
        (await db.get(finding, "first")).status = "ignored"
        db.add(finding(id="newer", host_id="pi", host_name="pi", path="/tmp/newer", signature="Test.Signature",
                       status="detected", detected_at=now + timedelta(seconds=1)))

    after = await service.findings_page(active=True, limit=1, cursor=first["next_cursor"])
    refreshed = await service.findings_page(active=True, limit=1)
    assert after["total"] == first["total"] == 2
    assert after["items"] == before["items"]
    assert [row["id"] for row in refreshed["items"]] == ["newer"]
    assert after["revision"] == refreshed["revision"] != first["revision"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["detected", "ignored", "restored"])
@pytest.mark.parametrize("previous_scan", [None, "old-scan"])
async def test_findings_page_revision_tracks_rescans(db_session, shield, shield_context, status, previous_scan):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    host = SdkHost(id="pi", name="pi", display_name="Pi", address="192.0.2.10")
    ctx = SimpleNamespace(
        db=shield_context.db, hosts=SimpleNamespace(list=AsyncMock(return_value=[host]), get=AsyncMock(return_value=host)),
        settings=SimpleNamespace(get=AsyncMock(return_value={}), core=AsyncMock(return_value="UTC")),
        audit=SimpleNamespace(log=AsyncMock()), notify=SimpleNamespace(send=AsyncMock()),
        ws=SimpleNamespace(broadcast=AsyncMock()),
    )
    service = shield.defender.Defender(ctx)
    now = datetime.now(UTC)
    async with ctx.db.session() as db:
        db.add(shield.models.ScanRecord(
            id="new-scan", host_id=host.id, host_name=host.name, kind="quick", trigger="manual",
            status="running", started_at=now,
        ))
        db.add(shield.models.FindingRecord(
            id="finding", scan_id=previous_scan, host_id=host.id, host_name=host.name, path="/tmp/finding",
            signature="Test.Signature", status=status, detected_at=now,
        ))

    before = await service.findings_page(active=False)
    active_before = await service.findings_page(active=True)
    scan = shield.defender.av.ScanResult(
        status="infected", findings=[("/tmp/finding", "Test.Signature")], infected=1,
    )
    await service._record_scan(host, "new-scan", "quick", scan, "", 0, {})

    after = await service.findings_page(active=False)
    active_after = await service.findings_page(active=True)
    assert before["items"][0]["scan_id"] == previous_scan
    assert after["total"] == before["total"] == 1
    assert after["items"] == [{**before["items"][0], "scan_id": "new-scan"}]
    assert after["revision"] != before["revision"]
    if status == "detected":
        assert active_after["items"] == after["items"]
        assert active_after["revision"] != active_before["revision"]
    else:
        assert active_after == active_before

    await service._record_scan(host, "new-scan", "quick", scan, "", 0, {})
    assert await service.findings_page(active=False) == after
    assert await service.findings_page(active=True) == active_after


@pytest.mark.asyncio
async def test_findings_page_revision_detects_new_scan_warning(db_session, shield, shield_context):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    host = SdkHost(id="pi", name="pi", display_name="Pi", address="192.0.2.10")
    ctx = SimpleNamespace(
        db=shield_context.db, hosts=SimpleNamespace(list=AsyncMock(return_value=[host]), get=AsyncMock(return_value=host)),
        settings=SimpleNamespace(get=AsyncMock(return_value={}), core=AsyncMock(return_value="UTC")),
        audit=SimpleNamespace(log=AsyncMock()), notify=SimpleNamespace(send=AsyncMock()),
        ws=SimpleNamespace(broadcast=AsyncMock()),
    )
    service = shield.defender.Defender(ctx)
    now = datetime.now(UTC)
    async with ctx.db.session() as db:
        db.add(shield.models.ScanRecord(
            id="scan", host_id=host.id, host_name=host.name, kind="quick", trigger="manual",
            status="running", started_at=now,
        ))
        for id_, detected_at in (("first", now), ("older", now - timedelta(seconds=1))):
            db.add(shield.models.FindingRecord(
                id=id_, host_id=host.id, host_name=host.name, path=f"/tmp/{id_}",
                signature="Test.Signature", status="detected", detected_at=detected_at,
            ))

    first = await service.findings_page(active=True, limit=1)
    assert first["items"][0]["id"] == "first" and first["items"][0]["note"] is None
    scan = shield.defender.av.ScanResult(
        status="infected", findings=[("/tmp/first", "Test.Signature")], infected=1, unreliable=True, paths_unsure=True,
    )
    await service._record_scan(host, "scan", "quick", scan, "", 0, {})

    after = await service.findings_page(active=True, limit=1, cursor=first["next_cursor"])
    refreshed = await service.findings_page(active=True, limit=1)
    assert after["total"] == first["total"] == 2
    assert [row["id"] for row in after["items"]] == ["older"]
    assert refreshed["items"][0]["note"]
    assert after["revision"] == refreshed["revision"] != first["revision"]


@pytest.mark.asyncio
async def test_findings_page_revision_respects_filters_and_rollback(db_session, shield, shield_context):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db,
        hosts=SimpleNamespace(list=AsyncMock(return_value=[
            SdkHost(id=host, name=host, display_name=host, address="192.0.2.10") for host in ("pi", "other")
        ])),
    )
    service = shield.defender.Defender(ctx)
    finding = shield.models.FindingRecord
    async with ctx.db.session() as db:
        db.add_all([
            finding(id=id_, host_id=host, host_name=host, path=f"/tmp/{id_}",
                    signature="Test.Signature", status=status, detected_at=datetime.now(UTC))
            for id_, host, status in (
                ("open", "pi", "detected"), ("closed", "pi", "ignored"), ("other", "other", "detected"),
            )
        ])

    active = await service.findings_page(active=True, host="pi")
    history = await service.findings_page(active=False, host="pi")
    async with ctx.db.session() as db:
        (await db.get(finding, "closed")).note = "Neue Notiz im Verlauf"
    changed_history = await service.findings_page(active=False, host="pi")
    assert changed_history["revision"] != history["revision"]
    assert await service.findings_page(active=True, host="pi") == active

    async with ctx.db.session() as db:
        (await db.get(finding, "other")).note = "Neue Notiz auf anderem Server"
    assert await service.findings_page(active=False, host="pi") == changed_history

    with pytest.raises(RuntimeError, match="Zurückrollen"):
        async with ctx.db.session() as db:
            (await db.get(finding, "open")).note = "Nicht gespeichert"
            await db.flush()
            raise RuntimeError("Zurückrollen")
    assert await service.findings_page(active=True, host="pi") == active
    assert await service.findings_page(active=False, host="pi") == changed_history


@pytest.mark.asyncio
async def test_findings_pages_do_not_load_the_full_history(db_session, shield, shield_context, monkeypatch):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    engine = connection.engine.sync_engine
    sqlite = (await connection.get_raw_connection()).driver_connection
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db,
        hosts=SimpleNamespace(list=AsyncMock(return_value=[
            SdkHost(id="pi", name="pi", display_name="Pi", address="192.0.2.10"),
        ])),
    )
    service = shield.defender.Defender(ctx)
    now = datetime.now(UTC)
    async with ctx.db.session() as db:
        db.add_all([
            shield.models.FindingRecord(
                id=f"finding-{i:04}", host_id="pi", host_name="pi", path=f"/tmp/{i}",
                signature="Test.Signature", status="ignored", detected_at=now,
            )
            for i in range(1000)
        ])
    queries = []
    loaded = 0
    steps = 0
    serialized = []
    finding_out = shield.defender.finding_out

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        queries.append(statement.lower())

    def count_row(_cursor, row):
        nonlocal loaded
        loaded += 1
        return row

    def count_steps():
        nonlocal steps
        steps += 1
        return 0

    def count_serialization(row):
        serialized.append(row.id)
        return finding_out(row)

    async def load_page(limit, expected_ids, **position):
        nonlocal loaded, steps
        loaded = 0
        steps = 0
        queries.clear()
        serialized.clear()
        page = await service.findings_page(active=False, limit=limit, **position)
        assert page["total"] == 1000
        assert [row["id"] for row in page["items"]] == expected_ids
        assert len(queries) == 1
        assert "json_group_array" not in queries[0]
        assert max(1, len(expected_ids)) <= loaded <= len(expected_ids) + 1
        assert serialized == expected_ids
        return page

    with monkeypatch.context() as patch:
        patch.setattr(sqlite, "row_factory", count_row)
        patch.setattr(shield.defender, "finding_out", count_serialization)
        await sqlite.set_progress_handler(count_steps, 100)
        event.listen(engine, "before_cursor_execute", capture)
        try:
            first = await load_page(1, ["finding-0000"])
            assert first["next_cursor"]
            second = await load_page(1, ["finding-0001"], cursor=first["next_cursor"])
            last = await load_page(3, ["finding-0998", "finding-0999"], offset=998)
            last_steps = steps
            empty = await load_page(3, [], offset=1000)
            assert 0 < steps < last_steps // 2
        finally:
            event.remove(engine, "before_cursor_execute", capture)
            await sqlite.set_progress_handler(None, 0)

    assert first["revision"] == second["revision"] == last["revision"] == empty["revision"]
    assert last["next_cursor"] is empty["next_cursor"] is None


@pytest.mark.asyncio
async def test_findings_page_uses_same_snapshot_for_items_and_total(file_db, shield, shield_context, monkeypatch):
    finding = shield.models.FindingRecord
    async with file_db.begin() as db:
        connection = await db.connection()
        await connection.run_sync(shield.models.Base.metadata.create_all)
        db.add(finding(
            id="finding", host_id="pi", host_name="pi", path="/tmp/test",
            signature="Test.Signature", status="detected", detected_at=datetime.now(UTC),
        ))
    ctx = SimpleNamespace(
        db=shield_context.db,
        hosts=SimpleNamespace(list=AsyncMock(return_value=[
            SdkHost(id="pi", name="pi", display_name="Pi", address="192.0.2.10"),
        ])),
    )
    service = shield.defender.Defender(ctx)
    before = await service.findings_page(active=True)
    execute = AsyncSession.execute
    ignored = False

    async def execute_and_ignore(session, *args, **kwargs):
        nonlocal ignored
        result = await execute(session, *args, **kwargs)
        if not ignored:
            ignored = await service.ignore("finding")
            assert ignored
        return result

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "execute", execute_and_ignore)
        page = await service.findings_page(active=True)

    assert ignored
    assert page == before
    assert page["total"] == 1
    assert [row["id"] for row in page["items"]] == ["finding"]
    empty = await service.findings_page(active=True)
    assert empty.pop("revision") != page["revision"]
    assert empty == {"items": [], "total": 0, "offset": 0, "limit": 200, "next_cursor": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(("offset", "expected"), [(9223372036854775807, 200), (9223372036854775808, 422)])
async def test_findings_page_bounds_offset(db_session, shield, shield_context, offset, expected):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    ctx = SimpleNamespace(
        db=shield_context.db,
        hosts=SimpleNamespace(list=AsyncMock(return_value=[
            SdkHost(id="pi", name="pi", display_name="Pi", address="192.0.2.10"),
        ])),
        api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None),
    )
    async with ctx.db.session() as db:
        db.add(shield.models.FindingRecord(
            id="finding", host_id="pi", host_name="pi", path="/tmp/test",
            signature="Test.Signature", status="detected", detected_at=datetime.now(UTC),
        ))
    read, _ = shield.defender_api.build_routers(ctx, shield.defender.Defender(ctx))
    app = FastAPI()
    app.include_router(read)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as api:
        response = await api.get("/defender/findings-page", params={"offset": offset})
    assert response.status_code == expected, response.text
    if expected == 200:
        page = response.json()
        revision = page.pop("revision")
        assert isinstance(revision, str) and revision
        assert page == {"items": [], "total": 1, "offset": offset, "limit": 200, "next_cursor": None}
        ctx.hosts.list.assert_awaited_once()
    else:
        assert response.json()["detail"][0]["loc"] == ["query", "offset"]
        ctx.hosts.list.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [
    "", "broken", "not-a-date|id", "2026-11-01T12:00:00|id", "2026-11-01T12:00:00+00:00|",
    "2026-11-01T12:00:00+00:00|" + "x" * 65, "x" * 257, "0001-01-01T00:00:00+01:00|id",
])
async def test_findings_page_rejects_invalid_cursors(shield, cursor):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    ctx = SimpleNamespace(
        hosts=SimpleNamespace(list=AsyncMock()),
        api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None),
    )
    read, _ = shield.defender_api.build_routers(ctx, shield.defender.Defender(ctx))
    app = FastAPI()
    app.include_router(read)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        response = await api.get("/defender/findings-page", params={"cursor": cursor})
        assert response.status_code == 422
    ctx.hosts.list.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["detected", "quarantined", "deleted"])
async def test_findings_from_other_hosts_do_not_displace_selected_host(db_session, tmp_path, shield, status):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    _, _, context = _build(tmp_path, ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"])
    ctx = SimpleNamespace(
        db=context.db,
        hosts=SimpleNamespace(list=AsyncMock(return_value=[
            SdkHost(id=name, name=name, display_name=name, address=name) for name in ("server-a", "server-b")
        ])),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    service = shield.defender.Defender(ctx)
    service.host_status = AsyncMock(return_value={"reachable": False, "clamav_installed": False})
    now = datetime.now(UTC)
    async with ctx.db.session() as db:
        for host_id, amount, age in (("server-a", 5001, 0), ("server-b", 75, 1)):
            db.add_all([
                shield.models.FindingRecord(
                    id=f"{host_id}-{i:05}", host_id=host_id, host_name=host_id, path=f"/srv/{i}",
                    signature="Test.Signature", status=status, detected_at=now - timedelta(days=age),
                ) for i in range(amount)
            ])
    if status == "detected":
        overview = await service.overview(show_output=True)
        assert next(h for h in overview["hosts"] if h["host_id"] == "server-b")["open_findings"] == 75
    from nodvard_deck_ext_shield.defender_api import build_routers

    ctx.api = SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)
    read, _ = build_routers(ctx, service)
    app = FastAPI()
    app.include_router(read)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        response = await api.get("/defender/findings", params={"host": "server-b"})
        assert response.status_code == 200, response.text
        listed = response.json()
        assert len(listed) == 75
        assert {f["host_id"] for f in listed} == {"server-b"}
        page_url = "/defender/findings/page"
        selected = (await api.get(page_url, params={"host": "server-b"})).json()
        assert selected["total"] == 75
        assert {f["id"] for f in selected["items"]} == {f["id"] for f in listed}
        assert selected["next_cursor"] is None
        first = (await api.get(page_url, params={"status_filter": status})).json()
        assert first["next_cursor"]
        continuation = {"cursor": first["next_cursor"], "status_filter": status}
        second = (await api.get(page_url, params=continuation)).json()
        assert first["total"] == second["total"] == 5076
        assert len(first["items"]) == len(second["items"]) == 1000
        pages = [first, second]
        while pages[-1]["next_cursor"]:
            assert len(pages) < 6
            response = await api.get(page_url, params={"cursor": pages[-1]["next_cursor"], "status_filter": status})
            assert response.status_code == 200, response.text
            pages.append(response.json())
        assert [len(page["items"]) for page in pages] == [1000, 1000, 1000, 1000, 1000, 76]
        assert all(page["total"] == 5076 for page in pages)
        assert pages[-1]["next_cursor"] is None
        all_findings = [finding for page in pages for finding in page["items"]]
        assert len({f["id"] for f in all_findings}) == 5076
        order = [(f["detected_at"], f["id"]) for f in all_findings]
        assert order == sorted(order, reverse=True)
        assert sum(f["host_id"] == "server-b" for f in pages[-1]["items"]) == 75
        active = (await api.get(page_url, params={"host": "server-b", "active_only": True})).json()
        assert active["total"] == (0 if status == "deleted" else 75)
        assert len(active["items"]) == active["total"]
        empty = (await api.get(page_url, params={"host": "unknown"})).json()
        assert empty == {"items": [], "total": 0, "next_cursor": None}
        assert (await api.get(page_url, params={"cursor": "ungueltig"})).status_code == 400
        assert (await api.get(page_url, params={"limit": 5001})).status_code == 422
        if status == "detected":
            async with ctx.db.session() as db:
                removed = await db.get(shield.models.FindingRecord, first["items"][0]["id"])
                removed.status = "ignored"
                boundary = await db.get(shield.models.FindingRecord, first["items"][-1]["id"])
                boundary.status = "ignored"
            continued = (await api.get(page_url, params=continuation)).json()
            assert continued["total"] == 5074
            assert [f["id"] for f in continued["items"]] == [f["id"] for f in second["items"]]
        ctx.hosts.list.return_value = [ctx.hosts.list.return_value[1]]
        remaining = (await api.get(page_url)).json()
        assert remaining["total"] == len(remaining["items"]) == 75


def test_findings_pages_have_distinct_operation_ids(shield, shield_context):
    service = shield.defender.Defender(shield_context)
    read, _ = shield.defender_api.build_routers(shield_context, service)
    app = FastAPI()
    for ext_id in ("shield", "nexus-soc"):
        app.include_router(read, prefix=f"/api/v1/ext/{ext_id}")

    paths = app.openapi()["paths"]
    ids = set()
    for ext_id in ("shield", "nexus-soc"):
        path = f"/api/v1/ext/{ext_id}/defender"
        existing_id = paths[f"{path}/findings/page"]["get"]["operationId"]
        assert existing_id == f"findings_page_api_v1_ext_{ext_id.replace('-', '_')}_defender_findings_page_get"
        ids.add(existing_id)
        ids.add(paths[f"{path}/findings-page"]["get"]["operationId"])
    assert len(ids) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("ext_id", ["shield", "nexus-soc"])
@pytest.mark.parametrize("limit", [None, 1, 1000, 0, -1, 1001, 5000])
async def test_findings_page_limit_bounds(shield, ext_id, limit):
    from nodvard_deck_ext_shield.defender_api import build_routers

    ctx = SimpleNamespace(
        api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None),
    )
    page = {"items": [], "total": 0, "next_cursor": None}
    service = SimpleNamespace(findings_page=AsyncMock(return_value=page))
    read, _ = build_routers(ctx, service)
    app = FastAPI()
    app.include_router(read, prefix=f"/api/v1/ext/{ext_id}")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        params = {} if limit is None else {"limit": limit}
        response = await api.get(f"/api/v1/ext/{ext_id}/defender/findings/page", params=params)
    if limit is not None and not 1 <= limit <= 1000:
        assert response.status_code == 422, response.text
        service.findings_page.assert_not_awaited()
    else:
        assert response.status_code == 200, response.text
        assert response.json() == page
        service.findings_page.assert_awaited_once_with(
            host=None, status=None, active_only=False, before=None, limit=1000 if limit is None else limit,
        )
