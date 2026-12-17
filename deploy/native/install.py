"""Installiert Nodvard Deck ohne Docker in einem Debian-13- oder Ubuntu-24.04-System mit systemd (etwa einem LXC).

Aufruf als root über `install.sh` aus einem ausgepackten Paket. Erst laufen alle Prüfungen, und solange eine davon
scheitert, ändert das Programm nichts. Scheitert danach ein Schritt, nimmt es zurück, was es selbst angelegt hat.

Das Paket hat den Aufbau des Repositorys: `backend/` (mit `alembic.ini` und `migrations/`), `extensions/` samt
gebauten Bundles, `frontend/dist/`, `deploy/start.sh`, `deploy/constraints.txt`, `deploy/native/` und `wheels/` mit
allen Abhängigkeiten sowie `nodvard_deck` und `nodvard_sdk` als Wheel. Installiert wird nur aus `wheels/`.

Nur Standardbibliothek: Das Programm läuft mit dem Python des Systems, bevor es eine eigene Umgebung gibt.
"""

from __future__ import annotations

import argparse
import errno
import http.client
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path

SERVICE_USER = "nodvard-deck"
SERVICE_NAME = "nodvard-deck.service"
SUPPORTED_SYSTEMS = (("debian", "13"), ("ubuntu", "24.04"))
MIN_PYTHON = (3, 12)
DEFAULT_PORT = 8080
DEFAULT_HOST = "127.0.0.1"
HEALTH_WAIT_S = 300.0
USER_GONE_WAIT_S = 30.0
HELD_SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM) if hasattr(signal, "SIGHUP") else (signal.SIGINT, signal.SIGTERM)

VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?")
VERSION_LINE_RE = re.compile(r'^__version__ = "([^"]*)"$', re.MULTILINE)

