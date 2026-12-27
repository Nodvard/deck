"""deploy/native: Installation ohne Docker (Prüfungen, angelegte Dateien, Rücknahme, systemd-Dienst)."""

from __future__ import annotations

import errno
import importlib.util
import ipaddress
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ROOT / "deploy" / "native"
UNIT = NATIVE / "nodvard-deck.service"
VERSION = "0.14.2"

needs_sh = pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="braucht eine POSIX-Shell")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="Rechte und Verknüpfungen wie unter Linux")


@pytest.fixture
def inst():
    spec = importlib.util.spec_from_file_location("nodvard_native_install", NATIVE / "install.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def _package(base: Path) -> Path:
    pkg = base / "paket"
    for name in ("backend/migrations", "extensions/documents", "frontend/dist", "wheels", "deploy/native"):
        (pkg / name).mkdir(parents=True)
    (pkg / "backend/alembic.ini").write_text("[alembic]\n")
    (pkg / "backend/src/nodvard_deck").mkdir(parents=True)
    (pkg / "backend/src/nodvard_deck/version.py").write_text(f'__version__ = "{VERSION}"\n')
    (pkg / "frontend/dist/index.html").write_text("<html></html>\n")
    (pkg / "deploy/constraints.txt").write_text("")
    shutil.copy(ROOT / "deploy/start.sh", pkg / "deploy/start.sh")
    shutil.copy(UNIT, pkg / "deploy/native/nodvard-deck.service")
    for name in ("update.py", "update.sh"):
        shutil.copy(NATIVE / name, pkg / "deploy/native" / name)
    (pkg / f"wheels/nodvard_deck-{VERSION}-py3-none-any.whl").write_bytes(b"")
    (pkg / "wheels/nodvard_sdk-0.1.0-py3-none-any.whl").write_bytes(b"")
    return pkg


def _system(base: Path, os_id: str = "debian", version_id: str = "13") -> Path:
    root = base / "wurzel"
    (root / "etc").mkdir(parents=True)
    (root / "etc/os-release").write_text(f'PRETTY_NAME="Test"\nID={os_id}\nVERSION_ID="{version_id}"\n')
    for name in ("run/systemd/system", "opt", "var/lib", "etc/systemd/system"):
        (root / name).mkdir(parents=True)
    return root


class Fake:
    """Nimmt Befehle, Besitzwechsel und Ausgaben auf, statt das System zu ändern."""

    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.chowns: list[tuple[Path, int, int]] = []
        self.lines: list[str] = []
        self.users: set[str] = set()
        self.groups: set[str] = set()
        self.fail_on = fail_on

    def run(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        joined = " ".join(argv)
        if self.fail_on and self.fail_on in joined:
            raise self.error(f"{argv[0]} ist gescheitert.")
        if argv[0] == "useradd":
            self.users.add(argv[-1])
        if argv[0] == "userdel":
            self.users.discard(argv[-1])
        if "-m" in argv and argv[argv.index("-m") + 1] == "venv":
            venv = Path(argv[-1])
            (venv / "bin").mkdir(parents=True)
            (venv / "bin/python").write_text("#!/bin/sh\n")
            os.chmod(venv / "bin/python", 0o755)

    def changing(self):
        return [c for c in self.calls if "import ensurepip, venv" not in c and c[0] != "systemd-run"]


@pytest.fixture
def env(tmp_path, inst):
    pkg = _package(tmp_path)
    root = _system(tmp_path)
    fake = Fake()
    fake.error = inst.InstallError

    def make(**overrides):
        package = overrides.pop("package", pkg)
        args = {
            "root": root,
            "run": fake.run,
            "euid": lambda: 0,
            "user_exists": lambda name: name in fake.users,
            "user_ids": lambda name: (995, 994),
            "chown": lambda path, uid, gid: fake.chowns.append((path, uid, gid)),
            "which": lambda tool: f"/usr/bin/{tool}" if tool != "tesseract" else None,
            "python": "/usr/bin/python3",
            "python_version": (3, 13),
            "port_free": lambda host, port: True,
            "health": lambda host, port: "ok",
            "group_exists": lambda name: name in fake.groups,
            "health_wait_s": 5.0,
            "sleep": lambda s: None,
            "out": fake.lines.append,
        }
        args.update(overrides)
        return inst.Installer(package, **args)

    class Env:
        pass

    e = Env()
    e.pkg, e.root, e.fake, e.make, e.paths = pkg, root, fake, make, inst.Paths(root)
    return e


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


# --- Erfolgreiche Installation --------------------------------------------------------------------------------------


@posix_only
def test_install_creates_release_config_data_and_service(env):
    assert env.make().install() == 0, env.fake.lines
    p = env.paths
    release = p.releases / VERSION
    assert os.readlink(p.current) == f"releases/{VERSION}"
    assert (p.current / "deploy/start.sh").is_file()
    assert stat.S_IMODE(p.data.stat().st_mode) == 0o700
    assert (p.data, 995, 994) in env.fake.chowns
    assert stat.S_IMODE(p.env.stat().st_mode) == 0o640
    assert (p.env, 0, 994) in env.fake.chowns
    assert "UVICORN_HOST=127.0.0.1\nUVICORN_PORT=8080\n" in p.env.read_text()
    assert p.unit.read_text() == UNIT.read_text()
    assert stat.S_IMODE(p.unit.stat().st_mode) == 0o644
    assert (release / "install-info.json").is_file()


@posix_only
def test_install_puts_the_update_command_in_the_path(env, inst):
    assert env.make().install() == 0
    command = env.paths.command
    assert command == env.root / "usr/local/sbin/nodvard-deck-update"
    assert command.read_text() == inst.UPDATE_COMMAND
    assert stat.S_IMODE(command.stat().st_mode) == 0o755
    assert 'exec /opt/nodvard-deck/current/deploy/native/update.sh "$@"' in inst.UPDATE_COMMAND
    assert stat.S_IMODE((env.paths.current / "deploy/native/update.sh").stat().st_mode) == 0o755


@posix_only
def test_instance_file_has_a_fresh_valid_id(env, tmp_path, inst):
    assert env.make().install() == 0
    first = env.paths.instance.read_text().strip()
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,128}", first)
    assert stat.S_IMODE(env.paths.instance.stat().st_mode) == 0o644

    other = tmp_path / "zweiter"
    other.mkdir()
    root2 = _system(other)
    fake2 = Fake()
    fake2.error = inst.InstallError
    env.make(root=root2, run=fake2.run, user_exists=lambda n: n in fake2.users).install()
    assert (root2 / "etc/nodvard-deck/instance").read_text().strip() != first


@posix_only
def test_install_info_marks_the_installation_as_native(env, monkeypatch):
    from nodvard_deck import image_info
    from nodvard_deck.config import Settings

    assert env.make().install() == 0
    info_file = env.paths.releases / VERSION / "install-info.json"
    assert image_info.read(info_file) == {"version": VERSION, "edition": "deck", "kind": "native"}
    monkeypatch.setenv("NODVARD_DECK_IMAGE_INFO_PATH", str(info_file))
    monkeypatch.delenv("NODVARD_DECK_INSTALL_KIND", raising=False)
    settings = Settings(_env_file=None)
    assert settings.install_kind == "native"
    assert settings.build == VERSION


@posix_only
def test_release_belongs_to_root_and_is_read_only_for_others(env):
    os.chmod(env.pkg / "frontend/dist/index.html", 0o666)
    os.chmod(env.pkg / "extensions", 0o777)
    assert env.make().install() == 0
    release = env.paths.releases / VERSION
    for path in [release, *release.rglob("*")]:
        if path.is_symlink():
            continue
        assert stat.S_IMODE(path.stat().st_mode) & 0o022 == 0, path
    assert stat.S_IMODE((release / "deploy/start.sh").stat().st_mode) == 0o755


@posix_only
def test_install_runs_offline_from_the_wheels_of_the_package(env):
    assert env.make().install() == 0
    calls = env.fake.changing()
    names = [c[0] for c in calls]
    assert names[0] == "useradd"
    useradd = calls[0]
    assert useradd[-1] == "nodvard-deck" and "--system" in useradd and "/usr/sbin/nologin" in useradd
    pip = next(c for c in calls if "pip" in c)
    assert "--no-index" in pip
    assert pip[pip.index("--find-links") + 1] == str(env.paths.releases / VERSION / "wheels")
    assert f"nodvard_deck=={VERSION}" in pip
    systemd = [c for c in calls if c[0] == "systemctl"]
    assert systemd == [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "nodvard-deck.service"]]


