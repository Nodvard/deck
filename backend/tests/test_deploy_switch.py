"""Die Deploy-Skripte (pi_switch.sh, deploy_pi.sh, backup.sh, restore.sh) echt per Bash, mit nachgebautem `docker`
und `curl` im PATH, die Images und Container in einer JSON-Datei führen."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SWITCH = ROOT / "deploy" / "pi_switch.sh"
DEPLOY = ROOT / "scripts" / "deploy_pi.sh"

# `sync` ohne Ziel tut nichts; mit Dateien endet es wie das echte mit 1, sobald eine davon fehlt (Optionen zählen nicht).
SYNC_STUB = """#!/bin/sh
for f in "$@"; do
  case "$f" in -*) continue ;; esac
  if [ ! -e "$f" ]; then echo "sync: error opening '$f': No such file or directory" >&2; exit 1; fi
done
exit 0
"""

needs_bash = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="braucht eine echte POSIX-Shell (und Python-Skripte als docker-/curl-Attrappe im PATH)",
)


def _has_gnu_tar() -> bool:
    try:
        return "GNU tar" in subprocess.run(["tar", "--version"], capture_output=True, text=True, check=False).stdout
    except OSError:
        return False


# Der Hilfscontainer entpackt mit GNU tar (Debian); die Pruefungen gegen boesartige Namen beschreiben dessen Verhalten.
needs_gnu_tar = pytest.mark.skipif(not _has_gnu_tar(), reason="braucht GNU tar (wie im Hilfscontainer)")

OLD, NEW, BAD, MID, OLDER, LOOP = "sha256:old", "sha256:new", "sha256:bad", "sha256:mid", "sha256:older", "sha256:loop"
VOL = "deploy_lattice_data"
NEW_C = "deploy-nodvard-deck-1"
NEW_C_ID = "a" * 64
BACKUP_STOP = f"container stop {NEW_C_ID}"
BACKUP_START = f"container start {NEW_C_ID}"
BACKUP_IMAGE_PROBE = "image inspect -f {{.Id}} nodvard-deck:latest"
PRE_RENAME_C = "deploy-lattice-1"
UP = "compose -p deploy up -d --no-build"
# backup.sh und restore.sh fragen das als Erstes ab; es liest nur, darum zählen die Tests die übrigen Aufrufe.
PRE_RENAME_PROBE = f"container inspect -f {{{{.State.Status}}}} {PRE_RENAME_C}"

# `docker`-Attrappe. Zustand: {"images": {ref: id}, "containers": {name: {"image", "running", ...}}}.
DOCKER_STUB = r'''#!__PYTHON__
import json, os, re, signal, sys

if "STUB_STATE" not in os.environ:
    probe = os.path.join(os.path.dirname(__file__), "compose-probe.json")
    with open(probe, encoding="utf-8") as fh:
        os.environ.update(json.load(fh))

STATE = os.environ["STUB_STATE"]
with open(STATE + ".calls", "a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]).replace("\n", "\\n") + "\n")
try:  # die Sperre von backup.sh/restore.sh (Deskriptor 9) darf Docker nicht erreichen
    os.fstat(9)
except OSError:
    pass
else:
    with open(STATE + ".fd9", "a", encoding="utf-8") as fh:
        fh.write(" ".join(sys.argv[1:]) + "\n")
with open(STATE, encoding="utf-8") as fh:
    st = json.load(fh)
args = sys.argv[1:]
NEW_C = "deploy-nodvard-deck-1"
NEW_C_ID = "__SERVICE_ID__"
env = os.environ.get


def save():
    with open(STATE, "w", encoding="utf-8") as fh:
        json.dump(st, fh)


def fmt_of(rest):
    for flag in ("-f", "--format"):
        if flag in rest:
            return rest[rest.index(flag) + 1]
    return None


def out(value):
    sys.stdout.write(value + "\n")


def state_of(c):
    if c.get("restarting"):
        return "restarting"
    return c.get("status") or ("running" if c["running"] else "exited")


def is_check(a):
    """Die Vorabpruefung von backup.sh / restore.sh: liegt die Marke eines unterbrochenen Austauschs?"""
    script = a[-1] if a else ""
    return "-c" in a and ".restore-austausch" in script and "tar xzf -" not in script and ".restore-alt" not in script


def is_source_check(a):
    return "-c" in a and "--entrypoint" in a and a[a.index("--entrypoint") + 1] == "python"


def swap_path(volume):
    """PATH fuer das echte Austausch-Skript. STUB_SWAP_FAILS=alt|neu (1 = neu): `mv` scheitert beim Beiseiteschieben der alten
    bzw. beim Einsetzen der neuen Daten, nachdem es den ersten Eintrag schon verschoben hat -- wie ein echter Abbruch mittendrin."""
    import shutil

    where = env("STUB_SWAP_FAILS")
    if where in (None, ""):
        return os.environ["PATH"]
    target = ".restore-alt/" if where == "alt" else "."
    shim_dir = os.path.join(volume + ".bin")
    os.makedirs(shim_dir, exist_ok=True)
    real = shutil.which("mv")
    with open(os.path.join(shim_dir, "mv"), "w", encoding="utf-8") as fh:
        fh.write(
            "#!/bin/sh\n"
            'if [ "$1" = "-t" ] && [ "$2" = "%s" ]; then\n'
            '  dir="$2"; shift 2\n'
            '  "%s" -t "$dir" "$1"\n'
            '  echo "mv: cannot move: Input/output error" >&2\n'
            "  exit 1\n"
            "fi\n"
            'exec "%s" "$@"\n' % (target, real, real)
        )
    os.chmod(os.path.join(shim_dir, "mv"), 0o755)
    return shim_dir + os.pathsep + os.environ["PATH"]


def helper_container(a, image="nodvard-deck"):
    """Hilfscontainer für backup.sh und restore.sh (tar, sh, python)."""
    import hashlib, io, stat, subprocess, tarfile, time

    if image not in a:
        return
    entry = a[a.index("--entrypoint") + 1] if "--entrypoint" in a else None
    binds = [a[i + 1].split(":") for i, x in enumerate(a) if x == "-v"]
    cmd = a[a.index(image) + 1:]
    has_tty = "-T" not in a if image == "nodvard-deck" else "-t" in a or "--tty" in a
    # Der Container laeuft als Benutzer 1000: einen root-eigenen Ordner (STUB_ROOT_OWNED_DIR) darf er weder lesen noch beschreiben.
    for src, *_ in binds:
        if env("STUB_ROOT_OWNED_DIR") and src == env("STUB_ROOT_OWNED_DIR"):
            sys.stderr.write("tar: /backup: Cannot open: Permission denied\n")
            sys.exit(2)
    if image == "nodvard-deck":
        sys.stderr.write(" Container deploy-nodvard-deck-run-1  Creating\n Container deploy-nodvard-deck-run-1  Started\n")
    if entry == "tar" and cmd[:2] == ["czf", "-"]:
        if has_tty:
            sys.stderr.write("the input device is not a TTY\n")
            sys.exit(1)
        if env("STUB_VOLUME"):  # das echte tar gegen den Ersatz-Ordner, mit genau den Optionen des Skripts
            sys.stdout.flush()
            done = subprocess.run(["tar", *[x.replace("/app/data", env("STUB_VOLUME")) for x in cmd]], stdout=sys.stdout.buffer)
            sys.exit(done.returncode)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            if env("STUB_TAR_TINY") != "1":
                for name, payload in (("lattice.db", os.urandom(8192)), ("jwt_secret.key", os.urandom(64))):
                    info = tarfile.TarInfo("./" + name)
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
        data = buf.getvalue()
        out = sys.stdout.buffer
        if env("STUB_TAR_EMPTY") == "1":
            sys.exit(0)
        if env("STUB_TAR_NOISE") == "1":  # Fremdausgabe vor den tar-Daten
            out.write(b"Container deploy-nodvard-deck-run-1 Creating\n")
        if env("STUB_TAR_TRUNCATED") == "1":  # abgeschnitten, aber Exit 0
            data = data[: len(data) * 6 // 10]
        if env("STUB_TAR_FAILS_HALFWAY") == "1":  # halbe Ausgabe, dann Fehler (volle Karte o. ae.)
            out.write(data[: len(data) // 2])
            out.flush()
            sys.stderr.write("tar: write error\n")
            sys.exit(2)
        out.write(data)
        out.flush()
        sys.exit(0)
    if entry == "sh" and cmd[:1] == ["-c"] and "tar xzf -" in cmd[1]:
        # Schritt 1 von restore.sh: entpacken. Mit STUB_VOLUME=<Ordner> laeuft das echte Skript gegen diesen Ordner
        # (statt /app/data); ohne bildet die Attrappe nur nach, dass die Datei ankommt.
        if has_tty:
            sys.stderr.write("the input device is not a TTY\n")
            sys.exit(1)
        if env("STUB_HUP_ON_UNPACK") == "1":  # die SSH-Verbindung reisst mitten im Einspielen ab: SIGHUP an die ganze Gruppe
            os.kill(os.getppid(), signal.SIGHUP)
            os.kill(os.getpid(), signal.SIGHUP)
        if env("STUB_INT_ON_UNPACK") == "1":  # Ctrl-C mitten im Entpacken: die Shell und der Hilfsprozess sterben an SIGINT
            data = sys.stdin.buffer.read()
            if env("STUB_VOLUME"):  # das echte Entpack-Skript laeuft schon und bekommt nur noch einen halben Datenstrom
                proc = subprocess.Popen(["sh", "-c", cmd[1].replace("/app/data", env("STUB_VOLUME"))], stdin=subprocess.PIPE)
                proc.stdin.write(data[: len(data) // 2])
                proc.stdin.flush()
                os.kill(os.getppid(), signal.SIGINT)
                proc.stdin.close()
                proc.wait()
            else:
                os.kill(os.getppid(), signal.SIGINT)
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(10)
        if env("STUB_UNPACK_GATE"):  # wartet mitten im Entpacken, bis der Test weitermachen laesst (z. B. nach dem Auflegen)
            open(env("STUB_UNPACK_GATE") + ".started", "w").close()
            for _ in range(200):
                if os.path.exists(env("STUB_UNPACK_GATE") + ".go"):
                    break
                time.sleep(0.05)
        data = sys.stdin.buffer.read()
        with open(STATE + ".restored", "wb") as fh:
            fh.write(data)
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
                names = tf.getnames()
        except Exception:
            sys.stderr.write("tar: Error is not recoverable: exiting now\n")
            sys.exit(2)
        volume = env("STUB_VOLUME")
        if env("STUB_RESTORE_FAILS") == "1" and not volume:
            sys.exit(2)
        with open(STATE + ".restored.names", "w", encoding="utf-8") as fh:
            fh.write("\n".join(names))
        if volume:
            if env("STUB_RESTORE_FAILS") == "1":  # der Datenstrom bricht mitten ab
                data = data[: len(data) // 2]
            done = subprocess.run(["sh", "-c", cmd[1].replace("/app/data", volume)], input=data)
            sys.exit(done.returncode)
        sys.exit(0)
    if entry == "sh" and is_check(cmd):
        # Vorabpruefung (Marke eines unterbrochenen Austauschs): mit STUB_VOLUME das echte Skript, sonst "keine Marke".
        if has_tty:
            sys.stderr.write("the input device is not a TTY\n")
            sys.exit(1)
        if env("STUB_CHECK_FAILS") == "1":
            sys.stderr.write("Error response from daemon: something went wrong\n")
            sys.exit(1)
        if env("STUB_VOLUME"):
            sys.exit(subprocess.run(["sh", "-c", cmd[1].replace("/app/data", env("STUB_VOLUME"))], stdin=subprocess.DEVNULL).returncode)
        sys.exit(0)
    if entry == "sh" and cmd[:1] == ["-c"] and ".restore-alt" in cmd[1]:
        # Schritt 2 von restore.sh: austauschen (nur Umbenennungen).
        if has_tty:
            sys.stderr.write("the input device is not a TTY\n")
            sys.exit(1)
        if env("STUB_SIGNAL_ON_SWAP"):  # HUP / INT / TERM waehrend des Austauschs, an die Shell und an diesen Prozess (wie vom Terminal)
            for pid in (os.getppid(), os.getpid()):
                os.kill(pid, getattr(signal, "SIG" + env("STUB_SIGNAL_ON_SWAP")))
            time.sleep(0.2)
        volume = env("STUB_VOLUME")
        if volume:  # das echte Skript; mit STUB_SWAP_FAILS scheitert dabei `mv` mittendrin
            done = subprocess.run(["sh", "-c", cmd[1].replace("/app/data", volume)], stdin=subprocess.DEVNULL, env={**os.environ, "PATH": swap_path(volume)})
            sys.exit(done.returncode)
        if env("STUB_SWAP_FAILS"):
            sys.stderr.write("mv: cannot move: Input/output error\n")
            sys.exit(2)
        sys.exit(0)
    volume = env("STUB_BACKUP_DATABASES")
    if entry == "python" and (is_source_check(a) or (volume and cmd[-1] in ("backup-key", "create-backup"))):
        from pathlib import Path

        volume = Path(volume) if volume else Path(STATE).parent / "data"

        forwarded = {}
        for i, flag in enumerate(a):
            if flag == "--env":
                name, separator, value = a[i + 1].partition("=")
                value = value if separator else env(name)
                if value is not None:
                    forwarded[name] = str(volume) if value == "/app/data" else value.replace("/app/data/", str(volume) + "/", 1)
        for field in ("DATA_DIR", "DATABASE_URL", "MASTER_KEY_PATH", "VAULT_KEYRING_PATH", "EXT_DATA_DIR", "JWT_SECRET_PATH", "JWT_SECRET"):
            os.environ.pop("NODVARD_DECK_" + field, None)
            os.environ.pop("LATTICE_" + field, None)
        os.environ.update(forwarded)
        os.chdir(volume.parent)
        if is_source_check(a):
            exec(cmd[1].replace('Path("/app/data")', f"Path({str(volume)!r})"), {})
            sys.exit(0)

        from unittest.mock import patch

        from nodvard_deck import admin
        from nodvard_deck.config import Settings

        with patch.object(admin, "drop_root_to_data_owner"):
            sys.exit(admin.main([cmd[-1]], Settings(_env_file=None, data_dir=volume)))
    if entry == "python" and "backup-key" in cmd:
        # STUB_BACKUP_KEY: leer = kein Schluessel, `alt` = Image ohne den Befehl, `kaputt` = DB unlesbar, sonst key_id.
        if has_tty:
            sys.stderr.write("the input device is not a TTY\n")
            sys.exit(1)
        key = env("STUB_BACKUP_KEY", "")
        if key == "alt":
            sys.stderr.write("python -m nodvard_deck.admin: error: argument BEFEHL: invalid choice: 'backup-key'\n")
            sys.exit(2)
        if key == "kaputt":
            sys.stderr.write("Fehler: Die Datenbank liess sich nicht oeffnen (OperationalError: disk I/O error).\n")
            sys.exit(2)
        sys.stdout.write(("schluessel " + key if key else "kein-schluessel") + "\n")
        sys.exit(0)
    if entry == "python" and "create-backup" in cmd:
        if has_tty:
            sys.stderr.write("the input device is not a TTY\n")
            sys.exit(1)
        data = b"NODVARD-DECK-BACKUP/1\n" + b'{"mode": "schluessel"}\n' + os.urandom(4096)
        if env("STUB_NDBAK_NOISE") == "1":  # Fremdausgabe vor der Sicherung
            data = b"Container deploy-nodvard-deck-run-1 Creating\n" + data
        sys.stdout.buffer.write(data[: len(data) // 2] if env("STUB_NDBAK_FAILS_HALFWAY") == "1" else data)
        sys.stdout.buffer.flush()
        if env("STUB_NDBAK_FAILS_HALFWAY") == "1":
            sys.stderr.write("Fehler: Die Sicherung liess sich nicht erstellen (Zu wenig freier Speicher).\n")
            sys.exit(2)
        sys.exit(0)
    if entry == "python" and "restore-backup" in cmd:
        # Haelt fest, WAS der Container unter /backup zu sehen bekommt (Ordner und Datei, mit Rechten).
        info = []
        for src, dst, *_ in binds:
            files = {}
            for name in os.listdir(src):
                path = os.path.join(src, name)
                with open(path, "rb") as fh:
                    sha = hashlib.sha256(fh.read()).hexdigest()
                files[name] = {"mode": stat.S_IMODE(os.stat(path).st_mode), "uid": os.stat(path).st_uid, "sha": sha}
            info.append({"src": src, "dst": dst, "dir_mode": stat.S_IMODE(os.stat(src).st_mode), "dir_uid": os.stat(src).st_uid, "files": files, "arg": cmd[-1]})
        with open(STATE + ".ndbak", "w", encoding="utf-8") as fh:
            json.dump(info, fh)
        sys.exit(1 if env("STUB_NDBAK_FAILS") == "1" else 0)


cmd = args[0] if args else ""
rest = args[1:]
if env("STUB_DOCKER_NO_ACCESS") == "1":  # kein Zugriff auf den Docker-Dienst (nicht in der Gruppe, ohne sudo): jeder Befehl scheitert so
    sys.stderr.write("permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock\n")
    sys.exit(1)
if cmd == "info":
    sys.exit(1 if env("STUB_DOCKER_DOWN") == "1" else 0)
elif cmd == "image" and rest and rest[0] == "inspect":
    ref = rest[-1]
    fmt = fmt_of(rest)
    if fmt and "Architecture" in fmt:
        out("arm64")
        sys.exit(0)
    if ref not in st["images"]:
        sys.stderr.write("Error: No such image: %s\n" % ref)
        sys.exit(1)
    out(st["images"][ref] if fmt else json.dumps([{"Id": st["images"][ref]}]))
elif cmd == "container" and rest and rest[0] == "inspect":
    name = NEW_C if rest[-1] == NEW_C_ID else rest[-1]
    fmt = fmt_of(rest)
    if name not in st["containers"]:
        sys.stderr.write("Error: No such container: %s\n" % name)
        sys.exit(1)
    c = st["containers"][name]
    if fmt and ".Created" in fmt:
        out(env("STUB_CREATED", "2026-10-02T03:00:00.123456789Z"))
    elif fmt == (
        '{{range .Mounts}}{{json .Destination}} {{.Type}}{{if .Name}} {{.Name}}{{end}}{{println}}{{end}}'
        '{{range $path, $_ := .HostConfig.Tmpfs}}{{json $path}} tmpfs{{println}}{{end}}'
        '{{range .HostConfig.Mounts}}{{if and .VolumeOptions .VolumeOptions.Subpath}}'
        '{{json .Target}} volume-subpath{{println}}{{end}}{{end}}'
    ):
        mounts = [{"Type": "volume", "Name": c.get("volume", "deploy_lattice_data"), "Destination": "/app/data"}]
        for mount in [*mounts, *c.get("mounts", [])]:
            name = " " + mount["Name"] if mount.get("Name") else ""
            out(f'{json.dumps(mount["Destination"], ensure_ascii=False)} {mount["Type"]}{name}')
        config = c.get("host_config", {})
        for dest in config.get("Tmpfs", {}):
            out(f'{json.dumps(dest, ensure_ascii=False)} tmpfs')
        for mount in config.get("Mounts", []):
            if mount.get("VolumeOptions", {}).get("Subpath"):
                out(f'{json.dumps(mount["Target"], ensure_ascii=False)} volume-subpath')
    elif fmt == '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Name}}{{end}}{{end}}':
        out(c.get("volume", "deploy_lattice_data"))
    elif fmt and "Mounts" in fmt:
        sys.exit("docker-Attrappe: unbekanntes Format für Einbindungen")
    elif fmt == "{{.Config.WorkingDir}}.":
        out(c.get("working_dir", "/app") + ".")
    elif fmt and ".Config.Env" in fmt:
        name = re.search(r'"(NODVARD_DECK_[A-Z_]+)"', fmt).group(1)
        settings = c.get("env", {})
        value = c.get(name.removeprefix("NODVARD_DECK_").lower())
        if value is not None:
            settings = {name: value, **settings}
        if '(lower (index (split' in fmt:
            matches = [f"{n}={v}" for n, v in settings.items() if n.lower() == name.lower()]
            if name == "NODVARD_DECK_JWT_SECRET" and "=aus-umgebung" in fmt:
                matches = [name + ("=aus-umgebung" if entry.partition("=")[2] else "=") for entry in matches]
            out(("!" if len(matches) > 1 else "".join(matches)) + ".")
        else:
            out((f"{name}={settings[name]}" if name in settings else "") + ".")
    elif fmt and "Restarting" in fmt:
        out("true" if c.get("restarting") else "false")
    elif fmt and "Status" in fmt:
        out(state_of(c))
    elif fmt and ".Image" in fmt:
        out(c["image"])
    else:
        out(json.dumps([c]))
elif cmd == "container" and rest and rest[0] == "ls":
    filters = {rest[i + 1] for i, flag in enumerate(rest) if flag == "--filter"}
    if filters != {"label=com.docker.compose.project=deploy", "label=com.docker.compose.service=nodvard-deck",
                   "label=com.docker.compose.oneoff=False"}:
        sys.exit("docker-Attrappe: Container-Auswahl ohne passende Compose-Labels")
    if NEW_C in st["containers"]:
        out(NEW_C_ID)
elif cmd == "container" and rest and rest[0] in ("stop", "start"):
    if rest[1:] != [NEW_C_ID] or NEW_C not in st["containers"]:
        sys.exit("docker-Attrappe: unbekannte Container-ID")
    st["containers"][NEW_C]["running"] = rest[0] == "start"
    save()
elif cmd == "run":
    image = st["images"].get("nodvard-deck:latest")
    mount = "type=volume,source=deploy_lattice_data,target=/app/data,volume-nocopy"
    if image not in rest or mount not in rest or "--pull" not in rest or rest[rest.index("--pull") + 1] != "never":
        sys.exit("docker-Attrappe: Hilfscontainer ohne lokales Image oder Datenvolume")
    if env("STUB_RUN_FAILS") == "1" and not is_check(rest) and not is_source_check(rest) and "backup-key" not in rest:
        sys.exit(1)
    helper_container(rest, image)
    sys.exit(0)
elif cmd == "tag":
    src, dst = rest
    if src not in st["images"]:
        sys.stderr.write("Error: No such image: %s\n" % src)
        sys.exit(1)
    st["images"][dst] = st["images"][src]
    save()
elif cmd == "rm":
    st["containers"].pop(rest[-1], None)
    save()
elif cmd == "rmi":
    if env("STUB_RMI_FAILS") == "1":
        sys.stderr.write("Error: conflict: unable to remove image\n")
        sys.exit(1)
    st["images"].pop(rest[-1], None)
    save()
elif cmd == "images":
    repo = rest[0]
    for ref in sorted(st["images"]):
        if ref.startswith(repo + ":"):
            out(ref.split(":", 1)[1])
elif cmd == "compose":
    if rest[:2] != ["-p", "deploy"]:
        sys.stderr.write("docker-Attrappe: compose ohne -p deploy\n")
        sys.exit(97)
    rest = rest[2:]
    if "config" in rest and env("STUB_REAL_COMPOSE"):
        executable = env("STUB_REAL_COMPOSE")
        os.execv(executable, [executable, "compose", "-p", "deploy", *rest])
    if rest and rest[0] in ("stop", "start", "restart"):
        c = st["containers"].get(NEW_C)
        if c is None:
            sys.stderr.write("Error: no container found for service\n")
            sys.exit(1 if rest[0] != "stop" else 0)
        c["running"] = rest[0] != "stop"
        save()
    elif rest and rest[0] == "run":
        # Die Frage nach dem Sicherungsschluessel gehoert zur Vorabpruefung; scheitern soll der Lauf, der Daten bewegt.
        if env("STUB_RUN_FAILS") == "1" and not is_check(rest) and "backup-key" not in rest:
            sys.exit(1)
        helper_container(rest[1:])
        sys.exit(0)
    elif rest and rest[0] == "config":
        sys.exit(1 if env("STUB_COMPOSE_CONFIG_FAIL") == "1" else 0)
    elif rest[:1] == ["--env-file"] and rest[2:] == ["-f", "-", "config", "--profiles"]:
        sys.stdin.read()
        for name in env("STUB_COMPOSE_NONEMPTY", "").split():
            out("dotenv-" + name)
    elif rest[:1] == ["--env-file"] and rest[2:] == ["-f", "-", "config", "--format", "json"]:
        sys.stdin.read()
    elif rest[:1] == ["--env-file"] and rest[2:] == ["config", "-q"]:
        sys.exit(1 if env("STUB_MIGRATED_CONFIG_FAIL") == "1" else 0)
    elif rest and rest[0] == "up":
        if env("STUB_HUP_PARENT") == "1":
            os.kill(os.getppid(), signal.SIGHUP)
        if env("STUB_HUP_PID_FILE"):
            # Leitungsabbruch: die aeussere Shell (ssh-Sitzung) bekommt SIGHUP.
            with open(env("STUB_HUP_PID_FILE"), encoding="utf-8") as pid_fh:
                os.kill(int(pid_fh.read().strip()), signal.SIGHUP)
        image = st["images"].get("nodvard-deck:latest")
        if image is None:
            sys.stderr.write("Error: pull access denied for nodvard-deck\n")
            sys.exit(1)
        # STUB_UP_FAILS=<Image>: Compose scheitert mit diesem Image, bevor es den Container anfasst.
        if image == env("STUB_UP_FAILS"):
            sys.stderr.write("Error: failed to create container\n")
            sys.exit(1)
        c = {"image": image, "running": True, "volume": env("STUB_COMPOSE_VOLUME") or "deploy_lattice_data"}
        if image == "sha256:bad":
            c["running"], c["status"] = False, "exited"
        if image == "sha256:loop":
            c["running"], c["restarting"] = True, True
        st["containers"][NEW_C] = c
        save()
    else:
        sys.stderr.write("docker-Attrappe kennt nicht: compose %s\n" % " ".join(rest))
        sys.exit(99)
elif cmd == "load":
    tag = sys.stdin.read().strip()
    if tag and tag not in st["images"]:
        st["images"][tag] = env("STUB_NEW_ID", "sha256:new")
        save()
elif cmd == "save":
    out(rest[-1])
elif cmd == "cp":
    # `docker cp <container>:.../.boot/state.json -`: tar-Strom, auch bei gestopptem Container (Volume). STUB_BOOTSTATE
    # (JSON) ist der Stand im Volume, so wie der Dienst ihn schreibt; ohne Angabe gestartet ohne Migration, leer = fehlt.
    import io, tarfile
    raw = env("STUB_BOOTSTATE", '{"started_ok": true}')
    if rest[0].split(":", 1)[0] not in st["containers"] or not raw:
        sys.stderr.write("Error: Could not find the file\n")
        sys.exit(1)
    data = (json.dumps(json.loads(raw), indent=1, sort_keys=True) + "\n").encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("state.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    sys.stdout.buffer.write(buf.getvalue())
elif cmd == "logs":
    # `docker logs [--since X] <Container>`: der Text kommt je Image des Containers aus STUB_LOGS (JSON {Image: Text}),
    # ohne Eintrag ist das Protokoll leer. STUB_LOG_LATE="<Image>:<n>": die ersten n Aufrufe ohne --since zeigen bei
    # diesem Image die Zeile "Erweiterungen geladen" noch nicht (das Docker-Protokoll hinkt hinterher).
    name = rest[-1]
    if name not in st["containers"]:
        sys.stderr.write("Error: No such container: %s\n" % name)
        sys.exit(1)
    text = json.loads(env("STUB_LOGS", "{}")).get(st["containers"][name]["image"], "")
    if "--tail" in rest:  # nur die letzten n Zeilen, wie bei Docker
        text = "".join(text.splitlines(True)[-int(rest[rest.index("--tail") + 1]):])
    late = env("STUB_LOG_LATE", "")
    image = st["containers"][name]["image"]
    if late and "--since" not in rest and late.rsplit(":", 1)[0] == image:
        counter = STATE + ".logcalls." + image.replace(":", "_")
        done = int(open(counter).read()) if os.path.exists(counter) else 0
        with open(counter, "w") as fh:
            fh.write(str(done + 1))
        if done < int(late.rsplit(":", 1)[1]):
            text = "".join(line for line in text.splitlines(True) if "Erweiterungen geladen" not in line)
    sys.stdout.write(text)
elif cmd in ("image", "builder"):
    pass
else:
    sys.stderr.write("docker-Attrappe kennt nicht: %s\n" % " ".join(args))
    sys.exit(99)
'''

# `curl`-Attrappe: /health und /auth/bootstrap antworten wie der Dienst, der gerade laeuft.
CURL_STUB = r'''#!__PYTHON__
import json, os, sys

with open(os.environ["STUB_STATE"], encoding="utf-8") as fh:
    st = json.load(fh)
url = sys.argv[-1]
with open(os.environ["STUB_STATE"] + ".curl", "a", encoding="utf-8") as fh:
    fh.write(url + "\n")
with_code = "-w" in sys.argv


def answer(body, code=200):
    print(body + ("\n%d" % code if with_code else ""))


running = {n: c for n, c in st["containers"].items() if c["running"] and not c.get("restarting")}

def no_answer():
    if with_code:
        print("\n000")
    sys.exit(7)


# Der zweite `compose up` ist der Rollback (der erste schaltet um).
calls_file = os.environ["STUB_STATE"] + ".calls"
calls = open(calls_file, encoding="utf-8").read().splitlines() if os.path.exists(calls_file) else []
rolled_back = calls.count("compose -p deploy up -d --no-build") >= 2
no_health_after_rollback = rolled_back and os.environ.get("STUB_NO_HEALTH_AFTER_ROLLBACK") == "1"
if not running or os.environ.get("STUB_NO_HEALTH") == "1" or no_health_after_rollback:
    no_answer()
name, c = sorted(running.items())[0]
if os.environ.get("STUB_UNHEALTHY") == c["image"]:
    no_answer()
# Notseite (nodvard_deck.rescue): STUB_RESCUE=<Image> -- dieses Image antwortet mit der Notseite;
# STUB_RESCUE_AFTER_ROLLBACK=1 -- der alte Stand antwortet nach dem Rollback damit (seine Daten sind fuer ihn zu neu).
rescue_after_rollback = rolled_back and os.environ.get("STUB_RESCUE_AFTER_ROLLBACK") == "1"
rescue = os.environ.get("STUB_RESCUE") == c["image"] or rescue_after_rollback
if rescue:
    if url.endswith("/api/v1/health"):
        answer('{"status":"rescue"}', 503)
    else:
        answer('{"status":"rescue","detail":"Nodvard Deck laeuft im Notfallmodus."}', 503)
    sys.exit(0)
if url.endswith("/api/v1/health"):
    answer('{"status":"ok"}')
    # STUB_CRASH_AFTER_HEALTH=1: das neue Image stuerzt direkt nach seinem ersten Health-Ok ab (der alte Stand nie).
    if os.environ.get("STUB_CRASH_AFTER_HEALTH") == "1" and c["image"] != "sha256:old":
        st["containers"][name]["running"] = False
        st["containers"][name]["status"] = "exited"
        with open(os.environ["STUB_STATE"], "w", encoding="utf-8") as fh:
            json.dump(st, fh)
elif url.endswith("/api/v1/auth/bootstrap"):
    if os.environ.get("STUB_BOOTSTRAP_404") == c["image"]:
        answer('{"detail":"Not Found"}', 404)  # altes Image ohne den Endpunkt
    else:
        # STUB_EMPTY_DATA=1: jedes Image außer dem alten Stand findet leere Daten vor.
        empty = os.environ.get("STUB_EMPTY_DATA") == "1" and c["image"] != "sha256:old"
        answer('{"needed":%s}' % ("true" if empty else "false"))
else:
    sys.exit(22)
'''

SSH_STUB = """#!/usr/bin/env bash
# Attrappe: das letzte Argument ist der Befehl auf dem Pi; er laeuft lokal mit eigenem HOME.
cmd="${@: -1}"
echo "$cmd" >> "$STUB_STATE.ssh"
if [ -n "${STUB_SSH_FAIL:-}" ] && [[ "$cmd" == *"$STUB_SSH_FAIL"* ]]; then exit 255; fi
# STUB_SSH_FORGE=<Antwort>: Aufrufe, die STUB_SSH_FORGE_MATCH enthalten, bekommen diese Antwort statt der echten.
if [ -n "${STUB_SSH_FORGE_MATCH:-}" ] && [[ "$cmd" == *"$STUB_SSH_FORGE_MATCH"* ]]; then printf '%s\n' "$STUB_SSH_FORGE"; exit 0; fi
case "$cmd" in
  hostname*) echo pi-attrappe; exit 0 ;;
