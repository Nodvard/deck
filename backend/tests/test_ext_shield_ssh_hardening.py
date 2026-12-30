import asyncio
import hashlib
import importlib
import re
import shutil
import sys
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import httpx
import pytest
import test_ext_shield_root_helper_ssh as root_helper_ssh
from fastapi import FastAPI
from nodvard_sdk import ActionRequest, Actor, Host, Risk
from shield_helper_kit import stubs
from shield_test_helpers import FakeActions, legacy_helper_only

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest"
helper_server = root_helper_ssh.server


class Session:
    username = "deck"
    public_key = KEY
    credential_id = "c1"
    key_credential_id = "c1"
    authorized = True
    managed = False
    root_keys = False
    two_factor = False

    def __init__(self):
        self.calls = []
        self.fail = None
        self.verify_key = AsyncMock(side_effect=self.verify)

    @property
    def key_public_key(self):
        return getattr(self, "selected_key", self.public_key)

    async def verify(self):
        self.calls.append("verify")
        if self.fail == "verify":
            raise ConnectionError("abgelehnt")

    async def run(self, cmd, *, terminal_controls=False):
        self.calls.append(cmd)
        op = cmd.split()[1]
        if self.fail == op:
            return SimpleNamespace(exit_code=1, stdout="", stderr="fehlgeschlagen")
        out = {"status": f"@@authorized={'yes' if self.authorized else 'no'}\n@@hardened=no\n" + ("@@managed=yes\n" if self.managed else "")
                         + ("@@root_keys=yes\n" if self.root_keys else "") + ("@@two_factor=yes\n" if self.two_factor else ""),
               "apply": "@@pending=yes", "confirm": "@@hardened=yes", "rollback": "@@rollback=yes",
               "off": "@@hardened=no", "add-key": "@@authorized=yes"}[op]
        return SimpleNamespace(exit_code=0, stdout=out, stderr="")


@pytest.fixture
def ssh_module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions/shield/src"))
    module = importlib.import_module("nodvard_deck_ext_shield.ssh_hardening")
    yield module
    for name in list(sys.modules):
        if name == "nodvard_deck_ext_shield" or name.startswith("nodvard_deck_ext_shield."):
            sys.modules.pop(name, None)


@pytest.fixture
def setup(monkeypatch, ssh_module):
    monkeypatch.setattr(ssh_module, "command", lambda op, user, *args: " ".join(["helper", op, user, *args]))
    session = Session()
    host = Host(id="h1", name="pi", display_name="Pi", address="10.0.0.1", os_family="linux", is_managed=True, has_credential=True)

    @asynccontextmanager
    async def connect(_host, **access):
        yield session

    ctx = SimpleNamespace(exec=SimpleNamespace(ssh_session=connect), hosts=SimpleNamespace(get=AsyncMock(return_value=host)),
                          audit=SimpleNamespace(log=AsyncMock()), api=SimpleNamespace(current_actor=lambda: Actor.user("u1", "nico")),
                          actions=FakeActions(propose=AsyncMock(return_value=SimpleNamespace(action_id="a1", status=SimpleNamespace(value="proposed")))))
    return ssh_module.SshHardening(ctx), session, ctx


def request(session, mode="on"):
    ssh = sys.modules["nodvard_deck_ext_shield.ssh_hardening"]
    fields = {"mode": mode, "username": session.username, "public_key": session.public_key, "token": "a" * 32}
    fields["command"] = ssh.build(fields)
    return ActionRequest(action_type=ssh.ACTION, host_ref="h1", payload=fields, risk=Risk.HIGH,
                         proposed_by=Actor.user("u1", "nico"), reason="SSH härten")


async def test_hardening_checks_then_reloads_then_opens_new_connection(setup):
    service, session, ctx = setup
    result = await service.execute(request(session))
    assert result.success
    assert [c.split()[1] if c != "verify" else c for c in session.calls] == ["status", "apply", "verify", "confirm"]
    ctx.audit.log.assert_awaited_once()
    assert ctx.audit.log.call_args.kwargs["outcome"] == "success"


@pytest.mark.parametrize("uid_check", [False, True])
@pytest.mark.parametrize("username", ["deck", "root"])
@pytest.mark.parametrize("mode", ["on", "off", "add-key"])
@pytest.mark.parametrize("change", [None, "command", "field"])
async def test_pending_hardening_survives_uid_check_changes(setup, ssh_module, monkeypatch, uid_check, username, mode, change):
    service, session, _ = setup
    av = ssh_module.av
    monkeypatch.setattr(ssh_module, "command", lambda op, user, *args: av.via_helper(
        ["ssh-hardening", op, user, *args], None, version=ssh_module.VERSION, helper_only=True,
    ))
    session.username = username
    with monkeypatch.context() as old:
        old.setattr(av, "_helper_only", partial(legacy_helper_only, uid_check=uid_check))
        req = request(session, mode)
    current = ssh_module.build(req.payload)
    assert req.payload["command"] != current
    if change == "command":
        req.payload["command"] += "; id"
    elif change == "field":
        req.payload["username"] = "someone"
    outputs = (["@@authorized=yes\n@@hardened=no", "@@pending=yes", "@@hardened=yes"] if mode == "on"
               else ["@@hardened=no" if mode == "off" else "@@authorized=yes"])
    session.run = AsyncMock(side_effect=[SimpleNamespace(exit_code=0, stdout=out, stderr="") for out in outputs])
    result = await service.execute(req)
    assert result.success == (change is None), result.error
    if change is None:
        assert current in [call.args[0] for call in session.run.await_args_list]
        assert req.payload["command"] not in [call.args[0] for call in session.run.await_args_list]
    else:
        session.run.assert_not_awaited()


async def test_hardening_without_systemd_is_rejected_before_proposal(setup, ssh_module):
    service, session, ctx = setup
    session.run = AsyncMock(return_value=SimpleNamespace(
        exit_code=0, stdout="@@authorized=yes\n@@hardened=no\n@@systemd=no\n", stderr="",
    ))
    app = FastAPI()
    for router in service.routers():
        app.include_router(router)
    url = "/defender/hosts/h1/ssh-hardening"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        state = await client.get(url)
        response = await client.post(url, json={"mode": "on"})

    assert state.json()["apply_blocked"] == ssh_module.NEEDS_SYSTEMD
    assert response.status_code == 400
    assert response.json()["detail"] == ssh_module.NEEDS_SYSTEMD
    ctx.actions.propose.assert_not_awaited()


