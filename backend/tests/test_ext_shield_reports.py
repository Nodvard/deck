from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_sdk import Host
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

SRC = Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"
NOW = datetime(2026, 11, 9, 7, 0, tzinfo=UTC)


@pytest.fixture
def reports(monkeypatch):
    monkeypatch.syspath_prepend(str(SRC))
    from nodvard_deck_ext_shield import reports

    yield reports
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest_asyncio.fixture
async def ctx(reports):
    from nodvard_deck.db import Base as CoreBase
    from nodvard_deck.db.session import reset_engine_cache, set_engine_for_testing
    from nodvard_deck_ext_shield.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(CoreBase.metadata.create_all)
        await connection.run_sync(Base.metadata.create_all)
    set_engine_for_testing(engine)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    active = []

    @asynccontextmanager
    async def session():
        async with sessions() as db:
            active.append(db)
            try:
                yield db
                await db.commit()
            finally:
                active.remove(db)

    async def notify(notification, **kwargs):
        assert not active
        sent.append(notification)

    sent = []
    values = {}
    context = SimpleNamespace(
        db=SimpleNamespace(session=session),
        settings=SimpleNamespace(get=AsyncMock(side_effect=lambda: dict(values)), core=AsyncMock(return_value="Europe/Berlin")),
        hosts=SimpleNamespace(
            list=AsyncMock(return_value=[Host(id="pi", name="pi", display_name="Pi", address="pi")]),
            get=AsyncMock(side_effect=lambda host_id: next(
                (host for host in context.hosts.list.return_value if host.id == host_id), None
            )),
        ),
        notify=SimpleNamespace(send=AsyncMock(side_effect=notify)),
        exec=SimpleNamespace(run=AsyncMock(side_effect=AssertionError("Keine Serverabfragen"))),
        values=values, sent=sent,
    )
    yield context
    await engine.dispose()
    reset_engine_cache()


async def _seed(ctx):
    from nodvard_deck_ext_shield.models import (
        AuditRecord,
        BaselineRecord,
        FindingRecord,
        ScanRecord,
    )

    async with ctx.db.session() as db:
        db.add_all([
            BaselineRecord(id="pi:updates", host_id="pi", kind="updates", updated_at=NOW - timedelta(hours=1),
                           data={"count": 9, "security_count": 3, "checked_at": NOW.timestamp() - 3600}),
            BaselineRecord(id="pi:guard", host_id="pi", kind="guard", updated_at=NOW - timedelta(hours=2),
                           data={"fail2ban": "running", "banned_count": 4, "checked_at": NOW.timestamp() - 7200}),
            ScanRecord(id="scan", host_id="pi", host_name="Pi", kind="quick", trigger="schedule", status="infected",
                       started_at=NOW - timedelta(hours=3), finished_at=NOW - timedelta(hours=2), infected=1, files_scanned=50),
            ScanRecord(id="old-scan", host_id="pi", host_name="Pi", kind="quick", trigger="schedule", status="clean",
                       started_at=NOW - timedelta(days=3), finished_at=NOW - timedelta(days=3), infected=0),
            AuditRecord(id="audit", host_id="pi", host_name="Pi", status="ok", hardening_index=74,
                        created_at=NOW - timedelta(days=2)),
            AuditRecord(id="bad-audit", host_id="pi", host_name="Pi", status="error", created_at=NOW - timedelta(days=1)),
        ])
        for ident, detected, status, changed in [
            ("new", NOW - timedelta(days=1), "detected", None),
            ("done", NOW - timedelta(days=10), "quarantined", NOW - timedelta(days=1)),
            ("restored", NOW - timedelta(days=10), "restored", NOW - timedelta(days=1)),
            ("old", NOW - timedelta(days=8), "deleted", NOW - timedelta(days=8)),
            ("at-start", NOW - timedelta(days=7), "ignored", NOW - timedelta(days=7)),
            ("at-end", NOW, "detected", None),
        ]:
            db.add(FindingRecord(id=ident, host_id="pi", host_name="Pi", path=f"/tmp/{ident}", signature="Test.Signature",
                                 detected_at=detected, status=status, status_changed_at=changed))


async def test_snapshot_uses_saved_data_and_finding_window(reports, ctx):
    await _seed(ctx)
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    row = result["hosts"][0]
    assert row["updates"] == {"open": 9, "security": 3, "checked_at": NOW.timestamp() - 3600, "error": None, "reboot_required": None}
    assert row["scan"] == {"status": "infected", "infected": 1, "files_scanned": 50,
                           "started_at": NOW.timestamp() - 10800, "finished_at": NOW.timestamp() - 7200}
    assert row["fail2ban"] == {"status": "running", "banned": 4, "checked_at": NOW.timestamp() - 7200, "error": None}
    assert row["lynis"] == {"hardening_index": 74, "created_at": (NOW - timedelta(days=2)).timestamp()}
    assert [r["id"] for r in row["findings"]["new"]] == ["at-start", "new"]
    assert {r["id"] for r in row["findings"]["resolved"]} == {"at-start", "done"}
    assert row["certificates"] is None and row["expiring_certificates"] is None and "Außenprüfung" in result["certificates_note"]
    assert result["summary"] == {"updates": 9, "security_updates": 3, "new_findings": 2, "resolved_findings": 2,
                                 "unknown_update_hosts": 0, "unknown_security_update_hosts": 0}
    assert result["period_start"] == (NOW - timedelta(days=7)).timestamp()
    assert result["period_end"] == NOW.timestamp()
    ctx.exec.run.assert_not_awaited()


