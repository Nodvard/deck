"""Wöchentliche Berichte aus den gespeicherten Shield-Ergebnissen."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException
from nodvard_sdk import Notification, Severity
from pydantic import BaseModel
from sqlalchemy import delete, select, update

from .checks import CveUnrated
from .defender_api import _JobSpec, _register_job
from .external import PORT_SCAN_LIMIT_WARNING, PORT_SCAN_TIMEOUT_WARNING, PORTS_FILTERED_WARNING, PORTS_UNKNOWN_WARNING
from .history import _ts
from .hostscope import host_scope
from .ids import SOC_PATH
from .models import (
    AuditRecord,
    BaselineRecord,
    FindingRecord,
    ScanRecord,
    SecurityEventRecord,
    WeeklyReportRecord,
)
from .patching import schedule_zone

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext
    from nodvard_sdk.context import HostsHandle

DEFAULT_CRON = "0 8 * * 1"
RETENTION = timedelta(weeks=12)
EXPIRY_DAYS = 30
CERTIFICATES_NOTE = "Zertifikate stammen aus der letzten Außenprüfung des jeweiligen Servers."


class ReportSummary(BaseModel):
    updates: int
    security_updates: int
    new_findings: int
    resolved_findings: int
    unknown_update_hosts: int
    unknown_security_update_hosts: int


class ReportUpdates(BaseModel):
    open: int
    security: int | None
    checked_at: float
    error: str | None
    reboot_required: bool | None = None


class ReportSshFinding(BaseModel):
    key: str
    value: str
    severity: str
    text: str
    advice: str


class ReportSsh(BaseModel):
    findings: list[ReportSshFinding] | None
    checked_at: float
    error: str | None


class ReportEvent(BaseModel):
    id: str
    kind: str
    severity: str
    title: str
    acknowledged: bool
    created_at: float


class ReportScan(BaseModel):
    status: str
    infected: int
    files_scanned: int | None
    started_at: float
    finished_at: float | None


class ReportFail2ban(BaseModel):
    status: str
    banned: int | None
    checked_at: float
    error: str | None


class ReportLynis(BaseModel):
    hardening_index: int
    created_at: float


class ReportCve(BaseModel):
    status: str
    checked_at: float
    high: int | None
    critical: int | None
    findings: int | None
    error: str | None
    unrated: CveUnrated | None = None


class ReportExternal(BaseModel):
    status: str
    checked_at: float
    open_ports: list[int] | None
    new_ports: list[int] | None
    warnings: list[str]
    error: str | None
    ports_complete: bool | None = None


class ReportFinding(BaseModel):
    id: str
    path: str
    signature: str
    status: str


class ReportFindings(BaseModel):
    new: list[ReportFinding]
    resolved: list[ReportFinding]


class ReportCertificate(BaseModel):
    hostname: str
    port: int
    expires_at: float
    days_remaining: float


class ReportHost(BaseModel):
    host_id: str
    host_name: str
    updates: ReportUpdates | None
    scan: ReportScan | None
    fail2ban: ReportFail2ban | None
    lynis: ReportLynis | None
    checks_recorded: bool = False
    cve: ReportCve | None = None
    external: ReportExternal | None = None
    findings: ReportFindings
    certificates: None
    expiring_certificates: list[ReportCertificate] | None = None
    certificates_checked_at: float | None = None
    ssh: ReportSsh | None = None
    events: list[ReportEvent] | None = None


class WeeklyReportMeta(BaseModel):
    id: str
    created_at: float
    period_start: float
    period_end: float
    host_count: int
    summary: ReportSummary


class WeeklyReportOut(WeeklyReportMeta):
    hosts: list[ReportHost]
    certificates_note: str


class WeeklyReportList(BaseModel):
    items: list[WeeklyReportMeta]
    total: int


def _updates(row: BaselineRecord | None) -> dict | None:
    if row is None:
        return None
    data = row.data
    if not isinstance(data.get("count"), int) or (data.get("error") and not data.get("checked_at")):
        return None
    return {"open": data["count"], "security": data.get("security_count"),
            "checked_at": data.get("checked_at") or _ts(row.updated_at), "error": data.get("error"),
            "reboot_required": None if data.get("unsupported") else data.get("reboot_required")}


def _ssh(row: BaselineRecord | None) -> dict | None:
    if row is None:
        return None
    data = row.data
    return {"findings": data.get("ssh_findings") if not data.get("error") else None,
            "checked_at": data.get("checked_at") or _ts(row.updated_at),
            "error": data.get("error") or data.get("ssh_error")}


def _ports_complete(result: dict) -> bool:
    if result.get("checked_ports") != "all":
        return False
    if "ports_complete" not in result:
        # Bei älteren Messungen belegt nur eine gespeicherte IP-Adresse ein einzelnes Ziel.
        try:
            ip_address(str(result.get("address") or ""))
        except ValueError:
            return False
    elif result["ports_complete"] is not True:
        return False
    return not any(
        warning.startswith((PORT_SCAN_LIMIT_WARNING, PORT_SCAN_TIMEOUT_WARNING))
        or warning.partition(" ")[2].startswith((PORTS_UNKNOWN_WARNING, PORTS_FILTERED_WARNING))
        for warning in result.get("warnings", [])
    )


def _certificates(row: BaselineRecord | None, now: datetime) -> dict | None:
    """Zertifikate der letzten Außenprüfung, die bis `EXPIRY_DAYS` nach `now` ablaufen oder abgelaufen sind, mit Restlaufzeit
    ab `now`; `None` ohne Prüfung."""
    if row is None or not isinstance(row.data.get("certificates"), list):
        return None
    soon = []
    for c in row.data["certificates"]:
        if not (isinstance(c, dict) and isinstance(c.get("hostname"), str) and isinstance(c.get("port"), int)
                and isinstance(c.get("expires_at"), (int, float))):
            continue
        days = math.floor((c["expires_at"] - now.timestamp()) / 86400)
        if days <= EXPIRY_DAYS:
            soon.append({"hostname": c["hostname"], "port": c["port"], "expires_at": c["expires_at"], "days_remaining": days})
    soon.sort(key=lambda c: (c["expires_at"], c["hostname"], c["port"]))
    return {"checked_at": row.data.get("checked_at") or _ts(row.updated_at), "items": soon}


def _fail2ban(row: BaselineRecord | None) -> dict | None:
    if row is None:
        return None
    data = row.data
    known = data.get("fail2ban") == "running" and not data.get("error")
    return {"status": data.get("fail2ban") or "unknown", "banned": data.get("banned_count") if known else None,
            "checked_at": data.get("checked_at") or _ts(row.updated_at), "error": data.get("error")}


def _finding(row: FindingRecord) -> dict:
    return {"id": row.id, "path": row.path, "signature": row.signature, "status": row.status}


def _summary(rows: list[dict]) -> dict:
    return {
        "updates": sum(r["updates"]["open"] for r in rows if r["updates"]),
        "security_updates": sum(r["updates"]["security"] or 0 for r in rows if r["updates"]),
        "new_findings": sum(len(r["findings"]["new"]) for r in rows),
        "resolved_findings": sum(len(r["findings"]["resolved"]) for r in rows),
        "unknown_update_hosts": sum(r["updates"] is None for r in rows),
        "unknown_security_update_hosts": sum(r["updates"] is None or r["updates"]["security"] is None for r in rows),
    }


def _latest(target: dict | None, source: dict | None, *fields: str) -> dict | None:
    if target is None or source is None:
        return target or source
    target_time = next((target.get(field) for field in fields if target.get(field) is not None), 0)
    source_time = next((source.get(field) for field in fields if source.get(field) is not None), 0)
    return target if target_time >= source_time else source


def _merge_host_rows(target: dict, source: dict) -> dict:
    row = {**target}
    row["updates"] = _latest(target["updates"], source["updates"], "checked_at")
    row["scan"] = _latest(target["scan"], source["scan"], "finished_at", "started_at")
    row["fail2ban"] = _latest(target["fail2ban"], source["fail2ban"], "checked_at")
    row["lynis"] = _latest(target["lynis"], source["lynis"], "created_at")
    row["checks_recorded"] = target.get("checks_recorded", False) or source.get("checks_recorded", False)
    row["cve"] = _latest(target.get("cve"), source.get("cve"), "checked_at")
    row["external"] = _latest(target.get("external"), source.get("external"), "checked_at")
    row["ssh"] = _latest(target.get("ssh"), source.get("ssh"), "checked_at")
    if target.get("events") is not None or source.get("events") is not None:
        row["events"] = list({event["id"]: event for event in (source.get("events") or []) + (target.get("events") or [])}.values())
    row["findings"] = {
        kind: list({finding["id"]: finding for finding in source["findings"][kind] + target["findings"][kind]}.values())
        for kind in ("new", "resolved")
    }
    if (source.get("certificates_checked_at") or 0) > (target.get("certificates_checked_at") or 0):
        row["expiring_certificates"] = source.get("expiring_certificates")
        row["certificates_checked_at"] = source.get("certificates_checked_at")
    return row


async def _for_hosts(report: dict, hosts: HostsHandle, ids: set[str]) -> dict:
    resolved = []
    for row in report["hosts"]:
        row = {**row, "checks_recorded": row.get("checks_recorded", "cve" in row or "external" in row)}
        if (external := row.get("external")):
            ports_complete = _ports_complete(external)
            row["external"] = {**external, "ports_complete": ports_complete}
            if ports_complete:
                row["external"]["open_ports"] = external.get("open_ports") or []
                row["external"]["new_ports"] = external.get("new_ports") or []
        if (fail2ban := row.get("fail2ban")) and fail2ban.get("status") in ("none", "stopped"):
            row["fail2ban"] = {**fail2ban, "banned": None}
        if row["host_id"] in ids:
            resolved.append((row, True))
            continue
        host = await hosts.get(row["host_id"])
        if host is not None and host.id in ids:
            resolved.append(({**row, "host_id": host.id}, False))
    rows_by_id = {}
    for row, is_target in resolved:
        current = rows_by_id.get(row["host_id"])
        if current is None:
            rows_by_id[row["host_id"]] = (row, is_target)
        elif is_target:
            rows_by_id[row["host_id"]] = (_merge_host_rows(row, current[0]), True)
        else:
            rows_by_id[row["host_id"]] = (_merge_host_rows(current[0], row), current[1])
    rows = [row for row, _ in rows_by_id.values()]
    return {**report, "hosts": rows, "host_count": len(rows), "summary": _summary(rows)}


class WeeklyReports:
    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx
        self._lock = asyncio.Lock()

    async def run(self) -> dict:
        if not (await self._ctx.settings.get()).get("weekly_report_enabled", True):
            return {"skipped": True}
        return await self.generate()

    async def generate(self, *, now: datetime | None = None) -> dict:
        now = now or datetime.now(UTC)
        local = now.astimezone(await schedule_zone(self._ctx))
        ident = (local.date() - timedelta(days=local.weekday())).isoformat()
        async with self._lock:
            async with self._ctx.db.session() as db:
                await db.execute(delete(WeeklyReportRecord).where(WeeklyReportRecord.created_at <= now - RETENTION))
                existing = await db.get(WeeklyReportRecord, ident)
                previous = await db.scalar(select(WeeklyReportRecord).order_by(WeeklyReportRecord.period_end.desc()).limit(1))
                start = previous.period_end if previous is not None else now - timedelta(weeks=1)
                saved = existing.data if existing is not None else None
            if saved is None:
                saved = await self._snapshot(ident, start, now)
                async with self._ctx.db.session() as db:
                    db.add(WeeklyReportRecord(id=ident, created_at=now, period_start=start, period_end=now, data=saved))
                    await db.flush()
                    older = select(WeeklyReportRecord.id).order_by(WeeklyReportRecord.created_at.desc()).offset(12)
                    await db.execute(delete(WeeklyReportRecord).where(WeeklyReportRecord.id.in_(older)))
            else:
                saved = await _for_hosts(saved, self._ctx.hosts, {h.id for h in await self._ctx.hosts.list()})
            await self._send(saved, now)
            return saved

    async def _snapshot(self, ident: str, start: datetime, now: datetime) -> dict:
        settings = await self._ctx.settings.get()
        hosts = await self._ctx.hosts.list(tag=(settings.get("av_host_tag") or "").strip() or None)
        hosts = sorted((h for h in hosts if h.os_family == "linux" and h.is_managed and h.has_credential),
                       key=lambda h: (h.display_name.casefold(), h.id))
        ids = [h.id for h in hosts]
        async with self._ctx.db.session() as db:
            baselines = {(r.host_id, r.kind): r for r in (await db.scalars(
                select(BaselineRecord).where(BaselineRecord.host_id.in_(ids), BaselineRecord.kind.in_(("updates", "guard", "external", "checks")))
            )).all()}
            scans = (await db.scalars(select(ScanRecord).where(ScanRecord.host_id.in_(ids), ScanRecord.status != "running")
                                     .order_by(ScanRecord.started_at.desc()))).all()
            audits = (await db.scalars(select(AuditRecord).where(AuditRecord.host_id.in_(ids), AuditRecord.status == "ok",
                                                                AuditRecord.hardening_index.is_not(None))
                                      .order_by(AuditRecord.created_at.desc()))).all()
            findings = (await db.scalars(select(FindingRecord).where(FindingRecord.host_id.in_(ids))
                                        .order_by(FindingRecord.detected_at, FindingRecord.id))).all()
            events = (await db.scalars(select(SecurityEventRecord).where(
                SecurityEventRecord.host_id.in_(ids), SecurityEventRecord.created_at >= start, SecurityEventRecord.created_at < now,
            ).order_by(SecurityEventRecord.created_at, SecurityEventRecord.id))).all()
        rows = []
        for host in hosts:
            certs = _certificates(baselines.get((host.id, "external")), now)
            checks = baselines.get((host.id, "checks"))
            check_data = checks.data if checks else {}
            cve = check_data.get("cve") if isinstance(check_data.get("cve"), dict) else None
            external = check_data.get("external") if isinstance(check_data.get("external"), dict) else None
            cve_complete = cve is not None and cve.get("status") == "ok"
            ports_complete = external is not None and _ports_complete(external)
            keep_empty_ports = ports_complete or (external is not None and external.get("status") in ("ok", "warning"))
            scan = next((r for r in scans if r.host_id == host.id), None)
            audit = next((r for r in audits if r.host_id == host.id), None)
            found = [r for r in findings if r.host_id == host.id]
            rows.append({
                "host_id": host.id, "host_name": host.display_name or host.name,
                "updates": _updates(baselines.get((host.id, "updates"))),
                "fail2ban": _fail2ban(baselines.get((host.id, "guard"))),
                "ssh": _ssh(baselines.get((host.id, "guard"))),
                "events": [{"id": e.id, "kind": e.kind, "severity": e.severity, "title": e.title,
                            "acknowledged": e.acknowledged, "created_at": _ts(e.created_at)} for e in events if e.host_id == host.id],
                "scan": {"status": scan.status, "infected": scan.infected, "files_scanned": scan.files_scanned,
                         "started_at": _ts(scan.started_at), "finished_at": _ts(scan.finished_at)} if scan else None,
                "lynis": {"hardening_index": audit.hardening_index, "created_at": _ts(audit.created_at)} if audit else None,
                "checks_recorded": True,
                "cve": ({"status": cve.get("status", "unknown"), "checked_at": cve.get("checked_at") or _ts(checks.updated_at),
                         "high": cve.get("counts", {}).get("high", 0) if cve_complete else None,
                         "critical": cve.get("counts", {}).get("critical", 0) if cve_complete else None,
                         "findings": (len(cve.get("findings", [])) + sum(row["count"] for row in cve.get("truncated", []))
                                      if cve_complete else None),
                         "error": cve.get("error"), "unrated": cve.get("unrated")} if cve else None),
                "external": ({"status": external.get("status", "unknown"),
                              "checked_at": external.get("checked_at") or _ts(checks.updated_at),
                               "open_ports": external.get("open_ports") or ([] if keep_empty_ports else None),
                               "new_ports": external.get("new_ports") or ([] if keep_empty_ports else None),
                               "ports_complete": ports_complete,
                               **({"checked_ports": "all"} if ports_complete else {}),
                              "warnings": list(external.get("warnings", [])) + [
                                  f"{cert['hostname']}:{cert['port']}: {warning}"
                                   for cert in external.get("certificates", [])
                                   for warning in (*cert.get("warnings", []), cert.get("error")) if warning
                              ], "error": external.get("error")} if external else None),
                "findings": {
                    "new": [_finding(r) for r in found if start <= r.detected_at < now],
                    "resolved": [_finding(r) for r in found if r.status in ("quarantined", "deleted", "ignored")
                                 and r.status_changed_at is not None and start <= r.status_changed_at < now],
                },
                "certificates": None,
                "expiring_certificates": certs["items"] if certs else None,
                "certificates_checked_at": certs["checked_at"] if certs else None,
            })
        return {"id": ident, "created_at": now.timestamp(), "period_start": start.timestamp(), "period_end": now.timestamp(),
                "host_count": len(rows), "summary": _summary(rows), "hosts": rows, "certificates_note": CERTIFICATES_NOTE}

    async def _send(self, report: dict, now: datetime) -> None:
        async with self._ctx.db.session() as db:
            record = await db.get(WeeklyReportRecord, report["id"])
            if record.notified_at is not None:
                return
        summary = report["summary"]
        body = (f"{report['host_count']} Server: {summary['updates']} offene Updates, davon {summary['security_updates']} "
                f"Sicherheitsupdates. {summary['new_findings']} neue und {summary['resolved_findings']} erledigte Funde.")
        if summary["unknown_update_hosts"]:
            body += f" Update-Stand bei {summary['unknown_update_hosts']} Servern unbekannt."
        if summary["unknown_security_update_hosts"]:
            body += f" Sicherheitsupdate-Stand bei {summary['unknown_security_update_hosts']} Servern unbekannt."
        await self._ctx.notify.send(Notification(
            title="Shield: Wochenbericht", body=body, severity=Severity.INFO,
            correlation_id=f"shield-weekly:{report['id']}",
            payload={"notification_type": "shield.weekly_report", **host_scope(h["host_id"] for h in report["hosts"]),
                     "path": f"{SOC_PATH}?tab=reports&report={report['id']}"},
        ), raise_on_failure=True)
        async with self._ctx.db.session() as db:
            await db.execute(update(WeeklyReportRecord).where(WeeklyReportRecord.id == report["id"]).values(notified_at=now))

    async def list(self, *, now: datetime | None = None) -> dict:
        ids = {h.id for h in await self._ctx.hosts.list()}
        async with self._ctx.db.session() as db:
            rows = (await db.scalars(select(WeeklyReportRecord)
                                    .where(WeeklyReportRecord.created_at > (now or datetime.now(UTC)) - RETENTION)
                                    .order_by(WeeklyReportRecord.created_at.desc()).limit(12))).all()
        items = []
        for row in rows:
            report = await _for_hosts(row.data, self._ctx.hosts, ids)
            items.append({k: v for k, v in report.items() if k not in ("hosts", "certificates_note")})
        return {"items": items,
                "total": len(rows)}

    async def get(self, report_id: str, *, now: datetime | None = None) -> dict | None:
        async with self._ctx.db.session() as db:
            row = await db.get(WeeklyReportRecord, report_id)
        if row and row.created_at > (now or datetime.now(UTC)) - RETENTION:
            hosts = await self._ctx.hosts.list()
            return await _for_hosts(row.data, self._ctx.hosts, {h.id for h in hosts})
        return None


def build_router(service: WeeklyReports) -> APIRouter:
    router = APIRouter()

    @router.get("/reports", response_model=WeeklyReportList)
    async def list_reports() -> dict:
        return await service.list()

    @router.get(
        "/reports/{report_id}", response_model=WeeklyReportOut,
        responses={404: {"description": "Wochenbericht nicht gefunden.", "content": {"application/json": {}}}},
    )
    async def get_report(report_id: str) -> dict:
        report = await service.get(report_id)
        if report is None:
            raise HTTPException(status_code=404, detail="Wochenbericht nicht gefunden oder älter als zwölf Wochen.")
        return report

    return router


async def register_job(ctx: ExtensionContext, service: WeeklyReports) -> None:
    settings = await ctx.settings.get()
    await _register_job(ctx, _JobSpec("weekly-report", "Shield: Wochenbericht", settings.get("weekly_report_cron") or DEFAULT_CRON,
                                    settings.get("weekly_report_enabled", True), service.run, fallback=DEFAULT_CRON,
                                    manual_permission="soc.manage"))