@pytest.mark.parametrize(("markers", "unconfirmed"), [
    ("@@hardened=no\n@@reload=pending\n@@unconfirmed=yes\n", True),
    ("@@hardened=unknown\n", False),
])
@pytest.mark.parametrize("colored", [False, True])
async def test_unknown_state_keeps_rollback_available(setup, ssh_module, markers, unconfirmed, colored):
    _, session, _ = setup
    output = f"@@managed=yes\n{markers}"
    if colored:
        output = "\n".join(f"\x1b[32m{line}\x1b[0m" for line in output.splitlines())
    session.run = AsyncMock(return_value=SimpleNamespace(
        exit_code=0, stdout=output, stderr="",
    ))

    state = await ssh_module.inspect(session)

    assert state["hardened"] is None
    assert state["managed"] and state["unconfirmed"] is unconfirmed
    assert session.run.await_args.kwargs == {"terminal_controls": True}


@pytest.mark.parametrize("mode", ["on", "off"])
async def test_hardening_accepts_colored_helper_markers(setup, mode):
    service, session, _ = setup
    plain = session.run

    async def colored(cmd, *, terminal_controls=False):
        result = await plain(cmd)
        result.stdout = "\n".join(f"\x1b[32m{line}\x1b[0m" for line in result.stdout.splitlines())
        return result

    session.run = colored
    assert (await service.execute(request(session, mode))).success
    if mode == "on":
        session.verify_key.assert_awaited_once()


@pytest.mark.parametrize("mode", ["on", "off"])
async def test_restored_configuration_diagnostics_stay_in_container_log(setup, ssh_module, caplog, mode):
    service, session, ctx = setup
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        if cmd.split()[1] in ("off", "rollback"):
            return SimpleNamespace(exit_code=1, stdout="\x1b[32m@@restored=yes\x1b[0m\n@@reload=skipped\n",
                                   stderr="\x1b[31mBad configuration option\x1b[0m")
        return await plain(cmd)

    session.run = run
    if mode == "on":
        session.fail = "verify"
    result = await service.execute(request(session, mode))
    assert not result.success
    assert result.error == f"{ssh_module.RESTORED_NOT_RELOADED} {ssh_module.IN_LOG}"
    assert ctx.audit.log.call_args.kwargs["reason"] == result.error
    assert "Bad configuration option" in caplog.text


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("sh"), reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize("confirmed", [False, True])
async def test_failed_removal_warns_that_hardening_may_still_be_active(setup, helper_server, tmp_path, caplog, confirmed):
    service, session, ctx = setup
    run, conf, _, _ = helper_server
    assert run("add-key", *KEY.split()).returncode == 0

    async def run_helper(cmd, *, terminal_controls=False):
        parts = cmd.split()
        if parts[1] in ("off", "rollback"):
            (tmp_path / "invalid-without-conf").touch()
        result = run(parts[1], *parts[3:], user=parts[2])
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)

    session.run = run_helper
    if confirmed:
        assert (await service.execute(request(session))).success
        result = await service.execute(request(session, "off"))
        assert "Shield hat die Härtungsdatei wiederhergestellt" in result.error
        assert "original configuration failed validation" in caplog.text
    else:
        session.fail = "verify"
        result = await service.execute(request(session))
        assert "Die ursprüngliche SSH-Konfiguration wurde" in result.error
        assert "original configuration restored" in caplog.text
    assert not result.success
    assert "Die Härtung kann weiterhin aktiv sein" in result.error
    assert "SSH-Zustand prüfen" in result.error
    assert conf.exists() is confirmed
    assert ctx.audit.log.call_args.kwargs["reason"] == result.error


async def test_proposal_keeps_helper_diagnostics_in_container_log(setup, ssh_module, caplog):
    service, session, ctx = setup
    session.fail = "status"
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": "on"})

    assert response.status_code == 400
    assert response.json()["detail"] == f"{ssh_module.UNCONFIRMED} {ssh_module.IN_LOG}"
    assert "fehlgeschlagen" in caplog.text
    ctx.actions.propose.assert_not_awaited()


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("sh"), reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize("active", [False, True])
async def test_lxc_hardening_and_undo_with_colored_output(setup, helper_server, tmp_path, active):
    service, session, _ = setup
    run, conf, _, _ = helper_server
    session.username = "root"
    (tmp_path / "needs-runtime").touch()
    (tmp_path / "socket-active").touch()
    if active:
        (tmp_path / "service-active").touch()
    assert run("add-key", *KEY.split(), user="root").returncode == 0

    async def run_helper(cmd, *, terminal_controls=False):
        parts = cmd.split()
        done = run(parts[1], *parts[3:], user=parts[2])
        out = "\n".join(f"\x1b[32m{line}\x1b[0m" for line in done.stdout.splitlines())
        return SimpleNamespace(exit_code=done.returncode, stdout=out, stderr=done.stderr)

    session.run = run_helper
    assert (await service.execute(request(session))).success
    assert conf.exists()
    (tmp_path / "run/sshd").rmdir()
    assert (await service.execute(request(session, "off"))).success
    assert not conf.exists()


@pytest.mark.parametrize("failure", ["apply", "verify", "confirm"])
async def test_failure_uses_old_session_for_rollback(setup, failure):
    service, session, ctx = setup
    session.fail = failure
    result = await service.execute(request(session))
    assert not result.success
    assert "zurückgenommen" in result.error
    assert session.calls[-1] == "helper rollback deck " + "a" * 32
    assert ctx.audit.log.call_args.kwargs["outcome"] == "failure"


async def test_probe_error_is_logged_before_rollback(setup, caplog):
    service, session, _ = setup
    session.verify_key = AsyncMock(side_effect=ConnectionRefusedError("Verbindung abgewiesen"))
    result = await service.execute(request(session))
    assert not result.success and "zurückgenommen" in result.error
    assert "Verbindung abgewiesen" in caplog.text
    assert "Verbindung abgewiesen" not in result.error


async def test_unsafe_kill_mode_explains_rejection(setup):
    service, session, _ = setup
    original = session.run

    async def run(cmd, **kwargs):
        if " apply " in cmd:
            return SimpleNamespace(exit_code=1, stdout="@@unsafe-kill-mode=yes\n", stderr="")
        return await original(cmd, **kwargs)

    session.run = run
    result = await service.execute(request(session))
    assert not result.success and "KillMode" in result.error
    session.verify_key.assert_not_awaited()


