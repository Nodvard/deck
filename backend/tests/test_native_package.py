"""scripts/build_native_package.py: Inhalt, Wheels und Archiv des Pakets für die Installation ohne Docker."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "build_native_package.py"
VERSION = "0.14.2"
MTIME = 1_790_000_000

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="Rechte und Verknüpfungen wie unter Linux")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def pkg():
    yield _load(SCRIPT, "nodvard_build_native_package")
    sys.modules.pop("nodvard_build_native_package", None)


@pytest.fixture
def inst():
    yield _load(ROOT / "deploy/native/install.py", "nodvard_native_install_for_package")
    sys.modules.pop("nodvard_native_install_for_package", None)


TRACKED = [
    "LICENSE",
    "LICENSE-ZUSATZ.md",
    "THIRD_PARTY_LICENSES",
    "README.md",
    "docs/13-INSTALLATION.md",
    "backend/alembic.ini",
    "backend/pyproject.toml",
    "backend/migrations/env.py",
    "backend/src/nodvard_deck/__init__.py",
    "backend/src/nodvard_deck/version.py",
    "backend/tests/test_beispiel.py",
    "sdk/python/pyproject.toml",
    "sdk/python/nodvard_sdk/__init__.py",
    "extensions/_shared/frontend/src/ui.tsx",
    "extensions/system/extension.toml",
    "extensions/system/frontend/build.mjs",
    "extensions/system/frontend/dist/index.js",
    "extensions/network/extension.toml",
    "extensions/hello-world/extension.toml",
    "deploy/start.sh",
    "deploy/constraints.txt",
    "deploy/native/install.sh",
    "deploy/native/install.py",
    "deploy/native/update.sh",
    "deploy/native/update.py",
    "deploy/native/nodvard-deck.service",
    "deploy/Dockerfile",
]


def _repo(base: Path) -> Path:
    repo = base / "repo"
    for rel in TRACKED:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if (ROOT / rel).is_file() and rel.startswith("deploy/"):
            shutil.copyfile(ROOT / rel, target)
        else:
            target.write_text(f"{rel}\n", encoding="utf-8")
    (repo / "backend/src/nodvard_deck/version.py").write_text(f'__version__ = "{VERSION}"\n', encoding="utf-8")
    (repo / "frontend/dist/assets").mkdir(parents=True)
    (repo / "frontend/dist/index.html").write_text("<html></html>\n", encoding="utf-8")
    (repo / "frontend/dist/assets/app.js").write_text("app\n", encoding="utf-8")
    # Liegt im Arbeitsordner, Git kennt es nicht.
    (repo / ".env").write_text("GEHEIM=1\n", encoding="utf-8")
    (repo / "backend/src/nodvard_deck/lokal.txt").write_text("nur hier\n", encoding="utf-8")
    (repo / "extensions/system/__pycache__").mkdir()
    (repo / "extensions/system/__pycache__/a.cpython-312.pyc").write_bytes(b"\0")
    return repo


class FakePip:
    """Legt bei `pip wheel` die eigenen Wheels an und nimmt alle Aufrufe auf."""

    def __init__(self, fail_on: str | None = None, extra: tuple[str, ...] = ()) -> None:
        self.calls: list[list[str]] = []
        self.own_version = VERSION
        self.fail_on = fail_on
        self.extra = extra
        self.error: type[Exception] = Exception

    def __call__(self, argv) -> None:
        argv = list(argv)
        self.calls.append(argv)
        if self.fail_on and self.fail_on in " ".join(argv):
            raise self.error("pip ist gescheitert.")
        if argv[3] == "wheel":
            wheels = Path(argv[argv.index("--wheel-dir") + 1])
            (wheels / f"nodvard_deck-{self.own_version}-py3-none-any.whl").write_bytes(b"deck")
            (wheels / "nodvard_sdk-0.1.0-py3-none-any.whl").write_bytes(b"sdk")
        if argv[3] == "download":
            dest = Path(argv[argv.index("--dest") + 1])
            (dest / "idna-3.20-py3-none-any.whl").write_bytes(b"idna")
            for name in self.extra:
                (dest / name).write_bytes(b"x")


@pytest.fixture
def setup(tmp_path, pkg):
    repo = _repo(tmp_path)
    pip = FakePip()
    pip.error = pkg.BuildError
    out = tmp_path / "aus"

    def build(arch="amd64", **overrides):
        args = {"repo": repo, "run": pip, "tracked": lambda r: list(TRACKED), "mtime": lambda r: MTIME, "python": "/usr/bin/python3",
                "changes": lambda r: []}
        args.update(overrides)
        return pkg.build(arch, out, **args)

    class S:
        pass

    s = S()
    s.repo, s.pip, s.out, s.build = repo, pip, out, build
    return s


def _members(archive: Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(archive) as tar:
        return {m.name: m for m in tar.getmembers()}


# --- Inhalt ---------------------------------------------------------------------------------------------------------


@posix_only
def test_package_has_what_the_installer_needs(setup, inst, tmp_path):
    archive = setup.build()
    assert archive.name == f"nodvard-deck-{VERSION}-linux-amd64.tar.gz"
    with tarfile.open(archive) as tar:
        tar.extractall(tmp_path / "aus-gepackt", filter="data")
    package = tmp_path / "aus-gepackt" / f"nodvard-deck-{VERSION}"
    installer = inst.Installer(package, which=lambda tool: None)
    assert installer._package_problems() == []
    assert installer.version == VERSION


@posix_only
def test_only_files_known_to_git_and_the_built_frontend_go_in(setup):
    names = set(_members(setup.build()))
    top = f"nodvard-deck-{VERSION}"
    files = {n.removeprefix(top + "/") for n in names if n != top}
    assert "frontend/dist/assets/app.js" in files
    assert "extensions/system/frontend/dist/index.js" in files
    assert "deploy/native/install.py" in files
    assert {"LICENSE", "LICENSE-ZUSATZ.md", "THIRD_PARTY_LICENSES"} <= files
    for left_out in (
        ".env", "backend/src/nodvard_deck/lokal.txt", "README.md", "docs/13-INSTALLATION.md", "deploy/Dockerfile",
        "backend/tests/test_beispiel.py", "sdk/python/pyproject.toml",
        "extensions/network/extension.toml", "extensions/hello-world/extension.toml",
        "extensions/system/__pycache__/a.cpython-312.pyc",
    ):
        assert left_out not in files, left_out


def test_selection_skips_caches_build_leftovers_and_the_left_out_modules(pkg):
    tracked = [
        "extensions/docker/__init__.py",
        "extensions/docker/__pycache__/x.pyc",
        "extensions/docker/frontend/node_modules/a.js",
        "backend/src/nodvard_deck.egg-info/PKG-INFO",
        "extensions/network/extension.toml",
        "extensions/hello-world/x.py",
        "backend/srcx/datei.py",
    ]
    assert pkg.select(tracked, pkg.PACKAGE_PARTS) == ["extensions/docker/__init__.py"]


@posix_only
def test_a_link_in_the_built_frontend_stops_the_build(setup, pkg):
    (setup.repo / "frontend/dist/geheim").symlink_to(setup.repo / ".env")
    with pytest.raises(pkg.BuildError, match="Verknüpfung"):
        setup.build()
    assert not setup.out.exists()


@posix_only
def test_a_tracked_file_that_is_a_link_stops_the_build(setup, pkg):
    target = setup.repo / "extensions/system/extension.toml"
    target.unlink()
    target.symlink_to(setup.repo / ".env")
    with pytest.raises(pkg.BuildError, match="Verknüpfung"):
        setup.build()
    assert not setup.out.exists()


def test_without_the_built_frontend_nothing_is_built(setup, pkg):
    (setup.repo / "frontend/dist/index.html").unlink()
    with pytest.raises(pkg.BuildError, match="npm run build"):
        setup.build()
    assert setup.pip.calls == []


def test_without_a_built_extension_bundle_nothing_is_built(setup, pkg):
    (setup.repo / "extensions/system/frontend/dist/index.js").unlink()
    with pytest.raises(pkg.BuildError, match=r"extensions/system/frontend/dist/index.js \(node scripts/build_extension_frontends"):
        setup.build()
    assert setup.pip.calls == []


# --- Wheels ---------------------------------------------------------------------------------------------------------


def test_dependencies_come_pinned_one_by_one_without_asking_the_index_for_own_packages(setup):
    setup.build()
    downloads = [c for c in setup.pip.calls if c[3] == "download"]
    assert [c[c.index("--python-version") + 1] for c in downloads] == ["3.12", "3.13"]
    for call in downloads:
        assert "--no-deps" in call
        assert call[call.index("--only-binary") + 1] == ":all:"
        constraints = Path(call[call.index("-r") + 1])
        assert constraints.is_absolute()
        assert constraints.parts[-3:] == (f"nodvard-deck-{VERSION}", "deploy", "constraints.txt")
        paths = {call.index(flag) + 1 for flag in ("--dest", "-r")}
        rest = [arg for i, arg in enumerate(call[1:], start=1) if i not in paths]
        assert not any("nodvard" in arg.lower() for arg in rest), call


def test_own_wheels_are_built_from_the_sources_without_dependencies(setup):
    setup.build()
    wheel = next(c for c in setup.pip.calls if c[3] == "wheel")
    assert "--no-deps" in wheel
    assert [Path(a).name for a in wheel[-2:]] == ["python", "backend"]


def test_build_runs_without_posix_only_functions(setup, monkeypatch):
    for name in ("geteuid", "chown"):
        monkeypatch.delattr("os." + name, raising=False)
    assert setup.build().is_file()


@pytest.mark.parametrize("arch, machine, other", [("amd64", "x86_64", "aarch64"), ("arm64", "aarch64", "x86_64")])
def test_wheels_match_the_architecture_and_the_glibc_of_ubuntu_2404(setup, arch, machine, other):
    setup.build(arch)
    for call in (c for c in setup.pip.calls if c[3] in ("download", "install")):
        tags = [call[i + 1] for i, a in enumerate(call) if a == "--platform"]
        assert tags and all(t.endswith("_" + machine) for t in tags), tags
        assert not any(other in t for t in tags)
        assert "manylinux_2_39_" + machine in tags and "manylinux_2_40_" + machine not in tags


def test_resolution_is_checked_offline_for_every_python(setup):
    setup.build()
    checks = [c for c in setup.pip.calls if c[3] == "install"]
    assert [c[c.index("--python-version") + 1] for c in checks] == ["3.12", "3.13"]
    for call in checks:
        assert "--no-index" in call and "--dry-run" in call
        assert call[-2:] == ["nodvard_sdk", f"nodvard_deck=={VERSION}"]


def test_a_failed_offline_check_leaves_no_package(setup, pkg):
    setup.pip.fail_on = "--dry-run"
    with pytest.raises(pkg.BuildError):
        setup.build()
    assert not setup.out.exists()


def _wheel(folder: Path, name: str, version: str, requires: tuple[str, ...] = ()) -> None:
    import zipfile

    info = f"{name}-{version}.dist-info"
    files = {
        f"{name}/__init__.py": "",
        f"{info}/METADATA": "".join(
            [f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"] + [f"Requires-Dist: {r}\n" for r in requires]
        ),
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    files[f"{info}/RECORD"] = "".join(f"{n},,\n" for n in [*files, f"{info}/RECORD"])
    with zipfile.ZipFile(folder / f"{name}-{version}-py3-none-any.whl", "w") as whl:
        for member, text in files.items():
            whl.writestr(member, text)


class RealResolver(FakePip):
    """Legt gültige kleine Wheels an und lässt die Offline-Prüfung vom echten pip machen."""

    def __init__(self, pkg, idna: str | None = "3.20", broken_deck: bool = False) -> None:
        super().__init__()
        self.pkg, self.idna, self.broken_deck = pkg, idna, broken_deck

    def __call__(self, argv) -> None:
        argv = list(argv)
        self.calls.append(argv)
        if argv[3] == "wheel":
            wheels = Path(argv[argv.index("--wheel-dir") + 1])
            _wheel(wheels, "nodvard_sdk", "0.1.0")
            _wheel(wheels, "nodvard_deck", VERSION, ("nodvard_sdk", "idna"))
            if self.broken_deck:
                (wheels / f"nodvard_deck-{VERSION}-py3-none-any.whl").write_bytes(b"deck")
        elif argv[3] == "download":
            if self.idna:
                _wheel(Path(argv[argv.index("--dest") + 1]), "idna", self.idna)
        else:
            self.pkg._run(argv)


def test_real_offline_resolution_accepts_a_complete_set_of_wheels(setup, pkg):
    pytest.importorskip("pip")
    resolver = RealResolver(pkg)
    assert setup.build(run=resolver, python=sys.executable).is_file()
    assert len([c for c in resolver.calls if c[3] == "install"]) == 2


@pytest.mark.parametrize("resolver", [
    {"idna": None},
    {"idna": "3.19"},
    {"broken_deck": True},
], ids=["abhaengigkeit-fehlt", "abhaengigkeit-passt-nicht-zu-constraints", "wheel-ungueltig"])
def test_real_offline_resolution_stops_the_build(setup, pkg, resolver):
    pytest.importorskip("pip")
    with pytest.raises(pkg.BuildError, match="pip install"):
        setup.build(run=RealResolver(pkg, **resolver), python=sys.executable)
    assert not setup.out.exists()


def test_every_pip_call_ignores_the_settings_of_the_build_machine(setup):
    setup.build()
    assert {c[3] for c in setup.pip.calls} == {"wheel", "download", "install"}
    assert all("--isolated" in c for c in setup.pip.calls)


def test_real_offline_check_ignores_find_links_from_the_environment(setup, pkg, tmp_path, monkeypatch):
    pytest.importorskip("pip")
    elsewhere = tmp_path / "fremde-wheels"
    elsewhere.mkdir()
    _wheel(elsewhere, "idna", "3.20")
    monkeypatch.setenv("PIP_FIND_LINKS", str(elsewhere))
    with pytest.raises(pkg.BuildError, match="pip install"):
        setup.build(run=RealResolver(pkg, idna=None), python=sys.executable)
    assert not setup.out.exists()


def test_own_wheels_are_built_with_pinned_setuptools(setup, pkg):
    import tomllib

    setup.build()
    wheel = next(c for c in setup.pip.calls if c[3] == "wheel")
    assert Path(wheel[wheel.index("--build-constraint") + 1]) == pkg.BUILD_CONSTRAINTS
    pins = [line for line in pkg.BUILD_CONSTRAINTS.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    assert len(pins) == 1 and re.fullmatch(r"setuptools==(\d+)\.\d+\.\d+", pins[0])
    major = int(pins[0].split("==")[1].split(".")[0])
    for project in ("backend/pyproject.toml", "sdk/python/pyproject.toml"):
        requires = tomllib.loads((ROOT / project).read_text(encoding="utf-8"))["build-system"]["requires"]
        assert requires == ["setuptools>=77"] and major >= 77, project
    assert pkg.select([pkg.BUILD_CONSTRAINTS.relative_to(ROOT).as_posix()], pkg.PACKAGE_PARTS) == []


def test_a_working_tree_that_differs_from_the_commit_stops_the_build(setup, pkg):
    changed = [" M backend/src/nodvard_deck/main.py", "M  deploy/native/install.py"]
    with pytest.raises(pkg.BuildError, match="weicht vom Commit ab.*backend/src/nodvard_deck/main.py, deploy/native/install.py"):
        setup.build(changes=lambda r: changed)
    assert setup.pip.calls == []
    assert not setup.out.exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="braucht git")
def test_changed_files_finds_edits_but_not_untracked_files(pkg, tmp_path):
    repo = tmp_path / "git"
    repo.mkdir()
    env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PATH": os.environ.get("PATH", "")}

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)

    git("init", "-q")
    (repo / "a.txt").write_text("a\n")
    git("add", "a.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "-m", "a")
    (repo / "neu.txt").write_text("nur hier\n")
    assert pkg.changed_files(repo) == []
    (repo / "a.txt").write_text("b\n")
    assert pkg.changed_files(repo) == [" M a.txt"]


@pytest.mark.parametrize("extra", [
    "nodvard_deck-9.9.9-py3-none-any.whl",
    "nodvard_sdk-9.9.9-py3-none-any.whl",
    "nodvard_deck_ext_fremd-1.0-py3-none-any.whl",
    "idna-3.20.tar.gz",
])
def test_foreign_own_wheels_or_sources_stop_the_build(setup, pkg, extra):
    setup.pip.extra = (extra,)
    with pytest.raises(pkg.BuildError):
        setup.build()
    assert not setup.out.exists()


def test_an_own_wheel_of_another_version_stops_the_build(setup, pkg):
    setup.pip.own_version = "0.14.1"
    with pytest.raises(pkg.BuildError, match="eigenen Wheels"):
        setup.build()
    assert not setup.out.exists()


def test_a_prerelease_gets_no_package(setup, pkg):
    (setup.repo / "backend/src/nodvard_deck/version.py").write_text('__version__ = "0.15.0-rc.1"\n', encoding="utf-8")
    with pytest.raises(pkg.BuildError, match="Vorabversion"):
        setup.build()
    assert setup.pip.calls == []


def test_a_package_the_installer_would_refuse_is_not_written(setup, pkg):
    with pytest.raises(pkg.BuildError, match="abgelehnt"):
        setup.build(tracked=lambda r: [t for t in TRACKED if t != "backend/alembic.ini"])
    assert not setup.out.exists()


@posix_only
def test_a_hidden_file_in_the_built_frontend_stops_the_build(setup, pkg):
    (setup.repo / "frontend/dist/.env").write_text("GEHEIM=1\n", encoding="utf-8")
    with pytest.raises(pkg.BuildError, match="versteckte Datei"):
        setup.build()
    assert not setup.out.exists()


@pytest.mark.parametrize("arch, pythons", [("x86", ("3.12",)), ("amd64", ("3.11",)), ("amd64; ls", ("3.12",))])
def test_unknown_architecture_or_python_is_refused(setup, pkg, arch, pythons):
    with pytest.raises(pkg.BuildError):
        setup.build(arch, pythons=pythons)
    assert setup.pip.calls == []


# --- Archiv ---------------------------------------------------------------------------------------------------------


@posix_only
def test_archive_entries_belong_to_root_with_fixed_modes_and_time(setup):
    (setup.repo / "deploy/native/install.py").chmod(0o777)
    (setup.repo / "deploy/start.sh").chmod(0o600)
    members = _members(setup.build())
    top = f"nodvard-deck-{VERSION}"
    assert members[top].isdir()
    for name, member in members.items():
        assert name == top or name.startswith(top + "/"), name
        assert (member.uid, member.gid, member.uname, member.gname, member.mtime) == (0, 0, "root", "root", MTIME)
        assert member.isdir() or member.isfile(), name
        if member.isdir():
            assert member.mode == 0o755, name
    executable = {f"{top}/deploy/start.sh", f"{top}/deploy/native/install.sh", f"{top}/deploy/native/update.sh"}
    for name, member in members.items():
        if member.isfile():
            assert member.mode == (0o755 if name in executable else 0o644), name


@posix_only
def test_same_content_gives_the_same_archive(setup):
    first = setup.build().read_bytes()
    (setup.repo / "frontend/dist/index.html").touch()
    assert setup.build().read_bytes() == first


@posix_only
def test_checksum_file_fits_sha256sum(setup):
    archive = setup.build()
    line = (archive.parent / (archive.name + ".sha256")).read_text(encoding="utf-8")
    assert line == f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n"
    if shutil.which("sha256sum"):
        result = subprocess.run(["sha256sum", "-c", archive.name + ".sha256"], check=False, cwd=archive.parent, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr


def _checksum_like_windows(pkg, tmp_path, monkeypatch) -> Path:
    archive = tmp_path / f"nodvard-deck-{VERSION}-linux-amd64.tar.gz"
    archive.write_bytes(b"paket")
    plain = Path.write_text

    def like_windows(self, data, encoding=None, errors=None, newline=None):
        return plain(self, data, encoding=encoding, errors=errors, newline="\r\n")

    monkeypatch.setattr(Path, "write_text", like_windows)
    pkg.write_checksum(archive)
    return archive


def test_checksum_is_written_with_lf_on_every_system(pkg, tmp_path, monkeypatch):
    archive = _checksum_like_windows(pkg, tmp_path, monkeypatch)
    checksum = archive.with_name(archive.name + ".sha256")
    assert checksum.read_bytes() == f"{hashlib.sha256(b'paket').hexdigest()}  {archive.name}\n".encode()


@posix_only
def test_checksum_is_accepted_by_the_updater(pkg, tmp_path, monkeypatch):
    archive = _checksum_like_windows(pkg, tmp_path, monkeypatch)
    upd = _load(ROOT / "deploy/native/update.py", "nodvard_native_update_for_package")
    try:
        assert upd.Updater(archive, root=tmp_path)._checksum_problems() == []
    finally:
        sys.modules.pop("nodvard_native_update_for_package", None)


def test_main_reports_an_error_with_exit_code_1(pkg, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise pkg.BuildError("kaputt")

    monkeypatch.setattr(pkg, "build", fail)
    assert pkg.main(["--arch", "amd64", "--out", "x"]) == 1
    assert "FEHLER: kaputt" in capsys.readouterr().err


def test_supported_pythons_match_the_systems_of_the_installer(pkg, inst):
    assert inst.SUPPORTED_SYSTEMS == (("debian", "13"), ("ubuntu", "24.04"))
    assert pkg.PYTHONS == ("3.12", "3.13")
    assert min(tuple(map(int, v.split("."))) for v in pkg.PYTHONS) == inst.MIN_PYTHON


def test_build_script_uses_only_the_standard_library():
    import ast

    names = set()
    for node in ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.add(node.module.split(".")[0])
    assert names <= set(sys.stdlib_module_names) | {"__future__"}


# --- Zeilenenden ----------------------------------------------------------------------------------------------------


@posix_only
def test_scripts_and_unit_in_the_archive_start_with_lf_only(setup):
    top = f"nodvard-deck-{VERSION}"
    with tarfile.open(setup.build()) as tar:
        for rel in ("deploy/native/install.sh", "deploy/native/update.sh", "deploy/start.sh", "deploy/native/nodvard-deck.service"):
            data = tar.extractfile(f"{top}/{rel}").read()
            assert b"\r" not in data, rel
        assert tar.extractfile(f"{top}/deploy/native/install.sh").read().startswith(b"#!/bin/sh\n")


@pytest.mark.parametrize(
    "rel", ["deploy/native/install.sh", "deploy/native/update.sh", "deploy/start.sh", "deploy/native/nodvard-deck.service", "deploy/native/install.py"]
)
def test_a_script_or_unit_with_crlf_stops_the_build(setup, pkg, rel):
    path = setup.repo / rel
    text = path.read_bytes() if rel != "deploy/native/install.py" else b"#!/usr/bin/env python3\n" + path.read_bytes()
    path.write_bytes(text.replace(b"\n", b"\r\n"))
    with pytest.raises(pkg.BuildError, match=f"CRLF.*{rel}"):
        setup.build()
    assert setup.pip.calls == []
    assert not setup.out.exists()


def test_crlf_in_other_files_is_left_alone(pkg, tmp_path):
    (tmp_path / "a.txt").write_bytes(b"x\r\n")
    (tmp_path / "b.py").write_bytes(b"import os\r\n")
    pkg.check_line_endings(tmp_path, ["a.txt", "b.py"])


@pytest.mark.skipif(shutil.which("git") is None or not (ROOT / ".git").exists(), reason="braucht den Git-Checkout")
def test_git_checks_out_every_script_and_unit_of_the_package_with_lf(pkg):
    files = pkg.select(pkg.tracked_files(ROOT), pkg.PACKAGE_PARTS)
    wanted = [rel for rel in files if pkg.needs_lf(rel, (ROOT / rel).read_bytes()[:2])]
    assert {"deploy/native/install.sh", "deploy/native/update.sh", "deploy/native/nodvard-deck.service"} <= set(wanted)
    out = subprocess.run(["git", "-C", str(ROOT), "check-attr", "eol", "--", *wanted], check=True, capture_output=True, text=True).stdout
    wrong = [line for line in out.splitlines() if not line.endswith(": eol: lf")]
    assert wrong == []


# Ältere Updater lehnen Pakete ab, die oben mehr enthalten oder denen etwas fehlt. Ändert sich eine der Listen,
# braucht es erst eine Version, deren Updater den neuen Stand kennt, und erst danach ein Paket mit dem neuen Inhalt.
def test_package_lists_of_the_updater_stay_fixed(inst):
    assert inst.PACKAGE_TOP == (
        "LICENSE", "LICENSE-ZUSATZ.md", "THIRD_PARTY_LICENSES", "backend", "deploy", "extensions", "frontend", "wheels",
    )
    assert inst.REQUIRED_IN_PACKAGE == (
        "backend/alembic.ini",
        "backend/migrations",
        "backend/src/nodvard_deck/version.py",
        "extensions",
        "frontend/dist/index.html",
        "deploy/start.sh",
        "deploy/constraints.txt",
        "deploy/native/nodvard-deck.service",
        "deploy/native/update.py",
        "deploy/native/update.sh",
        "wheels",
    )


def test_everything_the_build_puts_on_top_is_known_to_the_updater(pkg, inst):
    top = {part.split("/")[0] for part in pkg.PACKAGE_PARTS} | {"frontend", "wheels"}
    assert top <= set(inst.PACKAGE_TOP)


def test_every_license_file_of_the_repository_goes_into_the_package(pkg):
    licenses = {path.name for path in ROOT.iterdir() if path.name.startswith(("LICENSE", "THIRD_PARTY_LICENSES"))}
    assert licenses == {"LICENSE", "LICENSE-ZUSATZ.md", "THIRD_PARTY_LICENSES"}
    assert licenses <= set(pkg.PACKAGE_PARTS)
