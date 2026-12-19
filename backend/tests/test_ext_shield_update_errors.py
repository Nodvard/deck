"""Fehlgeschlagene Paketprüfungen bleiben von leeren und nicht unterstützten Ergebnissen getrennt."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import AsyncExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest
from nodvard_deck.core.scheduler import SchedulerService
from nodvard_sdk import Host

EXT_SRC = Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"


@pytest.fixture
def updates(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_SRC))
    from nodvard_deck_ext_shield import updates

    yield updates
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.fixture
async def updates_db(updates, db_session):
    from nodvard_deck.ext.context import DbHandle
    from nodvard_deck_ext_shield.models import Base, BaselineRecord, UpdateRunRecord

    async with db_session.bind.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[BaselineRecord.__table__, UpdateRunRecord.__table__])
    return DbHandle("shield", "ext_nexus_soc_")


ERRORS = [
    ("E: dpkg was interrupted, you must manually run 'sudo dpkg --configure -a'", "dpkg", "sudo dpkg --configure -a"),
    ("E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 123 (apt-get)", "locked", "warten"),
    ("E: Could not open lock file /var/lib/apt/lists/lock - open (13: Permission denied)", "permission", "Root-Rechte"),
    ("command timed out", "timeout", "erneut"),
]


@pytest.mark.parametrize("paused_at", ["connect_timeout", "check_deadline", "channel"])
@pytest.mark.parametrize("saved", [False, True])
async def test_hanging_ssh_setup_keeps_update_state_and_checks_other_hosts(
    updates, updates_db, monkeypatch, paused_at, saved,
):
    from nodvard_deck.core import ssh
    from nodvard_deck.ext.context import ExecHandle, _PermissionChecker
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "CHECK_TIMEOUT", 3)
    address = "127.0.0.1"
    hosts = [Host(id=f"h{i}", name=f"Server {i}", display_name=f"Server {i}", address=address) for i in (1, 2)]
    paused = asyncio.Event()
    stopped = asyncio.Event()
    resume = asyncio.Event()
    pool = ssh.SshPool()
    monkeypatch.setattr(ssh, "get_ssh_pool", lambda: pool)

    async def silent_peer(reader, writer):
        paused.set()
        try:
            await reader.read()
        finally:
            writer.close()
            stopped.set()

    class Peer(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return (username, password) == ("test", "test")

    class EchoShell(asyncssh.SSHServerSession):
        def connection_made(self, channel):
            self.channel = channel

        def shell_requested(self):
            return True

        def data_received(self, data, datatype):
            self.channel.write(data)

    class StallingPeer(Peer):
        stalling = False

        async def hold_channel(self):
            self.stalling = True
            paused.set()
            await resume.wait()
            raise asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, "Test beendet")

        def session_requested(self):
            return self.hold_channel() if shell_open else EchoShell()

        def connection_lost(self, exc):
            if self.stalling:
                stopped.set()

    async def packages(process):
        if process.command.startswith("__nd="):
            await process.stdin.read()
        process.stdout.write(b"@@pm\napt\n@@list\nrc list 0\n@@end\n")
        process.exit(0)

    async def resolve(host):
        target = ssh.ConnectionTarget(
            host_id=host.id, address=address, port=ports[host.id], username="test",
            kind="ssh_password", secret_value="test",
        )
        timeout = 0.3 if host.id == "h1" and paused_at == "connect_timeout" else 10
        return target, "cred", SimpleNamespace(ssh_connect_timeout_s=timeout)

    handle = ExecHandle(_PermissionChecker("shield", ["hosts.read", "hosts.execute"]), settings=None)
    monkeypatch.setattr(handle, "_resolve", resolve)
    ctx = SimpleNamespace(
        db=updates_db, exec=handle, ws=SimpleNamespace(broadcast=AsyncMock()),
        notify=SimpleNamespace(send=AsyncMock()), settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    center = patching.UpdateCenter(ctx, SimpleNamespace(target_hosts=AsyncMock(return_value=hosts)))
    old = {"manager": "apt", "count": 1, "packages": [{"name": "openssl"}], "checked_at": 123.0}
    if saved:
        await patching.save_baseline(ctx, "h1", "updates", old)
    key = asyncssh.generate_private_key("ssh-ed25519")
    shell_open = False
    async with AsyncExitStack() as listeners:
        working = await listeners.enter_async_context(asyncssh.listen(
            address, 0, server_host_keys=[key], server_factory=Peer, process_factory=packages, encoding=None,
        ))
        if paused_at == "channel":
            blocked = await listeners.enter_async_context(asyncssh.listen(
                address, 0, server_host_keys=[key], server_factory=StallingPeer, encoding=None,
            ))
            blocked_port = blocked.get_port()
        else:
            blocked = await listeners.enter_async_context(await asyncio.start_server(silent_peer, address, 0))
            blocked_port = blocked.sockets[0].getsockname()[1]
        ports = {"h1": blocked_port, "h2": working.get_port()}
        listeners.push_async_callback(pool.close_all)
        shell = None
        if paused_at == "channel":
            target, credential_id, _ = await resolve(hosts[0])
            shared = await pool.get(None, target, credential_id=credential_id)
            shell = await shared.create_process(encoding=None)
            shell_open = True

        service = SchedulerService()
        lines = []
        task = asyncio.create_task(service._await_handler("check", "run", center.scheduled_check, {}, "manual", lines))
        try:
            await asyncio.wait_for(paused.wait(), timeout=4)
            done, _ = await asyncio.wait({task}, timeout=5)
            assert task in done, "Die Update-Suche wartet nach ihrem Zeitlimit weiter auf SSH."
            status, code, error = task.result()
            assert (status, code) == ("failed", 1)
            state = await patching.load_baseline(ctx, "h1", "updates")
            assert state["error_kind"] == "timeout" and "Zeitüberschreitung" in state["error"]
            if paused_at == "connect_timeout":
                assert state["error"] == (
                    f"Server antwortet nicht (Zeitüberschreitung bei {address}:{blocked_port}). "
                    "Ist er eingeschaltet und im Netz?"
                )
            if shell is not None:
                shell.stdin.write(b"weiter\n")
                assert await asyncio.wait_for(shell.stdout.readline(), 1) == b"weiter\n"
                assert await pool.get(None, target, credential_id=credential_id) is shared
            else:
                assert ("h1", "cred") not in pool._connections
            await asyncio.wait_for(stopped.wait(), timeout=1)
            assert state["error"] in error and any(error in line for line in lines)
            assert state["error"] in ctx.notify.send.await_args.args[0].body
            if saved:
                assert {key: state[key] for key in old} == old
            else:
                assert state["checked_at"] is None
            other = await patching.load_baseline(ctx, "h2", "updates")
            assert other["error"] is None and other["manager"] == "apt"
            assert not center._checking and center._daily_running == 0
            assert not pool._dedicated
            assert all(not lock.locked() for lock in center._check_locks.values())
            assert all(not lock.locked() for lock in center._status_locks.values())
            assert all(not lock.locked() for lock in pool._locks.values())
            assert all(not lock.locked() for lock in pool._auth_locks.values())
        finally:
            resume.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await service.shutdown()


async def test_update_check_blocks_dispatch_after_total_deadline(updates, updates_db, monkeypatch):
    from nodvard_deck.ext.context import ExecHandle, _PermissionChecker
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "CHECK_TIMEOUT", 10)
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    channel = Mock(spec=asyncssh.SSHClientChannel)
    channel.get_encoding.return_value = (None, "strict")
    channel.get_read_datatypes.return_value = ()
    channel.get_write_datatypes.return_value = ()
    dispatched = []
    result = SimpleNamespace(exit_status=0, stdout=b"@@pm\napt\n@@list\nrc list 0\n@@end\n", stderr=b"")

    async def create_session(factory, command, **kwargs):
        nonlocal elapsed
        # Die Bestätigung läuft vor dem fälligen Timeout-Callback.
        elapsed = 11
        try:
            factory().connection_made(channel)
            dispatched.append(command)
        finally:
            elapsed = 0
        return channel, SimpleNamespace(wait=AsyncMock(return_value=result))

    async def connection(host, *, close_with):
        nonlocal elapsed
        elapsed = 8
        return SimpleNamespace(create_session=create_session)

    handle = ExecHandle(_PermissionChecker("shield", ["hosts.read", "hosts.execute"]), settings=None)
    monkeypatch.setattr(handle, "_connection", connection)
    ctx = SimpleNamespace(db=updates_db, exec=handle)
    host = Host(id="h1", name="Debian", display_name="Debian", address="192.0.2.1")
    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host)

    assert not dispatched
    channel.abort.assert_called_once_with()
    assert state["error_kind"] == "timeout"


async def test_docker_probe_reuses_the_package_connection(updates, updates_db, monkeypatch):
    from nodvard_deck.core import ssh
    from nodvard_deck.ext.context import ExecHandle, _PermissionChecker
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "CHECK_TIMEOUT", 6)
    monkeypatch.setattr(patching.socket, "gethostname", lambda: "deck")
    address = "127.0.0.1"
    host = Host(id="h1", name="Testserver", display_name="Testserver", address=address)
    pool = ssh.SshPool()
    monkeypatch.setattr(ssh, "get_ssh_pool", lambda: pool)
    connections = []
    commands = []

    class Peer(asyncssh.SSHServer):
        def connection_made(self, conn):
            self.conn = conn
            connections.append(conn)

        async def begin_auth(self, username):
            if len(connections) > 1:
                await self.conn.wait_closed()
            return False

    async def serve(process):
        command = process.command
        if command.startswith("__nd="):
            command = (await process.stdin.read()).decode()
        if "@@pm" in command:
            commands.append("packages")
            process.stdout.write(b"@@pm\napt\n@@list\n|docker-ce/stable 2 amd64 [upgradable from: 1]\nrc list 0\n@@end\n")
        elif "docker inspect" in command:
            commands.append("docker")
            process.stdout.write(b"@@own\n")
        process.exit(0)

    async with AsyncExitStack() as listeners:
        server = await listeners.enter_async_context(asyncssh.listen(
            address, 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
            server_factory=Peer, process_factory=serve, encoding=None,
        ))
        listeners.push_async_callback(pool.close_all)

        async def resolve(host):
            target = ssh.ConnectionTarget(
                host_id=host.id, address=address, port=server.get_port(), username="test",
                kind="ssh_password", secret_value="test",
            )
            return target, "cred", SimpleNamespace(ssh_connect_timeout_s=3)

        handle = ExecHandle(_PermissionChecker("shield", ["hosts.read", "hosts.execute"]), settings=None)
        monkeypatch.setattr(handle, "_resolve", resolve)
        ctx = SimpleNamespace(db=updates_db, exec=handle)
        state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host)

        assert commands[:1] == ["packages"]
        assert state["error"] is None
        assert state["deck_host"] is True and state["docker_packages"]["all"] == ["docker-ce"]
        assert await patching.load_baseline(ctx, host.id, "updates") == state
        assert commands == ["packages", "docker"] and len(connections) == 1
        await asyncio.wait_for(connections[0].wait_closed(), 1)
        assert not pool._dedicated and not pool._connections


@pytest.mark.parametrize("paused_at", ["packages", "dashboard"])
async def test_paused_server_finishes_the_update_check_job(updates, updates_db, monkeypatch, paused_at):
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "CHECK_TIMEOUT", 0.05)
    monkeypatch.setattr(patching, "PROBE_TIMEOUT_S", 0.01)
    host = Host(id="h1", name="Debian 12", display_name="Debian 12", address="192.0.2.1")
    paused = asyncio.Event()
    resume = asyncio.Event()
    calls = []

    async def run(host, command, *, timeout_s, **kwargs):
        calls.append(command)
        if paused_at == "packages" or len(calls) == 2:
            paused.set()
            await asyncio.wait_for(resume.wait(), timeout=timeout_s)
        return SimpleNamespace(
            stdout="@@pm\napt\n@@list\n|docker-ce/stable 2 amd64 [upgradable from: 1]\nrc list 0\n@@end\n",
            stderr="", exit_code=0,
        )

    ctx = SimpleNamespace(
        db=updates_db, exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=run),
        ws=SimpleNamespace(broadcast=AsyncMock()), notify=SimpleNamespace(send=AsyncMock()),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    center = patching.UpdateCenter(ctx, SimpleNamespace(target_hosts=AsyncMock(return_value=[host])))
    lock = center._check_locks.setdefault(host.id, asyncio.Lock())
    service = SchedulerService()
    lines = []
    task = asyncio.create_task(service._await_handler(
        "check", "run", center.scheduled_check, {}, "manual", lines,
    ))
    try:
        await asyncio.wait_for(paused.wait(), timeout=2)
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done, "Die Update-Suche wartet nach ihrem Zeitlimit weiter auf den Server."
        status, code, error = task.result()
        assert status == "failed" and code == 1
        assert host.name in error and "Zeitüberschreitung" in error
        assert "nicht geantwortet" in error
        assert any(error in line for line in lines)
        state = await patching.load_baseline(ctx, host.id, "updates")
        assert state["error_kind"] == "timeout" and state["checked_at"] is None
        assert state["error"] in ctx.notify.send.await_args.args[0].body
        assert not center._checking and not lock.locked()
        assert center._daily_running == 0
        assert len(calls) == (1 if paused_at == "packages" else 2)
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
        await service.shutdown()


async def test_dashboard_timeout_keeps_the_last_package_state(updates, updates_db, monkeypatch):
    from nodvard_deck_ext_shield import patching

    host = Host(id="h1", name="Testserver", display_name="Testserver", address="192.0.2.1")
    response = SimpleNamespace(
        stdout="@@pm\napt\n@@list\n|docker-ce/stable 2 amd64 [upgradable from: 1]\nrc list 0\n@@end\n",
        stderr="", exit_code=0,
    )
    run = AsyncMock(side_effect=[response, TimeoutError()])
    ctx = SimpleNamespace(db=updates_db, exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=run))
    old = {"manager": "apt", "count": 1, "packages": [{"name": "openssl"}], "checked_at": 123.0}
    await patching.save_baseline(ctx, host.id, "updates", old)
    monkeypatch.setattr(patching.socket, "gethostname", lambda: "deck")

    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host)

    assert run.await_count == 2 and run.await_args.kwargs["timeout_s"] == patching.PROBE_TIMEOUT_S
    assert state == {
        **old, "error": updates.STATUS_ERRORS["timeout"], "error_kind": "timeout", "unsupported": False,
        "attempted_at": state["attempted_at"],
    }
    assert state["attempted_at"] > old["checked_at"]
    assert await patching.load_baseline(ctx, host.id, "updates") == state


async def test_auto_update_keeps_checking_other_servers_after_a_dashboard_timeout(updates, updates_db, monkeypatch):
    from nodvard_deck_ext_shield import patching

    hosts = [Host(id=f"h{i}", name=f"Server {i}", display_name=f"Server {i}", address=f"192.0.2.{i}") for i in (1, 2)]
    checks = []

    async def run(host, command, **kwargs):
        if "@@pm" in command:
            checks.append(host.id)
            packages = "|docker-ce/stable 2 amd64 [upgradable from: 1]\n" if host.id == "h1" else ""
            output = f"@@pm\napt\n@@list\n{packages}rc list 0\n@@end\n"
            return SimpleNamespace(stdout=output, stderr="", exit_code=0)
        assert "docker inspect" in command
        if host.id == "h1":
            raise TimeoutError()
        return SimpleNamespace(stdout="@@other\n", stderr="", exit_code=0)

    ctx = SimpleNamespace(
        db=updates_db, exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=run),
        notify=SimpleNamespace(send=AsyncMock()),
        settings=SimpleNamespace(get=AsyncMock(return_value={"auto_updates_enabled": True, "auto_updates_mode": "all"})),
    )
    monkeypatch.setattr(patching.socket, "gethostname", lambda: "deck")
    center = patching.UpdateCenter(ctx, SimpleNamespace(target_hosts=AsyncMock(return_value=hosts)))

    assert await center.auto_update() == {"hosts": 2, "failed": 1}
    assert checks == ["h2", "h1"]
    assert (await patching.load_baseline(ctx, "h1", "updates"))["error_kind"] == "timeout"
    assert (await patching.load_baseline(ctx, "h2", "updates"))["checked_at"] is not None
    body = ctx.notify.send.await_args.args[0].body
    assert "Server 1: Prüfung fehlgeschlagen" in body and "Server 2: aktuell" in body


@pytest.mark.parametrize("failure", ["ssh", "connection", "channel", "timeout", "permission", "unexpected", "storage"])
async def test_update_check_hides_foreign_errors(updates, updates_db, monkeypatch, caplog, failure):
    import asyncssh
    from nodvard_deck.core.ssh import SshError
    from nodvard_deck_ext_shield import patching

    text = "Traceback\nServertext mit Zugangsdaten"
    errors = {
        "ssh": SshError(text), "connection": ConnectionError(text),
        "channel": asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, text),
        "timeout": TimeoutError(text), "permission": PermissionError(text),
        "unexpected": RuntimeError(text), "storage": RuntimeError(text),
    }
    host = Host(id="h1", name="Testserver", display_name="Testserver", address="192.0.2.1")
    ctx = SimpleNamespace(
        db=updates_db,
        exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(side_effect=errors[failure])),
        ws=SimpleNamespace(broadcast=AsyncMock()), notify=SimpleNamespace(send=AsyncMock()),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    if failure == "storage":
        monkeypatch.setattr(patching, "_load_update_state", AsyncMock(side_effect=errors[failure]))
    center = patching.UpdateCenter(ctx, SimpleNamespace(target_hosts=AsyncMock(return_value=[host])))
    service = SchedulerService()
    lines = []
    try:
        status, code, error = await service._await_handler(
            "check", "run", center.scheduled_check, {}, "manual", lines,
        )
        assert (status, code) == ("failed", 1)
        assert "erneut" in error
        assert "Traceback" not in "\n".join([error, *lines, caplog.text])
        assert "Servertext" not in "\n".join([error, *lines, caplog.text, ctx.notify.send.await_args.args[0].body])
        assert "host=h1" in caplog.text and "run_id=run" in caplog.text
        assert f"type={type(errors[failure]).__name__}" in caplog.text
        if failure != "storage":
            state = await patching.load_baseline(ctx, host.id, "updates")
            assert "Servertext" not in state["error"] and "Traceback" not in state["error"]
    finally:
        await service.shutdown()


@pytest.mark.parametrize("saved", [
    {"error": "Alter Verbindungsfehler", "attempted_at": 123.0},
    {"manager": "apt", "count": 2, "checked_at": 123.0},
    {"manager": "apt", "count": 0, "checked_at": 123.0},
])
async def test_skipped_server_does_not_fail_the_current_job(updates, updates_db, saved):
    from nodvard_deck_ext_shield import patching

    hosts = [Host(id=f"h{i}", name=f"Server {i}", display_name=f"Server {i}", address=f"192.0.2.{i}") for i in (1, 2)]
    response = SimpleNamespace(stdout="@@pm\napt\n@@list\nrc list 0\n@@end\n", stderr="", exit_code=0)
    ctx = SimpleNamespace(
        db=updates_db, exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(return_value=response)),
        ws=SimpleNamespace(broadcast=AsyncMock()), notify=SimpleNamespace(send=AsyncMock()),
        settings=SimpleNamespace(get=AsyncMock(return_value={})),
    )
    center = patching.UpdateCenter(ctx, SimpleNamespace(target_hosts=AsyncMock(return_value=hosts)))
    center._checking.add(hosts[1].id)
    await patching.save_baseline(ctx, hosts[1].id, "updates", saved)
    service = SchedulerService()
    try:
        assert await service._await_handler("check", "run", center.scheduled_check, {}, "schedule", []) == (
            "succeeded", 0, None,
        )
        ctx.exec.run.assert_awaited_once()
        assert ctx.exec.run.await_args.args[0].id == hosts[0].id
        body = ctx.notify.send.await_args.args[0].body
        assert "Server 2" in body and "gespeicherter Stand" in body and "in diesem Lauf nicht geprüft" in body
        assert await patching.load_baseline(ctx, hosts[1].id, "updates") == saved
    finally:
        await service.shutdown()


@pytest.mark.parametrize(("output", "step"), [
    ("", "Paketmanager erkennen"),
    ("@@pm\napt\n@@list\n|E: Paketliste kaputt\nrc list 0\n@@end\n", "Paketliste lesen"),
    ("@@pm\napt\n@@refresh\nrc refresh 1\n@@end\n", "Paketlisten neu laden"),
    ("@@pm\napt\n@@list\n|rc list 0\n@@end\n", "Paketliste lesen"),
    ("@@pm\napt\n@@list\nrc list 0\n", "Ergebnis abschließen"),
    ("@@pm\napt\n@@list\nrc list 0\n@@list\n", "Paketliste lesen"),
    ("@@pm\napt\n@@list\nrc list 0\n@@phasing\n", "APT-Probeläufe ausführen"),
    ("@@pm\napt\n@@list\nrc list 0\n@@phasing\nrc inst 0\n", "APT-Probeläufe ausführen"),
    ("@@pm\ndnf\n@@list\nrc list 100\n@@end\n", "Paketliste auswerten"),
    ("\x1b]3008;type=command\x07@@pm\napt\n@@list\nrc list 1\n@@end\n", "Paketliste lesen"),
])
def test_detection_step_reads_status_protocol(updates, output, step):
    assert updates.detection_step(output) == step


@pytest.mark.parametrize(("line", "kind", "step"), ERRORS)
@pytest.mark.parametrize("section", [None, "list", "refresh", "phasing"])
def test_package_failures_have_a_reason_and_next_step(updates, line, kind, step, section):
    output = line
    if section is not None:
        sections = "@@list\n" if section == "list" else f"@@list\n@@{section}\n"
        output = f"@@pm\napt\n{sections}{line}\n@@end\n"
    status = updates.parse_status(output)
    assert status.error and status.error_kind == kind
    assert step in status.error
    assert status.unsupported is False
    assert status.as_dict()["error_kind"] == kind


@pytest.mark.parametrize("output", ["", "unbekannte Ausgabe", "@@pm\n", "@@pm\napt\n@@list\n", "@@pm\nother\n@@end\n",
                                         "@@pm\nnone\n", "@@pm\napt\n@@end\n"])
def test_incomplete_detection_is_an_error(updates, output):
    status = updates.parse_status(output)
    assert status.error_kind == "detection" and status.error
    assert "erneut" in status.error
    assert status.unsupported is False


def test_only_completed_explicit_none_is_unsupported(updates):
    status = updates.parse_status("@@pm\nnone\n@@end\n")
    assert status.unsupported and status.manager is None and status.error_kind is None
    assert updates.parse_status("@@pm\nnone\n@@end\n", exit_code=1).unsupported is False


@pytest.mark.parametrize(("manager", "code", "failed"), [("apt", 0, False), ("apt", 100, True), ("dnf", 0, False),
                                                              ("dnf", 100, False), ("dnf", 1, True), ("apk", 1, True)])
def test_list_exit_codes_are_checked_per_manager(updates, manager, code, failed):
    status = updates.parse_status(f"@@pm\n{manager}\n@@list\nrc list {code}\n@@end\n")
    assert bool(status.error) is failed
    assert not status.unsupported


def _run_package_shell(tmp_path, command, scripts):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("braucht eine POSIX-Shell")
    tools = ("awk", "sed", "tail", "cut", "cat", "uname", "ls")
    preamble = "".join(f'export REAL_{tool}="$(command -v {tool})"; ' for tool in tools)
    wrappers = {tool: f'exec "$REAL_{tool}" "$@"' for tool in tools}
    for name, body in (wrappers | scripts).items():
        if body is not None:
            path = tmp_path / name
            path.write_bytes(f"#!/bin/sh\n{body}\n".encode())
            path.chmod(0o755)
    return subprocess.run(
        [shell, "-s"], cwd=tmp_path, input=(preamble + 'export PATH="$PWD"; ' + command + "\n").encode(),
        capture_output=True, timeout=15, check=False,
    )


@pytest.mark.parametrize(("manager", "scripts"), [
    ("apt", {"apt-get": "exit 0", "apt": "echo 'openssl/stable-security 3 amd64'"}),
    ("dnf", {"dnf": "if [ \"$2\" = check-update ]; then echo 'openssl.x86_64 3 updates'; exit 100; fi"}),
    ("apk", {"apk": "echo 'openssl-2-r0 < 3-r0'"}),
])
@pytest.mark.parametrize("awk", [None, "echo '|Teil der Ausgabe'; exit 2"], ids=["missing", "partial"])
async def test_list_filter_failure_keeps_the_last_success(updates, tmp_path, monkeypatch, manager, scripts, awk):
    from nodvard_deck_ext_shield import patching

    old = {"manager": manager, "count": 1, "packages": [{"name": "openssl"}], "checked_at": 123.0}
    monkeypatch.setattr(patching, "_load_update_state", AsyncMock(return_value=(old, None)))
    save = AsyncMock()
    monkeypatch.setattr(patching, "save_baseline", save)

    async def run(host, command, **kwargs):
        response = _run_package_shell(tmp_path, command, scripts | {"awk": awk})
        return SimpleNamespace(stdout=response.stdout.decode(), stderr=response.stderr.decode(), exit_code=response.returncode)

    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=run))
    host = SimpleNamespace(id="h1", name="web-1", display_name="Medienserver")
    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host, refresh=False)

    assert state["error_kind"] == "detection"
    assert state["error"].startswith("Server Medienserver, Schritt ")
    assert (state["count"], state["packages"], state["checked_at"]) == (1, old["packages"], 123.0)
    assert state["attempted_at"] > state["checked_at"]
    save.assert_awaited_once_with(ctx, "h1", "updates", state)


@pytest.mark.parametrize("stage", ["inst", "all", "refresh"])
def test_apt_status_rejects_failed_output_filters(updates, tmp_path, stage):
    from nodvard_deck_ext_shield.antivirus import HELPER_READ_VERSION, via_helper

    command = updates.status_command(refresh=stage == "refresh")
    refresh = updates.REFRESH_COMMAND
    wrapped = via_helper(["refresh-packages"], refresh, version=HELPER_READ_VERSION, required=False)
    command = command.replace(wrapped, f"({refresh})")
    match = ' -v failed=0 ' if stage == "refresh" else f" -v kind={stage} "
    response = _run_package_shell(tmp_path, command, {
        "apt-get": "echo 'Inst openssl'",
        "apt": "echo 'openssl/stable-security 3 amd64'; echo 'W: Failed to fetch https://repo.example/debian'",
        "awk": f'case " $* " in *"{match}"*) exit 2;; esac; exec "$REAL_awk" "$@"',
    })
    status = updates.parse_status(response.stdout.decode(), stderr=response.stderr.decode(), exit_code=response.returncode)

    assert status.error_kind == "detection"


def test_helper_refresh_rejects_a_failed_filter(tmp_path):
    helper = EXT_SRC.parent / "root-helper" / "shield-root.sh"
    source = helper.read_text(encoding="utf-8")
    refresh = source[source.index("refresh_packages() {"):].split("\n}\n", 1)[0] + "\n}"
    response = _run_package_shell(tmp_path, f"{refresh}\nrefresh_packages", {
        "apt-get": "echo 'W: Failed to fetch https://repo.example/debian'",
        "awk": "echo 'Teil der Ausgabe'; exit 2",
    })
    assert response.returncode != 0
    assert not response.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize(("line", "kind", "step"), ERRORS)
def test_real_status_command_preserves_package_errors(updates, tmp_path, line, kind, step):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "apt-get": "exit 0",
        "apt": f"printf '%s\\n' {shlex.quote(line)} >&2; exit 100",
    }.items():
        script = bindir / name
        script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:/usr/bin:/bin"}
    result = subprocess.run(["sh", "-c", updates.status_command(refresh=False)], capture_output=True, text=True,
                            env=env, timeout=15, check=True)
    status = updates.parse_status(result.stdout, exit_code=result.returncode)
    assert status.error_kind == kind and step in status.error
    assert "rc list 100" in result.stdout


@pytest.mark.parametrize(("failure", "kind", "step"), [(TimeoutError(), "timeout", "erneut"),
                                                            (PermissionError("denied"), "permission", "Root-Rechte")])
@pytest.mark.parametrize("old", [None, {"manager": "apt", "count": 2, "packages": [], "checked_at": 123.0}])
async def test_check_host_keeps_last_success_but_records_failure(updates, updates_db, failure, kind, step, old):
    from nodvard_deck_ext_shield import patching

    ctx = SimpleNamespace(
        db=updates_db, exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(side_effect=failure)),
    )
    center = patching.UpdateCenter(ctx, SimpleNamespace())
    host = SimpleNamespace(id="h1")
    if old is not None:
        await patching.save_baseline(ctx, host.id, "updates", old)
    state = await center.check_host(host)
    ctx.exec.run.assert_awaited_once_with(
        host, updates.status_command(refresh=True), timeout_s=patching.CHECK_TIMEOUT, terminal_controls=True,
    )
    assert state["error_kind"] == kind and step in state["error"]
    assert state["attempted_at"] and state["checked_at"] == (old["checked_at"] if old else None)
    assert not state.get("unsupported")
    if old:
        assert state["count"] == 2
    assert await patching.load_baseline(ctx, host.id, "updates") == state
    assert center._checking == set()


@pytest.mark.parametrize("list_code", ["", "rc list invalid\n", "rc list 0\nrc list 0\n"])
async def test_unverified_list_keeps_last_success(updates, monkeypatch, list_code):
    from nodvard_deck_ext_shield import patching

    old = {"manager": "apt", "count": 1, "packages": [{"name": "openssl"}], "checked_at": 123.0}
    monkeypatch.setattr(patching, "_load_update_state", AsyncMock(return_value=(old, None)))
    save = AsyncMock()
    monkeypatch.setattr(patching, "save_baseline", save)
    result = SimpleNamespace(stdout=f"@@pm\napt\n@@list\n{list_code}@@end\n", stderr="", exit_code=0)
    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(return_value=result)))
    host = SimpleNamespace(id="h1", display_name="Medienserver")

    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host, refresh=False)

    assert state["error_kind"] == "detection"
    assert state["error"].startswith("Server Medienserver, Schritt Paketliste lesen:")
    assert state["checked_at"] == old["checked_at"] and state["attempted_at"] > old["checked_at"]
    assert state["count"] == old["count"] and state["packages"] == old["packages"]
    save.assert_awaited_once_with(ctx, host.id, "updates", state)


@pytest.mark.parametrize(("output", "step"), [
    ("@@pm\napt\n", "Paketliste lesen"),
    ("@@pm\napt\n@@refresh\nrc refresh 1\n@@list\nrc list 0\n@@end\n", "Paketlisten neu laden"),
    ("@@pm\napt\n@@refresh\n", "Paketlisten neu laden"),
    ("@@pm\napt\n@@list\nrc list 1\n@@end\n", "Paketliste lesen"),
    ("@@pm\ndnf\n@@list\nrc list 100\n", "Ergebnis abschließen"),
    ("@@pm\napt\n@@list\n", "Paketliste lesen"),
])
async def test_incomplete_result_names_server_and_step(updates, monkeypatch, output, step):
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "_load_update_state", AsyncMock(return_value=({}, None)))
    save = AsyncMock()
    monkeypatch.setattr(patching, "save_baseline", save)
    result = SimpleNamespace(stdout=output, stderr="", exit_code=0)
    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(return_value=result)))
    host = SimpleNamespace(id="h1", name="web-1", display_name="Medienserver")
    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host, refresh=False)
    assert state["error"].startswith(f"Server Medienserver, Schritt {step}:")


async def test_refresh_lock_keeps_the_package_manager_diagnostic(updates, monkeypatch):
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "_load_update_state", AsyncMock(return_value=({}, None)))
    save = AsyncMock()
    monkeypatch.setattr(patching, "save_baseline", save)
    result = SimpleNamespace(
        stdout="@@pm\napt\n@@refresh\nE: Could not get lock /var/lib/apt/lists/lock\n"
               "rc refresh 100\n@@list\nrc list 0\n@@end\n",
        stderr="", exit_code=0,
    )
    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(return_value=result)))
    host = SimpleNamespace(id="h1", name="web-1", display_name="Medienserver")
    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host)
    assert state["error_kind"] == "locked"
    assert state["error"] == updates.STATUS_ERRORS["locked"]
    save.assert_awaited_once_with(ctx, "h1", "updates", state)


@pytest.mark.parametrize("exit_code", [124, 137])
def test_timeout_exit_code_is_not_an_empty_result(updates, exit_code):
    status = updates.parse_status("@@pm\napt\n@@list\n@@end\n", exit_code=exit_code)
    assert status.error_kind == "timeout" and not status.unsupported


@pytest.mark.parametrize(("line", "kind", "step"), ERRORS)
def test_known_failure_takes_priority_over_exit_code(updates, line, kind, step):
    status = updates.parse_status(f"@@pm\napt\n@@list\n{line}\n@@end\n", exit_code=100)
    assert status.error_kind == kind and step in status.error
    unsupported = updates.parse_status(f"@@pm\nnone\n@@list\n{line}\n@@end\n")
    assert unsupported.error_kind == kind and not unsupported.unsupported


@pytest.mark.parametrize("name", ["timeout", "python3-timeout", "superuser", "liberror-dpkg"])
def test_package_names_are_not_diagnostics(updates, name):
    status = updates.parse_status(f"@@pm\napt\n@@list\n{name}/stable 1.2 amd64 [upgradable from: 1.1]\n"
                                  f"rc list 0\n@@phasing\nrc inst 0\ninst {name}\nrc all 0\nall {name}\n@@end\n")
    assert status.error is None and status.error_kind is None
    assert len(status.packages) == 1


@pytest.mark.parametrize("mode", ["all", "security"])
async def test_plan_rechecks_failed_state_and_refuses_stale_packages(updates, monkeypatch, mode):
    from nodvard_deck_ext_shield import patching

    state = {"manager": "apt", "count": 2, "security_count": 2, "error": updates.STATUS_ERRORS["dpkg"], "packages": []}
    monkeypatch.setattr(patching, "load_baseline", AsyncMock(return_value=state))
    center = patching.UpdateCenter(SimpleNamespace(), SimpleNamespace())
    center.check_host = AsyncMock(return_value=state)
    host = SimpleNamespace(id="h1")
    with pytest.raises(ValueError, match="dpkg"):
        await center.plan(host, mode)
    center.check_host.assert_awaited_once_with(host, refresh=True)


@pytest.mark.parametrize(("line", "kind", "step"), ERRORS)
@pytest.mark.parametrize("old", [None, {"manager": "apt", "count": 2, "packages": [], "checked_at": 123.0}])
async def test_failed_command_never_becomes_a_successful_empty_check(updates, updates_db, line, kind, step, old):
    from nodvard_deck_ext_shield import patching

    result = SimpleNamespace(stdout=f"@@pm\napt\n@@list\n{line}\nrc list 100\n@@end\n", stderr="", exit_code=0)
    ctx = SimpleNamespace(
        db=updates_db, exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(return_value=result)),
    )
    host = SimpleNamespace(id="h1")
    if old is not None:
        await patching.save_baseline(ctx, host.id, "updates", old)
    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host)
    ctx.exec.run.assert_awaited_once_with(
        host, updates.status_command(refresh=True), timeout_s=patching.CHECK_TIMEOUT, terminal_controls=True,
    )
    assert state["error_kind"] == kind and step in state["error"]
    assert state["checked_at"] == (old["checked_at"] if old else None)
    assert state["attempted_at"] and not state.get("unsupported")
    assert await patching.load_baseline(ctx, host.id, "updates") == state


def test_successful_empty_list_remains_supported(updates):
    status = updates.parse_status("@@pm\napt\n@@list\nListing... Done\nrc list 0\n@@end\n")
    assert status.manager == "apt" and status.packages == []
    assert status.error is None and status.error_kind is None and not status.unsupported


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize(("line", "kind"), [("dpkg: error: failed to read package database", "dpkg"),
                                              ("open: Permission denied", "permission"),
                                              ("command timed out", "timeout"),
                                              ("E: Could not get lock /var/lib/dpkg/lock-frontend", "locked")])
@pytest.mark.parametrize("refresh", [False, True])
def test_real_command_keeps_refresh_and_trial_diagnostics(updates, tmp_path, line, kind, refresh):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "apt": "printf 'Listing... Done\\n'; exit 0",
        "apt-get": f"printf '%s\\n' {shlex.quote(line)} >&2; exit 2",
    }.items():
        script = bindir / name
        script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:/usr/bin:/bin"}
    command = updates.status_command(refresh=refresh)
    # Der Lesebefehl läuft unverändert; nur die privilegierte Hülle wird im Test durch den gleichen Befehl ersetzt.
    if refresh:
        from nodvard_deck_ext_shield.antivirus import HELPER_READ_VERSION, via_helper

        wrapped = via_helper(["refresh-packages"], updates.REFRESH_COMMAND, version=HELPER_READ_VERSION, required=False)
        command = command.replace(wrapped, f"sh -c {shlex.quote(updates.REFRESH_COMMAND)}")
    result = subprocess.run(["sh", "-c", command], capture_output=True, text=True, env=env, timeout=15, check=True)
    status = updates.parse_status(result.stdout, exit_code=result.returncode)
    assert line in result.stdout and status.error_kind == kind
    if refresh:
        assert "rc refresh 2" in result.stdout


@pytest.mark.parametrize("section", ["list", "refresh", "phasing"])
def test_inner_timeout_codes_are_not_empty_successes(updates, section):
    marker = "inst" if section == "phasing" else section
    sections = "@@list\n" if section == "list" else f"@@list\n@@{section}\n"
    status = updates.parse_status(f"@@pm\napt\n{sections}rc {marker} 124\n@@end\n")
    assert status.error_kind == "timeout"


def test_failed_refresh_without_diagnostic_is_still_a_failure(updates):
    status = updates.parse_status("@@pm\napt\n@@refresh\nrc refresh 1\n@@list\nrc list 0\n@@end\n")
    assert status.error_kind == "detection" and not status.unsupported


@pytest.mark.parametrize(("manager", "line", "package", "code"), [
    ("apt", "E: Failed to fetch https://mirror.example/debian/InRelease 503 Service Unavailable",
     "openssl/stable-security 3.0.14 amd64 [upgradable from: 3.0.13]", 100),
    ("dnf", "Error: Failed to download metadata for repo 'updates'", "openssl.x86_64 3.0.14 updates", 1),
    ("apk", "ERROR: https://mirror.example/alpine: temporary error", "openssl-3.0.13-r0 < 3.0.14-r0", 1),
])
def test_refresh_source_failure_keeps_a_readable_package_list(updates, manager, line, package, code):
    status = updates.parse_status(f"@@pm\n{manager}\n@@refresh\n{line}\nrc refresh {code}\n"
                                  f"@@list\n{package}\nrc list 0\n@@end\n")
    assert status.error is None and status.error_kind is None and not status.unsupported
    assert status.refresh_error == f"Nicht alle Paketquellen erreichbar: {line}"
    assert [(p.name, p.new_version) for p in status.packages] == [("openssl", "3.0.14" if manager != "apk" else "3.0.14-r0")]


@pytest.mark.parametrize("old", [None, {"manager": "apt", "count": 2, "packages": [], "checked_at": 123.0}])
@pytest.mark.parametrize("reason", ["503 Service Unavailable", "Connection timed out", "Resource temporarily unavailable"])
@pytest.mark.parametrize("section", ["refresh", "list"])
async def test_check_host_saves_new_packages_and_refresh_warning(updates, updates_db, old, reason, section):
    from nodvard_deck_ext_shield import patching

    warning = f"E: Failed to fetch https://mirror.example/debian/InRelease {reason}\n"
    refresh = warning if section == "refresh" else ""
    listing = warning if section == "list" else ""
    result = SimpleNamespace(stdout=f"@@pm\napt\n@@refresh\n{refresh}"
                             f"rc refresh {100 if refresh else 0}\n@@list\n{listing}"
                             "openssl/stable-security 3.0.14 amd64 [upgradable from: 3.0.13]\nrc list 0\n@@end\n",
                             stderr="", exit_code=0)
    ctx = SimpleNamespace(
        db=updates_db,
        exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(return_value=result)),
    )
    host = SimpleNamespace(id="h1")
    if old is not None:
        await patching.save_baseline(ctx, host.id, "updates", old)
    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host)
    ctx.exec.run.assert_awaited_once_with(
        host, updates.status_command(refresh=True), timeout_s=patching.CHECK_TIMEOUT, terminal_controls=True,
    )
    assert state["error"] is None and state["error_kind"] is None
    assert state["count"] == state["security_count"] == 1
    assert state["packages"][0]["name"] == "openssl" and state["packages"][0]["new_version"] == "3.0.14"
    assert "mirror.example" in state["refresh_error"]
    assert state["checked_at"] == state["attempted_at"] and state["checked_at"] != 123.0
    assert await patching.load_baseline(ctx, host.id, "updates") == state


def test_enterprise_refresh_failure_keeps_the_usable_partial_result(updates):
    status = updates.parse_status("@@pm\napt\n@@refresh\n"
                                  "E: Failed to fetch https://enterprise.proxmox.com/debian/pve/dists/bookworm/InRelease 401 Unauthorized\n"
                                  "rc refresh 100\n@@list\nrc list 0\n@@end\n")
    assert status.error is None and "Abo" in status.refresh_error


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine POSIX-Shell")
def test_successful_trial_package_summary_is_not_a_dpkg_error(updates, tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "apt": "printf 'Listing... Done\\n'; exit 0",
        "apt-get": "printf 'The following packages will be upgraded:\\n  dpkg liberror-perl\\nInst dpkg [1] (2)\\n'; exit 0",
    }.items():
        script = bindir / name
        script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
    result = subprocess.run(["sh", "-c", updates.status_command(refresh=False)], capture_output=True, text=True,
                            env={**os.environ, "PATH": f"{bindir}:/usr/bin:/bin"}, timeout=15, check=True)
    status = updates.parse_status(result.stdout)
    assert status.error is None and status.phasing == "checked"


@pytest.mark.parametrize(("manager", "line", "package", "code"), [
    ("apt", "E: Failed to fetch https://mirror.example/debian/InRelease", "openssl/stable 3.0.14 amd64", 0),
    ("apt", "W: Failed to fetch https://mirror.example/debian/InRelease", "openssl/stable 3.0.14 amd64", 0),
    ("dnf", "Error: Failed to download metadata for repo 'updates'", "openssl.x86_64 3.0.14 updates", 100),
    ("apk", "ERROR: https://mirror.example/alpine", "openssl-3.0.13-r0 < 3.0.14-r0", 0),
])
@pytest.mark.parametrize("reason", ["503 Service Unavailable", "Connection timed out", "Resource temporarily unavailable"])
@pytest.mark.parametrize("section", ["refresh", "list"])
def test_source_diagnostics_keep_successful_lists(updates, manager, line, package, code, reason, section):
    warning = f"{line} {reason}"
    refresh = f"{warning}\nrc refresh 1" if section == "refresh" else "rc refresh 0"
    listing = f"{warning}\n" if section == "list" else ""
    status = updates.parse_status(f"@@pm\n{manager}\n@@refresh\n{refresh}\n@@list\n{listing}{package}\n"
                                  f"rc list {code}\n@@end\n")
    assert status.error is None and status.error_kind is None
    assert len(status.packages) == 1 and status.packages[0].name == "openssl"
    assert status.refresh_error == f"Nicht alle Paketquellen erreichbar: {warning}"


@pytest.mark.parametrize("reason", ["Connection timed out", "Resource temporarily unavailable"])
@pytest.mark.parametrize("section", ["refresh", "list"])
def test_source_diagnostic_continuations_keep_successful_lists(updates, reason, section):
    warning = f"Err:1 https://mirror.example/debian bookworm InRelease\n  {reason}\n"
    refresh = warning if section == "refresh" else ""
    listing = warning if section == "list" else ""
    status = updates.parse_status(f"@@pm\napt\n@@refresh\n{refresh}rc refresh {100 if refresh else 0}\n"
                                  f"@@list\n{listing}openssl/stable 3.0.14 amd64\nrc list 0\n@@end\n")
    assert status.error is None and status.error_kind is None
    assert [p.name for p in status.packages] == ["openssl"]
    assert "mirror.example" in status.refresh_error


@pytest.mark.parametrize("line", ["E: Failed to fetch https://mirror.example/InRelease Connection timed out",
                                  "E: Failed to fetch https://mirror.example/InRelease Resource temporarily unavailable"])
def test_source_warning_does_not_hide_a_failed_list(updates, line):
    status = updates.parse_status(f"@@pm\napt\n@@list\n{line}\nrc list 100\n@@end\n")
    assert status.error_kind == "detection" and status.error


@pytest.mark.parametrize("line", ["dpkg: error: failed to read package database", "E: Sub-process /usr/bin/dpkg returned an error code (1)"])
def test_dpkg_diagnostics_remain_errors(updates, line):
    assert updates.status_error_kind(line) == "dpkg"


def test_failed_trial_package_summary_is_not_a_dpkg_error(updates):
    status = updates.parse_status("@@pm\napt\n@@list\nopenssl/stable 3.0.14 amd64\nrc list 0\n"
                                  "@@phasing\nrc inst 100\nThe following packages will be upgraded:\n  dpkg liberror-perl\n"
                                  "rc all 100\n  dpkg liberror-perl\n@@end\n")
    assert status.error is None and status.error_kind is None and status.phasing == "unavailable"
    assert [p.name for p in status.packages] == ["openssl"]


def test_enterprise_hit_does_not_hide_an_unexplained_refresh_failure(updates):
    status = updates.parse_status("@@pm\napt\n@@refresh\nHit:1 https://enterprise.proxmox.com/debian/pve bookworm InRelease\n"
                                  "rc refresh 100\n@@list\nrc list 0\n@@end\n")
    assert status.error_kind == "detection" and status.error and status.refresh_error is None


@pytest.mark.parametrize("section", ["refresh", "list"])
def test_source_warning_hides_url_credentials(updates, section):
    line = "E: Failed to fetch https://user:" "secret@mirror.example/debian/InRelease 503 Service Unavailable"
    output = (f"@@pm\napt\n@@refresh\n{line}\nrc refresh 100\n@@list\nrc list 0\n@@end\n" if section == "refresh"
              else f"@@pm\napt\n@@list\n{line}\nrc list 0\n@@end\n")
    status = updates.parse_status(output)
    assert status.error is None
    assert status.refresh_error == ("Nicht alle Paketquellen erreichbar: E: Failed to fetch "
                                    "https://mirror.example/debian/InRelease 503 Service Unavailable")
def test_status_ignores_osc_context_around_markers(updates):
    osc = "\x1b]3008;start=1;type=command;hostname=test\x1b\\"
    end = "\x1b]3008;end=1;exit=success\x07"
    status = updates.parse_status(
        f"{osc}@@pm{end}\napt\n{osc}@@list{end}\nopenssl/stable 3.0 amd64 [upgradable from: 2.9]\n"
        f"rc list 0\n@@phasing\nrc inst 0\nrc all 0\n@@end\n"
    )
    assert status.manager == "apt"
    assert [package.name for package in status.packages] == ["openssl"]


@pytest.mark.parametrize("prefix", [
    pytest.param(b"\x1b]3008;type=command\x07", id="osc-bel"),
    pytest.param(b"\x1b]3008;type=command\x1b\\", id="osc-esc-st"),
    pytest.param(b"\x1b]3008;type=command\xc2\x9c", id="osc-c1-st"),
    pytest.param(b"\xc2\x9d3008;type=command\xc2\x9c", id="utf8-c1-osc"),
    pytest.param(b"\xc2\x9b33m", id="utf8-c1-csi"),
    pytest.param(b"\x9d3008;type=command\x9c", id="raw-c1-osc"),
    pytest.param(b"\x9b33m", id="raw-c1-csi"),
    pytest.param(b"\x1b[0m", id="csi"),
    pytest.param(b"\x1b(B", id="charset-reset"),
    pytest.param(b"\x1bP1;2|Terminaldaten\x1b\\", id="dcs"),
    pytest.param("\x901;2|Terminal\u2028daten\x9c".encode(), id="utf8-c1-dcs"),
    pytest.param("\x901;2|Terminal\u2029daten\x9c".encode(), id="utf8-c1-dcs-paragraph"),
    pytest.param(b"\x901;2|Terminaldaten\x9c", id="raw-c1-dcs"),
])
def test_apt_list_and_trial_match_with_terminal_controls(updates, tmp_path, prefix):
    from nodvard_deck.core import ssh

    shell = shutil.which("sh")
    if not shell:
        pytest.skip("braucht eine POSIX-Shell")
    apt_get = tmp_path / "apt-get"
    line = prefix + b"Inst openssl [2.9] (3.0)"
    apt_get.write_bytes(b"#!/bin/sh\nprintf '%s\\n' '" + line + b"'\n")
    apt_get.chmod(0o755)
    script = (
        'export PATH="$PWD:/usr/bin:/bin"; [ "$(command -v apt-get)" = "$PWD/apt-get" ] || exit 1; '
        + updates.PHASING_COMMAND
    )
    result = subprocess.run(
        [shell, "-s"], cwd=tmp_path, input=script.encode(), capture_output=True, timeout=15, check=True,
    )
    assert not result.stderr
    stdout = (
        b"@@pm\napt\n@@list\n" + prefix
        + b"openssl/stable-security 3.0 amd64 [upgradable from: 2.9]\nrc list 0\n"
        + result.stdout + b"@@end\n"
    )
    process = SimpleNamespace(wait=AsyncMock(return_value=SimpleNamespace(exit_status=0, stdout=stdout, stderr=b"")))
    conn = SimpleNamespace(create_session=AsyncMock(return_value=(None, process)))
    code, output, stderr = asyncio.run(ssh.run(conn, "true", terminal_controls=True))
    status = updates.parse_status(output, stderr=stderr, exit_code=code)

    assert status.phasing == "checked"
    assert updates.security_names(status.as_dict()["packages"]) == ["openssl"]
    assert status.as_dict()["installable_security_count"] == 1
    assert "inst openssl\n" in output
    assert "all openssl\n" in output


@pytest.mark.parametrize("csi", [b"\xc2\x9b", b"\x9b"], ids=["utf8-c1", "raw-c1"])
async def test_apt_list_matches_trial_packages_with_c1_color(updates, csi):
    from nodvard_deck.core import ssh

    start = b"@@pm\napt\n@@list\n"
    details = b"/stable-security 3.0 amd64 [upgradable from: 2.9]\n"
    end = b"rc list 0\n@@phasing\nrc inst 0\ninst openssl\nrc all 0\nall openssl\n@@end\n"
    output = start + csi + b"33mopenssl" + csi + b"0m" + details + end
    process = SimpleNamespace(wait=AsyncMock(return_value=SimpleNamespace(exit_status=0, stdout=output, stderr=b"")))
    conn = SimpleNamespace(create_session=AsyncMock(return_value=(None, process)))

    _, stdout, _ = await ssh.run(conn, "true", terminal_controls=True)
    status = updates.parse_status(stdout)

    assert [package.name for package in status.packages] == ["openssl"]
    assert status.as_dict()["installable_security_count"] == 1


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"], ids=["line", "paragraph"])
def test_apt_list_preserves_package_name_after_dcs_with_unicode_line_separator(updates, separator):
    status = updates.parse_status(
        f"@@pm\napt\n@@list\n\x1bP1;2|Terminal{separator}daten\x1b\\"
        "openssl/stable-security 3.0 amd64 [upgradable from: 2.9]\nrc list 0\n"
        "@@phasing\nrc inst 0\ninst openssl\nrc all 0\nall openssl\n@@end\n"
    )

    assert [package.name for package in status.packages] == ["openssl"]
    assert status.as_dict()["installable_security_count"] == 1


@pytest.mark.parametrize(("stdout", "stderr"), [
    pytest.param("@@pm\napt\n@@list\nrc list 0\n", "@@end\n", id="end-only-on-stderr"),
    pytest.param(
        "@@pm\napt\n@@list\nrc list 0\n@@end\n"
        "@@pm\napt\n@@list\nopenssl/stable-security 3.0 amd64\nrc list 0\n@@end\n",
        "", id="two-status-blocks",
    ),
])
async def test_check_host_keeps_baseline_for_invalid_status(updates, monkeypatch, stdout, stderr):
    from nodvard_deck_ext_shield import patching

    old = {"manager": "apt", "packages": [{"name": "openssl", "security": True}], "checked_at": 1}
    monkeypatch.setattr(patching, "_load_update_state", AsyncMock(return_value=(old, None)))
    save = AsyncMock()
    monkeypatch.setattr(patching, "save_baseline", save)
    result = SimpleNamespace(stdout=stdout, stderr=stderr, exit_code=0)
    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host, **kwargs: nullcontext(), run=AsyncMock(return_value=result)))
    host = SimpleNamespace(id="h1", name="web-1", display_name="Medienserver")
    state = await patching.UpdateCenter(ctx, SimpleNamespace()).check_host(host)
    assert state["error_kind"] == "detection"
    assert state["error"].startswith("Server Medienserver, Schritt ")
    assert state["packages"] == old["packages"]
    assert state["checked_at"] == old["checked_at"]
    save.assert_awaited_once_with(ctx, "h1", "updates", state)


def test_status_ignores_list_marker_after_end(updates):
    status = updates.parse_status("@@pm\napt\n@@list\nopenssl/stable 3.0 amd64\nrc list 0\n@@end\n@@list\n")

    assert status.error_kind is None
    assert [package.name for package in status.packages] == ["openssl"]


@pytest.mark.parametrize(("tool", "line"), [
    ("apt-get", "@@end"),
    ("apt-get", "rc all 0"),
    ("apt", "@@list"),
    ("apt", "rc list 124"),
    ("apt-mark", "@@end"),
    ("refresh", "@@end"),
    ("refresh", "rc refresh 124"),
])
def test_subcommand_output_cannot_change_status_boundaries(updates, tmp_path, monkeypatch, tool, line):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("braucht eine POSIX-Shell")
    refresh = tool == "refresh"
    scripts = {
        "apt-get": "exit 2",
        "apt": "printf '%s\\n' 'openssl/stable-security 3.0 amd64'",
        "apt-mark": "exit 0",
        "dnf": "exit 0",
        "dpkg": "exit 1",
        "needs-restarting": "exit 1",
        "uname": "printf '%s\\n' '6.1.0-1-amd64'",
        "ls": "printf '%s\\n' '/boot/vmlinuz-6.1.0-2-amd64'",
    }
    print_line = f"printf '%s\\n' {shlex.quote(line)}; "
    if not refresh:
        scripts[tool] = print_line + scripts[tool]
    scripts["apt-get"] = 'case "$*" in *Always-Include-Phased-Updates*) ;; *) exit 0;; esac; ' + scripts["apt-get"]
    if refresh:
        monkeypatch.setattr(updates, "via_helper", lambda _args, command, **_kwargs: command)
        warning = "W: Failed to fetch https://mirror.example/debian/InRelease Connection timed out"
        scripts["apt-get"] = (
            f'if [ "$1" = update ]; then {print_line}printf "%s\\n" {shlex.quote(warning)}; exit 100; fi; '
            + scripts["apt-get"]
        )
    for name, body in scripts.items():
        path = tmp_path / name
        path.write_bytes(f"#!/bin/sh\n{body}\n".encode())
        path.chmod(0o755)
    command = 'export PATH="$PWD:/usr/bin:/bin"; ' + updates.status_command(refresh=refresh)
    result = subprocess.run([shell, "-s"], cwd=tmp_path, input=command.encode(), capture_output=True, timeout=15, check=True)
    stdout = result.stdout.decode()
    assert stdout.count(f"{line}\n") >= (2 if line.startswith("@@") else 1), result.stderr.decode()
    status = updates.parse_status(stdout, exit_code=result.returncode)

    assert status.error_kind is None
    assert status.reboot_required and status.latest_kernel == "6.1.0-2-amd64"
    assert status.phasing == "unavailable"
    assert [package.name for package in status.packages] == ["openssl"]
    if refresh:
        assert "mirror.example" in status.refresh_error


@pytest.mark.parametrize("preamble", ["@@end\n", "@@list\n@@end\n", "Loginbanner\n@@end\n"])
@pytest.mark.parametrize("warning", [
    "W: Failed to fetch https://mirror.example/debian/InRelease Connection timed out",
    "Err:1 https://mirror.example/debian bookworm InRelease\n  Connection timed out",
])
def test_status_preamble_cannot_reclassify_source_warning(updates, preamble, warning):
    status = updates.parse_status(
        f"{preamble}@@pm\napt\n@@refresh\n{warning}\nrc refresh 100\n"
        "@@list\nopenssl/stable 3.0 amd64\nrc list 0\n@@end\n"
    )

    assert status.error_kind is None
    assert "mirror.example" in status.refresh_error
    assert [package.name for package in status.packages] == ["openssl"]


@pytest.mark.parametrize(("trailing", "error_kind"), [
    ("@@pm\n@@end\n", None),
    ("@@pm\napt\n@@end\n", None),
    ("@@pm\napk\n@@list\n@@end\n", None),
    ("@@pm\napt\n@@list\nrc list 100\n@@end\n", None),
    ("@@pm\nunknown\n@@list\nrc list 0\n@@end\n", None),
    ("@@pm\napt\n@@list\nrc list 0\n", None),
    ("@@pm\napt\n@@list\nrc list 0\n@@end\n", "detection"),
    ("@@pm\ndnf\n@@list\nrc list 100\n@@end\n", "detection"),
    ("@@pm\nnone\n@@end\n", "detection"),
])
def test_only_another_complete_status_block_is_a_duplicate(updates, trailing, error_kind):
    status = updates.parse_status("@@pm\napt\n@@list\nopenssl/stable 3.0 amd64\nrc list 0\n@@end\n" + trailing)

    assert status.error_kind == error_kind
    assert [package.name for package in status.packages] == ([] if error_kind else ["openssl"])


def test_stderr_cannot_complete_status_protocol(updates):
    status = updates.parse_status("@@pm\napt\n@@list\nrc list 0\n", stderr="@@end\n")

    assert status.error_kind == "detection"


def test_stderr_still_supplies_package_diagnostics(updates):
    status = updates.parse_status("@@pm\napt\n@@list\nrc list 100\n@@end\n",
                                  stderr="E: Could not get lock /var/lib/dpkg/lock-frontend\n")

    assert status.error_kind == "locked"


@pytest.mark.parametrize("marker", ["@@pid=42", "@@rc=0"])
@pytest.mark.parametrize("osc", [
    pytest.param("\x1b]3008;start=1;type=command\x1b\\", id="esc-st"),
    pytest.param("\x1b]3008;start=1;type=command\x9c", id="c1-st"),
    pytest.param("\x9d3008;start=1;type=command\x9c", id="c1-osc"),
])
async def test_detached_update_ignores_osc_before_marker(updates, monkeypatch, marker, osc):
    from nodvard_deck_ext_shield import patching

    launch = "@@launch\n@@pid=42\n"
    status = "@@rc=0\n@@summary\n1 upgraded, 0 newly installed, 0 to remove\n@@tail\n"
    run = AsyncMock(side_effect=[
        SimpleNamespace(stdout=launch.replace(marker, osc + marker), stderr="", exit_code=0),
        SimpleNamespace(stdout=status.replace(marker, osc + marker), stderr="", exit_code=0),
    ])
    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host: nullcontext(), run=run))
    center = patching.UpdateCenter(ctx, SimpleNamespace())
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)

    result, _, rc = await center._run_detached(SimpleNamespace(id="h1"), "upd_0123456789abcdef", "true")

    assert result.ok and not result.timed_out, result.summary
    assert (result.upgraded, rc) == (1, 0)


async def test_detached_update_requires_completion_on_stdout(updates):
    from nodvard_deck_ext_shield import patching

    response = SimpleNamespace(stdout="", stderr="@@rc=0\n@@tail\n", exit_code=0)
    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host: nullcontext(), run=AsyncMock(return_value=response)))
    center = patching.UpdateCenter(ctx, SimpleNamespace())
    result, _, rc = await center._wait_detached(
        SimpleNamespace(id="h1"), "upd_0123456789abcdef", deadline=0, unknown_grace_s=0, unknown_summary="Unbekannt",
    )

    assert result.timed_out and not result.ok
    assert rc is None


async def test_failed_launch_uses_clean_diagnostics_without_stderr_protocol(updates):
    from nodvard_deck_ext_shield import patching

    response = SimpleNamespace(
        stdout="@@launch\n@@nopid\n",
        stderr="@@pid=42\n\x1b]3008;type=command\x07mkdir: Read-only file system\n", exit_code=1,
    )
    ctx = SimpleNamespace(exec=SimpleNamespace(run=AsyncMock(return_value=response)))
    center = patching.UpdateCenter(ctx, SimpleNamespace())
    center._wait_detached = AsyncMock()

    result, output, rc = await center._run_detached(SimpleNamespace(id="h1"), "upd_0123456789abcdef", "true")

    assert not result.ok and not result.timed_out
    assert result.summary == "Update-Lauf konnte nicht gestartet werden: mkdir: Read-only file system"
    assert "\x1b" not in output and rc == 1
    center._wait_detached.assert_not_awaited()


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("retry", [False, True])
async def test_poll_retries_clean_root_diagnostics(updates, stream, retry):
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.antivirus import NO_ROOT, NO_ROOT_MESSAGE

    response = SimpleNamespace(stdout="", stderr="", exit_code=1)
    setattr(response, stream, f"\x1b]3008;type=command\x07{NO_ROOT}\n")
    done = SimpleNamespace(stdout="@@rc=0\n@@tail\n", stderr="", exit_code=0)
    run = AsyncMock(side_effect=[response, done])
    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host: nullcontext(), run=run))
    center = patching.UpdateCenter(ctx, SimpleNamespace())

    result, output, rc = await center._wait_detached(
        SimpleNamespace(id="h1"), "upd_0123456789abcdef", deadline=time.monotonic() + 1,
        unknown_grace_s=0, unknown_summary="Unbekannt", interval_s=0, retry_permission=retry,
    )

    assert result.ok is retry and result.timed_out is not retry
    assert rc == (0 if retry else None)
    assert run.await_count == (2 if retry else 1)
    assert "\x1b" not in output
    if not retry:
        assert result.summary == NO_ROOT_MESSAGE
    assert all(call.kwargs["terminal_controls"] for call in run.await_args_list)


@pytest.mark.parametrize("marker", ["@@unknown", "@@lost"])
@pytest.mark.parametrize("interrupted", [False, True])
async def test_clean_poll_status_requires_confirmation(updates, monkeypatch, marker, interrupted):
    from nodvard_deck_ext_shield import patching

    status = f"\x1b]3008;type=command\x07{marker}\n@@tail\n"
    replies = [SimpleNamespace(stdout=status, stderr="", exit_code=0)]
    if interrupted:
        replies += [SimpleNamespace(stdout=status, stderr="", exit_code=-1), replies[0],
                    SimpleNamespace(stdout="@@rc=0\n@@tail\n", stderr="", exit_code=0)]
    else:
        replies.append(replies[0])
    run = AsyncMock(side_effect=replies)
    ctx = SimpleNamespace(exec=SimpleNamespace(read_access=lambda host: nullcontext(), run=run))
    center = patching.UpdateCenter(ctx, SimpleNamespace())
    monkeypatch.setattr(patching, "POLL_INTERVAL_S", 0)

    result, _, rc = await center._wait_detached(
        SimpleNamespace(id="h1"), "upd_0123456789abcdef", deadline=time.monotonic() + 1 if interrupted else 0,
        unknown_grace_s=0, unknown_summary="Unbekannt", interval_s=0, confirm_unknown=True, final_probe=True,
    )

    assert result.ok is interrupted and result.aborted is not interrupted
    assert not result.timed_out
    assert rc == (0 if interrupted else None)
    assert run.await_count == (4 if interrupted else 2)


def _alpine_status(warning: str, *, update_code: int) -> str:
    """Aufbau der Antwort wie von einem Alpine-Container, dessen Spiegelserver nicht antwortet."""
    return (
        f"@@pm\napk\n@@refresh\n|{warning}\nrc refresh {update_code}\n@@list\n|{warning}\n"
        "|Installed:                                Available:\nrc list 0\n@@phasing\n@@held\n@@pve\nno\n@@security\n"
        "@@reboot\nno\n@@kernel\n|6.8.0\n@@kernels\n@@uptime\n|33375.87\n@@unattended\nn/a\n@@end\n"
    )


@pytest.mark.parametrize(("warning", "update_code"), [
    # apk-tools 3.0.12 (Alpine 3.25)
    ("WARNING: updating and opening http://127.0.0.1:9/alpine/main/x86_64/APKINDEX.tar.gz: Connection refused", 1),
    # apk-tools 2.14.4 (Alpine 3.20)
    ("WARNING: updating and opening http://127.0.0.1:9/alpine/main: could not connect to server (check repositories file)", 2),
    ("WARNING: updating and opening http://mirror.invalid/alpine/main: DNS lookup error", 2),
    ("WARNING: updating and opening https://mirror.example/alpine/main: Operation timed out", 2),
    ("WARNING: opening from cache https://mirror.example/alpine/main: No such file or directory", 2),
])
def test_apk_refresh_failure_names_the_unreachable_source(updates, warning, update_code):
    """Meldet `apk update` einen Spiegelserver als WARNING, ist das ein Quellenfehler und kein unlesbares Ergebnis, bei dem
    es hieß, die Verbindung zum Server sei zu prüfen."""
    status = updates.parse_status(_alpine_status(warning, update_code=update_code))
    assert status.error is None and status.error_kind is None and not status.unsupported
    assert status.refresh_error == f"Nicht alle Paketquellen erreichbar: {warning}"
    assert status.manager == "apk"