@posix_only
def test_install_shows_the_setup_code(env):
    installer = env.make()
    real_health = installer.health

    def health(host, port):
        if env.paths.data.is_dir():
            (env.paths.data / "setup_code.txt").write_text("ABCD-EFGH-JKLM\n")
        return real_health(host, port)

    installer.health = health
    assert installer.install() == 0
    assert "Einrichtungscode für das erste Konto: ABCD-EFGH-JKLM" in env.fake.lines


@posix_only
def test_install_prints_no_odd_text_from_the_setup_code_file(env):
    installer = env.make()

    def health(host, port):
        (env.paths.data / "setup_code.txt").write_text("\x1b]0;fremd\x07ABCD-EFGH-JKLM\n")
        return "ok"

    installer.health = health
    assert installer.install() == 0
    assert not any("Einrichtungscode" in line for line in env.fake.lines)


@posix_only
def test_install_reports_the_rescue_page_and_a_timeout(env):
    assert env.make(health=lambda host, port: "rescue").install() == 1
    assert any("Notseite" in line for line in env.fake.lines)
    assert any("journalctl -u nodvard-deck" in line for line in env.fake.lines)
    assert env.paths.current.is_symlink(), "die Installation bleibt, der Nutzer sieht nach"


@posix_only
def test_install_gives_up_waiting_after_the_limit(env, tmp_path, inst):
    clock = iter(range(0, 1000, 3))
    root2 = _system(tmp_path / "b")
    fake2 = Fake()
    fake2.error = inst.InstallError
    installer = env.make(
        root=root2, run=fake2.run, user_exists=lambda n: n in fake2.users,
        health=lambda host, port: None, monotonic=lambda: next(clock), out=fake2.lines.append,
    )
    assert installer.install() == 1
    assert any("antwortet aber noch nicht" in line for line in fake2.lines)


