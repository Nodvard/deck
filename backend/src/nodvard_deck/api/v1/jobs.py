"""Zeitplan und Läufe: Jobs auflisten, ändern, auslösen und ihre Läufe einsehen oder abbrechen."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from nodvard_sdk import Actor
from pydantic import BaseModel

from ...core.action_output import OUTPUT_PERMISSION
from ...core.scheduler import CORE_SCHEDULER_EXT_ID, get_scheduler_service
from ...db.session import release_connection
from ...ext.runtime import get_extension_runtime
from ...models import Job, JobRun, User
from ...services import audit as audit_service
from ...services import jobs as jobs_service
from ...services import session_guard
from ...services.auth import user_has_permission
from ...services.backups import JOB_KEY as BACKUP_JOB_KEY
from ...services.reachability import JOB_KEY as REACHABILITY_JOB_KEY
from ...services.update_check import JOB_KEY as UPDATE_CHECK_JOB_KEY
from ..deps import CurrentUser, SessionDep, require_permission
from ..models import RequestModel
from ..responses import error_responses

# `jobs.read` liest, `jobs.run` löst aus und bricht ab, `jobs.write` ändert oder löscht den Zeitplan selbst und hat
# bewusst nur der Admin (über `"*"`). Es gibt kein `POST /jobs`: ein Job braucht immer eine Erweiterung (oder den Kern),
# die ihn mit einem Python-Handler registriert (`ctx.scheduler.register_job()`); ohne Code wäre er ein Platzhalter.
router = APIRouter(tags=["jobs"])

_OWNER_ONLY_CORE_JOBS = frozenset({BACKUP_JOB_KEY})
"""Kern-Jobs, deren Schalter nur der Owner unter Einstellungen -> System umlegt (`services.backups`).
Über `jobs.write` (Admin) ließen sich automatische Sicherungen sonst still pausieren oder löschen,
während die Oberfläche „an“ zeigt."""


_SETTINGS_CORE_JOBS: dict[str, str] = {
    REACHABILITY_JOB_KEY: "Diesen Job stellst du unter Einstellungen → Server & Zugänge ein.",
    UPDATE_CHECK_JOB_KEY: "Diesen Job stellst du unter Einstellungen → System → Updates ein; dort gibt es auch „Jetzt suchen“.",
}
"""Kern-Jobs, deren Schalter und Zeitplan aus einer Einstellung kommen (`hosts.reachability.*`,
`system.update_check.enabled`), mit dem Hinweis, wo man sie einstellt: ein Umlegen hier würde beim
nächsten Start oder bei der nächsten Änderung der Einstellung still zurückgesetzt."""


def _refuse_owner_only(job: Job) -> None:
    if job.ext_id is None and job.ext_job_key in _OWNER_ONLY_CORE_JOBS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Diesen Job steuert der Owner unter Einstellungen → System → Sicherung.",
        )
    if job.ext_id is None and job.ext_job_key in _SETTINGS_CORE_JOBS:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_SETTINGS_CORE_JOBS[job.ext_job_key])


class JobOut(BaseModel):
    id: str
    ext_id: str | None
    ext_job_key: str | None
    name: str
    kind: str
    schedule: str
    timezone: str
    target: dict[str, Any]
    params: dict[str, Any]
    enabled: bool
    next_run_at: datetime | None
    created_at: datetime

    @classmethod
    def from_model(cls, j: Job) -> "JobOut":
        return cls(
            id=j.id, ext_id=j.ext_id, ext_job_key=j.ext_job_key, name=j.name, kind=j.kind,
            schedule=j.schedule, timezone=j.timezone, target=j.target, params=j.params,
            enabled=j.enabled, next_run_at=j.next_run_at, created_at=j.created_at,
        )


class JobPatch(RequestModel):
    enabled: bool | None = None


class RunOut(BaseModel):
    id: str
    job_id: str | None
    ext_id: str | None
    trigger: str
    status: str
    host_id: str | None
    started_at: datetime
    finished_at: datetime | None
    exit_code: int | None
    error: str | None
    output_hidden: bool = False
    correlation_id: str | None

    @classmethod
    def from_model(cls, r: JobRun, *, show_output: bool = True) -> "RunOut":
        return cls(
            id=r.id, job_id=r.job_id, ext_id=r.ext_id, trigger=r.trigger, status=r.status,
            host_id=r.host_id, started_at=r.started_at, finished_at=r.finished_at,
            exit_code=r.exit_code, error=r.error if show_output else None,
            output_hidden=not show_output, correlation_id=r.correlation_id,
        )


def _may_read_run_output(user: User, run: JobRun) -> bool:
    if not user_has_permission(user, OUTPUT_PERMISSION):
        return False
    if run.output_permissions is not None:
        return all(user_has_permission(user, permission) for permission in run.output_permissions)
    # Ältere Dateiübertragungen sind manuelle Läufe ohne Job oder Erweiterung mit einem Nutzer als Auslöser.
    if run.job_id is None and run.ext_id is None and run.trigger == "manual" and run.actor.get("type") == "user":
        return user_has_permission(user, "*")
    return True


@router.get("/jobs", dependencies=[Depends(require_permission("jobs.read"))], responses=error_responses(401, 403, 507))
async def list_jobs(session: SessionDep, ext_id: str | None = None, enabled: bool | None = None) -> list[JobOut]:
    rows = await jobs_service.list_jobs(session, ext_id=ext_id, enabled=enabled)
    return [JobOut.from_model(j) for j in rows]


@router.get(
    "/jobs/{job_id}",
    dependencies=[Depends(require_permission("jobs.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def get_job(job_id: str, session: SessionDep) -> JobOut:
    job = await jobs_service.get_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Job.")
    return JobOut.from_model(job)


@router.patch(
    "/jobs/{job_id}",
    dependencies=[Depends(require_permission("jobs.write"))],
    responses=error_responses(401, 403, 404, 409, 507),
)
async def patch_job(job_id: str, payload: JobPatch, session: SessionDep) -> JobOut:
    """Schaltet einen Job an oder aus. Ein erneutes Laden der Erweiterung (Upsert in `register_job()`) setzt `enabled`
    wieder auf das, was sie selbst deklariert: eine manuelle Pause überlebt keinen Reload."""
    job = await jobs_service.get_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Job.")
    if payload.enabled is not None:
        _refuse_owner_only(job)
        if not payload.enabled:
            job.enabled = False
            await session.flush()
            get_scheduler_service().unschedule(job.id)
            job.next_run_at = None
        else:
            registry_ext_id = job.ext_id if job.ext_id is not None else CORE_SCHEDULER_EXT_ID
            handler = get_extension_runtime().scheduler.get(registry_ext_id, job.ext_job_key or "")
            if handler is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Kein Handler geladen -- der Besitzer (Extension oder Kern) muss dafür laufen.",
                )
            job.enabled = True
            # schedule() schreibt next_run_at über eine eigene session_scope(): vorher committen, sonst wartet sie auf
            # unsere Schreibsperre (busy_timeout 5 s), und am Ende steht HTTP 500 mit zurückgerolltem `enabled`,
            # obwohl APScheduler den Job schon eingeplant hat.
            await session.commit()
            await get_scheduler_service().schedule(job, handler)
            await session.refresh(job)  # next_run_at kommt aus der anderen Session
    return JobOut.from_model(job)


@router.delete(
    "/jobs/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_permission("jobs.write"))],
    responses=error_responses(401, 403, 404, 409, 507),
)
async def delete_job(job_id: str, session: SessionDep) -> None:
    job = await jobs_service.get_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Job.")
    _refuse_owner_only(job)
    get_scheduler_service().unschedule(job_id)
    await session.delete(job)
    await session.flush()


@router.post(
    "/jobs/{job_id}/run",
    dependencies=[Depends(require_permission("jobs.run"))],
    responses=error_responses(401, 403, 404, 409, 507),
)
async def run_job_now(job_id: str, request: Request, session: SessionDep, user: CurrentUser) -> RunOut:
    job = await jobs_service.get_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Job.")
    if job.ext_id is None:
        # Der Job "Nach Updates suchen" hat seinen eigenen Knopf mit Minuten-Drossel (`POST /system/updates/check`);
        # ein Weg daran vorbei bremste die Anfragen an ghcr.io nicht.
        detail = (
            _SETTINGS_CORE_JOBS[job.ext_job_key]
            if job.ext_job_key == UPDATE_CHECK_JOB_KEY
            else "Kern-Jobs können in dieser Runde nicht manuell ausgelöst werden."
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)
    if not job.enabled:
        # Sonst liefe von Hand, was jemand bewusst ausgeschaltet hat (etwa die automatischen Updates).
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Der Job ist ausgeschaltet. Von Hand starten lässt er sich erst, wenn er wieder eingeschaltet ist.",
        )
    registry = get_extension_runtime().scheduler
    job_key = job.ext_job_key or ""
    handler = registry.get(job.ext_id, job_key)
    if handler is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Extension '{job.ext_id}' ist nicht (mehr) geladen -- kein Handler verfügbar.",
        )
    for permission in registry.manual_permissions(job.ext_id, job_key):
        if not user_has_permission(user, permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Berechtigung '{permission}' fehlt.",
            )
    user_id = user.id
    login_id = request.state.login_id
    # Bei älteren Tokens kann eine Neuanmeldung den Passwortwechsel sonst verdecken.
    stamp = session_guard.credential_stamp(user) if login_id is None else None
    await release_connection(session)
    run_id = await get_scheduler_service().trigger_now(job, handler, actor=Actor.user(user.id, user.username))
    run = await jobs_service.get_run(session, run_id)
    assert run is not None
    current_user = await session.get(User, user_id, populate_existing=True)
    show_output = (
        current_user is not None
        and current_user.is_active
        and _may_read_run_output(current_user, run)
        and (stamp is None or session_guard.credential_stamp(current_user) == stamp)
        and await session_guard.login_is_live(session, user_id, login_id)
    )
    return RunOut.from_model(run, show_output=show_output)


@router.get(
    "/jobs/{job_id}/runs",
    dependencies=[Depends(require_permission("jobs.read"))],
    responses=error_responses(401, 403, 507),
)
async def list_job_runs(
    job_id: str, session: SessionDep, user: CurrentUser, limit: int = Query(100, ge=1, le=1000)
) -> list[RunOut]:
    rows = await jobs_service.list_runs(session, job_id=job_id, limit=limit)
    show_output = user_has_permission(user, OUTPUT_PERMISSION)
    return [RunOut.from_model(r, show_output=show_output) for r in rows]


# API-Vertrag: Laufdetails für Clients mit einer run_id.
@router.get(
    "/runs/{run_id}",
    dependencies=[Depends(require_permission("jobs.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def get_run(run_id: str, session: SessionDep, user: CurrentUser) -> RunOut:
    run = await jobs_service.get_run(session, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Lauf.")
    return RunOut.from_model(run, show_output=_may_read_run_output(user, run))


# API-Vertrag: Protokollabruf für Clients mit einer run_id.
@router.get(
    "/runs/{run_id}/output",
    dependencies=[Depends(require_permission("jobs.read"))],
    responses={
        200: {"headers": {"X-Output-Hidden": {"schema": {"type": "string", "enum": ["true", "false"]}}}},
        **error_responses(401, 403, 404, 507),
    },
)
async def get_run_output(run_id: str, session: SessionDep, user: CurrentUser, response: Response) -> dict[str, str]:
    run = await jobs_service.get_run(session, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Lauf.")
    show_output = _may_read_run_output(user, run)
    response.headers["X-Output-Hidden"] = "false" if show_output else "true"
    output = jobs_service.read_run_output(get_scheduler_service().runs_dir, run.output_ref) if show_output else ""
    return {"output": output}


# API-Vertrag: Laufabbruch für Clients mit einer run_id.
@router.post(
    "/runs/{run_id}/cancel",
    dependencies=[Depends(require_permission("jobs.run"))],
    responses=error_responses(401, 403, 404, 409, 507),
)
async def cancel_run(run_id: str, session: SessionDep, user: CurrentUser) -> dict[str, bool]:
    run = await jobs_service.get_run(session, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Lauf.")
    job = await jobs_service.get_job(session, run.job_id) if run.job_id else None
    if job is not None and job.ext_id is None and job.ext_job_key in _OWNER_ONLY_CORE_JOBS and not user.is_owner:
        # Starten darf die Sicherung nur der Owner, also auch nur er sie abbrechen.
        await _audit_cancel(session, user, run, outcome="denied", reason="owner_only")
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Die automatische Sicherung kann nur der Owner abbrechen.",
        )
    cancelled = get_scheduler_service().cancel_run(run_id)
    if not cancelled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Lauf ist nicht (mehr) aktiv.")
    await _audit_cancel(session, user, run, outcome="success")
    return {"cancelled": True}


async def _audit_cancel(session, user: User, run: JobRun, *, outcome: str, reason: str | None = None) -> None:
    await audit_service.log(
        session, actor_type="user", actor_id=user.id, action="job.run.cancelled", outcome=outcome,
        target_type="job_run", target_id=run.id, reason=reason, detail={"job_id": run.job_id, "ext_id": run.ext_id},
    )