esac
HOME="$STUB_HOME" exec bash -c "$cmd"
"""


def _executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Machine:
    """Ein Zustand fuer `docker`/`curl` (Attrappen) samt Aufruf der Skripte."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.switch_script = SWITCH
        self.env_file = tmp_path / "deploy.env"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        _executable(self.bin / "docker", DOCKER_STUB.replace("__PYTHON__", sys.executable).replace("__SERVICE_ID__", NEW_C_ID))
        _executable(self.bin / "curl", CURL_STUB.replace("__PYTHON__", sys.executable))
        # Ein echtes `sync` ohne Ziel (Austausch-Schritt von restore.sh) wartet, bis alle Dateisysteme geschrieben sind.
        # In der vollen Test-Suite schreiben gleichzeitig viele andere Tests, dann dauert das so lange, dass Läufe an ihre
        # 60-Sekunden-Grenze stoßen. Ob und wann die Skripte `sync` aufrufen, prüfen eigene Tests über `_wrap`. Wie das
        # echte `sync` scheitert die Attrappe an einer Datei, die es nicht gibt (`mark` in restore.sh ruft `sync <datei>`).
        _executable(self.bin / "sync", SYNC_STUB)
        self.state_file = tmp_path / "docker-state.json"
        self.set(images={}, containers={})

    def set(self, images: dict[str, str], containers: dict[str, dict]) -> None:
        self.state_file.write_text(json.dumps({"images": images, "containers": containers}), encoding="utf-8")

    @property
    def images(self) -> dict[str, str]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))["images"]

    @property
    def containers(self) -> dict[str, dict]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))["containers"]

    @property
    def all_calls(self) -> list[str]:
        path = Path(str(self.state_file) + ".calls")
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    @property
    def calls(self) -> list[str]:
        return [c for c in self.all_calls if c != PRE_RENAME_PROBE]

    def env(self, **extra: str) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith("STUB_") and k != "COMPOSE_PROJECT_NAME"}
        return {
            **base, "PATH": f"{self.bin}{os.pathsep}{base['PATH']}", "STUB_STATE": str(self.state_file),
            "PI_SWITCH_LOG_DIR": str(self.tmp / "logs"), "RESTORE_LOG_DIR": str(self.tmp / "logs"),
            "DEPLOY_ENV_FILE": str(self.env_file), **extra,
        }

    def switch(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        variables = self.env(**env)
        if self.env_file.exists():
            probe_keys = ("STUB_STATE", "STUB_REAL_COMPOSE", "STUB_COMPOSE_NONEMPTY")
            (self.bin / "compose-probe.json").write_text(
                json.dumps({key: variables[key] for key in probe_keys if key in variables}), encoding="utf-8",
            )
        return subprocess.run(["bash", str(self.switch_script), *args], env=variables, capture_output=True, text=True, timeout=60, check=False)

    def compose_calls(self) -> list[str]:
        return [c for c in self.calls if c.startswith("compose")]


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


@needs_bash
def test_the_scripts_never_reach_the_real_sync_in_these_tests(machine):
    """Siehe `Machine.__init__`: ein `sync` ohne Ziel haengt unter Last, darum findet jedes Skript zuerst die Attrappe.
    Unter Windows fände `shutil.which` das `sync.EXE` von Git Bash statt der Attrappe, darum nur mit echter Shell."""
    assert shutil.which("sync", path=machine.env()["PATH"]) == str(machine.bin / "sync")
    assert subprocess.run(["sync"], env=machine.env(), timeout=5, check=False).returncode == 0
    there = machine.tmp / "da.txt"
    there.write_text("x", encoding="utf-8")
    assert subprocess.run(["sync", str(there)], env=machine.env(), timeout=5, check=False).returncode == 0
    missing = subprocess.run(["sync", "-f", str(machine.tmp / "fehlt.txt")], env=machine.env(), capture_output=True, text=True,
                             timeout=5, check=False)
    assert missing.returncode == 1
    assert "fehlt.txt" in missing.stderr


def _running(image: str = OLD, **extra) -> dict:
    return {"image": image, "running": True, **extra}


def _old_running() -> dict:
    """Ausgangslage: der bisherige Stand läuft mit dem Image hinter nodvard-deck:latest."""
    return {NEW_C: _running(OLD, volume=VOL)}


def _deployed(machine: Machine, new: str = NEW) -> None:
    machine.set(images={"nodvard-deck:latest": OLD, "nodvard-deck:pi-abc": new}, containers=_old_running())


# ---------------------------------------------------------------------------
# pi_switch.sh: switch
# ---------------------------------------------------------------------------
@needs_bash
def test_a_deploy_keeps_the_running_image_as_the_way_back(machine):
    _deployed(machine)
    result = machine.switch("switch", "nodvard-deck:pi-abc")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "VERIFY-OK" in result.stdout
    assert machine.images["nodvard-deck:previous"] == OLD
    assert machine.images["nodvard-deck:latest"] == NEW
    assert machine.containers == {NEW_C: {"image": NEW, "running": True, "volume": VOL}}
    calls = machine.calls
    assert not any(c.startswith(("rm", "rmi", "stop", "start")) for c in calls), "switch löscht und stoppt nichts"
    assert calls.index("tag nodvard-deck:latest nodvard-deck:previous") < calls.index(UP)
    # Keine Projekt-weiten Eingriffe, kein Compose ohne festes Projekt, nichts, was Daten berührt.
    assert not any("--remove-orphans" in c or " down" in c or c.startswith("volume") or " -v" in c for c in calls), calls
    assert all(c.startswith("compose -p deploy ") for c in machine.compose_calls())


OLD_ENV = (
    "LATTICE_DNS_1=192.0.2.10\n"
    "NODVARD_DECK_DNS_2=198.51.100.11\n"
    "LATTICE_DNS_2=192.0.2.11\n"
    "# LATTICE_DNS_1=192.0.2.99\n"
    "COMPOSE_PROFILES=\n"
)


@needs_bash
def test_a_deploy_renames_old_names_in_the_env_file_and_keeps_a_copy(machine):
    _deployed(machine)
    machine.env_file.write_text(OLD_ENV, encoding="utf-8")
    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_COMPOSE_NONEMPTY="NODVARD_DECK_DNS_2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.env_file.read_text(encoding="utf-8") == (
        "NODVARD_DECK_DNS_1=192.0.2.10\nNODVARD_DECK_DNS_2=198.51.100.11\n"
        "# LATTICE_DNS_1=192.0.2.99\nCOMPOSE_PROFILES=\n"
    )
    assert Path(f"{machine.env_file}.vor-umbenennung").read_text(encoding="utf-8") == OLD_ENV
    assert not list(machine.env_file.parent.glob(f"{machine.env_file.name}.neu.*"))
    assert "umbenannt" in result.stdout


@needs_bash
def test_an_env_file_with_new_names_only_stays_as_it_is(machine):
    _deployed(machine)
    machine.env_file.write_text("NODVARD_DECK_DNS_1=192.0.2.10\n", encoding="utf-8")
    result = machine.switch("switch", "nodvard-deck:pi-abc")
    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.env_file.read_text(encoding="utf-8") == "NODVARD_DECK_DNS_1=192.0.2.10\n"
    assert not Path(f"{machine.env_file}.vor-umbenennung").exists()


@needs_bash
@pytest.mark.parametrize(
    ("env", "tag"),
    [
        ({}, "nodvard-deck:pi-fehlt"),
        ({"STUB_DOCKER_DOWN": "1"}, "nodvard-deck:pi-abc"),
        ({"STUB_COMPOSE_CONFIG_FAIL": "1"}, "nodvard-deck:pi-abc"),
    ],
    ids=["image-fehlt", "docker-nicht-erreichbar", "compose-config-scheitert"],
)
def test_a_switch_that_stops_before_any_change_leaves_the_env_file_alone(machine, env, tag):
    _deployed(machine)
    machine.env_file.write_text(OLD_ENV, encoding="utf-8")
    result = machine.switch("switch", tag, **env)
    assert result.returncode == 3, result.stdout + result.stderr
    assert machine.env_file.read_text(encoding="utf-8") == OLD_ENV
    assert not Path(f"{machine.env_file}.vor-umbenennung").exists()


@needs_bash
def test_a_switch_checks_the_migrated_env_before_replacing_it(machine):
    _deployed(machine)
    machine.env_file.write_text(OLD_ENV, encoding="utf-8")
    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_MIGRATED_CONFIG_FAIL="1")
    assert result.returncode == 3, result.stdout + result.stderr
    assert machine.env_file.read_text(encoding="utf-8") == OLD_ENV
    assert list(machine.env_file.parent.glob(f"{machine.env_file.name}.*")) == []
    assert machine.images["nodvard-deck:latest"] == OLD
    assert any(call.startswith("compose -p deploy --env-file ") and call.endswith(" config -q") for call in machine.calls)
    assert not any(call.startswith("tag ") or call == UP for call in machine.calls)


@needs_bash
@pytest.mark.parametrize(
    ("before", "after", "nonempty"),
    [
        ("NODVARD_DECK_DNS_1=\nLATTICE_DNS_1=192.0.2.10\n", "NODVARD_DECK_DNS_1=192.0.2.10\n", ""),
        ('NODVARD_DECK_DNS_1=""\nLATTICE_DNS_1=192.0.2.10\n', "NODVARD_DECK_DNS_1=192.0.2.10\n", ""),
        ("LATTICE_DNS_1=192.0.2.10\r\nNODVARD_DECK_DNS_1= \r\n", "NODVARD_DECK_DNS_1=192.0.2.10\r\n", ""),
        (
            "LATTICE_DNS_1=192.0.2.10\nNODVARD_DECK_DNS_1=198.51.100.11\n",
            "NODVARD_DECK_DNS_1=198.51.100.11\n",
            "NODVARD_DECK_DNS_1",
        ),
    ],
    ids=["neuer-leer", "neuer-leer-in-anfuehrungszeichen", "neuer-leer-crlf", "neuer-mit-wert"],
)
def test_an_empty_new_name_gives_way_to_the_old_value(machine, before, after, nonempty):
    _deployed(machine)
    machine.env_file.write_bytes(before.encode())
    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_COMPOSE_NONEMPTY=nonempty)
    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.env_file.read_bytes() == after.encode()


@needs_bash
def test_a_deploy_keeps_the_env_file_mode(machine):
    _deployed(machine)
    machine.env_file.write_text(OLD_ENV, encoding="utf-8")
    machine.env_file.chmod(0o600)
    result = machine.switch("switch", "nodvard-deck:pi-abc")
    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.env_file.stat().st_mode & 0o777 == 0o600


@pytest.fixture
def dotenv_compose(machine, monkeypatch):
    docker = shutil.which("docker")
    if not docker or subprocess.run([docker, "compose", "version"], capture_output=True, timeout=10).returncode != 0:
        pytest.skip("docker compose fehlt")
    for key in tuple(os.environ):
        if key.startswith(("COMPOSE_", "NODVARD_DECK_", "LATTICE_")) or key == "TEST_DEPLOY_DNS_OVERRIDE":
            monkeypatch.delenv(key)
    shutil.copyfile(ROOT / "deploy" / "docker-compose.yml", machine.tmp / "compose.yml")
    machine.switch_script = machine.tmp / SWITCH.name
    machine.env_file = machine.tmp / ".env"
    shutil.copyfile(SWITCH, machine.switch_script)

    def resolved_service(**overrides):
        return _resolved_compose_services(machine, docker, **overrides)["nodvard-deck"]

    return docker, resolved_service


def _resolved_compose_services(machine, docker, **overrides):
    config = subprocess.run(
        [docker, "compose", "-p", "deploy", "config", "--format", "json"],
        cwd=machine.tmp, env={**os.environ, **overrides}, capture_output=True, text=True, timeout=60, check=False,
    )
    assert config.returncode == 0, config.stderr
    return json.loads(config.stdout)["services"]


def _resolved_dns(service):
    return [value for value in service.get("dns", []) if value]


@needs_bash
@pytest.mark.parametrize(
    ("before", "after", "dns"),
    [
        ("export LATTICE_DNS_1=192.0.2.10\n", "export NODVARD_DECK_DNS_1=192.0.2.10\n", "192.0.2.10"),
        ("  LATTICE_DNS_1 = 192.0.2.10\n", "  NODVARD_DECK_DNS_1 = 192.0.2.10\n", "192.0.2.10"),
        ("LATTICE_DNS_1: 192.0.2.10\n", "NODVARD_DECK_DNS_1: 192.0.2.10\n", "192.0.2.10"),
        (
            "export NODVARD_DECK_DNS_1 = 198.51.100.11\nLATTICE_DNS_1=192.0.2.10\n",
            "export NODVARD_DECK_DNS_1 = 198.51.100.11\n",
            "198.51.100.11",
        ),
        (
            'export LATTICE_DNS_1 = 192.0.2.10\n  NODVARD_DECK_DNS_1 = "" # leer\n',
            "export NODVARD_DECK_DNS_1 = 192.0.2.10\n",
            "192.0.2.10",
        ),
        (
            "export LATTICE_DNS_1=192.0.2.10\nNODVARD_DECK_DNS_1=${TEST_DEPLOY_DNS_OVERRIDE:-}\n",
            "NODVARD_DECK_DNS_1=${TEST_DEPLOY_DNS_OVERRIDE:-192.0.2.10}\n",
            "192.0.2.10",
        ),
        (
            "export LATTICE_DNS_1=192.0.2.10\nNODVARD_DECK_DNS_1=${TEST_DEPLOY_DNS_OVERRIDE:-198.51.100.11}\n",
            "NODVARD_DECK_DNS_1=${TEST_DEPLOY_DNS_OVERRIDE:-198.51.100.11}\n",
            "198.51.100.11",
        ),
        (
            "STACK_NOTE='Hinweis\n  LATTICE_DNS_1 = alter Resolver'\nNODVARD_DECK_DNS_1=198.51.100.11\n",
            "STACK_NOTE='Hinweis\n  LATTICE_DNS_1 = alter Resolver'\nNODVARD_DECK_DNS_1=198.51.100.11\n",
            "198.51.100.11",
        ),
        (
            "STACK_NOTE='Hinweis\n  NODVARD_DECK_DNS_1 = Beispiel'\nLATTICE_DNS_1=192.0.2.10\n",
            "STACK_NOTE='Hinweis\n  NODVARD_DECK_DNS_1 = Beispiel'\nNODVARD_DECK_DNS_1=192.0.2.10\n",
            "192.0.2.10",
        ),
    ],
    ids=[
        "export", "leerzeichen", "doppelpunkt", "neuer-mit-wert", "neuer-leer-mit-kommentar",
        "interpolation-leer", "interpolation-mit-wert", "mehrzeilig", "mehrzeilig-mit-umbenennung",
    ],
)
def test_a_deploy_keeps_dns_from_compose_dotenv_assignments(machine, dotenv_compose, before, after, dns):
    docker, resolved_service = dotenv_compose
    _deployed(machine)
    other_dns = "NODVARD_DECK_DNS_2=203.0.113.10\n"
    machine.env_file.write_bytes((before + other_dns).encode())
    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_REAL_COMPOSE=docker)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _resolved_dns(resolved_service()) == [dns, "203.0.113.10"]
    assert machine.env_file.read_bytes() == (after + other_dns).encode()
    backup = Path(f"{machine.env_file}.vor-umbenennung")
    if before != after:
        assert backup.read_bytes() == (before + other_dns).encode()
    else:
        assert not backup.exists()


@needs_bash
@pytest.mark.parametrize(
    ("original", "start_env", "dns"),
    [
        ("export LATTICE_DNS_1=192.0.2.10\nNODVARD_DECK_DNS_1=${LATTICE_DNS_1:-}\n", {}, "192.0.2.10"),
        (
            "LATTICE_DNS_1=192.0.2.10\n"
            "NODVARD_DECK_DNS_1=${TEST_DEPLOY_DNS_OVERRIDE:-}${TEST_DEPLOY_DNS_OVERRIDE:+.10}\n",
            {"TEST_DEPLOY_DNS_OVERRIDE": "198.51.100"},
            "198.51.100.10",
        ),
        (
            "LATTICE_RESOLVER=192.0.2.10\n"
            "NODVARD_DECK_DNS_1=${NODVARD_DECK_RESOLVER:-${LATTICE_RESOLVER:-}}\n"
            "NODVARD_DECK_RESOLVER=${TEST_DEPLOY_DNS_OVERRIDE:-}\n"
            "LATTICE_DNS_2=203.0.113.10\n",
            {"LATTICE_DNS_2": "203.0.113.20"},
            "192.0.2.10",
        ),
    ],
    ids=["gespeicherter-verweis", "zusammengesetzter-verweis-beim-start", "altname-nur-beim-start"],
)
def test_a_switch_refuses_a_migration_that_breaks_a_dns_reference(machine, dotenv_compose, original, start_env, dns):
    docker, resolved_service = dotenv_compose
    _deployed(machine)
    machine.env_file.write_text(original, encoding="utf-8")
    assert _resolved_dns(resolved_service(**start_env)) == [dns]

    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_REAL_COMPOSE=docker, **start_env)

    assert result.returncode == 3, result.stdout + result.stderr
    assert "DNS" in result.stderr
    assert machine.env_file.read_text(encoding="utf-8") == original
    assert not list(machine.env_file.parent.glob(f"{machine.env_file.name}.*"))
    assert not any(call.startswith("tag ") or call == UP for call in machine.calls)


@needs_bash
@pytest.mark.parametrize(
    ("original", "override"),
    [
        ("LATTICE_DNS_1=192.0.2.10\nNODVARD_DECK_DNS_1=\n", "NODVARD_DECK_DNS_1"),
        ("LATTICE_DNS_1=192.0.2.10\nNODVARD_DECK_DNS_1=${TEST_DEPLOY_DNS_OVERRIDE:-}\n", "TEST_DEPLOY_DNS_OVERRIDE"),
        (
            'export NODVARD_DECK_DNS_2 = "${TEST_DEPLOY_DNS_OVERRIDE:-}" # Resolver\n'
            'export LATTICE_DNS_2: "192.0.2.10" # Rückfall\n',
            "TEST_DEPLOY_DNS_OVERRIDE",
        ),
        ("LATTICE_DNS_2=192.0.2.10\nNODVARD_DECK_DNS_2=$TEST_DEPLOY_DNS_OVERRIDE\n", "TEST_DEPLOY_DNS_OVERRIDE"),
    ],
    ids=["direkt", "interpoliert", "interpoliert-export-dns2", "einfacher-verweis"],
)
def test_a_temporary_shell_value_keeps_the_dns_fallback_in_the_file(machine, dotenv_compose, original, override):
    docker, resolved_service = dotenv_compose
    _deployed(machine)
    machine.env_file.write_text(original, encoding="utf-8")
    start_env = {override: "198.51.100.10"}
    assert _resolved_dns(resolved_service(**start_env)) == ["198.51.100.10"]

    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_REAL_COMPOSE=docker, **start_env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert UP in machine.calls
    assert _resolved_dns(resolved_service(**start_env)) == ["198.51.100.10"]
    assert _resolved_dns(resolved_service()) == ["192.0.2.10"]
    if override == "TEST_DEPLOY_DNS_OVERRIDE":
        assert _resolved_dns(resolved_service(**{override: ""})) == ["192.0.2.10"]
    assert Path(f"{machine.env_file}.vor-umbenennung").read_text(encoding="utf-8") == original


@needs_bash
@pytest.mark.parametrize(
    ("assignment", "start_env", "stored_dns_2", "start_dns_2"),
    [
        ("${TEST_DEPLOY_DNS_OVERRIDE:-}", {}, "192.0.2.11", "192.0.2.11"),
        ("${TEST_DEPLOY_DNS_OVERRIDE:-}", {"TEST_DEPLOY_DNS_OVERRIDE": "198.51.100"}, "192.0.2.11", "198.51.100.11"),
        ("198.51.100", {}, "198.51.100.11", "198.51.100.11"),
    ],
    ids=["spaeterer-verweis-ohne-override", "spaeterer-verweis-mit-override", "spaeterer-fester-wert"],
)
def test_a_deploy_preserves_dns_references_between_resolver_assignments(
    machine, dotenv_compose, assignment, start_env, stored_dns_2, start_dns_2,
):
    docker, resolved_service = dotenv_compose
    _deployed(machine)
    original = (
        "LATTICE_RESOLVER=192.0.2\n"
        "NODVARD_DECK_DNS_1=${NODVARD_DECK_RESOLVER:-${LATTICE_RESOLVER:-}}.10\n"
        f"NODVARD_DECK_RESOLVER={assignment}\n"
        "NODVARD_DECK_DNS_2=${NODVARD_DECK_RESOLVER:-${LATTICE_RESOLVER:-}}.11\n"
    )
    machine.env_file.write_text(original, encoding="utf-8")
    assert _resolved_dns(resolved_service()) == ["192.0.2.10", stored_dns_2]
    assert _resolved_dns(resolved_service(**start_env)) == ["192.0.2.10", start_dns_2]

    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_REAL_COMPOSE=docker, **start_env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert UP in machine.calls
    assert _resolved_dns(resolved_service()) == ["192.0.2.10", stored_dns_2]
    assert _resolved_dns(resolved_service(**start_env)) == ["192.0.2.10", start_dns_2]
    migrated = machine.env_file.read_text(encoding="utf-8").splitlines()
    assert not any(line.startswith("LATTICE_RESOLVER=") for line in migrated)
    assert Path(f"{machine.env_file}.vor-umbenennung").read_text(encoding="utf-8") == original


@needs_bash
@pytest.mark.parametrize(
    ("selection", "start_env", "before_extra", "can_switch"),
    [
        ("COMPOSE_FILE=compose.yml${NODVARD_DECK_RESOLVER:+|local.yml}", {}, set(), False),
        ("COMPOSE_FILE=compose.yml${LATTICE_RESOLVER:+|local.yml}", {}, {"extra"}, False),
        ("COMPOSE_FILE=compose.yml${NODVARD_DECK_RESOLVER:+|tuning.yml}", {}, set(), False),
        ("COMPOSE_FILE=compose.yml-local.yml\nCOMPOSE_PATH_SEPARATOR=${NODVARD_DECK_RESOLVER:+-}", {}, set(), False),
        ("COMPOSE_FILE=compose.yml|profile.yml\nCOMPOSE_PROFILES=${NODVARD_DECK_RESOLVER:+extra}", {}, set(), False),
        (
            "COMPOSE_FILE=compose.yml${NODVARD_DECK_RESOLVER:+|local.yml}",
            {"COMPOSE_FILE": "compose.yml"}, set(), False,
        ),
        (
            "COMPOSE_FILE=compose.yml${TEST_DEPLOY_DNS_OVERRIDE:+${NODVARD_DECK_RESOLVER:+|local.yml}}",
            {"TEST_DEPLOY_DNS_OVERRIDE": "1"}, set(), False,
        ),
        ("COMPOSE_FILE=compose.yml|profile.yml\nCOMPOSE_PROFILES=extra", {}, {"extra"}, True),
    ],
    ids=[
        "datei-hinzu", "datei-entfernt", "gleiche-dienste", "trenner", "profil",
        "nur-gespeichert", "nur-beim-start", "unveraendert",
    ],
)
def test_a_deploy_preserves_compose_selection(machine, dotenv_compose, selection, start_env, before_extra, can_switch):
    docker, _ = dotenv_compose
    _deployed(machine)
    shutil.copyfile(machine.tmp / "compose.yml", machine.tmp / "compose.yml-local.yml")
    (machine.tmp / "local.yml").write_text("services:\n  extra:\n    image: scratch\n", encoding="utf-8")
    (machine.tmp / "tuning.yml").write_text("services:\n  nodvard-deck:\n    init: true\n", encoding="utf-8")
    (machine.tmp / "profile.yml").write_text(
        "services:\n  extra:\n    image: scratch\n    profiles: [extra]\n", encoding="utf-8",
    )
    original = (
        "LATTICE_RESOLVER=192.0.2\n"
        "NODVARD_DECK_DNS_1=${NODVARD_DECK_RESOLVER:-${LATTICE_RESOLVER:-}}.10\n"
        "COMPOSE_PATH_SEPARATOR=|\n"
        f"{selection}\n"
        "NODVARD_DECK_RESOLVER=198.51.100\n"
    )
    machine.env_file.write_text(original, encoding="utf-8")
    services = _resolved_compose_services(machine, docker, **start_env)
    assert services.keys() == {"nodvard-deck", *before_extra}
    assert _resolved_dns(services["nodvard-deck"]) == ["192.0.2.10"]

    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_REAL_COMPOSE=docker, **start_env)

    if can_switch:
        assert result.returncode == 0, result.stdout + result.stderr
        assert UP in machine.calls
        assert _resolved_compose_services(machine, docker, **start_env) == services
        assert Path(f"{machine.env_file}.vor-umbenennung").read_text(encoding="utf-8") == original
    else:
        assert result.returncode == 3, result.stdout + result.stderr
        assert "Compose-Auswahl" in result.stderr, result.stdout + result.stderr
        assert machine.env_file.read_text(encoding="utf-8") == original
        assert not list(machine.env_file.parent.glob(f"{machine.env_file.name}.*"))
        assert not any(call.startswith("tag ") or call == UP for call in machine.calls)


@needs_bash
@pytest.mark.parametrize(
    ("legacy_key", "start_env"),
    [
        ("LATTICE_SETUP_CODE", {}),
        ("LATTICE_SETUP_SOURCE", {}),
        ("LATTICE_SETUP_SOURCE", {"NODVARD_DECK_SETUP_CODE": "ExampleStartCode"}),
    ],
    ids=["eigener-altname", "anderer-altname", "durch-startumgebung-verdeckt"],
)
def test_a_switch_refuses_a_migration_that_breaks_a_setup_code_reference(machine, dotenv_compose, legacy_key, start_env):
    docker, resolved_service = dotenv_compose
    _deployed(machine)
    original = f"export {legacy_key}=ExampleSavedCode\nNODVARD_DECK_SETUP_CODE=${{{legacy_key}:-}}\n"
    machine.env_file.write_text(original, encoding="utf-8")
    assert resolved_service()["environment"]["NODVARD_DECK_SETUP_CODE"] == "ExampleSavedCode"

    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_REAL_COMPOSE=docker, **start_env)

    assert result.returncode == 3, result.stdout + result.stderr
    assert "Einrichtungscode" in result.stderr
    assert "ExampleSavedCode" not in result.stdout + result.stderr
    assert machine.env_file.read_text(encoding="utf-8") == original
    assert not list(machine.env_file.parent.glob(f"{machine.env_file.name}.*"))
    assert not any(call.startswith("tag ") or call == UP for call in machine.calls)


@needs_bash
def test_a_cleanup_removes_unused_pi_tags_and_keeps_latest_and_previous(machine):
    machine.set(
        images={
            "nodvard-deck:latest": MID, "nodvard-deck:previous": OLDER, "nodvard-deck:pi-old": "sha256:weg",
            "nodvard-deck:pi-mid": MID, "nodvard-deck:pi-older": OLDER,
        },
        containers={NEW_C: _running(MID, volume=VOL)},
    )
    result = machine.switch("cleanup")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CLEANUP-OK" in result.stdout
    assert machine.images == {
        "nodvard-deck:latest": MID, "nodvard-deck:previous": OLDER, "nodvard-deck:pi-mid": MID, "nodvard-deck:pi-older": OLDER,
    }
    assert NEW_C in machine.containers


@needs_bash
def test_a_cleanup_leaves_images_of_other_names_alone(machine):
    machine.set(
        images={"nodvard-deck:latest": MID, "nodvard-deck:previous": OLDER, "lattice:latest": OLD, "anderes:pi-x": OLD},
        containers={NEW_C: _running(MID, volume=VOL)},
    )
    assert machine.switch("cleanup").returncode == 0
    assert machine.images["lattice:latest"] == OLD and machine.images["anderes:pi-x"] == OLD
    assert not any(c.startswith("rmi") for c in machine.calls)


@needs_bash
def test_cleanup_refuses_while_the_new_container_is_not_fine(machine):
    machine.set(
        images={"nodvard-deck:latest": NEW, "nodvard-deck:previous": OLD, "nodvard-deck:pi-old": OLDER},
        containers={NEW_C: {"image": NEW, "running": False, "status": "exited", "volume": VOL}},
    )
    result = machine.switch("cleanup")
    assert result.returncode != 0 and "FAIL" in result.stderr
    assert not any(c.startswith(("rm", "rmi")) for c in machine.calls)


@needs_bash
def test_b_follow_up_deploy(machine):
    machine.set(
        images={"nodvard-deck:latest": MID, "nodvard-deck:previous": OLDER, "nodvard-deck:pi-def": NEW},
        containers={NEW_C: _running(MID, volume=VOL)},
    )
    result = machine.switch("switch", "nodvard-deck:pi-def")
    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.images["nodvard-deck:previous"] == MID
    assert machine.images["nodvard-deck:latest"] == NEW
    assert machine.containers[NEW_C] == {"image": NEW, "running": True, "volume": VOL}
    assert not any(c.startswith(("stop", "rm")) for c in machine.calls)