async def test_failed_rollback_is_not_reported_as_success(setup):
    service, session, _ = setup
    session.verify_key = AsyncMock(side_effect=ConnectionError())
    session.fail = "rollback"
    result = await service.execute(request(session))
    assert not result.success
    assert "nicht bestätigt" in result.error


SOCKET_DOWN = ("Der SSH-Socket ist ausgefallen, SSH läuft gerade ohne ihn. Prüfe vor dem nächsten Neustart des Servers mit "
               "„systemctl is-enabled ssh.service“, ob SSH von selbst startet.")


@pytest.mark.parametrize("socket_down", [False, True])
async def test_removal_names_a_failed_socket(setup, socket_down):
    service, session, _ = setup
    out = "\x1b[32m@@socket=inactive\x1b[0m\n@@hardened=no\n" if socket_down else "@@hardened=no\n"
    session.run = AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=out, stderr=""))
    result = await service.execute(request(session, "off"))
    assert result.success
    assert result.detail["note"] == "Härtung zurücknehmen: erledigt." + (f" {SOCKET_DOWN}" if socket_down else "")


async def test_removal_names_a_kill_mode_that_is_still_changed(setup, ssh_module):
    service, session, _ = setup
    out = "@@kill-mode=process\n@@socket=inactive\n@@hardened=no\n"
    session.run = AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=out, stderr=""))
    result = await service.execute(request(session, "off"))
    assert result.success
    assert result.detail["note"] == f"Härtung zurücknehmen: erledigt. {SOCKET_DOWN} {ssh_module.KILL_MODE_LEFT}"


@pytest.mark.parametrize("restored", ["", "@@restored=yes\n@@reload=skipped\n"], ids=["unconfirmed", "restored"])
@pytest.mark.parametrize("mode", ["on", "off"])
async def test_failed_removal_names_a_kill_mode_that_is_still_changed(setup, ssh_module, mode, restored):
    service, session, _ = setup
    session.fail = "verify"
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        result = await plain(cmd)
        if cmd.split()[1] in ("off", "rollback"):
            result.exit_code, result.stdout = 1, f"@@kill-mode=process\n{restored}"
        return result

    session.run = run
    result = await service.execute(request(session, mode))
    assert not result.success
    assert result.error.endswith(f" {ssh_module.KILL_MODE_LEFT}")


@pytest.mark.parametrize(("failure", "source"), [("verify", "rollback"), ("confirm", "rollback"), ("apply", "apply")])
async def test_failed_hardening_names_a_failed_socket_after_the_rollback(setup, failure, source):
    """Scheitert schon das Härten, nimmt das Hilfsskript selbst zurück und meldet den Socket in dieser Ausgabe."""
    service, session, ctx = setup
    session.fail = failure
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        result = await plain(cmd)
        if cmd.split()[1] == source:
            result.stdout = f"@@socket=inactive\n{result.stdout}"
        return result

    session.run = run
    result = await service.execute(request(session))
    assert not result.success
    assert result.error == f"Die SSH-Härtung ist fehlgeschlagen und wurde zurückgenommen. {SOCKET_DOWN}"
    assert ctx.audit.log.call_args.kwargs["reason"] == result.error


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("sh"), reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize("lost", ["while hardening", "after hardening"])
async def test_socket_lost_on_the_server_is_named(setup, helper_server, tmp_path, lost):
    service, session, _ = setup
    run, conf, _, _ = helper_server
    assert run("add-key", *KEY.split()).returncode == 0
    for flag in ("socket-active", "socket-configured", "service-active", "recover-service"):
        (tmp_path / flag).touch()

    async def run_helper(cmd, *, terminal_controls=False):
        parts = cmd.split()
        done = run(parts[1], *parts[3:], user=parts[2])
        return SimpleNamespace(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)

    session.run = run_helper
    if lost == "while hardening":
        stubs(tmp_path, {"systemctl": f'''if [ "$1" = restart ] && [ ! -f '{tmp_path}/socket-failed' ]; then
    mv '{tmp_path}/socket-active' '{tmp_path}/socket-failed'
    exit 1
fi
''' + (tmp_path / "bin/systemctl").read_text()})
        result = await service.execute(request(session))
        assert result.error == f"Die SSH-Härtung ist fehlgeschlagen und wurde zurückgenommen. {SOCKET_DOWN}"
    else:
        assert (await service.execute(request(session))).success
        (tmp_path / "socket-active").unlink()
        (tmp_path / "socket-failed").touch()
        result = await service.execute(request(session, "off"))
        assert result.detail["note"] == f"Härtung zurücknehmen: erledigt. {SOCKET_DOWN}"
    assert not conf.exists()


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("sh"), reason="braucht eine POSIX-Shell")
async def test_confirmation_timeout_does_not_claim_rollback(setup, helper_server, monkeypatch):
    service, session, ctx = setup
    run, conf, _, _ = helper_server
    assert run("add-key", *KEY.split()).returncode == 0

    async def run_helper(cmd, *, terminal_controls=False):
        assert terminal_controls
        session.calls.append(cmd)
        parts = cmd.split()
        done = run(parts[1], *parts[3:])
        if parts[1] == "confirm":
            assert done.returncode == 0, done.stderr
            raise TimeoutError("Antwort fehlt")
        return SimpleNamespace(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)

    monkeypatch.setattr(session, "run", run_helper)
    result = await service.execute(request(session))
    assert not result.success
    assert conf.exists()
    assert session.calls[-1] == "helper rollback deck " + "a" * 32
    assert "nicht bestätigt" in result.error
    assert "SSH-Zustand prüfen" in result.error
    assert "zurückgenommen" not in result.error
    assert "60 Sekunden" not in result.error
    assert ctx.audit.log.call_args.kwargs["outcome"] == "failure"


@pytest.mark.parametrize("mode,marker", [("off", "off"), ("add-key", "add-key")])
async def test_separate_actions(setup, mode, marker):
    service, session, _ = setup
    assert (await service.execute(request(session, mode))).success
    assert len(session.calls) == 1 and session.calls[0].split()[1] == marker
    session.verify_key.assert_not_awaited()


@pytest.mark.parametrize("change", ["key", "user", "command", "authorized", "managed"])
async def test_stale_or_unprepared_access_never_applies(setup, change):
    service, session, _ = setup
    req = request(session)
    if change == "key": session.public_key = None
    if change == "user": session.username = "root"
    if change == "command": req.payload["command"] = "anything"
    if change == "authorized": session.authorized = False
    if change == "managed": session.managed = True
    assert not (await service.execute(req)).success
    assert not any(" apply " in cmd for cmd in session.calls)