async def test_unknown_metrics_remain_unknown(reports, ctx):
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    row = result["hosts"][0]
    assert all(row[k] is None for k in ("updates", "scan", "fail2ban", "lynis", "certificates"))
    assert result["summary"]["unknown_update_hosts"] == 1
    assert result["summary"]["unknown_security_update_hosts"] == 1
    assert result["host_count"] == 1


@pytest.mark.parametrize("required", [True, False, None])
async def test_report_keeps_saved_reboot_state(reports, ctx, required):
    from nodvard_deck_ext_shield.models import BaselineRecord

    data = {"count": 0, "checked_at": NOW.timestamp() - 60}
    if required is not None:
        data["reboot_required"] = required
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:updates", host_id="pi", kind="updates", updated_at=NOW, data=data))
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    assert result["hosts"][0]["updates"]["reboot_required"] is required
    assert reports.WeeklyReportOut.model_validate(result).hosts[0].updates.reboot_required is required
    ctx.exec.run.assert_not_awaited()


async def test_unsupported_package_manager_keeps_reboot_state_unknown(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord
    from nodvard_deck_ext_shield.updates import parse_status

    status = parse_status("@@pm\nnone\n@@reboot\nno\n@@end\n")
    assert status.unsupported is True
    data = {**status.as_dict(), "checked_at": NOW.timestamp(), "attempted_at": NOW.timestamp()}
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:updates", host_id="pi", kind="updates", updated_at=NOW, data=data))
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    updates = result["hosts"][0]["updates"]
    assert updates["reboot_required"] is None
    assert updates["error"] == status.error
    assert reports.WeeklyReportOut.model_validate(result).hosts[0].updates.reboot_required is None
    ctx.exec.run.assert_not_awaited()


@pytest.mark.parametrize("state", ["findings", "clean", "unreadable", "unknown", "failed", "incomplete", "missing"])
async def test_report_keeps_saved_ssh_result(reports, ctx, state):
    from nodvard_deck_ext_shield.guard import GUARD_INCOMPLETE, Guard
    from nodvard_deck_ext_shield.intrusion import GuardSnapshot, check_sshd
    from nodvard_deck_ext_shield.models import BaselineRecord

    cfg, findings = check_sshd(["passwordauthentication yes", "permitrootlogin yes"])
    snap = GuardSnapshot(sshd=cfg, ssh_findings=findings)
    if state == "clean":
        snap.sshd, snap.ssh_findings = check_sshd(["passwordauthentication no", "permitrootlogin no"])
    elif state == "unreadable":
        snap = GuardSnapshot(sshd_error="sshd: Permission denied")
    elif state == "unknown":
        snap = GuardSnapshot()
    data = Guard(ctx, None)._view(snap, {}, {}, {})
    if state == "failed":
        data = {"error": "Nicht erreichbar"}
    elif state == "incomplete":
        data = {"error": GUARD_INCOMPLETE}
    data["checked_at"] = NOW.timestamp() - 120
    if state != "missing":
        async with ctx.db.session() as db:
            db.add(BaselineRecord(id="pi:guard", host_id="pi", kind="guard", updated_at=NOW, data=data))
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    ssh = result["hosts"][0]["ssh"]
    if state == "missing":
        assert ssh is None
    else:
        assert ssh == {"findings": data.get("ssh_findings"), "error": data.get("error") or data.get("ssh_error"),
                       "checked_at": data["checked_at"]}
        assert reports.WeeklyReportOut.model_validate(result).hosts[0].ssh.model_dump() == ssh
    ctx.exec.run.assert_not_awaited()


async def test_report_keeps_events_in_period_and_freezes_their_status(reports, ctx):
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    async with ctx.db.session() as db:
        for ident, host, created, acknowledged in [
            ("old", "pi", NOW - timedelta(days=8), False),
            ("start", "pi", NOW - timedelta(days=7), True),
            ("new", "pi", NOW - timedelta(days=1), False),
            ("end", "pi", NOW, False),
            ("other", "other", NOW - timedelta(days=1), False),
        ]:
            db.add(SecurityEventRecord(id=ident, host_id=host, host_name=host, kind="file_changed", severity="warning",
                                       title=f"Datei geändert: {ident}", detail={"path": "/etc/hosts"},
                                       acknowledged=acknowledged, created_at=created))
    service = reports.WeeklyReports(ctx)
    result = await service.generate(now=NOW)
    events = result["hosts"][0]["events"]
    assert [e["id"] for e in events] == ["start", "new"]
    assert events[0] == {"id": "start", "kind": "file_changed", "severity": "warning", "title": "Datei geändert: start",
                         "acknowledged": True, "created_at": (NOW - timedelta(days=7)).timestamp()}
    assert reports.WeeklyReportOut.model_validate(result).hosts[0].events[0].model_dump() == events[0]

    async def get_report(ident):
        return await service.get(ident, now=NOW)

    app = FastAPI()
    app.include_router(reports.build_router(SimpleNamespace(list=service.list, get=get_report)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{result['id']}")
    assert response.status_code == 200
    assert response.json()["hosts"][0]["events"] == events
    async with ctx.db.session() as db:
        (await db.get(SecurityEventRecord, "new")).acknowledged = True
    assert await service.get(result["id"], now=NOW) == result
    assert await service.generate(now=NOW + timedelta(days=1)) == result
    ctx.hosts.list.return_value = []
    assert (await service.get(result["id"], now=NOW))["hosts"] == []
    ctx.exec.run.assert_not_awaited()


async def test_old_report_does_not_invent_ssh_events_or_reboot_state(reports, ctx):
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    row = result["hosts"][0]
    row.pop("ssh", None)
    row.pop("events", None)
    row["updates"] = {"open": 0, "security": 0, "checked_at": NOW.timestamp(), "error": None}
    host = reports.WeeklyReportOut.model_validate(result).hosts[0]
    assert host.ssh is None and host.events is None and host.updates.reboot_required is None


def test_merged_report_keeps_latest_ssh_and_all_events(reports):
    base = {"host_id": "pi", "host_name": "Pi", "updates": None, "scan": None, "fail2ban": None, "lynis": None,
            "findings": {"new": [], "resolved": []}, "certificates": None}
    old = {**base, "ssh": {"checked_at": 1}, "events": [{"id": "old"}, {"id": "same", "acknowledged": False}]}
    new = {**base, "ssh": {"checked_at": 2}, "events": [{"id": "new"}, {"id": "same", "acknowledged": True}]}
    for target, source in [(new, old), (old, new)]:
        merged = reports._merge_host_rows(target, source)
        assert merged["ssh"] == new["ssh"]
        assert {e["id"] for e in merged["events"]} == {"old", "new", "same"}
    assert reports._merge_host_rows(base, new)["events"] == new["events"]
    assert reports._merge_host_rows(new, base)["ssh"] == new["ssh"]


async def test_unreadable_metrics_do_not_become_zero(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord

    async with ctx.db.session() as db:
        db.add_all([
            BaselineRecord(id="pi:updates", host_id="pi", kind="updates", updated_at=NOW,
                           data={"error": "Nicht erreichbar", "checked_at": NOW.timestamp()}),
            BaselineRecord(id="pi:guard", host_id="pi", kind="guard", updated_at=NOW,
                           data={"fail2ban": "noaccess", "banned_count": 0, "checked_at": NOW.timestamp()}),
        ])
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    assert result["hosts"][0]["updates"] is None
    assert result["hosts"][0]["fail2ban"]["banned"] is None
    assert result["summary"]["unknown_update_hosts"] == 1


async def test_missing_fail2ban_does_not_report_zero_bans(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord

    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:guard", host_id="pi", kind="guard", updated_at=NOW,
                              data={"fail2ban": "none", "banned_count": 0, "checked_at": NOW.timestamp()}))
    assert (await reports.WeeklyReports(ctx).generate(now=NOW))["hosts"][0]["fail2ban"]["banned"] is None


@pytest.mark.parametrize(("status", "expected"), [("none", None), ("stopped", None), ("running", 0)])
async def test_report_api_reads_old_fail2ban_counts(reports, ctx, status, expected):
    from functools import partial

    from nodvard_deck_ext_shield.models import WeeklyReportRecord

    service = reports.WeeklyReports(ctx)
    saved = await service.generate(now=NOW)
    old_result = {"status": status, "banned": 0, "checked_at": NOW.timestamp(), "error": None}
    async with ctx.db.session() as db:
        record = await db.get(WeeklyReportRecord, saved["id"])
        record.data = {**record.data, "hosts": [{**saved["hosts"][0], "fail2ban": old_result}]}

    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{saved['id']}")
    assert response.status_code == 200
    assert response.json()["hosts"][0]["fail2ban"] == {**old_result, "banned": expected}
    async with ctx.db.session() as db:
        assert (await db.get(WeeklyReportRecord, saved["id"])).data["hosts"][0]["fail2ban"] == old_result


async def test_snapshot_counts_findings_left_out_of_the_list(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord

    cve = {"status": "ok", "checked_at": NOW.timestamp(), "counts": {"high": 2, "critical": 1}, "error": None,
           "findings": [{"cve": "CVE-2026-1000"}],
           "truncated": [{"source": "linux", "packages": ["linux-libc-dev"], "count": 40},
                         {"source": "openssl", "packages": ["openssl"], "count": 2}]}
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data={"cve": cve}))
    assert (await reports.WeeklyReports(ctx).generate(now=NOW))["hosts"][0]["cve"]["findings"] == 43


async def test_snapshot_contains_cve_and_external_check_results(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord

    checks = {
        "cve": {"status": "ok", "checked_at": NOW.timestamp(), "counts": {"high": 2, "critical": 1},
                "findings": [{"cve": "CVE-2026-1000"}], "error": None},
        "external": {"status": "warning", "checked_at": NOW.timestamp(), "open_ports": [22, 443],
                     "new_ports": [443], "warnings": ["Zertifikat läuft bald ab."], "error": None},
    }
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data=checks))
    row = (await reports.WeeklyReports(ctx).generate(now=NOW))["hosts"][0]
    assert row["cve"] == {"status": "ok", "checked_at": NOW.timestamp(), "high": 2, "critical": 1,
                          "findings": 1, "error": None, "unrated": None}
    assert row["external"] == {"status": "warning", "checked_at": NOW.timestamp(), "open_ports": [22, 443],
                               "new_ports": [443], "warnings": ["Zertifikat läuft bald ab."], "error": None,
                               "ports_complete": False}


@pytest.mark.parametrize("warnings", [[], ["Der Dienstkatalog konnte nicht vollständig gelesen werden."]])
async def test_snapshot_keeps_nested_tls_warnings_with_service_addresses(reports, ctx, warnings):
    from functools import partial

    from nodvard_deck_ext_shield.models import BaselineRecord

    warning = "Der Dienst erlaubt veraltete Verschlüsselung: TLS 1.0."
    external = {
        "status": "warning", "checked_at": NOW.timestamp(), "open_ports": [443, 8443],
        "new_ports": [], "warnings": warnings, "error": None,
        "certificates": [
            {**_cert("dienst.example", 200), "status": "warning", "warnings": [warning]},
            {**_cert("dienst.example", 200, 8443), "status": "warning", "warnings": [warning]},
            {**_cert("sicher.example", 200), "warnings": []},
        ],
    }
    async with ctx.db.session() as db:
        db.add_all([
            BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data={"external": external}),
            BaselineRecord(id="pi:external", host_id="pi", kind="external", updated_at=NOW, data=external),
        ])
    service = reports.WeeklyReports(ctx)
    result = await service.generate(now=NOW)
    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{result['id']}")
    assert response.status_code == 200
    row = response.json()["hosts"][0]
    assert row["external"]["warnings"] == warnings + [
        f"dienst.example:443: {warning}", f"dienst.example:8443: {warning}",
    ]
    assert row["external"]["status"] == "warning"
    assert row["expiring_certificates"] == []
    async with ctx.db.session() as db:
        assert (await db.get(BaselineRecord, "pi:checks")).data == {"external": external}
        assert (await db.get(BaselineRecord, "pi:external")).data == external
    ctx.exec.run.assert_not_awaited()