@needs_bash
def test_b_same_image_again_keeps_the_way_back(machine):
    # Nach einem Abbruch wird derselbe Stand erneut ausgeliefert: die Sicherung darf nicht
    # mit dem fraglichen neuen Stand ueberschrieben werden.
    machine.set(
        images={"nodvard-deck:latest": NEW, "nodvard-deck:previous": MID, "nodvard-deck:pi-def": NEW},
        containers={NEW_C: _running(NEW, volume=VOL)},
    )
    result = machine.switch("switch", "nodvard-deck:pi-def")
    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.images["nodvard-deck:previous"] == MID


# ---------------------------------------------------------------------------
# Nichts veraendern, wenn die Voraussetzungen fehlen (Exit 3)
# ---------------------------------------------------------------------------
def _nothing_changed(machine: Machine, before: dict) -> None:
    assert machine.images == before["images"] and machine.containers == before["containers"]
    assert not any(c.startswith(("tag", "stop", "start", "rm", "rmi", "compose -p deploy up")) for c in machine.calls), machine.calls


@needs_bash
@pytest.mark.parametrize(
    ("env", "tag", "message"),
    [
        ({}, "nodvard-deck:pi-fehlt", "nicht vorhanden"),
        ({"STUB_DOCKER_DOWN": "1"}, "nodvard-deck:pi-abc", "Docker ist nicht erreichbar"),
        ({"STUB_COMPOSE_CONFIG_FAIL": "1"}, "nodvard-deck:pi-abc", "Compose-Datei"),
    ],
    ids=["image-fehlt", "docker-nicht-erreichbar", "compose-config-scheitert"],
)
def test_c_switch_changes_nothing_and_exits_3_when_a_precondition_fails(machine, env, tag, message):
    _deployed(machine)
    before = {"images": machine.images, "containers": machine.containers}
    result = machine.switch("switch", tag, **env)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "FAIL" in result.stderr and message in result.stderr
    _nothing_changed(machine, before)
    assert machine.containers[NEW_C]["running"] is True, "der bisherige Stand läuft unbeeinflusst weiter"


@needs_bash
@pytest.mark.parametrize(
    ("images", "old_container", "message"),
    [
        ({"lattice:latest": OLD}, _running(OLD, volume=VOL), "vor Version 0.6"),
        ({"lattice:latest": OLD}, {"image": OLD, "running": False, "volume": VOL}, "vor Version 0.6"),
        ({"nodvard-deck:latest": OLD}, _running(OLD, volume=VOL), "vor Version 0.6"),
        ({"nodvard-deck:latest": OLD}, {"image": OLDER, "running": False}, "docker rm deploy-lattice-1"),
    ],
    ids=["laeuft-noch", "gestoppt-ohne-neuen-stand", "laeuft-neben-neuem-image", "gestoppter-rest"],
)
@pytest.mark.parametrize(
    "command", [("switch", "nodvard-deck:pi-abc"), ("precheck",), ("oldname",)], ids=["switch", "precheck", "oldname"]
)
def test_c_a_state_from_before_0_6_is_refused_before_anything_changes(machine, images, old_container, message, command):
    containers = {PRE_RENAME_C: old_container}
    if "nodvard-deck:latest" in images and not old_container["running"]:
        containers[NEW_C] = _running(OLD, volume=VOL)
    machine.set(images={**images, "nodvard-deck:pi-abc": NEW}, containers=containers)
    before = {"images": machine.images, "containers": machine.containers}
    result = machine.switch(*command)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "FAIL" in result.stderr and message in result.stderr and "Nichts veraendert" in result.stderr
    _nothing_changed(machine, before)


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------
@needs_bash
def test_c_failed_deploy_rolls_back_to_the_previous_image(machine):
    _deployed(machine, BAD)
    failed = machine.switch("switch", "nodvard-deck:pi-abc")
    assert failed.returncode != 0
    assert "FAIL" in failed.stderr and "laeuft nicht" in failed.stderr
    assert machine.containers[NEW_C]["running"] is False

    back = machine.switch("rollback")
    assert back.returncode == 0, back.stdout + back.stderr
    assert "VERIFY-OK" in back.stdout
    assert machine.containers == {NEW_C: {"image": OLD, "running": True, "volume": VOL}}
    assert machine.images["nodvard-deck:latest"] == OLD, "auch das Tag zeigt wieder auf den alten Stand"


@needs_bash
def test_c_rollback_after_a_follow_up_deploy_returns_to_the_last_good_image_via_compose(machine):
    machine.set(
        images={"nodvard-deck:latest": MID, "nodvard-deck:pi-bad": BAD},
        containers={NEW_C: _running(MID, volume=VOL)},
    )
    assert machine.switch("switch", "nodvard-deck:pi-bad").returncode != 0
    back = machine.switch("rollback")
    assert back.returncode == 0, back.stdout + back.stderr
    assert machine.containers[NEW_C] == {"image": MID, "running": True, "volume": VOL}


@needs_bash
def test_c_a_rollback_that_compose_cannot_start_fails(machine):
    _deployed(machine, BAD)
    assert machine.switch("switch", "nodvard-deck:pi-abc").returncode != 0
    back = machine.switch("rollback", STUB_UP_FAILS=OLD)
    assert back.returncode != 0
    assert "VERIFY-OK" not in back.stdout


@needs_bash
def test_d_fresh_machine_without_any_image(machine):
    machine.set(images={"nodvard-deck:pi-abc": NEW}, containers={})
    result = machine.switch("switch", "nodvard-deck:pi-abc")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Frische Maschine" in result.stdout
    assert "nodvard-deck:previous" not in machine.images
    assert machine.containers == {NEW_C: {"image": NEW, "running": True, "volume": VOL}}
    assert not any(c.startswith("stop") for c in machine.calls)

    # Ohne Sicherung gibt es auch keinen Rueckweg -- das sagt das Skript ehrlich.
    nothing = machine.switch("rollback")
    assert nothing.returncode != 0 and "FAIL" in nothing.stderr
    assert machine.containers[NEW_C]["image"] == NEW, "der Rollback ohne Sicherung laesst alles, wie es ist"


# ---------------------------------------------------------------------------
# Was "laeuft" wirklich heisst
# ---------------------------------------------------------------------------
@needs_bash
def test_f_running_with_the_wrong_volume_is_a_fail(machine):
    # Leeres Volume (z. B. anderer Projektname): Container läuft, Health wäre ok, aber die Daten fehlen.
    _deployed(machine)
    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_COMPOSE_VOLUME="foo_lattice_data")
    assert result.returncode == 1
    assert "foo_lattice_data" in result.stderr and "deploy_lattice_data" in result.stderr and "leeres Volume" in result.stderr
    assert "VERIFY-OK" not in result.stdout
    back = machine.switch("rollback")
    assert back.returncode == 0, back.stdout + back.stderr
    assert machine.containers == {NEW_C: {"image": OLD, "running": True, "volume": VOL}}


@needs_bash
def test_g_verify_needs_status_running_and_no_restart_loop(machine):
    machine.set(images={"nodvard-deck:latest": LOOP}, containers={NEW_C: _running(LOOP, volume=VOL, restarting=True)})
    looping = machine.switch("verify")
    # Exit 4 = richtiges Volume, laeuft aber nicht (deploy_pi.sh trennt das vom falschen Volume).
    assert looping.returncode == 4 and "laeuft nicht" in looping.stderr and "restarting" in looping.stderr
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: {"image": NEW, "running": True, "status": "paused", "volume": VOL}})
    assert "paused" in machine.switch("verify").stderr
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: {"image": NEW, "running": False, "status": "exited", "volume": VOL}})
    assert machine.switch("verify").returncode == 4
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: {"image": NEW, "running": False, "status": "exited", "volume": "foo_lattice_data"}})
    wrong_volume = machine.switch("verify")
    assert wrong_volume.returncode == 1 and "foo_lattice_data" in wrong_volume.stderr
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(OLD, volume=VOL)})
    assert "anderen Image" in machine.switch("verify").stderr
    machine.set(images={"nodvard-deck:latest": NEW}, containers={})
    assert "existiert nicht" in machine.switch("verify").stderr
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, volume=VOL)})
    assert machine.switch("verify").returncode == 0


@needs_bash
def test_g_a_restart_loop_after_switch_fails_it(machine):
    _deployed(machine, LOOP)
    result = machine.switch("switch", "nodvard-deck:pi-abc")
    assert result.returncode != 0 and "restarting" in result.stderr


@needs_bash
def test_h_a_hangup_in_the_middle_does_not_kill_the_switch(machine):
    # ssh bricht ab -> SIGHUP an die Shell, während sie mitten im Umschalten ist.
    _deployed(machine)
    result = machine.switch("switch", "nodvard-deck:pi-abc", STUB_HUP_PARENT="1")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert "VERIFY-OK" in result.stdout


@needs_bash
def test_unknown_subcommand_is_refused(machine):
    assert machine.switch("unsinn").returncode == 2


@needs_bash
def test_compose_project_name_from_the_environment_cannot_override_the_project(machine):
    _deployed(machine)
    env = machine.env(COMPOSE_PROJECT_NAME="foo")
    result = subprocess.run(["bash", str(SWITCH), "switch", "nodvard-deck:pi-abc"], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert all(c.startswith("compose -p deploy ") for c in machine.compose_calls())


# ---------------------------------------------------------------------------
# Aufräumen, Vorabprüfung, abgekoppelter Aufruf
# ---------------------------------------------------------------------------
@needs_bash
def test_cleanup_only_reports_removed_images_that_were_really_removed(machine):
    machine.set(
        images={"nodvard-deck:latest": MID, "nodvard-deck:previous": OLDER, "nodvard-deck:pi-old": "sha256:weg"},
        containers={NEW_C: _running(MID, volume=VOL)},
    )
    result = machine.switch("cleanup", STUB_RMI_FAILS="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "entfernt." not in result.stdout
    assert "Hinweis: nodvard-deck:pi-old liess sich nicht entfernen" in result.stdout


@needs_bash
@pytest.mark.parametrize(
    ("state", "env", "expected"),
    [
        ("none", {}, "none"),
        ("old", {}, "needed=false"),
        ("new-empty", {"STUB_EMPTY_DATA": "1"}, "needed=true"),
        ("old", {"STUB_BOOTSTRAP_404": OLD}, "http=404"),
        ("old", {"STUB_UNHEALTHY": OLD}, "noanswer"),
        ("old-wrong-volume", {"STUB_BOOTSTRAP_404": OLD}, "noanswer"),
    ],
    ids=["kein-container", "eingerichtet", "nicht-eingerichtet", "404-altes-image", "keine-antwort", "404-fremdes-volume"],
)
def test_precheck_tells_what_the_running_dashboard_says(machine, state, env, expected):
    containers = {
        "none": {},
        "old": _old_running(),
        "new-empty": {NEW_C: _running(NEW, volume=VOL)},
        "old-wrong-volume": {NEW_C: _running(OLD, volume="foo_lattice_data")},
    }[state]
    machine.set(images={}, containers=containers)
    result = machine.switch("precheck", BOOTSTRAP_RETRY_SLEEP_S="0", **env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == expected


@needs_bash
def test_precheck_retries_before_giving_up(machine):
    machine.set(images={}, containers=_old_running())
    result = machine.switch("precheck", BOOTSTRAP_RETRY_SLEEP_S="0", STUB_UNHEALTHY=OLD)
    assert result.stdout.strip() == "noanswer"
    assert Path(str(machine.state_file) + ".curl").read_text(encoding="utf-8").count("bootstrap") == 5


@needs_bash
def test_detached_runs_like_the_plain_command_and_returns_its_output_and_exit_code(machine):
    _deployed(machine)
    ok = machine.switch("detached", "switch", "nodvard-deck:pi-abc")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "VERIFY-OK" in ok.stdout
    machine.set(images={"nodvard-deck:latest": MID}, containers={})
    failed = machine.switch("detached", "switch", "nodvard-deck:pi-fehlt")
    assert failed.returncode == 3 and "nicht vorhanden" in failed.stderr


@needs_bash
def test_h_a_dropped_connection_does_not_stop_a_detached_switch(machine, tmp_path):
    # Die äußere Shell (die ssh-Sitzung) bekommt mitten im Umschalten SIGHUP und stirbt;
    # der abgekoppelte Schritt muss trotzdem zu Ende laufen (Ergebnis in pi_switch.out).
    _deployed(machine)
    pid_file = tmp_path / "outer.pid"
    # Wurde pytest mit ignoriertem SIGHUP gestartet (nohup, manche Hintergrund-/CI-Starter), erbt die
    # aeussere Shell das: eine beim Start ignorierte Abmeldung laesst sich in einer Shell nicht mehr
    # zuruecksetzen, sie wuerde das SIGHUP einfach wegstecken (rc=0). Darum hier erst auf Standard stellen.
    proc = subprocess.Popen(
        ["bash", "-c", f'echo $$ > "{pid_file}"; bash "{SWITCH}" detached switch nodvard-deck:pi-abc; echo rc=$?'],
        env=machine.env(STUB_HUP_PID_FILE=str(pid_file)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
    )
    stdout, stderr = proc.communicate(timeout=60)

    def log(name: str) -> str:
        path = machine.tmp / "logs" / name
        return path.read_text(encoding="utf-8") if path.exists() else "<fehlt>"

    assert proc.returncode == -signal.SIGHUP, (
        f"die aeussere Shell ist nicht an SIGHUP gestorben\nrc={proc.returncode}\nstdout={stdout!r}\nstderr={stderr!r}\n"
        f"pi_switch.out={log('pi_switch.out')!r}\npi_switch.err={log('pi_switch.err')!r}\ncalls={machine.calls}"
    )
    out = machine.tmp / "logs" / "pi_switch.out"
    # Der abgekoppelte Schritt laeuft nach dem Tod der aeusseren Shell weiter; grosszuegig warten, damit
    # auch eine ueberlastete Maschine (oder ein langsamer Pi) nicht zur Zeitgrenze wird.
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and not (out.exists() and "VERIFY-OK" in out.read_text(encoding="utf-8")):
        time.sleep(0.2)
    assert out.exists() and "VERIFY-OK" in out.read_text(encoding="utf-8"), f"kein VERIFY-OK: calls={machine.calls}"
    assert machine.containers[NEW_C] == {"image": NEW, "running": True, "volume": VOL}


# ---------------------------------------------------------------------------
# scripts/deploy_pi.sh zusammen mit pi_switch.sh (ssh-Attrappe fuehrt lokal aus)
# ---------------------------------------------------------------------------
@pytest.fixture
def deploy_run(tmp_path: Path, machine: Machine):
    """Temp-Repository mit deploy_pi.sh und dem echten deploy/-Ordner; liefert `run()`."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copytree(ROOT / "deploy", repo / "deploy", ignore=shutil.ignore_patterns(".env*"))
    shutil.copy(DEPLOY, repo / "scripts" / "deploy_pi.sh")
    git_env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.org",
    }
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x"]):
        assert subprocess.run(cmd, cwd=repo, env=git_env, capture_output=True, check=False).returncode == 0
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=repo, env=git_env, capture_output=True, text=True, check=True).stdout.strip()
    _executable(machine.bin / "ssh", SSH_STUB)
    home = tmp_path / "pi-home"
    home.mkdir()

    def run(**extra: str) -> subprocess.CompletedProcess:
        settings = {"HEALTH_TIMEOUT_S": "10", "ROLLBACK_HEALTH_TIMEOUT_S": "5", **extra}
        env = machine.env(PI_HOST="admin@192.0.2.1", STUB_HOME=str(home), **settings)
        env.pop("DEPLOY_ROOT", None)
        return subprocess.run(["bash", str(repo / "scripts" / "deploy_pi.sh"), "--no-build"], cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, check=False)

    run.local_tag = f"nodvard-deck:pi-{sha}"
    run.home = home
    return run


def _deploy_state(machine: Machine, deploy_run, *, new: str = NEW, old: bool = True) -> None:
    images = {"nodvard-deck:latest": OLD, deploy_run.local_tag: new} if old else {deploy_run.local_tag: new}
    machine.set(images=images, containers=_old_running() if old else {})


def _rolled_back(machine: Machine) -> bool:
    """Der zweite `compose up` ist der Rollback (der erste schaltet um)."""
    return machine.calls.count("compose -p deploy up -d --no-build") >= 2


@needs_bash
def test_deploy_pi_end_to_end(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEPLOY-OK" in result.stdout and "Datencheck ok" in result.stdout and "CLEANUP-OK" in result.stdout
    assert machine.images["nodvard-deck:previous"] == OLD and machine.images["nodvard-deck:latest"] == NEW
    assert machine.containers == {NEW_C: {"image": NEW, "running": True, "volume": VOL}}
    calls = machine.calls
    assert calls.index("tag nodvard-deck:latest nodvard-deck:previous") < calls.index(UP)
    assert not any("--remove-orphans" in c for c in calls)
    # deploy/ kam mit, und die Schaltdatei liegt im bisherigen Zielordner (DEPLOY_ROOT bleibt).
    assert (deploy_run.home / "lattice-deploy-test" / "deploy" / "pi_switch.sh").exists()


@needs_bash
def test_deploy_pi_failing_new_image_rolls_back_to_the_previous_image(machine, deploy_run):
    _deploy_state(machine, deploy_run, new=BAD)
    result = deploy_run()
    assert result.returncode != 0
    assert "DEPLOY-FAIL" in result.stderr and "Rollback ausgefuehrt" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "ROLLBACK-FAIL" not in result.stderr
    assert _rolled_back(machine) and machine.containers == _old_running()


@needs_bash
def test_deploy_pi_refuses_a_state_from_before_0_6_before_sending_anything(machine, deploy_run):
    machine.set(
        images={"lattice:latest": OLD, deploy_run.local_tag: NEW}, containers={PRE_RENAME_C: _running(OLD, volume=VOL)}
    )
    before = {"images": machine.images, "containers": machine.containers}
    result = deploy_run()
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "vor Version 0.6" in result.stderr and "v0.11.1" in result.stderr and "ROLLBACK" not in result.stderr
    assert machine.containers == before["containers"] and machine.images == before["images"]
    assert not any(c.startswith(("tag", "stop", "start", "rm", "load", "compose")) for c in machine.calls), machine.calls
    assert not (deploy_run.home / "lattice-deploy-test").exists(), "deploy/ ging nicht auf den Pi"


@needs_bash
def test_deploy_pi_wrong_volume_is_never_ok_and_the_way_back_says_so(machine, deploy_run):
    # Eine Compose-Datei mit falschem Volume gilt auch für den Rollback: der meldet dann ehrlich ROLLBACK-FAIL.
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_COMPOSE_VOLUME="foo_lattice_data")
    assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout
    assert "foo_lattice_data" in result.stderr
    assert _rolled_back(machine) and "ROLLBACK-FAIL" in result.stderr


@needs_bash
def test_deploy_pi_empty_data_is_rolled_back_even_if_container_and_volume_look_right(machine, deploy_run):
    # Volume-Name stimmt, aber der Dienst meldet "Einrichtung noetig", obwohl er es vorher nicht tat.
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_EMPTY_DATA="1")
    assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout
    assert "Datencheck" in result.stderr and "needed=true" in result.stderr
    assert machine.containers == _old_running()


@needs_bash
def test_deploy_pi_fresh_machine_may_need_setup(machine, deploy_run):
    # Frische Maschine: "Einrichtung noetig" ist richtig und kein Grund fuer einen Rollback.
    _deploy_state(machine, deploy_run, old=False)
    result = deploy_run(STUB_EMPTY_DATA="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEPLOY-OK" in result.stdout and "Datencheck" not in result.stdout
    assert machine.containers == {NEW_C: {"image": NEW, "running": True, "volume": VOL}}


@needs_bash
def test_deploy_pi_reports_rollback_fail_when_the_old_state_does_not_answer(machine, deploy_run):
    _deploy_state(machine, deploy_run, new=BAD)
    # Vorher antwortet der alte Stand, nach dem Rollback nicht mehr.
    result = deploy_run(STUB_NO_HEALTH_AFTER_ROLLBACK="1")
    assert result.returncode != 0
    assert "ROLLBACK-FAIL" in result.stderr and "Rollback ausgefuehrt" not in result.stderr


@needs_bash
def test_deploy_pi_reports_rollback_fail_when_the_rollback_itself_fails(machine, deploy_run):
    _deploy_state(machine, deploy_run, new=BAD)
    result = deploy_run(STUB_UP_FAILS=OLD)
    assert result.returncode != 0 and "ROLLBACK-FAIL" in result.stderr


@needs_bash
def test_deploy_pi_changes_nothing_and_does_not_roll_back_when_docker_is_not_reachable(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_DOCKER_DOWN="1")
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr
    assert "Docker ist nicht erreichbar" in result.stderr and "ROLLBACK" not in result.stderr
    assert machine.containers == _old_running()
    assert not any(c.startswith(("tag", "stop", "start", "rm")) for c in machine.calls)


@needs_bash
def test_deploy_pi_aborts_before_changing_anything_when_compose_config_fails(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_COMPOSE_CONFIG_FAIL="1")
    assert result.returncode != 0 and "Compose-Datei" in result.stderr
    assert machine.containers == _old_running()
    assert not any(c.startswith(("tag", "stop", "start", "rm")) for c in machine.calls)


@needs_bash
def test_deploy_pi_aborts_before_switching_when_the_running_dashboard_does_not_answer(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_UNHEALTHY=OLD, BOOTSTRAP_RETRY_SLEEP_S="0")
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "antwortet aber nicht" in result.stderr and "Nichts veraendert" in result.stderr
    assert machine.containers == _old_running()
    assert not any(c.startswith(("tag", "stop", "start", "rm", "compose -p deploy up")) for c in machine.calls)


@needs_bash
def test_deploy_pi_old_image_without_the_bootstrap_endpoint_counts_as_set_up(machine, deploy_run):
    # 404 vom alten Image, weil es den Endpunkt nicht kennt: der Dienst laeuft mit dem Volume, die Daten
    # gelten als vorhanden. Der neue Dienst antwortet normal (needed=false) -> Deploy ok.
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_BOOTSTRAP_404=OLD)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "kennt /auth/bootstrap nicht" in result.stdout and "Datencheck ok" in result.stdout


@needs_bash
def test_deploy_pi_old_image_without_the_endpoint_still_gets_the_data_check_afterwards(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_BOOTSTRAP_404=OLD, STUB_EMPTY_DATA="1")
    assert result.returncode != 0 and "Datencheck" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert machine.containers == _old_running()


@needs_bash
def test_deploy_pi_unclear_log_check_fails_without_an_automatic_rollback(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_SSH_FAIL="grep -c Traceback")
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "KEIN automatischer Rollback" in result.stderr and "auf dem Pi pruefen" in result.stderr
    assert not _rolled_back(machine), "kein Rollback bei unklarem Zustand"
    assert machine.containers[NEW_C] == _running(NEW, volume=VOL), "nicht zurückgeschaltet"


def _bootstate(at: str, *, started_ok: bool = True, **extra: object) -> str:
    # Container erstellt um 2026-10-02T03:00:00 (STUB_CREATED-Vorgabe); eine Migration danach stammt von ihm.
    state = {"last_migration": {"at": at, "state": "ok", "from_heads": ["a1"], "to_heads": ["b2"]}, "started_ok": started_ok, "started_at": "2026-10-02T03:00:05Z"}
    return json.dumps({**state, **extra})


MIGRATED_NOW = {"STUB_BOOTSTATE": _bootstate("2026-10-02T03:00:02Z")}


@needs_bash
def test_deploy_pi_does_not_roll_back_once_the_new_version_has_migrated_and_started(machine, deploy_run):
    # Das alte Image wuerde die umgebauten Daten ablehnen: ein Rollback endete nur auf der Notseite.
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_EMPTY_DATA="1", **MIGRATED_NOW)
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "KEIN automatischer Rollback" in result.stderr and "2026-10-02T03:00:02Z" in result.stderr
    assert "Datencheck" in result.stderr
    assert not _rolled_back(machine) and "Rollback ausgefuehrt" not in result.stderr
    assert machine.containers[NEW_C] == _running(NEW, volume=VOL), "nicht zurückgeschaltet"


@needs_bash
@pytest.mark.parametrize(
    ("label", "extra"),
    [
        ("no-migration", {}),
        ("migration-older-than-the-container", {"STUB_BOOTSTATE": _bootstate("2026-09-01T10:00:00Z")}),
        ("never-started", {"STUB_BOOTSTATE": _bootstate("2026-10-02T03:00:02Z", started_ok=False)}),
        # Nur das oberste started_ok zaehlt, nicht das in pre_restore.
        ("only-nested-started-ok", {"STUB_BOOTSTATE": _bootstate("2026-10-02T03:00:02Z", started_ok=False, pre_restore={"id": "x", "started_ok": True})}),
    ],
)
def test_deploy_pi_still_rolls_back_when_the_old_version_can_take_the_data(machine, deploy_run, label, extra):
    # Keine Migration durch den neuen Container, oder er ist nie gestartet (dann setzt das alte Image die Kopie selbst zurueck).
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_EMPTY_DATA="1", **extra)
    assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout, label
    assert "Rollback ausgefuehrt" in result.stderr and "KEIN automatischer Rollback" not in result.stderr, label
    assert machine.containers == _old_running(), label


@needs_bash
@pytest.mark.parametrize(
    ("label", "extra"),
    [
        ("state-unreadable", {"STUB_BOOTSTATE": ""}),
        ("connection-dropped", {"STUB_SSH_FAIL": "/app/data/.boot/state.json -"}),
    ],
)
def test_deploy_pi_unknown_migration_state_fails_without_an_automatic_rollback(machine, deploy_run, label, extra):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_EMPTY_DATA="1", **extra)
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout, label
    assert "Zustand unklar" in result.stderr and "KEIN automatischer Rollback" in result.stderr, label
    assert not _rolled_back(machine) and "Rollback ausgefuehrt" not in result.stderr, label
    assert machine.containers[NEW_C] == _running(NEW, volume=VOL), label


@needs_bash
def test_deploy_pi_unknown_migration_state_does_not_block_a_good_deploy(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_BOOTSTATE="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEPLOY-OK" in result.stdout


@needs_bash
def test_deploy_pi_crash_after_a_migration_is_not_rolled_back(machine, deploy_run):
    # Gesund, Migration durch, dann abgestuerzt: der Rollback braechte nur die Notseite des alten Images.
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_CRASH_AFTER_HEALTH="1", **MIGRATED_NOW)
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "nicht mehr" in result.stderr and "KEIN automatischer Rollback" in result.stderr and "2026-10-02T03:00:02Z" in result.stderr
    assert not _rolled_back(machine) and "Rollback ausgefuehrt" not in result.stderr
    assert machine.containers[NEW_C]["image"] == NEW and machine.containers[NEW_C]["running"] is False


@needs_bash
def test_deploy_pi_crash_without_a_migration_is_rolled_back(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_CRASH_AFTER_HEALTH="1")
    assert result.returncode != 0 and "Rollback ausgefuehrt" in result.stderr
    assert machine.containers == _old_running()


@needs_bash
def test_deploy_pi_wrong_volume_tries_the_way_back_even_after_a_migration(machine, deploy_run):
    # Falsches Volume: die alten Daten sind unberührt, das alte Image kann sie weiter lesen.
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_COMPOSE_VOLUME="foo_lattice_data", **MIGRATED_NOW)
    assert result.returncode != 0 and "KEIN automatischer Rollback" not in result.stderr
    assert _rolled_back(machine)


@needs_bash
@pytest.mark.parametrize("step", ["pi_switch.sh verify", "pi_switch.sh bootstrap"])
def test_deploy_pi_dropped_connection_while_checking_does_not_roll_back(machine, deploy_run, step):
    # ssh 255 heisst "Zustand unbekannt", nicht "neuer Stand kaputt".
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_SSH_FAIL=step)
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "abgerissen" in result.stderr and "KEIN automatischer Rollback" in result.stderr
    assert not _rolled_back(machine) and "ROLLBACK" not in result.stderr
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize("step", ["detached switch", "detached rollback"])
def test_deploy_pi_dropped_connection_while_switching_does_not_trigger_a_second_action(machine, deploy_run, step):
    _deploy_state(machine, deploy_run, new=BAD if step.endswith("rollback") else NEW)
    result = deploy_run(STUB_SSH_FAIL=step)
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "abgerissen" in result.stderr
    if step.endswith("switch"):
        assert not any(c.startswith(("tag", "stop", "start", "rm")) for c in machine.calls), "auf dem Pi wurde nichts angestossen"
    else:
        assert not _rolled_back(machine) and "ROLLBACK-FAIL" not in result.stderr


# ---------------------------------------------------------------------------
# backup.sh / restore.sh
# ---------------------------------------------------------------------------
def _write_archive(path: Path, files: dict[str, bytes] | None = None) -> bytes:
    """Ein echtes tar.gz wie von backup.sh: restore.sh prueft die Datei vorab mit `tar tzf`."""
    if files is None:
        files = {"lattice.db": os.urandom(4096), "jwt_secret.key": b"geheim"}
    with tarfile.open(path, "w:gz") as tf:
        for name, payload in files.items():
            info = tarfile.TarInfo("./" + name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    return path.read_bytes()


def _can_chown() -> bool:
    """root mit CAP_CHOWN (Probe-chown): nur dann kann ein Test Dateien einem anderen Besitzer geben."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return False
    import tempfile

    fd, probe = tempfile.mkstemp()
    try:
        os.close(fd)
        os.chown(probe, 12345, 23456)
    except OSError:
        return False
    finally:
        os.unlink(probe)
    return True


CAN_CHOWN = _can_chown()


def needs_root(func):
    """Marker `needs_root` (die CI waehlt ihn mit `-m needs_root` fuer einen eigenen Lauf als root aus) und Skip ohne root."""
    skip = pytest.mark.skipif(not CAN_CHOWN, reason="braucht root mit CAP_CHOWN (Dateien eines anderen Besitzers)")
    return pytest.mark.needs_root(skip(func))


def _script_copy(tmp_path: Path, name: str) -> Path:
    """Die Skripte fuer Tests, die als root laufen, aus einer Kopie in einem Temp-Ordner ausfuehren: so haengt der Lauf nicht
    an den Rechten des Checkouts (auf den GitHub-Runnern liegt er im Home-Verzeichnis des Runners, Modus 0750)."""
    folder = tmp_path / "skript-kopie"
    folder.mkdir(exist_ok=True)
    target = folder / name
    shutil.copy2(ROOT / "deploy" / name, target)
    return target


@pytest.fixture
def backup_env(machine, tmp_path):
    def run(script: str, *args: str, stdin: str = "", from_copy: bool = True, **env: str) -> subprocess.CompletedProcess:
        path = _script_copy(tmp_path, script) if from_copy else ROOT / "deploy" / script
        return subprocess.run(
            ["bash", str(path), *args], env=machine.env(**env), input=stdin,
            capture_output=True, text=True, timeout=60, check=False,
        )

    return run


def _wrap(machine: Machine, name: str, body: str) -> None:
    """Attrappe fuer ein Werkzeug im PATH: `body` (Bash) laeuft zuerst, sonst wird das echte Programm aufgerufen. Hat die
    Maschine schon eine eigene Attrappe (`sync`), laeuft danach diese statt des echten Programms."""
    import shlex

    stub = machine.bin / name
    if stub.exists():
        real = str(machine.bin / f".{name}-innen")
        stub.rename(real)
    else:
        real = shutil.which(name)
        assert real, name
    _executable(stub, f'#!/usr/bin/env bash\n{body}\nexec {shlex.quote(real)} "$@"\n')


def _fake_uid(machine: Machine) -> None:
    """`id -u` meldet STUB_ID_U (damit sich die Zweige root / 1000 / andere ohne echten Benutzerwechsel pruefen lassen)."""
    _wrap(machine, "id", 'if [ "${1:-}" = "-u" ] && [ -n "${STUB_ID_U:-}" ]; then echo "$STUB_ID_U"; exit 0; fi')


def _fail_for_partial_files(machine: Machine, tool: str, text: str) -> None:
    """`rm`/`mv` scheitern fuer Zwischendateien (`*.partial*`), alles andere laeuft wie sonst."""
    _wrap(machine, tool, f'case "$*" in *.partial*) echo "{tool}: {text}" >&2; exit 1;; esac')


@needs_bash
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
@pytest.mark.parametrize(
    "images",
    [{"lattice:latest": OLD}, {"lattice:latest": OLD, "nodvard-deck:latest": NEW}],
    ids=["nur-alt", "auch-neu"],
)
def test_backup_and_restore_refuse_while_the_container_from_before_0_6_runs(
    machine, backup_env, tmp_path, script, images
):
    machine.set(images=images, containers={PRE_RENAME_C: _running(OLD, volume=VOL)})
    archive = tmp_path / "sicherung.tar.gz"
    _write_archive(archive)
    target = tmp_path / "neuer-zielordner"
    args = (str(target),) if script == "backup.sh" else (str(archive),)
    result = backup_env(script, *args, stdin="y\n")
    assert result.returncode != 0
    assert "vor Version 0.6" in result.stderr and "v0.11.1" in result.stderr
    assert machine.containers[PRE_RENAME_C]["running"] is True
    assert not any(c.startswith(("container stop", "container start", "run ", "compose ")) for c in machine.calls), machine.calls
    assert not target.exists(), "kein Zielordner angelegt"


@needs_bash
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
def test_backup_and_restore_refuse_a_stopped_container_from_before_0_6_without_the_new_image(
    machine, backup_env, tmp_path, script
):
    machine.set(images={"lattice:latest": OLD}, containers={PRE_RENAME_C: {"image": OLD, "running": False, "volume": VOL}})
    archive = tmp_path / "sicherung.tar.gz"
    _write_archive(archive)
    args = (str(tmp_path),) if script == "backup.sh" else (str(archive),)
    result = backup_env(script, *args, stdin="y\n")
    assert result.returncode != 0 and "vor Version 0.6" in result.stderr
    assert not any(c.startswith(("container stop", "container start", "run ", "compose ")) for c in machine.calls), machine.calls


@needs_bash
def test_restore_refuses_an_ndbak_while_the_container_from_before_0_6_runs(machine, backup_env, tmp_path):
    machine.set(images={"nodvard-deck:latest": NEW}, containers={PRE_RENAME_C: _running(OLD, volume=VOL)})
    bundle = tmp_path / "sicherung.ndbak"
    bundle.write_bytes(b"verschluesselt")
    result = backup_env("restore.sh", str(bundle), stdin="y\n")
    assert result.returncode != 0 and "vor Version 0.6" in result.stderr
    assert not any(c.startswith(("stop", "start", "compose")) for c in machine.calls), machine.calls


@needs_bash
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
def test_a_stopped_leftover_from_before_0_6_beside_the_new_image_does_not_block(machine, backup_env, tmp_path, script):
    machine.set(
        images={"nodvard-deck:latest": NEW, "lattice:latest": OLDER},
        containers={NEW_C: _running(NEW, volume=VOL), PRE_RENAME_C: {"image": OLDER, "running": False, "volume": VOL}},
    )
    archive = tmp_path / "sicherung.tar.gz"
    _write_archive(archive)
    args = (str(tmp_path),) if script == "backup.sh" else (str(archive),)
    result = backup_env(script, *args, stdin="y\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.containers[PRE_RENAME_C]["running"] is False


@needs_bash
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
def test_backup_and_restore_keep_their_old_behaviour_when_only_the_new_service_runs(machine, backup_env, tmp_path, script):
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, volume=VOL)})
    archive = tmp_path / "sicherung.tar.gz"
    _write_archive(archive)
    args = (str(tmp_path),) if script == "backup.sh" else (str(archive),)
    result = backup_env(script, *args, stdin="y\n")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = machine.calls
    stop, start = (BACKUP_STOP, BACKUP_START) if script == "backup.sh" else (
        "compose -p deploy stop nodvard-deck", "compose -p deploy start nodvard-deck",
    )
    assert calls.index(stop) < calls.index(_run_call(machine)) < calls.index(start)


@needs_bash
def test_restore_that_fails_starts_the_service_again(machine, backup_env, tmp_path):
    machine.set(images={"nodvard-deck:latest": OLD}, containers=_old_running())
    archive = tmp_path / "sicherung.tar.gz"
    _write_archive(archive)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_RUN_FAILS="1")
    assert result.returncode != 0
    assert machine.containers[NEW_C]["running"] is True
    assert "compose -p deploy start nodvard-deck" in machine.calls


@needs_bash
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
def test_backup_and_restore_helper_container_runs_as_the_image_user_not_as_root(machine, backup_env, tmp_path, script):
    # Das Image startet als root (der Entrypoint gibt die Rechte selbst ab). Die Hilfscontainer
    # umgehen den Entrypoint (--entrypoint tar/sh) und muessen deshalb selbst als Benutzer 1000 laufen:
    # sonst gehoerten die Sicherungsdateien auf dem Pi root statt dem normalen Benutzer.
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, volume=VOL)})
    archive = tmp_path / "sicherung.tar.gz"
    _write_archive(archive)
    args = (str(tmp_path),) if script == "backup.sh" else (str(archive),)
    assert backup_env(script, *args, stdin="y\n").returncode == 0
    runs = [c for c in machine.calls if _is_run_call(c)]
    assert runs and all("--user 1000:1000" in c for c in runs), runs


