"""Shield-Vorschläge, die als root laufen, brauchen neben soc.manage auch hosts.execute."""

from __future__ import annotations

import asyncio
import sys
import tomllib
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_deck import config
from nodvard_deck.api.deps import get_session
from nodvard_deck.core import gate, security, ssh
from nodvard_deck.core.ws_hub import get_ws_hub
from nodvard_deck.db import utcnow
from nodvard_deck.db.session import session_scope
from nodvard_deck.ext.context import build_context
from nodvard_deck.ext.runtime import (
    LoadedExtension,
    get_extension_runtime,
    reset_extension_runtime,
)
from nodvard_deck.models import Action, ExtensionRecord, Host, Notification, RefreshToken, Role, RolePermission, User
from nodvard_deck.services import settings as settings_service
from nodvard_sdk import ExtensionManifest
from nodvard_sdk.capabilities import ActionExecutor
from sqlalchemy import select

EXT = Path(__file__).resolve().parents[2] / "extensions" / "shield"

ROUTES = [
    ("ban", "hosts/{host}/ban", {"ip": "203.0.113.7", "jail": "sshd", "unban": True}),
    ("reboot", "hosts/{host}/upgrade", {"mode": "reboot"}),
    ("upgrade", "hosts/{host}/upgrade", {"mode": "all"}),
    ("propose_all", "updates/propose-all", {"mode": "all"}),
    ("restore", "findings/f1/restore", None),
    ("delete", "findings/f1/delete", None),
    ("realtime", "realtime/{host}", {"enable": False}),
    ("install", "hosts/{host}/install", {"package": "signatures"}),
    ("guest_upgrade", "guests/{host}/upgrade", {"mode": "all"}),
    ("guest_rollback", "guests/runs/r1/rollback", None),
    ("guest_discard", "guests/runs/r1/discard", None),
]


@pytest.fixture
async def shield(monkeypatch, test_settings, db_session, tmp_path):
    monkeypatch.syspath_prepend(str(EXT / "src"))
    monkeypatch.setattr(config, "_settings", test_settings)
    from nodvard_deck_ext_shield import defender_api, guest_runs
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.patching import UpdateCenter

    reset_extension_runtime()
    host = Host(name="pi", address="192.0.2.2")
    db_session.add(host)
    await settings_service.set_global(db_session, "autonomy.mode", "full")
    await settings_service.set_global(db_session, "autonomy.max_risk", "medium")
    await db_session.commit()

    runtime = get_extension_runtime()
    manifest = ExtensionManifest(
        id="shield", name="Shield", version="0.1.0", api_version="0.1", entrypoint="m:E",
        permissions=["hosts.read", "hosts.execute", "audit.write", "notify.send"],
        legacy_ids=tomllib.loads((EXT / "extension.toml").read_text())["extension"]["legacy_ids"],
    )
    loaded = LoadedExtension(manifest=manifest, instance=None, ctx=None, granted_permissions=manifest.permissions)
    ctx = build_context(runtime, loaded, manifest, manifest.permissions, tmp_path / "shield", test_settings)
    loaded.ctx = ctx
    calls: list[str] = []

    async def run(connection, command, **kwargs):
        calls.append(command)
        if " stat " in f" {command} ":
            return 0, "755 0 directory\n" * len(command.split(" -- ")[1].split()), ""
        if "/proc/self/mountinfo" in command:
            return 0, "28 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw\n", ""
        return 0, "", ""

    monkeypatch.setattr(ctx.exec, "_connection", AsyncMock(return_value=object()))
    monkeypatch.setattr(ssh, "run", run)
    defender = Defender(ctx)

    async def on_settings_changed(_ctx, _values):
        await defender.sync_excluded_findings()

    loaded.instance = SimpleNamespace(on_settings_changed=on_settings_changed)
    updates = UpdateCenter(ctx, defender)
    commands = defender_api.ActionCommands(defender)
    for spec in (*defender_api.ACTION_SPECS, *guest_runs.ACTION_SPECS):
        ctx.actions.register(spec)
    runtime.capabilities.provide("shield", ActionExecutor, defender_api.DefenderExecutor(ctx, defender, updates))
    read, manage = defender_api.build_routers(ctx, defender, updates, Guard(ctx, defender))
    _, guests = guest_runs.build_routers(ctx, guest_runs.GuestRuns(ctx, updates, commands), updates, commands)
    ctx.api.include_router(manage, permission="soc.manage")
    ctx.api.include_router(read, permission="soc.read")
    ctx.api.include_router(guests, permission="soc.manage")
    app = FastAPI()
    app.include_router(loaded.router, prefix=manifest.api_prefix)
    app.state.defender = defender

    async def session():
        async with session_scope() as current:
            yield current

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[config.get_settings] = lambda: test_settings
    try:
        yield app, host.id, calls
    finally:
        await gate.shutdown_running()
        reset_extension_runtime()
        for name in list(sys.modules):
            if name.startswith("nodvard_deck_ext_shield"):
                del sys.modules[name]


