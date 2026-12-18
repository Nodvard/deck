"""Shield-Prüfungen und Scans im Hintergrund."""

import asyncio
import socket
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import ssh_gate_helpers as gate_helpers
from nodvard_deck.core import gate, ssh
from nodvard_deck.db.session import session_scope
from nodvard_deck.ext.runtime import get_extension_runtime
from nodvard_deck.models import Action
from nodvard_sdk.errors import ActionBlocked
from sqlalchemy import select
from ssh_gate_helpers import _login, _until

extension_imports = gate_helpers.extension_imports
shield_api = gate_helpers.shield_api
ssh_api = gate_helpers.ssh_api


@pytest.mark.parametrize("kind", ["quick", "deep", "custom"])
async def test_manual_scan_finishes_after_response(shield_api, db_session, monkeypatch, fake_probe, kind):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.models import ScanRecord

    mark = "@@scan-rc-0123456789abcdef="
    command = "clamscan --stdout /tmp"
    monkeypatch.setattr(av, "new_rc_mark", lambda: mark)
    monkeypatch.setattr(av, "via_helper", lambda *args, **kwargs: command)
    fake_probe[command] = (0, f"Scanned files: 7\nInfected files: 0\n{mark}0\n", "")
    headers = await _login(shield_api.client, db_session, "scanner", permissions=("soc.manage",))
    response_done = asyncio.Event()
    original = ssh.run

    async def delayed(*args, **kwargs):
        await response_done.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(ssh, "run", delayed)
    response = await shield_api.client.post(
        "/api/v1/ext/shield/defender/scans", headers=headers,
        json={"host_ids": [shield_api.host.id], "kind": kind, "paths": ["/tmp"]},
    )
    response_done.set()
    assert response.status_code == 200, response.text
    defender = get_extension_runtime().loaded["shield"].instance._defender
    await _until(lambda: not defender.is_running(shield_api.host.id, kind))
    async with session_scope() as session:
        scan = await session.get(ScanRecord, response.json()["scans"][0])
        assert (scan.status, scan.files_scanned, scan.error) == ("clean", 7, None)


@pytest.mark.parametrize("kind", ["quick", "deep"])
async def test_cancelled_scan_releases_waiting_hosts(shield_api, monkeypatch, kind):
    from nodvard_deck.core.scheduler import get_scheduler_service
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.models import ScanRecord

    loaded = get_extension_runtime().loaded["shield"]
    defender = loaded.instance._defender
    host = await loaded.ctx.hosts.get(shield_api.host.id)
    hosts = [host.model_copy(update={"id": f"scan-host-{i}"}) for i in range(4)]
    started = []
    slots_full = asyncio.Event()

    async def scan(host, *args):
        started.append(host.id)
        if len(started) == 3:
            slots_full.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(defender, "_scan_on_host", scan)
    monkeypatch.setattr(defender, "target_hosts", AsyncMock(return_value=hosts))
    handler = get_extension_runtime().scheduler.get("shield", f"defender-{kind}")
    scheduler = get_scheduler_service()
    task = asyncio.create_task(scheduler._await_handler("scan-job", "scan-run", handler, {}, "schedule", []))
    try:
        await asyncio.wait_for(slots_full.wait(), 10)
        assert len(defender._running) == 4
        assert scheduler.cancel_run("scan-run")
        status, _, _ = await asyncio.wait_for(task, 10)
    finally:
        if not task.done():
            scheduler.cancel_run("scan-run")
            await task
    assert status == "failed"
    assert not defender._running
    async with session_scope() as session:
        rows = (await session.execute(select(ScanRecord).where(ScanRecord.kind == kind))).scalars().all()
        assert len(rows) == 4
        assert all(row.status == "error" and row.finished_at and "Abgebrochen" in row.error for row in rows)

    monkeypatch.setattr(defender, "_scan_on_host", AsyncMock(return_value=(av.ScanResult(status="clean"), "", 0)))
    for next_kind in (kind, "watch"):
        ids = await defender.start_scans(hosts, next_kind, paths=["/tmp"], trigger="schedule", wait=True)
        assert len(ids) == 4
        async with session_scope() as session:
            rows = (await session.execute(select(ScanRecord).where(ScanRecord.id.in_(ids)))).scalars().all()
            assert all(row.status == "clean" and row.finished_at for row in rows)


