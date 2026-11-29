"""Spielt ein neues Paket von Nodvard Deck in eine Installation ohne Docker ein (`nodvard-deck-update`).

Erst laufen alle Prüfungen am Paket, dann kommt es als neuer Ordner neben die laufende Version. Umgeschaltet wird über
den Link `current`; antwortet Deck danach nicht mit „ok“, geht der Link auf die alte Version zurück. Hat die neue
Version die Datenbank schon umgebaut und ist gestartet, oder lässt sich das nicht feststellen, bleibt sie stehen,
weil die alte die Daten ablehnen würde.

Nur Standardbibliothek, wie `install.py`, dessen Prüfungen und Bau der Python-Umgebung hier mitbenutzt werden.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.util
import ipaddress
import json
import os
import platform
import re
import shutil
import signal
import stat
import sys
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _load_install() -> Any:
    # Mit `python -I` steht der eigene Ordner nicht im Suchpfad.
    spec = importlib.util.spec_from_file_location("nodvard_native_install", Path(__file__).with_name("install.py"))
    if spec is None or spec.loader is None:
        raise ImportError("install.py fehlt neben update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


install = _load_install()

ARCHIVE_RE = re.compile(r"nodvard-deck-([0-9]+\.[0-9]+\.[0-9]+)-linux-(amd64|arm64)\.tar\.gz")
CHECKSUM_RE = re.compile(r"([0-9a-f]{64})  (\S+)\n?")
MACHINES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
MAX_MEMBERS = 100_000
MAX_BYTES = 4 * 1024**3
MAX_CHECKSUM_BYTES = 4096
LOCK_NAME = ".update.lock"
BOOTSTRAP_TRIES = 3


class UpdateError(Exception):
    """Ein Schritt ist gescheitert; der Text sagt in Klartext, was passiert ist."""


def version_key(version: str) -> tuple[int, int, int]:
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def local_arch() -> str | None:
    return MACHINES.get(platform.machine().lower())


def read_env(path: Path) -> tuple[str, int]:
    """Adresse und Port aus `deck.env`; fehlt etwas oder passt es nicht, gelten die Vorgaben der Installation."""
    host, port = install.DEFAULT_HOST, install.DEFAULT_PORT
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return host, port
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not sep:
            continue
        if key == "UVICORN_HOST":
            if "%" in value:
                continue
            try:
                ipaddress.ip_address(value)
            except ValueError:
                continue
            host = value
        elif key == "UVICORN_PORT" and value.isdigit() and 1 <= int(value) <= 65535:
            port = int(value)
    return host, port


def bootstrap_needed(host: str, port: int) -> bool | None:
    """Ob Deck noch eingerichtet werden will; None, wenn die Antwort fehlt oder nicht lesbar ist."""
    address = ipaddress.ip_address(host)
    if address.is_unspecified:
        address = ipaddress.ip_address("::1" if address.version == 6 else "127.0.0.1")
    netloc = f"[{address}]" if address.version == 6 else str(address)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{netloc}:{port}/api/v1/auth/bootstrap", timeout=3) as answer:
            body = answer.read(4096)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    try:
        needed = json.loads(body).get("needed")
    except (ValueError, AttributeError):
        return None
    return needed if isinstance(needed, bool) else None


def open_regular(path: Path) -> int:
    """Öffnet eine normale Datei ohne Verknüpfung am Ende; sonst OSError (FIFOs blockieren dabei nicht)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{path} ist keine normale Datei")
    return fd


def caller_uids() -> set[int]:
    """root, wer das Programm startet, und bei sudo das Konto dahinter: nur deren Dateien gelten als eigene."""
    uids = {0, os.getuid()}
    sudo_uid = os.environ.get("SUDO_UID", "")
    if sudo_uid.isdigit():
        uids.add(int(sudo_uid))
    return uids


