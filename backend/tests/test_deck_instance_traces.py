"""Erkennung „Deck läuft hier“ ohne Docker: Kennungsdatei und Dienst als Spuren in Shield und system."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"
OWN_ID = "a1b2c3d4e5f6a7b8c9d0e1f2"
OTHER_ID = "ffffffffffffffffffffffff"
HOST = SimpleNamespace(id="h1", name="lxc", display_name=None, tags=[])

posix_shell = pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")


@pytest.fixture
def mods(monkeypatch):
    monkeypatch.syspath_prepend(str(EXTENSIONS / "shield" / "src"))
    monkeypatch.syspath_prepend(str(EXTENSIONS / "system" / "src"))
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_system import actions

    yield SimpleNamespace(patching=patching, actions=actions)
    for name in list(sys.modules):
        if name.startswith(("nodvard_deck_ext_shield", "nodvard_deck_ext_system")):
            del sys.modules[name]


class Server:
    """Ein Server als Ordner: eigene Programme im Suchpfad, die Kennungsdatei unter `instance`."""

    def __init__(self, tmp_path: Path) -> None:
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.instance = tmp_path / "etc" / "instance"
        self.prefix: list[str] = []
        self.docker("echo 'Error: No such object: ab12cd34ef56' >&2; exit 1")

    def program(self, name: str, body: str) -> None:
        (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (self.bin / name).chmod(0o755)

    def docker(self, body: str) -> None:
        self.program("docker", body)

    def service(self, state: str) -> None:
        self.program("systemctl", f'[ "$1 $2" = "is-active nodvard-deck.service" ] && echo {state} && exit 0\n'
                                  "echo inactive; exit 3")

    def write_id(self, value: str) -> None:
        self.instance.parent.mkdir(parents=True, exist_ok=True)
        self.instance.write_text(value + "\n")

    def sh(self, command: str) -> str:
        done = subprocess.run([*self.prefix, "/bin/sh", "-c", command], capture_output=True, text=True,
                              env={"PATH": str(self.bin)}, timeout=30, check=False)
        return done.stdout.strip()

    async def run(self, host, command, timeout_s=60):
        out = await asyncio.to_thread(self.sh, command)
        return SimpleNamespace(exit_code=0, stdout=out, stderr="", duration_ms=1)


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def _probes(mods, server):
    def bind(probe):
        return lambda container_id, instance_id=None: probe(container_id, instance_id, str(server.instance))

    return [bind(mods.patching.own_container_probe), bind(mods.actions.own_container_probe)]


@posix_shell
@pytest.mark.parametrize("which", [0, 1])
def test_without_deck_traces_docker_still_decides(mods, server, which):
    probe = _probes(mods, server)[which]
    assert server.sh(probe("ab12cd34ef56", OWN_ID)) == "@@other"


@posix_shell
@pytest.mark.parametrize("which", [0, 1])
def test_our_own_instance_id_is_this_deck_even_without_docker(mods, server, which):
    probe = _probes(mods, server)[which]
    server.write_id(OWN_ID)
    assert server.sh(probe("ab12cd34ef56", OWN_ID)) == "@@own"
    server.docker("exit 127")
    assert server.sh(probe("ab12cd34ef56", OWN_ID)) == "@@own"


@posix_shell
@pytest.mark.parametrize("which", [0, 1])
def test_instance_file_of_another_deck_is_never_a_no(mods, server, which):
    probe = _probes(mods, server)[which]
    server.write_id(OTHER_ID)
    assert server.sh(probe("ab12cd34ef56", OWN_ID)) == "@@deck"
    assert server.sh(probe("ab12cd34ef56")) == "@@deck"


@posix_shell
@pytest.mark.parametrize("which", [0, 1])
def test_unreadable_instance_file_is_never_a_no(mods, server, which):
    probe = _probes(mods, server)[which]
    server.instance.parent.mkdir(parents=True)
    server.instance.symlink_to(server.instance.parent / "gibt-es-nicht")
    assert server.sh(probe("ab12cd34ef56", OWN_ID)) == "@@deck"


@posix_shell
@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("state", ["active", "activating", "deactivating", "reloading", "refreshing"])
def test_running_deck_service_is_never_a_no(mods, server, which, state):
    probe = _probes(mods, server)[which]
    server.service(state)
    assert server.sh(probe("ab12cd34ef56", OWN_ID)) == "@@deck"


@posix_shell
@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("state", ["inactive", "failed", "unknown"])
def test_stopped_deck_service_is_no_trace(mods, server, which, state):
    probe = _probes(mods, server)[which]
    server.service(state)
    assert server.sh(probe("ab12cd34ef56", OWN_ID)) == "@@other"


@posix_shell
@pytest.mark.parametrize("which", [0, 1])
def test_our_container_still_counts_next_to_a_foreign_instance_file(mods, server, which):
    probe = _probes(mods, server)[which]
    server.write_id(OTHER_ID)
    server.docker("echo sha256:abc")
    assert server.sh(probe("ab12cd34ef56", OWN_ID)) == "@@own"


@pytest.mark.parametrize("which", ["patching", "actions"])
def test_probe_quotes_id_and_path(mods, which):
    probe = getattr(mods, which).own_container_probe("ab12", "x'; reboot", "/tmp/a b; reboot")
    assert "'/tmp/a b; reboot'" in probe and "'x'\"'\"'; reboot'" in probe and "sudo" not in probe


@pytest.mark.parametrize("which", ["patching", "actions"])
@pytest.mark.parametrize(("content", "expected"), [
    (OWN_ID + "\n", OWN_ID), (f"  {OWN_ID}  \nzweite Zeile\n", OWN_ID), ("kurz\n", None), ("", None),
    (OWN_ID + "; reboot\n", None), ("a" * 129 + "\n", None), ("ä" * 20 + "\n", None),
])
def test_own_instance_id_only_takes_a_clean_value(mods, server, which, content, expected):
    server.instance.parent.mkdir(parents=True)
    server.instance.write_text(content, encoding="utf-8")
    assert getattr(mods, which).own_instance_id(str(server.instance)) == expected


@pytest.mark.parametrize("which", ["patching", "actions"])
def test_own_instance_id_without_file_is_none(mods, server, which):
    assert getattr(mods, which).own_instance_id(str(server.instance)) is None


@pytest.mark.parametrize("which", ["patching", "actions"])
def test_modules_take_the_path_from_the_context(mods, which):
    module = getattr(mods, which)
    assert module.deck_instance_file(SimpleNamespace(instance_file=PurePosixPath("/srv/deck/id"))) == "/srv/deck/id"
    assert module.deck_instance_file(SimpleNamespace()) == "/etc/nodvard-deck/instance"


def test_modules_and_core_agree_on_the_instance_file(mods):
    from nodvard_deck.config import Settings

    default = Settings.model_fields["instance_file"].default
    for module in (mods.patching, mods.actions):
        assert PurePosixPath(module.INSTANCE_FILE).as_posix() == default.as_posix()
    assert mods.patching.DECK_SERVICE == mods.actions.DECK_SERVICE


def _settings(tmp_path, monkeypatch, line: str):
    from nodvard_deck.config import Settings

    monkeypatch.delenv("NODVARD_DECK_INSTANCE_FILE", raising=False)
    monkeypatch.delenv("LATTICE_INSTANCE_FILE", raising=False)
    (tmp_path / ".env").write_text(line + "\n")
    return Settings(_env_file=str(tmp_path / ".env"))


@pytest.mark.parametrize("value", ["srv/deck/instance", "./instance", "C:/deck/instance"])
def test_relative_instance_file_is_a_config_error(tmp_path, monkeypatch, value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="absoluter Pfad"):
        _settings(tmp_path, monkeypatch, f"NODVARD_DECK_INSTANCE_FILE={value}")


def test_empty_instance_file_keeps_the_default(tmp_path, monkeypatch):
    settings = _settings(tmp_path, monkeypatch, "NODVARD_DECK_INSTANCE_FILE=  ")
    assert settings.instance_file.as_posix() == "/etc/nodvard-deck/instance"


# --- Die Aufrufer: eigene Kennung wird mitgegeben, „Deck-Rechner“ heißt nie „nein“ ----------------


def _center(mods, server):
    from exec_gate_helpers import ReadingExec

    ctx = SimpleNamespace(exec=ReadingExec(ext_id="shield", run=server.run), instance_file=PurePosixPath(server.instance))
    return mods.patching.UpdateCenter(ctx, SimpleNamespace())


@pytest.fixture
def hostname(mods, monkeypatch):
    for module in (mods.patching, mods.actions):
        monkeypatch.setattr(module.socket, "gethostname", lambda: "ab12cd34ef56")


@posix_shell
async def test_shield_knows_its_own_installation(mods, server, hostname, monkeypatch):
    center = _center(mods, server)
    assert await center._is_dashboard_host(HOST) is False
    server.write_id(OWN_ID)
    assert await center._is_dashboard_host(HOST) is True
    monkeypatch.setattr(mods.patching, "own_instance_id", lambda path: OTHER_ID)
    assert await center._is_dashboard_host(HOST) is None


@posix_shell
async def test_system_knows_its_own_installation(mods, server, hostname, monkeypatch):
    ctx = SimpleNamespace(exec=SimpleNamespace(run=server.run), instance_file=PurePosixPath(server.instance))
    assert await mods.actions.is_dashboard_host(ctx, HOST) is False
    server.write_id(OWN_ID)
    assert await mods.actions.is_dashboard_host(ctx, HOST) is True
    monkeypatch.setattr(mods.actions, "own_instance_id", lambda path: OTHER_ID)
    assert await mods.actions.is_dashboard_host(ctx, HOST) is None
    assert await mods.actions.refusal_for(ctx, HOST, "docker.service") == mods.actions.REFUSAL_UNKNOWN_HOST


# --- Spurensuche im Gast (Snapshot-Rückweg der Update-Zentrale) ------------------------------------


@pytest.fixture
def guest(tmp_path):
    """Ein leerer Gast als Ordner wie in den Tests der Gast-Läufe, ohne jede Spur einer Container-Umgebung."""
    root = tmp_path / "gast"
    for name, comm in (("1", "systemd"), ("77", "sshd")):
        (root / "proc" / name).mkdir(parents=True)
        (root / "proc" / name / "comm").write_text(comm + "\n")
    (root / "path").mkdir()
    (root / "home" / "me").mkdir(parents=True)
    return root


def _guest_probe(mods, root: Path) -> bool:
    command = mods.patching.container_runtime_probe(root=str(root))
    done = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True,
                          env={"PATH": str(root / "path"), "HOME": str(root / "home" / "me")}, timeout=30, check=False)
    return mods.patching.no_container_runtime(done.stdout)


@posix_shell
def test_empty_guest_is_still_a_certain_no(mods, guest):
    assert _guest_probe(mods, guest) is True


@posix_shell
def test_instance_file_in_the_guest_prevents_the_no(mods, guest):
    target = guest / "etc" / "nodvard-deck" / "instance"
    target.parent.mkdir(parents=True)
    target.write_text(OTHER_ID + "\n")
    assert _guest_probe(mods, guest) is False


@posix_shell
def test_running_deck_service_in_the_guest_prevents_the_no(mods, guest):
    systemctl = guest / "path" / "systemctl"
    systemctl.write_text('#!/bin/sh\n[ "$1 $2" = "is-active nodvard-deck.service" ] && echo active && exit 0\n'
                         "echo inactive; exit 3\n")
    systemctl.chmod(0o755)
    assert _guest_probe(mods, guest) is False
    systemctl.write_text("#!/bin/sh\necho inactive; exit 3\n")
    assert _guest_probe(mods, guest) is True


@posix_shell
async def test_own_lxc_is_never_offered_for_a_rollback(mods, guest, monkeypatch, hostname):
    """Der eigene LXC ohne Docker: nur die Kennungsdatei zeigt, dass Deck dort läuft."""
    import functools

    from exec_gate_helpers import ReadingExec

    target = guest / "etc" / "nodvard-deck" / "instance"
    target.parent.mkdir(parents=True)
    target.write_text(OWN_ID + "\n")
    monkeypatch.setattr(mods.patching, "container_runtime_probe",
                        functools.partial(mods.patching.container_runtime_probe, root=str(guest)))

    async def run(host, command, timeout_s=60):
        done = await asyncio.to_thread(subprocess.run, ["/bin/sh", "-c", command], capture_output=True, text=True,
                                       env={"PATH": str(guest / "path")}, timeout=30, check=False)
        return SimpleNamespace(exit_code=0, stdout=done.stdout, stderr="", duration_ms=1)

    center = mods.patching.UpdateCenter(SimpleNamespace(exec=ReadingExec(ext_id="shield", run=run)), SimpleNamespace())
    assert await center.may_run_dashboard(HOST) is None
    target.unlink()
    assert await center.may_run_dashboard(HOST) is False


# --- Pfad nur in der .env: über die Einstellungen des Kerns und den Kontext bis in die Proben ----------


def _real_context(tmp_path, monkeypatch, ext_id: str, instance: Path):
    from nodvard_deck.ext.context import build_context
    from nodvard_deck.ext.runtime import ExtensionRuntime, LoadedExtension
    from nodvard_sdk import ExtensionManifest

    settings = _settings(tmp_path, monkeypatch, f"NODVARD_DECK_INSTANCE_FILE={instance}")
    manifest = ExtensionManifest(id=ext_id, name=ext_id, version="0.1.0", api_version="0.1.0", entrypoint="x:Extension")
    loaded = LoadedExtension(manifest=manifest, instance=None, ctx=None, granted_permissions=[])
    return build_context(ExtensionRuntime(), loaded, manifest, [], tmp_path / "data", settings)


@pytest.fixture
def lxc(tmp_path, guest):
    """Der eigene LXC ohne Docker und ohne Dienst; die Kennungsdatei liegt nur an dem Pfad aus der .env."""
    instance = tmp_path / "srv" / "deck" / "instance"
    for path in (instance, Path(str(guest) + str(instance))):
        path.parent.mkdir(parents=True)
        path.write_text(OWN_ID + "\n")

    async def run(host, command, timeout_s=60):
        done = await asyncio.to_thread(subprocess.run, ["/bin/sh", "-c", command], capture_output=True, text=True,
                                       env={"PATH": str(guest / "path")}, timeout=30, check=False)
        return SimpleNamespace(exit_code=0, stdout=done.stdout, stderr="", duration_ms=1)

    return SimpleNamespace(instance=instance, root=guest, run=run)


@posix_shell
async def test_instance_file_from_dotenv_blocks_the_rollback_of_the_own_lxc(mods, lxc, tmp_path, monkeypatch, hostname):
    import functools

    from exec_gate_helpers import ReadingExec
    from nodvard_sdk import ActionRequest, Actor, Risk

    ctx = _real_context(tmp_path, monkeypatch, "shield", lxc.instance)
    assert ctx.instance_file == PurePosixPath(str(lxc.instance))
    ctx.exec = ReadingExec(ext_id="shield", run=lxc.run)
    monkeypatch.setattr(mods.patching, "container_runtime_probe",
                        functools.partial(mods.patching.container_runtime_probe, root=str(lxc.root)))
    center = mods.patching.UpdateCenter(ctx, SimpleNamespace())

    from nodvard_deck_ext_shield import guest_runs

    rolled_back = []
    runs = guest_runs.GuestRuns(ctx, center, SimpleNamespace())
    row = SimpleNamespace(id="gst_1", snapshot="nodvard-upd-20260101-030000", was_running=True)

    async def get(run_id):
        return row

    async def no_problem(row, host):
        return None

    async def no_active_run(host_id):
        return None

    async def rollback_and_restore(*args):
        rolled_back.append(args)
        raise AssertionError("eigener LXC wurde zurückgesetzt")

    async def snapshots(host):
        return [SimpleNamespace(name=row.snapshot)]

    async def ops():
        return SimpleNamespace(rollback_and_restore=rollback_and_restore, snapshots=snapshots)

    monkeypatch.setattr(runs, "get", get)
    monkeypatch.setattr(runs, "rollback_problem", no_problem)
    monkeypatch.setattr(runs, "active_run", no_active_run)
    monkeypatch.setattr(runs, "ops", ops)
    req = ActionRequest(action_type="shield.guest_rollback", host_ref=HOST.id, risk=Risk.HIGH, reason="Test",
                        payload={"run_id": row.id, "snapshot": row.snapshot, "restore_power": "running"},
                        proposed_by=Actor.user("u1", "nico"))
    result = await runs._rollback(HOST, req)
    assert (result.success, result.error) == (False, guest_runs.OWN_GUEST)
    assert rolled_back == []
    assert await center.may_run_dashboard(HOST) is True


@posix_shell
async def test_instance_file_from_dotenv_blocks_a_docker_restart_on_the_own_lxc(mods, lxc, tmp_path, monkeypatch,
                                                                                  hostname):
    ctx = _real_context(tmp_path, monkeypatch, "system", lxc.instance)
    ctx.exec = SimpleNamespace(run=lxc.run)
    assert await mods.actions.is_dashboard_host(ctx, HOST) is True
    refusal = await mods.actions.refusal_for(ctx, HOST, "docker.service")
    assert refusal == mods.actions.deny_reason("docker.service", dashboard_host=True)


@posix_shell
async def test_guest_search_takes_the_instance_file_from_the_context(mods, lxc, tmp_path, monkeypatch, hostname):
    import functools

    from exec_gate_helpers import ReadingExec

    lxc.instance.unlink()
    ctx = _real_context(tmp_path, monkeypatch, "shield", lxc.instance)
    ctx.exec = ReadingExec(ext_id="shield", run=lxc.run)
    monkeypatch.setattr(mods.patching, "container_runtime_probe",
                        functools.partial(mods.patching.container_runtime_probe, root=str(lxc.root)))
    center = mods.patching.UpdateCenter(ctx, SimpleNamespace())
    assert await center.may_run_dashboard(HOST) is None


# --- Kennungsdatei hinter einem Ordner ohne Suchrecht: offen, nie „nein“ ---------------------------


def _plain_user() -> list[str]:
    """Vorspann, mit dem die Shell ohne root läuft; als root über `setpriv` als nobody."""
    if os.geteuid() != 0:
        return []
    setpriv = shutil.which("setpriv")
    if not setpriv:
        pytest.skip("als root ohne setpriv lassen sich fehlende Suchrechte nicht nachstellen")
    return [setpriv, "--reuid=65534", "--regid=65534", "--clear-groups"]


@pytest.fixture
def locked():
    """Ordner `zu` ohne jedes Recht, darin die Kennungsdatei; alles außen herum ist für jeden durchsuchbar."""
    base = Path(tempfile.mkdtemp(prefix="deck-locked-"))
    base.chmod(0o755)
    server = Server(base)
    server.prefix = _plain_user()
    server.instance = base / "zu" / "instance"
    server.write_id(OWN_ID)
    server.instance.parent.chmod(0o000)
    assert server.sh(f"[ -e {server.instance} ] || [ -L {server.instance} ] || echo verdeckt") == "verdeckt"
    yield server
    server.instance.parent.chmod(0o755)
    shutil.rmtree(base)


@posix_shell
@pytest.mark.parametrize("which", [0, 1])
def test_instance_file_behind_a_closed_folder_is_never_a_no(mods, locked, which):
    probe = _probes(mods, locked)[which]
    assert locked.sh(probe("ab12cd34ef56", OWN_ID)) == "@@deck"
    locked.instance.parent.chmod(0o755)
    locked.instance.unlink()
    assert locked.sh(probe("ab12cd34ef56", OWN_ID)) == "@@other"


@posix_shell
@pytest.mark.parametrize("which", ["patching", "actions"])
def test_folder_link_that_cannot_be_followed_is_never_a_no(mods, locked, which):
    link = locked.bin.parent / "verweis"
    link.symlink_to(locked.instance.parent / "innen")
    probe = getattr(mods, which).own_container_probe("ab12cd34ef56", OWN_ID, str(link / "instance"))
    assert locked.sh(probe) == "@@deck"


@posix_shell
def test_guest_search_with_a_closed_folder_is_not_a_certain_no(mods, locked):
    root = locked.bin.parent / "gast"
    for name, comm in (("1", "systemd"), ("77", "sshd")):
        (root / "proc" / name).mkdir(parents=True)
        (root / "proc" / name / "comm").write_text(comm + "\n")
    (root / "path").mkdir()
    closed = root / "srv" / "zu"
    closed.mkdir(parents=True)
    probe = mods.patching.container_runtime_probe(root=str(root), instance_file="/srv/zu/instance")

    def certain_no() -> bool:
        done = subprocess.run([*locked.prefix, "/bin/sh", "-c", probe], capture_output=True, text=True,
                              env={"PATH": str(root / "path"), "HOME": str(root)}, timeout=30, check=False)
        return mods.patching.no_container_runtime(done.stdout)

    assert certain_no() is True
    closed.chmod(0o000)
    try:
        assert certain_no() is False
    finally:
        closed.chmod(0o755)


@posix_shell
async def test_closed_folder_blocks_rollback_and_docker_restart(mods, locked, hostname):
    from exec_gate_helpers import ReadingExec

    ctx = SimpleNamespace(exec=ReadingExec(ext_id="shield", run=locked.run), instance_file=PurePosixPath(locked.instance))
    center = mods.patching.UpdateCenter(ctx, SimpleNamespace())
    assert await center._is_dashboard_host(HOST) is None
    assert await center.may_run_dashboard(HOST) is None
    ctx = SimpleNamespace(exec=SimpleNamespace(run=locked.run), instance_file=PurePosixPath(locked.instance))
    assert await mods.actions.is_dashboard_host(ctx, HOST) is None
    assert await mods.actions.refusal_for(ctx, HOST, "docker.service") == mods.actions.REFUSAL_UNKNOWN_HOST