async def _token(db_session, test_settings, permissions: list[str]) -> str:
    user = User(
        username="schutz", password_hash="unused",
        roles=[Role(name="schutz", permissions=[RolePermission(permission=p) for p in permissions])],
    )
    db_session.add(user)
    await db_session.flush()
    login = RefreshToken(
        user_id=user.id, token_hash=security.hash_opaque_token(user.id), expires_at=utcnow() + timedelta(days=1),
    )
    db_session.add(login)
    await db_session.commit()
    return security.create_jwt(
        subject=user.id, token_type="access", secret=test_settings.get_or_create_jwt_secret(),
        ttl_seconds=60, extra_claims={"sid": login.id},
    )


async def _post(app: FastAPI, token: str, path: str, body: dict | None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/v1/ext/shield/defender/{path}", headers={"Authorization": f"Bearer {token}"}, json=body,
        )
    await gate.shutdown_running()
    return response


async def _actions() -> list[Action]:
    async with session_scope() as current:
        return list((await current.scalars(select(Action))).all())


@pytest.mark.parametrize("may_execute", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_audit_and_update_output_need_hosts_execute(
    shield, db_session, test_settings, monkeypatch, may_execute, legacy,
):
    from nodvard_deck_ext_shield.models import AuditRecord, UpdateRunRecord
    from nodvard_deck_ext_shield.updates import parse_upgrade_output

    app, host_id, _ = shield
    await _shield_tables()
    defender = app.state.defender
    host = await defender._ctx.hosts.get(host_id)
    monkeypatch.setattr(defender, "target_hosts", AsyncMock(return_value=[host]))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"reachable": False}))
    output = "Paketlauf beendet\nE: Paketquelle /interne/quelle nicht erreichbar"
    summary = "Alte Diagnose: /interne/quelle" if legacy else parse_upgrade_output(output, 100).summary
    async with defender._ctx.db.session() as session:
        session.add_all([
            AuditRecord(id="audit-output", host_id=host_id, host_name="pi", status="error", warnings=[], suggestions=[],
                        error="Lynis: /interner/pfad", created_at=utcnow()),
            UpdateRunRecord(id="update-output", host_id=host_id, host_name="pi", mode="all", trigger="manual", status="error",
                            summary=summary, output_tail=None if legacy else output, started_at=utcnow()),
        ])
    permissions = ["soc.read", "hosts.execute"] if may_execute else ["soc.read"]
    token = await _token(db_session, test_settings, permissions)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = [await client.get(f"/api/v1/ext/shield/defender/{path}", headers={"Authorization": f"Bearer {token}"})
                     for path in ("audits", "overview", "updates")]
    for response in responses:
        assert response.status_code == 200, response.text
    audits, overview, updates = [response.json() for response in responses]
    for audit in (audits[0], overview["hosts"][0]["last_audit"]):
        assert audit["status"] == "error"
        assert audit["error"] == ("Lynis: /interner/pfad" if may_execute else None)
        assert audit["output_hidden"] is not may_execute
    for run in (updates["runs"][0], updates["hosts"][0]["last_run"]):
        assert run["status"] == "error"
        assert run["summary"] == (summary if may_execute else "Update fehlgeschlagen.")
        assert run["output_tail"] == (output if may_execute and not legacy else None)
        assert run["output_hidden"] is not may_execute