@pytest.mark.parametrize("mode", ["on", "add-key"])
async def test_password_access_cannot_be_proposed(setup, mode):
    service, session, ctx = setup
    session.public_key = None
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": mode})
    assert response.status_code == 400
    assert "SSH-Schlüssel" in response.json()["detail"]
    ctx.actions.propose.assert_not_awaited()
    assert session.calls == []


async def test_root_warning_and_all_changes_use_gate(setup, ssh_module):
    service, session, ctx = setup
    session.username = "root"
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for mode in ("on", "add-key", "off"):
            response = await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": mode})
            assert response.status_code == 200
            req = ctx.actions.propose.call_args.args[0]
            assert req.risk == Risk.HIGH and req.action_type == ssh_module.ACTION
            if mode == "on": assert "prohibit-password" in req.reason
    assert all(" status " in cmd for cmd in session.calls)


@pytest.mark.parametrize("root_keys", [False, True])
async def test_root_keys_are_reported_and_named_in_approval(setup, ssh_module, root_keys):
    service, session, ctx = setup
    session.root_keys = root_keys
    assert (await ssh_module.inspect(session))["root_keys"] is root_keys
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": "on"})).status_code == 200
    assert (ssh_module.ROOT_KEYS_NOTE in ctx.actions.propose.call_args.args[0].reason) is root_keys


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("sh"), reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize("sudo", [False, True])
async def test_root_setup_installs_helper_for_status(ssh_module, tmp_path, monkeypatch, test_settings, sudo):
    from nodvard_deck.api.v1 import host_access
    from nodvard_deck.ext.root_helpers import RootHelperFile
    from nodvard_deck.services import host_setup
    from shield_helper_kit import helper_copy
    from test_host_setup_helpers import _helper_sandbox
    from test_host_setup_script import _run, _stub

    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path)
    _stub(bin_dir / "id", 'case "$1" in -u) echo 0;; -gn) echo root;; *) exit 0;; esac\n')
    _stub(bin_dir / "ssh-keygen", "exit 0\n")
    _stub(bin_dir / "install", f'''echo "install $*" >> "{log}"
if [ "$1" = -d ]; then for dest do :; done; mkdir -p "$dest"; exit 0; fi
for arg do src=$dest; dest=$arg; done
case "$dest" in
  "{helper_dir}"/*) cp "$src" "$dest"; /bin/chmod 755 "$dest";;
  *) exit 1;;
esac
''')
    source = helper_copy(tmp_path, path=f"{bin_dir}:/usr/bin:/bin", sdmark=tmp_path / "sd")
    text = source.read_text(encoding="ascii")
    helper = RootHelperFile(
        ext_id="shield", ext_name="Nodvard Shield", version=ssh_module.VERSION,
        install_path=str(helper_dir / "shield-root"), text=text,
        sha256=hashlib.sha256(text.encode("ascii")).hexdigest(), sudo_fallback=False,
    )
    source.unlink()
    build_script = host_setup.build_setup_script
    monkeypatch.setattr(host_setup, "build_setup_script", lambda *args, **kw: build_script(
        *args, **kw, helper_dir=str(helper_dir),
    ))
    monkeypatch.setattr(host_access, "root_helpers_for", lambda host: [helper])
    monkeypatch.setattr(host_access, "matching_requirements", lambda host: [])
    host = SimpleNamespace(id="h1", os_family="linux", name="pi")
    credential = SimpleNamespace(host_id="h1", username="root", kind="ssh_key", secret_id="s1")
    monkeypatch.setattr(host_access, "_load_host", AsyncMock(return_value=host))
    monkeypatch.setattr(host_access.vault, "load_keyring", lambda settings: None)
    key = asyncssh.generate_private_key("ssh-ed25519")
    monkeypatch.setattr(host_access.vault, "read_secret_plaintext", AsyncMock(
        return_value=key.export_private_key().decode(),
    ))
    prepared = await host_access.credential_setup(
        host_id="h1", credential_id="c1", request=SimpleNamespace(state=SimpleNamespace()),
        session=SimpleNamespace(get=AsyncMock(return_value=credential)), settings=test_settings, user=None,
        sudo=sudo, groups=[],
    )
    assert [item.ext_id for item in prepared.helpers] == ["shield"]
    assert not prepared.sudo and not prepared.full_sudo
    done = _run(prepared.one_liner, bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (helper_dir / "shield-root").read_text(encoding="ascii") == text
    report = host_setup.setup_report(done.stdout, user="root")
    assert report["helpers"] == ["shield"] and report["plain_rules"] == []
    assert not list(captured.iterdir())
    assert "visudo" not in log.read_text() and "/etc/sudoers.d/" not in log.read_text()
    monkeypatch.setattr(ssh_module.av, "HELPER", str(helper_dir / "shield-root"))
    monkeypatch.setattr(ssh_module.av, "HELPER_BUNDLED", (helper.version, helper.sha256))
    session = Session()
    session.username = "root"
    session.public_key = prepared.public_key.rsplit(" ", 1)[0]

    async def run(cmd, *, terminal_controls=False):
        result = _run(cmd, bin_dir)
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)

    session.run = run
    state = await ssh_module.inspect(session)
    assert state["root"] and state["authorized"] and state["has_key"]
    assert state["hardened"] is False and state["managed"] is False


@pytest.mark.parametrize("action_type", ["test.access", "shield.ssh_hardening"])
async def test_fingerprint_fields_come_from_action_spec(ssh_module, tmp_path, db_session, action_type):
    from test_ext_context import _build

    assert ssh_module.SPEC.fingerprint_exclude_fields == ["token", "command"]
    _, _, ctx = _build(tmp_path, permissions=["hosts.execute"])
    ctx.actions.register(ssh_module.SPEC.model_copy(update={"action_type": action_type}))
    statuses = []
    for number in range(4):
        payload = {"mode": "on", "username": "root", "token": f"{number:032x}", "command": f"true {number}"}
        req = ActionRequest(
            action_type=action_type, payload=payload, proposed_by=Actor.extension("test-ext"), reason="SSH härten",
        )
        decision = await ctx.actions.propose(req)
        statuses.append(decision.status.value)
        assert req.payload == payload
    assert statuses == ["proposed"] * 3 + ["denied"]
    assert decision.rule == "flap_limit"
    for field, value in (("mode", "off"), ("username", "deck")):
        decision = await ctx.actions.propose(ActionRequest(
            action_type=action_type, payload={**payload, field: value},
            proposed_by=Actor.extension("test-ext"), reason="SSH ändern",
        ))
        assert decision.status.value == "proposed"
    ctx.actions.register(ssh_module.SPEC.model_copy(update={
        "action_type": "test.full", "command_field": None, "fingerprint_exclude_fields": [],
    }))
    for number in range(4):
        decision = await ctx.actions.propose(ActionRequest(
            action_type="test.full", payload={**payload, "token": str(number)},
            proposed_by=Actor.extension("test-ext"), reason="Zugang prüfen",
        ))
        assert decision.status.value == "proposed"


