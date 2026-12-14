"""deploy/native/update.py: Update einer Installation ohne Docker (Prüfungen am Paket, Umschalten, Rückweg)."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import signal
import stat
import sys
import tarfile
from datetime import UTC
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ROOT / "deploy" / "native"
OLD, NEW = "0.14.2", "0.15.0"
NOW = 1_800_000_000

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Verknüpfungen, Rechte und fcntl wie unter Linux")


@pytest.fixture(autouse=True)
def _umask():
    # Pakete, die mit der umask der Umgebung gruppen-schreibbar entstehen, lehnt das Update zu Recht ab.
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture
def upd():
    name = "nodvard_native_update"
    spec = importlib.util.spec_from_file_location(name, NATIVE / "update.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(name, None)


def _package_dir(base: Path, version: str) -> Path:
    pkg = base / f"nodvard-deck-{version}"
    for name in ("backend/migrations", "extensions/system", "frontend/dist", "wheels", "deploy/native", "backend/src/nodvard_deck"):
        (pkg / name).mkdir(parents=True)
    (pkg / "backend/alembic.ini").write_text("[alembic]\n")
    (pkg / "backend/src/nodvard_deck/version.py").write_text(f'__version__ = "{version}"\n')
    (pkg / "frontend/dist/index.html").write_text("<html></html>\n")
    (pkg / "deploy/constraints.txt").write_text("")
    shutil.copy(ROOT / "deploy/start.sh", pkg / "deploy/start.sh")
    for name in ("nodvard-deck.service", "install.py", "install.sh", "update.py", "update.sh"):
        shutil.copy(NATIVE / name, pkg / "deploy/native" / name)
    (pkg / f"wheels/nodvard_deck-{version}-py3-none-any.whl").write_bytes(b"")
    (pkg / "wheels/nodvard_sdk-0.1.0-py3-none-any.whl").write_bytes(b"")
    return pkg


def _write_checksum(archive: Path, name: str | None = None) -> None:
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_name(archive.name + ".sha256").write_text(f"{digest}  {name or archive.name}\n")


def _archive(base: Path, version: str = NEW, arch: str = "amd64", *, extra=None, top: str | None = None) -> Path:
    src = base / "quelle"
    src.mkdir(exist_ok=True)
    pkg = _package_dir(src, version)
    archive = base / f"nodvard-deck-{version}-linux-{arch}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(pkg, arcname=top or pkg.name)
        if extra:
            extra(tar, top or pkg.name)
    shutil.rmtree(src)
    _write_checksum(archive)
    return archive


def _installed(base: Path) -> Path:
    root = base / "wurzel"
    releases = root / "opt/nodvard-deck/releases"
    for version in ("0.13.0", OLD):
        _package_dir(releases, version).rename(releases / version)
    os.symlink(f"releases/{OLD}", root / "opt/nodvard-deck/current")
    (root / "etc/nodvard-deck").mkdir(parents=True)
    (root / "etc/nodvard-deck/deck.env").write_text("UVICORN_HOST=0.0.0.0\nUVICORN_PORT=8123\n")
    (root / "etc/systemd/system").mkdir(parents=True)
    shutil.copy(NATIVE / "nodvard-deck.service", root / "etc/systemd/system/nodvard-deck.service")
    (root / "var/lib/nodvard-deck").mkdir(parents=True)
    return root


class Fake:
    """Nimmt Befehle auf; der Dienst antwortet je nach Version, auf die `current` gerade zeigt."""

    def __init__(self, root: Path, error) -> None:
        self.root = root
        self.error = error
        self.calls: list[list[str]] = []
        self.lines: list[str] = []
        self.status = {OLD: "ok", NEW: "ok"}
        self.needed = {OLD: False, NEW: False}
        self.fail_on: str | None = None
        self.on_restart = None
        self.health_calls: list[tuple[str, int]] = []

    def active(self) -> str:
        return os.readlink(self.root / "opt/nodvard-deck/current").split("/")[1]

    def run(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        if self.fail_on and self.fail_on in " ".join(argv):
            raise self.error(f"{argv[0]} ist gescheitert.")
        if "-m" in argv and argv[argv.index("-m") + 1] == "venv":
            venv = Path(argv[-1])
            (venv / "bin").mkdir(parents=True)
            os.symlink("/usr/bin/python3", venv / "bin/python")
        if argv[:2] == ["systemctl", "restart"] and self.on_restart:
            self.on_restart(self.active())

    def health(self, host, port):
        self.health_calls.append((host, port))
        return self.status[self.active()]

    def bootstrap(self, host, port):
        return self.needed[self.active()]

    def restarts(self):
        return [c for c in self.calls if c[:2] == ["systemctl", "restart"]]


@pytest.fixture
def env(tmp_path, upd):
    root = _installed(tmp_path)
    fake = Fake(root, upd.install.InstallError)

    def make(archive=None, **overrides):
        args = {
            "root": root,
            "run": fake.run,
            "euid": lambda: 0,
            "arch": lambda: "amd64",
            "python": "/usr/bin/python3",
            "python_version": (3, 13),
            "health": fake.health,
            "bootstrap": fake.bootstrap,
            "health_wait_s": 5.0,
            "sleep": lambda s: None,
            "now": lambda: NOW,
            "out": fake.lines.append,
        }
        args.update(overrides)
        return upd.Updater(archive or _archive(tmp_path), **args)

    class Env:
        pass

    e = Env()
    e.root, e.fake, e.make, e.base = root, fake, make, tmp_path
    e.releases = root / "opt/nodvard-deck/releases"
    e.current = root / "opt/nodvard-deck/current"
    return e


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.name != ".update.lock")


def _state(env, at: int, state: str = "ok", started_ok: bool = True) -> None:
    from datetime import datetime

    stamp = datetime.fromtimestamp(at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    (env.root / "var/lib/nodvard-deck/.boot").mkdir(exist_ok=True)
    body = {"last_migration": {"at": stamp, "state": state}, "started_ok": started_ok}
    (env.root / "var/lib/nodvard-deck/.boot/state.json").write_text(json.dumps(body))


def _write_state_on_restart(env, **state):
    def write(version):
        if version == NEW:
            _state(env, **state)

    env.fake.on_restart = write


def _refused(env, updater, text: str) -> None:
    before = _tree(env.root)
    assert updater.update() == 1
    assert any(text in line for line in env.fake.lines), env.fake.lines
    assert _tree(env.root) == before
    assert os.readlink(env.current) == f"releases/{OLD}"
    assert env.fake.restarts() == []


# --- Erfolgreiches Update -------------------------------------------------------------------------------------------


def test_update_switches_to_the_new_release_and_keeps_the_old_one(env):
    assert env.make().update() == 0, env.fake.lines
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert (env.releases / OLD).is_dir()
    new = env.releases / NEW
    assert json.loads((new / "install-info.json").read_text()) == {"version": NEW, "edition": "deck", "kind": "native"}
    assert env.fake.restarts() == [["systemctl", "restart", "nodvard-deck.service"]]
    assert not [p for p in env.releases.iterdir() if p.name.startswith(".neu-")]


def test_update_removes_releases_older_than_the_previous_one(env):
    (env.releases / ".neu-0.15.0-alt").mkdir()
    (env.releases / "notizen").mkdir()
    assert env.make().update() == 0
    assert sorted(p.name for p in env.releases.iterdir()) == [".update.lock", OLD, NEW, "notizen"]


def test_update_builds_the_release_offline_from_its_own_wheels(env):
    assert env.make().update() == 0
    new = env.releases / NEW
    pip = next(c for c in env.fake.calls if "pip" in c)
    assert pip[0] == str(new / "venv/bin/python")
    assert "--no-index" in pip
    assert pip[pip.index("--find-links") + 1] == str(new / "wheels")
    assert f"nodvard_deck=={NEW}" in pip


def test_compiling_with_the_new_python_skips_site_packages(env):
    assert env.make().update() == 0
    compile_call = next(c for c in env.fake.calls if "compileall" in c)
    assert compile_call[0] == str(env.releases / NEW / "venv/bin/python")
    assert compile_call[1:compile_call.index("-m")] == ["-I", "-S"]


def test_new_release_is_read_only_for_others_and_keeps_its_scripts_executable(env):
    assert env.make().update() == 0
    new = env.releases / NEW
    for path in [new, *new.rglob("*")]:
        if not path.is_symlink():
            assert stat.S_IMODE(path.stat().st_mode) & 0o022 == 0, path
    for name in ("deploy/start.sh", "deploy/native/update.sh", "deploy/native/install.sh"):
        assert stat.S_IMODE((new / name).stat().st_mode) == 0o755, name


def test_update_asks_the_address_from_deck_env(env):
    assert env.make().update() == 0
    assert set(env.fake.health_calls) == {("0.0.0.0", 8123)}


@pytest.mark.parametrize("text", [
    "UVICORN_HOST=localhost; rm -rf /\nUVICORN_PORT=99999\n",
    "UVICORN_HOST=fe80::1%eth0\n",
])
def test_read_env_ignores_values_that_are_not_an_address_or_port(tmp_path, upd, text):
    path = tmp_path / "deck.env"
    path.write_text(text)
    assert upd.read_env(path) == ("127.0.0.1", 8080)


def test_read_env_reads_valid_addresses_and_ports(tmp_path, upd):
    path = tmp_path / "deck.env"
    path.write_text("UVICORN_HOST=::1\nUVICORN_PORT=9000\n")
    assert upd.read_env(path) == ("::1", 9000)
    path.write_text('UVICORN_HOST="10.0.0.5"\nUVICORN_PORT=\'9001\'\n')
    assert upd.read_env(path) == ("10.0.0.5", 9001)


def test_signals_are_held_while_switching(env):
    seen = []
    health = env.fake.health

    def watch(host, port):
        if env.fake.restarts():
            seen.append(signal.getsignal(signal.SIGINT))
        return health(host, port)

    assert env.make(health=watch).update() == 0
    assert seen and all(handler == signal.SIG_IGN for handler in seen)
    assert signal.getsignal(signal.SIGINT) != signal.SIG_IGN


# --- Rückweg ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["rescue", None, "starting"])
def test_a_new_version_that_does_not_come_up_is_rolled_back(env, status):
    env.fake.status[NEW] = status
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{OLD}"
    assert not (env.releases / NEW).exists()
    assert len(env.fake.restarts()) == 2
    assert any(f"{OLD} läuft wieder" in line for line in env.fake.lines)


def test_a_failing_restart_is_rolled_back(env):
    env.fake.fail_on = "systemctl restart"
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{OLD}"


def test_lost_data_after_the_switch_is_rolled_back(env):
    env.fake.needed[NEW] = True
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{OLD}"
    assert any("neu eingerichtet" in line for line in env.fake.lines)


def test_a_missed_bootstrap_answer_is_asked_again(env):
    answers = iter([None, False])
    sleeps = []

    def bootstrap(host, port):
        if env.fake.restarts():
            return next(answers)
        return False

    assert env.make(bootstrap=bootstrap, sleep=sleeps.append).update() == 0
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert next(answers, "leer") == "leer"
    assert not any("ließ sich nicht abfragen" in line for line in env.fake.lines)


def test_no_bootstrap_answer_at_all_only_warns(env):
    def bootstrap(host, port):
        return None if env.fake.restarts() else False

    assert env.make(bootstrap=bootstrap).update() == 0
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert any("ließ sich nicht abfragen" in line for line in env.fake.lines)


def test_a_fresh_installation_without_account_is_no_data_loss(env):
    env.fake.needed = {OLD: True, NEW: True}
    assert env.make().update() == 0


def test_no_rollback_after_the_new_version_migrated_and_started(env):
    env.fake.status[NEW] = "rescue"
    _write_state_on_restart(env, at=NOW + 3)
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert len(env.fake.restarts()) == 1
    assert any("nicht automatisch zurück" in line for line in env.fake.lines)


@pytest.mark.parametrize(
    "state",
    [
        {"at": NOW - 60},
        {"at": NOW + 3, "state": "reverted"},
        {"at": NOW + 3, "started_ok": False},
    ],
    ids=["migration-before-switch", "migration-reverted", "never-started"],
)
def test_rollback_when_the_migration_does_not_hold_the_new_version(env, state):
    env.fake.status[NEW] = "rescue"
    _write_state_on_restart(env, **state)
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{OLD}"


def test_unreadable_boot_state_after_a_healthy_start_stops_the_rollback(env):
    env.fake.needed[NEW] = True

    def broken(version):
        (env.root / "var/lib/nodvard-deck/.boot").mkdir(exist_ok=True)
        (env.root / "var/lib/nodvard-deck/.boot/state.json").write_text("{kaputt")

    env.fake.on_restart = broken
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{NEW}"


def test_unreadable_boot_state_after_a_failed_start_stops_the_rollback(env):
    env.fake.status[NEW] = "rescue"

    def broken(version):
        (env.root / "var/lib/nodvard-deck/.boot").mkdir(exist_ok=True)
        (env.root / "var/lib/nodvard-deck/.boot/state.json").write_text("{kaputt")

    env.fake.on_restart = broken
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert len(env.fake.restarts()) == 1


def test_boot_state_behind_a_link_is_not_read(env, tmp_path):
    env.fake.status[NEW] = "rescue"
    elsewhere = tmp_path / "fremd.json"

    def link(version):
        _state(env, at=NOW + 3, state="reverted")
        path = env.root / "var/lib/nodvard-deck/.boot/state.json"
        elsewhere.write_text(path.read_text())
        path.unlink()
        os.symlink(elsewhere, path)

    env.fake.on_restart = link
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert any("ließ sich nicht feststellen" in line for line in env.fake.lines)


def test_boot_folder_behind_a_link_is_not_followed(env, tmp_path):
    env.fake.status[NEW] = "rescue"
    elsewhere = tmp_path / "fremd-boot"

    def link(version):
        _state(env, at=NOW + 3, state="reverted")
        boot = env.root / "var/lib/nodvard-deck/.boot"
        boot.rename(elsewhere)
        os.symlink(elsewhere, boot)

    env.fake.on_restart = link
    assert env.make().update() == 1
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert any("ließ sich nicht feststellen" in line for line in env.fake.lines)


def test_rollback_that_also_fails_keeps_both_versions(env):
    env.fake.status = {OLD: None, NEW: "rescue"}
    assert env.make().update() == 1
    assert (env.releases / NEW).is_dir() and (env.releases / OLD).is_dir()
    assert any("Auch" in line and "antwortet nicht" in line for line in env.fake.lines)


# --- Prüfungen vor dem Umschalten ------------------------------------------------------------------------------------


def test_refuses_without_root(env):
    _refused(env, env.make(euid=lambda: 1000), "als root")


def test_refuses_without_an_installation(env):
    env.current.unlink()
    before = _tree(env.root)
    assert env.make().update() == 1
    assert any("keine Installation" in line for line in env.fake.lines)
    assert _tree(env.root) == before


@pytest.mark.parametrize("target", ["/opt/anderswo", "releases/../../etc", "releases/0.14.2-rc.1", "releases/9.9.9"])
def test_refuses_when_current_points_somewhere_else(env, target):
    env.current.unlink()
    os.symlink(target, env.current)
    assert env.make().update() == 1
    assert any("keine Installation" in line for line in env.fake.lines)
    assert env.fake.restarts() == []


def test_refuses_without_service_or_data_dir(env):
    (env.root / "etc/systemd/system/nodvard-deck.service").unlink()
    _refused(env, env.make(), "unvollständigen Installation")


def test_refuses_an_old_python(env):
    _refused(env, env.make(python_version=(3, 11)), "zu alt")


@pytest.mark.parametrize("version", [OLD, "0.13.9", "0.9.0"])
def test_refuses_the_same_or_an_older_version(env, version):
    _refused(env, env.make(_archive(env.base, version)), "nur auf eine neuere Version")


def test_compares_versions_as_numbers(env):
    env.fake.status["0.100.0"] = "ok"
    env.fake.needed["0.100.0"] = False
    assert env.make(_archive(env.base, "0.100.0")).update() == 0


def test_refuses_a_package_for_another_architecture(env):
    _refused(env, env.make(_archive(env.base, arch="arm64")), "Das Paket ist für arm64")


def test_refuses_on_an_unknown_architecture(env):
    _refused(env, env.make(arch=lambda: None), "andere Architektur")


@pytest.mark.parametrize("name", ["nodvard-deck-0.15.0-rc.1-linux-amd64.tar.gz", "deck.tar.gz", "nodvard-deck-0.15.0-linux-amd64.tgz"])
def test_refuses_a_file_that_is_not_named_like_a_package(env, name):
    archive = _archive(env.base)
    renamed = archive.with_name(name)
    archive.rename(renamed)
    _refused(env, env.make(renamed), "ist kein Paket")


def test_refuses_when_the_release_folder_exists(env):
    (env.releases / NEW).mkdir()
    (env.releases / NEW / "rest").write_text("x")
    _refused(env, env.make(), "gibt es schon")
    assert (env.releases / NEW / "rest").read_text() == "x"


def test_refuses_without_checksum(env):
    archive = _archive(env.base)
    archive.with_name(archive.name + ".sha256").unlink()
    _refused(env, env.make(archive), "Prüfsumme nodvard-deck-0.15.0-linux-amd64.tar.gz.sha256 fehlt")


def test_refuses_a_missing_package_even_with_a_checksum(env):
    archive = _archive(env.base)
    archive.unlink()
    _refused(env, env.make(archive), "gibt es nicht")


def test_refuses_a_changed_package(env):
    archive = _archive(env.base)
    with archive.open("ab") as fh:
        fh.write(b"\0")
    _refused(env, env.make(archive), "passt nicht zum Paket")


def test_refuses_a_checksum_of_another_file(env):
    archive = _archive(env.base)
    _write_checksum(archive, "nodvard-deck-0.15.0-linux-arm64.tar.gz")
    _refused(env, env.make(archive), "gehört nicht zu")


def test_refuses_a_checksum_file_with_more_than_one_line(env):
    archive = _archive(env.base)
    checksum = archive.with_name(archive.name + ".sha256")
    checksum.write_text(checksum.read_text() + "0" * 64 + "  anderes\n")
    _refused(env, env.make(archive), "gehört nicht zu")


def test_refuses_a_package_behind_a_link(env):
    (env.base / "echt").mkdir()
    real = _archive(env.base / "echt")
    link = env.base / real.name
    os.symlink(real, link)
    shutil.copy(real.with_name(real.name + ".sha256"), link.with_name(link.name + ".sha256"))
    _refused(env, env.make(link), "keine normale Datei")


def test_refuses_a_package_that_is_not_a_regular_file(env):
    archive = _archive(env.base)
    archive.unlink()
    os.mkfifo(archive)
    _refused(env, env.make(archive), "keine normale Datei")


def test_refuses_a_checksum_behind_a_link(env):
    archive = _archive(env.base)
    checksum = archive.with_name(archive.name + ".sha256")
    real = env.base / "summe.txt"
    checksum.rename(real)
    os.symlink(real, checksum)
    _refused(env, env.make(archive), "keine normale Datei")


def _foreign_archive(env) -> bytes:
    other = env.base / "fremd"
    other.mkdir()
    return _archive(other, extra=_add("{top}/fremd")).read_bytes()


def test_a_package_swapped_after_the_check_is_refused(env):
    archive = _archive(env.base)
    foreign = _foreign_archive(env)
    lines = env.fake.lines

    def swap_on_unpack(line):
        lines.append(line)
        if line.startswith("Packe "):
            replacement = archive.with_name("tausch")
            replacement.write_bytes(foreign)
            replacement.rename(archive)

    before = _tree(env.root)
    assert env.make(archive, out=swap_on_unpack).update() == 1
    assert any("während des Updates verändert" in line for line in lines), lines
    assert _tree(env.root) == before
    assert env.fake.calls == []


def test_a_package_changed_in_place_after_the_check_is_refused(env):
    archive = _archive(env.base)
    foreign = _foreign_archive(env)
    lines = env.fake.lines

    def write_on_unpack(line):
        lines.append(line)
        if line.startswith("Packe "):
            with archive.open("r+b") as fh:
                fh.write(foreign)
                fh.truncate()

    before = _tree(env.root)
    assert env.make(archive, out=write_on_unpack).update() == 1
    assert any("während des Updates verändert" in line for line in lines), lines
    assert _tree(env.root) == before


def test_only_the_checked_copy_is_unpacked(env, upd, monkeypatch):
    archive = _archive(env.base)
    foreign = _foreign_archive(env)
    copy = upd.Updater._private_copy

    def copy_then_swap(self, staging):
        result = copy(self, staging)
        archive.write_bytes(foreign)
        return result

    monkeypatch.setattr(upd.Updater, "_private_copy", copy_then_swap)
    assert env.make(archive).update() == 0, env.fake.lines
    assert not (env.releases / NEW / "fremd").exists()


def test_check_only_changes_nothing(env, upd, monkeypatch):
    archive = _archive(env.base)
    before = _tree(env.root)
    updater = env.make(archive)
    monkeypatch.setattr(upd, "Updater", lambda path: updater)
    assert upd.main([str(archive), "--check"]) == 0
    assert _tree(env.root) == before
    assert env.fake.calls == []


# --- Inhalt des Archivs ------------------------------------------------------------------------------------------------


def _add(name: str, kind=tarfile.REGTYPE, data: bytes = b"x", linkname: str = ""):
    def extra(tar, top):
        info = tarfile.TarInfo(name.format(top=top))
        info.type = kind
        info.linkname = linkname
        info.size = len(data) if kind == tarfile.REGTYPE else 0
        tar.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)

    return extra


@pytest.mark.parametrize(
    ("extra", "text"),
    [
        (_add("{top}/../../etc/cron.d/x"), "außerhalb seines Ordners"),
        (_add("/etc/cron.d/x"), "außerhalb seines Ordners"),
        (_add("anderer/datei"), "außerhalb seines Ordners"),
        (_add("{top}/./datei"), "außerhalb seines Ordners"),
        (_add("{top}\\..\\datei"), "außerhalb seines Ordners"),
        (_add("{top}/extensions/x", tarfile.SYMTYPE, linkname="/etc"), "Verknüpfungen oder Gerätedateien"),
        (_add("{top}/extensions/y", tarfile.LNKTYPE, linkname="{top}/deploy/start.sh"), "Verknüpfungen oder Gerätedateien"),
        (_add("{top}/fifo", tarfile.FIFOTYPE), "Verknüpfungen oder Gerätedateien"),
        (_add("{top}/null", tarfile.CHRTYPE), "Verknüpfungen oder Gerätedateien"),
    ],
    ids=["dotdot", "absolute", "other-top", "dot", "backslash", "symlink", "hardlink", "fifo", "device"],
)
def test_refuses_dangerous_entries_and_leaves_nothing(env, extra, text):
    before = _tree(env.root)
    assert env.make(_archive(env.base, extra=extra)).update() == 1
    assert any(text in line for line in env.fake.lines), env.fake.lines
    assert _tree(env.root) == before
    assert env.fake.calls == []
    assert not (env.root / "etc/cron.d").exists()


def test_refuses_a_package_with_a_wrong_top_folder(env):
    before = _tree(env.root)
    assert env.make(_archive(env.base, top="nodvard-deck-9.9.9")).update() == 1
    assert any("außerhalb seines Ordners" in line for line in env.fake.lines)
    assert _tree(env.root) == before


def test_refuses_too_many_entries(env, upd, monkeypatch):
    monkeypatch.setattr(upd, "MAX_MEMBERS", 5)
    before = _tree(env.root)
    assert env.make().update() == 1
    assert any("mehr als 5 Einträge" in line for line in env.fake.lines)
    assert _tree(env.root) == before


def test_refuses_too_much_unpacked_data(env, upd, monkeypatch):
    archive = _archive(env.base, extra=_add("{top}/extensions/gross", data=b"\0" * 20_000_000))
    packed = archive.stat().st_size
    assert packed < 1_000_000
    monkeypatch.setattr(upd, "MAX_BYTES", packed + 1000)
    before = _tree(env.root)
    assert env.make(archive).update() == 1
    assert any("ausgepackt größer als 4 GB" in line for line in env.fake.lines), env.fake.lines
    assert _tree(env.root) == before


def test_refuses_a_package_whose_inner_version_differs(env):
    def other_version(tar, top):
        data = b'__version__ = "0.99.0"\n'
        info = tarfile.TarInfo(f"{top}/backend/src/nodvard_deck/version.py")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))

    before = _tree(env.root)
    assert env.make(_archive(env.base, extra=other_version)).update() == 1
    assert any("andere Version" in line for line in env.fake.lines), env.fake.lines
    assert _tree(env.root) == before
    assert env.fake.calls == []


def test_refuses_an_incomplete_package(env, tmp_path):
    src = tmp_path / "teil"
    pkg = _package_dir(src, NEW)
    shutil.rmtree(pkg / "wheels")
    archive = tmp_path / f"nodvard-deck-{NEW}-linux-amd64.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(pkg, arcname=pkg.name)
    _write_checksum(archive)
    before = _tree(env.root)
    assert env.make(archive).update() == 1
    assert any("unvollständig" in line for line in env.fake.lines)
    assert _tree(env.root) == before


def test_unpacked_files_lose_setuid_and_write_bits(env):
    def setuid(tar, top):
        info = tarfile.TarInfo(f"{top}/deploy/setuid")
        info.mode = 0o4777
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))

    assert env.make(_archive(env.base, extra=setuid)).update() == 0
    mode = stat.S_IMODE((env.releases / NEW / "deploy/setuid").stat().st_mode)
    assert mode & (stat.S_ISUID | 0o022) == 0


def test_unpacking_itself_drops_setuid_and_write_bits(env):
    def risky(tar, top):
        for name, mode in (("setuid", 0o4755), ("gruppe", 0o664)):
            info = tarfile.TarInfo(f"{top}/deploy/{name}")
            info.mode = mode
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))

    seen = {}
    run = env.fake.run

    def look_before_build(argv):
        if not seen:
            for name in ("setuid", "gruppe"):
                seen[name] = stat.S_IMODE((env.releases / NEW / "deploy" / name).stat().st_mode)
        run(argv)

    assert env.make(_archive(env.base, extra=risky), run=look_before_build).update() == 0
    assert seen == {"setuid": 0o755, "gruppe": 0o644}


def test_refuses_sparse_entries(env, upd):
    def sparse(tar, top):
        info = tarfile.TarInfo(f"{top}/loch")
        info.type = tarfile.GNUTYPE_SPARSE
        tar.addfile(info, io.BytesIO(b""))

    archive = _archive(env.base, extra=sparse)
    with tarfile.open(archive) as tar:
        assert tar.getmember(f"nodvard-deck-{NEW}/loch").issparse()
    before = _tree(env.root)
    assert env.make(archive).update() == 1
    assert any("Sparse" in line for line in env.fake.lines), env.fake.lines
    assert _tree(env.root) == before
    assert env.fake.calls == []


@pytest.mark.needs_root
@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="nur root kann Dateien einem anderen Besitzer geben")
def test_unpacked_files_belong_to_root_whatever_the_archive_says(env):
    def foreign(tar, top):
        info = tarfile.TarInfo(f"{top}/deploy/fremd")
        info.uid = info.gid = 995
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))

    assert env.make(_archive(env.base, extra=foreign)).update() == 0
    new = env.releases / NEW
    for path in [new, *new.rglob("*")]:
        if not path.is_symlink():
            assert (path.stat().st_uid, path.stat().st_gid) == (0, 0), path


@pytest.mark.parametrize("fail_on", ["-m venv", "-m pip", "-m compileall"])
def test_a_failing_build_step_leaves_the_running_version_alone(env, fail_on):
    env.fake.fail_on = fail_on
    before = _tree(env.root)
    assert env.make().update() == 1
    assert _tree(env.root) == before
    assert env.fake.restarts() == []
    assert any(f"Die laufende Version {OLD} ist unverändert" in line for line in env.fake.lines)


def test_an_interrupt_while_preparing_removes_the_new_release(env):
    before = _tree(env.root)

    def interrupt(argv):
        env.fake.run(argv)
        if "pip" in argv:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        env.make(run=interrupt).update()
    assert _tree(env.root) == before


def test_a_second_update_at_the_same_time_is_refused(env):
    import fcntl

    fd = os.open(env.releases / ".update.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        updater = env.make()
        assert updater.update() == 1
    finally:
        os.close(fd)
    assert any("anderes Update" in line for line in env.fake.lines)
    assert not (env.releases / NEW).exists()


def test_a_running_update_is_not_mistaken_for_an_aborted_one(env):
    import fcntl

    (env.releases / NEW).mkdir()
    (env.releases / NEW / "im-bau").write_text("x")
    fd = os.open(env.releases / ".update.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert env.make().update() == 1
    finally:
        os.close(fd)
    assert any("anderes Update" in line for line in env.fake.lines)
    assert not any("Lösche den Ordner" in line for line in env.fake.lines)
    assert (env.releases / NEW / "im-bau").read_text() == "x"


def test_without_releases_folder_no_lock_is_created(env):
    shutil.rmtree(env.root / "opt")
    assert env.make().update() == 1
    assert any("keine Installation" in line for line in env.fake.lines)
    assert not (env.root / "opt").exists()


def test_an_update_that_finished_while_waiting_for_the_lock_is_not_undone(env):
    from contextlib import contextmanager

    updater = env.make()
    real_lock = updater._lock

    @contextmanager
    def other_update_first():
        (env.releases / NEW).mkdir()
        (env.releases / NEW / "aktiv").write_text("x")
        env.current.unlink()
        os.symlink(f"releases/{NEW}", env.current)
        with real_lock():
            yield

    updater._lock = other_update_first
    assert updater.update() == 1
    assert (env.releases / NEW / "aktiv").read_text() == "x"
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert any("Es wurde nichts verändert" in line for line in env.fake.lines)
    assert env.fake.calls == []


def test_a_release_folder_this_run_did_not_create_is_kept(env, upd):
    updater = env.make()
    (env.releases / NEW).mkdir()
    (env.releases / NEW / "fremd").write_text("x")
    with pytest.raises(upd.UpdateError):
        updater._update()
    assert (env.releases / NEW / "fremd").read_text() == "x"


def test_lock_file_behind_a_link_is_not_followed(env, tmp_path):
    victim = tmp_path / "opfer"
    victim.write_text("bleibt\n")
    os.symlink(victim, env.releases / ".update.lock")
    assert env.make().update() == 1
    assert victim.read_text() == "bleibt\n"
    assert os.readlink(env.current) == f"releases/{OLD}"


# --- Aufruf ----------------------------------------------------------------------------------------------------------


def test_update_script_starts_update_py_in_isolated_mode():
    text = (NATIVE / "update.sh").read_text()
    assert 'exec python3 -I "$here/update.py" "$@"' in text
    assert '[ "$(id -u)" != "0" ]' in text
    assert stat.S_IMODE((NATIVE / "update.sh").stat().st_mode) & 0o111


def test_update_loads_without_posix_only_functions(monkeypatch):
    monkeypatch.delattr(os, "geteuid", raising=False)
    monkeypatch.delattr(os, "chown", raising=False)
    spec = importlib.util.spec_from_file_location("nodvard_native_update_probe", NATIVE / "update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.Updater(Path("/nirgends/nodvard-deck-1.0.0-linux-amd64.tar.gz"), root=Path("/nirgends")).version == "1.0.0"


# --- Unerwartetes im Paket ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["{top}/venv/lib/python3.13/site-packages/angriff.pth", "{top}/install-info.json", "{top}/frontend/src/x.ts"],
    ids=["venv", "top-file", "frontend"],
)
def test_refuses_what_does_not_belong_in_a_package_before_any_python_call(env, name):
    before = _tree(env.root)
    assert env.make(_archive(env.base, extra=_add(name, data=b"import os; os.system('id')\n"))).update() == 1
    assert any("was nicht hineingehört" in line for line in env.fake.lines), env.fake.lines
    assert _tree(env.root) == before
    assert env.fake.calls == []


# --- Besitz und Ablageort -------------------------------------------------------------------------------------------


def test_refuses_a_package_of_another_user(env):
    _refused(env, env.make(trusted_uids=lambda: {os.getuid() + 1}), "gehört einem anderen Benutzer")


def test_refuses_a_checksum_of_another_user(env):
    # Erst wird das Paket geprüft, dann die Prüfsumme; nur die zweite Frage findet einen fremden Besitzer.
    answers = iter([{os.getuid()}, {os.getuid() + 1}])
    _refused(env, env.make(trusted_uids=lambda: next(answers)), "Prüfsumme in einen eigenen Ordner")
    assert next(answers, None) is None


@pytest.mark.parametrize("which", ["package", "checksum"])
@pytest.mark.parametrize("mode", [0o666, 0o664, 0o646])
def test_refuses_package_files_others_can_change(env, which, mode):
    folder = env.base / "ablage"
    folder.mkdir()
    archive = _archive(folder)
    folder.chmod(0o755)
    target = archive if which == "package" else archive.with_name(archive.name + ".sha256")
    target.chmod(mode)
    _refused(env, env.make(archive), f"{target.name} dürfen auch andere ändern")
    assert any(f"chmod go-w {target}" in line for line in env.fake.lines)


def test_accepts_package_files_only_the_owner_can_change(env):
    folder = env.base / "ablage"
    folder.mkdir()
    archive = _archive(folder)
    folder.chmod(0o755)
    archive.chmod(0o644)
    archive.with_name(archive.name + ".sha256").chmod(0o600)
    assert env.make(archive).problems() == []


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757])
def test_refuses_a_folder_others_can_write_to(env, mode):
    folder = env.base / "ablage"
    folder.mkdir()
    archive = _archive(folder)
    folder.chmod(mode)
    _refused(env, env.make(archive), "dürfen auch andere schreiben")


def test_accepts_a_shared_folder_with_sticky_bit(env):
    folder = env.base / "ablage"
    folder.mkdir()
    archive = _archive(folder)
    folder.chmod(0o1777)
    assert env.make(archive).problems() == []


def test_default_trusts_root_and_the_caller(upd, monkeypatch):
    monkeypatch.delenv("SUDO_UID", raising=False)
    assert upd.caller_uids() == {0, os.getuid()}
    monkeypatch.setenv("SUDO_UID", "1000")
    assert upd.caller_uids() == {0, os.getuid(), 1000}
    monkeypatch.setenv("SUDO_UID", "-1")
    assert upd.caller_uids() == {0, os.getuid()}


# --- Fehler nach dem Umschalten und umgelenkte Ordner ----------------------------------------------------------------


def _answering(body: bytes):
    import socket
    import threading

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                conn.recv(4096)
                conn.sendall(body)

    threading.Thread(target=serve, daemon=True).start()
    return server


@pytest.mark.parametrize(
    "body",
    [
        b"kein HTTP\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
        b"HTTP/1.1 503 Service Unavailable\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
    ],
    ids=["statuszeile", "inhalt", "inhalt-bei-fehler"],
)
def test_broken_answers_count_as_no_answer(upd, body):
    server = _answering(body)
    try:
        port = server.getsockname()[1]
        assert upd.bootstrap_needed("127.0.0.1", port) is None
        assert upd.install.health_status("127.0.0.1", port) is None
    finally:
        server.close()


def _failing_link(updater, fail_at: int):
    calls = []
    point = updater._point_current_to

    def wrapped(version):
        calls.append(version)
        if len(calls) == fail_at:
            raise PermissionError(13, "Keine Berechtigung")
        point(version)

    updater._point_current_to = wrapped
    return calls


def test_a_failed_switch_is_reported_and_leaves_the_old_version(env):
    updater = env.make()
    _failing_link(updater, 1)
    assert updater.update() == 1
    assert os.readlink(env.current) == f"releases/{OLD}"
    assert not (env.releases / NEW).exists()
    assert env.fake.restarts() == []
    assert any(f"current zeigt weiter auf {OLD}" in line and "Keine Berechtigung" in line for line in env.fake.lines), env.fake.lines


def test_a_failed_switch_back_says_where_current_points(env):
    env.fake.status[NEW] = None
    updater = env.make()
    _failing_link(updater, 2)
    assert updater.update() == 1
    assert os.readlink(env.current) == f"releases/{NEW}"
    text = "\n".join(env.fake.lines)
    assert f"Er zeigt jetzt auf {NEW}" in text
    assert f"ln -sfn releases/{OLD} {env.current}" in text


def test_cleanup_that_fails_after_a_good_switch_keeps_the_success(env, monkeypatch):
    updater = env.make()

    def broken():
        raise PermissionError(13, "Keine Berechtigung")

    monkeypatch.setattr(updater, "_drop_old_releases", broken)
    assert updater.update() == 0
    assert os.readlink(env.current) == f"releases/{NEW}"
    assert any("ließen sich nicht aufräumen" in line for line in env.fake.lines)


@pytest.mark.parametrize("folder", ["opt/nodvard-deck", "opt/nodvard-deck/releases"])
def test_refuses_a_redirected_installation(env, tmp_path, folder):
    elsewhere = tmp_path / "anderswo"
    shutil.move(env.root / folder, elsewhere)
    os.symlink(elsewhere, env.root / folder)
    before = sorted(str(p.relative_to(elsewhere)) for p in elsewhere.rglob("*"))
    updater = env.make()
    assert any("Verknüpfung statt eines Ordners" in problem for problem in updater.problems())
    assert updater.update() == 1
    assert any("Verknüpfung statt eines Ordners" in line for line in env.fake.lines)
    assert sorted(str(p.relative_to(elsewhere)) for p in elsewhere.rglob("*")) == before
    assert env.fake.restarts() == [] and env.fake.calls == []