@pytest.mark.parametrize(("cve_status", "external_status", "ports", "new_ports"), [
    ("error", "error", [], []),
    ("unsupported", "unavailable", [], []),
    ("unsupported", "unavailable", [22, 443], [443]),
])
async def test_report_keeps_confirmed_ports_from_incomplete_checks(reports, ctx, cve_status, external_status, ports, new_ports):
    from functools import partial

    from nodvard_deck_ext_shield.models import BaselineRecord

    checks = {
        "cve": {"status": cve_status, "checked_at": NOW.timestamp(), "findings": [],
                "counts": {"high": 0, "critical": 0}, "error": "Abgebrochen"},
        "external": {"status": external_status, "checked_at": NOW.timestamp(), "open_ports": ports,
                     "new_ports": new_ports, "warnings": [], "error": "Nicht erreichbar"},
    }
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data=checks))
    service = reports.WeeklyReports(ctx)
    result = await service.generate(now=NOW)
    row = result["hosts"][0]
    assert row["cve"]["high"] is None
    assert row["cve"]["critical"] is None
    assert row["cve"]["findings"] is None
    assert row["external"]["open_ports"] == (ports or None)
    assert row["external"]["new_ports"] == (new_ports or None)
    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{result['id']}")
    assert response.status_code == 200
    assert response.json()["hosts"][0] == row
    async with ctx.db.session() as db:
        assert (await db.get(BaselineRecord, "pi:checks")).data == checks