@pytest.mark.parametrize("mode", ["on", "off", "add-key"])
async def test_repeated_api_changes_hit_flap_limit(setup, ssh_module, db_session, monkeypatch, mode):
    from nodvard_deck.core import gate
    from nodvard_deck.services import settings as settings_service

    service, session, ctx = setup
    await settings_service.set_global(db_session, "autonomy.mode", "full")
    await settings_service.set_global(db_session, "autonomy.max_risk", "high")
    monkeypatch.setattr(gate, "find_executor", AsyncMock(return_value=service))
    tokens = iter(f"{n:032x}" for n in range(4))
    monkeypatch.setattr(ssh_module.secrets, "token_hex", lambda _: next(tokens))

    async def propose(req):
        return await gate.propose(
            db_session, ext_id="shield", request=req, command_field=ssh_module.SPEC.command_field,
            fingerprint_exclude_fields=ssh_module.SPEC.fingerprint_exclude_fields,
        )

    ctx.actions.propose.side_effect = propose
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        statuses = []
        for _ in range(4):
            response = await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": mode})
            assert response.status_code == 200, response.text
            statuses.append(response.json()["status"])
    assert statuses == ["succeeded"] * 3 + ["denied"]
    operation = "apply" if mode == "on" else mode
    assert sum(cmd.startswith(f"helper {operation} ") for cmd in session.calls) == 3


async def test_status_reports_password_and_root_without_mutation(setup, ssh_module):
    _, session, _ = setup
    session.public_key = None
    session.username = "root"
    state = await ssh_module.inspect(session)
    assert not state["has_key"] and not state["hardened"] and state["root"]
    assert "prohibit-password" in state["warning"]
    assert session.calls == ["helper status root"]


def test_helper_only_and_version(ssh_module):
    cmd = ssh_module.command("apply", "deck", "a" * 32)
    assert "ssh-hardening apply deck" in cmd
    assert f"-ge {ssh_module.VERSION}" in cmd and ssh_module.VERSION == 49
    assert ssh_module.VERSION == ssh_module.av.HELPER_BUNDLED[0]
    assert "sudo -n sh -c" not in cmd
    assert not ssh_module.SPEC.host_bound and ssh_module.SPEC.command_field == "command"


@pytest.mark.parametrize("filename,pattern", [
    ("18-SSH-HAERTUNG.md", r"ab Version (\d+)"),
    ("en/18-SSH-HARDENING.md", r"version (\d+) or later"),
])
def test_documented_helper_version_matches_command(ssh_module, filename, pattern):
    text = (Path(__file__).resolve().parents[2] / "docs" / filename).read_text(encoding="utf-8")
    version = re.search(pattern, text)
    assert version is not None
    assert int(version[1]) == ssh_module.VERSION


async def test_password_hint_remains_available_when_helper_is_missing(setup):
    service, session, _ = setup
    session.public_key = None
    session.fail = "status"
    app = FastAPI()
    app.include_router(service.routers()[0])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/defender/hosts/h1/ssh-hardening")
    assert response.status_code == 200
    assert response.json()["has_key"] is False
    assert response.json()["hardened"] is None
    assert response.json()["error"]


async def test_cancellation_also_rolls_back(setup):
    service, session, _ = setup
    session.verify_key = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await service.execute(request(session))
    assert session.calls[-1] == "helper rollback deck " + "a" * 32


