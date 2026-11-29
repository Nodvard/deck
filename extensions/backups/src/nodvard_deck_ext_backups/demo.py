"""Gemeinsame Backup-Lesedaten für den Beispiel-Webserver."""

from __future__ import annotations

from typing import Any

from .failure_text import explain


async def jobs(ctx: Any) -> list[dict[str, Any]]:
    guest = next((
        host for host in await ctx.hosts.list()
        if (host.metadata or {}).get("demo_fixture") == "guest"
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
    ]


async def find_job(ctx: Any, job_ref: str) -> dict[str, Any] | None:
    if job_ref not in ("Demo--demo-taeglich--101", "Demo--demo-woechentlich--101"):
        return None
    return next((job for job in await jobs(ctx) if job["job_ref"] == job_ref), None)


def history(job: dict[str, Any]) -> list[dict[str, Any]]:
    latest = int(job["last_run_at"])
    previous = int(job["last_ok_at"]) if job["last_status"] == "failed" else latest - 24 * 3600 + 300
    return [
        {"upid": f"UPID:demo-heimserver:{job['job_id']}:{started}", "node": job["node"],
         "status": status, "started_at": started, "finished_at": finished}
        for started, finished, status in (
            (latest, latest + 300, job["last_status"]),
            (previous - 300, previous, "ok"),
        )
    ]


def failure(job: dict[str, Any], upid: str | None) -> dict[str, Any] | None:
    task = history(job)[0]
    if task["status"] != "failed" or upid is not None and upid != task["upid"]:
        return None
    detail = "No space left on device"
    return {**task, "status": detail, "log_readable": True, **explain(job["vmid"], detail, [detail])}