@pytest.mark.parametrize("ports", [[], [45001]])
@pytest.mark.parametrize("legacy", [False, True])
async def test_report_keeps_port_scan_completeness(reports, ctx, ports, legacy):
    from functools import partial

    from nodvard_deck_ext_shield.models import BaselineRecord, WeeklyReportRecord

    check = {"status": "warning", "open_ports": ports, "new_ports": [], "error": None, "warnings": []}
    if legacy:
        check["warnings"] = ["Die Portprüfung hat die Zeitgrenze erreicht. 2 von 65535 Ports wurden geprüft."]
    else:
        check["ports_complete"] = False
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data={"external": check}))
    service = reports.WeeklyReports(ctx)
    result = await service.generate(now=NOW)
    assert result["hosts"][0]["external"]["ports_complete"] is False
    if legacy:
        async with ctx.db.session() as db:
            record = await db.get(WeeklyReportRecord, result["id"])
            host = result["hosts"][0]
            external = {key: value for key, value in host["external"].items() if key != "ports_complete"}
            record.data = {**record.data, "hosts": [{**host, "external": external}]}
    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{result['id']}")
    assert response.status_code == 200
    row = response.json()["hosts"][0]["external"]
    assert row["ports_complete"] is False
    assert row["open_ports"] == ports


@pytest.mark.parametrize("legacy_flag", [{}, {"ports_complete": True}], ids=["missing", "wrong"])
@pytest.mark.parametrize("limited", [False, True], ids=["default", "port-limit"])
async def test_report_corrects_legacy_partial_scan(reports, ctx, monkeypatch, legacy_flag, limited):
    from functools import partial

    from nodvard_deck_ext_shield import external
    from nodvard_deck_ext_shield.models import BaselineRecord, WeeklyReportRecord

    open_port = 60000
    ctx.capabilities = SimpleNamespace(query=AsyncMock(return_value=[]))
    if limited:
        ctx.hosts.list.return_value[0].metadata["services"] = [{"published_ports": [*range(20000, 20200), open_port]}]

    async def scan(_address, ports, **_kwargs):
        return {port: "open" if port == open_port else "closed" for port in ports}, False

    monkeypatch.setattr(external, "_scan_ports", scan)
    check = await external.check_host(ctx, "pi")
    assert open_port not in check["checked_ports"]
    assert check["open_ports"] == []
    check.pop("ports_complete")
    check.update(legacy_flag)
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data={"external": check}))
    service = reports.WeeklyReports(ctx)
    saved = await service.generate(now=NOW)
    host = saved["hosts"][0]
    assert host["external"]["ports_complete"] is False
    assert host["external"]["open_ports"] == (None if limited else [])

    async with ctx.db.session() as db:
        record = await db.get(WeeklyReportRecord, saved["id"])
        legacy_external = {**host["external"], "open_ports": [], "ports_complete": True}
        record.data = {**record.data, "hosts": [{**host, "external": legacy_external}]}
    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{saved['id']}")
    assert response.status_code == 200
    assert response.json()["hosts"][0]["external"]["ports_complete"] is False


