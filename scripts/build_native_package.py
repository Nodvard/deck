#!/usr/bin/env python3
"""Baut das Paket für die Installation ohne Docker (`deploy/native`) samt Prüfsumme, aus Git-Dateien und `frontend/dist`.

Vorher Oberfläche und Bundles bauen; Aufruf: `python scripts/build_native_package.py --arch amd64 --out dist/`.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_CONSTRAINTS = REPO_ROOT / "scripts/native-build-constraints.txt"
# pip.conf, PIP_INDEX_URL und Co. des Bau-Rechners sollen nichts am Paket ändern.
PIP_OPTIONS = ("--isolated", "--disable-pip-version-check")

ARCHES = {"amd64": "x86_64", "arm64": "aarch64"}
# Debian 13 bringt Python 3.13, Ubuntu 24.04 Python 3.12.
PYTHONS = ("3.12", "3.13")
# Ubuntu 24.04 hat glibc 2.39, Debian 13 2.41; neuere Wheels liefen auf Ubuntu nicht.
GLIBC_MIN, GLIBC_MAX = 17, 39
# Wie `deploy/select_extensions.sh` ohne Angabe: diese Module fehlen im Standardimage.
LEFT_OUT_EXTENSIONS = ("network", "hello-world")

# Was oben im Paket landet, muss in PACKAGE_TOP von deploy/native/install.py stehen, und zwar schon im Updater der Version davor.
PACKAGE_PARTS = (
    "LICENSE",
    "LICENSE-ZUSATZ.md",
    "THIRD_PARTY_LICENSES",
    "backend/alembic.ini",
    "backend/pyproject.toml",
    "backend/migrations/",
    "backend/src/",
    "extensions/",
    "deploy/start.sh",
    "deploy/constraints.txt",
    "deploy/native/",
)
WHEEL_SOURCES = ("sdk/python/", "backend/pyproject.toml", "backend/src/")
SKIPPED_NAMES = ("__pycache__", ".pytest_cache", "node_modules")
EXECUTABLE = ("deploy/start.sh", "deploy/native/install.sh", "deploy/native/update.sh")
# Shell und systemd lesen ein CR am Zeilenende als Teil des Befehls.
LF_ONLY_SUFFIXES = (".sh", ".service")

VERSION_RE = re.compile(r'^__version__ = "([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?)"$', re.MULTILINE)


class BuildError(Exception):
    """Das Paket ließ sich nicht bauen; die Meldung sagt warum."""


def code_version(repo: Path) -> str:
    text = (repo / "backend/src/nodvard_deck/version.py").read_text(encoding="utf-8")
    found = VERSION_RE.search(text)
    if found is None:
        raise BuildError("Die Version in backend/src/nodvard_deck/version.py ist nicht lesbar.")
    return found.group(1)


def platform_tags(arch: str) -> list[str]:
    machine = ARCHES[arch]
    return [f"manylinux2014_{machine}"] + [f"manylinux_2_{n}_{machine}" for n in range(GLIBC_MIN, GLIBC_MAX + 1)]


def _skipped(rel: str) -> bool:
    parts = rel.split("/")
    if any(part in SKIPPED_NAMES or part.endswith(".egg-info") for part in parts):
        return True
    return len(parts) > 1 and parts[0] == "extensions" and parts[1] in LEFT_OUT_EXTENSIONS


def select(tracked: Sequence[str], parts: Sequence[str]) -> list[str]:
    chosen = []
    for rel in tracked:
        if _skipped(rel):
            continue
        if any(rel == part or (part.endswith("/") and rel.startswith(part)) for part in parts):
            chosen.append(rel)
    return sorted(chosen)


def built_files(repo: Path, top: str) -> list[str]:
    """Alle Einträge unter `top`, die beim Bauen entstehen; `os.walk` folgt dabei keiner Verknüpfung."""
    found = []
    for current, dirs, files in os.walk(repo / top):
        for name in (*dirs, *files):
            path = Path(current, name)
            rel = path.relative_to(repo).as_posix()
            if name.startswith("."):
                raise BuildError(f"{rel} ist eine versteckte Datei und gehört nicht in die Oberfläche.")
            if name in files or path.is_symlink():
                found.append(rel)
    return sorted(found)


def check_built(repo: Path, files: Sequence[str]) -> None:
    missing = []
    if not (repo / "frontend/dist/index.html").is_file():
        missing.append("frontend/dist/index.html (npm run build in frontend/)")
    for rel in files:
        if rel.startswith("extensions/") and rel.endswith("/frontend/build.mjs"):
            bundle = rel.removesuffix("build.mjs") + "dist/index.js"
            if not (repo / bundle).is_file():
                missing.append(f"{bundle} (node scripts/build_extension_frontends.mjs)")
    if missing:
        raise BuildError("Erst bauen, es fehlt: " + ", ".join(missing))


def copy_files(repo: Path, files: Sequence[str], dest: Path) -> None:
    for rel in files:
        source = repo / rel
        if source.is_symlink():
            raise BuildError(f"{rel} ist eine Verknüpfung.")
        if not source.is_file():
            raise BuildError(f"{rel} fehlt im Arbeitsordner.")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def needs_lf(rel: str, data: bytes) -> bool:
    return rel.endswith(LF_ONLY_SUFFIXES) or data.startswith(b"#!")


def check_line_endings(stage: Path, files: Sequence[str]) -> None:
    bad = []
    for rel in files:
        data = (stage / rel).read_bytes()
        if needs_lf(rel, data) and b"\r" in data:
            bad.append(rel)
    if bad:
        raise BuildError(
            "Diese Dateien haben Windows-Zeilenenden (CRLF) und liefen unter Linux nicht: " + ", ".join(bad)
            + ". Mit LF auschecken (Regel eol=lf in .gitattributes, dann git checkout -- <Datei>) und neu bauen."
        )


def download_command(python: str, wheels: Path, constraints: Path, arch: str, version: str) -> list[str]:
    """Lädt jede festgelegte Abhängigkeit einzeln ohne ihre Abhängigkeiten; nach eigenen Paketen fragt pip so nie."""
    short = version.replace(".", "")
    target = ["--only-binary", ":all:", "--implementation", "cp", "--python-version", version,
              "--abi", f"cp{short}", "--abi", "abi3", "--abi", "none"]
    for tag in platform_tags(arch):
        target += ["--platform", tag]
    return [python, "-m", "pip", "download", *PIP_OPTIONS, "--no-deps", *target,
            "--dest", str(wheels), "-r", str(constraints)]


def verify_command(python: str, wheels: Path, constraints: Path, arch: str, version: str, deck: str, scratch: Path) -> list[str]:
    short = version.replace(".", "")
    argv = [python, "-m", "pip", "install", *PIP_OPTIONS, "--dry-run", "--ignore-installed",
            "--no-index", "--find-links", str(wheels), "--only-binary", ":all:", "--target", str(scratch),
            "--implementation", "cp", "--python-version", version, "--abi", f"cp{short}", "--abi", "abi3", "--abi", "none"]
    for tag in platform_tags(arch):
        argv += ["--platform", tag]
    return [*argv, "-c", str(constraints), "nodvard_sdk", f"nodvard_deck=={deck}"]


def wheel_command(python: str, wheels: Path, sources: Path, build_constraints: Path) -> list[str]:
    """Baut nodvard_sdk und nodvard_deck mit dem festgelegten setuptools; braucht pip ab 25.3."""
    return [python, "-m", "pip", "wheel", *PIP_OPTIONS, "--no-deps", "--build-constraint", str(build_constraints),
            "--wheel-dir", str(wheels), str(sources / "sdk/python"), str(sources / "backend")]


def check_wheels(wheels: Path, deck: str) -> None:
    names = sorted(p.name for p in wheels.iterdir())
    other = [n for n in names if not n.endswith(".whl")]
    if other:
        raise BuildError("Im Ordner wheels liegt mehr als Wheels: " + ", ".join(other))
    own_deck = [n for n in names if n.lower().startswith("nodvard_deck-")]
    own_sdk = [n for n in names if n.lower().startswith("nodvard_sdk-")]
    stray = [n for n in names if n.lower().startswith("nodvard") and n not in own_deck + own_sdk]
    if len(own_deck) != 1 or not own_deck[0].startswith(f"nodvard_deck-{deck.replace('-', '_')}-") or len(own_sdk) != 1 or stray:
        raise BuildError("Die eigenen Wheels passen nicht: " + ", ".join(own_deck + own_sdk + stray))


def _mode(rel: str, path: Path) -> int:
    if path.is_dir():
        return 0o755
    return 0o755 if rel in EXECUTABLE else 0o644


def write_archive(stage: Path, top: str, out: Path, mtime: int) -> None:
    """Feste Reihenfolge, Zeit, Besitzer und Rechte: Gleiche Dateien ergeben dasselbe Archiv."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        entries = sorted(p for p in stage.rglob("*"))
        for path in [stage, *entries]:
            rel = path.relative_to(stage).as_posix()
            info = tarfile.TarInfo(top if rel == "." else f"{top}/{rel}")
            info.mtime, info.uid, info.gid, info.uname, info.gname = mtime, 0, 0, "root", "root"
            info.mode = _mode(rel, path)
            if path.is_dir():
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = path.stat().st_size
                with path.open("rb") as fh:
                    tar.addfile(info, fh)
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(out.name + ".teil")
    with partial.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
        gz.write(buffer.getvalue())
    os.replace(partial, out)