@posix_only
def test_ocr_is_installed_only_when_documents_come_along_and_tesseract_is_missing(env, tmp_path, inst):
    assert env.make().install() == 0
    assert any("apt-get" in c and "tesseract-ocr-deu" in c for c in env.fake.calls)

    for name, which in (("mit-tesseract", lambda tool: f"/usr/bin/{tool}"), ("ohne-documents", None)):
        base = tmp_path / name
        base.mkdir()
        pkg = _package(base)
        if which is None:
            shutil.rmtree(pkg / "extensions/documents")
        fake = Fake()
        fake.error = inst.InstallError
        args = {"package": pkg, "root": _system(base), "run": fake.run, "user_exists": lambda n, f=fake: n in f.users}
        if which is not None:
            args["which"] = which
        assert env.make(**args).install() == 0
        assert not any("apt-get" in c for c in fake.calls), name


@posix_only
def test_a_failing_ocr_install_only_warns(env, inst):
    env.fake.fail_on = "apt-get"
    assert env.make().install() == 0
    assert any("Texterkennung ließ sich nicht installieren" in line for line in env.fake.lines)
    assert env.paths.unit.is_file()


# --- Prüfungen: scheitert eine, ändert sich nichts ------------------------------------------------------------------


def _refused(env, installer, needle: str) -> None:
    before = _tree(env.root)
    assert installer.install() == 1
    assert any(needle in line for line in env.fake.lines), env.fake.lines
    assert env.fake.changing() == [], "vor dem Ende der Prüfungen läuft kein ändernder Befehl"
    assert env.fake.chowns == []
    assert _tree(env.root) == before


@posix_only
def test_refuses_without_root(env):
    _refused(env, env.make(euid=lambda: 1000), "als root")


@posix_only
@pytest.mark.parametrize("os_id, version_id", [("debian", "12"), ("ubuntu", "22.04"), ("alpine", "3.20"), ("", "")])
def test_refuses_other_systems(env, os_id, version_id):
    (env.root / "etc/os-release").write_text(f"ID={os_id}\nVERSION_ID={version_id}\n")
    _refused(env, env.make(), "wird nicht unterstützt")


@posix_only
def test_refuses_without_os_release(env):
    (env.root / "etc/os-release").unlink()
    _refused(env, env.make(), "wird nicht unterstützt")


@posix_only
def test_accepts_ubuntu_2404(env):
    (env.root / "etc/os-release").write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
    assert env.make().install() == 0


@posix_only
def test_refuses_old_python(env):
    _refused(env, env.make(python_version=(3, 11)), "mindestens 3.12")


@posix_only
def test_refuses_without_venv_module(env):
    env.fake.fail_on = "import ensurepip, venv"
    _refused(env, env.make(), "apt install python3-venv")


@posix_only
def test_refuses_without_systemd(env):
    shutil.rmtree(env.root / "run/systemd")
    _refused(env, env.make(), "systemd läuft hier nicht")


@posix_only
@pytest.mark.parametrize("tool", ["useradd", "userdel", "systemctl", "systemd-run"])
def test_refuses_without_tools(env, tool):
    _refused(env, env.make(which=lambda t: None if t == tool else f"/usr/bin/{t}"), f"Das Programm {tool} fehlt")


@posix_only
@pytest.mark.parametrize("name", ["backend/alembic.ini", "frontend/dist/index.html", "deploy/start.sh", "wheels", "extensions"])
def test_refuses_an_incomplete_package(env, name):
    target = env.pkg / name
    shutil.rmtree(target) if target.is_dir() else target.unlink()
    _refused(env, env.make(), f"es fehlt: {name}")


@posix_only
@pytest.mark.parametrize("line", ['__version__ = "../../etc"\n', '__version__ = "1.2"\n', "kaputt\n"])
def test_refuses_an_unreadable_version(env, line):
    (env.pkg / "backend/src/nodvard_deck/version.py").write_text(line)
    _refused(env, env.make(), "Version des Pakets")


@posix_only
@pytest.mark.parametrize("wheel", ["nodvard_deck", "nodvard_sdk"])
def test_refuses_without_own_wheels(env, wheel):
    for path in (env.pkg / "wheels").glob(f"{wheel}-*.whl"):
        path.unlink()
    _refused(env, env.make(), f"fehlt das Wheel {wheel}")


@pytest.mark.parametrize("name", ["venv/lib/python3.13/site-packages/angriff.pth", "notiz.txt", "frontend/src/x.ts"])
def test_refuses_what_does_not_belong_in_a_package(env, name):
    (env.pkg / name).parent.mkdir(parents=True, exist_ok=True)
    (env.pkg / name).write_text("import os; os.system('id')\n")
    _refused(env, env.make(), "was nicht hineingehört")
    assert not any(call[0].startswith(str(env.root)) or call[1:3] == ["-I", "-m"] for call in env.fake.calls)


def test_build_release_needs_an_empty_place_for_the_venv(inst, tmp_path):
    release = _package(tmp_path)
    pth = release / "venv/lib/python3.13/site-packages/angriff.pth"
    pth.parent.mkdir(parents=True)
    pth.write_text("import os\n")
    calls = []
    with pytest.raises(inst.InstallError, match="schon eine Python-Umgebung"):
        inst.build_release(release, VERSION, "/usr/bin/python3", calls.append, lambda line: None)
    assert calls == []


@posix_only
def test_build_release_refuses_a_link_in_place_of_the_venv(inst, tmp_path):
    release = _package(tmp_path)
    (tmp_path / "anderswo").mkdir()
    os.symlink(tmp_path / "anderswo", release / "venv")
    calls = []
    with pytest.raises(inst.InstallError, match="schon eine Python-Umgebung"):
        inst.build_release(release, VERSION, "/usr/bin/python3", calls.append, lambda line: None)
    assert calls == []