def sha256_of(fd: int, copy_to: int | None = None) -> str:
    """Prüfsumme über alles, was aus `fd` kommt; mit `copy_to` landen genau diese Bytes auch dort."""
    digest = hashlib.sha256()
    total = 0
    while block := os.read(fd, 1024 * 1024):
        total += len(block)
        if total > MAX_BYTES:
            raise UpdateError("Das Paket ist größer als 4 GB. Ein echtes Paket ist kleiner.")
        digest.update(block)
        if copy_to is not None:
            view = memoryview(block)
            while view:
                view = view[os.write(copy_to, view):]
    return digest.hexdigest()


def safe_members(archive: tarfile.TarFile, top: str) -> list[tarfile.TarInfo]:
    """Nur Ordner und Dateien unter `top`, ohne Verknüpfungen, Geräte und Wege nach oben, in festen Grenzen."""
    members = []
    total = 0
    for member in archive:
        if len(members) >= MAX_MEMBERS:
            raise UpdateError(f"Das Paket hat mehr als {MAX_MEMBERS} Einträge. Ein echtes Paket ist kleiner.")
        name = member.name
        parts = name.split("/")
        if parts[0] != top or any(part in ("", ".", "..") for part in parts):
            raise UpdateError("Das Paket enthält einen Eintrag außerhalb seines Ordners. Nimm ein frisch geladenes Paket.")
        if not (member.isdir() or member.isreg()):
            raise UpdateError("Das Paket enthält Verknüpfungen oder Gerätedateien. Ein echtes Paket hat keine.")
        if member.issparse():
            # Bei Sparse-Einträgen sagt `size` nichts über die ausgepackte Größe.
            raise UpdateError("Das Paket enthält Sparse-Dateien. Ein echtes Paket hat keine.")
        total += member.size
        if total > MAX_BYTES:
            raise UpdateError("Das Paket ist ausgepackt größer als 4 GB. Ein echtes Paket ist kleiner.")
        members.append(member)
    return members