def write_checksum(archive: Path) -> Path:
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    target = archive.with_name(archive.name + ".sha256")
    # Bytes statt Text: Unter Windows käme sonst CRLF hinein, und update.py lehnt die Prüfsumme ab.
    target.write_bytes(f"{digest}  {archive.name}\n".encode("ascii"))
    return target


def installer_problems(stage: Path) -> list[str]:
    """Dieselben Prüfungen des Pakets, die `deploy/native/install.py` vor der Installation macht."""
    spec = importlib.util.spec_from_file_location("nodvard_native_install_check", stage / "deploy/native/install.py")
    if spec is None or spec.loader is None:
        return ["deploy/native/install.py fehlt."]
    module = importlib.util.module_from_spec(spec)
    # Sonst landet ein __pycache__ mit wechselndem Inhalt im Paket.
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = keep
    return module.Installer(stage)._package_problems()


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise BuildError(f"git {args[0]} ist gescheitert: {result.stderr.strip()}")
    return result.stdout


def tracked_files(repo: Path) -> list[str]:
    return [line for line in _git(repo, "ls-files", "-z").split("\0") if line]


def changed_files(repo: Path) -> list[str]:
    """Geänderte Git-Dateien: Ins Paket kommt der Arbeitsordner, aber mit der Zeit des Commits."""
    out = _git(repo, "status", "--porcelain", "--untracked-files=no", "--no-renames", "-z")
    return [line for line in out.split("\0") if line]