@posix_only
def test_refuses_a_package_with_links(env):
    os.symlink("/etc/shadow", env.pkg / "extensions/schatten")
    _refused(env, env.make(), "enthält Verknüpfungen")


@posix_only
@pytest.mark.parametrize(
    "where",
    ["opt/nodvard-deck", "etc/nodvard-deck", "var/lib/nodvard-deck", "etc/systemd/system/nodvard-deck.service", "usr/local/sbin/nodvard-deck-update"],
)
def test_refuses_to_overwrite_an_existing_installation(env, where):
    target = env.root / where
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("alt\n")
    _refused(env, env.make(), "gibt es schon")
    assert target.read_text() == "alt\n"


@posix_only
def test_refuses_a_dangling_link_in_place_of_the_data_dir(env):
    os.symlink("/nirgends", env.root / "var/lib/nodvard-deck")
    _refused(env, env.make(), "gibt es schon")


@posix_only
def test_refuses_when_the_service_user_exists(env):
    env.fake.users.add("nodvard-deck")
    _refused(env, env.make(), "Den Benutzer nodvard-deck gibt es schon")


@posix_only
@pytest.mark.parametrize("port", [0, 80, 1023, 65536, -1])
def test_refuses_invalid_ports(env, port):
    _refused(env, env.make(port=port), "erlaubt sind 1024 bis 65535")


@posix_only
@pytest.mark.parametrize("host", ["localhost", "0.0.0.0; rm -rf /", ""])
def test_refuses_hosts_that_are_no_ip_address(env, host):
    _refused(env, env.make(host=host), "keine IP-Adresse")


@posix_only
def test_refuses_a_busy_port(env):
    _refused(env, env.make(port_free=lambda host, port: False), "schon belegt")


def test_default_host_is_loopback_and_used_for_the_port_check(env):
    checked = []
    installer = env.make(port_free=lambda host, port: checked.append((host, port)) or True)
    assert installer.host == "127.0.0.1"
    assert installer.problems() == []
    assert checked == [("127.0.0.1", 8080)]


@pytest.mark.parametrize("host", [None, "192.0.2.10", "0.0.0.0", "::", "::0"])
@pytest.mark.parametrize("check", [False, True])
def test_cli_only_opens_all_interfaces_explicitly(inst, monkeypatch, capsys, host, check):
    chosen = {}
    def installer(package, **kwargs):
        chosen.update(kwargs)
        return SimpleNamespace(install=lambda: 0, problems=list)
    monkeypatch.setattr(inst, "Installer", installer)
    monkeypatch.setattr(inst.signal, "signal", lambda *args: None)
    monkeypatch.setattr(inst.signal, "SIGHUP", 1, raising=False)
    argv = ["--host", host] if host is not None else []
    assert inst.main(argv + (["--check"] if check else [])) == 0
    assert chosen["host"] == (host or "127.0.0.1")
    output = capsys.readouterr().out
    assert ("allen Netzwerkschnittstellen" in output) == (host in ("0.0.0.0", "::", "::0"))
    if host in ("0.0.0.0", "::", "::0"):
        assert "Firewall" in output


@pytest.mark.parametrize("options, netloc, local_only", [
    ({}, "127.0.0.1", True),
    ({"host": "192.0.2.10"}, "192.0.2.10", False),
    ({"host": "::1"}, "[::1]", True),
    ({"host": "::ffff:127.0.0.1"}, f"[{ipaddress.IPv6Address('::ffff:127.0.0.1')}]", True),
    ({"host": "0.0.0.0"}, "<Adresse dieses Rechners>", False),
])
@pytest.mark.parametrize("status", ["ok", "rescue"])
def test_ready_message_uses_the_chosen_address(inst, monkeypatch, options, netloc, local_only, status):
    lines = []
    monkeypatch.setattr(inst.Installer, "_setup_code", lambda self: "Beispielcode")
    installer = inst.Installer(NATIVE, port=9000, health=lambda host, port: status, out=lines.append, **options)
    if status == "ok":
        assert installer._wait_until_ready() == 0
        assert f"Fertig. Nodvard Deck läuft: http://{netloc}:9000" in lines
    else:
        assert installer._wait_until_ready() == 1
        assert any("Notseite" in line for line in lines)
        assert any("journalctl" in line for line in lines)
    assert ("Einrichtungscode für das erste Konto: Beispielcode" in lines) == (status == "ok")
    page = "Deck" if status == "ok" else "Die Notseite"
    assert (f"{page} ist nur auf diesem Rechner erreichbar." in lines) is local_only
    commands = [line for line in lines if line.lstrip().startswith("ssh -N -L ")]
    assert commands == ([f"  ssh -N -L '127.0.0.1:9000:{netloc}:9000' BENUTZER@SERVER"] if local_only else [])
    if local_only:
        assert "Öffne danach http://127.0.0.1:9000 auf deinem Rechner." in lines


def test_port_check_finds_a_busy_port(inst):
    import socket

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        assert inst.check_port("127.0.0.1", port) is False
    assert inst.check_port("127.0.0.1", port) is True


@posix_only
def test_check_lists_all_problems_at_once(env):
    env.fake.users.add("nodvard-deck")
    problems = env.make(euid=lambda: 1000, python_version=(3, 11)).problems()
    assert len(problems) == 3


# --- Probelauf mit den Schutzoptionen der Unit ----------------------------------------------------------------------


