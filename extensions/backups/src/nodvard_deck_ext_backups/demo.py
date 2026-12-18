"""Gemeinsame Backup-Lesedaten für den Beispiel-Webserver."""

from __future__ import annotations

from typing import Any

from .failure_text import explain

UNPROTECTED_GUEST = ("Demo", "demo-105")


async def jobs(ctx: Any) -> list[dict[str, Any]]:
    guest = next((
        host for host in await ctx.hosts.list()
        if host.name == "demo-webserver" and (host.metadata or {}).get("demo_fixture") == "guest"
    ), None)
    if guest is None:
        return []
    now = int((guest.metadata or {}).get("demo_time") or 0)
    common = {
        "job_id": "demo-taeglich", "vmid": "101", "name": guest.display_name or guest.name,
        "host_id": guest.id, "connection": "Demo", "node": "demo-heimserver",
        "storage": "demo-speicher", "schedule": "02:00", "enabled": True,
        "next_run_at": now + 12 * 3600, "retention": "7 Sicherungen", "read_only": True,
    }
    return [
        {**common, "job_ref": "Demo--demo-taeglich--101", "last_status": "ok",
         "last_run_at": now - 24 * 3600, "last_ok_at": now - 24 * 3600 + 300},
        {**common, "job_id": "demo-woechentlich", "job_ref": "Demo--demo-woechentlich--101",
         "schedule": "So 03:00", "last_status": "failed", "last_run_at": now - 2 * 3600,
         "last_ok_at": now - 8 * 24 * 3600},
        {**common, "job_id": "demo-laeuft", "job_ref": "Demo--demo-laeuft--101", "last_status": "running",
         "last_run_at": now - 120, "last_ok_at": now - 86400},
        {**common, "job_id": "demo-neu", "job_ref": "Demo--demo-neu--101", "last_status": "unknown",
         "last_run_at": None, "last_ok_at": None, "enabled": False},
        {**common, "job_id": "demo-warnung", "job_ref": "Demo--demo-warnung--101", "last_status": "ok",
         "last_warnings": 1, "last_run_at": now - 3600, "last_ok_at": now - 3300},
        {**common, "job_id": "demo-sammellauf", "job_ref": "Demo--demo-sammellauf--101",
         "last_status": "job_error", "last_run_at": now - 1800, "last_ok_at": now - 86400},
    ]


async def find_job(ctx: Any, job_ref: str) -> dict[str, Any] | None:
    if not job_ref.startswith("Demo--demo-"):
        return None
    return next((job for job in await jobs(ctx) if job["job_ref"] == job_ref), None)


def history(job: dict[str, Any]) -> list[dict[str, Any]]:
    if job["last_run_at"] is None:
        return []
    latest = int(job["last_run_at"])
    previous = int(job["last_ok_at"]) if job["last_status"] == "failed" else latest - 24 * 3600 + 300
    return [
        {"upid": f"UPID:demo-heimserver:{job['job_id']}:{started}", "node": job["node"],
         "status": status, "started_at": started, "finished_at": finished,
         **({"warnings": warnings} if warnings is not None else {})}
        for started, finished, status, warnings in (
            (latest, None if job["last_status"] == "running" else latest + 300, job["last_status"], job.get("last_warnings")),
            (previous - 300, previous, "ok", None),
        )
    ]


def failure(job: dict[str, Any], upid: str | None) -> dict[str, Any] | None:
    tasks = history(job)
    if not tasks:
        return None
    task = tasks[0]
    if task["status"] != "failed" or upid is not None and upid != task["upid"]:
        return None
    detail = "No space left on device"
    return {**task, "status": detail, "log_readable": True, **explain(job["vmid"], detail, [detail])}


async def unprotected(ctx: Any) -> list[dict[str, Any]]:
    if not await jobs(ctx):
        return []
    return [
        {"connection": UNPROTECTED_GUEST[0], "vmid": UNPROTECTED_GUEST[1], "display_vmid": "105",
         "name": h.display_name or h.name, "host_id": h.id,
         "kind": "Container", "acknowledged": False, "note": None, "read_only": True}
        for h in await ctx.hosts.list() if h.name == "demo-lxc" and h.metadata.get("demo_fixture") == "guest"
    ]


async def inventory(ctx: Any) -> list[dict[str, Any]]:
    rows = await jobs(ctx)
    if not rows:
        return []
    return [{"connection": "Demo", "vmid": "101", "kind": "qemu", "count": 7, "read_only": True,
             "newest_at": rows[0]["last_ok_at"], "oldest_at": rows[0]["last_ok_at"] - 6 * 86400,
             "total_size": 7 * 2 * 1024**3,
             "storages": ["demo-speicher"]}]
