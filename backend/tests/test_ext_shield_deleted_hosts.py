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
from sqlalchemy import select
from test_ext_context import _build
from test_hosts_api import _auth_header, _bootstrap_owner

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"


@pytest.fixture
def shield(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_shield import defender, models, reports

    yield SimpleNamespace(defender=defender, models=models, reports=reports)
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", [False, True], ids=["server-loeschen", "server-entfernen"])
async def test_deleted_host_leaves_shield_lists_score_and_reports(client, db_session, tmp_path, shield, gone):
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
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    _, _, context = _build(tmp_path, ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"], permissions=["hosts.read"])
    ctx = SimpleNamespace(
        db=context.db, hosts=context.hosts,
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
    before = await service.overview()
    assert [row["host_id"] for row in before["hosts"]] == [host_id]
    assert before["summary"]["open_threats"] == 1
    saved = await reports.generate(now=now)
    assert saved["host_count"] == 1 and saved["summary"]["updates"] == 12

    deleted = await client.request("DELETE", f"/api/v1/hosts/{host_id}", headers=headers,
                                   json={"current_password": "correct-horse-battery"})
    assert deleted.status_code == 204, deleted.text
    assert await ctx.hosts.list(tag="shield") == []
    after = await service.overview()
    assert after["hosts"] == [] and after["attention"] == []
    assert after["summary"]["hosts"] == after["summary"]["hosts_known"] == 0
    for key in ("open_threats", "quarantined", "neutralized_total", "findings_30d"):
        assert after["summary"][key] == 0
    assert after["summary"]["score"] == 0
    assert after["summary"]["score_reasons"] == []
    assert await service.list_scans() == []
    assert await service.list_scans(host=host_id) == []
    assert await service.list_findings() == []
    assert await service.latest_audits() == []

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
async def test_orphaned_results_do_not_displace_current_hosts_or_lower_their_score(db_session, tmp_path, shield):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    _, _, context = _build(tmp_path, ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"])
    ctx = SimpleNamespace(
        db=context.db,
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
    before = await service.overview()
    async with ctx.db.session() as db:
        for i in range(501):
            db.add(scan(f"scan-gone-{i}", "gone", now))
            db.add(audit(f"audit-gone-{i}", "gone", now))
        db.add(shield.models.FindingRecord(id="finding-gone", host_id="gone", host_name="server-alt", path="/tmp/test",
                                           signature="Test.Signature", status="detected", detected_at=now + timedelta(minutes=1)))
    after = await service.overview()
    assert after["hosts"] == before["hosts"]
    assert after["summary"] == before["summary"]
    assert [r["id"] for r in await service.list_scans(limit=1)] == ["scan-pi"]
    assert [r["id"] for r in await service.list_findings(limit=1)] == ["finding-pi"]
    assert await service.list_findings(status="detected") == []
    assert [r["id"] for r in await service.latest_audits()] == ["audit-pi"]
    ctx.hosts.list.side_effect = [ctx.hosts.list.return_value, []]
    service.host_status.reset_mock()
    removed = await service.overview()
    assert removed["hosts"] == []
    assert removed["summary"]["hosts"] == removed["summary"]["hosts_known"] == 0
    assert removed["summary"]["score_reasons"] == []
    service.host_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_findings_stay_listed_behind_many_newer_resolved_ones(client, db_session, tmp_path, shield):
    """Viele neuere, erledigte Funde dürfen offene nicht aus der Liste drängen (Zähler und Liste aus einer Menge)."""
    token = await _bootstrap_owner(client)
    created = await client.post("/api/v1/hosts", headers=_auth_header(token),
                                json={"name": "server-viel", "address": "192.0.2.20", "tags": ["shield"]})
    assert created.status_code == 201, created.text
    host_id = created.json()["id"]
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    _, _, context = _build(tmp_path, ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"], permissions=["hosts.read"])
    ctx = SimpleNamespace(
        db=context.db, hosts=context.hosts,
        settings=SimpleNamespace(get=AsyncMock(return_value={}), core=AsyncMock(return_value="UTC")),
        notify=SimpleNamespace(send=AsyncMock()),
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
        db.add_all([finding(f"offen-{i}", "detected", timedelta(days=8, minutes=i)) for i in range(75)])
        db.add_all([finding(f"tresor-{i}", "quarantined", timedelta(days=7, minutes=i)) for i in range(5)])
        db.add_all([finding(f"weg-{i}", "deleted", timedelta(minutes=i)) for i in range(265)])

    overview = await service.overview()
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
        overview = await service.overview()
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