# ---------------------------------------------------------------------------
# backup.sh: die Datei legt die Host-Shell an (tar -> stdout), auch als root
# ---------------------------------------------------------------------------
def _up(machine: Machine) -> None:
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, volume=VOL)})


def _backups_in(directory: Path) -> list[Path]:
    return sorted(directory.iterdir()) if directory.exists() else []


def _is_run_call(call: str) -> bool:
    return call.startswith(("run ", "compose -p deploy run "))


def _is_check_call(call: str) -> bool:
    """Die Vorabpruefung auf die Marke eines unterbrochenen Austauschs (aendert nichts)."""
    return _is_run_call(call) and ".restore-austausch" in call and "exit 3" in call and "tar xzf -" not in call


def _is_key_call(call: str) -> bool:
    """Die Frage von backup.sh nach dem Sicherungsschluessel (aendert nichts)."""
    return _is_run_call(call) and "nodvard_deck.admin backup-key" in call


def _run_call(machine: Machine) -> str:
    """Der erste Hilfscontainer, der Daten bewegt (tar bzw. Entpacken), ohne die Vorabpruefungen."""
    return next(
        c for c in machine.calls if _is_run_call(c) and not _is_check_call(c) and not _is_key_call(c)
        and not ("--entrypoint python" in c and " -c " in c)
    )


@needs_bash
@pytest.mark.parametrize("env", [{}, {"POSIXLY_CORRECT": "1"}], ids=["standard", "posixly-correct"])
def test_backup_streams_tar_over_stdout_and_the_host_shell_creates_the_file(machine, backup_env, tmp_path, env):
    _up(machine)
    out = tmp_path / "sicherungen"
    result = backup_env("backup.sh", str(out), **env)
    assert result.returncode == 0, result.stdout + result.stderr
    files = _backups_in(out)
    assert len(files) == 1 and files[0].name.startswith("nodvard-deck-backup-") and files[0].name.endswith(".tar.gz"), files
    assert f"Fertig: {files[0]}" in result.stdout
    with tarfile.open(files[0], "r:gz") as tf:
        assert {"./lattice.db", "./jwt_secret.key"} <= set(tf.getnames())
    call = _run_call(machine)
    # Container schreibt nach stdout (`czf -`, ohne TTY), der Zielordner wird NICHT in den Container eingebunden.
    assert not {"-t", "--tty"}.intersection(call.split())
    assert "--log-driver none" in call
    assert "--entrypoint tar" in call and "--user 1000:1000" in call
    assert "czf - --exclude=./.restore-neu --exclude=./.restore-alt* --exclude=./.restore-austausch* -C /app/data ." in call
    assert " -v " not in call and "/backup" not in call, call
    # Dienst: erst stoppen, dann sichern, dann wieder starten.
    calls = machine.calls
    assert calls.index(BACKUP_STOP) < calls.index(call) < calls.index(BACKUP_START)


@needs_bash
def test_backup_started_as_root_works_when_the_target_directory_is_not_writable_for_user_1000(machine, backup_env, tmp_path):
    # `sudo ./backup.sh ~/nodvard-deck-backups`: der Zielordner gehoert root, der Container (Benutzer 1000) darf dort nicht
    # schreiben. Frueher band das Skript den Ordner in den Container ein und scheiterte; jetzt schreibt die Host-Shell selbst.
    _up(machine)
    out = tmp_path / "root-ordner"
    out.mkdir()
    result = backup_env("backup.sh", str(out), STUB_ROOT_OWNED_DIR=str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_backups_in(out)) == 1


@needs_bash
def test_backup_file_is_private_even_when_the_callers_umask_is_open(machine, tmp_path):
    # Die Sicherung enthaelt den Master-Key: 0600, egal welche umask der Aufrufer hat.
    _up(machine)
    out = tmp_path / "offen"
    result = subprocess.run(
        ["bash", "-c", 'umask 000; exec bash "$0" "$1"', str(_script_copy(tmp_path, "backup.sh")), str(out)],
        env=machine.env(), capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (archive,) = _backups_in(out)
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600


@needs_bash
@pytest.mark.skipif(shutil.which("setfacl") is None, reason="braucht setfacl für POSIX-ACLs")
def test_backup_file_is_private_with_an_inherited_acl(machine, backup_env, tmp_path):
    _up(machine)
    out = tmp_path / "ziel"
    out.mkdir()
    subprocess.run(["setfacl", "-m", "d:g::r-x", str(out)], check=True, timeout=5)

    result = backup_env("backup.sh", str(out))

    assert result.returncode == 0, result.stdout + result.stderr
    (archive,) = _backups_in(out)
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600


@needs_bash
def test_backup_stops_before_writing_if_file_permissions_cannot_be_set(machine, backup_env, tmp_path):
    _up(machine)
    _wrap(machine, "chmod", 'if [ "$1" = 0600 ] || [ "${2:-}" = 0600 ]; then exit 1; fi')
    out = tmp_path / "ziel"

    result = backup_env("backup.sh", str(out))

    assert result.returncode == 1 and "Fertig:" not in result.stdout
    assert list(out.iterdir()) == []
    assert not any(_is_run_call(c) for c in machine.calls)
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize(
    "fault",
    ["STUB_TAR_FAILS_HALFWAY", "STUB_TAR_EMPTY", "STUB_TAR_TINY", "STUB_TAR_NOISE", "STUB_TAR_TRUNCATED", "STUB_RUN_FAILS"],
)
def test_backup_that_goes_wrong_leaves_no_file_behind_and_still_starts_the_service(machine, backup_env, tmp_path, fault):
    # halbe Ausgabe + Fehler / nichts / winziges Archiv / Fremdausgabe auf stdout / abgeschnitten / Docker-Fehler
    _up(machine)
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out), **{fault: "1"})
    assert result.returncode != 0, result.stdout + result.stderr
    assert "FEHLER" in result.stderr
    assert "Fertig" not in result.stdout
    assert _backups_in(out) == [], "weder eine fertige noch eine halbe Datei"
    assert BACKUP_START in machine.calls, "der Dienst laeuft danach wieder"
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_backup_that_goes_wrong_does_not_touch_an_older_backup_in_the_same_folder(machine, backup_env, tmp_path):
    _up(machine)
    out = tmp_path / "ziel"
    out.mkdir()
    older = out / "nodvard-deck-backup-20200101-000000.tar.gz"
    older.write_bytes(b"alt")
    assert backup_env("backup.sh", str(out), STUB_TAR_FAILS_HALFWAY="1").returncode != 0
    assert _backups_in(out) == [older] and older.read_bytes() == b"alt"


# Verschluesselte Sicherung: mit Sicherungsschluessel aus der Oberflaeche eine `.ndbak` statt des tar.gz.


@needs_bash
def test_backup_with_a_key_writes_an_encrypted_backup_instead_of_a_tar(machine, backup_env, tmp_path):
    _up(machine)
    out = tmp_path / "sicherungen"
    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY="0123456789abcdef")
    assert result.returncode == 0, result.stdout + result.stderr
    (backup,) = _backups_in(out)
    assert backup.name.startswith("nodvard-deck-backup-") and backup.name.endswith(".ndbak"), backup
    assert backup.read_bytes().startswith(b"NODVARD-DECK-BACKUP/1\n")
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert f"Fertig: {backup}\n" in result.stdout
    assert "0123456789abcdef" in result.stdout and "WARNUNG" not in result.stderr
    call = _run_call(machine)
    assert "--entrypoint python" in call and "nodvard_deck.admin create-backup" in call
    assert not {"-t", "--tty"}.intersection(call.split())
    assert "--user 1000:1000" in call and " -v " not in call
    assert not any("--entrypoint tar" in c for c in machine.calls)
    # Erst fragen (vor dem Anhalten), dann stoppen, sichern, wieder starten.
    calls = machine.calls
    key_call = next(c for c in calls if _is_key_call(c))
    assert calls.index(key_call) < calls.index(BACKUP_STOP) < calls.index(call) < calls.index(BACKUP_START)


@needs_bash
@pytest.mark.parametrize(("database", "master_override", "keyring_override", "ext_data_dir", "env_case"), [
    ("custom", True, True, "/app/data/Module=aktiv", str.upper),
    ("custom", False, False, "./data/Module=aktiv", str.upper),
    ("custom", True, True, "/app/data/Module=aktiv", str.lower),
    ("custom", True, True, "./data/Module=aktiv", str.title),
    ("default", False, False, None, str.upper),
    ("default", True, False, None, str.upper),
    ("default", False, True, None, str.upper),
    ("missing", True, True, None, str.lower),
    ("empty", False, False, None, str.lower),
])
def test_backup_uses_the_service_database_and_keys(
    machine, backup_env, tmp_path, database, master_override, keyring_override, ext_data_dir, env_case,
):
    _check_backup_sources(machine, backup_env, tmp_path, database, master_override, keyring_override, ext_data_dir, env_case)


def _check_backup_sources(
    machine, backup_env, tmp_path, database, master_override, keyring_override, ext_data_dir, env_case, *,
    jwt_env=None, jwt_path="/app/data/jwt-instance.key",
):
    from sqlalchemy import create_engine

    from nodvard_deck.core.backup import container, crypto
    from nodvard_deck.models import Setting

    volume = tmp_path / "data"
    volume.mkdir()
    database_name = "lattice.db" if database == "default" else "Deck Daten=aktiv.db"
    master_key_name = "Tresor Master=aktiv.key" if master_override else "master.key"
    keyring_name = "Tresor Schlüsselbund=aktiv.json" if keyring_override else "vault_keyring.json"
    master_key = os.urandom(44)
    keyring = b'{"fixture": "Schluesselbund"}'
    jwt_key = os.urandom(44)
    (volume / master_key_name).write_bytes(master_key)
    (volume / keyring_name).write_bytes(keyring)
    (volume / "jwt_secret.key").write_bytes(b"alter Anmeldeschluessel")
    (volume / "jwt-instance.key").write_bytes(jwt_key)
    module_root = volume / (Path(ext_data_dir).name if ext_data_dir else "ext")
    script = module_root / "scripts" / "wartung.sh"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"echo wartung\n")
    identity = crypto.identity_string(os.urandom(32))
    recipient = crypto.recipient_of(identity)
    key = {"recipient": recipient, "key_id": crypto.key_id_of(recipient), "kdf": crypto.KdfParams.new().to_dict()}
    old_recipient = crypto.recipient_of(crypto.identity_string(os.urandom(32)))
    old_key = {**key, "recipient": old_recipient, "key_id": crypto.key_id_of(old_recipient)}
    database_exists = database in ("custom", "default")
    database_names = {"lattice.db", database_name} if database_exists else {"lattice.db"}
    for name in database_names:
        engine = create_engine(f"sqlite:///{volume / name}")
        try:
            with engine.begin() as conn:
                Setting.__table__.create(conn)
                if name == database_name or database == "custom":
                    conn.execute(Setting.__table__.insert().values(
                        key="backup.key", value={"value": key if name == database_name else old_key},
                    ))
        finally:
            engine.dispose()
    database_url = {"default": None, "empty": ""}.get(database, f"sqlite+aiosqlite:////app/data/{database_name}")
    settings = {
        "DATABASE_URL": database_url,
        "MASTER_KEY_PATH": f"/app/data/{master_key_name}" if master_override else None,
        "VAULT_KEYRING_PATH": f"./data/{keyring_name}" if keyring_override else None,
        "EXT_DATA_DIR": ext_data_dir,
        "JWT_SECRET_PATH": jwt_path,
        "JWT_SECRET": jwt_env,
    }
    service_env = {env_case(f"NODVARD_DECK_{name}"): value for name, value in settings.items() if value is not None}
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, env=service_env)})
    out = tmp_path / "sicherungen"

    result = backup_env("backup.sh", str(out), STUB_BACKUP_DATABASES=str(volume))
    if jwt_env:
        assert jwt_env not in result.stdout + result.stderr
        assert all(jwt_env not in call for call in machine.calls)

    if database_exists:
        assert result.returncode == 0, result.stdout + result.stderr
        (archive,) = _backups_in(out)
        assert archive.suffix == ".ndbak"
        assert key["key_id"] in result.stdout
        restored = tmp_path / "entpackt"
        restored.mkdir()
        with archive.open("rb") as stream:
            container.read_backup(stream, identity, restored)
        assert (restored / "files" / "master.key").read_bytes() == master_key
        assert (restored / "files" / "vault_keyring.json").read_bytes() == keyring
        restored_jwt = restored / "files" / "jwt_secret.key"
        if jwt_env:
            assert not restored_jwt.exists()
        else:
            assert restored_jwt.read_bytes() == jwt_key
        assert (restored / "files" / "ext" / "scripts" / "wartung.sh").read_bytes() == script.read_bytes()
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert BACKUP_STOP not in machine.calls
        assert _backups_in(out) == []


@needs_bash
@pytest.mark.parametrize("jwt_path", ["/app/data/jwt-instance.key", "/etc/deck/jwt.key"])
def test_backup_ignores_jwt_file_when_service_uses_environment(machine, backup_env, tmp_path, jwt_path):
    _check_backup_sources(
        machine, backup_env, tmp_path, "default", False, False, None, str.lower,
        jwt_env="test-jwt-from-environment", jwt_path=jwt_path,
    )


@pytest.mark.parametrize("jwt_env", ["", "test-jwt-from-environment"])
def test_backup_source_check_only_requires_an_active_jwt_file(tmp_path, monkeypatch, jwt_env):
    script = (ROOT / "deploy" / "backup.sh").read_text(encoding="utf-8")
    check = script.split("CHECK_SOURCES='", 1)[1].split("\n'", 1)[0]
    monkeypatch.chdir(tmp_path)
    volume = tmp_path / "data"
    volume.mkdir()
    monkeypatch.setenv("NODVARD_DECK_JWT_SECRET", jwt_env)
    monkeypatch.setenv("NODVARD_DECK_JWT_SECRET_PATH", str(tmp_path / "unused.key"))

    check = check.replace('Path("/app/data")', f"Path({str(volume)!r})")
    if jwt_env:
        exec(check, {})
    else:
        with pytest.raises(SystemExit, match="NODVARD_DECK_JWT_SECRET_PATH"):
            exec(check, {})


@needs_bash
def test_backup_refuses_conflicting_spellings_of_a_setting(machine, backup_env, tmp_path):
    setting = "NODVARD_DECK_DATABASE_URL"
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, env={
        setting: "sqlite+aiosqlite:////app/data/lattice.db",
        setting.lower(): "sqlite+aiosqlite:////app/data/aktiv.db",
    })})
    out = tmp_path / "sicherungen"

    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY="test-key")

    assert result.returncode == 1, result.stdout + result.stderr
    assert setting in result.stderr
    assert not any(_is_run_call(call) for call in machine.calls)
    assert BACKUP_STOP not in machine.calls and BACKUP_START not in machine.calls
    assert not out.exists()


@needs_bash
@pytest.mark.parametrize(("setting", "path", "mount"), [
    ("EXT_DATA_DIR", "/moduldaten", "/moduldaten"),
    ("EXT_DATA_DIR", "./moduldaten", "/app/moduldaten"),
    ("EXT_DATA_DIR", "/app/data/../data-alt/ext", "/app/data-alt"),
    ("EXT_DATA_DIR", "/app/data\n", "/app/data\n"),
    ("MASTER_KEY_PATH", "/tresor/master.key", "/tresor"),
    ("VAULT_KEYRING_PATH", "/tresor/vault_keyring.json", "/tresor"),
    ("JWT_SECRET_PATH", "/tresor/jwt_secret.key", "/tresor"),
    ("DATABASE_URL", "sqlite+aiosqlite:////datenbank/aktiv.db", "/datenbank"),
    ("DATA_DIR", "/zustand", "/zustand"),
])
@pytest.mark.parametrize("key", ["test-key", ""])
def test_backup_refuses_sources_outside_the_data_volume(machine, backup_env, tmp_path, setting, path, mount, key):
    setting = f"NODVARD_DECK_{setting}"
    machine.set(images={"nodvard-deck:latest": NEW}, containers={
        NEW_C: _running(NEW, env={setting.lower(): path}, mounts=[{"Type": "bind", "Destination": mount}]),
    })
    out = tmp_path / "sicherungen"

    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY=key)

    assert result.returncode == 1, result.stdout + result.stderr
    assert setting in result.stderr and "/app/data" in result.stderr
    assert "Fertig:" not in result.stdout and _backups_in(out) == []
    assert not any(_is_key_call(call) for call in machine.calls)
    assert BACKUP_STOP not in machine.calls and BACKUP_START not in machine.calls


@needs_bash
def test_backup_refuses_a_service_workdir_that_changes_relative_paths(machine, backup_env, tmp_path):
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, working_dir="/app/andere")})

    result = backup_env("backup.sh", str(tmp_path / "sicherungen"), STUB_BACKUP_KEY="test-key")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Arbeitsverzeichnis" in result.stderr
    assert not any(_is_run_call(call) for call in machine.calls)
    assert BACKUP_STOP not in machine.calls and BACKUP_START not in machine.calls


@needs_bash
@pytest.mark.parametrize("inside_volume", [False, True])
def test_backup_refuses_linked_module_roots(machine, backup_env, tmp_path, inside_volume):
    volume = tmp_path / "data"
    volume.mkdir()
    target = (volume if inside_volume else tmp_path) / "module"
    target.mkdir()
    (volume / "ext").symlink_to(target, target_is_directory=True)
    _up(machine)
    out = tmp_path / "sicherungen"

    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY="test-key")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "NODVARD_DECK_EXT_DATA_DIR" in result.stderr
    assert _backups_in(out) == []
    assert BACKUP_STOP not in machine.calls and BACKUP_START not in machine.calls


@needs_bash
@pytest.mark.parametrize(("destination", "blocked"), [
    ("/app/.env", True), ("/app", True), ("/", True), ("/app/frontend/dist", False),
    ("/app/data-old", False), ('/tmp/andere\n"/app"', False),
])
def test_backup_checks_mounts_that_can_supply_dotenv(machine, backup_env, tmp_path, destination, blocked):
    machine.set(images={"nodvard-deck:latest": NEW}, containers={
        NEW_C: _running(NEW, mounts=[{"Type": "bind", "Destination": destination}]),
    })
    out = tmp_path / "sicherungen"

    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY="test-key")

    if not blocked:
        assert result.returncode == 0, result.stdout + result.stderr
        assert BACKUP_STOP in machine.calls
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "/app/.env" in result.stderr
        assert not any(_is_run_call(call) for call in machine.calls)
        assert BACKUP_STOP not in machine.calls
        assert BACKUP_START not in machine.calls
        assert not out.exists()


@needs_bash
@pytest.mark.parametrize(("mount_type", "destination", "database"), [
    ("bind", "/app/data/db", "/app/data/db/lattice.db"),
    ("volume", "/app/data/lattice.db", None),
    ("bind", "/app/data/lattice.db-wal", None),
    ("bind", "/app/data/Tresor Schlüssel\naktiv", None),
    ("tmpfs", "/app/data/ext", None),
])
@pytest.mark.parametrize("key", ["test-key", ""])
def test_backup_refuses_overlaid_data_before_touching_the_service(
    machine, backup_env, tmp_path, mount_type, destination, database, key,
):
    mount = {"Type": mount_type, "Destination": destination}
    if mount_type == "volume":
        mount["Name"] = "extra"
    machine.set(images={"nodvard-deck:latest": NEW}, containers={
        NEW_C: _running(
            NEW, mounts=[mount],
            database_url=f"sqlite+aiosqlite:///{database}" if database else None,
        ),
    })
    out = tmp_path / "sicherungen"

    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY=key)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "überlagert /app/data" in result.stderr
    assert not any(_is_run_call(call) for call in machine.calls)
    assert BACKUP_STOP not in machine.calls and BACKUP_START not in machine.calls
    assert not out.exists()


@needs_bash
@pytest.mark.parametrize(("host_config", "expected"), [
    ({"Tmpfs": {"/app": "rw"}}, "/app/.env"),
    ({"Tmpfs": {"/app/data": "rw"}}, "überlagert /app/data"),
    ({"Tmpfs": {"/app/data/ext": "rw"}}, "überlagert /app/data"),
    ({"Mounts": [{"Type": "volume", "Target": "/app/data", "VolumeOptions": {"Subpath": "instance"}}]}, "überlagert /app/data"),
])
def test_backup_refuses_overlaid_paths_from_host_config(machine, backup_env, tmp_path, host_config, expected):
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, host_config=host_config)})
    out = tmp_path / "sicherungen"

    result = backup_env("backup.sh", str(out))

    assert result.returncode == 1, result.stdout + result.stderr
    assert expected in result.stderr
    assert not any(_is_run_call(call) for call in machine.calls)
    assert BACKUP_STOP not in machine.calls and BACKUP_START not in machine.calls
    assert not out.exists()


@needs_bash
@pytest.mark.parametrize(("key", "reason", "database_url"), [
    ("", "kein Sicherungsschluessel", None),
    ("alt", "aeltere Version", None),
    ("alt", "aeltere Version", "sqlite+aiosqlite:///./data/lattice.db"),
    ("alt", "aeltere Version", "sqlite+aiosqlite:///data/lattice.db"),
    ("alt", "aeltere Version", "sqlite+aiosqlite:////app/data/lattice.db"),
])
def test_backup_without_a_usable_key_writes_the_tar_and_warns(machine, backup_env, tmp_path, key, reason, database_url):
    # Kein Schluessel eingerichtet, oder ein Image, das `backup-key` noch nicht kennt: weiter tar.gz, aber mit Warnung.
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, database_url=database_url)})
    out = tmp_path / "sicherungen"
    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY=key)
    assert result.returncode == 0, result.stdout + result.stderr
    (backup,) = _backups_in(out)
    assert backup.name.endswith(".tar.gz"), backup
    assert f"Fertig: {backup}\n" in result.stdout
    assert result.stderr.count("NICHT verschluesselt") == 2, "vor dem Anhalten und noch einmal am Ende"
    assert reason in result.stderr and "Master-Key" in result.stderr


@needs_bash
@pytest.mark.parametrize(("key", "database_url", "error"), [
    ("kaputt", None, "disk I/O error"),
    ("alt", "sqlite+aiosqlite:////app/data/eigene.db", "invalid choice"),
])
def test_backup_that_cannot_ask_for_the_key_stops_nothing(machine, backup_env, tmp_path, key, database_url, error):
    # Laesst sich nicht feststellen, ob es einen Schluessel gibt, wird nicht still unverschluesselt gesichert.
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, database_url=database_url)})
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY=key)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Sicherungsschluessel" in result.stderr and error in result.stderr
    assert "nichts angehalten" in result.stderr
    assert _backups_in(out) == []
    assert BACKUP_STOP not in machine.calls
    assert machine.containers[NEW_C]["running"] is True


# Ohne Sicherungsschlüssel fragt backup.sh am Terminal nach, bevor es etwas anhält. Ohne Terminal sichert es mit Warnung.

UNENCRYPTED_QUESTION = "Trotzdem unverschlüsselt sichern? [j/N] "
needs_terminal = pytest.mark.skipif(shutil.which("setsid") is None, reason="braucht setsid (util-linux) für ein echtes Terminal")


def _backup_at_terminal(
    machine: Machine, tmp_path: Path, *args: str, answer: str = "\x04", redirect: str = "", **env: str,
) -> tuple[int, str]:
    """backup.sh an einem Pseudo-Terminal; `answer` wird getippt, sobald die Frage dasteht. Zurück kommen Exit-Code und
    Bildschirm. Ohne Angabe beendet Strg+D eine unerwartete Frage, damit der Test nicht hängt."""
    import select

    master, slave = os.openpty()
    proc = subprocess.Popen(
        ["setsid", "-c", "-w", "bash", "-c", f'exec bash "$0" "$@" {redirect}', str(_script_copy(tmp_path, "backup.sh")), *args],
        stdin=slave, stdout=slave, stderr=slave, env=machine.env(**env),
    )
    os.close(slave)
    screen, answered, deadline = b"", False, time.time() + 60
    try:
        while time.time() < deadline:
            if not select.select([master], [], [], 0.1)[0]:
                continue
            try:
                screen += os.read(master, 4096)
            except OSError:  # Das Skript ist zu Ende, niemand hält das Terminal mehr.
                break
            if not answered and UNENCRYPTED_QUESTION.encode() in screen:
                os.write(master, answer.encode())
                answered = True
    finally:
        os.close(master)
    return proc.wait(timeout=60), screen.decode().replace("\r\n", "\n")


