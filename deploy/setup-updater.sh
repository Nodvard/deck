#!/usr/bin/env bash
set -euo pipefail

# Alle absoluten Pfade in Docker-Aufrufen gehören zum Container, auch unter Git Bash.
export MSYS_NO_PATHCONV=1

usage() {
  echo "Aufruf: bash setup-updater.sh [Deck-Dienst] oder --deck-container NAME --updater-container NAME" >&2
  exit 2
}

service=
deck_container=
updater_container=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --deck-container)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [ -z "$deck_container" ] || usage
      deck_container="$2"
      shift 2
      ;;
    --updater-container)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [ -z "$updater_container" ] || usage
      updater_container="$2"
      shift 2
      ;;
    -*) usage ;;
    *)
      [ -z "$service" ] || usage
      service="$1"
      shift
      ;;
  esac
done

if [ -n "$deck_container" ] || [ -n "$updater_container" ]; then
  [ -n "$deck_container" ] && [ -n "$updater_container" ] && [ -z "$service" ] || usage
  deck_exec=(docker exec -i)
  deck_target="$deck_container"
  updater_exec=(docker exec -i --user 0:0 "$updater_container")
  updater_admin=(docker exec --user 0:0 "$updater_container")
  updater_hint="docker logs $updater_container"
else
  deck_exec=(docker compose exec -T)
  deck_target="${service:-nodvard-deck}"
  updater_exec=(docker compose exec -T --user 0:0 updater)
  updater_admin=(docker compose exec --user 0:0 updater)
  updater_hint="docker compose logs updater"
fi

if ! deck_user="$("${deck_exec[@]}" "$deck_target" sh -ec '
uid="$(id -u)"
gid="$(id -g)"
if [ "$uid" = 0 ]; then
    uid="$(id -u nodvard-deck 2>/dev/null || echo 1000)"
    gid="$(id -g nodvard-deck 2>/dev/null || echo 1000)"
fi
printf "%s:%s\n" "$uid" "$gid"
')" || [[ ! "$deck_user" =~ ^[0-9]+:[0-9]+$ ]]; then
  echo "Der Anwendungsbenutzer von Deck konnte nicht ermittelt werden. Prüfe den laufenden Deck-Container und seine Protokolle." >&2
  exit 1
fi
deck_exec+=(--user "$deck_user" "$deck_target")

if ! public="$("${deck_exec[@]}" python -m nodvard_deck.core.updater_signing)"; then
  echo "Deck konnte keinen Update-Schlüssel ausgeben. Prüfe den laufenden Deck-Container und seine Protokolle; bei einer älteren Version zuerst Deck von Hand aktualisieren." >&2
  exit 1
fi
if [[ ! "$public" =~ ^[0-9a-f]{64}$ ]]; then
  echo "Deck hat keinen gültigen öffentlichen Update-Schlüssel ausgegeben. Prüfe die Protokolle des Deck-Containers." >&2
  exit 1
fi

printf -v remove_hint '%q ' env MSYS_NO_PATHCONV=1 "${updater_admin[@]}" rm /state/request-key.pub
printf -v mode_hint '%q ' env MSYS_NO_PATHCONV=1 "${updater_admin[@]}" chmod 600 /state/request-key.pub
if ! printf '%s\n' "$public" | "${updater_exec[@]}" python -c '
import os
import stat
import sys
import tempfile
from pathlib import Path

directory = Path(sys.argv[1])
path = directory / "request-key.pub"
public = sys.stdin.buffer.read()
remove_hint, mode_hint = sys.argv[2:4]

def check_existing():
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError:
        sys.exit("Die Schlüsseldatei im Helfer ist ein Verweis oder nicht lesbar. "
                 f"Prüfe sie, entferne sie bei Bedarf mit {remove_hint}und starte das Skript erneut.")
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            sys.exit("Die Schlüsseldatei im Helfer muss eine einzelne reguläre Datei mit Modus 0600 für root sein. "
                     f"Prüfe Besitzer und Verknüpfungen; den Modus setzt {mode_hint}. "
                     f"Bei einer beschädigten Datei: nach Prüfung {remove_hint}und das Skript erneut starten.")
        existing = os.read(fd, 66)
        try:
            key = bytes.fromhex(existing.decode("ascii").strip())
        except (UnicodeDecodeError, ValueError):
            key = b""
        if len(existing) > 65 or len(key) != 32:
            sys.exit("Die Schlüsseldatei im Helfer ist leer oder beschädigt. "
                     f"Prüfe sie, entferne sie mit {remove_hint}und starte das Skript erneut. "
                     "Der private Schlüssel in Deck kann dabei bleiben.")
        if key != bytes.fromhex(public.decode("ascii").strip()):
            sys.exit("Die Schlüsseldatei im Helfer passt nicht zu Deck. "
                     "Bitte den Schlüsselwechsel in der Anleitung prüfen.")
    finally:
        os.close(fd)

try:
    check_existing()
except FileNotFoundError:
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".request-key.", delete=False) as tmp:
        name = tmp.name
        try:
            tmp.write(public)
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(name, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(name)
    check_existing()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
' /state "$remove_hint" "$mode_hint"; then
  echo "Der Update-Helfer ist nicht erreichbar oder konnte den Schlüssel nicht einrichten. Prüfe, ob er im selben Projekt läuft, und mit '$updater_hint' seine Protokolle." >&2
  exit 1
fi

echo "Installationsschlüssel hinterlegt. Den Zustand unter Einstellungen → System → Updates prüfen."