@pytest.mark.parametrize("kind", ["updates", "guard"])
async def test_manual_shield_check_finishes_in_background(shield_api, db_session, fake_probe, kind):
    from nodvard_deck_ext_shield import intrusion as ix
    from nodvard_deck_ext_shield import updates as up
    from nodvard_deck_ext_shield.guard import guard_as_root
    from nodvard_deck_ext_shield.patching import load_baseline, own_container_probe

    extension = get_extension_runtime().loaded["shield"].instance
    host = await extension._ctx.hosts.get(shield_api.host.id)
    if kind == "updates":
        fake_probe[up.status_command(refresh=True)] = (
            0, "@@pm\napt\n@@list\ndocker-ce/stable 29.0 amd64 [upgradable from: 28.0]\nrc list 0\n@@end\n", "",
        )
        fake_probe[own_container_probe(socket.gethostname().strip())] = (0, "@@other\n", "")
    else:
        settings = await extension._ctx.settings.get()
        fake_probe[guard_as_root(settings.get("guard_watch_files") or ix.DEFAULT_WATCH_FILES)] = (
            0, "@@uid\n0\n@@auth\n@@fail2ban\nactive\n@@ports\n@@files\n@@end\n", "",
        )
    headers = await _login(shield_api.client, db_session, "manager", permissions=("soc.manage",))
    response = await shield_api.client.post(
        f"/api/v1/ext/shield/defender/{kind}/check", headers=headers, json={"host_ids": [host.id]},
    )
    assert response.status_code == 200, response.text
    state = None
    async with asyncio.timeout(10):
        while state is None:
            state = await load_baseline(extension._ctx, host.id, kind)
            await asyncio.sleep(0.01)
    assert not state.get("error"), state
    if kind == "updates":
        assert state["deck_host"] is False


@pytest.mark.parametrize("trigger", ["manual", "schedule"])
async def test_cve_check_uses_real_ssh(shield_api, db_session, fake_probe, monkeypatch, trigger):
    from nodvard_deck.core.scheduler import get_scheduler_service
    from nodvard_deck_ext_shield import cve
    from nodvard_deck_ext_shield.patching import load_baseline

    loaded = get_extension_runtime().loaded["shield"]
    ctx, service = loaded.ctx, loaded.instance._checks
    host = await ctx.hosts.get(shield_api.host.id)
    settings = await ctx.settings.get()
    monkeypatch.setattr(ctx.settings, "get", AsyncMock(return_value={**settings, "external_checks_enabled": False}))
    monkeypatch.setattr(loaded.instance._defender, "target_hosts", AsyncMock(return_value=[host]))
    fake_probe[cve.inventory_command()] = (
        0, '@@os\nID=debian\nVERSION_ID=12\nVERSION_CODENAME=bookworm\n@@packages\n'
        'ii \tlibssl3\t3.0.11-1\topenssl\t3.0.11-1\tamd64\n@@end\n', "",
    )
    data = {"openssl": {
        "CVE-2026-1001": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "3.0.13-1~deb12u1", "urgency": "high"}}},
        "CVE-2026-1002": {"releases": {"bookworm": {"status": "open", "urgency": "high"}}},
    }}

    @asynccontextmanager
    async def stream(*args, **kwargs):
        yield httpx.Response(200, json=data)

    download = Mock(side_effect=stream)
    monkeypatch.setattr(ctx.http, "stream", download)
    with pytest.raises(ActionBlocked):
        await ctx.exec.run(host, cve.inventory_command())

    if trigger == "manual":
        headers = await _login(shield_api.client, db_session, "cve-manager", permissions=("soc.manage",))
        response = await shield_api.client.post(
            f"/api/v1/ext/shield/defender/checks/{host.id}/run", headers=headers,
        )
        assert response.status_code == 202, response.text
        await _until(lambda: not service._tasks)
    else:
        handler = get_extension_runtime().scheduler.get("shield", "server-checks")
        status, _, _ = await get_scheduler_service()._await_handler(
            "cve-job", "cve-run", handler, {}, "schedule", [],
        )
        assert status == "succeeded"

    result = await load_baseline(ctx, host.id, "checks")
    assert result["cve"]["status"] == "ok", result
    assert result["cve"]["error"] is None
    assert result["cve"]["counts"] == {"high": 1, "critical": 0}
    assert [(row["package"], row["cve"]) for row in result["cve"]["findings"]] == [("libssl3", "CVE-2026-1001")]
    assert result["cve"]["unrated"] == {"no_fix": 1, "unimportant": 0, "undetermined": 0, "foreign": 0}
    download.assert_called_once_with("GET", cve.DEBIAN_URL, timeout=60.0, follow_redirects=False)
    with pytest.raises(ActionBlocked):
        await ctx.exec.run(host, cve.inventory_command())