async def test_audit_start_failure_keeps_diagnostics_out_of_live_notifications(
    shield, db_session, test_settings, monkeypatch,
):
    app, host_id, _ = shield
    await _shield_tables()
    defender = app.state.defender
    host = await defender._ctx.hosts.get(host_id)
    diagnostic = "Lynis: Diagnose aus /internem/pfad"
    monkeypatch.setattr(ssh, "run", AsyncMock(return_value=(1, "", diagnostic)))
    socket = SimpleNamespace(send_json=AsyncMock())
    hub = get_ws_hub()
    connection = hub.connect(socket, user_id="leser", permissions=["notifications.read"])
    hub.subscribe(connection, "notifications")
    try:
        await defender.run_audits([host])
    finally:
        hub.disconnect(connection)

    socket.send_json.assert_awaited_once()
    event = socket.send_json.call_args.args[0]["payload"]
    assert "1 Fehler" in event["title"]
    assert diagnostic not in event["body"]
    assert "fehlgeschlagen" in event["body"]
    async with session_scope() as session:
        [notice] = (await session.scalars(select(Notification))).all()
    assert (notice.id, notice.body) == (event["id"], event["body"])
    token = await _token(db_session, test_settings, ["soc.read", "hosts.execute"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/v1/ext/shield/defender/audits", headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text
    assert diagnostic in response.json()[0]["error"]


@pytest.mark.parametrize("legacy_source", [False, True])
@pytest.mark.parametrize("typed", [False, True])
async def test_stored_audit_failure_hides_the_diagnosis(client, db_session, test_settings, legacy_source, typed):
    manifest = tomllib.loads((EXT / "extension.toml").read_text(encoding="utf-8"))["extension"]
    source = manifest["legacy_ids"][0] if legacy_source else manifest["id"]
    token = await _token(db_session, test_settings, ["notifications.read"])
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"path": "/ext/shield?tab=hardening", "tags": ["shield"]}
    if typed:
        payload["notification_type"] = "shield.audit"
    failed = Notification(
        title="Härtungs-Audit: 1 Warnung(en), 1 Fehler",
        body="- pi: Fehler (Diagnose aus /internem/pfad\nZweite Diagnosezeile)\n- pve: Index 68, 1 Warnung(en)",
        source_ext_id=source, payload=payload,
    )
    warnings = Notification(
        title="Härtungs-Audit: 1 Warnung(en), 0 Fehler", body="- pi: Index 68, 1 Warnung(en)",
        source_ext_id=source, payload=payload,
    )
    db_session.add_all([failed, warnings])
    await db_session.commit()

    listed = await client.get("/api/v1/notifications", headers=headers)
    read = await client.get(f"/api/v1/notifications/{failed.id}", headers=headers)
    assert listed.status_code == read.status_code == 200
    by_id = {n["id"]: n for n in listed.json()}
    assert read.json() == by_id[failed.id]
    assert "/internem/pfad" not in read.json()["body"]
    assert "Zweite Diagnosezeile" not in read.json()["body"]
    assert "fehlgeschlagen" in read.json()["body"]
    assert by_id[warnings.id]["body"] == warnings.body


@pytest.mark.parametrize(("name", "path", "body"), ROUTES, ids=[r[0] for r in ROUTES])
async def test_proposal_needs_hosts_execute(shield, db_session, test_settings, name, path, body):
    app, host_id, calls = shield
    token = await _token(db_session, test_settings, ["soc.manage"])
    response = await _post(app, token, path.format(host=host_id), body)
    assert response.status_code == 403, response.text
    assert "hosts.execute" in response.json()["detail"]
    assert await _actions() == []
    assert calls == []


@pytest.mark.parametrize(("name", "path", "body"), ROUTES, ids=[r[0] for r in ROUTES])
async def test_proposal_still_needs_soc_manage(shield, db_session, test_settings, name, path, body):
    app, host_id, calls = shield
    token = await _token(db_session, test_settings, ["hosts.execute"])
    response = await _post(app, token, path.format(host=host_id), body)
    assert response.status_code == 403, response.text
    assert await _actions() == []
    assert calls == []


async def test_install_runs_with_both_permissions(shield, db_session, test_settings):
    app, host_id, calls = shield
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute"])
    response = await _post(app, token, f"hosts/{host_id}/install", {"package": "signatures"})
    assert response.status_code == 200, response.text
    [action] = await _actions()
    assert action.status == "succeeded"
    assert action.gate_decision["rule"] == "autonomy:full"
    assert calls


# Nur Prüfen, Lesen und Markieren in Deck; nichts davon ändert eine Datei oder ein Paket auf dem Server.
SOC_MANAGE_ONLY = {
    "/scans", "/updates/check", "/guard/check", "/events/acknowledge-all", "/events/{event_id}/acknowledge",
    "/briefing", "/audits", "/findings/{finding_id}/ignore", "/findings/{finding_id}/reopen",
    "/findings/reopen-folder",
}


def _write_routes(app: FastAPI) -> list[str]:
    prefix = "/api/v1/ext/shield/defender"
    return sorted(
        path.removeprefix(prefix) for path, methods in app.openapi()["paths"].items()
        if path.startswith(prefix) and set(methods) - {"get", "head"}
    )


async def test_every_changing_route_needs_hosts_execute(shield, db_session, test_settings):
    app, host_id, calls = shield
    await _shield_tables()
    token = await _token(db_session, test_settings, ["soc.manage"])
    routes = _write_routes(app)
    assert SOC_MANAGE_ONLY <= set(routes)
    for path in routes:
        if path in SOC_MANAGE_ONLY:
            continue
        concrete = path.replace("{action}", "restore")
        for name in ("host_id", "finding_id", "run_id", "event_id"):
            concrete = concrete.replace("{" + name + "}", host_id if name == "host_id" else "x1")
        response = await _post(app, token, concrete.lstrip("/"), {})
        assert response.status_code == 403, (path, response.text)
        assert "hosts.execute" in response.json()["detail"], path
    assert calls == []


async def _shield_tables() -> None:
    from nodvard_deck_ext_shield.models import Base

    async with session_scope() as current:
        await (await current.connection()).run_sync(Base.metadata.create_all)
        await current.commit()


async def _detected_finding(host_id: str) -> None:
    from nodvard_deck_ext_shield.models import FindingRecord

    await _shield_tables()
    async with session_scope() as current:
        current.add(FindingRecord(
            id="f9", host_id=host_id, host_name="pi", path="/srv/daten/upload/evil.sh", signature="EICAR",
            status="detected", detected_at=utcnow(),
        ))
        await current.commit()


async def _register_shield(settings: dict) -> None:
    async with session_scope() as current:
        current.add(ExtensionRecord(
            id=get_extension_runtime().store_id("shield"), version="0.1.0", api_version="0.1", state="enabled",
            settings=settings,
        ))
        await current.commit()


async def _saved_exclude_paths() -> list[str]:
    async with session_scope() as current:
        record = await current.get(ExtensionRecord, get_extension_runtime().store_id("shield"))
        return list(record.settings.get("exclude_paths") or [])


async def _finding_status() -> str:
    from nodvard_deck_ext_shield.models import FindingRecord

    async with session_scope() as current:
        return (await current.get(FindingRecord, "f9")).status


async def test_quarantine_needs_hosts_execute(shield, db_session, test_settings):
    app, host_id, calls = shield
    await _detected_finding(host_id)
    token = await _token(db_session, test_settings, ["soc.manage"])
    response = await _post(app, token, "findings/f9/quarantine", None)
    assert response.status_code == 403, response.text
    assert "hosts.execute" in response.json()["detail"]
    assert calls == []
    assert await _finding_status() == "detected"


async def test_quarantine_runs_with_both_permissions(shield, db_session, test_settings):
    app, host_id, calls = shield
    await _detected_finding(host_id)
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute"])
    response = await _post(app, token, "findings/f9/quarantine", None)
    assert response.status_code == 200, response.text
    assert any("evil.sh" in command for command in calls)


@pytest.fixture
def infected_scan(shield, monkeypatch):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import Defender

    _, host_id, _ = shield
    done: list[str] = []
    run_many = Defender._run_many

    async def targets(self):
        return [await self._ctx.hosts.get(host_id)]

    async def scan_on_host(self, host, scan_id, kind, paths, settings):
        result = av.ScanResult(status="infected", infected=1, files_scanned=3, findings=[("/srv/www/shell.php", "Php.Webshell")])
        return result, "", 0

    async def tracked(self, *args, **kwargs):
        try:
            await run_many(self, *args, **kwargs)
        finally:
            done.append("x")

    monkeypatch.setattr(Defender, "target_hosts", targets)
    monkeypatch.setattr(Defender, "_scan_on_host", scan_on_host)
    monkeypatch.setattr(Defender, "_run_many", tracked)
    return done


async def _start_scan(app: FastAPI, token: str, host_id: str, done: list[str]):
    await _shield_tables()
    response = await _post(app, token, "scans", {"kind": "custom", "paths": ["/srv/www"], "host_ids": [host_id]})
    for _ in range(500):
        if done:
            break
        await asyncio.sleep(0.01)
    assert done, "Scan nicht fertig"
    return response


async def _scan_findings() -> list:
    from nodvard_deck_ext_shield.models import FindingRecord

    async with session_scope() as current:
        return list((await current.scalars(select(FindingRecord))).all())


async def test_scan_without_hosts_execute_leaves_findings_open(shield, infected_scan, db_session, test_settings):
    from nodvard_deck_ext_shield.defender import NO_EXECUTE_NOTE

    app, host_id, calls = shield
    await _register_shield({"auto_quarantine": True})
    token = await _token(db_session, test_settings, ["soc.manage"])
    response = await _start_scan(app, token, host_id, infected_scan)
    assert response.status_code == 200, response.text
    assert response.json()["auto_quarantine"] is False
    assert "nicht automatisch in die Quarantäne" in response.json()["hint"]
    [finding] = await _scan_findings()
    assert finding.status == "detected"
    assert finding.note == NO_EXECUTE_NOTE
    assert not any("shell.php" in command for command in calls)


@pytest.mark.parametrize("saved", [{"auto_quarantine": False}, {}])
@pytest.mark.parametrize("execution_permissions", [[], ["hosts.execute"]])
async def test_scan_reports_quarantine_is_off(shield, infected_scan, db_session, test_settings, saved, execution_permissions):
    app, host_id, calls = shield
    await _register_shield(saved)
    token = await _token(db_session, test_settings, ["soc.manage", *execution_permissions])
    response = await _start_scan(app, token, host_id, infected_scan)
    assert response.status_code == 200, response.text
    assert response.json()["auto_quarantine"] is False
    assert "hint" not in response.json()
    [finding] = await _scan_findings()
    assert (finding.status, finding.note) == ("detected", None)
    assert not any("shell.php" in command for command in calls)


async def test_scan_with_hosts_execute_quarantines(shield, infected_scan, db_session, test_settings):
    app, host_id, calls = shield
    await _register_shield({"auto_quarantine": True})
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute"])
    response = await _start_scan(app, token, host_id, infected_scan)
    assert response.status_code == 200, response.text
    assert "auto_quarantine" not in response.json()
    [finding] = await _scan_findings()
    assert finding.note is None
    assert any("shell.php" in command for command in calls)


async def test_scheduled_scan_still_quarantines(shield, infected_scan):
    app, _, calls = shield
    await _register_shield({"auto_quarantine": True})
    await _shield_tables()
    defender = app.state.defender
    await defender.start_scans(await defender.target_hosts(), "quick", paths=None, trigger="schedule", wait=True)
    [finding] = await _scan_findings()
    assert finding.note is None
    assert any("shell.php" in command for command in calls)


@pytest.mark.parametrize("job_id", ["defender-quick", "defender-deep", "defender-watch"])
async def test_manual_scan_job_needs_hosts_execute(shield, infected_scan, db_session, test_settings, job_id):
    from nodvard_deck.core import known_actors
    from nodvard_deck_ext_shield import defender_api
    from nodvard_sdk.errors import PermissionDenied

    app, _, calls = shield
    await _register_shield({"auto_quarantine": True})
    await _shield_tables()
    await _token(db_session, test_settings, ["jobs.run"])
    user = await db_session.scalar(select(User).where(User.username == "schutz"))
    ctx = app.state.defender._ctx
    jobs = []
    ctx.scheduler.register_job = AsyncMock(side_effect=lambda job: jobs.append(job))
    updates = MagicMock()
    await defender_api.register_jobs(ctx, app.state.defender, updates)
    job = next(job for job in jobs if job.id == job_id)
    with known_actors.known_while([("user", user.id)]), pytest.raises(PermissionDenied):
        await job._handler()
    assert calls == []


@pytest.mark.parametrize("incomplete_scan", [False, True])
async def test_excluding_a_folder_closes_confirmed_findings(shield, db_session, test_settings, incomplete_scan):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.models import ScanRecord

    app, host_id, calls = shield
    defender = app.state.defender
    folder = "/srv/daten/upload"
    unchecked_path = f"{folder}/ungeprueft.sh"
    await _register_shield({})
    await _detected_finding(host_id)
    if incomplete_scan:
        async with session_scope() as current:
            host = await current.get(Host, host_id)
            current.add(ScanRecord(
                id="scan", host_id=host_id, host_name=host.name, kind="quick", paths=[folder],
                trigger="manual", status="running", started_at=utcnow(),
            ))
        output = f"{unchecked_path}: Test.Signature FOUND\n@@scan-clamd-incomplete-0123456789abcdef\n"
        parsed = av.parse_scan_output(output, "@@scan-rc-0123456789abcdef=", [folder])
        assert parsed.paths_unsure and parsed.findings == [(unchecked_path, "Test.Signature")]
        await defender._record_scan(host, "scan", "quick", parsed, output, 0, {})
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute", "extensions.manage"])
    response = await _post(app, token, "findings/exclude-folder", {"host_id": host_id, "folder": folder, "all_servers": True})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "folder": folder, "closed": 1, "unchecked": int(incomplete_scan)}
    assert await _finding_status() == "ignored"
    if incomplete_scan:
        statuses = {row.path: row.status for row in await _scan_findings()}
        assert statuses[unchecked_path] == "detected"
    assert await _saved_exclude_paths() == [folder]
    assert len(calls) == 3 and " stat " in f" {calls[0]} " and " find " in f" {calls[1]} " and "mountinfo" in calls[2] and all("LC_ALL=C" in c for c in calls)