def commit_time(repo: Path) -> int:
    return int(_git(repo, "log", "-1", "--format=%ct").strip())


def _run(argv: Sequence[str]) -> None:
    result = subprocess.run(list(argv), check=False, stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise BuildError(f"{' '.join(argv[:4])} ist mit Code {result.returncode} gescheitert.")


def build(
    arch: str,
    out: Path,
    *,
    repo: Path = REPO_ROOT,
    pythons: Sequence[str] = PYTHONS,
    python: str = sys.executable,
    run: Callable[[Sequence[str]], None] = _run,
    tracked: Callable[[Path], list[str]] = tracked_files,
    mtime: Callable[[Path], int] = commit_time,
    changes: Callable[[Path], list[str]] = changed_files,
) -> Path:
    if arch not in ARCHES:
        raise BuildError(f"Unbekannte Architektur {arch}, erlaubt sind: {', '.join(ARCHES)}")
    for version in pythons:
        if version not in PYTHONS:
            raise BuildError(f"Python {version} wird nicht unterstützt, erlaubt sind: {', '.join(PYTHONS)}")
    deck = code_version(repo)
    if "-" in deck:
        raise BuildError(f"{deck} ist eine Vorabversion. Pakete gibt es nur für fertige Versionen.")
    changed = changes(repo)
    if changed:
        shown = ", ".join(entry[3:] for entry in changed[:5]) + (" und weitere" if len(changed) > 5 else "")
        raise BuildError(f"Der Arbeitsordner weicht vom Commit ab ({shown}). Erst committen oder zurücksetzen.")
    known = tracked(repo)
    files = select(known, PACKAGE_PARTS)
    check_built(repo, files)
    files += built_files(repo, "frontend/dist")
    top = f"nodvard-deck-{deck}"
    archive = out / f"nodvard-deck-{deck}-linux-{arch}.tar.gz"
    with tempfile.TemporaryDirectory(prefix="nodvard-paket-") as scratch:
        scratch_path = Path(scratch)
        stage = scratch_path / top
        copy_files(repo, files, stage)
        check_line_endings(stage, files)
        sources = scratch_path / "quellen"
        copy_files(repo, select(known, WHEEL_SOURCES), sources)
        wheels = stage / "wheels"
        wheels.mkdir()
        run(wheel_command(python, wheels, sources, BUILD_CONSTRAINTS))
        constraints = stage / "deploy/constraints.txt"
        for version in pythons:
            run(download_command(python, wheels, constraints, arch, version))
        check_wheels(wheels, deck)
        for version in pythons:
            run(verify_command(python, wheels, constraints, arch, version, deck, scratch_path / f"probe-{version}"))
        problems = installer_problems(stage)
        if problems:
            raise BuildError("Das Paket würde bei der Installation abgelehnt: " + " ".join(problems))
        write_archive(stage, top, archive, mtime(repo))
    write_checksum(archive)
    return archive


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Baut das Paket für die Installation ohne Docker.")
    parser.add_argument("--arch", required=True, choices=sorted(ARCHES))
    parser.add_argument("--out", required=True, type=Path, help="Zielordner für Paket und Prüfsumme")
    parser.add_argument("--python", action="append", choices=PYTHONS, help="nur diese Python-Version (mehrfach möglich)")
    args = parser.parse_args(argv)
    try:
        archive = build(args.arch, args.out, pythons=tuple(args.python or PYTHONS))
    except BuildError as error:
        print(f"FEHLER: {error}", file=sys.stderr)
        return 1
    print(f"Paket: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