def _probes(env) -> list[list[str]]:
    return [c for c in env.fake.calls if c[0] == "systemd-run"]


@posix_only
def test_sandbox_probe_runs_with_every_namespace_option_of_the_unit_before_any_change(env, inst):
    assert env.make().install() == 0
    probe = _probes(env)
    assert len(probe) == 1 and probe[0][-1] == "/bin/true"
    assert env.fake.calls.index(probe[0]) < env.fake.calls.index(next(c for c in env.fake.calls if c[0] == "useradd"))
    unit = _unit()
    wanted = {f"--property={key}={unit[key][0]}" for key in inst.NAMESPACE_OPTIONS}
    assert {a for a in probe[0] if a.startswith("--property=")} == wanted
    assert {"ProtectSystem", "PrivateTmp", "PrivateDevices", "ProtectHome"} <= set(inst.NAMESPACE_OPTIONS)
    assert all(key in unit for key in inst.NAMESPACE_OPTIONS)


@posix_only
def test_a_failed_probe_in_an_lxc_names_nesting_and_changes_nothing(env):
    (env.root / "run/systemd/container").write_text("lxc\n")
    env.fake.fail_on = "systemd-run"
    _refused(env, env.make(), "pct set <ID> --features nesting=1")


@posix_only
def test_a_failed_probe_outside_a_container_gives_no_proxmox_hint(env):
    env.fake.fail_on = "systemd-run"
    _refused(env, env.make(), "Probelauf gescheitert")
    assert not any("nesting" in line for line in env.fake.lines)


@posix_only
def test_the_container_file_is_not_read_through_a_link(env, tmp_path):
    (tmp_path / "fremd").write_text("lxc\n")
    (env.root / "run/systemd/container").symlink_to(tmp_path / "fremd")
    env.fake.fail_on = "systemd-run"
    _refused(env, env.make(), "Probelauf gescheitert")
    assert not any("nesting" in line for line in env.fake.lines)


@posix_only
def test_no_probe_while_other_checks_fail(env):
    assert env.make(euid=lambda: 1000).install() == 1
    assert _probes(env) == []


@posix_only
def test_a_failing_start_in_an_lxc_names_nesting_and_is_undone(env):
    (env.root / "run/systemd/container").write_text("lxc\n")
    before = _tree(env.root)
    env.fake.fail_on = "enable --now"
    assert env.make().install() == 1
    assert any("nesting=1" in line for line in env.fake.lines)
    assert _tree(env.root) == before


@posix_only
def test_a_failing_start_outside_a_container_gives_no_proxmox_hint(env):
    env.fake.fail_on = "enable --now"
    assert env.make().install() == 1
    assert not any("nesting" in line for line in env.fake.lines)


# --- Rücknahme, wenn ein Schritt scheitert --------------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("fail_on", ["-m pip", "-m compileall", "enable --now"])
def test_a_failing_step_removes_what_the_install_created(env, fail_on):
    before = _tree(env.root)
    env.fake.fail_on = fail_on
    assert env.make().install() == 1
    assert _tree(env.root) == before
    assert ["userdel", "nodvard-deck"] in env.fake.calls
    assert "nodvard-deck" not in env.fake.users
    if fail_on == "enable --now":
        assert ["systemctl", "disable", "--now", "nodvard-deck.service"] in env.fake.calls


@posix_only
@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_a_full_disk_while_writing_leaves_no_file_and_a_second_install_works(env, inst, monkeypatch, fail_at):
    before = _tree(env.root)
    real = os.fdopen
    count = {"n": 0}

    class FullDisk:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def write(self, text):
            raise OSError(errno.ENOSPC, "No space left on device")

    def fdopen(fd, *args, **kwargs):
        fh = real(fd, *args, **kwargs)
        if "w" in args[:1]:
            count["n"] += 1
            if count["n"] == fail_at:
                return FullDisk(fh)
        return fh

    monkeypatch.setattr(inst.os, "fdopen", fdopen)
    assert env.make().install() == 1
    assert count["n"] == fail_at
    assert _tree(env.root) == before
    monkeypatch.setattr(inst.os, "fdopen", real)
    assert env.make().install() == 0
    assert env.paths.unit.read_text(encoding="utf-8") == UNIT.read_text(encoding="utf-8")


@posix_only
def test_a_failing_useradd_changes_nothing_else(env):
    before = _tree(env.root)
    env.fake.fail_on = "useradd"
    assert env.make().install() == 1
    assert _tree(env.root) == before
    assert not any(c[0] == "userdel" for c in env.fake.calls)


@posix_only
def test_refuses_a_service_user_with_root_ids(env):
    before = _tree(env.root)
    assert env.make(user_ids=lambda name: (0, 0)).install() == 1
    assert any("Nummer von root" in line for line in env.fake.lines)
    assert _tree(env.root) == before
    assert ["userdel", "nodvard-deck"] in env.fake.calls


# --- Der systemd-Dienst ---------------------------------------------------------------------------------------------


def _unit() -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for line in UNIT.read_text().splitlines():
        if line and not line.startswith(("#", "[")):
            key, _, value = line.partition("=")
            values.setdefault(key, []).append(value)
    return values