def _assert_nothing_backed_up(machine: Machine, out: Path) -> None:
    assert not out.exists(), "auch der eben angelegte Zielordner ist wieder weg"
    assert not any(c.startswith(("container stop", "container start")) or "--entrypoint tar" in c for c in machine.calls), machine.calls
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@needs_terminal
@pytest.mark.parametrize("answer", ["j\n", "Ja\n", "y\n"], ids=["j", "ja", "y"])
@pytest.mark.parametrize(("key", "advice"), [
    ("", "Lege in Nodvard Deck unter Einstellungen -> System -> Sicherung ein Sicherungspasswort fest."),
    ("alt", "Sichere in Nodvard Deck unter Einstellungen -> System -> Sicherung"),
], ids=["ohne-schluessel", "altes-image"])
def test_backup_at_a_terminal_writes_an_unencrypted_file_only_after_a_yes(machine, tmp_path, key, advice, answer):
    _up(machine)
    out = tmp_path / "sicherungen"
    rc, screen = _backup_at_terminal(machine, tmp_path, str(out), answer=answer, STUB_BACKUP_KEY=key)
    assert rc == 0, screen
    (backup,) = _backups_in(out)
    assert tarfile.is_tarfile(backup)
    steps = ["NICHT verschluesselt", advice, UNENCRYPTED_QUESTION, "Stoppe den nodvard-deck-Dienst", f"Fertig: {backup}\n"]
    assert all(step in screen for step in steps), screen
    assert sorted(steps, key=screen.index) == steps, screen


@needs_bash
@needs_terminal
@pytest.mark.parametrize(("answer", "code"), [
    ("n\n", 6), ("\n", 6), ("jein\n", 6), ("\x04", 6), ("j\x04\x04", 6), ("\x03", -signal.SIGINT),
], ids=["nein", "leer", "unklar", "strg-d", "ja-ohne-enter", "strg-c"])
def test_backup_at_a_terminal_changes_nothing_without_a_clear_yes(machine, tmp_path, answer, code):
    _up(machine)
    out = tmp_path / "sicherungen"
    rc, screen = _backup_at_terminal(machine, tmp_path, str(out), answer=answer)
    assert UNENCRYPTED_QUESTION in screen and rc == code, screen
    assert code != 6 or "nichts gesichert und nichts angehalten" in screen
    _assert_nothing_backed_up(machine, out)


@needs_bash
@needs_terminal
def test_backup_question_reaches_the_terminal_when_the_output_goes_to_a_file(machine, tmp_path):
    _up(machine)
    out, log = tmp_path / "sicherungen", tmp_path / "sicherung.log"
    out.mkdir()
    rc, screen = _backup_at_terminal(machine, tmp_path, str(out), answer="n\n", redirect='> "$STUB_LOG" 2>&1', STUB_LOG=str(log))
    assert rc == 6 and UNENCRYPTED_QUESTION in screen, screen
    assert "NICHT verschluesselt" in log.read_text(encoding="utf-8")
    assert list(out.iterdir()) == [], "ein vorhandener Zielordner bleibt"


@needs_bash
@needs_terminal
def test_backup_after_a_no_still_hands_the_new_folder_to_the_sudo_user(machine, backup_env, tmp_path):
    _up(machine)
    _fake_uid(machine)
    _executable(machine.bin / "chown", '#!/usr/bin/env bash\necho "$*" >> "$STUB_STATE.chown"\n')
    sudo = {"STUB_ID_U": "0", "SUDO_UID": "12345", "SUDO_GID": "23456"}
    parent = tmp_path / "sicherungen"
    parent.mkdir()
    parent.chmod(0o755)
    rc, screen = _backup_at_terminal(machine, tmp_path, str(parent / "neu"), answer="n\n", **sudo)
    assert rc == 6, screen
    result = backup_env("backup.sh", str(parent / "neu"), STUB_BACKUP_KEY="0123456789abcdef", **sudo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "-h 12345:23456 ." in Path(str(machine.state_file) + ".chown").read_text(encoding="utf-8").splitlines()


@needs_bash
@needs_terminal
def test_backup_after_a_no_removes_only_the_folder_it_created(machine, tmp_path):
    # Zwischen Prüfen und Löschen tauscht jemand einen Ordner weiter oben im Pfad aus. Die rmdir-Attrappe spielt das nach:
    # Gelöscht werden darf dann nur der eben angelegte Ordner, kein gleichnamiger leerer an anderer Stelle.
    _up(machine)
    own, foreign, way = tmp_path / "eigen", tmp_path / "fremd", tmp_path / "weg"
    own.mkdir()
    (foreign / "neu").mkdir(parents=True)
    way.symlink_to(own)
    _wrap(machine, "rmdir", 'case "${!#}" in */neu) ln -sfn "$STUB_FOREIGN" "$STUB_WAY" ;; esac')
    rc, screen = _backup_at_terminal(
        machine, tmp_path, str(way / "neu"), answer="n\n", STUB_FOREIGN=str(foreign), STUB_WAY=str(way),
    )
    assert rc == 6, screen
    assert (foreign / "neu").is_dir(), "ein fremder leerer Ordner ist weg"
    assert not (own / "neu").exists(), "der eben angelegte Zielordner ist wieder weg"


@needs_bash
@needs_terminal
def test_backup_question_left_open_counts_as_no(machine, tmp_path, monkeypatch):
    _up(machine)
    copy = _script_copy

    def impatient(folder: Path, name: str) -> Path:
        script = copy(folder, name)
        text = script.read_text(encoding="utf-8")
        assert text.count("read -r -t 300 ") == 1
        script.write_text(text.replace("read -r -t 300 ", "read -r -t 1 "), encoding="utf-8")
        return script

    monkeypatch.setattr(sys.modules[__name__], "_script_copy", impatient)
    out = tmp_path / "sicherungen"
    rc, screen = _backup_at_terminal(machine, tmp_path, str(out), answer="")
    assert rc == 6 and "nichts gesichert und nichts angehalten" in screen, screen
    _assert_nothing_backed_up(machine, out)


@needs_bash
def test_backup_at_a_terminal_that_cannot_be_asked_changes_nothing(machine, tmp_path):
    # Wie bei `su - <Benutzer> -c`: Die Eingabe ist ein Terminal, aber /dev/tty lässt sich nicht öffnen. Python führt die
    # Sitzung, weil Bash sich das freie Terminal beim Start selbst zum Steuerterminal machen würde.
    _up(machine)
    out = tmp_path / "sicherungen"
    leader = [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"]
    master, slave = os.openpty()
    try:
        result = subprocess.run(
            [*leader, "bash", str(_script_copy(tmp_path, "backup.sh")), str(out)], env=machine.env(), stdin=slave,
            start_new_session=True, capture_output=True, text=True, timeout=60, check=False,
        )
    finally:
        os.close(slave)
        os.close(master)
    assert result.returncode == 6 and "--unverschluesselt" in result.stderr, result.stdout + result.stderr
    _assert_nothing_backed_up(machine, out)


@needs_bash
@needs_terminal
@pytest.mark.parametrize("args", [
    ("--unverschluesselt", "ziel"), ("ziel", "--unverschluesselt"), ("--unverschluesselt",),
], ids=["vor-dem-ziel", "nach-dem-ziel", "ohne-ziel"])
def test_backup_switch_skips_the_question_but_not_the_warning(machine, tmp_path, args):
    _up(machine)
    rc, screen = _backup_at_terminal(machine, tmp_path, *args)
    assert rc == 0 and UNENCRYPTED_QUESTION not in screen, screen
    assert screen.count("NICHT verschluesselt") == 2
    folder = tmp_path / "skript-kopie"
    (backup,) = (folder / "ziel" if "ziel" in args else folder).glob("nodvard-deck-backup-*")
    assert tarfile.is_tarfile(backup)


@needs_bash
@needs_terminal
@pytest.mark.parametrize("args", [(), ("--unverschluesselt",)], ids=["ohne-schalter", "mit-schalter"])
def test_backup_at_a_terminal_with_a_key_stays_encrypted_and_never_asks(machine, tmp_path, args):
    _up(machine)
    out = tmp_path / "sicherungen"
    rc, screen = _backup_at_terminal(machine, tmp_path, *args, str(out), STUB_BACKUP_KEY="0123456789abcdef")
    assert rc == 0 and UNENCRYPTED_QUESTION not in screen and "WARNUNG" not in screen, screen
    (backup,) = _backups_in(out)
    assert backup.suffix == ".ndbak" and not any("--entrypoint tar" in c for c in machine.calls)


@needs_bash
@needs_terminal
def test_backup_with_redirected_input_does_not_wait_at_the_terminal(machine, tmp_path):
    _up(machine)
    out = tmp_path / "sicherungen"
    rc, screen = _backup_at_terminal(machine, tmp_path, str(out), redirect="< /dev/null")
    assert rc == 0 and UNENCRYPTED_QUESTION not in screen, screen
    assert screen.count("NICHT verschluesselt") == 2 and len(_backups_in(out)) == 1


@needs_bash
@pytest.mark.parametrize("args", [(), ("--unverschluesselt",)], ids=["ohne-schalter", "mit-schalter"])
def test_backup_from_cron_writes_the_file_and_warns_without_a_question(machine, tmp_path, args):
    _up(machine)
    out = tmp_path / "sicherungen"
    result = subprocess.run(
        ["bash", str(_script_copy(tmp_path, "backup.sh")), *args, str(out)], env=machine.env(), stdin=subprocess.DEVNULL,
        start_new_session=True, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (backup,) = _backups_in(out)
    assert result.stdout == (
        "Stoppe den nodvard-deck-Dienst (fuer eine konsistente Kopie) ...\n"
        f"Sichere /app/data nach {backup} ...\n"
        f"Fertig: {backup}\n"
        "Starte den nodvard-deck-Dienst wieder ...\n"
    )
    assert result.stderr == 2 * (
        "WARNUNG: Diese Sicherung ist NICHT verschluesselt. In Nodvard Deck ist kein Sicherungsschluessel eingerichtet. "
        "Sie enthaelt den Master-Key: Wer die Datei hat, kann alle gespeicherten Zugangsdaten entschluesseln. Bewahre sie "
        "wie ein Passwort auf. Mit einem Sicherungsschluessel (Einstellungen -> Sicherung) verschluesselt backup.sh automatisch.\n"
    )


@needs_bash
@pytest.mark.parametrize("switch", ["--unverschlüsselt", "-unverschluesselt", "--help"])
def test_backup_refuses_an_unknown_switch_instead_of_using_it_as_a_folder(machine, backup_env, tmp_path, switch):
    _up(machine)
    out = tmp_path / "sicherungen"
    result = backup_env("backup.sh", switch, str(out))
    assert result.returncode == 1 and "Fertig" not in result.stdout, result.stdout + result.stderr
    assert switch in result.stderr and "./backup.sh [--unverschluesselt] [zielverzeichnis]" in result.stderr
    assert not any(_is_run_call(c) for c in machine.calls)
    assert not out.exists() and not (tmp_path / "skript-kopie" / switch).exists()


@needs_bash
@pytest.mark.parametrize("fault", ["STUB_NDBAK_FAILS_HALFWAY", "STUB_NDBAK_NOISE"])
def test_encrypted_backup_that_goes_wrong_leaves_no_file_and_starts_the_service(machine, backup_env, tmp_path, fault):
    _up(machine)
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY="0123456789abcdef", **{fault: "1"})
    assert result.returncode != 0, result.stdout + result.stderr
    assert "FEHLER" in result.stderr and "Fertig" not in result.stdout
    assert _backups_in(out) == [], "weder eine fertige noch eine halbe Datei"
    assert BACKUP_START in machine.calls
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_backup_into_a_folder_that_cannot_be_written_fails_before_the_service_is_stopped(machine, tmp_path):
    # Die Zwischendatei laesst sich nicht anlegen (als root geht ein Rechtetrick nicht, deshalb scheitert `mktemp` per Attrappe):
    # das muss auffallen, bevor der Dienst angehalten wird.
    _up(machine)
    out = tmp_path / "ziel"
    _executable(machine.bin / "mktemp", '#!/usr/bin/env bash\necho "mktemp: failed to create file via template: Permission denied" >&2\nexit 1\n')
    result = subprocess.run(["bash", str(_script_copy(tmp_path, "backup.sh")), str(out)], env=machine.env(), capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode != 0 and "laesst sich nicht schreiben" in result.stderr and "nichts angehalten" in result.stderr
    assert not any(_is_run_call(c) or c.startswith("container stop ") for c in machine.calls), machine.calls
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize("fault", ["tar-scheitert", "umbenennen-scheitert"])
def test_backup_whose_cleanup_fails_still_starts_the_service(machine, backup_env, tmp_path, fault):
    # Der Zielordner ist nur noch lesbar oder veraltet (ESTALE): weder das Umbenennen noch das Loeschen der halben Datei klappt.
    # Frueher brach der EXIT-Trap an diesem Fehler ab, und der Dienst blieb gestoppt.
    _up(machine)
    _fail_for_partial_files(machine, "rm", "cannot remove: Read-only file system")
    extra = {}
    if fault == "tar-scheitert":
        extra["STUB_TAR_FAILS_HALFWAY"] = "1"
    else:
        _fail_for_partial_files(machine, "mv", "cannot move: Stale file handle")
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out), **extra)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "bitte von Hand entfernen" in result.stderr, "ein Hinweis statt eines stillen Abbruchs"
    assert BACKUP_START in machine.calls
    assert machine.containers[NEW_C]["running"] is True
    (work_dir,) = _backups_in(out)
    assert (work_dir / "backup.partial").is_file()


@needs_bash
@pytest.mark.parametrize("target_exists", [True, False])
def test_backup_does_not_follow_links_planted_in_the_target_folder(machine, backup_env, tmp_path, target_exists):
    # Ein Link unter dem Endnamen wird durch die fertige Datei ersetzt. Sein Ziel bleibt unberührt.
    _up(machine)
    _executable(machine.bin / "date", '#!/usr/bin/env bash\necho 20260101-000000\n')
    out = tmp_path / "ziel"
    out.mkdir()
    name = "nodvard-deck-backup-20260101-000000.tar.gz"
    partial_victim, final_victim = tmp_path / "fremd-1.txt", tmp_path / "fremd-2.txt"
    partial_victim.write_bytes(b"eins")
    if target_exists:
        final_victim.write_bytes(b"zwei")
    (out / f"{name}.partial").symlink_to(partial_victim)
    (out / name).symlink_to(final_victim)
    result = backup_env("backup.sh", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    assert partial_victim.read_bytes() == b"eins"
    assert (final_victim.read_bytes() == b"zwei") if target_exists else not final_victim.exists()
    assert (out / f"{name}.partial").is_symlink(), "der abgelegte Zwischen-Link wurde nicht angefasst"
    assert not (out / name).is_symlink() and tarfile.is_tarfile(out / name), "unter dem Endnamen liegt jetzt die echte Sicherung"
    assert sorted(path.name for path in out.iterdir()) == [name, f"{name}.partial"]


@needs_bash
def test_backup_refuses_a_symlink_in_place_of_its_work_directory(machine, backup_env, tmp_path):
    import shlex

    _up(machine)
    out = tmp_path / "ziel"
    out.mkdir()
    other = tmp_path / "anderer-ordner"
    other.mkdir(mode=0o700)
    candidate = out / ".backup.test"
    candidate.symlink_to(other, target_is_directory=True)
    _executable(machine.bin / "mktemp", f"#!/usr/bin/env bash\nprintf '%s\\n' {shlex.quote(str(candidate))}\n")

    result = backup_env("backup.sh", str(out))

    assert candidate.is_symlink() and list(other.iterdir()) == []
    assert result.returncode != 0 and "Fertig:" not in result.stdout
    assert BACKUP_STOP not in machine.calls
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize("encrypted", [False, True])
def test_backup_publishes_from_a_private_directory(machine, backup_env, tmp_path, encrypted):
    _up(machine)
    out = tmp_path / "ziel"
    out.mkdir()
    out.chmod(0o777)
    _wrap(machine, "mv", '''
source_dir=${3%/*}
target_dir=${4%/*}
if [ "$source_dir" -ef "$target_dir" ] || [ "$(stat -Lc %a -- "$source_dir")" != 700 ]; then
    echo "Sicherung liegt beim Umbenennen nicht in einem privaten Verzeichnis." >&2
    exit 1
fi
''')

    result = backup_env("backup.sh", str(out), STUB_BACKUP_KEY="0123456789abcdef" if encrypted else "")

    assert result.returncode == 0, result.stdout + result.stderr
    (archive,) = _backups_in(out)
    assert f"Fertig: {archive}\n" in result.stdout
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600


@needs_bash
def test_backup_reports_an_error_if_the_destination_moves_before_publication(machine, backup_env, tmp_path):
    _up(machine)
    out = tmp_path / "ziel"
    moved = tmp_path / "verschoben"
    out.mkdir()
    _wrap(machine, "sync", 'mv -- "$STUB_BACKUP_DEST" "$STUB_MOVED_DEST" && mkdir -- "$STUB_BACKUP_DEST"')

    result = backup_env("backup.sh", str(out), STUB_BACKUP_DEST=str(out), STUB_MOVED_DEST=str(moved))

    assert result.returncode == 1 and "Fertig:" not in result.stdout
    assert "Zielordner" in result.stderr and str(out) in result.stderr
    assert list(out.iterdir()) == []
    (archive,) = _backups_in(moved)
    assert tarfile.is_tarfile(archive)
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_backup_restarts_the_service_after_the_deploy_directory_moves(machine, backup_env, tmp_path):
    _up(machine)
    deploy = _script_copy(tmp_path, "backup.sh").parent
    moved = tmp_path / "deploy-umgezogen"
    out = tmp_path / "ziel"
    _wrap(machine, "sync", 'mv -- "$STUB_DEPLOY_DIR" "$STUB_MOVED_DEPLOY_DIR"')

    result = backup_env("backup.sh", str(out), STUB_DEPLOY_DIR=str(deploy), STUB_MOVED_DEPLOY_DIR=str(moved))

    assert result.returncode == 0, result.stdout + result.stderr
    assert moved.is_dir()
    assert not any(call.startswith("compose ") for call in machine.calls)
    assert machine.calls.index(BACKUP_STOP) < machine.calls.index(BACKUP_START)
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize("parts", [("ordner\n",), ("elternordner\n", "ordner")], ids=["name", "elternordner"])
def test_backup_preserves_newlines_in_a_new_destination(machine, backup_env, tmp_path, parts):
    _up(machine)
    out = tmp_path.joinpath(*parts)

    result = backup_env("backup.sh", str(out))

    assert result.returncode == 0, result.stdout + result.stderr
    (archive,) = _backups_in(out)
    assert tarfile.is_tarfile(archive)
    assert not tmp_path.joinpath(*(part.rstrip("\n") for part in parts)).exists()


@needs_bash
def test_backup_with_a_folder_in_the_place_of_the_final_name_fails_cleanly(machine, backup_env, tmp_path):
    _up(machine)
    _executable(machine.bin / "date", '#!/usr/bin/env bash\necho 20260101-000000\n')
    out = tmp_path / "ziel"
    name = "nodvard-deck-backup-20260101-000000.tar.gz"
    (out / name).mkdir(parents=True)
    (out / name / "drin.txt").write_bytes(b"x")
    result = backup_env("backup.sh", str(out))
    assert result.returncode != 0 and "Fertig" not in result.stdout
    assert sorted(path.name for path in out.iterdir()) == [name] and (out / name / "drin.txt").exists(), "keine halbe Datei, nichts verschoben"
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_backup_without_the_image_stops_before_anything_is_changed(machine, backup_env, tmp_path):
    machine.set(images={}, containers={NEW_C: _running(NEW, volume=VOL)})
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out))
    assert result.returncode != 0 and "nodvard-deck:latest" in result.stderr and "nichts angehalten" in result.stderr
    assert "gibt es hier nicht" in result.stderr and "Docker antwortet nicht" not in result.stderr
    assert machine.all_calls[0] == PRE_RENAME_PROBE
    assert machine.calls == [BACKUP_IMAGE_PROBE, "info"], (
        "nur Prüfungen: nichts gestoppt, nichts gestartet, nichts gebaut"
    )
    assert machine.containers[NEW_C]["running"] is True
    assert _backups_in(out) == []


def test_the_restore_log_next_to_the_script_is_not_committed():
    git = shutil.which("git")
    if git is None:
        pytest.skip("git fehlt")
    done = subprocess.run([git, "check-ignore", "-q", "deploy/restore.log"], cwd=ROOT, capture_output=True, check=False)
    if done.returncode == 128:
        pytest.skip("kein Git-Arbeitsordner")
    assert done.returncode == 0, "deploy/restore.log (Pfade, Benutzernamen) gehoert in .gitignore"


@needs_bash
def test_backup_writes_the_file_to_disk_before_it_gets_its_final_name(machine, backup_env, tmp_path):
    import shlex

    _up(machine)
    trace = tmp_path / "ablauf"
    for tool in ("sync", "mv"):
        _wrap(machine, tool, f'echo "{tool} $*" >> {shlex.quote(str(trace))}')
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    steps = trace.read_text(encoding="utf-8").splitlines()
    syncs = [i for i, s in enumerate(steps) if s.startswith("sync ") and ".partial" in s]
    renames = [i for i, s in enumerate(steps) if s.startswith("mv -fT ") and ".partial" in s]
    assert len(syncs) == len(renames) == 1 and syncs[0] < renames[0], steps
    assert len(_backups_in(out)) == 1


@needs_bash
def test_backup_still_works_when_sync_is_not_available(machine, backup_env, tmp_path):
    # Ein fehlendes oder scheiterndes `sync` darf die Sicherung nicht verhindern (nur die Absicherung faellt weg).
    _up(machine)
    _executable(machine.bin / "sync", "#!/usr/bin/env bash\necho 'sync: unrecognized option' >&2\nexit 1\n")
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_backups_in(out)) == 1


@needs_bash
def test_backup_without_access_to_docker_says_so_instead_of_claiming_the_image_is_missing(machine, backup_env, tmp_path):
    # Ohne Docker-Zugriff (nicht in der Gruppe, ohne sudo) scheitert schon die Image-Pruefung; das darf nicht wie ein
    # fehlendes Image aussehen, sonst baut oder liefert jemand etwas aus, obwohl nur das Recht fehlt.
    _up(machine)
    _fake_uid(machine)
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out), STUB_DOCKER_NO_ACCESS="1", STUB_ID_U="1000")
    assert result.returncode != 0 and "Docker antwortet nicht" in result.stderr
    assert "permission denied" in result.stderr, "Dockers eigene Meldung steht dabei"
    assert "sudo" in result.stderr and "Gruppe docker" in result.stderr and "nichts angehalten" in result.stderr, "sagt, was zu tun ist"
    assert "gibt es hier nicht" not in result.stderr and "noch nicht gebaut" not in result.stderr
    assert not any(_is_run_call(c) or c.startswith("container stop ") for c in machine.calls), machine.calls
    assert machine.containers[NEW_C]["running"] is True
    assert _backups_in(out) == []


@needs_bash
def test_backup_as_root_without_an_answer_from_docker_does_not_suggest_sudo(machine, backup_env, tmp_path):
    # Wer schon mit sudo (oder als root) startet, dem fehlt kein Recht: dann laeuft der Docker-Dienst nicht.
    _up(machine)
    _fake_uid(machine)
    out = tmp_path / "ziel"
    result = backup_env("backup.sh", str(out), STUB_DOCKER_NO_ACCESS="1", STUB_ID_U="0")
    assert result.returncode != 0 and "Docker antwortet nicht" in result.stderr and "Docker-Dienst" in result.stderr
    assert "sudo" not in result.stderr and "Gruppe docker" not in result.stderr and "nichts angehalten" in result.stderr
    assert "gibt es hier nicht" not in result.stderr
    assert not any(_is_run_call(c) or c.startswith("container stop ") for c in machine.calls), machine.calls
    assert _backups_in(out) == []


@needs_bash
@pytest.mark.parametrize(
    ("dir_owner", "sudo_uid", "sudo_gid", "expected"),
    [
        ("12345:23456", "", "", "12345:23456"),  # root ohne sudo (Crontab): der Besitzer des Zielordners
        ("0:0", "", "", None),  # root-eigener Ordner: bleibt root
        ("12345:23456", "777", "888", "777:888"),  # mit sudo gewinnt der sudo-Aufrufer
        ("0:0", "0", "0", None),  # SUDO_UID=0 zaehlt nicht als Benutzer
    ],
)
def test_backup_started_as_root_gives_the_file_to_the_right_owner(machine, backup_env, tmp_path, dir_owner, sudo_uid, sudo_gid, expected):
    # `id` meldet root, `stat` den Ordnerbesitzer, `chown` schreibt nur auf, was es tun sollte: so geht es ohne echtes root.
    _up(machine)
    _fake_uid(machine)
    _wrap(machine, "stat", 'if [ "${1:-}" = "-c" ] && [ "${2:-}" = "%u:%g" ] && [ -n "${STUB_DIR_OWNER:-}" ]; then echo "$STUB_DIR_OWNER"; exit 0; fi')
    _executable(machine.bin / "chown", '#!/usr/bin/env bash\necho "$*" >> "$STUB_STATE.chown"\n')
    out = tmp_path / "vorhanden"
    out.mkdir()
    result = backup_env(
        "backup.sh", str(out), STUB_ID_U="0", STUB_DIR_OWNER=dir_owner, SUDO_UID=sudo_uid, SUDO_GID=sudo_gid,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    log = Path(str(machine.state_file) + ".chown")
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    calls = [c for c in calls if not c.endswith("/fd/9")]
    if expected is None:
        assert calls == []
    else:
        (call,) = calls
        assert call.startswith(f"-h {expected} ") and call.endswith("/backup.partial")


@needs_bash
@pytest.mark.parametrize("parent_mode", [0o755, 0o775, 0o777])
def test_backup_hands_over_a_new_folder_only_under_a_protected_parent(
    machine, backup_env, tmp_path, parent_mode,
):
    _up(machine)
    _fake_uid(machine)
    _executable(machine.bin / "chown", '#!/usr/bin/env bash\necho "$*" >> "$STUB_STATE.chown"\n')
    parent = tmp_path / "sicherungen"
    parent.mkdir()
    parent.chmod(parent_mode)

    result = backup_env("backup.sh", str(parent / "neu"), STUB_ID_U="0", SUDO_UID="12345", SUDO_GID="23456")

    assert result.returncode == 0, result.stdout + result.stderr
    calls = Path(str(machine.state_file) + ".chown").read_text(encoding="utf-8").splitlines()
    calls = [call for call in calls if not call.endswith("/fd/9")]
    assert calls[0].startswith("-h 12345:23456 ") and calls[0].endswith("/backup.partial")
    assert calls[1:] == (["-h 12345:23456 ."] if parent_mode == 0o755 else [])


@needs_bash
@needs_root
def test_backup_started_as_root_without_sudo_gives_the_file_to_the_owner_of_the_folder(machine, backup_env, tmp_path):
    # Die dokumentierte root-Crontab: ohne SUDO_UID gehoerte die Datei root (0600), und die Kopie weg vom Pi per scp klappte nicht.
    _up(machine)
    out = tmp_path / "vorhanden"
    out.mkdir()
    os.chown(out, 12345, 23456)
    out.chmod(0o777)
    result = backup_env("backup.sh", str(out), from_copy=True, SUDO_UID="", SUDO_GID="")
    assert result.returncode == 0, result.stdout + result.stderr
    (archive,) = _backups_in(out)
    assert (archive.stat().st_uid, archive.stat().st_gid) == (12345, 23456)
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    rooted = tmp_path / "root-ordner"
    rooted.mkdir()
    assert backup_env("backup.sh", str(rooted), from_copy=True, SUDO_UID="", SUDO_GID="").returncode == 0
    assert _backups_in(rooted)[0].stat().st_uid == 0, "gehoert der Ordner root, bleibt auch die Datei bei root"


@needs_bash
@needs_root
def test_backup_started_with_sudo_hands_the_file_and_a_new_folder_to_the_sudo_user(machine, backup_env, tmp_path):
    _up(machine)
    out = tmp_path / "neu"
    result = backup_env("backup.sh", str(out), from_copy=True, SUDO_UID="12345", SUDO_GID="23456")
    assert result.returncode == 0, result.stdout + result.stderr
    (archive,) = _backups_in(out)
    for path in (archive, out):
        assert (path.stat().st_uid, path.stat().st_gid) == (12345, 23456), path
    assert (tmp_path.stat().st_uid) != 12345, "nur der neu angelegte Zielordner, nicht der Elternordner"
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    # Ein schon vorhandener Ordner bleibt, wie er ist; ohne SUDO_UID (oder mit 0) bleibt alles beim Aufrufer.
    again = tmp_path / "vorhanden"
    again.mkdir()
    assert backup_env("backup.sh", str(again), from_copy=True, SUDO_UID="12345", SUDO_GID="23456").returncode == 0
    assert again.stat().st_uid == os.geteuid() and _backups_in(again)[0].stat().st_uid == 12345
    plain = tmp_path / "ohne"
    assert backup_env("backup.sh", str(plain), from_copy=True, SUDO_UID="0").returncode == 0
    assert _backups_in(plain)[0].stat().st_uid == os.geteuid()


# ---------------------------------------------------------------------------
# restore.sh: die Datei kommt ueber stdin (gelesen von der Host-Shell)
# ---------------------------------------------------------------------------
@needs_bash
def test_restore_feeds_the_archive_over_stdin_so_file_and_folder_permissions_do_not_matter(machine, backup_env, tmp_path):
    _up(machine)
    folder = tmp_path / "root-ordner"
    folder.mkdir()
    archive = folder / "nodvard-deck-backup-20260101-000000.tar.gz"
    payload = _write_archive(archive)
    archive.chmod(0o600)
    # Der Container (1000) darf diesen Ordner weder lesen noch beschreiben: eingebunden wird er deshalb nie.
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_ROOT_OWNED_DIR=str(folder))
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(str(machine.state_file) + ".restored").read_bytes() == payload, "die Datei kam unveraendert ueber stdin an"
    assert "./lattice.db" in Path(str(machine.state_file) + ".restored.names").read_text(encoding="utf-8").splitlines()
    call = _run_call(machine)
    assert " -T " in call and "--entrypoint sh" in call and "tar xzf - -C /app/data" in call and "--user 1000:1000" in call
    assert " -v " not in call and "/backup" not in call and archive.name not in call, call
    calls = machine.calls
    assert calls.index("compose -p deploy stop nodvard-deck") < calls.index(call) < calls.index("compose -p deploy start nodvard-deck")


