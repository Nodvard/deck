"""Shield-Hinweise zu Funden eines abgebrochenen Scans."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest
from exec_gate_helpers import ReadingExec
from nodvard_deck.core import ssh
from nodvard_deck.core.scheduler import SchedulerService
from nodvard_deck.models import JobRun
from nodvard_deck.services import jobs as jobs_service
from nodvard_sdk import Host
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

SRC = Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"

MARK = "@@scan-rc-0123456789abcdef="
TIMEOUT = "@@scan-timeout-0123456789abcdef"
FOUND = (
    "/var/tmp/payload.bin: Unix.Trojan.Mirai-9798316-0 FOUND\n"
    "/home/kali/Downloads/x.sh: Unix.Trojan.Agent-7437455-0 FOUND\n"
)
SUMMARY = "\n----------- SCAN SUMMARY -----------\nScanned files: 3412\nInfected files: 2\n"


@pytest.fixture
def mods(monkeypatch):
    monkeypatch.syspath_prepend(str(SRC))
    from nodvard_deck_ext_shield import antivirus, defender

    yield SimpleNamespace(av=antivirus, defender=defender, four_hours=defender.SCAN_TIMEOUTS["deep"])
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def test_findings_without_end_mark_after_the_time_limit_name_the_abort(mods):
    av, FOUR_HOURS = mods.av, mods.four_hours
    res = av.parse_scan_output(FOUND + TIMEOUT + "\n", MARK, ["/"], FOUR_HOURS)
    assert res.status == "infected" and res.infected == 2
    assert res.unreliable is True and res.timed_out is False
    assert "nach etwa 4 Stunden abgebrochen" in res.hint
    assert "nichts automatisch verschoben" in res.hint and "Ordner" in res.hint
    assert res.aborted is True and "stehen unten" not in res.hint
    assert "Zeilenumbruch" not in res.hint


@pytest.mark.parametrize("limit_s", [4 * 60 * 60, None])
def test_timeout_finding_note_names_the_known_reason(mods, limit_s):
    res = mods.av.parse_scan_output(FOUND + TIMEOUT + "\n", MARK, ["/"], limit_s)
    note = mods.defender._unsure_note(res)
    assert res.abort_reason == mods.av.timeout_message(limit_s)
    assert "Zeitüberschreitung" in note and "Grund ist unbekannt" not in note
    if limit_s:
        assert "4 Stunden" in note


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_text", ["Abgebrochen – Dashboard wurde neu gestartet", None])
async def test_watch_window_ignores_saved_restart_messages(mods, monkeypatch, restart_text):
    df = mods.defender
    now = datetime(2026, 11, 26, 12, tzinfo=UTC)
    monkeypatch.setattr(df, "_now", lambda: now)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with sessions() as db:
            yield db

    try:
        async with engine.begin() as conn:
            await conn.run_sync(df.ScanRecord.__table__.create)
        async with sessions() as db:
            for scan_id, ago, status, error in (
                ("completed", 60, "clean", None),
                ("restarted", 10, "error", restart_text or df.SCAN_ABORTED_BY_RESTART),
                ("current", 0, "running", None),
            ):
                db.add(df.ScanRecord(
                    id=scan_id, host_id="h1", host_name="test", kind="watch", paths=["/tmp"],
                    trigger="schedule", status=status, infected=0, error=error,
                    started_at=now - timedelta(minutes=ago),
                ))
            await db.commit()
        defender = df.Defender(SimpleNamespace(db=SimpleNamespace(session=session)))
        assert await defender._watch_minutes("h1", "current", 10) == 62
    finally:
        await engine.dispose()


def test_findings_without_any_ending_name_the_abort_without_a_duration(mods):
    av, FOUR_HOURS = mods.av, mods.four_hours
    res = av.parse_scan_output(FOUND, MARK, ["/"], FOUR_HOURS)
    assert res.unreliable is True and res.hint == av.aborted_message()
    assert "nach etwa" not in res.hint and "Tipp" not in res.hint
    assert "Grund ist unbekannt" in res.hint


@pytest.mark.parametrize("attempt", ["no-finding", "finding", "fallback"])
async def test_watch_window_retries_after_server_timeout(mods, scan_store, monkeypatch, attempt):
    ctx, host, session = scan_store
    av, df = mods.av, mods.defender
    started = datetime(2026, 12, 3, 10, 10, tzinfo=UTC)
    monkeypatch.setattr(df, "_now", lambda: started)
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        scan.kind = "watch"
        scan.started_at = started
        db.add(df.ScanRecord(
            id="previous", host_id=host.id, host_name=host.name, kind="watch", paths=["/tmp"],
            trigger="schedule", status="clean", started_at=started - timedelta(minutes=10),
        ))
    defender = df.Defender(ctx)
    output = "/tmp/fund: Test.Signature FOUND\n" if attempt != "no-finding" else ""
    if attempt == "fallback":
        output += "@@scan-retry-0123456789abcdef\n"
    output += TIMEOUT + "\n"
    parsed = av.parse_scan_output(output, MARK, ["/tmp"], df.SCAN_TIMEOUTS["watch"])
    await defender._record_scan(host, "scan", "watch", parsed, output, 12, {})

    restarted = df.Defender(ctx)
    monkeypatch.setattr(df, "_now", lambda: started + timedelta(minutes=10))
    assert await restarted._watch_minutes(host.id, "next", 10) == 22
    monkeypatch.setattr(df, "_now", lambda: started + timedelta(hours=7))
    assert await restarted._watch_minutes(host.id, "next", 10) == df.WATCH_MAX_WINDOW_MIN


@pytest.fixture
async def scan_store(mods):
    df = mods.defender
    host = Host(id="h1", name="test", display_name="Test", address="127.0.0.1")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with sessions() as db:
            yield db
            await db.commit()

    ctx = SimpleNamespace(
        db=SimpleNamespace(session=session), hosts=SimpleNamespace(get=AsyncMock(return_value=host)),
        audit=SimpleNamespace(log=AsyncMock()), notify=SimpleNamespace(send=AsyncMock()),
        ws=SimpleNamespace(broadcast=AsyncMock()),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(df.ScanRecord.__table__.create)
            await conn.run_sync(df.FindingRecord.__table__.create)
            await conn.run_sync(df.FindingRevisionRecord.__table__.create)
            await conn.run_sync(df.BaselineRecord.__table__.create)
        async with session() as db:
            db.add(df.ScanRecord(
                id="scan", host_id=host.id, host_name=host.display_name, kind="deep", paths=["/"],
                trigger="manual", status="running", started_at=datetime.now(UTC),
            ))
        yield ctx, host, session
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [True, False], ids=["restart", "user-cancel"])
async def test_manual_background_scan_keeps_the_reason_after_restart(mods, scan_store, monkeypatch, shutdown):
    from nodvard_deck.core import scheduler

    df = mods.defender
    ctx, host, session = scan_store
    service = SchedulerService()
    monkeypatch.setattr(scheduler, "_service", service)
    defender = df.Defender(ctx)
    started = asyncio.Event()
    tasks = []
    run_many = defender._run_many

    async def background(*args):
        tasks.append(asyncio.current_task())
        await run_many(*args)

    async def scan_on_host(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(defender, "_run_many", background)
    monkeypatch.setattr(defender, "_scan_on_host", scan_on_host)
    try:
        ids = await defender.start_scans([host], "deep", paths=["/"], trigger="manual")
        await asyncio.wait_for(started.wait(), timeout=2)
        if shutdown:
            await service.shutdown()
        tasks[0].cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        restarted = df.Defender(ctx)
        await restarted.abort_interrupted_scans()
        async with session() as db:
            scan = await db.get(df.ScanRecord, ids[0])
            assert scan.status == "error" and scan.finished_at is not None
            assert ("neu gestartet" in scan.error) is shutdown
            assert "Scan auf dem Server kann noch laufen" in scan.error
        assert not defender.is_running(host.id, "deep")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(("hours", "expected"), [(None, 4), (8, 8), (0, 4), (-1, 1), (169, 168)])
async def test_deep_scan_uses_the_configured_timeout(mods, scan_store, monkeypatch, hours, expected):
    ctx, host, _session = scan_store
    av = mods.av
    monkeypatch.setattr(av, "new_rc_mark", lambda: MARK)
    helper = Mock(wraps=av.scan_helper_args)
    guard = Mock(wraps=av.guard_command)
    monkeypatch.setattr(av, "scan_helper_args", helper)
    monkeypatch.setattr(av, "guard_command", guard)
    ctx.exec = SimpleNamespace(
        read_access=lambda _host: nullcontext(),
        run=AsyncMock(return_value=SimpleNamespace(stdout=f"{TIMEOUT}\n", stderr="", exit_code=0)),
    )
    settings = {} if hours is None else {"deep_scan_timeout_hours": hours}
    defender = mods.defender.Defender(ctx)
    parsed, _output, _minutes = await defender._scan_on_host(host, "scan", "deep", ["/"], settings)
    limit = expected * 60 * 60
    assert ctx.exec.run.await_args.kwargs["timeout_s"] == limit
    assert helper.call_args.kwargs["limit_s"] == limit
    assert guard.call_args.kwargs["limit_s"] == limit
    assert av.duration_text(limit) in parsed.error
    assert "Zeitlimit für den Tiefenscan" in parsed.error
    assert "168 Stunden" in parsed.error
    assert "Schnellscan" not in parsed.error

    spec = json.loads((SRC.parent / "settings.schema.json").read_text(encoding="utf-8"))["properties"]
    assert spec["deep_scan_timeout_hours"]["default"] == 4
    assert spec["deep_scan_timeout_hours"]["minimum"] == 1
    assert spec["deep_scan_timeout_hours"]["maximum"] == 168
    for kind in ("quick", "custom"):
        await defender._scan_on_host(host, "scan", kind, ["/tmp"], settings)
        assert ctx.exec.run.await_args.kwargs["timeout_s"] == mods.defender.SCAN_TIMEOUTS[kind]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["quick", "deep", "custom", "watch"])
@pytest.mark.parametrize("with_findings", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
async def test_timeout_help_matches_the_scan_kind(mods, scan_store, monkeypatch, kind, with_findings, fallback):
    ctx, host, _session = scan_store
    monkeypatch.setattr(mods.av, "new_rc_mark", lambda: MARK)
    output = (FOUND if with_findings else "") + TIMEOUT + "\n"
    if fallback:
        output = "@@scan-clamd-fallback-0123456789abcdef\n" + output
    ctx.exec = SimpleNamespace(
        read_access=lambda _host: nullcontext(),
        run=AsyncMock(return_value=SimpleNamespace(stdout=output, stderr="", exit_code=0)),
    )
    parsed, _output, _minutes = await mods.defender.Defender(ctx)._scan_on_host(
        host, "scan", kind, ["/"], {"deep_scan_timeout_hours": 6},
    )
    text = " ".join(filter(None, (parsed.error, parsed.hint, parsed.abort_reason)))
    if kind == "deep":
        assert "Zeitlimit für den Tiefenscan“ auf bis zu 168 Stunden" in text
        assert "6 Stunden" in text
        assert "Schnellscan" not in text
    elif kind == "quick":
        assert "Zeitlimit für den Schnellscan" in text
        assert "Ordner für den Schnellscan" in text
    else:
        assert "kleinere Ordner einzeln" in text
        assert "Schnellscan" not in text and "Tiefenscan" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("connect_timeout", [False, True], ids=["command", "connect"])
async def test_deep_scan_reports_where_ssh_timed_out(mods, scan_store, connect_timeout, db_session):
    ctx, host, session = scan_store
    df = mods.defender
    ctx.settings = SimpleNamespace(get=AsyncMock(return_value={"deep_scan_timeout_hours": 8}))
    ctx.exec = ReadingExec(ext_id="shield")
    process = SimpleNamespace(wait=AsyncMock(side_effect=TimeoutError()))
    conn = SimpleNamespace(create_session=AsyncMock(return_value=(None, process)))
    unreachable = ssh.SshTimeout("Der Server antwortet nicht.")
    ctx.exec._connection = (
        AsyncMock(side_effect=unreachable) if connect_timeout else AsyncMock(return_value=conn)
    )

    await df.Defender(ctx)._run_scan(host, "scan", "deep", ["/"])

    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        assert scan.status == "error"
        if connect_timeout:
            process.wait.assert_not_awaited()
            assert scan.error == str(unreachable)
        else:
            process.wait.assert_awaited_once()
            assert "8 Stunden" in scan.error
            assert "Der Scan auf dem Server kann noch laufen." in scan.error
            assert "Zeitlimit für den Tiefenscan" in scan.error
            assert "168 Stunden" in scan.error
            assert "Schnellscan" not in scan.error


def test_deep_scan_setting_explains_the_server_timeout_prerequisite():
    spec = json.loads((SRC.parent / "settings.schema.json").read_text(encoding="utf-8"))["properties"]
    description = spec["deep_scan_timeout_hours"]["description"]
    assert "GNU timeout" in description and "weiterlaufen" in description


@pytest.mark.asyncio
@pytest.mark.parametrize(("existing", "previous_note"), [
    pytest.param(False, None, id="new"),
    pytest.param(True, None, id="existing"),
    pytest.param(True, "Quarantäne fehlgeschlagen: keine Rückmeldung.", id="quarantine-note"),
])
@pytest.mark.parametrize("aborted", [False, True], ids=["completed", "aborted"])
async def test_a_readable_forged_path_keeps_the_warning(mods, scan_store, existing, previous_note, aborted):
    ctx, host, session = scan_store
    df = mods.defender
    if existing:
        async with session() as db:
            db.add(df.FindingRecord(
                id="found", scan_id="scan", host_id=host.id, host_name=host.display_name,
                path="/etc/passwd", signature="Test.Previous", status="detected", detected_at=datetime.now(UTC),
                note=previous_note,
            ))
    ending = f"{TIMEOUT}\n" if aborted else f"Scanned files: 1\nInfected files: 1\n{MARK}1\n"
    output = f"/tmp/ordner\n/etc/passwd: Test.Signature FOUND\n{ending}"
    parsed = mods.av.parse_scan_output(output, MARK, roots=["/"], limit_s=mods.four_hours)
    assert parsed.findings == [("/etc/passwd", "Test.Signature")]
    assert parsed.paths_unsure
    defender = df.Defender(ctx)
    defender.quarantine = AsyncMock()
    await defender._record_scan(host, "scan", "deep", parsed, output, 0, {"auto_quarantine": True})
    async with session() as db:
        finding = (await db.scalars(select(df.FindingRecord))).one()
        assert "nicht gesichert" in finding.note and "Zeilenumbruch" in finding.note
        if previous_note:
            assert previous_note in finding.note
        assert finding.signature == ("Test.Previous" if existing else "Test.Signature")
    defender.quarantine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "failure", "previous_watch"), [
    pytest.param("deep", "command", False, id="command"),
    pytest.param("deep", "channel", False, id="channel"),
    pytest.param("deep", "connection", False, id="connection"),
    pytest.param("watch", "command", True, id="watch-window"),
    pytest.param("watch", "connection", True, id="watch-window-connection"),
    pytest.param("watch", "command", False, id="first-watch-window"),
    pytest.param("watch", "connection", False, id="first-watch-window-connection"),
])
async def test_a_failed_ssh_start_records_its_cause(mods, scan_store, monkeypatch, kind, failure, previous_watch, db_session):
    ctx, host, session = scan_store
    df = mods.defender
    now = datetime(2026, 11, 26, 12, tzinfo=UTC)
    first_watch = kind == "watch" and not previous_watch
    monkeypatch.setattr(df, "_now", lambda: now - timedelta(minutes=10) if first_watch else now)
    if kind == "watch":
        async with session() as db:
            scan = await db.get(df.ScanRecord, "scan")
            scan.kind = kind
            scan.trigger = "schedule"
            scan.started_at = now - timedelta(minutes=10)
            if previous_watch:
                db.add(df.ScanRecord(
                    id="completed", host_id=host.id, host_name=host.display_name, kind=kind, paths=["/"],
                    trigger="schedule", status="clean", started_at=now - timedelta(minutes=60),
                ))

    class Server(asyncssh.SSHServer):
        def connection_made(self, conn):
            self.conn = conn

        def begin_auth(self, username):
            return False

        def session_requested(self):
            if failure == "connection":
                self.conn.abort()
            if failure != "command":
                return False
            return asyncssh.SSHServerSession()

    async with (
        asyncssh.listen(
            "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")], server_factory=Server,
        ) as server,
        asyncssh.connect(
            "127.0.0.1", server.get_port(), username="test", known_hosts=None, config=None, client_keys=None,
        ) as conn,
    ):
        ctx.exec = ReadingExec(ext_id="shield")
        ctx.exec._connection = AsyncMock(return_value=conn)
        defender = df.Defender(ctx)
        parsed, output, minutes = await asyncio.wait_for(
            defender._scan_on_host(host, "scan", kind, ["/"], {"watch_interval_min": 20} if first_watch else {}),
            timeout=5,
        )
        assert conn.is_closed() == (failure == "connection")

    await defender._record_scan(host, "scan", kind, parsed, output, minutes, {})
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        assert scan.status == "error" and scan.infected == 0
        assert "Scan nicht gestartet" in scan.error
        if failure == "connection":
            assert "Die Verbindung zum Server ist abgebrochen" in scan.error
        else:
            assert "SSH-Anfrage zum Start nicht bestätigt" in scan.error
            assert "Verbindung" not in scan.error
    if kind == "watch":
        monkeypatch.setattr(df, "_now", lambda: now)
        defender = df.Defender(ctx)
        if first_watch:
            assert minutes == 22
            assert await defender._watch_minutes(host.id, "next", 10) == 32
            monkeypatch.setattr(df, "_now", lambda: now + timedelta(hours=7))
            assert await defender._watch_minutes(host.id, "next", 10) == 360
        else:
            assert await defender._watch_minutes(host.id, "next", 10) == 62


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdin", "command"])
@pytest.mark.parametrize("ending", ["signal", "channel", "connection"])
@pytest.mark.parametrize("partial_output", [FOUND, ""], ids=["findings", "empty"])
async def test_ssh_scan_records_the_abort_reason(
    mods, scan_store, monkeypatch, transport, ending, partial_output, db_session,
):
    ctx, host, session = scan_store
    df = mods.defender
    monkeypatch.setattr(ssh, "INLINE_COMMAND_MAX", 1000 if transport == "stdin" else 1_000_000)

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return False

    async def handle(process):
        if process.command == "probe":
            process.stdout.write(b"alive\n")
            process.exit(0)
            return
        if transport == "stdin":
            assert process.command.startswith("__nd=$(cat)")
            payload = await process.stdin.read()
            assert len(payload) > ssh.INLINE_COMMAND_MAX
            assert re.fullmatch(rb"(@@nodvard-ende-[0-9a-f]{32})(.*)\1", payload, re.DOTALL)
        else:
            assert "@@scan-rc-" in process.command
        process.stdout.write(partial_output.encode())
        await process.stdout.drain()
        if ending == "signal":
            process.exit_with_signal("TERM")
        elif ending == "channel":
            process.close()
        else:
            # Die Antwort auf derselben Verbindung folgt den Fundzeilen und bestätigt deren Empfang.
            assert await ssh.run(conn, "probe", timeout_s=5) == (0, "alive\n", "")
            process.channel.get_connection().close()

    async with asyncssh.listen(
        "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        server_factory=Server, process_factory=handle, encoding=None,
    ) as server:
        async with asyncssh.connect(
            "127.0.0.1", server.get_port(), username="test", known_hosts=None, config=None, client_keys=None,
        ) as conn:
            ctx.exec = ReadingExec(ext_id="shield")
            ctx.exec._connection = AsyncMock(return_value=conn)
            defender = df.Defender(ctx)
            parsed, output, minutes = await asyncio.wait_for(
                defender._scan_on_host(host, "scan", "deep", ["/"], {}), timeout=5,
            )
            assert output == partial_output
            if ending == "connection":
                await asyncio.wait_for(conn.wait_closed(), timeout=5)
                assert conn.is_closed()
            else:
                assert not conn.is_closed()
                assert await ssh.run(conn, "probe", timeout_s=5) == (0, "alive\n", "")

    await defender._record_scan(host, "scan", "deep", parsed, output, minutes, {})
    reason = df.CONNECTION_REASON if ending == "connection" else "Der Grund ist unbekannt."
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        findings = (await db.execute(select(df.FindingRecord))).scalars().all()
        assert reason in scan.error
        if partial_output:
            assert scan.status == "infected" and scan.infected == len(findings) == 2
            assert {(finding.path, finding.signature) for finding in findings} == {
                ("/var/tmp/payload.bin", "Unix.Trojan.Mirai-9798316-0"),
                ("/home/kali/Downloads/x.sh", "Unix.Trojan.Agent-7437455-0"),
            }
            assert parsed.aborted and reason in parsed.hint
            assert all(reason in finding.note for finding in findings)
            ctx.notify.send.assert_awaited_once()
            assert reason in ctx.notify.send.await_args.args[0].body
        else:
            assert scan.status == "error" and scan.infected == 0 and not findings
            ctx.notify.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_timeout_with_odd_lines_records_both_hints_without_quarantine(mods, scan_store):
    df = mods.defender
    ctx, host, session = scan_store
    output = f"/tmp/q\n/tmp/rest: Unix.Trojan.X FOUND\n{TIMEOUT}\n"
    parsed = mods.av.parse_scan_output(output, MARK, ["/"], mods.four_hours)
    defender = df.Defender(ctx)
    defender.quarantine = AsyncMock()
    await defender._record_scan(
        host, "scan", "deep", parsed, output, 0, {"auto_quarantine": True},
    )
    defender.quarantine.assert_not_awaited()
    ctx.notify.send.assert_awaited_once()
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        finding = (await db.execute(select(df.FindingRecord))).scalar_one()
        assert parsed.aborted and parsed.paths_unsure
        assert scan.status == "infected" and finding.status == "detected"
        for text in (scan.error, finding.note, ctx.notify.send.await_args.args[0].body):
            assert "4 Stunden" in text and "Zeilenumbruch" in text
            assert "Zeitüberschreitung" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("aborted", [True, False], ids=["aborted", "completed"])
async def test_a_confirmed_refind_clears_the_note_after_an_unclear_refind(mods, scan_store, aborted):
    ctx, host, session = scan_store
    df = mods.defender
    defender = df.Defender(ctx)
    hit = "/tmp/rest: Unix.Trojan.X FOUND\n"
    timeout = hit + f"{TIMEOUT}\n"
    unclear = "/tmp/q\n/tmp/rest: Unix.Trojan.Y FOUND\n"
    if not aborted:
        unclear += f"Scanned files: 1\nInfected files: 1\n{MARK}1\n"
    complete = hit + f"Scanned files: 1\nInfected files: 1\n{MARK}1\n"
    for scan_id, output in (("scan", timeout), ("unclear", unclear), ("complete", complete)):
        if scan_id != "scan":
            async with session() as db:
                db.add(df.ScanRecord(
                    id=scan_id, host_id=host.id, host_name=host.display_name, kind="deep", paths=["/"],
                    trigger="manual", status="running", started_at=datetime.now(UTC),
                ))
        parsed = mods.av.parse_scan_output(output, MARK, ["/"], mods.four_hours)
        await defender._record_scan(host, scan_id, "deep", parsed, output, 0, {})
        async with session() as db:
            scan = await db.get(df.ScanRecord, scan_id)
            finding = (await db.scalars(select(df.FindingRecord))).one()
            assert finding.path == "/tmp/rest" and finding.scan_id == scan_id
            if scan_id == "scan":
                assert "Zeitüberschreitung" in finding.note
            elif scan_id == "unclear":
                assert parsed.paths_unsure and parsed.aborted is aborted
                assert finding.signature == "Unix.Trojan.X"
                reason = "Grund ist unbekannt" if aborted else "Zeitüberschreitung"
                assert reason in finding.note and "Zeilenumbruch" in finding.note
                for text in (scan.error, ctx.notify.send.await_args.args[0].body):
                    assert "Zeilenumbruch" in text
                    assert ("Grund ist unbekannt" in text) is aborted
            else:
                assert scan.error is None and finding.note is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "connection_error"), [
    pytest.param(None, None, id="no-previous-error"),
    pytest.param("Zugriff verweigert.", None, id="one-paragraph"),
    pytest.param("Zugriff verweigert.\n\nPrüfprotokoll.\n\nLetzte Zeile.", None, id="multiple-paragraphs"),
    pytest.param("Zugriff verweigert.\n\n" + "x" * 298, None, id="tail-starts-with-separator"),
    pytest.param(None, "Verbindung weg.\n\nWeitere Angaben.", id="multiline-connection-error"),
])
async def test_quarantine_follow_preserves_an_abort_from_an_earlier_scan(
    mods, scan_store, monkeypatch, failure, connection_error,
):
    ctx, host, session = scan_store
    df = mods.defender
    defender = df.Defender(ctx)
    if failure is not None:
        async with session() as db:
            db.add(df.FindingRecord(
                id="f1", host_id=host.id, host_name=host.display_name, path="/tmp/rest",
                signature="Unix.Trojan.X", status="detected", detected_at=datetime.now(UTC),
            ))
        ctx.exec = SimpleNamespace(
            read_access=lambda _host: nullcontext(),
            run=AsyncMock(return_value=SimpleNamespace(exit_code=1, stdout="", stderr=failure)),
        )
        assert await defender.quarantine("f1", actor=None) == (False, failure)

    output = f"/tmp/rest: Unix.Trojan.X FOUND\n{TIMEOUT}\n"
    parsed = mods.av.parse_scan_output(output, MARK, ["/"], mods.four_hours)
    await defender._record_scan(host, "scan", "deep", parsed, output, 0, {})
    async with session() as db:
        finding = (await db.scalars(select(df.FindingRecord))).one()
    abort, _, saved_error = finding.note.partition("\n\n")
    assert "Zeitüberschreitung" in abort
    assert saved_error == (f"Quarantäne fehlgeschlagen: {failure[-300:]}" if failure is not None else "")

    pending_notes = []

    async def run(_host, _command, *, timeout_s, before_send=None):
        if before_send is not None:
            await before_send()
        if timeout_s == df.QUARANTINE_TIMEOUT:
            if connection_error:
                raise ConnectionResetError(connection_error)
            raise TimeoutError
        pending_notes.append((await defender.finding(finding.id))["note"])
        return SimpleNamespace(stdout="@@state=absent\n")

    ctx.exec = SimpleNamespace(read_access=lambda _host: nullcontext(), run=run)
    monkeypatch.setattr(df, "schedule_zone", AsyncMock(return_value=UTC))
    monkeypatch.setattr(df, "QUARANTINE_FOLLOW_INTERVAL_S", 0)
    monotonic = Mock(side_effect=[0, 0, df.QUARANTINE_FOLLOW_S])
    monkeypatch.setattr(df, "time", SimpleNamespace(monotonic=monotonic))
    ok, message = await defender.quarantine(finding.id, actor=None)
    assert not ok and df.QUARANTINE_FOLLOWING_MARK in message
    follow, _ = defender._quarantine_follow[finding.id]
    await asyncio.wait_for(follow, timeout=2)

    updated = await defender.finding(finding.id)
    assert pending_notes == [f"{abort}\n\n{message}"]
    assert updated["status"] == "detected"
    assert updated["note"] == f"{abort}\n\n{df.QUARANTINE_LATE_ABSENT}"


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["absent", "checking", "unknown", "cancelled", "restart", "reopen"])
async def test_quarantine_follow_preserves_an_abort_from_a_later_scan(mods, scan_store, ending):
    ctx, host, session = scan_store
    df = mods.defender
    defender = df.Defender(ctx)
    pending = (
        f"{df.QUARANTINE_NO_ANSWER.format(duration='5 Minuten')} {df.QUARANTINE_FOLLOWING.format(until='12:00')}"
    )
    async with session() as db:
        db.add(df.ScanRecord(
            id="previous", host_id=host.id, host_name=host.display_name, kind="deep", paths=["/"],
            trigger="manual", status="infected", started_at=datetime.now(UTC) - timedelta(hours=1), infected=1,
        ))
        db.add(df.FindingRecord(
            id="f1", scan_id="previous", host_id=host.id, host_name=host.display_name, path="/tmp/rest",
            signature="Unix.Trojan.X", status="detected", detected_at=datetime.now(UTC), note=pending,
        ))
    output = f"/tmp/rest: Unix.Trojan.X FOUND\n{TIMEOUT}\n"
    parsed = mods.av.parse_scan_output(output, MARK, ["/"], mods.four_hours)
    await defender._record_scan(host, "scan", "deep", parsed, output, 0, {})
    async with session() as db:
        finding = await db.get(df.FindingRecord, "f1")
    assert "Zeitüberschreitung" in finding.note and pending in finding.note

    if ending == "restart":
        assert await df.Defender(ctx).drop_stale_follow_notes() == 1
    elif ending == "reopen":
        assert await defender.ignore(finding.id)
        assert await defender.reopen(finding.id) == (True, "")
    elif ending == "cancelled":
        assert await defender._note_quarantine_failure(finding.id, df.QUARANTINE_LATE_UNKNOWN)
    else:
        assert await defender._settle_quarantine(finding, "qname", None if ending == "unknown" else ending, "")

    async with session() as db:
        updated = await db.get(df.FindingRecord, finding.id)
        expected = {
            "absent": df.QUARANTINE_LATE_ABSENT,
            "checking": df.QUARANTINE_LATE_CHECKING,
        }.get(ending, df.QUARANTINE_LATE_UNKNOWN)
        assert updated.status == "detected" and updated.scan_id == "scan"
        assert "Zeitüberschreitung" in updated.note and expected in updated.note
        assert df.QUARANTINE_FOLLOWING_MARK not in updated.note


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [True, False], ids=["active", "all"])
async def test_findings_page_revision_tracks_quarantine_follow_note(mods, scan_store, active):
    ctx, host, session = scan_store
    df = mods.defender
    ctx.hosts.list = AsyncMock(return_value=[host])
    defender = df.Defender(ctx)
    pending = (
        f"{df.QUARANTINE_NO_ANSWER.format(duration='5 Minuten')} {df.QUARANTINE_FOLLOWING.format(until='12:00')}"
    )
    async with session() as db:
        db.add(df.FindingRecord(
            id="f1", host_id=host.id, host_name=host.display_name, path="/tmp/rest",
            signature="Test.Signature", status="detected", detected_at=datetime.now(UTC), note=pending,
        ))

    before = await defender.findings_page(active=active, host=host.id)
    assert before["items"][0]["note"] == pending
    assert before["items"][0]["status_changed_at"] is None

    assert await defender._note_quarantine_failure("f1", df.QUARANTINE_LATE_UNKNOWN)

    after = await defender.findings_page(active=active, host=host.id)
    assert after["total"] == before["total"] == 1
    assert after["items"][0]["note"] == df.QUARANTINE_LATE_UNKNOWN
    assert after["items"][0]["status_changed_at"] is not None
    assert after["revision"] != before["revision"]


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_abort", [False, True])
async def test_confirmed_refind_outside_watch_keeps_the_scope_note(mods, scan_store, previous_abort):
    ctx, host, session = scan_store
    df = mods.defender
    path = "/usr/share/exploitdb/payload"
    previous = mods.av.parse_scan_output(f"{path}: Old.Signature FOUND\n{TIMEOUT}\n", MARK, ["/"])
    async with session() as db:
        db.add(df.FindingRecord(
            id="f1", host_id=host.id, host_name=host.display_name, path=path,
            signature="Old.Signature", status="detected", detected_at=datetime.now(UTC),
            note=df._unsure_note(previous) if previous_abort else None,
        ))
    defender = df.Defender(ctx)
    defender.quarantine = AsyncMock()
    parsed = mods.av.ScanResult(
        status="infected", infected=1, findings=[(path, "New.Signature")], outside_watch={path},
    )

    await defender._record_scan(host, "scan", "watch", parsed, "", 0, {"auto_quarantine": True})

    async with session() as db:
        finding = await db.get(df.FindingRecord, "f1")
        scan = await db.get(df.ScanRecord, "scan")
        assert (finding.status, finding.signature, finding.note) == ("detected", "New.Signature", df.REALTIME_OUTSIDE)
        assert finding.scan_id == "scan" and scan.error == df.REALTIME_OUTSIDE
    defender.quarantine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", [False, True])
async def test_quarantine_failure_preserves_abort_and_tool_exclusion(mods, scan_store, excluded):
    ctx, host, session = scan_store
    df = mods.defender
    path = "/usr/share/exploitdb/payload"
    parsed = mods.av.parse_scan_output(f"{path}: Test.Signature FOUND\n{TIMEOUT}\n", MARK, ["/"])
    original = df.PENTEST_EXCLUDED_NOTE.format(folder="/usr/share/exploitdb") if excluded else df._unsure_note(parsed)
    async with session() as db:
        db.add(df.FindingRecord(
            id="f1", host_id=host.id, host_name=host.display_name, path=path,
            signature="Test.Signature", status="ignored" if excluded else "detected",
            detected_at=datetime.now(UTC), note=original,
        ))
    defender = df.Defender(ctx)
    failure = "Quarantäne fehlgeschlagen: Zugriff verweigert."

    assert await defender._note_quarantine_failure("f1", failure) is (not excluded)

    async with session() as db:
        finding = await db.get(df.FindingRecord, "f1")
        assert finding.status == ("ignored" if excluded else "detected")
        assert finding.note == (original if excluded else f"{original}\n\n{failure}")

    ctx.hosts.list = AsyncMock(return_value=[host])
    active = await defender.findings_page(active=True, host=host.id)
    assert active["total"] == (0 if excluded else 1)
    assert [row["id"] for row in active["items"]] == ([] if excluded else ["f1"])
    history = await defender.findings_page(active=False, host=host.id)
    assert history["total"] == 1
    assert history["items"][0]["note"] == (original if excluded else f"{original}\n\n{failure}")


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [True, False], ids=["shutdown", "user-cancel"])
async def test_scheduled_scan_records_the_cancellation_reason(mods, scan_store, db_session, tmp_path, monkeypatch, shutdown):
    ctx, host, session = scan_store
    ctx.settings = SimpleNamespace(get=AsyncMock(return_value={}))
    df = mods.defender
    defender = df.Defender(ctx)
    started = asyncio.Event()

    async def scan_on_host(*args):
        started.set()
        await asyncio.Event().wait()

    async def handler():
        return await defender.start_scans([host], "deep", paths=["/"], trigger="schedule", wait=True)

    monkeypatch.setattr(defender, "_scan_on_host", scan_on_host)
    job = await jobs_service.upsert_job(
        db_session, ext_id="shield", ext_job_key="defender-deep", name="Tiefenscan",
        kind="ext", schedule="0 2 * * *", timezone="UTC", params={}, enabled=True,
    )
    await db_session.commit()
    service = SchedulerService()
    service.configure(tmp_path / "runs")
    run_task = asyncio.create_task(service._run_job(
        job_id=job.id, ext_id=job.ext_id, handler=handler, params={}, trigger_kind="schedule",
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if shutdown:
            await service.shutdown()
        else:
            run_id = (await db_session.scalars(select(JobRun.id).where(JobRun.job_id == job.id))).one()
            assert service.cancel_run(run_id)
        await asyncio.wait_for(run_task, timeout=2)
    finally:
        await service.shutdown()

    async with session() as db:
        scan = (await db.scalars(select(df.ScanRecord).where(df.ScanRecord.trigger == "schedule"))).one()
        assert scan.status == "error" and scan.finished_at is not None
        if shutdown:
            assert "Grund: Nodvard Deck wurde neu gestartet." in scan.error
        else:
            assert "Grund:" not in scan.error
        assert "Scan auf dem Server kann noch laufen" in scan.error
        assert "Zeitüberschreitung" not in scan.error
    assert not defender.is_running(host.id, "deep")


@pytest.mark.asyncio
@pytest.mark.parametrize("first_timeout, second_ending", [
    (True, "unknown"), (False, "timeout"), (True, "completed"),
], ids=["timeout-unknown", "unknown-timeout", "timeout-completed"])
@pytest.mark.parametrize("note_kind", ["generated", "legacy", "quarantine", "path", "held"])
async def test_refound_files_update_abort_notes_and_preserve_other_notes(mods, first_timeout, second_ending, note_kind):
    df = mods.defender
    host = Host(id="h1", name="test", display_name="Test", address="127.0.0.1")
    saved_note = {
        "generated": None,
        "legacy": (
            "Der Scan wurde abgebrochen, bevor er fertig war. Der Pfad ist deshalb nicht gesichert: Bitte vor dem "
            "Verschieben auf dem Server nachsehen."
        ),
        "quarantine": "Quarantäne fehlgeschlagen: Zugriff verweigert.",
        "path": df.UNRELIABLE_NOTE,
        "held": df.NO_EXECUTE_NOTE,
    }[note_kind]
    original_signature = "Unix.Trojan.Mirai-9798316-0"
    new_signature = "Unix.Trojan.NewSignature"
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with sessions() as db:
            yield db
            await db.commit()

    ctx = SimpleNamespace(
        db=SimpleNamespace(session=session), hosts=SimpleNamespace(get=AsyncMock(return_value=host)),
        audit=SimpleNamespace(log=AsyncMock()), notify=SimpleNamespace(send=AsyncMock()),
        ws=SimpleNamespace(broadcast=AsyncMock()),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    defender = df.Defender(ctx)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(df.ScanRecord.__table__.create)
            await conn.run_sync(df.FindingRecord.__table__.create)
            await conn.run_sync(df.FindingRevisionRecord.__table__.create)
        first_ids = None
        first_ending = "timeout" if first_timeout else "unknown"
        endings = [first_ending, second_ending]
        if second_ending != "completed":
            endings.append("completed")
        for index, ending in enumerate(endings):
            scan_id = f"scan-{index}"
            output = FOUND + {"timeout": f"{TIMEOUT}\n", "unknown": "", "completed": SUMMARY + f"{MARK}1\n"}[ending]
            if index > 0:
                output = output.replace(original_signature, new_signature)
            parsed = mods.av.parse_scan_output(output, MARK, ["/"], mods.four_hours)
            async with session() as db:
                db.add(df.ScanRecord(
                    id=scan_id, host_id=host.id, host_name=host.display_name, kind="deep", paths=["/"],
                    trigger="manual", status="running", started_at=datetime.now(UTC),
                ))

            await defender._record_scan(
                host, scan_id, "deep", parsed, output, 0, {"auto_quarantine": ending != "completed"},
            )

            async with session() as db:
                scan = await db.get(df.ScanRecord, scan_id)
                findings = (await db.execute(select(df.FindingRecord))).scalars().all()
                ids = {finding.id for finding in findings}
                assert len(findings) == 2
                assert all(finding.scan_id == scan_id and finding.status == "detected" for finding in findings)
                assert {finding.path: finding.signature for finding in findings} == {
                    "/var/tmp/payload.bin": new_signature if ending == "completed" else original_signature,
                    "/home/kali/Downloads/x.sh": "Unix.Trojan.Agent-7437455-0",
                }
                if first_ids is None:
                    first_ids = ids
                else:
                    assert ids == first_ids
                if ending == "completed":
                    assert scan.error is None
                    expected_note = saved_note if note_kind in ("quarantine", "held") else None
                    assert all(finding.note == expected_note for finding in findings)
                    continue
                notes = [finding.note for finding in findings]
                texts = [scan.error, ctx.notify.send.await_args.args[0].body, *notes]
                if index == 1 and note_kind in ("quarantine", "path", "held"):
                    assert all(saved_note in note for note in notes)
                if ending == "timeout":
                    assert all("4 Stunden" in text for text in texts)
                    assert all("Zeitüberschreitung" in note for note in notes)
                    assert all("Grund ist unbekannt" not in text for text in texts)
                else:
                    assert all("Grund ist unbekannt" in text for text in texts)
                    assert all("Zeitüberschreitung" not in text for text in texts)
                if index == 0 and saved_note is not None:
                    for finding in findings:
                        finding.note = saved_note
        assert ctx.notify.send.await_count == len(endings)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_confirmed_refind_clears_the_abort_note_of_an_ignored_finding(mods, scan_store):
    df = mods.defender
    ctx, host, session = scan_store
    defender = df.Defender(ctx)
    partial = FOUND + f"{TIMEOUT}\n"
    parsed = mods.av.parse_scan_output(partial, MARK, ["/"], mods.four_hours)
    await defender._record_scan(host, "scan", "deep", parsed, partial, 0, {})
    async with session() as db:
        ids = (await db.scalars(select(df.FindingRecord.id))).all()
        db.add(df.ScanRecord(
            id="complete", host_id=host.id, host_name=host.display_name, kind="deep", paths=["/"],
            trigger="manual", status="running", started_at=datetime.now(UTC),
        ))
    assert len(ids) == 2
    for finding_id in ids:
        assert await defender.ignore(finding_id)

    complete = FOUND + SUMMARY + f"{MARK}1\n"
    parsed = mods.av.parse_scan_output(complete, MARK, ["/"], mods.four_hours)
    await defender._record_scan(host, "complete", "deep", parsed, complete, 0, {})

    async with session() as db:
        findings = (await db.scalars(select(df.FindingRecord))).all()
        assert {finding.id for finding in findings} == set(ids)
        assert all(finding.scan_id == "complete" and finding.status == "ignored" for finding in findings)
        assert all(finding.note is None for finding in findings)
    ctx.notify.send.assert_awaited_once()


@pytest.mark.parametrize("ending", ["", TIMEOUT + "\n"])
@pytest.mark.parametrize("readable", ["", "/tmp/lesbar.log: Test.Signature FOUND\n"])
def test_aborted_scan_counts_findings_with_unreadable_paths(mods, ending, readable):
    unreadable = "/tmp/datei\ufffd.log: Test.Signature FOUND\n"
    output = readable + unreadable + "Hinweis ohne Fund: FOUND\n" + ending
    result = mods.av.parse_scan_output(output, MARK, ["/tmp"], mods.four_hours)

    assert result.status == "infected"
    assert result.infected == (2 if readable else 1)
    assert result.findings == ([("/tmp/lesbar.log", "Test.Signature")] if readable else [])
    assert result.unreliable and result.paths_unsure
    hint = mods.defender._unreliable_hint(result)
    assert "nicht eindeutig lesbar" in hint
    assert result.aborted and result.ambiguous_output
    assert "abgebrochen" in hint
    assert ("Grund ist unbekannt" in hint) is (not ending)
    assert ("nach etwa 4 Stunden abgebrochen" in hint) is bool(ending)
    if result.findings:
        note = mods.defender._unsure_note(result)
        assert "nicht eindeutig lesbar" in note
        assert "abgebrochen" in note
        assert ("Grund ist unbekannt" in note) is (not ending)


def test_a_finished_scan_has_no_hint(mods):
    av, FOUR_HOURS = mods.av, mods.four_hours
    res = av.parse_scan_output(FOUND + SUMMARY + f"{MARK}1\n", MARK, ["/"], FOUR_HOURS)
    assert res.unreliable is False and res.hint is None


@pytest.mark.parametrize("ending, reason", [
    (TIMEOUT + "\n", None),
    ("", None),
    ("", "Die Verbindung zum Server ist abgebrochen."),
])
def test_an_abort_with_odd_lines_names_both_causes(mods, ending, reason):
    av, FOUR_HOURS = mods.av, mods.four_hours
    out = "/tmp/q\n/tmp/rest: Unix.Trojan.X FOUND\n" + ending
    res = av.parse_scan_output(out, MARK, ["/tmp"], FOUR_HOURS, abort_reason=reason)
    assert res.unreliable and res.aborted and res.ambiguous_output
    hint = mods.defender._unreliable_hint(res)
    note = mods.defender._unsure_note(res)
    assert "nicht eindeutig lesbar" in hint and "abgebrochen" in hint
    assert "nicht eindeutig lesbar" in note and "abgebrochen" in note and "nachsehen" in note
    if ending:
        assert "nach etwa 4 Stunden abgebrochen" in hint
        assert "Zeitüberschreitung" in hint and "Zeitüberschreitung" in note
    else:
        expected = reason or "Der Grund ist unbekannt."
        assert expected in hint and expected in note
        assert "nach etwa" not in hint and "Zeitüberschreitung" not in note


def test_the_scan_hint_uses_the_abort_text(mods):
    av, defender, FOUR_HOURS = mods.av, mods.defender, mods.four_hours
    res = av.parse_scan_output(FOUND + TIMEOUT + "\n", MARK, ["/"], FOUR_HOURS)
    assert defender._unreliable_hint(res) == av.aborted_message(
        FOUR_HOURS, reason="Zeitüberschreitung auf dem Server.",
    )
    assert defender._unsure_note(res) == (
        f"{defender.ABORTED_NOTE} Grund: {av.timeout_message(FOUR_HOURS)} {defender._ABORT_PATH_HINT}"
    )


def test_the_scan_hint_keeps_the_capped_sentence_next_to_the_abort(mods):
    av, defender, FOUR_HOURS = mods.av, mods.defender, mods.four_hours
    res = av.parse_scan_output(FOUND + "Skipped files: 7\n", MARK, ["/"], FOUR_HOURS)
    hint = defender._unreliable_hint(res)
    assert "abgebrochen" in hint and "2000 von 2007" in hint


def test_without_an_abort_the_generic_hint_stays(mods):
    av, defender, FOUR_HOURS = mods.av, mods.defender, mods.four_hours
    out = f"/tmp/q\n/tmp/rest: Unix.Trojan.X FOUND\n{MARK}1\n"
    res = av.parse_scan_output(out, MARK, ["/tmp"], FOUR_HOURS)
    assert res.aborted is False and defender._unreliable_hint(res) == defender.UNRELIABLE_HINT


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["connect", "channel", "command"])
async def test_watch_start_failure_is_saved_without_changing_the_error(mods, scan_store, monkeypatch, failure):
    ctx, host, session = scan_store
    df = mods.defender
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr(df, "_now", lambda: now)
    text = "Der Server antwortet nicht."
    errors = {
        "connect": ssh.SshTimeout(text),
        "channel": asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, "Test"),
        "command": TimeoutError(),
    }
    ctx.exec = SimpleNamespace(
        read_access=lambda _host: nullcontext(), run=AsyncMock(side_effect=errors[failure]),
    )
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        scan.kind = "watch"
        scan.started_at = now
        db.add(df.ScanRecord(
            id="previous", host_id=host.id, host_name=host.name, kind="watch", paths=["/tmp"],
            trigger="schedule", status="clean", started_at=now - timedelta(hours=1),
        ))
    defender = df.Defender(ctx)
    parsed, output, minutes = await defender._scan_on_host(host, "scan", "watch", ["/tmp"], {})
    await defender._record_scan(host, "scan", "watch", parsed, output, minutes, {})
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        assert scan.start_failed is (failure != "command")
        if failure == "connect":
            assert scan.error == text
        elif failure == "channel":
            assert scan.error == df.SCAN_NOT_STARTED
        else:
            assert "Der Scan auf dem Server kann noch laufen." in scan.error
    restarted = df.Defender(ctx)
    assert await restarted._watch_minutes(host.id, "next", 10) == 62


@pytest.mark.parametrize("output", [
    "Scanned files: 1\nInfected files: 0\nTotal errors: 1\n"
    f"@@scan-fallback-0123456789abcdef\nSkipped files: 1\n{MARK}2\n",
    f"{MARK}2\n",
])
async def test_failed_watch_keeps_the_window_after_restart(mods, scan_store, monkeypatch, output):
    ctx, host, session = scan_store
    df = mods.defender
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr(df, "_now", lambda: now)
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        scan.kind = "watch"
        scan.started_at = now
        db.add(df.ScanRecord(
            id="previous", host_id=host.id, host_name=host.name, kind="watch", paths=["/tmp"],
            trigger="schedule", status="clean", started_at=now - timedelta(hours=1),
        ))

    result = mods.av.parse_scan_output(output, MARK, ["/tmp"])
    assert result.status == "error"
    await df.Defender(ctx)._record_scan(host, "scan", "watch", result, output, 62, {})
    assert await df.Defender(ctx)._watch_minutes(host.id, "next", 10) == 62


@pytest.mark.parametrize("mode", ["watch-standalone", "fallback", "fallback-after-finding"])
@pytest.mark.parametrize("skipped", [0, 1, 7])
async def test_watch_read_error_records_the_file_limit(mods, scan_store, mode, skipped):
    ctx, host, session = scan_store
    av, df = mods.av, mods.defender
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        scan.kind = "watch"

    has_finding = mode == "fallback-after-finding"
    first = "/tmp/match: Test.Signature FOUND\n" if has_finding else ""
    if mode != "watch-standalone":
        first += "@@scan-retry-0123456789abcdef\n"
        mode = "fallback"
    output = (
        f"{first}ERROR: Can't access file /tmp/readme\n"
        "Scanned files: 1999\nInfected files: 0\nTotal errors: 1\n"
        f"@@scan-{mode}-0123456789abcdef\nSkipped files: {skipped}\n{MARK}2\n"
    )
    parsed = av.parse_scan_output(output, MARK, ["/tmp"])
    await df.Defender(ctx)._record_scan(host, "scan", "watch", parsed, output, 12, {})

    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        assert scan.status == ("infected" if has_finding else "error")
        assert scan.watch_complete is False
        assert "Can't access file /tmp/readme" in scan.error
        assert scan.error.count("Wegen des Dateilimits") == bool(skipped)
        if skipped:
            assert f"{skipped} weitere" in scan.error and "ungeprüft" in scan.error
            assert av.SKIPPED_PREFIX not in scan.error


@pytest.mark.parametrize("outcome", ["failed", "invalid-batch", "replacement", "complete"])
async def test_watch_keeps_the_previous_batch_until_a_valid_replacement(mods, scan_store, outcome):
    ctx, host, session = scan_store
    av, df = mods.av, mods.defender
    previous_batch = "fedcba9876543210"
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        scan.kind = "watch"
        db.add(df.ScanRecord(
            id="previous", host_id=host.id, host_name=host.name, kind="watch", paths=["/tmp"],
            trigger="schedule", status="error", started_at=scan.started_at - timedelta(minutes=10),
            error=av.skipped_message(7), watch_complete=False, watch_batch=previous_batch,
        ))

    if outcome == "failed":
        output = ("Scanned files: 1999\nInfected files: 0\nTotal errors: 1\n"
                  f"@@scan-watch-standalone-0123456789abcdef\nSkipped files: 7\n{MARK}2\n")
    elif outcome in {"replacement", "invalid-batch"}:
        batch_size = 2000 if outcome == "replacement" else 1999
        output = ("Scanned files: 2000\nInfected files: 0\nSkipped files: 7\n"
                  f"@@scan-watch-batch-0123456789abcdef={batch_size}\n{MARK}0\n")
    else:
        output = f"Scanned files: 0\nInfected files: 0\n{MARK}0\n"
    parsed = av.parse_scan_output(output, MARK, ["/tmp"])
    await df.Defender(ctx)._record_scan(host, "scan", "watch", parsed, output, 12, {})

    restarted = df.Defender(ctx)
    assert await restarted._watch_batch(host.id) == (
        "0123456789abcdef" if outcome == "replacement" else previous_batch
    )
    async with session() as db:
        scan = await db.get(df.ScanRecord, "scan")
        assert scan.watch_batch == ("0123456789abcdef" if outcome == "replacement" else None)
        assert (await db.get(df.ScanRecord, "previous") is None) == (outcome == "replacement")