@pytest.mark.parametrize(("states", "default_state", "expected_complete", "expected_ports"), [
    ({22: "unknown", 443: "open"}, "closed", False, [443]),
    ({}, "filtered", False, None),
    ({}, "closed", True, []),
])
async def test_report_uses_scan_result_when_certificate_check_fails(
    reports, ctx, monkeypatch, states, default_state, expected_complete, expected_ports,
):
    from functools import partial

    from nodvard_deck_ext_shield import external
    from nodvard_deck_ext_shield.models import BaselineRecord

    ctx.capabilities = SimpleNamespace(query=AsyncMock(return_value=[]))
    host = ctx.hosts.list.return_value[0]
    host.metadata["url"] = "https://pi"

    async def scan(_address, ports, **_kwargs):
        return {port: states.get(port, default_state) for port in ports}, False

    monkeypatch.setattr(external, "_scan_ports", scan)
    handshake = AsyncMock(side_effect=OSError("Dienst nicht erreichbar"))
    monkeypatch.setattr(external, "_handshake", handshake)
    monkeypatch.setattr(external, "_weak_protocols", AsyncMock(return_value=([], False)))
    check = await external.check_host(ctx, "pi", scan_all_ports=True)
    assert check["status"] == "unavailable"
    handshake.assert_awaited_once()
    cert_error = check["certificates"][0]["error"]
    assert cert_error.startswith("Das Zertifikat konnte nicht gelesen werden.")
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data={"external": check}))

    service = reports.WeeklyReports(ctx)
    saved = await service.generate(now=NOW)
    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{saved['id']}")
    assert response.status_code == 200
    row = response.json()["hosts"][0]["external"]
    assert f"pi:443: {cert_error}" in row["warnings"]
    assert row["error"] == check["error"]
    assert row["ports_complete"] is expected_complete
    assert row["open_ports"] == expected_ports


@pytest.mark.parametrize(("address", "checked_ports", "port_warning", "ports", "complete"), [
    ("server.example", "all", None, [], False),
    ("server.example", "all", None, [443], False),
    (None, "all", None, [], False),
    ("192.0.2.1", "all", None, [], True),
    ("2001:db8::1", "all", None, [443], True),
    ("192.0.2.1", [22, 443], None, [], False),
    ("192.0.2.1", [], None, [], False),
    ("192.0.2.1", "all", "1 Ports haben nicht eindeutig geantwortet; sie gelten nicht als geschlossen.", [], False),
    ("192.0.2.1", "all", "1 Ports haben nicht innerhalb der Frist geantwortet. Eine Firewall kann sie filtern; "
                         "sie waren für Deck nicht erreichbar und gelten nicht als sicher geschlossen.", [], False),
])
async def test_report_only_confirms_proven_legacy_port_coverage(reports, ctx, address, checked_ports, port_warning, ports, complete):
    from functools import partial

    from nodvard_deck_ext_shield.models import BaselineRecord

    check = {"status": "unavailable", "address": address, "open_ports": ports, "new_ports": [], "checked_ports": checked_ports,
             "warnings": [port_warning] if port_warning else [], "error": "Die Außenprüfung war unvollständig.",
             "certificates": [{"hostname": "pi", "port": 443, "status": "unavailable", "warnings": []}]}
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data={"external": check}))
    service = reports.WeeklyReports(ctx)
    saved = await service.generate(now=NOW)
    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{saved['id']}")
    assert response.status_code == 200
    row = response.json()["hosts"][0]["external"]
    assert row["ports_complete"] is complete
    assert row["open_ports"] == (ports if complete else ports or None)


async def test_saved_report_restores_empty_port_lists_for_complete_scan(reports, ctx):
    from functools import partial

    from nodvard_deck_ext_shield.models import BaselineRecord, WeeklyReportRecord

    error = "Die Außenprüfung war unvollständig."
    check = {"status": "unavailable", "open_ports": [], "new_ports": [], "ports_complete": True,
             "checked_ports": "all", "warnings": [], "error": error}
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data={"external": check}))
    service = reports.WeeklyReports(ctx)
    saved = await service.generate(now=NOW)
    expected = {**check, "checked_at": NOW.timestamp()}
    assert saved["hosts"][0]["external"] == expected
    async with ctx.db.session() as db:
        record = await db.get(WeeklyReportRecord, saved["id"])
        host = saved["hosts"][0]
        old_external = {**expected, "open_ports": None, "new_ports": None}
        record.data = {**record.data, "hosts": [{**host, "external": old_external}]}

    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{saved['id']}")
    assert response.status_code == 200
    assert response.json()["hosts"][0]["external"] == {k: v for k, v in expected.items() if k != "checked_ports"}


@pytest.mark.parametrize("status", ["ok", "error"])
async def test_report_api_keeps_unrated_cves_even_without_listed_findings(reports, ctx, status):
    from functools import partial

    from nodvard_deck_ext_shield.models import BaselineRecord

    unrated = {"no_fix": 2, "unimportant": 1, "undetermined": 3, "foreign": 4}
    check = {"status": status, "findings": [], "counts": {"high": 0, "critical": 0}, "unrated": unrated}
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:checks", host_id="pi", kind="checks", updated_at=NOW, data={"cve": check}))
    service = reports.WeeklyReports(ctx)
    saved = await service.generate(now=NOW)
    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{saved['id']}")
    assert response.status_code == 200
    assert response.json()["hosts"][0]["cve"] == {
        "status": status, "checked_at": NOW.timestamp(), "error": None, "unrated": unrated,
        **dict.fromkeys(("high", "critical", "findings"), 0 if status == "ok" else None),
    }