class Updater:
    def __init__(
        self,
        archive: Path,
        *,
        root: Path = Path("/"),
        run: Callable[[Sequence[str]], None] | None = None,
        euid: Callable[[], int] | None = None,
        arch: Callable[[], str | None] = local_arch,
        python: str = sys.executable,
        python_version: tuple[int, int] = (sys.version_info[0], sys.version_info[1]),
        health: Callable[[str, int], str | None] | None = None,
        bootstrap: Callable[[str, int], bool | None] = bootstrap_needed,
        trusted_uids: Callable[[], set[int]] = caller_uids,
        health_wait_s: float = install.HEALTH_WAIT_S,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], float] = time.time,
        out: Callable[[str], None] = print,
    ) -> None:
        self.archive = archive
        self.paths = install.Paths(root)
        self.run = run or install._run
        self.euid = euid or (lambda: os.geteuid())
        self.arch = arch
        self.python = python
        self.python_version = python_version
        self.health = health or install.health_status
        self.bootstrap = bootstrap
        self.trusted_uids = trusted_uids
        self.health_wait_s = health_wait_s
        self.sleep = sleep
        self.monotonic = monotonic
        self.now = now
        self.out = out
        found = ARCHIVE_RE.fullmatch(archive.name)
        self.version = found.group(1) if found else None
        self.package_arch = found.group(2) if found else None
        self.expected_sha256: str | None = None
        self.old = self._current_version()

    # --- Prüfungen, ohne etwas zu ändern ------------------------------------------------------------------------------

    def _current_version(self) -> str | None:
        try:
            target = os.readlink(self.paths.current)
        except OSError:
            return None
        parts = Path(target).parts
        if len(parts) != 2 or parts[0] != "releases" or not install.VERSION_RE.fullmatch(parts[1]) or "-" in parts[1]:
            return None
        if not (self.paths.releases / parts[1]).is_dir():
            return None
        return parts[1]

    def _redirected(self) -> str | None:
        # Die Installation legt hier echte Ordner an; ein Link würde Sperre, Pakete und `current` woandershin lenken.
        for folder in (self.paths.opt, self.paths.releases):
            if folder.is_symlink():
                return f"{folder} ist eine Verknüpfung statt eines Ordners. Das Update ändert nichts an einer umgelenkten Installation."
        return None

    def problems(self) -> list[str]:
        found: list[str] = []
        if self.euid() != 0:
            found.append("Starte das Update als root, zum Beispiel mit sudo.")
        redirected = self._redirected()
        if redirected:
            found.append(redirected)
        elif self.old is None:
            found.append(f"Unter {self.paths.opt} ist keine Installation von Nodvard Deck ohne Docker zu finden.")
        if not self.paths.unit.is_file() or not self.paths.data.is_dir():
            found.append("Der Dienst oder der Datenordner von Nodvard Deck fehlt. Das Update ändert nichts an einer unvollständigen Installation.")
        if self.python_version < install.MIN_PYTHON:
            have = ".".join(map(str, self.python_version))
            found.append(f"Python {have} ist zu alt, Nodvard Deck braucht mindestens 3.12.")
        if self.version is None:
            found.append(
                f"{self.archive.name} ist kein Paket von Nodvard Deck. Der Name lautet nodvard-deck-<version>-linux-<amd64 oder arm64>.tar.gz."
            )
            return found
        machine = self.arch()
        if self.package_arch != machine:
            found.append(f"Das Paket ist für {self.package_arch}, dieser Rechner braucht {machine or 'eine andere Architektur'}.")
        if self.old is not None:
            if version_key(self.version) <= version_key(self.old):
                found.append(
                    f"Installiert ist {self.old}. Das Paket hat {self.version}, das Update geht nur auf eine neuere Version."
                )
            elif (self.paths.releases / self.version).exists() or (self.paths.releases / self.version).is_symlink():
                found.append(
                    f"{self.paths.releases / self.version} gibt es schon, vermutlich von einem abgebrochenen Versuch. "
                    "Lösche den Ordner und starte das Update neu."
                )
        found.extend(self._checksum_problems())
        return found

    def _checksum_problems(self) -> list[str]:
        try:
            fd = open_regular(self.archive)
        except FileNotFoundError:
            return [f"Die Datei {self.archive} gibt es nicht."]
        except OSError:
            return [f"{self.archive} ist keine normale Datei. Lege das Paket selbst ab, nicht als Verknüpfung."]
        checksum = self.archive.with_name(self.archive.name + ".sha256")
        try:
            foreign = self._foreign_problem(self.archive, fd)
            if foreign:
                return [foreign]
            try:
                with os.fdopen(open_regular(checksum), "rb") as fh:
                    foreign = self._foreign_problem(checksum, fh.fileno())
                    if foreign:
                        return [foreign]
                    text = fh.read(MAX_CHECKSUM_BYTES + 1).decode("ascii")
            except FileNotFoundError:
                return [f"Die Prüfsumme {checksum.name} fehlt. Lade sie vom Release und lege sie neben das Paket."]
            except (OSError, UnicodeDecodeError):
                return [f"Die Prüfsumme {checksum.name} ist nicht lesbar oder keine normale Datei."]
            found = CHECKSUM_RE.fullmatch(text) if len(text) <= MAX_CHECKSUM_BYTES else None
            if found is None or found.group(2) != self.archive.name:
                return [f"Die Prüfsumme {checksum.name} gehört nicht zu {self.archive.name}."]
            try:
                actual = sha256_of(fd)
            except UpdateError as error:
                return [str(error)]
            except OSError:
                return [f"Die Datei {self.archive} ist nicht lesbar."]
        finally:
            os.close(fd)
        if actual != found.group(1):
            return ["Die Prüfsumme passt nicht zum Paket. Es ist beschädigt oder verändert, lade es neu."]
        self.expected_sha256 = found.group(1)
        return []

    def _foreign_problem(self, path: Path, fd: int) -> str | None:
        """Solange es keine Signatur gibt: Paket und Prüfsumme dürfen niemand anderem gehören und nicht tauschbar liegen."""
        own = "Lege Paket und Prüfsumme in einen eigenen Ordner, in den nur du schreiben kannst, und starte das Update neu."
        info = os.fstat(fd)
        if info.st_uid not in self.trusted_uids():
            return f"{path.name} gehört einem anderen Benutzer. {own}"
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return f"{path.name} dürfen auch andere ändern. Nimm ihnen das Schreibrecht mit: chmod go-w {path}"
        try:
            folder = os.stat(path.parent).st_mode
        except OSError:
            return f"Der Ordner {path.parent} ist nicht lesbar. {own}"
        if folder & (stat.S_IWGRP | stat.S_IWOTH) and not folder & stat.S_ISVTX:
            return f"In den Ordner {path.parent} dürfen auch andere schreiben. {own}"
        return None

    # --- Update --------------------------------------------------------------------------------------------------------

    def _refused(self) -> bool:
        problems = self.problems()
        if problems:
            self.out("Das Update kann nicht beginnen. Es wurde nichts verändert:")
            for problem in problems:
                self.out(f"  - {problem}")
        return bool(problems)

    def update(self) -> int:
        # Ohne Installation gibt es keinen Ort für die Sperre; die Prüfung meldet das dann.
        if self._redirected() or not self.paths.releases.is_dir():
            self._refused()
            return 1
        try:
            # Erst die Sperre, dann prüfen: Ein laufendes Update darf nicht wie ein abgebrochener Versuch aussehen.
            with self._lock():
                self.old = self._current_version()
                if self._refused():
                    return 1
                old_umask = os.umask(0o022)
                try:
                    return self._update()
                finally:
                    os.umask(old_umask)
        except UpdateError as error:
            self.out(f"FEHLER: {error}")
            return 1

    @contextmanager
    def _lock(self) -> Iterator[None]:
        import fcntl

        try:
            fd = os.open(self.paths.releases / LOCK_NAME, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise UpdateError(f"Die Sperre {self.paths.releases / LOCK_NAME} lässt sich nicht anlegen ({error.strerror}).") from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise UpdateError("Ein anderes Update läuft gerade. Warte, bis es fertig ist.") from None
            yield
        finally:
            os.close(fd)

    def _update(self) -> int:
        assert self.version is not None and self.old is not None
        release = self.paths.releases / self.version
        created = False

        def drop() -> None:
            if created:
                shutil.rmtree(release, ignore_errors=True)

        try:
            self._unpack(release)
            created = True
            build_problems = install.Installer(release, run=self.run, python=self.python)._package_problems()
            if install.package_version(release) != self.version:
                build_problems.append(f"Das Paket nennt innen eine andere Version als {self.version}.")
            if build_problems:
                raise UpdateError("Das Paket ist nicht in Ordnung: " + " ".join(build_problems))
            self.out(f"Bereite Nodvard Deck {self.version} in {release} vor")
            install.build_release(release, self.version, self.python, self.run, self.out)
        except (UpdateError, install.InstallError, OSError, tarfile.TarError) as error:
            drop()
            raise UpdateError(f"{error} Die laufende Version {self.old} ist unverändert.") from error
        except BaseException:
            drop()
            raise
        with _held_signals():
            return self._switch(release)

    def _unpack(self, release: Path) -> None:
        assert self.version is not None
        top = f"nodvard-deck-{self.version}"
        staging = Path(tempfile.mkdtemp(prefix=f".neu-{self.version}-", dir=self.paths.releases))
        try:
            self.out(f"Packe {self.archive.name} aus")
            copy = self._private_copy(staging)
            with tarfile.open(copy, "r:gz") as archive:
                members = safe_members(archive, top)
                archive.extractall(staging, members=members, filter="data")
            unpacked = staging / top
            if not unpacked.is_dir() or unpacked.is_symlink():
                raise UpdateError("Im Paket fehlt der Ordner des Programms.")
            os.rename(unpacked, release)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _private_copy(self, staging: Path) -> Path:
        """Kopiert das Paket in den root-eigenen Ordner und prüft genau die Kopie; ein Austausch danach wirkt nicht mehr."""
        copy = staging / ".paket.tar.gz"
        fd = open_regular(self.archive)
        try:
            out = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                actual = sha256_of(fd, copy_to=out)
            finally:
                os.close(out)
        finally:
            os.close(fd)
        if self.expected_sha256 is None or actual != self.expected_sha256:
            raise UpdateError("Das Paket hat sich während des Updates verändert. Lade es neu und lege es in einen Ordner, in den nur du schreiben kannst.")
        return copy

    def _point_current_to(self, version: str) -> None:
        link = self.paths.opt / "current.neu"
        link.unlink(missing_ok=True)
        os.symlink(Path("releases") / version, link)
        os.replace(link, self.paths.current)

    def _stuck_text(self, error: OSError, wanted: str) -> str:
        now = self._current_version() or "keine gültige Version"
        return (
            f"Der Link {self.paths.current} ließ sich nicht auf {wanted} stellen ({error.strerror}). Er zeigt jetzt auf {now}. "
            f"Stelle ihn von Hand zurück: ln -sfn releases/{wanted} {self.paths.current} && systemctl restart nodvard-deck"
        )

    def _restart(self) -> bool:
        try:
            self.run(["systemctl", "restart", install.SERVICE_NAME])
        except install.InstallError as error:
            self.out(f"FEHLER: {error}")
            return False
        return True

    def _wait_health(self, host: str, port: int) -> str | None:
        deadline = self.monotonic() + self.health_wait_s
        status = None
        while self.monotonic() < deadline:
            status = self.health(host, port)
            if status in ("ok", "rescue"):
                return status
            self.sleep(2)
        return status

    def _switch(self, release: Path) -> int:
        assert self.version is not None and self.old is not None
        host, port = read_env(self.paths.env)
        needed_before = self.bootstrap(host, port) if self.health(host, port) == "ok" else None
        self.out(f"Schalte von {self.old} auf {self.version} um. Bitte jetzt nicht abbrechen.")
        switched_at = int(self.now())
        try:
            self._point_current_to(self.version)
        except OSError as error:
            if self._current_version() == self.old:
                shutil.rmtree(release, ignore_errors=True)
                raise UpdateError(
                    f"Umschalten auf {self.version} ist gescheitert ({error.strerror}). "
                    f"Der Link {self.paths.current} zeigt weiter auf {self.old}, die laufende Version ist unverändert."
                ) from None
            raise UpdateError(self._stuck_text(error, self.old)) from None
        status = self._wait_health(host, port) if self._restart() else None
        reason = None
        if status != "ok":
            reason = "Die Notseite antwortet statt der Anwendung." if status == "rescue" else "Nodvard Deck antwortet nicht."
        elif needed_before is False:
            needed_after = self._bootstrap_after(host, port)
            if needed_after is True:
                reason = "Nodvard Deck war eingerichtet, meldet jetzt aber, dass es neu eingerichtet werden will. Die Daten fehlen?"
            elif needed_after is None:
                self.out("Hinweis: Ob die Daten noch da sind, ließ sich nicht abfragen. Melde dich an und sieh nach.")
        if reason is None:
            try:
                self._drop_old_releases()
            except OSError as error:
                self.out(f"Hinweis: Ältere Versionen unter {self.paths.releases} ließen sich nicht aufräumen ({error.strerror}).")
            self.out(f"Fertig. Nodvard Deck {self.version} läuft. Die Version {self.old} bleibt für den Rückweg liegen.")
            return 0
        self.out(f"Das Update auf {self.version} ist gescheitert: {reason}")
        migrated, unknown = self._migrated_since(switched_at)
        if migrated or unknown:
            self.out(
                f"Die Version {self.version} hat die Datenbank schon umgebaut und war gestartet, oder das ließ sich nicht feststellen. "
                f"Ich schalte deshalb nicht automatisch zurück: {self.old} würde die Daten ablehnen."
            )
            self.out("Was passiert ist, zeigt: journalctl -u nodvard-deck")
            return 1
        return self._roll_back(release, host, port)

    def _bootstrap_after(self, host: str, port: int) -> bool | None:
        # Eine einzelne verpasste Antwort, etwa auf einem ausgelasteten Rechner, ist noch kein Datenverlust.
        for attempt in range(BOOTSTRAP_TRIES):
            needed = self.bootstrap(host, port)
            if needed is not None:
                return needed
            if attempt + 1 < BOOTSTRAP_TRIES:
                self.sleep(2)
        return None

    def _roll_back(self, release: Path, host: str, port: int) -> int:
        assert self.old is not None
        self.out(f"Ich schalte zurück auf {self.old}.")
        try:
            self._point_current_to(self.old)
        except OSError as error:
            raise UpdateError(self._stuck_text(error, self.old)) from None
        if self._restart() and self._wait_health(host, port) == "ok":
            shutil.rmtree(release, ignore_errors=True)
            self.out(f"Nodvard Deck {self.old} läuft wieder. Was beim Update passiert ist, zeigt: journalctl -u nodvard-deck")
            return 1
        self.out(f"Auch {self.old} antwortet nicht. Beide Versionen bleiben liegen. Was passiert ist, zeigt: journalctl -u nodvard-deck")
        return 1

    def _migrated_since(self, switched_at: int) -> tuple[bool, bool]:
        """(umgebaut und gestartet, nicht feststellbar) aus `.boot/state.json` im Datenordner."""
        try:
            state = json.loads(_read_without_links(self.paths.data, (".boot", "state.json"), 1024 * 1024))
        except FileNotFoundError:
            return False, False
        except (OSError, ValueError):
            return False, True
        if not isinstance(state, dict):
            return False, True
        migration = state.get("last_migration")
        if not isinstance(migration, dict):
            return False, False
        try:
            at = datetime.strptime(str(migration.get("at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
        except ValueError:
            return False, True
        done = migration.get("state") == "ok" and state.get("started_ok") is True
        return at >= switched_at and done, False

    def _drop_old_releases(self) -> None:
        keep = {self.version, self.old}
        for entry in self.paths.releases.iterdir():
            leftover = entry.name.startswith(".neu-")
            if entry.name in keep or not (leftover or install.VERSION_RE.fullmatch(entry.name)):
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)


def _read_without_links(top: Path, parts: Sequence[str], limit: int) -> bytes:
    """Liest `top/parts...`, ohne an irgendeiner Stelle einer Verknüpfung zu folgen."""
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = inner
        inner = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(inner, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError("keine normale Datei")
        return fh.read(limit)


@contextmanager
def _held_signals() -> Iterator[None]:
    # Ein Abbruch mitten im Umschalten ließe Deck auf einer halb geprüften Version stehen.
    held = {number: signal.signal(number, signal.SIG_IGN) for number in install.HELD_SIGNALS}
    try:
        yield
    finally:
        for number, handler in held.items():
            signal.signal(number, handler)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nodvard-deck-update", description="Spielt ein neues Paket von Nodvard Deck ein.")
    parser.add_argument("package", type=Path, help="nodvard-deck-<version>-linux-<arch>.tar.gz, die .sha256-Datei liegt daneben")
    parser.add_argument("--check", action="store_true", help="nur prüfen, nichts ändern")
    args = parser.parse_args(argv)
    for number in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(number, _interrupt)
    updater = Updater(args.package.absolute())
    if args.check:
        problems = updater.problems()
        for problem in problems:
            print(f"  - {problem}")
        print("Alles bereit für das Update." if not problems else "Es wurde nichts verändert.")
        return 1 if problems else 0
    try:
        return updater.update()
    except KeyboardInterrupt:
        print(f"Abgebrochen. Die laufende Version {updater.old} ist unverändert.")
        return 130


def _interrupt(number: int, frame: object) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    raise SystemExit(main())