@pytest.mark.parametrize("key_is_default", [False, True])
async def test_add_key_uses_existing_login_with_real_ssh(
    ssh_module, monkeypatch, db_session, test_settings, key_is_default,
):
    from nodvard_deck.api.deps import get_current_user
    from nodvard_deck.core import gate, ssh as core_ssh
    from nodvard_deck.ext.context import ApiHandle, ExecHandle, _PermissionChecker
    from nodvard_deck.services import hosts as hosts_service

    authorized = set()
    logins = []
    commands = []
    key = asyncssh.generate_private_key("ssh-ed25519")

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            logins.append("password")
            return username == "deck" and password == "test-password"

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, offered):
            logins.append("key")
            return username == "deck" and offered.get_fingerprint() in authorized

    async def process(command):
        parts = command.command.split()
        commands.append(parts)
        out = ""
        if parts[:2] == ["helper", "status"]:
            present = bool(parts[3:]) and asyncssh.import_public_key(" ".join(parts[3:])).get_fingerprint() in authorized
            out = f"@@authorized={'yes' if present else 'no'}\n@@hardened=no\n"
        elif parts[:2] == ["helper", "add-key"]:
            authorized.add(asyncssh.import_public_key(" ".join(parts[3:])).get_fingerprint())
            out = "@@authorized=yes\n"
        command.stdout.write(out.encode())
        command.exit(0)

    monkeypatch.setattr(ssh_module, "command", lambda op, user, *args: " ".join(["helper", op, user, *args]))
    server = await asyncssh.listen(
        "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        server_factory=Server, process_factory=process, encoding=None,
    )
    try:
        host = await hosts_service.create_host(db_session, name="ssh-host", address="127.0.0.1")
        host.is_managed = True
        port = server.sockets[0].getsockname()[1]
        password = await hosts_service.add_credential(
            db_session, test_settings, host_id=host.id, kind="ssh_password", username="deck", port=port,
            secret_value="test-password",
        )
        selected = await hosts_service.add_credential(
            db_session, test_settings, host_id=host.id, kind="ssh_key", username="deck", port=port,
            secret_value=key.export_private_key().decode(), is_default=key_is_default,
        )
        await db_session.commit()
        sdk_host = hosts_service.host_to_sdk(host)
        handle = ExecHandle(_PermissionChecker("shield", ["hosts.read", "hosts.execute"]), test_settings)
        if key_is_default:
            with handle.read_access(sdk_host), pytest.raises(core_ssh.SshAuthError):
                async with handle.ssh_session(sdk_host):
                    pytest.fail("Der neue Schlüssel ist noch nicht autorisiert.")
        loaded = SimpleNamespace(manifest=SimpleNamespace(id="shield"), router=None)
        ctx = SimpleNamespace(
            exec=handle, hosts=SimpleNamespace(get=AsyncMock(return_value=sdk_host)),
            audit=SimpleNamespace(log=AsyncMock()), api=ApiHandle(loaded, _PermissionChecker("shield", ["hosts.read", "hosts.execute"])),
            actions=FakeActions(propose=AsyncMock()),
        )

        async def propose(req):
            return await gate.propose(
                db_session, ext_id="shield", request=req, command_field=ssh_module.SPEC.command_field,
                fingerprint_exclude_fields=ssh_module.SPEC.fingerprint_exclude_fields,
            )

        ctx.actions.propose.side_effect = propose
        service = ssh_module.SshHardening(ctx)
        monkeypatch.setattr(gate, "find_executor", AsyncMock(return_value=service))
        app = FastAPI()
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", username="nico", is_owner=True)
        read_router, write_router = service.routers()
        ctx.api.include_router(read_router, permission="hosts.read")
        ctx.api.include_router(write_router, permission="hosts.execute", ssh_preflight=True)
        app.include_router(loaded.router)
        path = f"/defender/hosts/{host.id}/ssh-hardening"
        selection = {"credential_id": password.id, "key_credential_id": selected.id}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            state = await client.get(path, params=selection)
            assert state.status_code == 200
            assert state.json()["has_key"] and not state.json()["authorized"]
            response = await client.post(path, json={"mode": "add-key", **selection})
        assert response.status_code == 200
        assert response.json()["status"] == "proposed"
        req = ctx.actions.propose.call_args.args[0]
        assert req.payload["credential_id"] == password.id
        assert req.payload["key_credential_id"] == selected.id
        assert req.payload["login_public_key"] is None
        assert req.payload["public_key"] == key.export_public_key().decode().strip()
        assert not authorized
        if not key_is_default:
            await hosts_service.make_default_credential(db_session, host.id, selected.id)
            await db_session.commit()
        action, moved = await gate.approve(db_session, response.json()["action_id"], user_id="u1")
        assert moved and action.status == "succeeded"
        assert authorized == {key.get_fingerprint()}
        with handle.read_access(sdk_host):
            async with handle.ssh_session(sdk_host, credential_id=selected.id) as session:
                await session.verify_key()
        assert "password" in logins and "key" in logins
        assert [parts[1] for parts in commands if parts[0] == "helper"] == ["status", "add-key"]
    finally:
        await core_ssh.reset_ssh_pool()
        server.close()
        await asyncio.wait_for(server.wait_closed(), timeout=5)


async def test_password_login_never_hardens_even_with_a_key_on_file(setup):
    service, session, _ = setup
    req = request(session)
    session.selected_key = KEY + "x"
    assert not (await service.execute(req)).success
    assert not any(" apply " in cmd for cmd in session.calls)


async def test_two_factor_server_is_not_hardened_and_not_proposed(setup):
    service, session, ctx = setup
    session.two_factor = True
    result = await service.execute(request(session))
    assert not result.success and "zweiten Faktor" in result.error
    assert not any(" apply " in cmd for cmd in session.calls)
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": "on"})
    assert response.status_code == 400 and "zweiten Faktor" in response.json()["detail"]
    ctx.actions.propose.assert_not_awaited()


async def test_password_default_cannot_be_proposed(setup):
    service, session, ctx = setup
    session.selected_key = KEY + "x"
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": "on"})
    assert response.status_code == 400 and "Standard setzen" in response.json()["detail"]
    ctx.actions.propose.assert_not_awaited()


async def test_proposal_reason_warns_about_the_lockout(setup):
    service, _, ctx = setup
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": "on"})).status_code == 200
    reason = ctx.actions.propose.call_args.args[0].reason
    assert "nur noch mit einem SSH-Schlüssel" in reason and "Konsolenzugang" in reason


@pytest.mark.parametrize("mode", ["on", "off", "add-key"])
async def test_proposal_names_the_reload_or_restart(setup, ssh_module, mode):
    service, _, ctx = setup
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": mode})).status_code == 200
    expected = "SSH wird dafür neu geladen oder neu gestartet, offene Sitzungen bleiben bestehen."
    reason = ctx.actions.propose.call_args.args[0].reason
    assert reason.startswith(f"{ssh_module.LABELS[mode]} auf Pi. {expected}") is (mode != "add-key")
    assert (expected in reason) is (mode != "add-key")


MARKER = "dummy-geheimnis-aus-der-ausnahme"


async def _state(service):
    app = FastAPI()
    app.include_router(service.routers()[0])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/defender/hosts/h1/ssh-hardening")


async def test_state_keeps_server_output_out_of_the_answer(setup, ssh_module, caplog):
    service, session, _ = setup

    async def run(_cmd, *, terminal_controls=False):
        return SimpleNamespace(exit_code=1, stdout="", stderr=f"sudo: /etc/shadow: {MARKER}")

    session.run = run
    with caplog.at_level("WARNING"):
        response = await _state(service)
    assert response.status_code == 200
    assert MARKER not in response.text and "shadow" not in response.text
    assert response.json()["error"] == "Das SSH-Hilfsskript konnte den Schritt nicht bestätigen. Einzelheiten stehen im Container-Protokoll von Nodvard Deck."
    assert response.json()["hardened"] is None
    assert "ssh_hardening_state_failed" in caplog.text and MARKER in caplog.text


async def test_state_keeps_foreign_error_text_out_of_the_answer(setup, ssh_module, caplog):
    service, session, _ = setup

    async def run(_cmd, *, terminal_controls=False):
        raise ValueError(f"Traceback (most recent call last): {MARKER}")

    session.run = run
    with caplog.at_level("WARNING"):
        response = await _state(service)
    assert response.status_code == 200
    assert MARKER not in response.text and "Traceback" not in response.text
    assert response.json()["error"] == "Der SSH-Zustand ließ sich nicht prüfen. Einzelheiten stehen im Container-Protokoll von Nodvard Deck."
    assert MARKER in caplog.text