async def test_excluding_a_folder_keeps_existing_exclusions(shield, db_session, test_settings):
    app, host_id, _ = shield
    await _register_shield({"exclude_paths": ["/srv/cache"]})
    await _detected_finding(host_id)
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute", "extensions.manage"])
    response = await _post(app, token, "findings/exclude-folder", {"host_id": host_id, "folder": "/srv/daten/upload", "all_servers": True})
    assert response.status_code == 200, response.text
    assert await _saved_exclude_paths() == ["/srv/cache", "/srv/daten/upload"]


async def test_excluding_an_unknown_folder_is_refused(shield, db_session, test_settings):
    app, host_id, _ = shield
    await _detected_finding(host_id)
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute", "extensions.manage"])
    response = await _post(app, token, "findings/exclude-folder", {"host_id": host_id, "folder": "/srv/anders", "all_servers": True})
    assert response.status_code == 409, response.text
    assert await _finding_status() == "detected"


async def test_excluding_a_folder_needs_the_settings_permission_too(shield, db_session, test_settings):
    app, host_id, _ = shield
    await _detected_finding(host_id)
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute"])
    response = await _post(app, token, "findings/exclude-folder", {"host_id": host_id, "folder": "/srv/daten/upload", "all_servers": True})
    assert response.status_code == 403, response.text
    assert "extensions.manage" in response.json()["detail"]
    assert await _finding_status() == "detected"