@pytest.mark.parametrize("confirm", [False, True])
async def test_manual_realtime_preflight_reaches_gate(
    shield_api, db_session, test_settings, fake_probe, ssh_server_stats, monkeypatch, confirm,
):
    from nodvard_deck.services import settings as settings_service
    from nodvard_deck_ext_shield import realtime as rt

    fake_probe[rt.READINESS_COMMAND] = (0, (
        "@@virt\nnone\n@@mem\nMemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n@@fanotify\nyes\n"
        "@@clamd\n/usr/sbin/clamd\n@@clamonacc\n/usr/sbin/clamonacc\n@@clamd_state\ninactive\n"
        "@@clamonacc_state\ninactive\n@@root\nhelper\n@@apt\nyes\n@@end\n"
    ), "")
    test_settings.ssh_confirm_new_host_keys = None
    await settings_service.set_global(db_session, "ssh.confirm_new_host_keys", confirm)
    await db_session.commit()
    ctx = get_extension_runtime().loaded["shield"].ctx
    host = await ctx.hosts.get(shield_api.host.id)
    assert await ctx.hosts.ssh_identity(host.id) is None
    run = AsyncMock(wraps=ssh.run)
    monkeypatch.setattr(ssh, "run", run)
    connection = AsyncMock(wraps=ctx.exec._connection)
    monkeypatch.setattr(ctx.exec, "_connection", connection)
    headers = await _login(shield_api.client, db_session, "realtime-manager", permissions=("soc.manage", "hosts.execute"))
    response = await shield_api.client.post(
        f"/api/v1/ext/shield/defender/realtime/{shield_api.host.id}", headers=headers, json={"enable": True},
    )
    identity = await ctx.hosts.ssh_identity(host.id)
    actions = (await db_session.execute(select(Action))).scalars().all()
    if confirm:
        assert response.status_code == 409 and "Server-Schlüssel" in response.json()["detail"]
        assert identity is None and not actions
        assert ssh_server_stats["begin_auth"] == 0
        run.assert_not_awaited()
        return

    assert response.status_code == 200, response.text
    assert identity is not None and ssh_server_stats["password_tries"] > 0
    [action] = actions
    assert action.status == "proposed" and action.payload["ssh_identity"] == identity
    assert connection.await_args.kwargs["expected_ssh_identity"] == identity
    assert [call.args[1] for call in run.await_args_list] == [rt.READINESS_COMMAND, rt.READINESS_COMMAND]