@needs_bash
def test_restore_with_a_file_name_that_would_break_a_shell_command(machine, backup_env, tmp_path):
    # Frueher stand der Dateiname im `sh -c`-Text im Container: Leerzeichen und Anfuehrungszeichen brachen das.
    _up(machine)
    archive = tmp_path / "meine sicherung 'alt'; echo.tar.gz"
    payload = _write_archive(archive)
    result = backup_env("restore.sh", str(archive), stdin="y\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(str(machine.state_file) + ".restored").read_bytes() == payload


@needs_bash
@pytest.mark.parametrize("kind", ["kein-gzip", "abgeschnitten", "kein-tar"])
def test_restore_refuses_a_broken_archive_before_anything_is_stopped_or_wiped(machine, backup_env, tmp_path, kind):
    _up(machine)
    archive = tmp_path / "kaputt.tar.gz"
    if kind == "kein-gzip":
        archive.write_bytes(b"x")
    elif kind == "abgeschnitten":
        data = _write_archive(archive)
        archive.write_bytes(data[: len(data) // 2])
    else:
        import gzip

        archive.write_bytes(gzip.compress(b"das ist kein tar, nur komprimierter Text" * 100))
    result = backup_env("restore.sh", str(archive), stdin="y\n")
    assert result.returncode != 0 and "kein lesbares tar.gz" in result.stderr and "nichts veraendert" in result.stderr
    assert machine.calls == [], "kein einziger Docker-Aufruf: nichts gestoppt, nichts geleert"


@needs_bash
def test_restore_that_fails_while_unpacking_says_so_and_still_starts_the_service(machine, backup_env, tmp_path):
    _up(machine)
    archive = tmp_path / "sicherung.tar.gz"
    _write_archive(archive)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_RESTORE_FAILS="1")
    assert result.returncode != 0 and "FEHLER" in result.stderr and "Das Einspielen ist fehlgeschlagen" in result.stderr
    assert "unveraendert" in result.stderr, "die bisherigen Daten sind beim Entpacken nicht angefasst worden"
    assert "Fertig." not in result.stdout
    assert "compose -p deploy start nodvard-deck" in machine.calls
    assert len(_run_calls(machine)) == 1, "der Austausch lief nicht"


OLD_DATA = {
    "lattice.db": b"alte datenbank",
    "master.key": b"alter schluessel",
    "backups/ui-sicherung.ndbak": b"u" * 100,
    "backups/vor-update/kopie.db": b"v" * 100,
    ".versteckt": b"punkt-datei",
    "name mit leerzeichen.txt": b"leerzeichen",
}
NEW_DATA = {"lattice.db": b"neue datenbank", "jwt_secret.key": b"neuer geheimer schluessel"}


def _volume(tmp_path: Path, files: dict[str, bytes] = OLD_DATA) -> Path:
    """Ein Ordner als Ersatz fuer /app/data (STUB_VOLUME): das echte Skript des Hilfscontainers laeuft gegen ihn."""
    folder = tmp_path / "volume"
    for name, payload in files.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    return folder


def _tree(folder: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(folder)): (path.read_bytes() if path.is_file() else None) for path in sorted(folder.rglob("*"))}


def _files_only(files: dict[str, bytes]) -> dict[str, bytes | None]:
    """Wie `_tree` fuer Dateien in Unterordnern: die Ordner kommen als `None` dazu."""
    tree: dict[str, bytes | None] = dict(files)
    for name in files:
        for parent in Path(name).parents:
            if str(parent) != ".":
                tree[str(parent)] = None
    return dict(sorted(tree.items()))


def _run_calls(machine: Machine) -> list[str]:
    """Die Hilfscontainer, die Daten bewegen (Entpacken, Austausch), ohne die Vorabpruefung."""
    return [c for c in machine.calls if c.startswith("compose -p deploy run") and not _is_check_call(c)]


@needs_bash
def test_restore_unpacks_beside_the_old_data_and_then_swaps_them_in(machine, backup_env, tmp_path):
    _up(machine)
    vol = _volume(tmp_path)
    # Ein halb entpackter Ordner eines frueheren, abgebrochenen Laufs (ohne Marke: die alten Daten sind unberuehrt)
    # wird ersetzt; er stammt nur aus einer Sicherungsdatei.
    (vol / ".restore-neu").mkdir()
    (vol / ".restore-neu" / "rest").write_bytes(b"x")
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Fertig." in result.stdout
    assert _tree(vol) == NEW_DATA, "nur noch die neuen Daten, keine Reste (auch keine Punkt-Dateien und .restore-*)"
    runs = _run_calls(machine)
    assert len(runs) == 2 and "tar xzf - -C /app/data/.restore-neu" in runs[0] and ".restore-alt" in runs[1] and "tar xzf" not in runs[1]
    calls = machine.calls
    assert calls.index("compose -p deploy stop nodvard-deck") < calls.index(runs[0]) < calls.index(runs[1]) < calls.index("compose -p deploy start nodvard-deck")
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_restore_that_breaks_off_while_unpacking_leaves_the_old_data_untouched(machine, backup_env, tmp_path):
    # Der Datenstrom bricht mitten ab (voller Datentraeger, Lesefehler): frueher war das Volume dann schon geleert.
    _up(machine)
    vol = _volume(tmp_path)
    before = _tree(vol)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, {"lattice.db": os.urandom(200_000), "jwt_secret.key": b"geheim"})
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_RESTORE_FAILS="1")
    assert result.returncode != 0 and "FEHLER" in result.stderr and "unveraendert" in result.stderr
    assert _tree(vol) == before, "alte Daten vollstaendig da, kein .restore-neu zurueckgeblieben"
    assert len(_run_calls(machine)) == 1
    assert machine.containers[NEW_C]["running"] is True and "compose -p deploy start nodvard-deck" in machine.calls


@needs_bash
def test_restore_of_an_archive_without_files_does_not_wipe_anything(machine, backup_env, tmp_path):
    _up(machine)
    vol = _volume(tmp_path)
    before = _tree(vol)
    archive = tmp_path / "leer.tar.gz"
    _write_archive(archive, {})
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode != 0 and "enthaelt keine Dateien" in result.stderr
    assert _tree(vol) == before and len(_run_calls(machine)) == 1
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_restore_whose_swap_fails_does_not_start_the_service_on_half_data_and_a_repeat_fixes_it(machine, backup_env, tmp_path):
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_SWAP_FAILS="1")
    assert result.returncode != 0 and "FEHLER" in result.stderr
    assert "wiederholen" in result.stderr and "NICHT gestartet" in result.stderr and str(archive) in result.stderr, "sagt, was zu tun ist"
    assert "Fertig." not in result.stdout
    assert "compose -p deploy start nodvard-deck" not in machine.calls
    assert machine.containers[NEW_C]["running"] is False, "der Dienst bleibt gestoppt"
    assert (vol / ".restore-alt").is_dir() and (vol / ".restore-neu").is_dir(), "halber Zustand wie nach einem echten Abbruch"
    # Wiederholen: raeumt die Reste weg und tauscht richtig aus.
    again = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert again.returncode == 0, again.stdout + again.stderr
    assert _tree(vol) == NEW_DATA
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_restore_continues_when_the_ssh_connection_drops_while_unpacking(machine, backup_env, tmp_path):
    # SIGHUP an die Shell (Verbindungsabbruch) mitten im Entpacken: das Einspielen muss trotzdem fertig werden.
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_HUP_ON_UNPACK="1")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert _tree(vol) == NEW_DATA and len(_run_calls(machine)) == 2
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize("sig", ["HUP", "INT", "TERM"])
def test_restore_swap_is_not_interrupted_by_hangup_ctrl_c_or_terminate(machine, backup_env, tmp_path, sig):
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_SIGNAL_ON_SWAP=sig)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert _tree(vol) == NEW_DATA and "Fertig." in result.stdout
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_restore_interrupted_with_ctrl_c_while_unpacking_leaves_the_old_data_and_starts_the_service(machine, backup_env, tmp_path):
    _up(machine)
    vol = _volume(tmp_path)
    before = _tree(vol)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    # Die Attrappe startet das echte Entpack-Skript, gibt ihm einen halben Datenstrom und schickt erst dann Ctrl-C.
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_INT_ON_UNPACK="1")
    assert result.returncode != 0 and "Fertig." not in result.stdout
    assert _tree(vol) == before and len(_run_calls(machine)) == 1, "der Austausch begann nie, kein halbes .restore-neu"
    assert machine.containers[NEW_C]["running"] is True and "compose -p deploy start nodvard-deck" in machine.calls
    assert "Starte den nodvard-deck-Dienst wieder" in result.stdout, "die Meldung des EXIT-Traps geht nicht in der Umleitung verloren"


# ---------------------------------------------------------------------------
# Unterbrochener Austausch: Marke im Volume, Wiederaufnahme, backup.sh lehnt ab, Arbeitsordner nie in einer Sicherung
# ---------------------------------------------------------------------------
MARK = ".restore-austausch"


def _old_state_kept(vol: Path) -> dict[str, bytes | None]:
    """Der bisherige Stand nach einem Abbruch beim Beiseiteschieben: was oben noch liegt plus was schon in .restore-alt steckt."""
    kept: dict[str, bytes | None] = {}
    for base in (vol, vol / ".restore-alt"):
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(base)
            if not rel.parts[0].startswith(".restore-"):
                kept[str(rel)] = path.read_bytes() if path.is_file() else None
    return dict(sorted(kept.items()))


def _write_raw_archive(path: Path, files: dict[str, bytes]) -> None:
    """tar.gz mit genau diesen Namen (auch ohne `./` davor)."""
    with tarfile.open(path, "w:gz") as tf:
        for name, payload in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))


def _write_members_archive(path: Path, members: list[tuple[str, str, bytes | str]]) -> None:
    """tar.gz aus `(name, art, inhalt)`; art: `file` (Inhalt = Bytes), `symlink` oder `hardlink` (Inhalt = Ziel)."""
    with tarfile.open(path, "w:gz") as tf:
        for name, kind, content in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                assert isinstance(content, bytes)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
            else:
                assert isinstance(content, str)
                info.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
                info.linkname = content
                tf.addfile(info)


@needs_bash
@needs_gnu_tar
@pytest.mark.parametrize(
    "name",
    ["../boese", "../../ausserhalb/boese", "unterordner/../../../ausserhalb/boese"],
    ids=["ein-Ordner-hoch", "aus-dem-Volume-heraus", "versteckt-im-Pfad"],
)
def test_restore_refuses_an_archive_with_names_that_climb_out_of_the_unpack_folder(machine, backup_env, tmp_path, name):
    # `../boese` waere (vom Entpackordner aus) eine Datei mitten in den noch gueltigen alten Daten, `../../ausserhalb/boese`
    # sogar eine ausserhalb des Volumes. Beides darf weder entstehen noch den alten Stand veraendern.
    _up(machine)
    vol = _volume(tmp_path)
    before = _tree(vol)
    archive = tmp_path / "neu.tar.gz"
    _write_members_archive(archive, [("./lattice.db", "file", b"neu"), (name, "file", b"boese")])
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode != 0 and "FEHLER" in result.stderr and "unveraendert" in result.stderr
    assert _tree(vol) == before, "alte Daten vollstaendig und unveraendert, kein .restore-neu zurueckgeblieben"
    assert not (vol / "boese").exists() and not (tmp_path / "ausserhalb").exists(), "nichts entsteht neben oder ausserhalb des Entpackordners"
    assert len(_run_calls(machine)) == 1, "nur das Entpacken, der Austausch begann nie"
    assert machine.containers[NEW_C]["running"] is True and "compose -p deploy start nodvard-deck" in machine.calls


@needs_bash
@needs_gnu_tar
def test_restore_puts_an_absolute_name_inside_the_volume_and_never_at_the_named_place(machine, backup_env, tmp_path):
    _up(machine)
    vol = _volume(tmp_path)
    outside = tmp_path / "ausserhalb"
    outside.mkdir()
    target = outside / "boese"
    archive = tmp_path / "neu.tar.gz"
    _write_members_archive(archive, [("./lattice.db", "file", b"neu"), (str(target), "file", b"boese")])
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not target.exists() and list(outside.iterdir()) == [], "am genannten Ort entsteht nichts"
    assert (vol / str(target).lstrip("/")).read_bytes() == b"boese", "der fuehrende Schraegstrich wird entfernt, die Datei liegt im Volume"
    assert (vol / "lattice.db").read_bytes() == b"neu"


@needs_bash
@needs_gnu_tar
@pytest.mark.parametrize("goal", ["ausserhalb", "volume"])
def test_restore_refuses_a_name_that_leads_through_a_link_in_the_archive(machine, backup_env, tmp_path, goal):
    # Ein Link im Archiv, dessen Ziel ausserhalb des Entpackordners liegt, und danach eine Datei "durch" den Link: so liesse sich
    # sonst in die gueltigen alten Daten (oder aus dem Volume heraus) schreiben, bevor der Austausch begonnen hat.
    _up(machine)
    vol = _volume(tmp_path)
    before = _tree(vol)
    outside = tmp_path / "ausserhalb"
    outside.mkdir()
    destination = outside if goal == "ausserhalb" else vol
    archive = tmp_path / "neu.tar.gz"
    _write_members_archive(
        archive,
        [("./lattice.db", "file", b"neu"), ("link", "symlink", str(destination)), ("link/boese", "file", b"boese"), ("link/lattice.db", "file", b"ueberschrieben")],
    )
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode != 0 and "FEHLER" in result.stderr and "unveraendert" in result.stderr
    assert _tree(vol) == before, "alte Daten unveraendert (auch lattice.db wurde nicht durch den Link ueberschrieben)"
    assert list(outside.iterdir()) == [] and not (vol / "boese").exists()
    assert len(_run_calls(machine)) == 1 and machine.containers[NEW_C]["running"] is True


@needs_bash
@needs_gnu_tar
def test_restore_refuses_a_hard_link_to_a_file_outside_the_unpack_folder(machine, backup_env, tmp_path):
    _up(machine)
    vol = _volume(tmp_path)
    before = _tree(vol)
    outside = tmp_path / "ausserhalb"
    outside.mkdir()
    secret = outside / "geheim"
    secret.write_bytes(b"geheim")
    archive = tmp_path / "neu.tar.gz"
    _write_members_archive(archive, [("./lattice.db", "file", b"neu"), ("kopie", "hardlink", str(secret))])
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode != 0 and "FEHLER" in result.stderr and "unveraendert" in result.stderr
    assert _tree(vol) == before and not (vol / "kopie").exists()
    assert secret.read_bytes() == b"geheim" and secret.stat().st_nlink == 1, "die fremde Datei wurde nicht verknuepft"
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize("where", ["alt", "neu"])
def test_restore_repeat_after_a_broken_swap_finishes_it_and_keeps_the_old_state_complete_until_then(machine, backup_env, tmp_path, where):
    # Der Austausch bricht mittendrin ab (beim Beiseiteschieben der alten bzw. beim Einsetzen der neuen Daten). Die Marke im
    # Volume haelt das fest; der naechste Lauf macht an der richtigen Stelle weiter, ohne vom alten Stand etwas zu verlieren.
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    first = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_SWAP_FAILS=where)
    assert first.returncode != 0 and "mittendrin fehlgeschlagen" in first.stderr and "NICHT gestartet" in first.stderr
    assert ".restore-alt" in first.stderr, "sagt, wo der bisherige Stand liegt"
    assert (vol / MARK).read_text(encoding="utf-8") == f"{where}\n"
    if where == "alt":
        assert _old_state_kept(vol) == _files_only(OLD_DATA), "nichts vom alten Stand fehlt, ein Teil liegt schon in .restore-alt"
    else:
        assert _tree(vol / ".restore-alt") == _files_only(OLD_DATA), "der alte Stand liegt vollstaendig in .restore-alt"
    assert "compose -p deploy start nodvard-deck" not in machine.calls
    log = (tmp_path / "logs" / "restore.log").read_text(encoding="utf-8")
    assert "NICHT gestartet" in log and "wiederholen" in log, "die Meldung steht auch im Protokoll"

    again = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert again.returncode == 0, again.stdout + again.stderr
    assert "frueheres Einspielen" in again.stderr and "Fertig." in again.stdout
    assert _tree(vol) == NEW_DATA, "fertig ausgetauscht, keine Marke, keine Reste"
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize("where", ["alt", "neu"])
@pytest.mark.parametrize("second", ["datenstrom-bricht-ab", "strg-c"])
def test_restore_repeat_after_a_broken_swap_never_starts_the_service_even_if_its_unpacking_fails(machine, backup_env, tmp_path, where, second):
    # Frueher wusste der zweite Lauf nichts vom halben Austausch: scheiterte sein Entpacken, meldete er "unveraendert" und
    # startete das Dashboard ohne Datenbank und Schluessel.
    _up(machine)
    vol = _volume(tmp_path)
    new = {"lattice.db": os.urandom(200_000), "jwt_secret.key": b"neuer schluessel"}
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, new)
    assert backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_SWAP_FAILS=where).returncode != 0
    fault = {"STUB_RESTORE_FAILS": "1"} if second == "datenstrom-bricht-ab" else {"STUB_INT_ON_UNPACK": "1"}
    again = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), **fault)
    assert again.returncode != 0 and "Fertig." not in again.stdout
    assert "unveraendert" not in again.stderr
    assert "NICHT gestartet" in again.stderr and "wiederholen" in again.stderr and str(archive) in again.stderr
    assert "compose -p deploy start nodvard-deck" not in machine.calls and machine.containers[NEW_C]["running"] is False
    assert (vol / MARK).exists() and not (vol / ".restore-neu").exists()
    if where == "alt":
        assert _old_state_kept(vol) == _files_only(OLD_DATA)
    else:
        assert _tree(vol / ".restore-alt") == _files_only(OLD_DATA)
        assert sorted(p.name for p in vol.iterdir()) == [".restore-alt", MARK], "der halb eingesetzte neue Stand ist weg (Platz)"
    third = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert third.returncode == 0, third.stdout + third.stderr
    assert _tree(vol) == new and machine.containers[NEW_C]["running"] is True


@needs_bash
def test_backup_refuses_after_a_broken_swap_and_neither_stops_nor_starts_the_service(machine, backup_env, tmp_path):
    # Frueher startete backup.sh (etwa aus der root-Crontab) den absichtlich gestoppten Dienst auf dem halben Stand und
    # sicherte diesen als "Fertig".
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    assert backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_SWAP_FAILS="1").returncode != 0
    before = len(machine.calls)
    out = tmp_path / "sicherungen"
    result = backup_env("backup.sh", str(out), STUB_VOLUME=str(vol))
    assert result.returncode == 3 and "Fertig" not in result.stdout
    assert "./restore.sh" in result.stderr and "nichts gestartet" in result.stderr, "sagt, was zu tun ist"
    calls = machine.calls[before:]
    assert _is_check_call(calls[-1]), calls
    assert all(c.startswith(("image inspect ", "container ls ", "container inspect ")) for c in calls[:-1]), calls
    assert machine.containers[NEW_C]["running"] is False
    assert _backups_in(out) == []


@needs_bash
def test_backup_that_cannot_check_the_data_folder_stops_nothing(machine, backup_env, tmp_path):
    _up(machine)
    out = tmp_path / "sicherungen"
    result = backup_env("backup.sh", str(out), STUB_CHECK_FAILS="1")
    assert result.returncode != 0 and "nichts angehalten" in result.stderr
    assert not any(c.startswith(("container stop ", "container start ")) for c in machine.calls)
    assert machine.containers[NEW_C]["running"] is True and _backups_in(out) == []


@needs_bash
def test_restore_that_cannot_check_the_data_folder_changes_nothing(machine, backup_env, tmp_path):
    _up(machine)
    vol = _volume(tmp_path)
    before = _tree(vol)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_CHECK_FAILS="1")
    assert result.returncode != 0 and "nichts veraendert" in result.stderr
    assert _tree(vol) == before and not _run_calls(machine)
    assert not any(c.startswith(("stop", "compose -p deploy stop")) for c in machine.calls)
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_backup_leaves_the_work_folders_of_restore_out_of_the_archive(machine, backup_env, tmp_path):
    # Reste eines Einspielens (halb entpackt, ein beiseitegelegter alter Stand) gehoeren nicht in eine Sicherung: frueher
    # liess sich so eine Sicherung nie wieder einspielen.
    _up(machine)
    vol = _volume(tmp_path, {**OLD_DATA, "lattice.db": os.urandom(4096)})
    for name in (".restore-neu/rest", ".restore-alt/rest", ".restore-alt-20260101-000000/rest"):
        (vol / name).parent.mkdir(parents=True, exist_ok=True)
        (vol / name).write_bytes(b"rest")
    out = tmp_path / "sicherungen"
    result = backup_env("backup.sh", str(out), STUB_VOLUME=str(vol))
    assert result.returncode == 0, result.stdout + result.stderr
    (backup,) = _backups_in(out)
    with tarfile.open(backup, "r:gz") as tf:
        names = tf.getnames()
    assert {"./lattice.db", "./master.key", "./backups/vor-update/kopie.db", "./.versteckt"} <= set(names)
    assert not [n for n in names if ".restore-" in n], names
    # Und die Sicherung laesst sich in ein anderes Volume einspielen.
    target = _volume(tmp_path / "ziel")
    again = backup_env("restore.sh", str(backup), stdin="y\n", STUB_VOLUME=str(target))
    assert again.returncode == 0, again.stdout + again.stderr
    assert _tree(target) == {k: v for k, v in _tree(vol).items() if not k.startswith(".restore-")}


@needs_bash
@pytest.mark.parametrize(
    "leftover",
    ["./.restore-alt/lattice.db", "./.restore-neu/master.key", "./.restore-austausch", ".restore-alt/lattice.db", ".restore-neu/x", "./.restore-alt-20260101-000000/x"],
)
def test_restore_of_a_backup_that_contains_work_folders_of_an_earlier_restore_leaves_them_out(machine, backup_env, tmp_path, leftover):
    # So eine Sicherung (von einer aelteren backup.sh) liess sich nie einspielen: der Austausch scheiterte an jedem Versuch,
    # und jede Wiederholung loeschte vorher den alten Stand. Auch ohne `./` vor den Namen.
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "mit-resten.tar.gz"
    _write_raw_archive(archive, {**{"./" + k: v for k, v in NEW_DATA.items()}, leftover: b"rest"})
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _tree(vol) == NEW_DATA, "nur die Daten, keine Arbeitsordner und keine Marke"
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_restore_sets_a_leftover_old_state_aside_instead_of_deleting_it(machine, backup_env, tmp_path):
    # Ein `.restore-alt` ohne Marke (das Loeschen nach einem fertigen Austausch hatte nicht geklappt) wurde frueher blind
    # geloescht. Jetzt wird es mit Zeitstempel beiseitegelegt, und die Meldung sagt, wo es liegt.
    _up(machine)
    _executable(machine.bin / "date", '#!/usr/bin/env bash\necho 20260101-000000\n')
    vol = _volume(tmp_path)
    (vol / ".restore-alt").mkdir()
    (vol / ".restore-alt" / "lattice.db").write_bytes(b"aelterer stand")
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode == 0, result.stdout + result.stderr
    kept = ".restore-alt-20260101-000000"
    assert (vol / kept / "lattice.db").read_bytes() == b"aelterer stand"
    assert f"/{kept}" in result.stderr, "die Meldung nennt den neuen Ort"
    assert {k: v for k, v in _tree(vol).items() if not k.startswith(kept)} == NEW_DATA


@needs_bash
def test_restore_whose_swap_cannot_even_begin_keeps_the_old_data_and_starts_the_service(machine, backup_env, tmp_path):
    # Der alte Rest laesst sich nicht beiseitelegen (Name schon belegt): dann wurde nichts veraendert, das muss die Meldung
    # sagen, und der Dienst laeuft auf dem alten Stand weiter (ohne den halb entpackten Ordner).
    _up(machine)
    _executable(machine.bin / "date", '#!/usr/bin/env bash\necho 20260101-000000\n')
    vol = _volume(tmp_path)
    for name in (".restore-alt/x", ".restore-alt-20260101-000000/y"):
        (vol / name).parent.mkdir(parents=True, exist_ok=True)
        (vol / name).write_bytes(b"rest")
    before = _tree(vol)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode != 0 and "nicht beginnen" in result.stderr and "unveraendert" in result.stderr
    assert _tree(vol) == before, "alte Daten und beide Reste unveraendert, kein .restore-neu, keine Marke"
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
def test_restore_writes_the_mark_to_disk_before_it_moves_anything(machine, backup_env, tmp_path):
    # Die Marke muss einen Stromausfall ueberstehen: Waere sie danach leer, koennte kein Lauf mehr sicher weitermachen.
    import shlex

    _up(machine)
    trace = tmp_path / "ablauf"
    for tool in ("sync", "mv"):
        _wrap(machine, tool, f'echo "{tool} $*" >> {shlex.quote(str(trace))}')
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode == 0, result.stdout + result.stderr
    steps = trace.read_text(encoding="utf-8").splitlines()
    syncs = [i for i, s in enumerate(steps) if s == f"sync {MARK}.neu"]
    marks = [i for i, s in enumerate(steps) if s == f"mv -f {MARK}.neu {MARK}"]
    first_old = next(i for i, s in enumerate(steps) if s.startswith("mv -t .restore-alt/ "))
    first_new = next(i for i, s in enumerate(steps) if s.startswith("mv -t . "))
    assert len(syncs) == len(marks) == 2, steps
    assert syncs[0] < marks[0] < first_old < syncs[1] < marks[1] < first_new, steps


@needs_bash
def test_restore_writes_the_new_data_to_disk_before_it_deletes_the_mark_and_the_old_state(machine, backup_env, tmp_path):
    # Die Marke und der alte Stand sind das Einzige, was nach einem Stromausfall noch weiterhilft. Werden sie geloescht, bevor
    # die eingesetzten neuen Daten auf dem Datentraeger sind, kann danach eine leere Datenbank ohne Rueckweg uebrig bleiben.
    import shlex

    _up(machine)
    trace = tmp_path / "ablauf"
    for tool in ("sync", "mv", "rmdir", "rm"):
        _wrap(machine, tool, f'echo "{tool} $*" >> {shlex.quote(str(trace))}')
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode == 0, result.stdout + result.stderr
    steps = [s.strip() for s in trace.read_text(encoding="utf-8").splitlines()]
    last_move = max(i for i, s in enumerate(steps) if s.startswith("mv -t . "))
    drop_mark = steps.index(f"rm -f {MARK}")
    drop_old = steps.index("rm -rf .restore-alt")
    full_syncs = [i for i, s in enumerate(steps) if s == "sync"]
    assert any(last_move < i < drop_mark for i in full_syncs), steps
    assert drop_mark < drop_old, steps


@needs_bash
def test_restore_whose_mark_cannot_be_written_changes_nothing_and_starts_the_service(machine, backup_env, tmp_path):
    # Ohne Marke darf der Austausch nicht beginnen: Ein Abbruch danach waere beim naechsten Lauf nicht mehr zu erkennen.
    _up(machine)
    _wrap(machine, "mv", f'if [ "$*" = "-f {MARK}.neu {MARK}" ]; then echo "mv: No space left on device" >&2; exit 1; fi')
    vol = _volume(tmp_path)
    before = _tree(vol)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    result = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode != 0 and "nicht beginnen" in result.stderr and "unveraendert" in result.stderr
    assert _tree(vol) == before, "alte Daten unveraendert, kein .restore-neu, keine Marke"
    assert machine.containers[NEW_C]["running"] is True


def _break_the_swap(machine: Machine, backup_env, tmp_path: Path, where: str = "alt") -> Path:
    """Ein Einspielen, das mitten im Austausch stehen bleibt: Marke da, Dienst gestoppt. Gibt den Volume-Ordner zurueck."""
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    assert backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol), STUB_SWAP_FAILS=where).returncode == 1
    assert (vol / MARK).exists() and machine.containers[NEW_C]["running"] is False
    return vol


def _spoil_the_mark(vol: Path, kind: str) -> None:
    mark = vol / MARK
    mark.unlink()
    if kind == "ordner":  # nicht lesbar als Datei
        mark.mkdir()
    else:
        mark.write_text(kind, encoding="utf-8")


BROKEN_MARKS = ["", "kaputt\n", "ordner"]


@needs_bash
@pytest.mark.parametrize("content", BROKEN_MARKS)
def test_restore_with_a_damaged_mark_moves_nothing_keeps_the_service_stopped_and_names_the_way_by_hand(machine, backup_env, tmp_path, content):
    # Ist die Marke leer oder unlesbar, weiss niemand, wo der Austausch stand: nichts verschieben, nichts loeschen, nichts starten.
    # Die Meldung darf nicht "mit derselben Datei wiederholen" raten (das hilft nie), sondern nennt den Weg von Hand.
    vol = _break_the_swap(machine, backup_env, tmp_path)
    _spoil_the_mark(vol, content)
    archive = tmp_path / "neu.tar.gz"
    before, calls_before = _tree(vol), len(machine.calls)
    again = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
    assert again.returncode == 5 and "Fertig." not in again.stdout and "unveraendert" not in again.stderr
    for part in (".restore-alt", ".restore-austausch", "docker compose -p deploy run --rm --no-deps --entrypoint rm nodvard-deck -f /app/data/.restore-austausch"):
        assert part in again.stderr, (part, again.stderr)
    assert "wiederholen" not in again.stderr, "kein Rat zum Wiederholen, der hier nie hilft"
    assert _tree(vol) == before and _old_state_kept(vol) == _files_only(OLD_DATA), "nichts verschoben, nichts geloescht"
    new_calls = machine.calls[calls_before:]
    assert len(new_calls) == 1 and _is_check_call(new_calls[0]), "nur die Pruefung, nichts angehalten oder gestartet"
    assert machine.containers[NEW_C]["running"] is False
    assert "FEHLER" in (tmp_path / "logs" / "restore.log").read_text(encoding="utf-8")


@needs_bash
@pytest.mark.parametrize("content", BROKEN_MARKS)
def test_backup_with_a_damaged_mark_refuses_with_its_own_code_and_changes_nothing(machine, backup_env, tmp_path, content):
    vol = _break_the_swap(machine, backup_env, tmp_path)
    _spoil_the_mark(vol, content)
    before, calls_before = _tree(vol), len(machine.calls)
    out = tmp_path / "sicherungen"
    result = backup_env("backup.sh", str(out), STUB_VOLUME=str(vol))
    assert result.returncode == 5 and "Fertig" not in result.stdout
    assert ".restore-alt" in result.stderr and "-f /app/data/.restore-austausch" in result.stderr and "nichts automatisch geloescht" in result.stderr
    assert _tree(vol) == before and _backups_in(out) == []
    new_calls = machine.calls[calls_before:]
    assert _is_check_call(new_calls[-1]), new_calls
    assert all(c.startswith(("image inspect ", "container ls ", "container inspect ")) for c in new_calls[:-1]), new_calls
    assert machine.containers[NEW_C]["running"] is False


