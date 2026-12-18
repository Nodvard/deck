#!/bin/sh
set -eu

umask 077

if [ "$(id -u)" = "0" ]; then
  echo "FEHLER: Das Pelican-Abbild darf nicht als root laufen." >&2
  exit 1
fi

case "${SERVER_PORT:-}" in
  ''|*[!0-9]*) echo "FEHLER: SERVER_PORT muss eine Zahl zwischen 1 und 65535 sein." >&2; exit 2 ;;
esac
if [ "$SERVER_PORT" -lt 1 ] || [ "$SERVER_PORT" -gt 65535 ]; then
  echo "FEHLER: SERVER_PORT muss eine Zahl zwischen 1 und 65535 sein." >&2
  exit 2
fi

data="${NODVARD_DECK_DATA_DIR:-/home/container/data}"
if ! mkdir -p "$data" 2>/dev/null || [ ! -d "$data" ] || [ ! -w "$data" ]; then
  echo "FEHLER: Der Datenordner $data ist für Benutzer $(id -u):$(id -g) nicht beschreibbar." >&2
  exit 1
fi

cd /app

export STARTUP
exec python3 - "$data" <<'PY'
import os
import re
import shlex
import sys

os.environ["NODVARD_DECK_PELICAN"] = "1"

if os.environ.get("NODVARD_DECK_COOKIE_SECURE") == "":
    del os.environ["NODVARD_DECK_COOKIE_SECURE"]

startup = os.environ.get("STARTUP", "").strip()
if not startup:
    raise SystemExit("FEHLER: STARTUP darf nicht leer sein.")

startup = re.sub(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}", r"${\1}", startup)
try:
    command = shlex.split(startup)
except ValueError as exc:
    raise SystemExit(f"FEHLER: STARTUP ist ungültig: {exc}") from None

variable = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")

def expand(argument: str) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        if name not in os.environ:
            raise SystemExit(f"FEHLER: STARTUP verweist auf die fehlende Variable {name}.")
        return os.environ[name]
    return variable.sub(replace, argument)

command = [expand(argument) for argument in command]
if not command:
    raise SystemExit("FEHLER: STARTUP darf nicht leer sein.")
os.execvp("nodvard-deck-start", ["nodvard-deck-start", sys.argv[1], *command])
PY