@pytest.mark.parametrize("legacy", [True, False])
async def test_api_distinguishes_legacy_reports_from_unchecked_hosts(reports, ctx, legacy):
    from functools import partial

    from nodvard_deck_ext_shield.models import WeeklyReportRecord

    service = reports.WeeklyReports(ctx)
    result = await service.generate(now=NOW)
    if legacy:
        async with ctx.db.session() as db:
            record = await db.get(WeeklyReportRecord, result["id"])
            row = {k: v for k, v in record.data["hosts"][0].items()
                   if k not in ("cve", "external", "checks_recorded")}
            record.data = {**record.data, "hosts": [row]}
    service.get = partial(service.get, now=NOW)
    app = FastAPI()
    app.include_router(reports.build_router(service))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/reports/{result['id']}")
    assert response.status_code == 200
    row = response.json()["hosts"][0]
    assert row["checks_recorded"] is (not legacy)
    assert row["cve"] is None and row["external"] is None


@pytest.mark.parametrize("required", [True, False, None])
async def test_failed_update_check_keeps_last_good_stand_and_error(reports, ctx, required):
    from nodvard_deck_ext_shield.models import BaselineRecord

    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:updates", host_id="pi", kind="updates", updated_at=NOW,
                              data={"count": 9, "security_count": 3, "checked_at": NOW.timestamp() - 86400,
                                    "error": "Nicht erreichbar", "attempted_at": NOW.timestamp(),
                                    "reboot_required": required}))
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    assert result["hosts"][0]["updates"] == {"open": 9, "security": 3, "checked_at": NOW.timestamp() - 86400,
                                             "error": "Nicht erreichbar", "reboot_required": required}
    assert result["summary"]["unknown_update_hosts"] == 0


async def test_running_scan_does_not_hide_last_completed_result(reports, ctx):
    from nodvard_deck_ext_shield.models import ScanRecord

    await _seed(ctx)
    async with ctx.db.session() as db:
        db.add(ScanRecord(id="running", host_id="pi", host_name="Pi", kind="deep", trigger="schedule", status="running",
                          started_at=NOW - timedelta(minutes=1), infected=0))
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    assert result["hosts"][0]["scan"]["status"] == "infected"


async def test_snapshot_is_immutable_once_per_local_week(reports, ctx):
    await _seed(ctx)
    first = await reports.WeeklyReports(ctx).generate(now=NOW)
    from nodvard_deck_ext_shield.models import BaselineRecord

    async with ctx.db.session() as db:
        (await db.get(BaselineRecord, "pi:updates")).data = {"count": 0, "security_count": 0}
    repeated = await reports.WeeklyReports(ctx).generate(now=NOW + timedelta(days=2))
    assert repeated == first
    assert len(ctx.sent) == 1
    assert ctx.sent[0].payload == {"notification_type": "shield.weekly_report", "host_id": "pi",
                                  "path": f"/ext/shield/soc?tab=reports&report={first['id']}"}
    assert ctx.sent[0].correlation_id == f"shield-weekly:{first['id']}"
    assert "9" in ctx.sent[0].body and "3" in ctx.sent[0].body
    assert ctx.notify.send.call_args.kwargs == {"raise_on_failure": True}


@pytest.mark.parametrize("read", ["detail", "list", "generate", "retry"])
async def test_saved_report_ignores_deleted_hosts_and_recounts_remaining_hosts(reports, ctx, read):
    from nodvard_deck_ext_shield.models import WeeklyReportRecord

    await _seed(ctx)
    nas = Host(id="nas", name="nas", display_name="NAS", address="nas")
    ctx.hosts.list.return_value.append(nas)
    service = reports.WeeklyReports(ctx)
    if read == "retry":
        ctx.notify.send.side_effect = RuntimeError("Kanal ausgefallen")
        with pytest.raises(RuntimeError, match="Kanal ausgefallen"):
            await service.generate(now=NOW)
        ctx.notify.send.side_effect = None
    else:
        await service.generate(now=NOW)
    async with ctx.db.session() as db:
        saved = (await db.get(WeeklyReportRecord, "2026-11-09")).data
    assert saved["host_count"] == 2 and saved["summary"]["updates"] == 9
    ctx.values["av_host_tag"] = "andere-markierung"
    ctx.hosts.list.return_value = [nas.model_copy(update={"has_credential": False})]
    ctx.hosts.list.reset_mock()
    if read == "detail":
        result = await service.get(saved["id"], now=NOW)
    elif read == "list":
        result = (await service.list(now=NOW))["items"][0]
    else:
        result = await service.generate(now=NOW + timedelta(hours=1))
    assert result["host_count"] == 1
    assert result["summary"] == {"updates": 0, "security_updates": 0, "new_findings": 0, "resolved_findings": 0,
                                 "unknown_update_hosts": 1, "unknown_security_update_hosts": 1}
    if read != "list":
        assert [r["host_id"] for r in result["hosts"]] == ["nas"]
    ctx.hosts.list.assert_awaited_once_with()
    if read == "retry":
        notification = ctx.notify.send.call_args.args[0]
        assert notification.body.startswith("1 Server: 0 offene Updates")
        assert notification.payload["host_id"] == "nas"
    async with ctx.db.session() as db:
        assert (await db.get(WeeklyReportRecord, saved["id"])).data == saved