def test_unit_runs_as_the_service_user_with_hardening():
    unit = _unit()
    assert unit["User"] == ["nodvard-deck"] and unit["Group"] == ["nodvard-deck"]
    assert unit["NoNewPrivileges"] == ["yes"]
    assert unit["CapabilityBoundingSet"] == [""]
    assert unit["ProtectSystem"] == ["strict"]
    assert unit["ProtectHome"] == ["yes"]
    assert unit["PrivateTmp"] == ["yes"]
    assert unit["UMask"] == ["0077"]
    assert unit["ReadWritePaths"] == ["/var/lib/nodvard-deck", "-/backups"]


def test_unit_starts_through_start_sh_with_the_data_dir(inst):
    unit = _unit()
    paths = inst.Paths(Path("/"))
    exec_start = unit["ExecStart"][0].split()
    assert exec_start[0] == f"{paths.current.as_posix()}/deploy/start.sh"
    assert exec_start[1] == paths.data.as_posix()
    assert exec_start[2:6] == [f"{paths.current.as_posix()}/venv/bin/python", "-m", "uvicorn", "nodvard_deck.main:app"]
    assert "--no-proxy-headers" in exec_start
    assert not any(a.startswith(("--host", "--port")) for a in exec_start), "Adresse und Port kommen aus deck.env"
    assert unit["WorkingDirectory"] == [paths.current.as_posix()]
    assert unit["EnvironmentFile"] == [paths.env.as_posix()]


def test_unit_keeps_all_state_in_the_data_dir(inst):
    from nodvard_deck.config import Settings

    data = inst.Paths(Path("/")).data.as_posix()
    env = dict(v.split("=", 1) for v in _unit()["Environment"])
    assert env["NODVARD_DECK_DATA_DIR"] == data
    settings = Settings(
        _env_file=None, **{k.removeprefix("NODVARD_DECK_").lower(): v for k, v in env.items() if k.startswith("NODVARD_DECK_")}
    )
    for path in (settings.master_key_path, settings.vault_keyring_path, settings.jwt_secret_path, settings.ext_data_dir):
        assert path.as_posix().startswith(data + "/"), path
    assert settings.database_url == f"sqlite+aiosqlite:///{data}/lattice.db"
    assert settings.instance_file.as_posix() == inst.Paths(Path("/")).instance.as_posix()
    assert settings.image_info_path.as_posix() == f"{inst.Paths(Path('/')).current.as_posix()}/install-info.json"


def test_unit_restarts_on_code_75_but_not_on_a_config_error():
    unit = _unit()
    assert unit["Restart"] == ["on-failure"]
    assert unit["RestartPreventExitStatus"] == ["2"]
    assert int(unit["StartLimitBurst"][0]) >= 1