@pytest.mark.parametrize(("seen", "unban", "refusal"), [
    ("10.0.0.9\n", False, "DECK_SELF_REFUSED"),
    ("\n", False, "DECK_ADDRESS_UNKNOWN"),
    ("10.0.0.8\n", False, None),
    ("10.0.0.9\n", True, None),
    ("\n", True, None),
])
async def test_ban_preflight_uses_scoped_deck_address(shield_api, db_session, fake_probe, seen, unban, refusal):
    from nodvard_deck.services import settings as settings_service
    from nodvard_deck_ext_shield import intrusion as ix
    from nodvard_deck_ext_shield.ids import ACTION_BAN
    from nodvard_deck_ext_shield.patching import save_baseline

    ctx = get_extension_runtime().loaded["shield"].ctx
    host = await ctx.hosts.get(shield_api.host.id)
    ip = "10.0.0.9"
    browser = "203.0.113.44"
    assert not ix.same_address(browser, ip)
    assert not ix.same_address("127.0.0.1", ip)
    await settings_service.set_global(db_session, "autonomy.mode", "propose")
    await db_session.commit()
    await save_baseline(ctx, host.id, "guard", {"fail2ban": "running", "jails": {"sshd": {"banned": []}}})
    fake_probe[ix.DECK_ADDRESS_COMMAND] = (0, seen, "")
    with pytest.raises(ActionBlocked):
        await ctx.exec.run(host, ix.DECK_ADDRESS_COMMAND)

    headers = await _login(shield_api.client, db_session, "ban-manager", permissions=("soc.manage", "hosts.execute"))
    response = await shield_api.client.post(
        f"/api/v1/ext/shield/defender/hosts/{host.id}/ban",
        headers={**headers, "X-Forwarded-For": browser}, json={"ip": ip, "jail": "sshd", "unban": unban},
    )
    actions = (await db_session.execute(select(Action))).scalars().all()
    if refusal:
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": getattr(ix, refusal)}
        assert actions == []
    else:
        assert response.status_code == 200, response.text
        assert len(actions) == 1
        action = actions[0]
        assert response.json() == {"action_id": action.id, "status": "proposed", "risk": "low"}
        assert (action.action_type, action.host_id, action.status) == (ACTION_BAN, host.id, "proposed")
        assert action.payload == {
            "ip": ip, "jail": "sshd", "unban": unban, "command": ix.ban_command(ip, "sshd", unban=unban),
        }
    with pytest.raises(ActionBlocked):
        await ctx.exec.run(host, ix.DECK_ADDRESS_COMMAND)


@pytest.mark.parametrize("interruption", ["direct", "timeout", "connection", "signal"])
async def test_manual_quarantine_moves_finding(shield_api, db_session, monkeypatch, fake_probe, interruption):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield import defender as df
    from nodvard_deck_ext_shield.models import FindingRecord

    db_session.add(FindingRecord(
        id="finding1", host_id=shield_api.host.id, host_name="Server", path="/tmp/eicar",
        signature="Eicar-Test-Signature", status="detected", detected_at=datetime.now(UTC),
    ))
    await db_session.commit()
    monkeypatch.setattr(av, "via_helper", lambda args, *a, **kw: args[0] + "-test")
    monkeypatch.setattr(df, "QUARANTINE_FOLLOW_INTERVAL_S", 0.01)
    monkeypatch.setattr(df, "QUARANTINE_FOLLOW_S", 1)
    fake_probe["quarantine-test"] = (0, "@@mode=644\n", "")
    fake_probe["quarantine-state-test"] = (0, "@@state=quarantined\n@@mode=644\n", "")
    original = ssh.run

    async def run(conn, command, **kwargs):
        if command == "quarantine-test":
            if interruption == "timeout":
                raise TimeoutError
            if interruption == "connection":
                return ssh.DisconnectedRun((-1, "@@mode=644\n", ""))
            if interruption == "signal":
                return (-1, "", "Abgebrochen")
        return await original(conn, command, **kwargs)

    monkeypatch.setattr(ssh, "run", run)
    headers = await _login(shield_api.client, db_session, "quarantine-manager", permissions=("soc.manage", "hosts.execute"))
    response = await shield_api.client.post(
        "/api/v1/ext/shield/defender/findings/finding1/quarantine", headers=headers,
    )
    assert response.status_code == (200 if interruption == "direct" else 409), response.text
    if interruption == "connection":
        assert df.CONNECTION_REASON in response.json()["detail"]
    defender = get_extension_runtime().loaded["shield"].instance._defender
    await _until(lambda: not defender._quarantine_follow)
    async with session_scope() as session:
        finding = await session.get(FindingRecord, "finding1")
        assert finding.status == ("detected" if interruption == "signal" else "quarantined")


