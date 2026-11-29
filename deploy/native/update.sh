#!/bin/sh
# Spielt ein neues Paket von Nodvard Deck ein (Installation ohne Docker). Als root:
#   nodvard-deck-update /pfad/nodvard-deck-<version>-linux-<arch>.tar.gz [--check]
# Die .sha256-Datei vom Release muss daneben liegen. Die Prüfungen und Schritte stehen in update.py.
set -eu

if [ "$(id -u)" != "0" ]; then
  echo "FEHLER: Starte das Update als root, zum Beispiel mit sudo." >&2
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "FEHLER: python3 fehlt. Installiere es mit: apt install python3 python3-venv" >&2
  exit 1
fi
here="$(cd "$(dirname "$0")" && pwd -P)"
exec python3 -I "$here/update.py" "$@"