async def test_state_still_names_missing_root_rights(setup, ssh_module):
    service, session, _ = setup
    av = sys.modules["nodvard_deck_ext_shield.antivirus"]

    async def run(_cmd, *, terminal_controls=False):
        return SimpleNamespace(exit_code=126, stdout=f"{av.NO_ROOT}\n{MARKER}\n", stderr=MARKER)

    session.run = run
    response = await _state(service)
    assert response.json()["error"] == av.no_root_message(f"{av.NO_ROOT}\n")
    assert MARKER not in response.text


@pytest.mark.parametrize("detail", ["empty", "invalid", "failed"])
async def test_state_shows_the_failed_uid_check_without_server_text(setup, ssh_module, detail):
    service, session, _ = setup
    session.username = "root"

    async def run(_cmd, *, terminal_controls=False):
        return SimpleNamespace(exit_code=126, stdout=f"@@noroot\n@@noroot-uid {detail}\n{MARKER}\n", stderr=MARKER)

    session.run = run
    response = await _state(service)
    state = response.json()
    assert "Root-Prüfung „id -u“ fehlgeschlagen" in state["error"]
    assert state["hardened"] is None and not state["authorized"] and MARKER not in response.text


@pytest.mark.parametrize("output", ["", "Willkommen\n" + MARKER + "\n", "@@authorized=yes\n"])
async def test_state_reports_a_missing_status_result(setup, output):
    service, session, _ = setup

    async def run(_cmd, *, terminal_controls=False):
        return SimpleNamespace(exit_code=0, stdout=output, stderr="")

    session.run = run
    response = await _state(service)
    state = response.json()
    assert "SSH-Prüfung „status“ fehlgeschlagen" in state["error"]
    assert "@@hardened" in state["error"] and "Rückgabecode 0" in state["error"]
    assert f"{len(output.splitlines())} Ausgabezeilen" in state["error"]
    assert state["hardened"] is None and not state["authorized"] and MARKER not in response.text


async def test_state_log_line_stays_on_one_line(setup, caplog):
    service, session, _ = setup

    async def run(_cmd, *, terminal_controls=False):
        raise ValueError("eins\nERROR gefälscht\n" + "x" * 5000)

    session.run = run
    with caplog.at_level("WARNING"):
        await _state(service)
    record = next(r for r in caplog.records if "ssh_hardening_state_failed" in r.getMessage())
    assert "\n" not in record.getMessage() and len(record.getMessage()) < 1300


async def test_action_result_keeps_server_output_in_container_log(setup, ssh_module, caplog):
    service, session, ctx = setup
    session.fail = "off"
    result = await service.execute(request(session, "off"))
    assert not result.success
    assert result.error == f"{ssh_module.UNCONFIRMED} {ssh_module.IN_LOG}"
    assert ctx.audit.log.call_args.kwargs["reason"] == result.error
    assert "fehlgeschlagen" in caplog.text


MISSING = SimpleNamespace(exit_code=126, stdout="@@noroot\n@@noroot-helper-missing\n", stderr="")


def without_helper(session, av, *, stale=False, color_install=False):
    """Der Server hat vor dem Ablegen kein passendes Hilfsskript."""
    plain, session.helper = session.run, False
    unavailable = SimpleNamespace(
        exit_code=126, stdout=f"\x1b[31m{av.NO_ROOT}\x1b[0m\n\x1b[31m{av.NO_ROOT_HELPER} 42\x1b[0m\n", stderr="",
    ) if stale else MISSING
    installed = f"\x1b[32m{av.HELPER_INSTALLED}\x1b[0m" if color_install else av.HELPER_INSTALLED

    async def run(cmd, *, terminal_controls=False):
        if cmd == av.helper_install_command():
            session.calls.append("install")
            session.helper = True
            return SimpleNamespace(exit_code=0, stdout=installed + "\n", stderr="")
        if cmd.startswith("helper ") and not session.helper:
            session.calls.append(cmd)
            return unavailable
        if cmd == av.helper_inline_command(("ssh-hardening", "status", session.username, *session.public_key.split())):
            session.calls.append("inline")
            return SimpleNamespace(exit_code=0, stdout="@@authorized=yes\n@@hardened=no\n", stderr="")
        return await plain(cmd)

    session.run = run


@pytest.mark.parametrize("stale", [False, True])
async def test_looking_at_the_state_as_root_installs_nothing(setup, ssh_module, stale):
    service, session, _ = setup
    session.username = "root"
    without_helper(session, ssh_module.av, stale=stale)
    app = FastAPI()
    app.include_router(service.routers()[0])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        state = (await client.get("/defender/hosts/h1/ssh-hardening")).json()
    assert state["authorized"] is True and state["helper_missing"] is True and "error" not in state
    assert state["warning"] == f"{ssh_module.ROOT_WARNING} {ssh_module.av.HELPER_LATER_NOTE}"
    assert session.calls == [f"helper status root {KEY}", "inline"]


@pytest.mark.parametrize("username", ["root", "deck"])
async def test_proposing_installs_nothing_and_names_the_helper_for_root(setup, ssh_module, username):
    service, session, ctx = setup
    session.username = username
    without_helper(session, ssh_module.av)
    app = FastAPI()
    app.include_router(service.routers()[1])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for mode in ("add-key", "off") if username == "deck" else ("on", "add-key", "off"):
            assert (await client.post("/defender/hosts/h1/ssh-hardening", json={"mode": mode})).status_code == 200
            reason = ctx.actions.propose.call_args.args[0].reason
            assert reason.endswith(ssh_module.av.HELPER_INSTALL_NOTE) is (username == "root")
    assert "install" not in session.calls


@pytest.mark.parametrize("mode", ["on", "add-key", "off"])
async def test_approved_change_as_root_installs_the_helper_and_logs_it(setup, ssh_module, mode):
    service, session, ctx = setup
    session.username = "root"
    without_helper(session, ssh_module.av)
    result = await service.execute(request(session, mode))
    assert result.success, result.error
    assert session.calls.count("install") == 1 and "inline" not in session.calls
    assert ctx.audit.log.await_args.kwargs["detail"] == {"mode": mode, "helper_installed": True}


@pytest.mark.parametrize("stale", [False, True])
async def test_approved_change_as_root_accepts_colored_installation(setup, ssh_module, stale):
    service, session, ctx = setup
    session.username = "root"
    without_helper(session, ssh_module.av, stale=stale, color_install=True)
    result = await service.execute(request(session, "off"))
    assert result.success, result.error
    assert session.calls == ["helper off root", "install", "helper off root"]
    assert ctx.audit.log.await_args.kwargs["detail"] == {"mode": "off", "helper_installed": True}