@needs_bash
@pytest.mark.parametrize("where", ["alt", "neu"])
@pytest.mark.parametrize("answer", ["y\n", "n\n"])
def test_restore_ndbak_refuses_while_a_swap_is_unfinished_and_never_restarts_the_service(machine, backup_env, tmp_path, where, answer):
    # Frueher merkte `restore.sh x.ndbak` trotzdem vor und rief `docker compose restart` auf: das startete den gestoppten Dienst
    # auf halbem Stand.
    vol = _break_the_swap(machine, backup_env, tmp_path, where)
    before, calls_before = _tree(vol), len(machine.calls)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    folder = tmp_path / "ndbak"
    folder.mkdir()
    source = folder / "nodvard-deck-sicherung-20261001-023000.ndbak"
    source.write_bytes(os.urandom(512))
    result = backup_env("restore.sh", str(source), stdin=answer, STUB_VOLUME=str(vol), TMPDIR=str(scratch))
    assert result.returncode == 3, result.stdout + result.stderr
    assert "./restore.sh" in result.stderr and "tar.gz" in result.stderr and "nichts vorgemerkt" in result.stderr, "nennt den Weg"
    new_calls = machine.calls[calls_before:]
    assert len(new_calls) == 1 and _is_check_call(new_calls[0]), new_calls
    assert not Path(str(machine.state_file) + ".ndbak").exists(), "nichts vorgemerkt"
    assert machine.containers[NEW_C]["running"] is False and _tree(vol) == before
    assert list(scratch.iterdir()) == [] and "Vormerken" not in result.stdout and "Verschluesselte Sicherung" not in result.stdout


@needs_bash
@pytest.mark.parametrize("content", BROKEN_MARKS)
def test_restore_ndbak_with_a_damaged_mark_refuses_with_its_own_code(machine, backup_env, tmp_path, content):
    vol = _break_the_swap(machine, backup_env, tmp_path)
    _spoil_the_mark(vol, content)
    calls_before = len(machine.calls)
    source = tmp_path / "sicherung.ndbak"
    source.write_bytes(os.urandom(512))
    result = backup_env("restore.sh", str(source), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode == 5 and ".restore-alt" in result.stderr
    assert len(machine.calls) == calls_before + 1 and not Path(str(machine.state_file) + ".ndbak").exists()
    assert machine.containers[NEW_C]["running"] is False


@needs_bash
def test_restore_ndbak_that_cannot_check_the_data_folder_does_not_queue_anything(machine, backup_env, tmp_path):
    _up(machine)
    source = tmp_path / "sicherung.ndbak"
    source.write_bytes(os.urandom(512))
    result = backup_env("restore.sh", str(source), stdin="y\n", STUB_CHECK_FAILS="1")
    assert result.returncode == 1 and "nichts vorgemerkt" in result.stderr
    assert len(machine.calls) == 1 and not Path(str(machine.state_file) + ".ndbak").exists()


@needs_bash
@pytest.mark.skipif(shutil.which("setsid") is None, reason="braucht setsid (util-linux) fuer ein echtes Terminal")
def test_restore_finishes_and_starts_the_service_when_the_ssh_terminal_goes_away_while_unpacking(machine, tmp_path):
    # Wie unter sshd: restore.sh laeuft an einem echten Terminal (Sitzungsfuehrer mit Steuerterminal). Mitten im Entpacken
    # reisst die Verbindung ab, das Terminal ist weg: jedes Schreiben darauf scheitert danach. Frueher beendete sich das
    # Skript am naechsten `echo`, der Austausch lief nie, und der Dienst blieb ohne Meldung gestoppt.
    import select

    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    gate = tmp_path / "tor"
    master, slave = os.openpty()
    proc = subprocess.Popen(
        ["setsid", "-c", "-w", "bash", str(_script_copy(tmp_path, "restore.sh")), str(archive)],
        stdin=slave, stdout=slave, stderr=slave, env=machine.env(STUB_VOLUME=str(vol), STUB_UNPACK_GATE=str(gate)),
    )
    os.close(slave)
    try:
        os.write(master, b"y\n")
        deadline = time.time() + 30
        while not Path(f"{gate}.started").exists():
            assert time.time() < deadline and proc.poll() is None, "das Entpacken hat nicht begonnen"
            if select.select([master], [], [], 0.1)[0]:
                try:
                    os.read(master, 4096)
                except OSError:
                    break
    finally:
        os.close(master)  # aufgelegt: wie sshd beim Verbindungsabbruch
    Path(f"{gate}.go").touch()
    rc = proc.wait(timeout=60)
    log_file = tmp_path / "logs" / "restore.log"
    log = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
    assert (rc, len(_run_calls(machine))) == (0, 2), (machine.calls, log)
    assert _tree(vol) == NEW_DATA
    assert machine.containers[NEW_C]["running"] is True
    assert "Tausche die Daten aus" in log and "Fertig." in log, "wie es ausging, steht im Protokoll"


def test_ci_runs_the_root_tests_of_the_deploy_scripts_as_root():
    # Der Runner ist nicht root: ohne einen eigenen Lauf mit sudo werden die Tests mit echten Besitzern und Rechten dort nur
    # uebersprungen. `-m needs_root` waehlt nur etwas aus, wenn es den Marker wirklich gibt.
    import re

    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    steps = [s for s in re.findall(r"^\s*- run: (sudo .*)$", text, re.MULTILINE) if "backend/tests/test_deploy_switch.py" in s]
    assert len(steps) == 1, steps
    step = steps[0]
    assert re.match(r'sudo -E env "PATH=\$PATH" ', step) and "python -m pytest" in step and re.search(r"-m needs_root\b", step)
    assert "-p no:cacheprovider" in step and "PYTHONDONTWRITEBYTECODE=1" in step, "nichts root-Eigenes im Checkout"
    marked = [
        name for name, func in globals().items()
        if name.startswith("test_") and any(m.name == "needs_root" for m in getattr(func, "pytestmark", []))
    ]
    assert len(marked) >= 3, marked
    assert "needs_root:" in (ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8"), "Marker registriert"


@needs_bash
def test_restore_names_a_file_the_caller_cannot_read(machine, backup_env, tmp_path):
    _up(machine)
    missing = backup_env("restore.sh", str(tmp_path / "gibt-es-nicht.tar.gz"), stdin="y\n")
    assert missing.returncode != 0 and "Nicht gefunden" in missing.stderr
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        archive = tmp_path / "gesperrt.tar.gz"
        _write_archive(archive)
        archive.chmod(0)
        result = backup_env("restore.sh", str(archive), stdin="y\n")
        assert result.returncode != 0 and "Nicht lesbar" in result.stderr and "sudo" in result.stderr
        assert machine.calls == []


# ---------------------------------------------------------------------------
# backup.sh / restore.sh: eine gemeinsame Sperre gegen gleichzeitige Laeufe
# ---------------------------------------------------------------------------
needs_flock = pytest.mark.skipif(shutil.which("flock") is None, reason="braucht flock (util-linux)")
BUSY = "Es laeuft schon eine Sicherung oder ein Einspielen (siehe restore.log). Bitte warten, bis es fertig ist."


def _lock_path(tmp_path: Path) -> Path:
    return tmp_path / "skript-kopie" / ".backup-restore.lock"


class _HeldLock:
    """Ein anderer Prozess haelt die Sperre (echtes `flock` mit `sleep`), bis der Block endet."""

    def __init__(self, tmp_path: Path) -> None:
        self.path = _lock_path(tmp_path)

    def __enter__(self) -> Path:
        self.path.parent.mkdir(exist_ok=True)
        self.path.touch()
        # `exec sleep`: derselbe Prozess haelt die Sperre (ein `flock <datei> sleep` ginge ueber einen Kindprozess, der beim
        # Beenden ueberlebt).
        self.proc = subprocess.Popen(["bash", "-c", 'exec 9< "$1" && flock 9 && exec sleep 120', "halter", str(self.path)])
        deadline = time.time() + 20
        while subprocess.run(["flock", "-n", str(self.path), "true"], check=False).returncode == 0:
            assert time.time() < deadline and self.proc.poll() is None, "die Sperre wurde nicht gehalten"
            time.sleep(0.05)
        return self.path

    def __exit__(self, *exc) -> None:
        self.proc.terminate()
        self.proc.wait()


def _ndbak_file(tmp_path: Path) -> Path:
    source = tmp_path / "sicherung.ndbak"
    source.write_bytes(os.urandom(512))
    return source


@needs_bash
@needs_flock
@pytest.mark.parametrize("kind", ["tar.gz", "ndbak"])
def test_restore_is_refused_while_another_run_holds_the_lock(machine, backup_env, tmp_path, kind):
    _up(machine)
    vol = _volume(tmp_path)
    before = _tree(vol)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    source = archive if kind == "tar.gz" else _ndbak_file(tmp_path)
    with _HeldLock(tmp_path):
        result = backup_env("restore.sh", str(source), stdin="y\n", STUB_VOLUME=str(vol))
    assert result.returncode == 4, result.stdout + result.stderr
    assert BUSY in result.stderr and "nichts veraendert" in result.stderr
    assert machine.calls == [], "kein einziger Docker-Aufruf"
    assert _tree(vol) == before and machine.containers[NEW_C]["running"] is True
    if kind == "tar.gz":
        assert BUSY in (tmp_path / "logs" / "restore.log").read_text(encoding="utf-8"), "steht auch im Protokoll"


@needs_bash
@needs_flock
def test_backup_is_refused_while_another_run_holds_the_lock(machine, backup_env, tmp_path):
    _up(machine)
    out = tmp_path / "sicherungen"
    with _HeldLock(tmp_path):
        result = backup_env("backup.sh", str(out), STUB_VOLUME=str(_volume(tmp_path)))
    assert result.returncode == 4 and BUSY in result.stderr, result.stdout + result.stderr
    assert machine.calls == [] and not out.exists(), "nichts angehalten, nichts angelegt"
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@needs_flock
def test_relative_backup_script_ignores_cdpath(machine, tmp_path):
    _up(machine)
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    shutil.copy2(ROOT / "deploy" / "backup.sh", deploy / "backup.sh")
    elsewhere = tmp_path / "anderer-checkout"
    (elsewhere / "deploy").mkdir(parents=True)

    result = subprocess.run(
        ["bash", "deploy/backup.sh", "sicherungen"], cwd=tmp_path, env=machine.env(CDPATH=str(elsewhere)),
        capture_output=True, text=True, timeout=60, check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (deploy / ".backup-restore.lock").is_file()
    assert len(_backups_in(deploy / "sicherungen")) == 1
    assert list((elsewhere / "deploy").iterdir()) == []


@needs_bash
@needs_flock
def test_backup_uses_lock_created_during_open_in_posix_mode(machine, tmp_path):
    script = _script_copy(tmp_path, "backup.sh")
    out = tmp_path / "sicherungen"
    held_dir = tmp_path / "halter"
    held_dir.mkdir()
    # Der zweite Prozess veröffentlicht seine schon gehaltene Sperre unmittelbar vor der exklusiven Anlage.
    with _HeldLock(held_dir) as held:
        result = subprocess.run(
            ["bash", "-c", '''set -o posix
set -T
held=$1
trap 'if [[ $BASH_COMMAND == "set -C" ]]; then ln -- "$held" .backup-restore.lock; fi' DEBUG
source "$0" "$2"
''', str(script), str(held), str(out)],
            env=machine.env(), capture_output=True, text=True, timeout=60, check=False,
        )

    assert result.returncode == 4 and BUSY in result.stderr, result.stdout + result.stderr
    assert _lock_path(tmp_path).samefile(held)
    assert machine.calls == [] and not out.exists()


@needs_bash
@needs_flock
def test_a_second_run_is_refused_while_a_restore_really_runs_even_after_hangup_and_works_again_afterwards(machine, backup_env, tmp_path):
    # Der echte Fall: Die SSH-Verbindung reisst ab, Lauf 1 laeuft (HUP wird ignoriert) im Hintergrund weiter, und jemand startet
    # restore.sh noch einmal; oder eine Cron-Sicherung kommt dazwischen.
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    gate = tmp_path / "tor"
    first = subprocess.Popen(
        ["bash", str(_script_copy(tmp_path, "restore.sh")), str(archive)], env=machine.env(STUB_VOLUME=str(vol), STUB_UNPACK_GATE=str(gate)),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        first.stdin.write("y\n")
        first.stdin.flush()
        deadline = time.time() + 30
        while not Path(f"{gate}.started").exists():
            assert time.time() < deadline and first.poll() is None, "das Entpacken hat nicht begonnen"
            time.sleep(0.05)
        first.send_signal(signal.SIGHUP)
        time.sleep(0.2)
        calls_before = len(machine.calls)
        out = tmp_path / "sicherungen"
        backup = backup_env("backup.sh", str(out), STUB_VOLUME=str(vol))
        again = backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol))
        assert (backup.returncode, again.returncode) == (4, 4), (backup.stderr, again.stderr)
        assert BUSY in backup.stderr and BUSY in again.stderr
        assert len(machine.calls) == calls_before and not out.exists(), "die abgewiesenen Laeufe haben nichts angefasst"
    finally:
        Path(f"{gate}.go").touch()
        stdout, stderr = first.communicate(timeout=60)
    assert first.returncode == 0, stdout + stderr
    assert _tree(vol) == NEW_DATA and machine.containers[NEW_C]["running"] is True
    # Lauf 1 ist zu Ende: jetzt geht ein neuer Lauf, auch ein anderes Skript.
    assert backup_env("backup.sh", str(out)).returncode == 0 and len(_backups_in(out)) == 1
    assert backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol)).returncode == 0


@needs_bash
@needs_flock
def test_the_lock_is_released_when_a_run_fails(machine, backup_env, tmp_path):
    _up(machine)
    archive = tmp_path / "kaputt.tar.gz"
    archive.write_bytes(b"kein gzip")
    assert backup_env("restore.sh", str(archive), stdin="y\n").returncode == 1
    assert backup_env("backup.sh", str(tmp_path / "ziel"), STUB_TAR_EMPTY="1").returncode == 1
    out = tmp_path / "ziel2"
    assert backup_env("backup.sh", str(out)).returncode == 0 and len(_backups_in(out)) == 1


@needs_bash
@needs_flock
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh", "restore.ndbak"])
@pytest.mark.parametrize("planted", ["link-ins-leere", "pipe"])
def test_a_link_or_pipe_in_place_of_the_lock_file_is_never_followed(machine, backup_env, tmp_path, script, planted):
    # Wer im deploy-Ordner schreiben darf, legte vorab einen Link unter dem Namen der Sperrdatei ab: als root legte `: >>` die
    # Datei am Ziel an und setzte sie auf 0644 (etwa /etc/nologin), eine Pipe liess das Skript (z. B. aus Cron) ewig warten.
    _up(machine)
    lock = _lock_path(tmp_path)
    lock.parent.mkdir(exist_ok=True)
    target = tmp_path / "fremd" / "nologin"
    target.parent.mkdir()
    if planted == "pipe":
        os.mkfifo(target)
    lock.symlink_to(target)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    if script == "backup.sh":
        result = backup_env("backup.sh", str(tmp_path / "sicherungen"))
    else:
        source = archive if script == "restore.sh" else _ndbak_file(tmp_path)
        result = backup_env("restore.sh", str(source), stdin="y\n")
    assert result.returncode == 1 and "keine gewoehnliche Datei" in result.stderr and "rm " in result.stderr, result.stderr
    assert machine.calls == [], "nichts angehalten, nichts gestartet"
    assert lock.is_symlink() and (target.is_fifo() if planted == "pipe" else not target.exists()), "dem Link nie gefolgt"


@needs_bash
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh", "restore.ndbak"])
def test_without_flock_the_scripts_warn_and_carry_on_without_a_lock(machine, backup_env, tmp_path, script):
    # PATH ohne `flock` (aber mit allem anderen, was die Skripte brauchen).
    _up(machine)
    tools = tmp_path / "ohne-flock"
    tools.mkdir()
    for name in ("bash", "sh", "dirname", "mktemp", "tar", "date", "id", "chmod", "chown", "rm", "cat", "mv", "ls", "stat", "wc", "env",
                 "sync", "find", "mkdir", "gzip", "cp", "basename", "head", "tr", "sleep", "rmdir", "touch", "python3", "setfacl"):
        real = shutil.which(name)
        if real:
            (tools / name).symlink_to(real)
    assert not (tools / "flock").exists()
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive)
    args = {"backup.sh": (str(tmp_path / "ziel"),), "restore.sh": (str(archive),), "restore.ndbak": (str(_ndbak_file(tmp_path)),)}[script]
    env_path = f"{machine.bin}{os.pathsep}{tools}"
    result = backup_env(script.replace(".ndbak", ".sh"), *args, stdin="n\n" if script == "restore.ndbak" else "y\n", PATH=env_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "flock" in result.stderr and "ohne Sperre" in result.stderr
    assert not _lock_path(tmp_path).exists()


@needs_bash
@needs_flock
def test_the_lock_never_reaches_docker(machine, backup_env, tmp_path):
    # Ein haengender Hilfsprozess (etwa ein Docker-Aufruf, dessen Skript abgebrochen wurde) soll die Sperre nicht ueber das Ende des
    # Skripts hinaus halten: Deskriptor 9 bleibt allen Docker-Aufrufen verschlossen, in allen Zweigen.
    _up(machine)
    vol = _volume(tmp_path)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive, NEW_DATA)
    assert backup_env("backup.sh", str(tmp_path / "ziel")).returncode == 0
    assert backup_env("restore.sh", str(archive), stdin="y\n", STUB_VOLUME=str(vol)).returncode == 0
    assert backup_env("restore.sh", str(_ndbak_file(tmp_path)), stdin="y\n").returncode == 0
    assert Path(str(machine.state_file) + ".ndbak").exists() and "compose -p deploy restart nodvard-deck" in machine.calls, "auch der Neustart"
    assert not Path(str(machine.state_file) + ".fd9").exists(), Path(str(machine.state_file) + ".fd9").read_text(encoding="utf-8")


@needs_bash
@needs_flock
def test_the_lock_is_held_for_the_whole_run(machine, backup_env, tmp_path):
    # Gegenprobe zum Test davor: Waehrend des Laufs ist die Sperre fuer jeden anderen belegt (ein Hilfsprogramm des Skripts
    # versucht es selbst).
    _up(machine)
    out = tmp_path / "ziel"
    holder = tmp_path / "haelt-fest"
    _wrap(machine, "date", f'flock -n -E 200 "{_lock_path(tmp_path)}" true; echo $? >> "{holder}"')
    assert backup_env("backup.sh", str(out)).returncode == 0
    assert set(holder.read_text(encoding="utf-8").split()) == {"200"}, "waehrend des Laufs war die Sperre belegt"


@needs_bash
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
def test_sudo_hands_the_lock_file_and_the_log_to_the_sudo_user(machine, backup_env, tmp_path, script):
    # Als root (per sudo) angelegt, gehoerten Sperrdatei und Protokoll root: spaetere Laeufe ohne sudo schrieben still kein Protokoll.
    _up(machine)
    _fake_uid(machine)
    _wrap(machine, "chown", '''
echo "$*" >> "$STUB_STATE.chown"
if [[ "${!#}" == /proc/*/fd/* && "${!#}" -ef "$STUB_LOCK_PATH" ]]; then
  echo "${@: -2:1}" >> "$STUB_STATE.lock-owner"
fi''')
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive)
    args = (str(tmp_path / "ziel"),) if script == "backup.sh" else (str(archive),)
    result = backup_env(script, *args, stdin="y\n", STUB_ID_U="0", SUDO_UID="12345", SUDO_GID="23456",
                        STUB_LOCK_PATH=str(_lock_path(tmp_path)))
    assert result.returncode == 0, result.stdout + result.stderr
    chowns = Path(str(machine.state_file) + ".chown").read_text(encoding="utf-8").splitlines()
    if script == "restore.sh":
        assert f"-h 12345:23456 {_lock_path(tmp_path)}" in chowns, chowns
        assert f"-h 12345:23456 {tmp_path / 'logs' / 'restore.log'}" in chowns, chowns
    else:
        assert Path(str(machine.state_file) + ".lock-owner").read_text(encoding="utf-8").splitlines() == ["12345:23456"]
    # Ohne sudo (SUDO_UID fehlt) wird an den beiden Dateien nichts umgehaengt.
    chown_log = Path(str(machine.state_file) + ".chown")
    chown_log.unlink()
    plain = backup_env(script, *args, stdin="y\n", STUB_ID_U="0", STUB_LOCK_PATH=str(_lock_path(tmp_path)))
    assert plain.returncode == 0
    left = chown_log.read_text(encoding="utf-8").splitlines() if chown_log.exists() else []
    assert not [c for c in left if str(_lock_path(tmp_path)) in c or "restore.log" in c or "/fd/9" in c], left


@needs_bash
@needs_root
@pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
def test_started_with_sudo_the_lock_file_and_the_log_belong_to_the_sudo_user(machine, backup_env, tmp_path, script):
    _up(machine)
    archive = tmp_path / "neu.tar.gz"
    _write_archive(archive)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "restore.log").write_text("alt\n", encoding="utf-8")  # von einem fruehren Lauf als root
    args = (str(tmp_path / "ziel"),) if script == "backup.sh" else (str(archive),)
    result = backup_env(script, *args, stdin="y\n", SUDO_UID="12345", SUDO_GID="23456")
    assert result.returncode == 0, result.stdout + result.stderr
    lock = _lock_path(tmp_path)
    assert (lock.stat().st_uid, lock.stat().st_gid) == (12345, 23456) and stat.S_IMODE(lock.stat().st_mode) == 0o644
    if script == "restore.sh":
        log = logs / "restore.log"
        assert (log.stat().st_uid, log.stat().st_gid) == (12345, 23456) and log.read_text(encoding="utf-8").startswith("alt\n")


@needs_bash
@needs_root
@needs_flock
@pytest.mark.skipif(shutil.which("setpriv") is None, reason="braucht setpriv (util-linux), um als gewoehnlicher Benutzer zu laufen")
def test_a_user_can_run_while_the_lock_file_belongs_to_root_and_is_still_kept_out_by_a_held_lock(machine, backup_env, tmp_path):
    # Die Sperrdatei gehoert root (angelegt von einem Lauf als root, z. B. aus der root-Crontab): ein Lauf als gewoehnlicher
    # Benutzer oeffnet sie nur lesend und kann trotzdem sperren. Die Skripte laufen aus einer Kopie im Temp-Ordner.
    import shlex

    _up(machine)
    uid = 65534
    # Der Benutzer muss durch die Temp-Ordner kommen und die Attrappen-Dateien schreiben duerfen.
    folder = tmp_path
    while folder != folder.parent:
        if not folder.stat().st_mode & 0o001:
            folder.chmod(folder.stat().st_mode | 0o001)
        folder = folder.parent
    tmp_path.chmod(0o777)
    machine.state_file.chmod(0o666)
    for stub in machine.bin.iterdir():
        stub.chmod(0o755)
    script = _script_copy(tmp_path, "backup.sh")
    script.parent.chmod(0o755)
    lock = _lock_path(tmp_path)
    lock.write_text("", encoding="utf-8")
    lock.chmod(0o644)
    os.chown(lock, 0, 0)
    out = tmp_path / "ziel"
    out.mkdir()
    out.chmod(0o777)

    def as_user() -> subprocess.CompletedProcess:
        return subprocess.run(
            ["setpriv", f"--reuid={uid}", f"--regid={uid}", "--clear-groups", "bash", str(script), str(out)],
            env=machine.env(), capture_output=True, text=True, timeout=60, check=False,
        )

    with _HeldLock(tmp_path):
        busy = as_user()
    assert busy.returncode == 4 and BUSY in busy.stderr, (busy.stdout, busy.stderr)
    assert machine.calls == []
    free = as_user()
    assert free.returncode == 0, shlex.join(free.args) + free.stdout + free.stderr
    # Ohne Sicherungsschluessel warnt backup.sh zweimal vor der unverschluesselten Datei, sonst darf nichts warnen.
    assert free.stderr.count("WARNUNG") == free.stderr.count("NICHT verschluesselt") == 2, free.stderr
    assert (lock.stat().st_uid, stat.S_IMODE(lock.stat().st_mode)) == (0, 0o644)
    (archive,) = _backups_in(out)
    assert archive.stat().st_uid == uid


# ---------------------------------------------------------------------------
# restore.sh mit *.ndbak: der Container braucht einen Pfad -> Kopie mit passenden Rechten, danach weg
# ---------------------------------------------------------------------------
def _ndbak_run(machine: Machine, backup_env, tmp_path: Path, **kwargs):
    """restore.sh mit einer .ndbak in einem Ordner, den der Container nicht betreten darf. Gibt (Ergebnis, Quelle, Scratch-Ordner) zurueck."""
    folder = tmp_path / "nur-fuer-root"
    folder.mkdir()
    folder.chmod(0o700)
    source = folder / "nodvard-deck-sicherung-20261001-023000.ndbak"
    source.write_bytes(os.urandom(2048))
    source.chmod(0o600)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    result = backup_env("restore.sh", str(source), stdin="n\n", TMPDIR=str(scratch), STUB_ROOT_OWNED_DIR=str(folder), **kwargs)
    return result, source, scratch


def _ndbak_info(machine: Machine, source: Path, scratch: Path) -> dict:
    """Was der Container unter /backup gesehen hat; prueft nebenbei, was fuer jeden Zweig gilt."""
    import hashlib

    (info,) = json.loads(Path(str(machine.state_file) + ".ndbak").read_text(encoding="utf-8"))
    assert info["dst"] == "/backup" and info["arg"] == f"/backup/{source.name}"
    assert Path(info["src"]).parent == scratch and info["src"] != str(source.parent), "nicht der Originalordner, sondern eine Kopie"
    assert info["files"][source.name]["sha"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert list(scratch.iterdir()) == [], "die Kopie ist wieder geloescht"
    assert source.exists(), "das Original bleibt"
    assert not any(c.startswith(("stop", "compose -p deploy stop")) for c in machine.calls), "die .ndbak-Vormerkung stoppt nichts"
    return info


def _record_setfacl(machine: Machine, rc: int = 0) -> Path:
    _executable(machine.bin / "setfacl", f'#!/usr/bin/env bash\necho "$*" >> "$STUB_STATE.setfacl"\nexit {rc}\n')
    return Path(str(machine.state_file) + ".setfacl")


@needs_bash
@needs_root
def test_restore_ndbak_as_root_gives_the_copy_to_1000_and_keeps_the_folder_root_owned(machine, backup_env, tmp_path):
    # Der Ordner gehoert nie 1000 (sonst koennte 1000 zwischen dem Kopieren und dem Setzen der Rechte die Datei gegen
    # einen Link tauschen, den root dann umhaengt): die Datei gehoert 1000, der Ordner bleibt root und wird erst danach geoeffnet.
    _up(machine)
    result, source, scratch = _ndbak_run(machine, backup_env, tmp_path, from_copy=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Vorgemerkt" in result.stdout
    info = _ndbak_info(machine, source, scratch)
    assert (info["dir_uid"], info["dir_mode"]) == (0, 0o711)
    assert (info["files"][source.name]["uid"], info["files"][source.name]["mode"]) == (1000, 0o600)


@needs_bash
def test_restore_ndbak_as_user_1000_keeps_everything_private_and_needs_no_acl(machine, backup_env, tmp_path):
    _up(machine)
    _fake_uid(machine)
    setfacl_log = _record_setfacl(machine)
    result, source, scratch = _ndbak_run(machine, backup_env, tmp_path, STUB_ID_U="1000")
    assert result.returncode == 0, result.stdout + result.stderr
    info = _ndbak_info(machine, source, scratch)
    assert (info["dir_mode"], info["files"][source.name]["mode"]) == (0o700, 0o600)
    assert not setfacl_log.exists()


@needs_bash
def test_restore_ndbak_as_another_user_opens_only_that_folder_and_file_for_1000(machine, backup_env, tmp_path):
    # Nicht root, nicht 1000: kein 0644/0711 mehr (die Kopie waere fuer alle lokalen Benutzer lesbar), sondern ein ACL-Eintrag
    # nur fuer 1000 auf genau diesen Ordner und diese Datei.
    _up(machine)
    _fake_uid(machine)
    setfacl_log = _record_setfacl(machine)
    result, source, scratch = _ndbak_run(machine, backup_env, tmp_path, STUB_ID_U="1001")
    assert result.returncode == 0, result.stdout + result.stderr
    info = _ndbak_info(machine, source, scratch)
    assert (info["dir_mode"], info["files"][source.name]["mode"]) == (0o700, 0o600), "fuer andere bleibt alles zu"
    assert setfacl_log.read_text(encoding="utf-8").splitlines() == [
        f"-m u:1000:x {info['src']}",
        f"-m u:1000:r {info['src']}/{source.name}",
    ]


@needs_bash
def test_restore_ndbak_as_another_user_without_working_acl_asks_for_sudo_and_leaves_no_copy(machine, backup_env, tmp_path):
    _up(machine)
    _fake_uid(machine)
    setfacl_log = _record_setfacl(machine, rc=1)
    result, _source, scratch = _ndbak_run(machine, backup_env, tmp_path, STUB_ID_U="1001")
    assert result.returncode != 0 and "FEHLER" in result.stderr and "sudo" in result.stderr and "setfacl" in result.stderr
    assert not _run_calls(machine), "der Container wurde gar nicht erst gestartet"
    assert list(scratch.iterdir()) == [], "auch die abgebrochene Kopie ist weg"
    assert len(setfacl_log.read_text(encoding="utf-8").splitlines()) == 1, "nach dem ersten Fehler kein zweiter Versuch"


@needs_bash
def test_restore_ndbak_removes_the_copy_also_when_the_check_fails(machine, backup_env, tmp_path):
    _up(machine)
    _fake_uid(machine)
    source = tmp_path / "falsches-passwort.ndbak"
    source.write_bytes(b"verschluesselt")
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    result = backup_env("restore.sh", str(source), stdin="n\n", TMPDIR=str(scratch), STUB_NDBAK_FAILS="1", STUB_ID_U="1000")
    assert result.returncode != 0
    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# Die Notseite (nodvard_deck.rescue): Health 503 `{"status":"rescue"}` -- nie "ok", also Rollback
# ---------------------------------------------------------------------------
def _health_calls(machine: Machine) -> int:
    path = Path(str(machine.state_file) + ".curl")
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.endswith("/api/v1/health")) if path.exists() else 0


@needs_bash
def test_deploy_pi_a_new_image_that_ends_in_the_rescue_page_is_rolled_back_without_waiting_the_full_time(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    started = time.time()
    result = deploy_run(STUB_RESCUE=NEW, HEALTH_TIMEOUT_S="240")
    assert result.returncode != 0
    assert "DEPLOY-OK" not in result.stdout and "DEPLOY-FAIL" in result.stderr
    assert "Notseite" in result.stdout + result.stderr, "benennt die Ursache"
    assert "Rollback ausgefuehrt" in result.stderr and "ROLLBACK-FAIL" not in result.stderr
    assert machine.containers == _old_running(), "zurück auf den alten Stand"
    assert time.time() - started < 60, "die Notseite startet nie von selbst neu: die vollen 240 s abzuwarten waere sinnlos"
    assert 2 <= _health_calls(machine) <= 6


@needs_bash
def test_deploy_pi_the_rescue_page_is_never_mistaken_for_a_healthy_dashboard(machine, deploy_run):
    # Auch wenn nur ein Teil des Musters passt: "status" ohne "ok" ist nie gesund.
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_RESCUE=NEW, HEALTH_TIMEOUT_S="10")
    assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout
    # "healthy" steht genau einmal da: fuer den alten Stand NACH dem Rollback, nie fuer den neuen.
    assert result.stdout.count("healthy nach") == 1
    assert result.stdout.index("Notseite erkannt") < result.stdout.index("healthy nach")


@needs_bash
def test_deploy_pi_when_the_old_image_shows_the_rescue_page_after_the_rollback_the_hint_says_what_to_do(machine, deploy_run):
    # Das neue Image startet nicht; das alte findet nach dem Rollback Daten, die ihm zu neu sind: Notseite.
    _deploy_state(machine, deploy_run, new=BAD)
    result = deploy_run(STUB_RESCUE_AFTER_ROLLBACK="1", ROLLBACK_HEALTH_TIMEOUT_S="10")
    assert result.returncode != 0 and "ROLLBACK-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "Notfallmodus" in result.stderr and "Notfallcode" in result.stderr
    assert "Rollback ausgefuehrt" not in result.stderr


@needs_bash
def test_deploy_pi_a_dashboard_that_is_already_in_the_rescue_page_can_be_deployed_over(machine, deploy_run):
    # Der Zustand VOR dem Deploy ist die Notseite (kaputtes Update, jetzt kommt das Reparatur-Image): das darf der Weg raus sein.
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_RESCUE=OLD)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEPLOY-OK" in result.stdout


