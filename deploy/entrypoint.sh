#!/bin/sh
# Warum ein Entrypoint: Das Image kopiert Alembic (backend/alembic.ini, backend/migrations/)
# zwar mit, uvicorn allein führt die Migration aber nie aus -- ein frisches /app/data-Volume
# hat keine Tabellen, der allererste Zugriff (`ensure_builtin_roles()` in main.py's lifespan)
# scheitert mit "no such table: roles", der Prozess stirbt. Im Entwicklungsbetrieb fällt das
# nicht auf, wenn `alembic upgrade head` dort von Hand VOR `uvicorn` läuft.
# Ein Container muss das selbst können -- deshalb dieser Entrypoint statt eines
# direkten `CMD uvicorn ...`.
set -eu

# Neue Dateien und Ordner sind nur für den Besitzer lesbar (Datenbank, Dokumente, Zwischendateien): Wird /app/data
# als Ordner vom Host eingebunden, kommen andere Benutzer dieses Rechners so nicht an die Daten. Die Einstellung
# gilt für alles, was dieses Skript startet (Migration, Anwendung, Notseite), auch nach dem Wechsel zu `nodvard-deck`.
umask 077

# --- Besitzrechte am Datenordner, dann vom Benutzer root zu `nodvard-deck` wechseln -----------------
#
# Das Image startet als root und wechselt vor Migration und Anwendung zu UID 1000.
#
# Sicherheit:
#  - chown NUR auf /app/data (fest eingetragen, nicht aus einer Umgebungsvariable), und nur auf
#    das, was dort nicht schon `nodvard-deck` gehört. `find` folgt keinen Links und bleibt mit -xdev auf
#    dem Dateisystem des Ordners; `chown -h` ändert bei einem Link den Link selbst, nie sein Ziel.
#    Ein Link aus dem Datenordner heraus kann root also nicht auf andere Dateien lenken.
#  - Der Wechsel geschieht VOR `python -m nodvard_deck.boot` und vor dem `exec` der Anwendung.
#    setpriv setzt Benutzer und Gruppe, leert die Zusatzgruppen und verbietet neue Rechte
#    (no-new-privs, z. B. durch setuid-Programme).
#  - Klappt der Wechsel nicht (z. B. wegen `cap_drop: ALL`), bricht das Skript ab, statt als root
#    weiterzulaufen. Dasselbe, wenn es nach dem Wechsel noch root wäre.
#  - Läuft der Container schon als Nicht-root (`user:` in Compose, Kubernetes), wird nichts
#    geändert: kein chown, kein Wechsel, Verhalten wie bisher.
if [ "$(id -u)" = "0" ]; then
  # Nummern des Image-Benutzers; der Rückfall 1000 ist die feste UID/GID aus dem Dockerfile.
  uid="$(id -u nodvard-deck 2>/dev/null || echo 1000)"
  gid="$(id -g nodvard-deck 2>/dev/null || echo 1000)"
  case "$uid$gid" in
    *[!0-9]*) echo "FEHLER: ungueltige Benutzernummer fuer nodvard-deck ($uid:$gid)." >&2; exit 1 ;;
  esac
  if [ "$uid" = "0" ] || [ "$gid" = "0" ]; then
    echo "FEHLER: Der Benutzer nodvard-deck darf nicht root sein ($uid:$gid)." >&2
    exit 1
  fi
  if [ "${NODVARD_DECK_PRIV_DROPPED:-}" = "1" ]; then
    echo "FEHLER: Der Wechsel vom Benutzer root zu nodvard-deck hat nicht gewirkt; ich laufe nicht als root weiter." >&2
    exit 1
  fi

  if [ -d /app/data ]; then
    find /app/data -xdev \( ! -user "$uid" -o ! -group "$gid" \) -exec chown -h "$uid:$gid" {} + || {
      echo "Warnung: Die Besitzrechte an /app/data liessen sich nicht setzen (NAS mit eingeschraenkten Rechten?)." >&2
      echo "         Gib dem Benutzer mit der Nummer $uid Schreibrechte auf den Ordner, oder starte den Container mit user: \"$uid:$gid\"." >&2
    }
  fi

  # Probelauf: Wechsel möglich? Sonst klar abbrechen, nie als root weitermachen.
  if ! setpriv --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs true; then
    echo "FEHLER: Der Wechsel zum Benutzer nodvard-deck ist nicht moeglich (fehlen dem Container Rechte, z. B. durch cap_drop?)." >&2
    echo "        Starte den Container stattdessen direkt als dieser Benutzer: in der Compose-Datei user: \"$uid:$gid\" eintragen" >&2
    echo "        (und dem Ordner /app/data selbst diesem Benutzer zuweisen)." >&2
    exit 1
  fi
  # HOME passend zum neuen Benutzer: sonst erbt der Prozess HOME=/root, und Bibliotheken, die in ~ nachsehen
  # (asyncssh prüft z. B. ~/.ssh/crt), scheitern als nodvard-deck am fehlenden Leserecht auf /root -- jede
  # SSH-Verbindung brach dann mit "Permission denied: '/root/.ssh/crt'" ab. Ohne eigenes Verzeichnis: /app.
  home="$(getent passwd "$uid" 2>/dev/null | cut -d: -f6)"
  [ -n "$home" ] && [ -d "$home" ] || home=/app
  export HOME="$home"
  export NODVARD_DECK_PRIV_DROPPED=1
  exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs "$0" "$@"
fi

cd /app

data="${NODVARD_DECK_DATA_DIR:-/app/data}"

if [ -d "$data" ] && [ ! -w "$data" ]; then
  echo "FEHLER: $data ist für Benutzer $(id -u):$(id -g) nicht beschreibbar." >&2
  if [ "${data%/}" = "/app/data" ]; then
    service="$(python -c '
from nodvard_deck.config import Settings
from nodvard_deck.edition import of
print(of(Settings()).service)
' 2>/dev/null)" || service=nodvard-deck
    [ -n "$service" ] || service=nodvard-deck
    echo "Im Ordner mit compose.yml ausführen:" >&2
    echo "docker compose stop $service" >&2
    echo "docker compose run --rm --no-deps --user 0:0 --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint /usr/local/bin/migrate-data $service" >&2
    echo "docker compose up -d $service" >&2
  else
    echo "Stoppe den Container und korrigiere die Rechte am eingebundenen Datenordner auf dem Host bzw. im Volume." >&2
    echo "Der Ordner muss dem Benutzer $(id -u):$(id -g) gehören und für ihn beschreibbar sein." >&2
    echo "Prüfe die Rechte auch für die Dateien im Datenordner und starte den Container erneut." >&2
  fi
  exit 1
fi

# Ab hier läuft alles als `nodvard-deck`: Rechte im Datenordner, boot, Notseite und Anwendung übernimmt das gemeinsame
# Startskript (`deploy/start.sh`), das auch die Installation ohne Docker nutzt.
exec /usr/local/bin/nodvard-deck-start "$data" "$@"
