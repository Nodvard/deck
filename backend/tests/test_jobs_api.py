"""GET/PATCH/DELETE /jobs, /jobs/{id}/run, /jobs/{id}/runs, /runs/{id},
/runs/{id}/output, /runs/{id}/cancel -- docs/04-API.md."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest
from nodvard_sdk import ExtensionManifest, current_job_trigger

from nodvard_deck.core.scheduler import get_scheduler_service
from nodvard_deck.ext.context import build_context
from nodvard_deck.ext.runtime import LoadedExtension, get_extension_runtime
from nodvard_deck.services import jobs as jobs_service


async def _bootstrap_owner(client, username="owner1", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


async def _create_user_with_role(db_session, *, username, password, role):
    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service

    roles = await auth_service.ensure_builtin_roles(db_session)
    user = User(username=username, password_hash=security.hash_password(password), is_active=True)
    user.roles.append(roles[role])
    db_session.add(user)
    await db_session.flush()
    return user


async def _create_user_with_permissions(db_session, *, username, password, permissions):
    from nodvard_deck.core import security
    from nodvard_deck.models import Role, RolePermission, User

    user = User(username=username, password_hash=security.hash_password(password), is_active=True)
    user.roles.append(Role(
        name=f"rolle-{username}",
        permissions=[RolePermission(permission=permission) for permission in permissions],
    ))
    db_session.add(user)
    await db_session.flush()
    return user


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register_job(db_session, *, ext_id="test-ext", key="job-1", handler=None, enabled=True):
    async def _default(**kwargs):
        return "ok"

    job = await jobs_service.upsert_job(
        db_session, ext_id=ext_id, ext_job_key=key, name="Testjob", kind="ext",
        schedule="*/5 * * * *", params={}, enabled=enabled,
    )
    get_extension_runtime().scheduler.register(ext_id, key, handler or _default)
    return job


@pytest.mark.parametrize("fails", [False, True])
async def test_manual_run_keeps_the_user_and_audits_the_start(client, db_session, fails):
    from nodvard_deck.db.session import session_scope
    from nodvard_deck.models import AuditEntry, JobRun, User
    from sqlalchemy import select

    token = await _bootstrap_owner(client)
    owner = (await db_session.scalars(select(User).where(User.username == "owner1"))).one()
    owner_id = owner.id
    observed_targets = []

    async def handler(**kwargs):
        async with session_scope() as session:
            targets = await session.scalars(select(AuditEntry.target_id).where(AuditEntry.action == "job.run.started"))
            observed_targets.extend(targets)
        if fails:
            raise RuntimeError("Testfehler")

    job = await _register_job(db_session, handler=handler)
    response = await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == ("failed" if fails else "succeeded")
    run = await db_session.get(JobRun, response.json()["id"], populate_existing=True)
    assert run.actor == {"type": "user", "id": owner_id, "label": "owner1"}
    assert observed_targets == [run.id]
    entries = (await db_session.scalars(select(AuditEntry).where(AuditEntry.action == "job.run.started"))).all()
    assert [(e.actor_type, e.actor_id, e.target_type, e.target_id, e.outcome, e.detail) for e in entries] == [
        ("user", owner_id, "job_run", run.id, "success", {"job_id": job.id, "ext_id": "test-ext"}),
    ]


@pytest.mark.asyncio
async def test_unauthenticated_request_is_rejected(client):
    assert (await client.get("/api/v1/jobs")).status_code == 401


@pytest.mark.asyncio
async def test_list_and_get_job(client, db_session):
    token = await _bootstrap_owner(client)
    job = await _register_job(db_session)

    listed = await client.get("/api/v1/jobs", headers=_auth_header(token))
    assert listed.status_code == 200
    assert any(j["id"] == job.id for j in listed.json())

    got = await client.get(f"/api/v1/jobs/{job.id}", headers=_auth_header(token))
    assert got.status_code == 200
    assert got.json()["ext_job_key"] == "job-1"

    missing = await client.get("/api/v1/jobs/does-not-exist", headers=_auth_header(token))
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_operator_has_jobs_read_and_run_but_not_write(client, db_session):
    await _create_user_with_role(db_session, username="op1", password="whatever123", role="operator")
    job = await _register_job(db_session)

    login = await client.post("/api/v1/auth/login", json={"username": "op1", "password": "whatever123"})
    token = login.json()["access_token"]

    assert (await client.get("/api/v1/jobs", headers=_auth_header(token))).status_code == 200
    assert (
        await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))
    ).status_code == 200
    assert (
        await client.patch(f"/api/v1/jobs/{job.id}", json={"enabled": False}, headers=_auth_header(token))
    ).status_code == 403


@pytest.mark.asyncio
async def test_a_switched_off_job_cannot_be_run_by_hand(client, db_session):
    owner = await _bootstrap_owner(client)
    await _create_user_with_role(db_session, username="op2", password="whatever123", role="operator")
    calls: list[dict] = []

    async def _updates(**kwargs):
        calls.append(kwargs)

    job = await _register_job(db_session, key="updates-auto", handler=_updates, enabled=False)
    login = await client.post("/api/v1/auth/login", json={"username": "op2", "password": "whatever123"})
    for token in (login.json()["access_token"], owner):
        r = await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))
        assert r.status_code == 409 and "ausgeschaltet" in r.json()["detail"], r.text
    assert calls == []
    assert (await client.get(f"/api/v1/jobs/{job.id}/runs", headers=_auth_header(owner))).json() == []


@pytest.mark.asyncio
async def test_run_job_now_executes_and_returns_run(client, db_session):
    token = await _bootstrap_owner(client)
    job = await _register_job(db_session)

    r = await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "succeeded"
    assert body["trigger"] == "manual"


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [(), ("soc.manage",)])
async def test_run_job_now_requires_the_jobs_manual_permissions(client, db_session, test_settings, extra):
    denied = [("jobstarter", ("jobs.run", *extra), "hosts.execute")]
    if extra:
        denied.append(("joboperator", ("jobs.run", "hosts.execute"), "soc.manage"))
    for username, permissions, _missing in denied:
        await _create_user_with_permissions(db_session, username=username, password="whatever123", permissions=permissions)
    runner = await _create_user_with_permissions(
        db_session, username="jobrunner", password="whatever123", permissions=("jobs.run", "hosts.execute", *extra),
    )
    runner_id = runner.id
    await db_session.commit()

    calls = []

    class _Job:
        id = "protected-job"
        name = "Testjob"
        schedule = "*/5 * * * *"
        params: dict = {}
        enabled = True
        manual_permission = "hosts.execute"
        manual_permissions = extra

        async def handler(self):
            from nodvard_sdk import current_job_actor

            actor = current_job_actor()
            calls.append((current_job_trigger(), actor.id if actor else None))

    manifest = ExtensionManifest(
        id="test-ext", name="Test", version="0.1.0", api_version="0.1", entrypoint="m:E",
        permissions=["schedule.register"],
    )
    runtime = get_extension_runtime()
    loaded = LoadedExtension(manifest=manifest, instance=None, ctx=None, granted_permissions=manifest.permissions)
    ctx = build_context(runtime, loaded, manifest, manifest.permissions, test_settings.ext_data_dir, test_settings)
    spec = _Job()
    await ctx.scheduler.register_job(spec)
    job = await jobs_service.get_job_by_key(db_session, ext_id=manifest.id, ext_job_key=spec.id)
    assert job is not None

    for username, _permissions, missing in denied:
        login = await client.post("/api/v1/auth/login", json={"username": username, "password": "whatever123"})
        response = await client.post(
            f"/api/v1/jobs/{job.id}/run", headers=_auth_header(login.json()["access_token"]),
        )
        assert response.status_code == 403, response.text
        assert missing in response.json()["detail"]
    assert calls == []

    login = await client.post("/api/v1/auth/login", json={"username": "jobrunner", "password": "whatever123"})
    response = await client.post(
        f"/api/v1/jobs/{job.id}/run", headers=_auth_header(login.json()["access_token"]),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "succeeded"
    assert calls == [("manual", runner_id)]

    await ctx.scheduler.trigger(spec.id)
    assert calls == [("manual", runner_id), ("manual", None)]


@pytest.mark.asyncio
async def test_run_job_without_loaded_extension_is_conflict(client, db_session):
    token = await _bootstrap_owner(client)
    job = await jobs_service.upsert_job(
        db_session, ext_id="ghost-ext", ext_job_key="job-1", name="Geisterjob", kind="ext",
        schedule="* * * * *", params={}, enabled=True,
    )
    # KEIN get_extension_runtime().scheduler.register() -- Extension "geladen", aber
    # kein Handler bekannt (z. B. nach einem Absturz).
    r = await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))
    assert r.status_code == 409


@pytest.mark.asyncio
async def test_run_core_job_via_api_is_rejected(client, db_session):
    token = await _bootstrap_owner(client)
    job = await jobs_service.upsert_job(
        db_session, ext_id=None, ext_job_key="core-job", name="Kernjob", kind="core",
        schedule="0 3 * * *", params={}, enabled=True,
    )
    r = await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))
    assert r.status_code == 409


@pytest.mark.asyncio
async def test_list_runs_get_run_and_output(client, db_session):
    token = await _bootstrap_owner(client)
    job = await _register_job(db_session)

    triggered = await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))
    run_id = triggered.json()["id"]

    runs = await client.get(f"/api/v1/jobs/{job.id}/runs", headers=_auth_header(token))
    assert runs.status_code == 200
    assert any(r["id"] == run_id for r in runs.json())

    got_run = await client.get(f"/api/v1/runs/{run_id}", headers=_auth_header(token))
    assert got_run.status_code == 200
    assert got_run.json()["status"] == "succeeded"

    output = await client.get(f"/api/v1/runs/{run_id}/output", headers=_auth_header(token))
    assert output.status_code == 200
    assert output.json().keys() == {"output"}
    assert "gestartet" in output.json()["output"]
    assert output.headers["X-Output-Hidden"] == "false"

    missing_run = await client.get("/api/v1/runs/does-not-exist", headers=_auth_header(token))
    assert missing_run.status_code == 404


@pytest.mark.asyncio
async def test_viewer_cannot_read_run_error_or_output(client, db_session):
    owner = await _bootstrap_owner(client)
    await _create_user_with_role(db_session, username="viewer1", password="whatever123", role="viewer")

    async def _failed(**kwargs):
        raise RuntimeError("Antwort vom Server")

    job = await _register_job(db_session, handler=_failed)
    triggered = await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(owner))
    run_id = triggered.json()["id"]
    viewer = await _login(client, "viewer1")
    headers = _auth_header(viewer)

    listed = (await client.get(f"/api/v1/jobs/{job.id}/runs", headers=headers)).json()[0]
    detail = (await client.get(f"/api/v1/runs/{run_id}", headers=headers)).json()
    output = await client.get(f"/api/v1/runs/{run_id}/output", headers=headers)

    assert listed["error"] is None and listed["output_hidden"] is True
    assert detail["error"] is None and detail["output_hidden"] is True
    assert output.status_code == 200 and output.json() == {"output": ""}
    assert output.headers["X-Output-Hidden"] == "true"


@pytest.mark.asyncio
async def test_manual_run_hides_error_when_execution_permission_is_revoked(client, file_db):
    from nodvard_sdk.errors import NodvardError

    from nodvard_deck.models import User
    from nodvard_deck.services.auth import ensure_builtin_roles

    owner = await _bootstrap_owner(client)
    actors = []
    async with file_db() as session:
        operator = await _create_user_with_role(session, username="op5", password="whatever123", role="operator")
        operator_id = operator.id

        async def fail_after_role_change(**kwargs):
            from nodvard_sdk import current_job_actor

            actors.append(current_job_actor())
            async with file_db() as update:
                roles = await ensure_builtin_roles(update)
                user = await update.get(User, operator_id)
                user.roles = [roles["viewer"]]
                await update.commit()
            raise NodvardError("Fehler beim Testlauf.")

        job = await _register_job(session, handler=fail_after_role_change)
        get_extension_runtime().scheduler.register(
            job.ext_id, job.ext_job_key, fail_after_role_change, manual_permission="hosts.execute",
        )
        await session.commit()

    headers = _auth_header(await _login(client, "op5"))
    response = await client.post(f"/api/v1/jobs/{job.id}/run", headers=headers)
    assert response.status_code == 200, response.text
    assert len(actors) == 1 and actors[0] is not None
    assert actors[0].id == operator_id and actors[0].label == "op5"
    run = response.json()
    assert run["status"] == "failed"
    assert run["error"] is None and run["output_hidden"] is True

    url = f"/api/v1/runs/{run['id']}"
    assert (await client.get(url, headers=headers)).json() == run
    detail = await client.get(url, headers=_auth_header(owner))
    assert detail.json()["error"] == "Fehler beim Testlauf."


@pytest.mark.asyncio
@pytest.mark.parametrize("change,with_sid", [
    ("password", True), ("password", False), ("logout", True), ("refresh", True), ("refresh", False),
])
async def test_manual_run_hides_error_only_if_login_ends(client, file_db, test_settings, change, with_sid):
    from nodvard_deck.core import security
    from nodvard_sdk.errors import NodvardError

    owner = await _bootstrap_owner(client)
    started = asyncio.Event()
    finish = asyncio.Event()
    reason = "Fehler beim Testlauf."

    async def fail_after_login_change(**kwargs):
        started.set()
        await finish.wait()
        raise NodvardError(reason)

    async with file_db() as session:
        operator = await _create_user_with_role(session, username="op5", password="whatever123", role="operator")
        job = await _register_job(session, handler=fail_after_login_change)
        await session.commit()

    other_token = await _login(client, "op5")
    login = await client.post(
        "/api/v1/auth/login", json={"username": "op5", "password": "whatever123", "client_type": "android"},
    )
    assert login.status_code == 200, login.text
    tokens = login.json()
    access_token = tokens["access_token"] if with_sid else security.create_jwt(
        subject=operator.id, token_type="access", secret=test_settings.get_or_create_jwt_secret(), ttl_seconds=600,
    )
    headers = _auth_header(access_token)
    task = asyncio.create_task(client.post(f"/api/v1/jobs/{job.id}/run", headers=headers))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        if change == "password":
            reset = await client.patch(
                f"/api/v1/users/{operator.id}", headers=_auth_header(owner),
                json={"password": "new-password-123", "current_password": "correct-horse-battery"},
            )
            assert reset.status_code == 200, reset.text
            new_login = await client.post("/api/v1/auth/login", json={"username": "op5", "password": "new-password-123"})
            assert new_login.status_code == 200, new_login.text
            other_token = new_login.json()["access_token"]
        else:
            response = await client.post(f"/api/v1/auth/{change}", json={"refresh_token": tokens["refresh_token"]})
            assert response.status_code == (204 if change == "logout" else 200), response.text
    finally:
        finish.set()
        result = await asyncio.wait_for(task, timeout=5)

    assert result.status_code == 200, result.text
    run = result.json()
    hidden = change != "refresh"
    assert run["status"] == "failed"
    assert run["output_hidden"] is hidden
    assert run["error"] == (None if hidden else reason)
    detail = await client.get(f"/api/v1/runs/{run['id']}", headers=_auth_header(other_token))
    assert detail.status_code == 200, detail.text
    assert detail.json()["error"] == reason


@pytest.mark.asyncio
async def test_only_admins_can_read_old_transfer_errors_without_stored_source_permissions(client, db_session):
    owner = await _bootstrap_owner(client)
    await _create_user_with_role(db_session, username="operator1", password="whatever123", role="operator")
    operator = await _login(client, "operator1")
    run = await jobs_service.create_run(
        db_session, job_id=None, ext_id=None, trigger="manual", actor={"type": "user"},
    )
    await jobs_service.finish_run(db_session, run, status="failed", error="Fehler der Testquelle")
    await db_session.commit()

    url = f"/api/v1/runs/{run.id}"
    for token, expected in ((owner, "Fehler der Testquelle"), (operator, None)):
        response = await client.get(url, headers=_auth_header(token))
        assert response.status_code == 200, response.text
        assert response.json()["error"] == expected
        assert response.json()["output_hidden"] is (expected is None)


@pytest.mark.asyncio
async def test_cancel_run_stops_a_long_running_job(client, db_session):
    token = await _bootstrap_owner(client)
    started = asyncio.Event()

    async def _slow(**kwargs):
        started.set()
        await asyncio.sleep(30)

    job = await _register_job(db_session, handler=_slow)

    run_task = asyncio.ensure_future(
        client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0.05)

    runs = await client.get(f"/api/v1/jobs/{job.id}/runs", headers=_auth_header(token))
    run_id = runs.json()[0]["id"]

    cancelled = await client.post(f"/api/v1/runs/{run_id}/cancel", headers=_auth_header(token))
    assert cancelled.status_code == 200
    assert cancelled.json()["cancelled"] is True

    await run_task  # den ausgeloesten (jetzt abgebrochenen) Trigger-Request sauber beenden

    again = await client.post(f"/api/v1/runs/{run_id}/cancel", headers=_auth_header(token))
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_patch_job_disable_then_enable_reschedules(client, db_session):
    token = await _bootstrap_owner(client)
    job = await _register_job(db_session)

    disabled = await client.patch(f"/api/v1/jobs/{job.id}", json={"enabled": False}, headers=_auth_header(token))
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert get_scheduler_service()._scheduler.get_job(job.id) is None

    enabled = await client.patch(f"/api/v1/jobs/{job.id}", json={"enabled": True}, headers=_auth_header(token))
    assert enabled.status_code == 200
    assert enabled.json()["enabled"] is True
    assert get_scheduler_service()._scheduler.get_job(job.id) is not None


@pytest.mark.asyncio
async def test_delete_job_removes_it_and_unschedules(client, db_session):
    token = await _bootstrap_owner(client)
    job = await _register_job(db_session)

    deleted = await client.delete(f"/api/v1/jobs/{job.id}", headers=_auth_header(token))
    assert deleted.status_code == 204
    assert get_scheduler_service()._scheduler.get_job(job.id) is None

    missing = await client.get(f"/api/v1/jobs/{job.id}", headers=_auth_header(token))
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_patch_job_enable_on_file_db_does_not_block_itself(client, tmp_path):
    """PATCH enabled=true hielt mit dem Flush die Schreibsperre der
    Anfrage, schedule() schreibt next_run_at aber ueber eine EIGENE Session -- die
    wartete busy_timeout (5 s) ab, dann HTTP 500, enabled wurde zurueckgerollt,
    APScheduler hatte den Job trotzdem schon eingeplant. Gegen eine echte Datei-DB
    mit der echten get_session(), weil die StaticPool-Fixture das nie zeigt."""
    import time

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from nodvard_deck.api.deps import get_session
    from nodvard_deck.config import Settings
    from nodvard_deck.db.session import (
        create_engine_for,
        reset_engine_cache,
        session_scope,
        set_engine_for_testing,
    )
    from nodvard_deck.main import app
    from nodvard_deck.models import Base, Job

    engine = create_engine_for(Settings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'jobs.db'}"))
    job_id = None
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        set_engine_for_testing(engine)
        app.dependency_overrides.pop(get_session, None)  # echte session_scope()-Semantik

        token = await _bootstrap_owner(client)
        async with session_scope() as session:
            job = await jobs_service.upsert_job(
                session, ext_id="test-ext", ext_job_key="job-1", name="Testjob", kind="ext",
                schedule="*/5 * * * *", params={}, enabled=False,
            )
            job_id = job.id
            orphan = await jobs_service.upsert_job(
                session, ext_id="test-ext", ext_job_key="ohne-handler", name="Ohne Handler", kind="ext",
                schedule="*/5 * * * *", params={}, enabled=False,
            )

        async def _handler(**kwargs):
            return "ok"

        get_extension_runtime().scheduler.register("test-ext", "job-1", _handler)

        started = time.monotonic()
        r = await client.patch(f"/api/v1/jobs/{job.id}", json={"enabled": True}, headers=_auth_header(token))
        elapsed = time.monotonic() - started
        assert r.status_code == 200, r.text
        assert elapsed < 3, f"PATCH hat {elapsed:.1f} s auf die eigene Schreibsperre gewartet"
        assert r.json()["enabled"] is True
        assert r.json()["next_run_at"] is not None

        # Ohne geladenen Handler: 409, und enabled bleibt in der DB aus.
        conflict = await client.patch(
            f"/api/v1/jobs/{orphan.id}", json={"enabled": True}, headers=_auth_header(token)
        )
        assert conflict.status_code == 409

        async with async_sessionmaker(engine, expire_on_commit=False)() as verify:
            stored = await verify.get(Job, job.id)
            assert stored.enabled is True
            assert stored.next_run_at is not None
            stored_orphan = await verify.get(Job, orphan.id)
            assert stored_orphan.enabled is False
    finally:
        if job_id is not None:
            get_scheduler_service().unschedule(job_id)
        await engine.dispose()
        reset_engine_cache()


@pytest.fixture
def run_files(tmp_path):
    runs = tmp_path / "runs"
    (runs / "unter").mkdir(parents=True)
    (runs / "a.log").write_text("eigene Ausgabe", encoding="utf-8")
    (runs / "unter" / "b.log").write_text("weiter unten", encoding="utf-8")
    (tmp_path / "geheim.txt").write_text("geheim", encoding="utf-8")
    (tmp_path / "runs-nebenan").mkdir()
    (tmp_path / "runs-nebenan" / "x.log").write_text("geheim", encoding="utf-8")
    return runs


@pytest.mark.parametrize("ref,expected", [
    ("a.log", "eigene Ausgabe"),
    ("unter/b.log", ""),
    ("unter", ""),
    ("..", ""),
    ("../geheim.txt", ""),
    ("../runs-nebenan/x.log", ""),
    (".", ""),
    ("a\x00.log", ""),
])
def test_run_output_is_read_only_from_files_directly_in_the_runs_folder(run_files, ref, expected):
    assert jobs_service.read_run_output(run_files, f"{run_files}/{ref}") == expected


def test_run_output_keeps_no_file_open_and_replaces_broken_text(run_files):
    (run_files / "kaputt.log").write_bytes(b"vor\xffnach")
    assert jobs_service.read_run_output(run_files, str(run_files / "kaputt.log")) == "vor\ufffdnach"
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("braucht /proc")
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(20):
        assert jobs_service.read_run_output(run_files, f"{run_files}/..") == ""
    assert len(os.listdir("/proc/self/fd")) == before


def test_run_output_ignores_absolute_paths_links_and_fifos(run_files, tmp_path):
    assert jobs_service.read_run_output(run_files, str(tmp_path / "geheim.txt")) == ""
    assert jobs_service.read_run_output(run_files, None) == ""
    assert jobs_service.read_run_output(run_files, "") == ""
    if sys.platform == "win32":
        pytest.skip("braucht Symlinks und FIFOs")
    (run_files / "link.log").symlink_to(tmp_path / "geheim.txt")
    os.mkfifo(run_files / "fifo.log")
    assert jobs_service.read_run_output(run_files, str(run_files / "link.log")) == ""
    assert jobs_service.read_run_output(run_files, str(run_files / "fifo.log")) == ""


@pytest.mark.asyncio
async def test_a_run_from_a_changed_backup_cannot_read_other_files(client, db_session, tmp_path):
    from sqlalchemy import insert

    from nodvard_deck.db import utcnow
    from nodvard_deck.models import JobRun

    token = await _bootstrap_owner(client)
    secret = tmp_path / "geheim.txt"
    secret.write_text("root:x:0:0", encoding="utf-8")
    await db_session.execute(insert(JobRun), [{
        "id": "aus-sicherung", "job_id": None, "trigger": "schedule", "status": "succeeded", "started_at": utcnow(),
        "output_ref": str(secret), "actor": {},
    }])
    await db_session.commit()
    r = await client.get("/api/v1/runs/aus-sicherung/output", headers=_auth_header(token))
    assert r.status_code == 200 and r.json() == {"output": ""}
    assert r.headers["X-Output-Hidden"] == "false"


async def _start_slow_run(db_session, *, ext_id, key):
    started = asyncio.Event()

    async def _slow(**kwargs):
        started.set()
        await asyncio.sleep(30)

    job = await jobs_service.upsert_job(
        db_session, ext_id=ext_id, ext_job_key=key, name="Langer Lauf", kind="core" if ext_id is None else "ext",
        schedule="0 3 * * *", params={}, enabled=True,
    )
    await db_session.commit()
    task = asyncio.ensure_future(get_scheduler_service().trigger_now(job, _slow))
    await asyncio.wait_for(started.wait(), timeout=2)
    return job, task


async def _cancel_entries(client, token):
    r = await client.get("/api/v1/audit", params={"action": "job.run.cancelled"}, headers=_auth_header(token))
    assert r.status_code == 200, r.text
    body = r.json()
    return body["items"] if isinstance(body, dict) else body


async def _login(client, username):
    r = await client.post("/api/v1/auth/login", json={"username": username, "password": "whatever123"})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _roll_back_on_errors_like_production(monkeypatch, db_session):
    from nodvard_deck.api.deps import get_session
    from nodvard_deck.main import app

    async def _session():
        try:
            yield db_session
            await db_session.commit()
        except Exception:
            await db_session.rollback()
            raise

    monkeypatch.setitem(app.dependency_overrides, get_session, _session)


@pytest.mark.asyncio
async def test_operator_cannot_cancel_the_automatic_backup(client, db_session, monkeypatch):
    from nodvard_deck.services.backups import JOB_KEY

    _roll_back_on_errors_like_production(monkeypatch, db_session)
    owner = await _bootstrap_owner(client)
    operator = await _create_user_with_role(db_session, username="op3", password="whatever123", role="operator")
    job, task = await _start_slow_run(db_session, ext_id=None, key=JOB_KEY)
    run_id = (await client.get(f"/api/v1/jobs/{job.id}/runs", headers=_auth_header(owner))).json()[0]["id"]

    r = await client.post(f"/api/v1/runs/{run_id}/cancel", headers=_auth_header(await _login(client, "op3")))
    assert r.status_code == 403, r.text
    assert "Owner" in r.json()["detail"]
    assert not task.done()

    denied = [e for e in await _cancel_entries(client, owner) if e["outcome"] == "denied"]
    assert [(e["actor_id"], e["target_id"]) for e in denied] == [(operator.id, run_id)]

    r = await client.post(f"/api/v1/runs/{run_id}/cancel", headers=_auth_header(owner))
    assert r.status_code == 200, r.text
    await task
    assert (await client.get(f"/api/v1/runs/{run_id}", headers=_auth_header(owner))).json()["status"] != "running"


@pytest.mark.asyncio
async def test_cancelling_a_run_is_audited(client, db_session):
    owner = await _bootstrap_owner(client)
    operator = await _create_user_with_role(db_session, username="op4", password="whatever123", role="operator")
    job, task = await _start_slow_run(db_session, ext_id="test-ext", key="slow-job")
    run_id = (await client.get(f"/api/v1/jobs/{job.id}/runs", headers=_auth_header(owner))).json()[0]["id"]

    r = await client.post(f"/api/v1/runs/{run_id}/cancel", headers=_auth_header(await _login(client, "op4")))
    assert r.status_code == 200, r.text
    await task

    done = [e for e in await _cancel_entries(client, owner) if e["outcome"] == "success"]
    assert [(e["actor_id"], e["target_id"]) for e in done] == [(operator.id, run_id)]


DUMMY_SECRET = "dummy-wert-aus-dem-lauf"


async def _run_with(client, db_session, handler, *, params=None, key="leak-job"):
    token = await _bootstrap_owner(client)
    job = await jobs_service.upsert_job(
        db_session, ext_id="test-ext", ext_job_key=key, name="Testjob", kind="ext",
        schedule="*/5 * * * *", params=params or {}, enabled=True,
    )
    get_extension_runtime().scheduler.register("test-ext", key, handler)
    run = (await client.post(f"/api/v1/jobs/{job.id}/run", headers=_auth_header(token))).json()
    got = (await client.get(f"/api/v1/runs/{run['id']}", headers=_auth_header(token))).json()
    output = (await client.get(f"/api/v1/runs/{run['id']}/output", headers=_auth_header(token))).json()["output"]
    return got, output


@pytest.mark.asyncio
async def test_unexpected_error_text_stays_out_of_the_run(client, db_session):
    async def handler(**kwargs):
        raise RuntimeError(f"Verbindung mit {DUMMY_SECRET} abgelehnt")

    got, output = await _run_with(client, db_session, handler)
    assert got["status"] == "failed"
    assert "RuntimeError" in got["error"] and "RuntimeError" in output
    for text in (got["error"], output):
        assert DUMMY_SECRET not in text
        assert "Traceback" not in text


@pytest.mark.asyncio
async def test_parameter_values_stay_out_of_the_run_log(client, db_session):
    async def handler(**kwargs):
        return None

    got, output = await _run_with(client, db_session, handler, params={"api_token": DUMMY_SECRET, "host": "srv"})
    assert got["status"] == "succeeded"
    assert DUMMY_SECRET not in output and "'srv'" not in output
    assert "api_token" in output and "host" in output


@pytest.mark.asyncio
async def test_handler_message_stays_readable(client, db_session):
    from nodvard_sdk.errors import NodvardError

    async def handler(**kwargs):
        raise NodvardError("Das Skript lief auf keinem Server.")

    got, output = await _run_with(client, db_session, handler)
    assert got["error"] == "Das Skript lief auf keinem Server."
    assert "Das Skript lief auf keinem Server." in output


@pytest.mark.asyncio
async def test_result_is_logged_only_by_type(client, db_session):
    async def handler(**kwargs):
        return {"token": DUMMY_SECRET}

    got, output = await _run_with(client, db_session, handler)
    assert got["status"] == "succeeded"
    assert DUMMY_SECRET not in output and "token" not in output
    assert "Ergebnis: dict" in output
