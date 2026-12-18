#!/bin/sh
# Gemeinsamer Start für das Image und die Installation ohne Docker, schon als Dienstbenutzer:
#   start.sh DATENORDNER BEFEHL [ARGUMENTE...]
# Schließt die Rechte im Datenordner, führt `nodvard_deck.boot` aus und startet dann den Befehl. Scheitert boot, läuft
# statt der Anwendung die Notseite, nie eine Neustart-Schleife.
set -eu

# Neue Dateien und Ordner sind nur für den Besitzer lesbar (Datenbank, Dokumente, Zwischendateien), auch in einem
# eingebundenen Ordner des Hosts.
umask 077

if [ "$(id -u)" = "0" ]; then
  echo "FEHLER: start.sh läuft nie als root. Starte es als Dienstbenutzer (im Image übernimmt das entrypoint.sh)." >&2
  exit 1
fi
if [ "$#" -lt 2 ]; then
  echo "FEHLER: Aufruf: start.sh DATENORDNER BEFEHL [ARGUMENTE...]" >&2
  exit 2
fi
data="$1"
shift
case "$data" in
  /*) ;;
  *) echo "FEHLER: Der Datenordner muss ein absoluter Pfad sein." >&2; exit 2 ;;
esac
# Der übergebene Ordner gilt für boot, Notseite und Anwendung; die Umgebung geht einer `.env` vor. Nennt die Umgebung
# schon einen anderen, startet nichts: sonst liefe die Anwendung still mit einem leeren Ordner.
given="${NODVARD_DECK_DATA_DIR:-}"
if [ -n "$given" ] && [ "${given%/}" != "${data%/}" ]; then
  echo "FEHLER: NODVARD_DECK_DATA_DIR ($given) passt nicht zum Datenordner beim Start ($data). Setze beide gleich oder nimm die Variable weg." >&2
  exit 2
fi
NODVARD_DECK_DATA_DIR="$data"
export NODVARD_DECK_DATA_DIR

# --- Rechte im Datenordner -------------------------------------------------------------------------------------------
#
# Ältere Installationen haben Datenbank und Dokumente mit offenen Rechten (0644/0755) angelegt. Hier werden sie einmal
# je Start geschlossen. Das geschieht bewusst als Dienstbenutzer: Er kann nur eigene Dateien ändern, und einem Link, den
# jemand zwischen Suche und Änderung unterschiebt, kann so kein root-Prozess zum Ziel gemacht werden. `find` folgt
# keinen Links (`! -type l`) und bleibt mit -xdev auf dem Dateisystem des Ordners. Klappt etwas nicht (z. B. NAS ohne
# Rechte-Unterstützung), gibt es nur eine Warnung.
if [ -d "$data" ] && [ ! -L "$data" ]; then
  chmod 700 "$data" || echo "Warnung: Die Rechte am Ordner $data liessen sich nicht auf 0700 setzen." >&2
  find "$data" -xdev ! -type l -perm /077 -exec chmod go-rwx {} + || {
    echo "Warnung: Nicht alle Dateien in $data liessen sich auf nur-Besitzer-Rechte setzen (NAS ohne Rechte-Unterstuetzung?)." >&2
  }
fi

# --- Start: erst `nodvard_deck.boot`, scheitert das, die Notseite -----------------------------------------------------
#
# `python -m nodvard_deck.boot` spielt zuerst eine vorgemerkte Wiederherstellung ein, legt vor jeder Migration eine Kopie
# der Datenbank an und führt die Migration aus (Kern und jede Erweiterung mit eigenem `migrations/versions`-Ordner).
#   * boot gelingt (0)       -> die Anwendung startet (`exec "$@"`).
#   * boot meldet 75         -> der Datenordner gehört einem anderen Prozess (etwa die laufende Anwendung neben einem
#                               `compose run`). Es wurde nichts verändert: mit 75 beenden, keine Notseite.
#   * boot scheitert (sonst) -> `python -m nodvard_deck.rescue`: die Notseite (nur Standardbibliothek) antwortet auf dem
#                               Port der Anwendung, `/api/v1/health` mit 503, bis jemand mit dem Notfallcode „neu
#                               versuchen“ wählt (Ende mit 75: Container bzw. Dienst startet neu).
#   * Notseite fällt aus     -> warten (`exec sleep`) statt beenden: eine Schleife aus Absturz und Neustart, die jedes
#                               Mal die gescheiterte Migration wieder anstößt, wäre schlimmer als ein stehender Dienst.
# Die Notseite läuft als Kind (nicht per `exec`), damit das Skript bei Nichtstarten noch auf `sleep` ausweichen kann;
# SIGTERM (`docker stop`, `systemctl stop`) gibt es an sie weiter.
boot_rc=0
python -m nodvard_deck.boot || boot_rc=$?
if [ "$boot_rc" -ne 0 ]; then
  if [ "$boot_rc" -eq 75 ]; then
    echo "Der Datenordner wird gerade von einem anderen Prozess benutzt (laeuft Nodvard Deck schon mit diesem Datenordner?). Es wurde nichts veraendert." >&2
    exit 75
  fi
  echo "FEHLER: Der Start ist gescheitert (Code $boot_rc). Statt der Anwendung laeuft jetzt die Notseite; der Notfallcode steht weiter unten im Protokoll." >&2

  # Port und Adresse der Anwendung aus dem Startbefehl (`uvicorn ... --host H --port P`, sonst wie uvicorn `UVICORN_HOST`
  # und `UVICORN_PORT`, so setzt sie der systemd-Dienst);
  # nur Zahlen bzw. Adresszeichen, nie wird etwas aus den Argumenten ausgeführt. Fehlt die Adresse oder ist sie nicht
  # erkennbar (Hostname), lauscht die Notseite nur lokal (127.0.0.1, wie uvicorn ohne --host): lieber zu eng als ins
  # ganze Netz, wenn die Anwendung absichtlich nur lokal lief.
  rescue_host="${UVICORN_HOST:-127.0.0.1}"
  rescue_port="${UVICORN_PORT:-8080}"
  prev=""
  for arg in "$@"; do
    case "$prev" in
      --port) rescue_port="$arg" ;;
      --host) rescue_host="$arg" ;;
    esac
    case "$arg" in
      --port=*) rescue_port="${arg#--port=}" ;;
      --host=*) rescue_host="${arg#--host=}" ;;
    esac
    prev="$arg"
  done
  case "$rescue_port" in ''|*[!0-9]*) rescue_port=8080 ;; esac
  case "$rescue_host" in ''|*[!0-9A-Fa-f:.]*) rescue_host=127.0.0.1 ;; esac

  NODVARD_DECK_BOOT_EXIT="$boot_rc"
  export NODVARD_DECK_BOOT_EXIT
  python -m nodvard_deck.rescue --host "$rescue_host" --port "$rescue_port" --data-dir "$data" &
  rescue_pid=$!
  trap 'kill -TERM "$rescue_pid" 2>/dev/null || true' TERM INT HUP
  rescue_rc=0
  while :; do
    # `wait` kehrt auch bei einem Signal zurück: dann nachsehen, ob die Notseite wirklich beendet ist.
    wait "$rescue_pid" && rescue_rc=0 || rescue_rc=$?
    kill -0 "$rescue_pid" 2>/dev/null || break
  done
  trap - TERM INT HUP
  case "$rescue_rc" in
    75) exit 75 ;;                    # „neu versuchen“: Ende, die Neustart-Regel startet neu
    0|129|130|143) exit 0 ;;          # ordentlich beendet
  esac
  echo "Notseite nicht startbar (Code $rescue_rc): Der Dienst bleibt stehen statt in eine Neustart-Schleife zu laufen." >&2
  echo "Die Ursache steht im Protokoll weiter oben. Zum Neu-Versuch von Hand neu starten." >&2
  exec sleep 2147483647
fi

exec "$@"