@pytest.mark.parametrize("mode", ["on", "add-key", "off"])
async def test_approved_change_as_other_user_never_installs(setup, ssh_module, mode):
    service, session, ctx = setup
    without_helper(session, ssh_module.av)
    result = await service.execute(request(session, mode))
    assert not result.success and result.error == ssh_module.av.HELPER_MISSING_MESSAGE
    assert len(session.calls) == 1 and session.calls[0].startswith("helper ")
    assert ctx.audit.log.await_args.kwargs["detail"] == {"mode": mode}


async def test_audit_names_the_helper_only_when_it_was_installed(setup, ssh_module):
    service, session, ctx = setup
    session.username = "root"
    assert (await service.execute(request(session, "off"))).success
    assert ctx.audit.log.await_args.kwargs["detail"] == {"mode": "off"}


async def test_root_state_with_raw_terminal_control_bytes(ssh_module):
    from nodvard_deck.core import gate, ssh
    from nodvard_deck.ext.context import SshSession

    replies = [
        SimpleNamespace(exit_status=MISSING.exit_code, stdout=b"\x9b0m" + MISSING.stdout.encode(), stderr=b""),
        SimpleNamespace(exit_status=0, stdout=b"\x9b0m@@hardened=no\n", stderr=b""),
    ]
    channel = SimpleNamespace(write=Mock(), write_eof=Mock())
    conn = SimpleNamespace(create_session=AsyncMock(side_effect=[
        (channel, SimpleNamespace(wait=AsyncMock(return_value=reply))) for reply in replies
    ]))
    handle = SimpleNamespace(_reject_denied=AsyncMock(), _perm=Mock(ext_id="shield"))
    target = ssh.ConnectionTarget("h1", "192.0.2.1", 22, "root", "ssh_password", "test")
    session = SshSession(handle, conn, target, 10)

    with gate.authorized_ssh("h1", operations=frozenset({"command"}), ext_id="shield"):
        state = await ssh_module.inspect(session)

    assert state["hardened"] is False and state["helper_missing"] is True
    assert conn.create_session.await_count == 2


@pytest.mark.parametrize("mode", ["on", "add-key", "off"])
async def test_root_changes_with_noisy_shell_and_no_helper(setup, ssh_module, mode):
    service, session, ctx = setup
    session.username = "root"
    without_helper(session, ssh_module.av)
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        result = await plain(cmd)
        return SimpleNamespace(exit_code=result.exit_code, stdout="Willkommen\n\x1b[0m" + result.stdout, stderr=result.stderr)

    session.run = run
    result = await service.execute(request(session, mode))
    assert result.success, result.error
    assert session.calls.count("install") == 1
    assert ctx.audit.log.await_args.kwargs["detail"]["helper_installed"] is True


async def test_root_state_with_noisy_shell_and_no_helper(setup, ssh_module):
    service, session, _ = setup
    session.username = "root"
    without_helper(session, ssh_module.av)
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        result = await plain(cmd)
        return SimpleNamespace(exit_code=result.exit_code, stdout="\x1b[0m" + result.stdout, stderr=result.stderr)

    session.run = run
    response = await _state(service)
    state = response.json()
    assert state["authorized"] and state["hardened"] is False and not state["managed"]
    assert "error" not in state and "install" not in session.calls


@pytest.mark.parametrize("stage", ["status", "apply"])
async def test_missing_rights_never_claims_a_rollback(setup, ssh_module, stage):
    service, session, _ = setup
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        if cmd.split()[1] == stage:
            session.calls.append(cmd)
            return SimpleNamespace(exit_code=126, stdout="\x1b[0m@@noroot\n", stderr="")
        return await plain(cmd)

    session.run = run
    result = await service.execute(request(session))
    assert not result.success and result.error == ssh_module.av.NO_ROOT_MESSAGE
    assert "Schlüssel einrichten" in result.error
    assert not any(" rollback " in cmd for cmd in session.calls)
    if stage == "status":
        assert not any(" apply " in cmd for cmd in session.calls)
    session.verify_key.assert_not_awaited()


@pytest.mark.parametrize("exit_code", [0, 126])
async def test_apply_with_conflicting_rights_and_pending_markers_rolls_back(setup, exit_code):
    service, session, _ = setup
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        if cmd.split()[1] == "apply":
            session.calls.append(cmd)
            return SimpleNamespace(exit_code=exit_code, stdout="@@noroot\n@@pending=yes\n", stderr="")
        return await plain(cmd)

    session.run = run
    result = await service.execute(request(session))
    assert not result.success and "zurückgenommen" in result.error
    assert session.calls[-1].startswith("helper rollback ")
    session.verify_key.assert_not_awaited()


async def test_missing_rights_after_apply_still_rolls_back(setup, ssh_module):
    service, session, _ = setup
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        if cmd.split()[1] == "confirm":
            session.calls.append(cmd)
            return SimpleNamespace(exit_code=126, stdout="@@noroot\n", stderr="")
        return await plain(cmd)

    session.run = run
    result = await service.execute(request(session))
    assert not result.success and ssh_module.av.NO_ROOT_MESSAGE in result.error
    assert "zurückgenommen" in result.error
    assert session.calls[-1].startswith("helper rollback ")


@pytest.mark.parametrize(("restored", "message"), [
    ("yes", "RESTORED_NOT_RELOADED"),
    ("hardening", "HARDENING_RESTORED"),
])
async def test_missing_rights_after_apply_keeps_restore_diagnostics(setup, ssh_module, caplog, restored, message):
    service, session, _ = setup
    plain = session.run

    async def run(cmd, *, terminal_controls=False):
        assert terminal_controls
        if cmd.split()[1] == "confirm":
            return SimpleNamespace(exit_code=126, stdout="\x1b[31m@@noroot\x1b[0m\n", stderr="")
        if cmd.split()[1] == "rollback":
            return SimpleNamespace(exit_code=1, stdout=f"@@restored={restored}\n@@reload=skipped\n",
                                   stderr="\x1b[31mBad configuration option\x1b[0m")
        return await plain(cmd)

    session.run = run
    result = await service.execute(request(session))

    assert not result.success
    assert result.error == f"{ssh_module.av.NO_ROOT_MESSAGE} {getattr(ssh_module, message)} {ssh_module.IN_LOG}"
    assert "Bad configuration option" in caplog.text and "\x1b" not in caplog.text
    session.verify_key.assert_awaited_once()