async def test_saved_report_keeps_host_after_real_merge(reports, ctx, test_settings, tmp_path):
    from nodvard_deck.services import hosts
    from nodvard_deck.services.host_merge import merge_discovered
    from nodvard_sdk import DiscoveredHost
    from test_ext_context import _build

    _, _, context = _build(
        tmp_path, ext_id="shield", permissions=["hosts.read", "hosts.write", "notify.send"], settings=test_settings,
    )

    @asynccontextmanager
    async def extension_session():
        async with ctx.db.session() as db:
            yield db

    context.db = SimpleNamespace(session=extension_session)
    discovered = (await context.hosts.upsert_discovered([DiscoveredHost(
        name="entdeckt", display_name="Entdeckt", address="192.0.2.20", provider_ref="node/100",
        metadata={"identity_addresses": ["192.0.2.20"]},
    )]))[0]
    async with ctx.db.session() as db:
        from nodvard_deck_ext_shield.models import FindingRecord

        await hosts.add_credential(
            db, test_settings, host_id=discovered.id, kind="ssh_password", username="admin", port=22,
            secret_value="test-password",
        )
        db.add(FindingRecord(
            id="fund-vom-quellserver", host_id=discovered.id, host_name="Entdeckt", path="/tmp/fund",
            signature="Test.Signature", detected_at=NOW - timedelta(days=1), status="detected",
        ))
        manual = await hosts.create_host(db, name="von-hand", address="192.0.2.99")
        await hosts.add_credential(
            db, test_settings, host_id=manual.id, kind="ssh_password", username="admin", port=22,
            secret_value="test-password",
        )
        manual_id = manual.id
    service = reports.WeeklyReports(context)
    service._send = AsyncMock()
    saved = await service.generate(now=NOW)
    assert {row["host_id"] for row in saved["hosts"]} == {discovered.id, manual_id}
    assert saved["host_count"] == 2

    async with ctx.db.session() as db:
        manual = await db.get(hosts.Host, manual_id)
        manual.address = "192.0.2.20"
        await db.flush()
        assert await merge_discovered(db) == {discovered.id: manual.id}

    detail = await service.get(saved["id"], now=NOW)
    listing = (await service.list(now=NOW))["items"][0]
    generated = await service.generate(now=NOW + timedelta(hours=1))
    assert detail is not None
    for result in (detail, generated):
        assert [row["host_id"] for row in result["hosts"]] == [manual_id]
        assert result["hosts"][0]["host_name"] == "von-hand"
        assert [finding["id"] for finding in result["hosts"][0]["findings"]["new"]] == ["fund-vom-quellserver"]
        assert result["host_count"] == 1
        assert result["summary"]["new_findings"] == 1
    assert listing["host_count"] == 1
    assert listing["summary"]["new_findings"] == 1


async def test_report_week_uses_installation_timezone(reports, ctx):
    ctx.settings.core.return_value = "America/Los_Angeles"
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    assert result["id"] == "2026-11-02"
    assert result["created_at"] == NOW.timestamp()


async def test_delivery_failure_retries_saved_report_without_new_snapshot(reports, ctx):
    service = reports.WeeklyReports(ctx)
    ctx.notify.send.side_effect = RuntimeError("Kanal ausgefallen")
    with pytest.raises(RuntimeError, match="Kanal ausgefallen"):
        await service.generate(now=NOW)
    ctx.notify.send.side_effect = None
    result = await reports.WeeklyReports(ctx).generate(now=NOW + timedelta(hours=1))
    assert result["created_at"] == NOW.timestamp()
    assert ctx.notify.send.await_count == 2
    await service.generate(now=NOW + timedelta(hours=2))
    assert ctx.notify.send.await_count == 2


async def test_cancelled_delivery_retries_saved_snapshot(reports, ctx):
    ctx.notify.send.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await reports.WeeklyReports(ctx).generate(now=NOW)
    ctx.notify.send.side_effect = None
    result = await reports.WeeklyReports(ctx).generate(now=NOW + timedelta(hours=1))
    assert result["created_at"] == NOW.timestamp()
    assert ctx.notify.send.await_count == 2


async def test_unknown_security_count_is_named_in_summary_and_notification(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord

    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:updates", host_id="pi", kind="updates", updated_at=NOW,
                              data={"count": 9, "checked_at": NOW.timestamp()}))
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    assert result["hosts"][0]["updates"]["security"] is None
    assert result["summary"]["unknown_security_update_hosts"] == 1
    assert "Sicherheitsupdate-Stand bei 1 Servern unbekannt" in ctx.sent[0].body


async def test_concurrent_runs_deliver_once(reports, ctx):
    service = reports.WeeklyReports(ctx)
    results = await asyncio.gather(service.generate(now=NOW), service.generate(now=NOW))
    assert results[0] == results[1] and len(ctx.sent) == 1


async def test_next_report_starts_at_last_report_end_and_retains_twelve_weeks(reports, ctx):
    from nodvard_deck_ext_shield.models import WeeklyReportRecord

    service = reports.WeeklyReports(ctx)
    for weeks in range(14):
        result = await service.generate(now=NOW + timedelta(weeks=weeks))
        if weeks:
            assert result["period_start"] == (NOW + timedelta(weeks=weeks - 1)).timestamp()
    now = NOW + timedelta(weeks=13)
    listing = await service.list(now=now)
    assert listing["total"] == len(listing["items"]) == 12
    assert listing["items"][0]["id"] == result["id"]
    assert all("hosts" not in row for row in listing["items"])
    assert await service.get("2026-11-09", now=now) is None
    async with ctx.db.session() as db:
        assert len((await db.scalars(select(WeeklyReportRecord))).all()) == 12


async def test_earlier_schedule_still_keeps_only_twelve_reports(reports, ctx):
    from nodvard_deck_ext_shield.models import WeeklyReportRecord

    service = reports.WeeklyReports(ctx)
    first = None
    for week in range(13):
        now = NOW + timedelta(weeks=week, minutes=-week)
        report = await service.generate(now=now)
        first = first or report
    assert await service.get(first["id"], now=now) is None
    async with ctx.db.session() as db:
        assert len((await db.scalars(select(WeeklyReportRecord))).all()) == 12