async def test_excluding_a_folder_needs_the_all_servers_confirmation(shield, db_session, test_settings):
    app, host_id, calls = shield
    await _register_shield({})
    await _detected_finding(host_id)
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute", "extensions.manage"])
    for body in ({"host_id": host_id, "folder": "/srv/daten/upload"},
                 {"host_id": host_id, "folder": "/srv/daten/upload", "all_servers": False}):
        response = await _post(app, token, "findings/exclude-folder", body)
        assert response.status_code == 409, response.text
        assert "alle Server" in response.json()["detail"]
    assert await _finding_status() == "detected"
    assert await _saved_exclude_paths() == []
    assert calls == []


async def test_excluding_a_system_folder_is_refused_through_the_api(shield, db_session, test_settings):
    from nodvard_deck_ext_shield.models import FindingRecord

    app, host_id, _ = shield
    await _register_shield({})
    await _shield_tables()
    async with session_scope() as current:
        current.add(FindingRecord(id="t1", host_id=host_id, host_name="pi", path="/tmp/a.sh", signature="X",
                                  status="detected", detected_at=utcnow()))
        await current.commit()
    token = await _token(db_session, test_settings, ["soc.manage", "hosts.execute", "extensions.manage"])
    response = await _post(app, token, "findings/exclude-folder", {"host_id": host_id, "folder": "/tmp", "all_servers": True})
    assert response.status_code == 409, response.text
    assert "Systemordner" in response.json()["detail"]
    assert await _saved_exclude_paths() == []