async def test_watcher_batch_reads_crash_facts_and_logs(shield_api, fake_probe, monkeypatch):
    from nodvard_deck_ext_shield.watcher import inspect_exit_command

    extension = get_extension_runtime().loaded["shield"].instance
    watcher = extension._watcher
    ps = "docker ps -a --format '{{.Names}}|{{.State}}|{{.Status}}'"
    inspect = "docker inspect --type container --format '{{.Name}}|{{.RestartCount}}|{{.Id}}' web"
    fake_probe[ps] = (0, "web|running|Up 1 hour\n", "")
    fake_probe[inspect] = (0, "/web|0|container-id\n", "")
    await watcher.tick()
    fake_probe[ps] = (0, "web|exited|Exited (137) 1 second ago\n", "")
    await watcher.tick()
    fake_probe[inspect_exit_command(["web"])] = (
        0, "/web|true|137|false|2026-11-01T10:00:00Z|0|nginx:1.27|\n", "",
    )
    fake_probe["docker logs --tail 25 web 2>&1"] = (0, "worker allocation failed\n", "")
    complete = AsyncMock(return_value="Keine Aktion erforderlich.")
    monkeypatch.setattr(extension._ai, "complete", complete)
    batch = extension._store.take_batch()
    assert len(batch) == 1
    await extension._process_batch(extension._ctx, batch)
    prompt = complete.call_args.args[0]
    assert "OOMKilled=true" in prompt and "ExitCode=137" in prompt
    assert "worker allocation failed" in prompt
    assert not gate._ssh_access.get()


@pytest.mark.parametrize("resumed", [False, True, "queued", "limit"])
async def test_shield_audit_finishes_with_own_access(shield_api, db_session, monkeypatch, fake_probe, resumed):
    from nodvard_deck_ext_shield import audit_job as aj
    from nodvard_deck_ext_shield import defender as df
    from nodvard_deck_ext_shield.models import AuditRecord
    from nodvard_deck_ext_shield.patching import save_baseline

    loaded = get_extension_runtime().loaded["shield"]
    run_id = "audit_0123456789abcdef"
    now = time.time()
    monkeypatch.setattr(df, "_new_id", lambda prefix: run_id)
    monkeypatch.setattr(df, "AUDIT_RESUME_DELAY_S", 0)
    monkeypatch.setattr(df, "AUDIT_REACH_GRACE_S", 0)
    monkeypatch.setattr(df, "AUDIT_LIMIT_S", 1)
    monkeypatch.setattr(df, "AUDIT_STOP_GRACE_S", 0)
    fake_probe[aj.launch_as_root(run_id, limit_s=1)] = (0, "@@launch\n@@method=systemd\n@@pid=42\n", "")
    fake_probe[aj.poll_as_root(run_id)] = (
        0, "@@rc=0\n@@tail\n@@lynis-rc=0\n@@report\nhardening_index=68\nfinish=true\n", "",
    )
    if resumed == "limit":
        fake_probe[aj.poll_as_root(run_id)] = (0, "@@running\n@@tail\n", "")
        fake_probe[aj.stop_as_root(run_id)] = (0, "@@stopped\n", "")
    if resumed:
        await save_baseline(loaded.ctx, shield_api.host.id, df.AUDIT_STATE_KIND, {
            "run_id": run_id, "requested_at": now,
            "started_at": None if resumed == "queued" else now - (10 if resumed == "limit" else 0),
            "trigger": "manual",
        })
        await shield_api.shield_on_start(loaded.instance, loaded.ctx)
    else:
        headers = await _login(shield_api.client, db_session, "auditor", permissions=("soc.manage",))
        response = await shield_api.client.post(
            "/api/v1/ext/shield/defender/audits", headers=headers, json={"host_ids": [shield_api.host.id]},
        )
        assert response.status_code == 200, response.text
    async with asyncio.timeout(10):
        record = None
        while record is None:
            async with session_scope() as session:
                record = await session.get(AuditRecord, run_id)
            await asyncio.sleep(0.01)
    if resumed == "limit":
        assert (record.status, record.error) == ("error", aj.too_long_message(1))
    else:
        assert (record.status, record.hardening_index, record.error) == ("ok", 68, None)


