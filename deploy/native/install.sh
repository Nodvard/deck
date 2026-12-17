#!/bin/sh
# Installiert Nodvard Deck ohne Docker (Debian 13, Ubuntu 24.04, mit systemd). Als root aus dem ausgepackten Paket:
#   sh deploy/native/install.sh [--port 8080] [--host <Adresse>] [--check]
# Vorgabe: 127.0.0.1 (nur auf diesem Rechner erreichbar). Bei Zugriff übers Netz eine Firewall verwenden.
# Die Prüfungen und Schritte stehen in install.py daneben.
set -eu

if [ "$(id -u)" != "0" ]; then
  echo "FEHLER: Starte die Installation als root, zum Beispiel mit sudo." >&2
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "FEHLER: python3 fehlt. Installiere es mit: apt install python3 python3-venv" >&2
  exit 1
fi
here="$(cd "$(dirname "$0")" && pwd -P)"
exec python3 -I "$here/install.py" "$@"