async def test_only_shield_target_hosts_are_included(reports, ctx):
    ctx.values["av_host_tag"] = "protected"
    ctx.hosts.list.return_value = [
        Host(id="pi", name="pi", display_name="Pi", address="pi"),
        Host(id="win", name="win", display_name="Windows", address="win", os_family="windows"),
        Host(id="remote", name="remote", display_name="Extern", address="remote", has_credential=False),
    ]
    result = await reports.WeeklyReports(ctx).generate(now=NOW)
    assert [r["host_id"] for r in result["hosts"]] == ["pi"]
    ctx.hosts.list.assert_awaited_once_with(tag="protected")


async def test_api_history_detail_and_missing(reports, ctx):
    saved = await reports.WeeklyReports(ctx).generate(now=NOW)
    app = FastAPI()
    service = reports.WeeklyReports(ctx)
    app.include_router(reports.build_router(service))
    service.list = AsyncMock(return_value={"items": [{k: v for k, v in saved.items() if k not in ("hosts", "certificates_note")}], "total": 1})
    service.get = AsyncMock(side_effect=lambda ident: saved if ident == saved["id"] else None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/reports")
        detail = await client.get(f"/reports/{saved['id']}")
        missing = await client.get("/reports/missing")
    assert listing.status_code == 200 and listing.json()["total"] == 1
    assert detail.status_code == 200 and detail.json() == saved
    assert missing.status_code == 404
    schema = app.openapi()
    assert "WeeklyReportOut" in schema["components"]["schemas"]
    assert "application/json" in schema["paths"]["/reports/{report_id}"]["get"]["responses"]["404"]["content"]
    assert schema["paths"]["/reports/{report_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/WeeklyReportOut")


async def test_job_registers_default_custom_disabled_and_fallback(reports, ctx):
    from nodvard_deck.core.cron import cron_trigger

    jobs = []
    ctx.scheduler = SimpleNamespace(validate_schedule=lambda value: cron_trigger(value), register_job=AsyncMock(side_effect=jobs.append))
    service = reports.WeeklyReports(ctx)
    await reports.register_job(ctx, service)
    assert (jobs[-1].id, jobs[-1].schedule, jobs[-1].enabled) == ("weekly-report", "0 8 * * 1", True)
    next_run = cron_trigger(jobs[-1].schedule, timezone="Europe/Berlin").get_next_fire_time(None, NOW)
    assert next_run == NOW
    ctx.values.update(weekly_report_cron="30 19 * * 5", weekly_report_enabled=False)
    await reports.register_job(ctx, service)
    assert jobs[-1].enabled is False
    ctx.values["weekly_report_enabled"] = True
    await reports.register_job(ctx, service)
    assert jobs[-1].schedule == "30 19 * * 5"
    service.generate = AsyncMock(return_value={"id": "test"})
    assert await jobs[-1].handler() == {"id": "test"}
    ctx.values.update(weekly_report_cron="broken", weekly_report_enabled=True)
    await reports.register_job(ctx, service)
    assert jobs[-1].schedule == reports.DEFAULT_CRON
    assert "ungültig" in ctx.sent[-1].title


async def test_disabled_job_handler_does_not_generate(reports, ctx):
    ctx.values["weekly_report_enabled"] = False
    assert await reports.WeeklyReports(ctx).run() == {"skipped": True}
    ctx.hosts.list.assert_not_awaited()


def _cert(name, days, port=443):
    return {"hostname": name, "port": port, "status": "ok", "expires_at": NOW.timestamp() + days * 86400, "days_remaining": days}


async def test_expiring_certificates_come_from_the_external_check(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord

    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:external", host_id="pi", kind="external", updated_at=NOW,
                              data={"status": "ok", "certificates": [_cert("fern.example", 200), _cert("bald.example", 9),
                                                                      _cert("alt.example", -3, 8443)]}))
    row = (await reports.WeeklyReports(ctx).generate(now=NOW))["hosts"][0]
    assert [(c["hostname"], c["port"], c["days_remaining"]) for c in row["expiring_certificates"]] == [
        ("alt.example", 8443, -3), ("bald.example", 443, 9)]


async def test_checked_host_without_expiring_certificates_gets_an_empty_list(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord

    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:external", host_id="pi", kind="external", updated_at=NOW,
                              data={"status": "ok", "certificates": [_cert("fern.example", 200)]}))
    assert (await reports.WeeklyReports(ctx).generate(now=NOW))["hosts"][0]["expiring_certificates"] == []


async def test_days_remaining_count_from_report_time_not_check_time(reports, ctx):
    from nodvard_deck_ext_shield.models import BaselineRecord

    checked = NOW - timedelta(days=20)
    stale = {"hostname": "alt.example", "port": 443, "status": "ok", "expires_at": NOW.timestamp() + 15 * 86400,
             "days_remaining": 35}
    async with ctx.db.session() as db:
        db.add(BaselineRecord(id="pi:external", host_id="pi", kind="external", updated_at=checked,
                              data={"status": "ok", "checked_at": checked.timestamp(), "certificates": [stale]}))
    row = (await reports.WeeklyReports(ctx).generate(now=NOW))["hosts"][0]
    assert [(c["hostname"], c["days_remaining"]) for c in row["expiring_certificates"]] == [("alt.example", 15)]
    assert row["certificates_checked_at"] == checked.timestamp()