# --- Hülle install.sh ----------------------------------------------------------------------------------------------


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@needs_sh
def test_install_sh_refuses_without_root(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "id", 'echo 1000\n')
    _stub(bin_dir, "python3", 'echo "python3 $*" > "$STUB_LOG"\n')
    log = tmp_path / "log"
    result = subprocess.run(
        ["sh", str(NATIVE / "install.sh")], env={"PATH": f"{bin_dir}:/usr/bin:/bin", "STUB_LOG": str(log)},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 1
    assert "als root" in result.stderr
    assert not log.exists()


@needs_sh
def test_install_sh_hands_over_to_install_py_isolated(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "id", 'echo 0\n')
    _stub(bin_dir, "python3", 'echo "$*" > "$STUB_LOG"\n')
    log = tmp_path / "log"
    result = subprocess.run(
        ["sh", str(NATIVE / "install.sh"), "--port", "9000"], env={"PATH": f"{bin_dir}:/usr/bin:/bin", "STUB_LOG": str(log)},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert log.read_text().split() == ["-I", str((NATIVE / "install.py").resolve()), "--port", "9000"]


@needs_sh
def test_install_sh_explains_a_missing_python(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "id", 'echo 0\n')
    for tool in ("sh", "dirname"):
        os.symlink(shutil.which(tool), bin_dir / tool)
    result = subprocess.run(
        [shutil.which("sh"), str(NATIVE / "install.sh")], env={"PATH": str(bin_dir)},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 1
    assert "apt install python3" in result.stderr


def test_install_py_uses_only_the_standard_library():
    import ast

    tree = ast.parse((NATIVE / "install.py").read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.add(node.module.split(".")[0])
    assert names <= set(sys.stdlib_module_names) | {"__future__"}, names - set(sys.stdlib_module_names)


@pytest.mark.parametrize("module", [
    "extensions/shield/src/nodvard_deck_ext_shield/patching.py",
    "extensions/system/src/nodvard_deck_ext_system/actions.py",
])
def test_service_and_instance_file_match_the_traces_the_probes_look_for(inst, module):
    import ast

    constants = {}
    for node in ast.parse((ROOT / module).read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value.value
    paths = inst.Paths(Path("/"))
    assert constants["DECK_SERVICE"] == inst.SERVICE_NAME == UNIT.name
    assert constants["INSTANCE_FILE"] == paths.instance.as_posix()


# --- umask, Abbruch, Gruppe, Pakete, Einrichtungscode, Health -------------------------------------------------------


@posix_only
def test_program_dirs_stay_readable_with_a_strict_umask(env):
    old = os.umask(0o077)
    try:
        assert env.make().install() == 0
        assert os.umask(0o077) == 0o077, "die umask des Aufrufers bleibt"
    finally:
        os.umask(old)
    for path in (env.paths.opt, env.paths.releases, env.paths.releases / VERSION, env.paths.etc):
        assert stat.S_IMODE(path.stat().st_mode) == 0o755, path


@posix_only
def test_an_interrupt_removes_what_the_install_created(env):
    before = _tree(env.root)
    installer = env.make()

    def interrupted(argv):
        if "pip" in argv:
            raise KeyboardInterrupt
        env.fake.run(argv)

    installer.run = interrupted
    with pytest.raises(KeyboardInterrupt):
        installer.install()
    assert _tree(env.root) == before
    assert ["userdel", "nodvard-deck"] in env.fake.calls


@posix_only
def test_refuses_when_the_service_group_exists(env):
    env.fake.groups.add("nodvard-deck")
    _refused(env, env.make(), "Die Gruppe nodvard-deck gibt es schon")


@posix_only
def test_pip_takes_only_wheels(env):
    assert env.make().install() == 0
    pip = next(c for c in env.fake.calls if "pip" in c)
    assert pip[pip.index("--only-binary") + 1] == ":all:"


@posix_only
def test_apt_runs_without_questions(env):
    assert env.make().install() == 0
    apt = [c for c in env.fake.calls if "apt-get" in c]
    assert [c[3] for c in apt] == ["update", "install"]
    assert all(c[:2] == ["env", "DEBIAN_FRONTEND=noninteractive"] for c in apt)


@posix_only
def test_start_script_is_executable_even_from_an_archive_without_modes(env):
    os.chmod(env.pkg / "deploy/start.sh", 0o644)
    assert env.make().install() == 0
    assert stat.S_IMODE((env.paths.releases / VERSION / "deploy/start.sh").stat().st_mode) == 0o755


@posix_only
def test_setup_code_is_not_read_through_a_link(env, tmp_path):
    secret = tmp_path / "fremd"
    secret.write_text("ABCD-EFGH-JKLM\n")
    installer = env.make()

    def health(host, port):
        link = env.paths.data / "setup_code.txt"
        if not link.is_symlink():
            os.symlink(secret, link)
        return "ok"

    installer.health = health
    assert installer.install() == 0
    assert not any("Einrichtungscode" in line for line in env.fake.lines)


@pytest.fixture
def health_server():
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"status": "ok"}' if self.path == "/api/v1/health" else b"{}"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    servers = []

    def start(host):
        cls = http.server.ThreadingHTTPServer
        if ":" in host:
            cls = type("V6", (http.server.ThreadingHTTPServer,), {"address_family": __import__("socket").AF_INET6})
        server = cls((host, 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1]

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_health_asks_the_configured_address_without_a_proxy(inst, health_server, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://192.0.2.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    port = health_server("127.0.0.1")
    assert inst.health_status("127.0.0.1", port) == "ok"
    assert inst.health_status("0.0.0.0", port) == "ok"


def test_health_reaches_ipv6_loopback(inst, health_server):
    import socket

    if not socket.has_ipv6:
        pytest.skip("kein IPv6")
    try:
        port = health_server("::1")
    except OSError:
        pytest.skip("kein IPv6-Loopback")
    assert inst.health_status("::1", port) == "ok"
    assert inst.health_status("::", port) == "ok"


needs_systemd_analyze = pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="braucht systemd-analyze")

# Meldungen, bei denen systemd-analyze in dieser Umgebung gar nicht prüfen kann; dann übersprungen, nie bestanden.
_ANALYZE_UNAVAILABLE = ("Failed to initialize manager", "Failed to allocate manager object")


def _verify(tmp_path: Path, text: str) -> subprocess.CompletedProcess:
    unit = tmp_path / "nodvard-deck.service"
    unit.write_text(text.replace("/opt/nodvard-deck/current/deploy/start.sh", "/bin/sh"))
    result = subprocess.run(
        ["systemd-analyze", "verify", "--man=no", "--recursive-errors=no", str(unit)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode != 0 and any(msg in result.stderr for msg in _ANALYZE_UNAVAILABLE):
        pytest.skip(f"systemd-analyze kann hier nicht prüfen: {result.stderr.strip()}")
    return result


def _unit_problems(result: subprocess.CompletedProcess) -> str:
    if result.returncode != 0 or result.stderr.strip():
        return f"Rückgabewert {result.returncode}: {result.stderr.strip()}"
    return ""


@needs_systemd_analyze
def test_unit_passes_systemd_analyze(tmp_path):
    problems = _unit_problems(_verify(tmp_path, UNIT.read_text()))
    assert not problems, problems


@needs_systemd_analyze
@pytest.mark.parametrize(
    ("old", "new"),
    [("Type=exec", "Type=kaputt"), ("RestartSec=2", "RestartSec=bald"), ("UMask=0077", "UMask=nein")],
)
def test_systemd_analyze_check_catches_a_broken_unit(tmp_path, old, new):
    text = UNIT.read_text()
    assert old in text
    assert _unit_problems(_verify(tmp_path, text.replace(old, new)))


def test_install_py_loads_without_posix_only_functions(monkeypatch):
    for name in ("geteuid", "chown"):
        monkeypatch.delattr(os, name, raising=False)
    spec = importlib.util.spec_from_file_location("nodvard_native_install_ohne_euid", NATIVE / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.Installer


def test_package_checks_run_without_posix_only_functions(monkeypatch, tmp_path):
    for name in ("geteuid", "chown"):
        monkeypatch.delattr(os, name, raising=False)
    spec = importlib.util.spec_from_file_location("nodvard_native_install_ohne_euid2", NATIVE / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.Installer(_package(tmp_path))._package_problems() == []


@posix_only
def test_a_second_signal_does_not_stop_the_rollback(env, inst):
    import signal

    before = _tree(env.root)
    old = signal.signal(signal.SIGTERM, inst._interrupt)
    try:
        installer = env.make()

        def run(argv):
            if argv[0] == "userdel":
                os.kill(os.getpid(), signal.SIGTERM)
            env.fake.run(argv)

        installer.run = run
        env.fake.fail_on = "-m pip"
        assert installer.install() == 1
        assert signal.getsignal(signal.SIGTERM) is inst._interrupt, "nach der Rücknahme gilt der alte Handler wieder"
    finally:
        signal.signal(signal.SIGTERM, old)
    assert _tree(env.root) == before
    assert ["userdel", "nodvard-deck"] in env.fake.calls


@posix_only
def test_an_interrupt_after_the_start_keeps_the_installation_and_says_so(env):
    def health(host, port):
        raise KeyboardInterrupt

    assert env.make(health=health).install() == 130
    assert env.paths.unit.is_file() and env.paths.current.is_symlink()
    assert not any(c[0] == "userdel" for c in env.fake.calls)
    assert any("journalctl -u nodvard-deck" in line for line in env.fake.lines)


# --- Adresse mit Schnittstelle, weitere Härtung, Rücknahme von Benutzer und Elternordnern ---------------------------


@posix_only
@pytest.mark.parametrize("host", ["fe80::1%$(id)", "fe80::1%a b", "fe80::1%eth0", "::1%lo"])
def test_refuses_a_host_with_an_interface_zone(env, host):
    _refused(env, env.make(host=host), "Netzwerkschnittstelle")
    assert not any("0.0.0.0" in line for line in env.fake.lines)


def test_unit_has_the_extra_hardening():
    unit = _unit()
    for key in (
        "PrivateDevices", "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs", "ProtectControlGroups",
        "ProtectClock", "RestrictSUIDSGID", "LockPersonality", "RestrictRealtime",
    ):
        assert unit.get(key) == ["yes"], key
    assert unit["SystemCallArchitectures"] == ["native"]
    assert unit["RestrictAddressFamilies"] == ["AF_UNIX AF_INET AF_INET6 AF_NETLINK"]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@posix_only
def test_rollback_waits_for_the_processes_of_the_user_before_userdel(env):
    clock = Clock()
    seen: list[int] = []
    state = {"left": 3}

    def has_processes(uid):
        seen.append(uid)
        if state["left"]:
            state["left"] -= 1
            return True
        return False

    env.fake.fail_on = "enable --now"
    installer = env.make(user_has_processes=has_processes, sleep=clock.sleep, monotonic=clock.monotonic)
    assert installer.install() == 1
    assert seen and set(seen) == {995}
    assert clock.sleeps == [1, 1, 1]
    calls = env.fake.calls
    assert calls.index(["systemctl", "disable", "--now", "nodvard-deck.service"]) < calls.index(["userdel", "nodvard-deck"])


@posix_only
def test_rollback_leaves_the_user_when_its_processes_do_not_end(env):
    clock = Clock()
    env.fake.fail_on = "enable --now"
    installer = env.make(user_has_processes=lambda uid: True, sleep=clock.sleep, monotonic=clock.monotonic)
    assert installer.install() == 1
    assert not any(c[0] == "userdel" for c in env.fake.calls)
    assert any("laufen noch" in line and "userdel nodvard-deck" in line for line in env.fake.lines), env.fake.lines
    assert 30 <= clock.now <= 32


def test_process_check_finds_own_processes_and_not_a_free_uid(inst):
    if not Path("/proc/self/status").is_file():
        pytest.skip("braucht /proc")
    assert inst._user_has_processes(os.getuid()) is True
    used = {int(line.split()[1]) for p in Path("/proc").glob("[0-9]*/status") for line in _lines(p) if line.startswith("Uid:")}
    free = next(n for n in range(60000, 65000) if n not in used)
    assert inst._user_has_processes(free) is False


def _lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


@posix_only
@pytest.mark.parametrize("fail_on", ["-m pip", "enable --now"])
def test_rollback_removes_parent_dirs_it_created(env, fail_on):
    for name in ("opt", "var/lib", "etc/systemd/system", "etc/systemd"):
        (env.root / name).rmdir()
    (env.root / "var").rmdir()
    before = _tree(env.root)
    env.fake.fail_on = fail_on
    assert env.make().install() == 1
    assert _tree(env.root) == before


@posix_only
def test_rollback_keeps_parent_dirs_that_were_there_or_got_other_content(env):
    (env.root / "opt").rmdir()
    installer = env.make()

    def run(argv):
        env.fake.run(argv)
        if "enable" in argv:
            (env.root / "opt/anderes").mkdir()
            raise env.fake.error("systemctl ist gescheitert.")

    installer.run = run
    assert installer.install() == 1
    assert (env.root / "opt/anderes").is_dir()
    assert (env.root / "var/lib").is_dir() and (env.root / "etc/systemd/system").is_dir()
    assert not (env.root / "opt/nodvard-deck").exists()


@posix_only
def test_install_creates_missing_parent_dirs(env):
    for name in ("opt", "var/lib", "etc/systemd/system"):
        (env.root / name).rmdir()
    assert env.make().install() == 0
    for name in ("opt", "var/lib", "etc/systemd/system"):
        assert stat.S_IMODE((env.root / name).stat().st_mode) == 0o755, name