@needs_bash
def test_pi_switch_precheck_and_bootstrap_report_the_rescue_page_as_an_http_status_not_as_set_up(machine):
    machine.set(images={"nodvard-deck:latest": NEW}, containers={NEW_C: _running(NEW, volume=VOL)})
    result = machine.switch("bootstrap", "1", STUB_RESCUE=NEW)
    assert result.stdout.strip() == "http=503", "503 mit Notfallmodus ist nie 'needed=false'"


# ---------------------------------------------------------------------------
# Erweiterungen vor und nach dem Umschalten vergleichen: die Zeile "Erweiterungen geladen: <Kennungen>"
# (backend/src/nodvard_deck/services/extensions.py, `_announce_loaded`) im Protokoll des Dashboards
# ---------------------------------------------------------------------------
LOADED_LINE = "Erweiterungen geladen: "
FAST_LOADED = {"LOADED_POLL_SLEEP_S": "0", "LOADED_WAIT_S": "2"}
DROP_ON_PURPOSE_HINT = "Bewusst entfallene Module beim Deploy mit EXPECTED_REMOVED_EXTENSIONS angeben."


def _logs(by_image: dict[str, str]) -> dict[str, str]:
    """Protokolltext je Image des Containers (siehe `STUB_LOGS` in der docker-Attrappe)."""
    return {"STUB_LOGS": json.dumps(by_image)}


def _same(line: str) -> dict[str, str]:
    return _logs({OLD: line, NEW: line})


def _ssh_commands(machine: Machine) -> list[str]:
    path = Path(str(machine.state_file) + ".ssh")
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _log_reads(machine: Machine, container: str) -> list[int]:
    """Stellen in den docker-Aufrufen, an denen das ganze Protokoll eines Containers gelesen wurde."""
    return [i for i, call in enumerate(machine.calls) if call == f"logs {container}"]


def test_pi_switch_looks_for_exactly_the_text_the_service_writes():
    # Der Text steht an zwei Stellen: im Dienst (er schreibt die Zeile) und hier im Skript (es sucht sie).
    from nodvard_deck.services.extensions import LOADED_LINE_NONE, LOADED_LINE_PREFIX

    assert LOADED_LINE_PREFIX == LOADED_LINE
    script = SWITCH.read_text(encoding="utf-8")
    assert f"LOADED_MARKER='{LOADED_LINE_PREFIX}'" in script
    assert LOADED_LINE_NONE == "(keine)" and "\\(keine\\)" in script, "die Marke fuer 'keine' steht im Skript"


# -- pi_switch.sh loaded -----------------------------------------------------------------------------------------------
@needs_bash
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"{LOADED_LINE}a-ext,b-ext\n", "list=a-ext,b-ext"),
        (f"2026-10-03T10:00:00.123456789Z {LOADED_LINE}a-ext,b-ext\n", "list=a-ext,b-ext"),
        (f"\x1b[32mINFO\x1b[0m  {LOADED_LINE}a-ext,b-ext\x1b[0m\n", "list=a-ext,b-ext"),
        (f"{LOADED_LINE}a-ext,b-ext\r\n", "list=a-ext,b-ext"),
        (f'{{"message": "{LOADED_LINE}a-ext,b-ext", "level": "INFO"}}\n', "list=a-ext,b-ext"),
        (f"{LOADED_LINE}a-ext  (2 Stueck)\n", "list=a-ext"),
        (f"{LOADED_LINE}(keine)\n", "list="),
        # Ein Neustart schreibt eine neue Zeile: die letzte zaehlt, auch wenn sie "keine" sagt oder unlesbar ist.
        (f"{LOADED_LINE}a-ext\nINFO: Application startup complete\n{LOADED_LINE}b-ext,c-ext\nINFO: 127.0.0.1 GET /\n", "list=b-ext,c-ext"),
        (f"{LOADED_LINE}a-ext\n{LOADED_LINE}(keine)\n", "list="),
        (f"{LOADED_LINE}a-ext\n{LOADED_LINE}kaputt!\n", "invalid"),
        ("INFO: Application startup complete\n", "none"),
        ("", "none"),
        (f"{LOADED_LINE}a-ext,B-ext\n", "invalid"),
        (f"{LOADED_LINE}a-ext,\n", "invalid"),
        (f"{LOADED_LINE},a-ext\n", "invalid"),
        (f"{LOADED_LINE}a-ext,,b-ext\n", "invalid"),
        (f"{LOADED_LINE}ä-ext\n", "invalid"),
        (f"{LOADED_LINE}a;b\n", "invalid"),
        (f"{LOADED_LINE}a_b\n", "invalid"),
        (f"{LOADED_LINE}1-ext\n", "invalid"),
        (f"{LOADED_LINE}\n", "invalid"),
        # Die Zeile steht weit vorn in einem langen Protokoll (jede Anfrage steht auch darin) und neben Binaermuell.
        (f"\x00binaer\x00\n{LOADED_LINE}a-ext\n" + "INFO: 127.0.0.1 - GET /api/v1/health 200\n" * 2000, "list=a-ext"),
    ],
    ids=[
        "einfach", "zeitstempel", "farbcodes", "crlf", "json", "text-dahinter", "keine", "letzte-zaehlt", "letzte-keine-zaehlt",
        "letzte-unlesbar-zaehlt", "keine-zeile", "leeres-protokoll", "grossbuchstabe", "komma-am-ende", "komma-am-anfang",
        "zwei-kommas", "umlaut", "semikolon", "unterstrich", "ziffer-am-anfang", "leere-liste", "langes-protokoll",
    ],
)
def test_pi_switch_loaded_reads_the_last_line_of_the_log_of_the_running_dashboard(machine, text, expected):
    machine.set(images={}, containers=_old_running())
    result = machine.switch("loaded", **_logs({OLD: text}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == expected


@needs_bash
@pytest.mark.parametrize(
    ("line", "extended"),
    [
        ("backups (entfallen=old-ext)", "list=backups|removed=old-ext"),
        ("(keine) (entfallen=old-ext)", "list=|removed=old-ext"),
        ("backups (entfallen=old-ext,)", "list=backups"),
    ],
)
def test_pi_switch_loaded_returns_removals_only_on_request(machine, line, extended):
    machine.set(images={}, containers=_old_running())
    logs = _logs({OLD: f"{LOADED_LINE}{line}\n"})
    assert machine.switch("loaded", **logs).stdout.strip() == extended.partition("|")[0]
    assert machine.switch("loaded", "0", "removed", **logs).stdout.strip() == extended


@needs_bash
@pytest.mark.parametrize("ids", [["shield", "backups", "network", "service-matrix"], []], ids=["mehrere", "keine"])
def test_pi_switch_loaded_reads_what_the_service_really_writes(machine, capsys, ids):
    # Nicht nachgebaut: die echte Funktion des Dienstes schreibt die Zeile, das Skript liest sie.
    from types import SimpleNamespace

    from nodvard_deck.services.extensions import _announce_loaded

    loaded = {i: SimpleNamespace(store_id=i, manifest=SimpleNamespace(id=i)) for i in ids}
    runtime = SimpleNamespace(loaded=loaded, canonical=lambda i: i, is_stale_twin=lambda i: False)
    _announce_loaded(runtime, [SimpleNamespace(id=i, state="enabled") for i in ids])
    written = capsys.readouterr().out
    assert written.startswith(LOADED_LINE) and written.count("\n") == 1
    machine.set(images={}, containers=_old_running())
    result = machine.switch("loaded", **_logs({OLD: "INFO: Start\n" + written + "INFO: fertig\n"}))
    assert result.stdout.strip() == "list=" + ",".join(sorted(ids))


@needs_bash
def test_pi_switch_loaded_only_compares_and_never_runs_what_the_log_says(machine, tmp_path):
    pwned = tmp_path / "pwned"
    machine.set(images={}, containers=_old_running())
    text = f"{LOADED_LINE}$(touch {pwned}),`touch {pwned}`,a-ext\n{LOADED_LINE}a-ext;touch {pwned}\n"
    result = machine.switch("loaded", **_logs({OLD: text}))
    assert result.stdout.strip() == "invalid"
    assert not pwned.exists()


@needs_bash
def test_pi_switch_loaded_says_none_when_no_dashboard_runs(machine):
    machine.set(images={}, containers={NEW_C: {"image": OLD, "running": False, "volume": VOL}})
    result = machine.switch("loaded", **_same(f"{LOADED_LINE}a-ext\n"))
    assert result.returncode == 0 and result.stdout.strip() == "none"
    assert _log_reads(machine, NEW_C) == [], "ein gestoppter Container wird nicht gelesen"


@needs_bash
def test_pi_switch_loaded_needs_docker_and_a_number_of_seconds(machine):
    machine.set(images={}, containers=_old_running())
    assert machine.switch("loaded", STUB_DOCKER_DOWN="1").returncode == 3
    bad = machine.switch("loaded", "bald")
    assert bad.returncode == 2 and "Nutzung" in bad.stderr


@needs_bash
def test_pi_switch_loaded_waits_for_a_line_that_the_docker_log_shows_late(machine):
    machine.set(images={}, containers={NEW_C: _running(NEW, volume=VOL)})
    result = machine.switch("loaded", "30", LOADED_POLL_SLEEP_S="0", STUB_LOG_LATE=f"{NEW}:3", **_logs({NEW: f"{LOADED_LINE}a-ext\n"}))
    assert result.returncode == 0 and result.stdout.strip() == "list=a-ext"
    assert len(_log_reads(machine, NEW_C)) == 4, "drei Versuche ohne Zeile, der vierte findet sie"


@needs_bash
def test_pi_switch_loaded_gives_up_after_the_time_and_says_none(machine):
    # 3 s statt 1 s: Bash zaehlt `SECONDS` nur ganzzahlig. Mit 1 s blieb je nach Sekundenbruchteil beim Start
    # fast keine Wartezeit, und unter Last kam es nur zu einem Leseversuch (Test wackelte in der vollen Testreihe).
    machine.set(images={}, containers={NEW_C: _running(NEW, volume=VOL)})
    result = machine.switch(
        "loaded", "3", LOADED_POLL_SLEEP_S="0.2", STUB_LOG_LATE=f"{NEW}:100000", **_logs({NEW: f"{LOADED_LINE}a-ext\n"}),
    )
    assert result.returncode == 0 and result.stdout.strip() == "none"
    assert len(_log_reads(machine, NEW_C)) >= 2, "es wurde wiederholt"


@needs_bash
def test_pi_switch_loaded_without_a_wait_time_tries_once(machine):
    machine.set(images={}, containers={NEW_C: _running(NEW, volume=VOL)})
    result = machine.switch("loaded", STUB_LOG_LATE=f"{NEW}:100000", **_logs({NEW: f"{LOADED_LINE}a-ext\n"}))
    assert result.stdout.strip() == "none"
    assert len(_log_reads(machine, NEW_C)) == 1


@needs_bash
def test_pi_switch_loaded_does_not_wait_for_an_unreadable_line(machine):
    # "invalid" ist schon eine Antwort: das Warten wuerde sie nicht besser machen.
    machine.set(images={}, containers={NEW_C: _running(NEW, volume=VOL)})
    result = machine.switch("loaded", "30", **_logs({NEW: f"{LOADED_LINE}kaputt!\n"}))
    assert result.stdout.strip() == "invalid"
    assert len(_log_reads(machine, NEW_C)) == 1


# -- scripts/deploy_pi.sh: alter gegen neuer Stand ---------------------------------------------------------------------
@needs_bash
def test_deploy_pi_same_extensions_before_and_after_is_fine(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_same(f"{LOADED_LINE}backups,shield\n"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Vorher geladene Erweiterungen: backups,shield" in result.stdout
    assert "Erweiterungen ok" in result.stdout and "DEPLOY-OK" in result.stdout
    # Der alte Stand wird gelesen, BEVOR umgeschaltet wird.
    calls = machine.calls
    assert calls.index(f"logs {NEW_C}") < calls.index("compose -p deploy up -d --no-build")


@needs_bash
def test_deploy_pi_new_extensions_and_another_order_are_fine(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}b-ext,a-ext\n", NEW: f"{LOADED_LINE}a-ext,b-ext,c-ext\n"}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEPLOY-OK" in result.stdout


@needs_bash
@pytest.mark.parametrize("pending", ["shield", "shield-beta"])
def test_deploy_pi_only_accepts_missing_extensions_with_pending_permissions(machine, deploy_run, pending):
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({
        OLD: f"{LOADED_LINE}backups,shield\n",
        NEW: f"{LOADED_LINE}backups | Berechtigungen offen: {pending}\n",
    }))
    if pending == "shield":
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Berechtigungen bestätigen: shield" in result.stdout
        assert "DEPLOY-OK" in result.stdout
    else:
        assert result.returncode != 0
        assert "Rollback ausgefuehrt" in result.stderr
        assert machine.containers == _old_running()


@needs_bash
@pytest.mark.parametrize(
    ("retired", "allowed", "success"),
    [
        ("old-ext", "old-ext", True),
        ("old-ext", "", False),
        ("old-ext", "other-ext", False),
        ("other-ext", "old-ext", False),
        ("", "old-ext", False),
    ],
)
def test_deploy_pi_only_accepts_declared_and_confirmed_removals(machine, deploy_run, retired, allowed, success):
    _deploy_state(machine, deploy_run)
    line = f"{LOADED_LINE}backups" + (f" (entfallen={retired})" if retired else "")
    result = deploy_run(
        EXPECTED_REMOVED_EXTENSIONS=allowed,
        **_logs({OLD: f"{LOADED_LINE}backups,old-ext\n", NEW: f"{line}\n"}),
    )
    if success:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Erwartet entfallene Erweiterungen: old-ext" in result.stdout
        assert "DEPLOY-OK" in result.stdout
    else:
        assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout
        assert "jetzt nicht mehr: old-ext" in result.stderr
        assert machine.containers == _old_running()


@needs_bash
def test_deploy_pi_a_missing_extension_fails_and_rolls_back(machine, deploy_run):
    # Der Fall, den die Pruefung abfangen soll: Der neue Stand ist gesund, die Daten sind da, kein Traceback --
    # aber eine Erweiterung, die vorher lief, wird nicht mehr geladen.
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}backups,shield\n", NEW: f"{LOADED_LINE}backups\n"}))
    assert result.returncode != 0
    assert "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "shield" in result.stderr and "Erweiterungen" in result.stderr
    assert DROP_ON_PURPOSE_HINT in result.stderr
    assert "Rollback ausgefuehrt" in result.stderr and "ROLLBACK-FAIL" not in result.stderr
    assert machine.containers == _old_running(), "zurück auf den alten Stand"
    assert "CLEANUP-OK" not in result.stdout, "aufgeräumt wird erst nach bestandener Prüfung"


@needs_bash
@pytest.mark.parametrize(
    ("old", "new", "missing"),
    [
        ("ext", "ext-two", "ext"),  # eine Kennung ist der Anfang einer anderen: nicht mit ihr verwechseln
        ("ext,ext-two", "ext-two,ext-three", "ext"),
        ("net,network", "network", "net"),
        ("a-ext,b-ext,c-ext", "(keine)", "a-ext,b-ext,c-ext"),
    ],
    ids=["praefix", "praefix-in-liste", "net-network", "alle-fehlen"],
)
def test_deploy_pi_compares_whole_ids_not_parts_of_them(machine, deploy_run, old, new, missing):
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}{old}\n", NEW: f"{LOADED_LINE}{new}\n"}))
    assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout
    assert f"jetzt nicht mehr: {missing} " in result.stderr
    assert "Rollback ausgefuehrt" in result.stderr


@needs_bash
def test_deploy_pi_follow_up_deploy_reads_the_old_state_from_the_container_with_the_same_name(machine, deploy_run):
    # Folge-Deploy: Der laufende Container heisst schon so wie der neue; sein Protokoll ist weg, sobald er ersetzt ist.
    machine.set(
        images={"nodvard-deck:latest": MID, "nodvard-deck:previous": OLDER, deploy_run.local_tag: NEW},
        containers={NEW_C: _running(MID, volume=VOL)},
    )
    result = deploy_run(**_logs({MID: f"{LOADED_LINE}a-ext,b-ext\n", NEW: f"{LOADED_LINE}a-ext\n"}))
    assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout
    assert "jetzt nicht mehr: b-ext" in result.stderr and "Rollback ausgefuehrt" in result.stderr
    assert machine.containers[NEW_C]["image"] == MID, "zurueck auf den alten Stand"
    calls = machine.calls
    assert _log_reads(machine, NEW_C)[0] < calls.index("compose -p deploy up -d --no-build")


@needs_bash
def test_deploy_pi_an_extension_switched_off_since_the_start_is_not_missed(machine, deploy_run):
    # Seit dem Start ausgeschaltet: Der Dienst schreibt dabei eine neue Zeile, die letzte zaehlt. Der neue Stand laedt die
    # Erweiterung richtigerweise nicht, das ist kein Fehler.
    _deploy_state(machine, deploy_run)
    old_log = f"{LOADED_LINE}a-ext,b-ext\nINFO: 127.0.0.1 - POST /api/v1/extensions/b-ext/disable 200\n{LOADED_LINE}a-ext\n"
    result = deploy_run(**_logs({OLD: old_log, NEW: f"{LOADED_LINE}a-ext\n"}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Vorher geladene Erweiterungen: a-ext\n" in result.stdout and "DEPLOY-OK" in result.stdout


@needs_bash
def test_deploy_pi_an_old_state_without_the_line_only_gets_a_hint(machine, deploy_run):
    # Erster Lauf mit dieser Pruefung (oder die Zeile ist aus dem Docker-Protokoll herausgerollt): nichts zu vergleichen.
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: "INFO: Application startup complete\n", NEW: f"{LOADED_LINE}a-ext\n"}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'keine Zeile "Erweiterungen geladen"' in result.stdout and "nicht verglichen" in result.stdout
    assert "Erweiterungen ok" not in result.stdout and "DEPLOY-OK" in result.stdout
    assert len(_log_reads(machine, NEW_C)) == 1, "gelesen wird nur der alte Stand, ohne Vergleich nicht der neue"


@needs_bash
def test_deploy_pi_an_unreadable_line_of_the_old_state_only_gets_a_hint(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}kaputt!\n", NEW: f"{LOADED_LINE}a-ext\n"}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "nicht lesbar" in result.stdout and "DEPLOY-OK" in result.stdout


@needs_bash
def test_deploy_pi_when_nothing_was_loaded_before_there_is_nothing_to_compare(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}(keine)\n", NEW: f"{LOADED_LINE}a-ext\n"}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "keine Erweiterung geladen" in result.stdout and "DEPLOY-OK" in result.stdout


@needs_bash
def test_deploy_pi_fresh_machine_is_not_asked_for_extensions(machine, deploy_run):
    _deploy_state(machine, deploy_run, old=False)
    result = deploy_run(**_logs({NEW: f"{LOADED_LINE}a-ext\n"}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any("pi_switch.sh loaded" in c for c in _ssh_commands(machine))


@needs_bash
def test_deploy_pi_a_new_state_without_the_line_counts_as_missing_when_the_old_one_had_it(machine, deploy_run):
    # Gesund, Daten da -- aber der neue Stand meldet nicht, was er geladen hat. Der Vergleich ist unmoeglich, und so sieht
    # auch ein Stand aus, der seine Erweiterungen verloren hat: lieber zurueck als blind weiter.
    _deploy_state(machine, deploy_run)
    result = deploy_run(**FAST_LOADED, **_logs({OLD: f"{LOADED_LINE}a-ext\n", NEW: "INFO: Application startup complete\n"}))
    assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout
    assert "keine lesbare Zeile" in result.stderr and "Rollback ausgefuehrt" in result.stderr
    assert machine.containers == _old_running()


@needs_bash
def test_deploy_pi_a_line_that_shows_up_after_the_wait_time_counts_as_missing(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(LOADED_POLL_SLEEP_S="0", LOADED_WAIT_S="1", STUB_LOG_LATE=f"{NEW}:100000", **_same(f"{LOADED_LINE}a-ext\n"))
    assert result.returncode != 0 and "DEPLOY-OK" not in result.stdout
    assert "Rollback ausgefuehrt" in result.stderr


@needs_bash
def test_deploy_pi_waits_for_a_line_that_the_docker_log_shows_late(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(LOADED_POLL_SLEEP_S="0", LOADED_WAIT_S="20", STUB_LOG_LATE=f"{NEW}:3", **_same(f"{LOADED_LINE}a-ext\n"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Erweiterungen ok" in result.stdout
    assert len(_log_reads(machine, NEW_C)) >= 4


@needs_bash
@pytest.mark.parametrize(
    ("env", "low", "high"),
    [
        ({"HEALTH_TIMEOUT_S": "240"}, 30, 30),  # Standard: hoechstens 30 s
        ({"HEALTH_TIMEOUT_S": "100", "LOADED_WAIT_S": "7"}, 7, 7),  # einstellbar
        ({"HEALTH_TIMEOUT_S": "10", "LOADED_WAIT_S": "1000"}, 5, 10),  # nie ueber den Rest der Health-Wartezeit, mindestens 5 s
    ],
    ids=["standard", "eingestellt", "innerhalb-der-health-zeit"],
)
def test_deploy_pi_waits_for_the_line_within_the_health_window(machine, deploy_run, env, low, high):
    _deploy_state(machine, deploy_run)
    result = deploy_run(**env, **_same(f"{LOADED_LINE}a-ext\n"))
    assert result.returncode == 0, result.stdout + result.stderr
    waits = [
        int(m.group(1)) for c in _ssh_commands(machine)
        if (m := re.search(r"pi_switch\.sh loaded (\d+) --with-pending$", c))
    ]
    assert len(waits) == 1 and low <= waits[0] <= high, waits


@needs_bash
def test_deploy_pi_does_not_roll_back_a_missing_extension_once_the_new_version_has_migrated(machine, deploy_run):
    # Wie bei den anderen Pruefungen: Hat der neue Container die Datenbank schon umgebaut und war gestartet, wuerde das
    # alte Image die Daten ablehnen und nur die Notseite zeigen. Also kein automatischer Rollback, nur DEPLOY-FAIL.
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}a-ext,b-ext\n", NEW: f"{LOADED_LINE}a-ext\n"}), **MIGRATED_NOW)
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "KEIN automatischer Rollback" in result.stderr and "2026-10-02T03:00:02Z" in result.stderr
    assert "fehlen: b-ext" in result.stderr
    assert not _rolled_back(machine) and "Rollback ausgefuehrt" not in result.stderr
    assert machine.containers[NEW_C] == _running(NEW, volume=VOL), "nicht zurückgeschaltet"
    # Der Rat passt auch hier, wo nichts zurueckgeschaltet wird: Er verspricht keinen Rueckweg und keinen Neustart.
    assert DROP_ON_PURPOSE_HINT in result.stderr
    assert "Rueckweg tut" not in result.stderr and "neu starten" not in result.stderr


@needs_bash
def test_deploy_pi_a_missing_extension_with_an_unknown_migration_state_fails_without_an_automatic_rollback(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}a-ext,b-ext\n", NEW: f"{LOADED_LINE}a-ext\n"}), STUB_BOOTSTATE="")
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "Zustand unklar" in result.stderr and "KEIN automatischer Rollback" in result.stderr
    assert not _rolled_back(machine) and "Rollback ausgefuehrt" not in result.stderr


@needs_bash
def test_deploy_pi_a_missing_extension_is_rolled_back_when_the_old_version_can_take_the_data(machine, deploy_run):
    # Migration aelter als der Container: der neue Stand hat nichts umgebaut, das alte Image kann die Daten weiter lesen.
    _deploy_state(machine, deploy_run)
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}a-ext,b-ext\n", NEW: f"{LOADED_LINE}a-ext\n"}), STUB_BOOTSTATE=_bootstate("2026-09-01T10:00:00Z"))
    assert result.returncode != 0 and "Rollback ausgefuehrt" in result.stderr and "KEIN automatischer Rollback" not in result.stderr
    assert machine.containers == _old_running()


@needs_bash
def test_deploy_pi_a_dropped_connection_before_the_switch_changes_nothing(machine, deploy_run):
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_SSH_FAIL="pi_switch.sh loaded", **_same(f"{LOADED_LINE}a-ext\n"))
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "nichts veraendert" in result.stderr
    assert machine.containers == _old_running()
    assert not any(c.startswith(("tag", "stop", "start", "rm", "compose -p deploy up")) for c in machine.calls)


@needs_bash
def test_deploy_pi_a_dropped_connection_while_comparing_does_not_roll_back(machine, deploy_run):
    # ssh 255 heisst "Zustand unbekannt", nicht "neuer Stand kaputt".
    _deploy_state(machine, deploy_run)
    result = deploy_run(STUB_SSH_FAIL="pi_switch.sh loaded 7", LOADED_WAIT_S="7", HEALTH_TIMEOUT_S="100", **_same(f"{LOADED_LINE}a-ext\n"))
    assert result.returncode != 0 and "DEPLOY-FAIL" in result.stderr and "DEPLOY-OK" not in result.stdout
    assert "abgerissen" in result.stderr and "KEIN automatischer Rollback" in result.stderr
    assert not _rolled_back(machine) and "ROLLBACK" not in result.stderr
    assert machine.containers[NEW_C]["running"] is True


@needs_bash
@pytest.mark.parametrize(
    "forged",
    ["list=A-ext", "list=a-ext,", "list=a-ext;b", "list=a-ext,$(touch {pwned})", "list=a-ext list=b-ext", "ganz anders", "", "list =a-ext"],
    ids=["grossbuchstabe", "komma-am-ende", "semikolon", "befehl", "zwei-listen", "unsinn", "leer", "leerzeichen"],
)
def test_deploy_pi_treats_a_malformed_answer_from_the_other_side_as_unreadable(machine, deploy_run, tmp_path, forged):
    # Was durch die Leitung kommt, wird nur nach festem Muster gelesen: sonst gilt es als unlesbar, nie als Liste.
    pwned = tmp_path / "pwned"
    forged = forged.replace("{pwned}", str(pwned))
    # Vorher: unlesbar -> nur ein Hinweis, der Deploy laeuft weiter.
    _deploy_state(machine, deploy_run)
    before = deploy_run(STUB_SSH_FORGE=forged, STUB_SSH_FORGE_MATCH="pi_switch.sh loaded", **_same(f"{LOADED_LINE}a-ext\n"))
    assert before.returncode == 0, before.stdout + before.stderr
    assert "nicht lesbar" in before.stdout and "Erweiterungen ok" not in before.stdout
    assert not pwned.exists()
    # Nachher (die Antwort des Pi vor dem Umschalten ist echt): unlesbar gilt wie eine fehlende Zeile -> zurueck.
    _deploy_state(machine, deploy_run)
    after = deploy_run(
        STUB_SSH_FORGE=forged, STUB_SSH_FORGE_MATCH="pi_switch.sh loaded 7", LOADED_WAIT_S="7", HEALTH_TIMEOUT_S="100",
        **_same(f"{LOADED_LINE}a-ext\n"),
    )
    assert after.returncode != 0 and "DEPLOY-OK" not in after.stdout and "Rollback ausgefuehrt" in after.stderr
    assert "keine lesbare Zeile" in after.stderr and "Antwort: invalid" in after.stderr
    assert not pwned.exists()


@needs_bash
def test_deploy_pi_never_runs_or_prints_what_the_new_log_says(machine, deploy_run, tmp_path):
    # Eine Zeile mit Befehlszeichen ist unlesbar (also fehlt die Liste), sie wird nie ausgewertet oder ausgegeben.
    _deploy_state(machine, deploy_run)
    pwned = tmp_path / "pwned"
    result = deploy_run(**_logs({OLD: f"{LOADED_LINE}a-ext\n", NEW: f"{LOADED_LINE}a-ext,$(touch {pwned})\n"}), **FAST_LOADED)
    assert not pwned.exists()
    assert result.returncode != 0 and "Rollback ausgefuehrt" in result.stderr
    # Die Meldungen des Skripts selbst geben nichts davon weiter (das Protokoll des gescheiterten Containers zeigt der Rollback
    # unveraendert, wie bei jedem Fehler).
    own = [line for line in result.stderr.splitlines() if line.startswith("Erweiterungen:")]
    assert own and "keine lesbare Zeile" in own[0] and "Antwort: invalid" in own[0]
    assert not any("touch" in line for line in own)