# Ältere Updater lehnen ein Paket ab, dem etwas aus dieser Liste fehlt oder das oben mehr als PACKAGE_TOP enthält.
# Neue Einträge also in zwei Schritten: erst eine Version ausliefern, deren Updater sie kennt, dann das Paket ändern.
REQUIRED_IN_PACKAGE = (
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
# Mehr steht in einem gebauten Paket nicht; eine mitgelieferte venv würde etwa beim Anlegen als root mitlaufen.
PACKAGE_TOP = ("LICENSE", "LICENSE-ZUSATZ.md", "THIRD_PARTY_LICENSES", "backend", "deploy", "extensions", "frontend", "wheels")
EXECUTABLE_IN_RELEASE = ("deploy/start.sh", "deploy/native/install.sh", "deploy/native/update.sh")
# Diese Optionen der Unit brauchen eigene Namensräume; ein unprivilegierter LXC erlaubt sie nur mit nesting=1.
NAMESPACE_OPTIONS = (
    "ProtectSystem", "ProtectHome", "PrivateTmp", "PrivateDevices", "ProtectKernelTunables", "ProtectKernelModules",
    "ProtectKernelLogs", "ProtectControlGroups", "ProtectClock",
)
NESTING_HINT = (
    "In einem Proxmox-Container schalte auf dem Proxmox-Host die Verschachtelung ein und starte den Container neu: "
    "pct set <ID> --features nesting=1 (hat er schon andere Features, kommen sie mit Komma dazu)."
)
UPDATE_COMMAND = (
    "#!/bin/sh\n"
    "# Angelegt von der Installation von Nodvard Deck: startet den Update-Befehl der aktiven Version.\n"
    'exec /opt/nodvard-deck/current/deploy/native/update.sh "$@"\n'
)


class Paths:
    """Feste Orte der Installation, für Tests unter einem anderen Wurzelordner."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.opt = root / "opt/nodvard-deck"
        self.releases = self.opt / "releases"
        self.current = self.opt / "current"
        self.etc = root / "etc/nodvard-deck"
        self.instance = self.etc / "instance"
        self.env = self.etc / "deck.env"
        self.data = root / "var/lib/nodvard-deck"
        self.unit = root / "etc/systemd/system" / SERVICE_NAME
        self.command = root / "usr/local/sbin/nodvard-deck-update"
        self.os_release = root / "etc/os-release"
        self.systemd_run = root / "run/systemd/system"
        self.container = root / "run/systemd/container"

    def owned(self) -> tuple[Path, ...]:
        """Was eine neue Installation anlegt; liegt davon schon etwas da, ändert sie nichts."""
        return (self.opt, self.etc, self.data, self.unit, self.command)


class InstallError(Exception):
    """Ein Schritt ist gescheitert; der Text sagt in Klartext, was passiert ist."""


def read_os_release(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return values
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and re.fullmatch(r"[A-Z_]+", key):
            values[key] = value.strip().strip('"').strip("'")
    return values


def package_version(package: Path) -> str | None:
    try:
        text = (package / "backend/src/nodvard_deck/version.py").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    found = VERSION_LINE_RE.search(text)
    if found is None or not VERSION_RE.fullmatch(found.group(1)):
        return None
    return found.group(1)


def links_in(package: Path) -> list[Path]:
    found = []
    for top, dirs, files in os.walk(package):
        for name in (*dirs, *files):
            if os.path.islink(os.path.join(top, name)):
                found.append(Path(top, name))
    return found


def check_port(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def health_status(host: str, port: int) -> str | None:
    address = ipaddress.ip_address(host)
    if address.is_unspecified:
        address = ipaddress.ip_address("::1" if address.version == 6 else "127.0.0.1")
    netloc = f"[{address}]" if address.version == 6 else str(address)
    # Ohne Proxy aus der Umgebung: gefragt wird nur dieser Rechner.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        try:
            with opener.open(f"http://{netloc}:{port}/api/v1/health", timeout=3) as answer:
                body = answer.read(4096)
        except urllib.error.HTTPError as error:
            body = error.read(4096)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    try:
        status = json.loads(body).get("status")
    except (ValueError, AttributeError):
        return None
    return status if isinstance(status, str) else None


def env_file_text(host: str, port: int) -> str:
    return (
        "# Einstellungen für Nodvard Deck, je Zeile NAME=Wert. Nach einer Änderung: systemctl restart nodvard-deck\n"
        "# Adresse und Port, auf denen Deck antwortet.\n"
        f"UVICORN_HOST={host}\n"
        f"UVICORN_PORT={port}\n"
    )


def unit_options(text: str) -> list[tuple[str, str]]:
    found = []
    for line in text.splitlines():
        if line and not line.startswith(("#", "[")) and "=" in line:
            key, _, value = line.partition("=")
            found.append((key.strip(), value.strip()))
    return found


def install_info(version: str) -> str:
    return json.dumps({"version": version, "edition": "deck", "kind": "native"}) + "\n"


def build_release(release: Path, version: str, python: str, run: Callable[[Sequence[str]], None], out: Callable[[str], None]) -> None:
    """Legt in einem ausgepackten Paket die Python-Umgebung offline an und macht alles root-eigen und nur lesbar."""
    (release / "install-info.json").write_text(install_info(version), encoding="utf-8")
    venv = release / "venv"
    # Nur in einem frisch angelegten, leeren Ordner: venv übernimmt sonst, was schon in site-packages liegt.
    try:
        venv.mkdir(mode=0o755)
    except FileExistsError:
        raise InstallError("Im Paket liegt schon eine Python-Umgebung (venv). Ein echtes Paket hat keine, nimm ein frisch geladenes.") from None
    out("Lege die Python-Umgebung an (das dauert etwas)")
    run([python, "-I", "-m", "venv", str(venv)])
    venv_python = str(venv / "bin/python")
    run([
        venv_python, "-I", "-m", "pip", "install", "--no-index", "--only-binary", ":all:", "--no-cache-dir", "--disable-pip-version-check",
        "--find-links", str(release / "wheels"), "-c", str(release / "deploy/constraints.txt"),
        "nodvard_sdk", f"nodvard_deck=={version}",
    ])
    # Der Dienst darf hier nichts schreiben, Python legt die übersetzten Dateien also jetzt an. `-S`, damit eine .pth
    # aus einem Wheel nicht schon hier als root läuft; pip selbst braucht site-packages, dort liegt davor nur sein eigenes.
    run([venv_python, "-I", "-S", "-m", "compileall", "-q", str(release / "extensions"), str(release / "backend/migrations")])
    _root_read_only(release)
    # Aus einem Archiv ohne Rechte (etwa unter Windows gepackt) kämen die Skripte sonst ohne Ausführungsrecht.
    for name in EXECUTABLE_IN_RELEASE:
        if (release / name).is_file():
            os.chmod(release / name, 0o755)


class Installer:
    def __init__(
        self,
        package: Path,
        *,
        root: Path = Path("/"),
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        run: Callable[[Sequence[str]], None] | None = None,
        euid: Callable[[], int] | None = None,
        user_exists: Callable[[str], bool] | None = None,
        group_exists: Callable[[str], bool] | None = None,
        user_ids: Callable[[str], tuple[int, int]] | None = None,
        user_has_processes: Callable[[int], bool] | None = None,
        chown: Callable[[Path, int, int], None] | None = None,
        which: Callable[[str], str | None] = shutil.which,
        python: str = sys.executable,
        python_version: tuple[int, int] = (sys.version_info[0], sys.version_info[1]),
        port_free: Callable[[str, int], bool] = check_port,
        health: Callable[[str, int], str | None] = health_status,
        health_wait_s: float = HEALTH_WAIT_S,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        out: Callable[[str], None] = print,
    ) -> None:
        self.package = package
        self.paths = Paths(root)
        self.host = host
        self.port = port
        self.run = run or _run
        self.euid = euid or (lambda: os.geteuid())
        self.user_exists = user_exists or _user_exists
        self.group_exists = group_exists or _group_exists
        self.user_ids = user_ids or _user_ids
        self.user_has_processes = user_has_processes or _user_has_processes
        self.chown = chown or (lambda path, uid, gid: os.chown(path, uid, gid))
        self.which = which
        self.python = python
        self.python_version = python_version
        self.port_free = port_free
        self.health = health
        self.health_wait_s = health_wait_s
        self.sleep = sleep
        self.monotonic = monotonic
        self.out = out
        self.version = package_version(package)
        self._undo: list[tuple[str, Callable[[], None]]] = []

    # --- Prüfungen, ohne etwas zu ändern ------------------------------------------------------------------------------

    def problems(self) -> list[str]:
        found: list[str] = []
        if self.euid() != 0:
            found.append("Starte die Installation als root, zum Beispiel mit sudo.")
        system = read_os_release(self.paths.os_release)
        if (system.get("ID"), system.get("VERSION_ID")) not in SUPPORTED_SYSTEMS:
            name = system.get("PRETTY_NAME") or "unbekannt"
            found.append(f"Dieses System ({name}) wird nicht unterstützt. Nimm Debian 13 oder Ubuntu 24.04.")
        if self.python_version < MIN_PYTHON:
            have = ".".join(map(str, self.python_version))
            found.append(f"Python {have} ist zu alt, Nodvard Deck braucht mindestens 3.12.")
        if not self._has_venv():
            found.append("Das Python-Modul venv fehlt. Installiere es mit: apt install python3-venv")
        if not self.paths.systemd_run.is_dir():
            found.append("systemd läuft hier nicht. Die Installation braucht ein System, das mit systemd startet.")
        tools = [tool for tool in ("useradd", "userdel", "systemctl", "systemd-run") if self.which(tool) is None]
        found.extend(f"Das Programm {tool} fehlt." for tool in tools)
        found.extend(self._package_problems())
        # Erst wenn alles andere passt: der Probelauf braucht root, systemd und die Unit aus dem Paket.
        if not found:
            found.extend(self._sandbox_problems())
        for path in self.paths.owned():
            if path.exists() or path.is_symlink():
                found.append(f"{path} gibt es schon. Ist Nodvard Deck hier schon installiert? Es wird nichts überschrieben.")
        if self.user_exists(SERVICE_USER):
            found.append(f"Den Benutzer {SERVICE_USER} gibt es schon. Es wird nichts überschrieben.")
        if self.group_exists(SERVICE_USER):
            found.append(f"Die Gruppe {SERVICE_USER} gibt es schon. Es wird nichts überschrieben.")
        if not 1024 <= self.port <= 65535:
            found.append(f"Der Port {self.port} geht nicht, erlaubt sind 1024 bis 65535 (der Dienst läuft ohne root-Rechte).")
        elif "%" in self.host:
            found.append(f"Die Adresse {self.host} nennt eine Netzwerkschnittstelle (%). Nimm die Adresse ohne Zusatz.")
        elif not self._valid_host():
            found.append(f"Die Adresse {self.host} ist keine IP-Adresse.")
        elif not self.port_free(self.host, self.port):
            found.append(f"Der Port {self.port} ist schon belegt. Wähle mit --port einen anderen.")
        return found

    def _sandbox_problems(self) -> list[str]:
        """Probelauf mit den Schutzoptionen der Unit; scheitert er, würde der Dienst später nicht starten."""
        text = (self.package / "deploy/native/nodvard-deck.service").read_text(encoding="utf-8")
        argv = ["systemd-run", "--quiet", "--wait", "--collect", "--service-type=exec"]
        argv += [f"--property={key}={value}" for key, value in unit_options(text) if key in NAMESPACE_OPTIONS]
        try:
            self.run([*argv, "/bin/true"])
        except InstallError:
            return ["Der Dienst ließe sich hier mit seinen Schutzoptionen nicht starten (Probelauf gescheitert). "
                    + self._sandbox_hint()]
        return []

    def _sandbox_hint(self) -> str:
        if self._container() == "lxc":
            return NESTING_HINT
        return "Was gefehlt hat, zeigt: journalctl -n 20"

    def _container(self) -> str | None:
        try:
            fd = os.open(self.paths.container, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, encoding="utf-8") as fh:
                return fh.read(64).strip()
        except (OSError, UnicodeDecodeError):
            return None

    def _has_venv(self) -> bool:
        try:
            self.run([self.python, "-I", "-c", "import ensurepip, venv"])
        except InstallError:
            return False
        return True

    def _valid_host(self) -> bool:
        try:
            ipaddress.ip_address(self.host)
        except ValueError:
            return False
        return True

    def _package_problems(self) -> list[str]:
        missing = [name for name in REQUIRED_IN_PACKAGE if not (self.package / name).exists()]
        if missing:
            return [f"Das Paket in {self.package} ist unvollständig, es fehlt: {', '.join(missing)}"]
        found = []
        unexpected = sorted(set(os.listdir(self.package)) - set(PACKAGE_TOP))
        unexpected += [f"frontend/{name}" for name in sorted(os.listdir(self.package / "frontend")) if name != "dist"]
        if unexpected:
            shown = ", ".join(name if name.isprintable() else ascii(name) for name in unexpected[:5])
            found.append(f"Das Paket enthält, was nicht hineingehört ({shown}). Nimm ein frisch geladenes Paket.")
        if self.version is None:
            found.append("Die Version des Pakets ist nicht lesbar.")
        wheels = self.package / "wheels"
        for name in ("nodvard_deck", "nodvard_sdk"):
            if not any(wheels.glob(f"{name}-*.whl")):
                found.append(f"Im Paket fehlt das Wheel {name}.")
        if links_in(self.package):
            found.append("Das Paket enthält Verknüpfungen. Ein echtes Paket hat keine, nimm ein frisch geladenes.")
        return found

    # --- Installation --------------------------------------------------------------------------------------------------

    def install(self) -> int:
        problems = self.problems()
        if problems:
            self.out("Die Installation kann nicht beginnen. Es wurde nichts verändert:")
            for problem in problems:
                self.out(f"  - {problem}")
            return 1
        assert self.version is not None
        # Sonst entstehen Programmordner bei einer strengen umask von root nur für root lesbar.
        old_umask = os.umask(0o022)
        try:
            return self._install()
        finally:
            os.umask(old_umask)

    def _install(self) -> int:
        try:
            self._create_user()
            self._create_data_dir()
            self._install_release()
            self._write_config()
            self._install_unit()
            self._start()
        except (InstallError, OSError) as error:
            self.out(f"FEHLER: {error}")
            self._rollback()
            return 1
        except BaseException:
            self.out("Abgebrochen.")
            self._rollback()
            raise
        try:
            self._install_ocr()
            return self._wait_until_ready()
        except KeyboardInterrupt:
            self.out("Abgebrochen. Nodvard Deck ist installiert und gestartet, nur die Texterkennung oder das Warten fehlt.")
            self.out("Wie es dem Dienst geht, zeigt: journalctl -u nodvard-deck")
            return 130

    def _step(self, undo_text: str, undo: Callable[[], None]) -> None:
        self._undo.append((undo_text, undo))

    def _rollback(self) -> None:
        self.out("Ich nehme zurück, was die Installation angelegt hat.")
        # Ein zweiter Abbruch würde sonst eine halb zurückgenommene Installation liegen lassen.
        held = {number: signal.signal(number, signal.SIG_IGN) for number in HELD_SIGNALS}
        try:
            for text, undo in reversed(self._undo):
                try:
                    undo()
                except (InstallError, OSError) as error:
                    self.out(f"  Konnte nicht zurücknehmen ({text}): {error}")
            self._undo.clear()
        finally:
            for number, handler in held.items():
                signal.signal(number, handler)

    def _make_parents(self, path: Path) -> None:
        """Legt fehlende Elternordner an; die Rücknahme entfernt genau diese wieder, solange sie leer sind."""
        missing = []
        parent = path.parent
        while not parent.exists() and parent != parent.parent:
            missing.append(parent)
            parent = parent.parent
        for folder in reversed(missing):
            folder.mkdir(mode=0o755)
            self._step(f"Ordner {folder}", lambda folder=folder: _remove_if_empty(folder))

    def _create_user(self) -> None:
        self.run([
            "useradd", "--system", "--user-group", "--home-dir", str(self.paths.data), "--no-create-home",
            "--shell", "/usr/sbin/nologin", SERVICE_USER,
        ])
        self._step("Benutzer", self._remove_user)

    def _remove_user(self) -> None:
        # userdel scheitert, solange ein Prozess des Benutzers läuft, etwa ein Dienst, der noch beendet wird.
        try:
            uid, _ = self.user_ids(SERVICE_USER)
        except KeyError:
            uid = 0
        # Bei der Nummer von root gäbe es immer Prozesse; diesen Fall lehnt die Installation ohnehin ab.
        deadline = self.monotonic() + USER_GONE_WAIT_S
        while uid != 0 and self.user_has_processes(uid) and self.monotonic() < deadline:
            self.sleep(1)
        if uid != 0 and self.user_has_processes(uid):
            raise InstallError(
                f"Prozesse des Benutzers {SERVICE_USER} laufen noch. Entferne ihn später mit: userdel {SERVICE_USER}"
            )
        self.run(["userdel", SERVICE_USER])

    def _create_data_dir(self) -> None:
        uid, gid = self.user_ids(SERVICE_USER)
        if uid == 0 or gid == 0:
            raise InstallError(f"Der Benutzer {SERVICE_USER} hat die Nummer von root.")
        self._make_parents(self.paths.data)
        self.paths.data.mkdir(mode=0o700)
        self._step("Datenordner", lambda: shutil.rmtree(self.paths.data))
        self.chown(self.paths.data, uid, gid)
        os.chmod(self.paths.data, 0o700)

    def _install_release(self) -> None:
        assert self.version is not None
        self._make_parents(self.paths.opt)
        self.paths.opt.mkdir(mode=0o755)
        self._step("Programmordner", lambda: shutil.rmtree(self.paths.opt))
        os.chmod(self.paths.opt, 0o755)
        self.paths.releases.mkdir(mode=0o755)
        os.chmod(self.paths.releases, 0o755)
        release = self.paths.releases / self.version
        self.out(f"Kopiere Nodvard Deck {self.version} nach {release}")
        shutil.copytree(self.package, release, symlinks=True)
        build_release(release, self.version, self.python, self.run, self.out)
        os.symlink(Path("releases") / self.version, self.paths.current)

    def _write_config(self) -> None:
        _, gid = self.user_ids(SERVICE_USER)
        self._make_parents(self.paths.etc)
        self.paths.etc.mkdir(mode=0o755)
        self._step("Einstellungen", lambda: shutil.rmtree(self.paths.etc))
        os.chmod(self.paths.etc, 0o755)
        _write_new(self.paths.instance, secrets.token_urlsafe(32) + "\n", 0o644)
        _write_new(self.paths.env, env_file_text(self.host, self.port), 0o640)
        self.chown(self.paths.env, 0, gid)

    def _install_unit(self) -> None:
        text = (self.package / "deploy/native/nodvard-deck.service").read_text(encoding="utf-8")
        self._make_parents(self.paths.unit)
        _write_new(self.paths.unit, text, 0o644)
        self._step("Dienst", self._remove_unit)
        self._make_parents(self.paths.command)
        _write_new(self.paths.command, UPDATE_COMMAND, 0o755)
        self._step("Update-Befehl", lambda: self.paths.command.unlink(missing_ok=True))

    def _remove_unit(self) -> None:
        self.paths.unit.unlink(missing_ok=True)
        self.run(["systemctl", "daemon-reload"])

    def _start(self) -> None:
        self.run(["systemctl", "daemon-reload"])
        self._step("Dienst gestartet", lambda: self.run(["systemctl", "disable", "--now", SERVICE_NAME]))
        try:
            self.run(["systemctl", "enable", "--now", SERVICE_NAME])
        except InstallError as error:
            if self._container() == "lxc":
                raise InstallError(f"{error}\nIm Container fehlt dafür oft die Verschachtelung. {NESTING_HINT}") from error
            raise

    def _install_ocr(self) -> None:
        if not (self.package / "extensions/documents").is_dir() or self.which("tesseract") is not None:
            return
        self.out("Installiere die Texterkennung für Dokumente (tesseract)")
        apt = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
        try:
            # Frische Vorlagen haben oft noch keine Paketlisten.
            self.run([*apt, "update"])
            self.run([*apt, "install", "-y", "--no-install-recommends", "tesseract-ocr", "tesseract-ocr-deu"])
        except InstallError:
            self.out("Hinweis: Die Texterkennung ließ sich nicht installieren. Dokumente gehen trotzdem, nur ohne erkannten Text.")
            self.out("         Später nachholen mit: apt update && apt install tesseract-ocr tesseract-ocr-deu")

    def _wait_until_ready(self) -> int:
        self.out("Warte, bis Nodvard Deck antwortet")
        deadline = self.monotonic() + self.health_wait_s
        status = None
        while self.monotonic() < deadline:
            status = self.health(self.host, self.port)
            if status in ("ok", "rescue"):
                break
            self.sleep(2)
        if status in ("ok", "rescue"):
            address = ipaddress.ip_address(self.host)
            netloc = "<Adresse dieses Rechners>" if address.is_unspecified else (
                f"[{address}]" if address.version == 6 else str(address)
            )
            if status == "ok":
                self.out(f"Fertig. Nodvard Deck läuft: http://{netloc}:{self.port}")
            else:
                self.out("Nodvard Deck ist installiert, der Start ist aber gescheitert. Statt der Anwendung läuft die Notseite.")
            mapped = address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) else None
            if (mapped or address).is_loopback:
                page = "Deck" if status == "ok" else "Die Notseite"
                self.out(f"{page} ist nur auf diesem Rechner erreichbar.")
                self.out("Starte auf deinem eigenen Rechner einen SSH-Tunnel (ersetze BENUTZER@SERVER durch deinen SSH-Zugang):")
                self.out(f"  ssh -N -L '127.0.0.1:{self.port}:{netloc}:{self.port}' BENUTZER@SERVER")
                self.out(f"Öffne danach http://127.0.0.1:{self.port} auf deinem Rechner.")
            if status == "ok":
                code = self._setup_code()
                if code:
                    self.out(f"Einrichtungscode für das erste Konto: {code}")
                return 0
        else:
            self.out("Nodvard Deck ist installiert, antwortet aber noch nicht.")
        self.out("Was passiert ist, zeigt: journalctl -u nodvard-deck")
        return 1

    def _setup_code(self) -> str | None:
        try:
            fd = os.open(self.paths.data / "setup_code.txt", os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, encoding="utf-8") as fh:
                code = fh.read(128).strip()
        except (OSError, UnicodeDecodeError):
            return None
        return code if re.fullmatch(r"[A-Z0-9-]{12,64}", code) else None


def _write_new(path: Path, text: str, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    # Die Datei ist ab hier unsere; bleibt sie halb geschrieben liegen, blockiert sie jede neue Installation.
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, mode)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _remove_if_empty(folder: Path) -> None:
    try:
        folder.rmdir()
    except FileNotFoundError:
        pass
    except OSError as error:
        if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise


def _root_read_only(top: Path) -> None:
    """Alles gehört root und ist für andere nur lesbar; der Dienst kann seinen eigenen Code nicht ändern."""
    for current, dirs, files in os.walk(top):
        for name in (*dirs, *files):
            path = os.path.join(current, name)
            if os.path.islink(path):
                continue
            mode = os.stat(path).st_mode
            os.chmod(path, 0o755 if (os.path.isdir(path) or mode & 0o100) else 0o644)
    os.chmod(top, 0o755)


def _run(argv: Sequence[str]) -> None:
    try:
        result = subprocess.run(list(argv), check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    except OSError as error:
        raise InstallError(f"{argv[0]} ließ sich nicht starten: {error}") from error
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-5:])
        raise InstallError(f"{argv[0]} ist mit Code {result.returncode} gescheitert.\n{tail}".rstrip())


def _user_exists(name: str) -> bool:
    import pwd

    try:
        pwd.getpwnam(name)
    except KeyError:
        return False
    return True


def _group_exists(name: str) -> bool:
    import grp

    try:
        grp.getgrnam(name)
    except KeyError:
        return False
    return True


def _user_has_processes(uid: int) -> bool:
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            with open(os.path.join(entry.path, "status"), encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("Uid:"):
                        if int(line.split()[1]) == uid:
                            return True
                        break
        except (OSError, ValueError, IndexError):
            continue
    return False


def _user_ids(name: str) -> tuple[int, int]:
    import pwd

    entry = pwd.getpwnam(name)
    return entry.pw_uid, entry.pw_gid


def _interrupt(number: int, frame: object) -> None:
    raise KeyboardInterrupt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="install.sh", description="Installiert Nodvard Deck ohne Docker.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port der Oberfläche (Vorgabe {DEFAULT_PORT})")
    parser.add_argument(
        "--host", default=DEFAULT_HOST,
        help=f"Adresse, auf der Deck antwortet (Vorgabe {DEFAULT_HOST}); 0.0.0.0 oder :: öffnet alle Netzwerkschnittstellen",
    )
    parser.add_argument("--check", action="store_true", help="nur prüfen, nichts ändern")
    args = parser.parse_args(argv)
    try:
        all_interfaces = ipaddress.ip_address(args.host).is_unspecified
    except ValueError:
        all_interfaces = False
    if all_interfaces:
        print("Hinweis: Deck wird auf allen Netzwerkschnittstellen erreichbar. Beschränke den Zugriff mit einer Firewall.")
    # Reißt die Verbindung ab oder wird das Programm beendet, nimmt die Installation wie bei Strg+C zurück.
    for number in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(number, _interrupt)
    installer = Installer(Path(__file__).resolve().parents[2], host=args.host, port=args.port)
    if args.check:
        problems = installer.problems()
        for problem in problems:
            print(f"  - {problem}")
        print("Alles bereit für die Installation." if not problems else "Es wurde nichts verändert.")
        return 1 if problems else 0
    return installer.install()


if __name__ == "__main__":
    raise SystemExit(main())
