#!/usr/bin/env bash
# Sichert das komplette /app/data-Volume (SQLite, Master-Key, jwt_secret.key,
# Extension-Daten, Script-Git-Repo) in eine einzelne Datei.
# Siehe docs/00-DECISIONS.md D-10.
#
# Verschlüsselung: Ist in Nodvard Deck ein Sicherungsschlüssel eingerichtet (Einstellungen -> Sicherung), entsteht
# eine verschlüsselte Sicherung wie aus der Oberfläche (`nodvard-deck-backup-<Zeit>.ndbak`, `python -m nodvard_deck.admin
# create-backup` im Hilfscontainer). restore.sh spielt sie ein und fragt dabei das Sicherungspasswort oder den
# Wiederherstellungsschlüssel ab. Ohne Schlüssel bleibt es beim unverschlüsselten tar.gz, ebenso bei der Standarddatenbank
# mit einem Image ohne den Befehl. Die Warnung weist auf den enthaltenen Master-Key hin.
# Am Terminal fragt das Skript davor nach (Vorgabe Nein), `--unverschluesselt` überspringt die Frage. Ohne Terminal (cron)
# kann niemand antworten: Dann sichert es mit Warnung, damit keine Sicherung ausfällt.
#
# Stoppt den Dienst kurz für eine garantiert konsistente Kopie -- für die in D-02
# beschriebene Last (eine Handvoll Nutzer, ein paar Dutzend Hosts) ist das einfacher
# und sicherer als ein Live-Kopiertrick gegen eine offene SQLite-WAL-Datei. Ein Weg
# ohne Ausfallzeit steht in deploy/README.md ("Backup ohne Stopp").
#
# Einige Dinge sind hier bewusst so:
# - `--entrypoint tar`: ohne das läuft der Hilfscontainer durch /entrypoint.sh und
#   damit durch `python -m nodvard_deck.migrate` -- ein "Vorher-Backup" nach einem
#   `docker compose build` wäre dann schon auf das NEUE Schema migriert und taugt
#   nicht mehr für ein Zurück auf die alte Version.
# - `--user 1000:1000`: Das Image startet als root (der Entrypoint gibt die Rechte selbst ab). Dieser
#   Hilfscontainer umgeht den Entrypoint und läuft deshalb ausdrücklich als `nodvard-deck`.
# - tar schreibt nach STDOUT (`czf -`), die Datei legt DIESE Shell an (`> Datei`). Früher wurde der
#   Zielordner in den Container eingebunden und der Container (als 1000) schrieb hinein: wer das Skript
#   wie dokumentiert mit `sudo` startete, hatte einen Zielordner, der root gehört -- der Container
#   durfte dort nicht schreiben. So schreibt immer der Aufrufer selbst, mit seinen Rechten.
#   Ein Pseudo-Terminal würde die Binärdaten verfälschen. Der Docker-Logtreiber bleibt für den Hilfscontainer aus.
# - Die Datei entsteht exklusiv (0600) in einem privaten Arbeitsverzeichnis (0700) auf dem Zieldateisystem.
#   Die Shell bleibt im Zielordner und hält das Arbeitsverzeichnis geöffnet. Gelesen und geschrieben wird über
#   Deskriptor 8. Die Datei wird nach allen Prüfungen (Exit-Code, Mindestgröße, tar-Test) umbenannt. `mv -fT` ersetzt
#   Links unter dem Endnamen. Bei einem Fehler wird die halbe Datei gelöscht;
#   scheitert schon das Löschen, bleibt der Dienst trotzdem nicht gestoppt (nur ein Hinweis). Ob in den
#   Zielordner geschrieben werden kann, zeigt sich schon VOR dem Stoppen des Dienstes.
# - `trap ... EXIT`: scheitert das tar (volle SD-Karte, fehlende Rechte), bleibt der
#   Dienst trotzdem nicht gestoppt zurück.
# - Ist ein Einspielen mit restore.sh mitten im Austausch stehen geblieben (Marke `/app/data/.restore-austausch`), ist
#   der Datenbestand unvollständig und der Dienst absichtlich gestoppt: dann bricht das Skript VOR jeder Änderung ab,
#   sichert nichts und startet auch nichts. Die Arbeitsordner von restore.sh (`.restore-neu`, `.restore-alt*`) und die
#   Marke kommen nie mit in die Sicherung.
#
# - Sperre: backup.sh und restore.sh halten dieselbe Sperre (`flock` auf `.backup-restore.lock` neben dem Skript) bis zum
#   Ende; läuft schon eine Sicherung oder ein Einspielen (z. B. Cron-Sicherung während eines Einspielens), wird dieser Lauf
#   abgewiesen, ohne etwas zu verändern. Deskriptor 9 bleibt Docker verschlossen (`9>&-`): ein hängender Hilfsprozess hält
#   die Sperre sonst über das Skript hinaus. Fehlt `flock` (Paket util-linux), gibt es eine Warnung, und es läuft ohne Sperre.
#
# Exit-Codes (3 bis 6: es wurde nichts gesichert, nichts angehalten und nichts gestartet): 0 fertig, 1 Fehler (je nach Meldung),
# 3 ein unterbrochenes Einspielen liegt noch (Marke; erst mit restore.sh abschließen), 4 es läuft schon eine Sicherung oder
# ein Einspielen (Sperre), 5 die Marke ist leer oder beschädigt (die Meldung nennt den Weg von Hand), 6 die Frage nach der
# unverschlüsselten Sicherung wurde nicht mit Ja beantwortet.
#
# Mit `sudo` gehört die fertige Datei dem Aufrufer (SUDO_UID). Einen neuen Zielordner erhält er nur,
# wenn allein root Einträge im Elternordner ändern darf. Als root ohne sudo bekommt die Datei der Besitzer
# des Zielordners, wenn der nicht root ist.
#
# Dienstname in Compose: `nodvard-deck`; das Volume heißt weiter
# `deploy_lattice_data`. Ältere Sicherungen (`lattice-backup-*.tar.gz`) sind einfache
# tar.gz des Datenordners und lassen sich mit restore.sh unverändert einspielen.
#
# Nutzung (aus deploy/):  ./backup.sh [--unverschluesselt] [zielverzeichnis]      (auch:  sudo ./backup.sh ~/nodvard-deck-backups)
# Auf der Standardausgabe steht bei Erfolg die Zeile `Fertig: <Pfad der Sicherung>`.
set -euo pipefail
IFS= read -r -d '' deploy_dir < <(dirname -z -- "$0")
CDPATH= cd -- "$deploy_dir"

# Gemeinsame Sperre mit restore.sh (siehe Kopfkommentar). Offen bleibt Deskriptor 9 bis zum Ende des Skripts.
LOCK_FILE=".backup-restore.lock"
LOCK_PATH="$PWD/$LOCK_FILE"
acquire_lock() {
  local rc=0 created=0 lock_fd="/proc/$$/fd/9"
  if ! command -v flock >/dev/null 2>&1; then
    echo "WARNUNG: 'flock' fehlt (Paket util-linux). Es laeuft ohne Sperre weiter: Achte selbst darauf, dass nicht gleichzeitig eine Sicherung oder ein Einspielen laeuft." >&2
    return 0
  fi
  # Nie einem Link folgen: als root würde sonst eine Datei an dessen Ziel angelegt und auf 0644 gesetzt (oder an einer
  # Pipe gewartet). Angelegt wird exklusiv (noclobber), ein vorhandener Name wird nie überschrieben.
  if [ -L "$LOCK_FILE" ] || { [ -e "$LOCK_FILE" ] && [ ! -f "$LOCK_FILE" ]; }; then
    echo "FEHLER: ${LOCK_PATH} ist keine gewoehnliche Datei (ein Link oder Aehnliches) und wird nicht benutzt. Bitte von Hand entfernen: rm ${LOCK_PATH} -- danach legt das Skript sie selbst neu an. Es wurde nichts veraendert." >&2
    exit 1
  fi
  if [ ! -e "$LOCK_FILE" ]; then
    set -C
    # `command` verhindert, dass Bash im POSIX-Modus bei einer fehlgeschlagenen Umleitung abbricht.
    if { command exec 9> "$LOCK_FILE"; } 2>/dev/null; then created=1; fi
    set +C
  fi
  if [ "$created" = 1 ] && [ -f "$lock_fd" ]; then
    chmod 0644 "$lock_fd" 2>/dev/null || true
    # Nach `sudo` gehört die Datei dem Aufrufer (SUDO_UID), nicht root.
    if [ "$(id -u)" = 0 ] && [ -n "${SUDO_UID:-}" ] && [ "$SUDO_UID" != 0 ]; then
      chown -- "${SUDO_UID}:${SUDO_GID:-$SUDO_UID}" "$lock_fd" 2>/dev/null || true
    fi
  # Eine vorhandene Sperrdatei kann einem anderen Benutzer gehören.
  elif ! { command exec 9< "$LOCK_FILE"; } 2>/dev/null || [ ! -f "$lock_fd" ]; then
    echo "WARNUNG: Die Sperrdatei ${LOCK_PATH} laesst sich nicht oeffnen. Es laeuft ohne Sperre weiter: Achte selbst darauf, dass nicht gleichzeitig eine Sicherung oder ein Einspielen laeuft." >&2
    return 0
  fi
  flock -n -E 200 9 || rc=$?
  case "$rc" in
    0) ;;
    200)
      echo "Es laeuft schon eine Sicherung oder ein Einspielen (siehe restore.log). Bitte warten, bis es fertig ist. Es wurde nichts gesichert und nichts veraendert." >&2
      exit 4
      ;;
    *) echo "WARNUNG: Die Sperre liess sich nicht anfordern (flock meldete einen Fehler). Es laeuft ohne Sperre weiter." >&2 ;;
  esac
}
acquire_lock

dk() (
  cd -- / || exit 1
  exec docker "$@" 7>&- 8>&- 9>&-
)

# So hieß der Container vor Version 0.6. Läuft er noch oder fehlt das neue Image, kennen diesen Stand nur noch die
# Skripte aus Version 0.11: Abbruch, bevor etwas angelegt oder angehalten wird. Ein gestoppter Rest neben dem neuen
# Image stört nicht.
PRE_RENAME_CONTAINER="deploy-lattice-1"
pre_rename_status="$(dk container inspect -f '{{.State.Status}}' "$PRE_RENAME_CONTAINER" 2>/dev/null || true)"
if [ -n "$pre_rename_status" ] \
  && { [ "$pre_rename_status" = running ] || ! dk image inspect nodvard-deck:latest >/dev/null 2>&1; }; then
  echo "FEHLER: Hier liegt noch Nodvard Deck von vor Version 0.6 (Container $PRE_RENAME_CONTAINER). Erst mit Version 0.11 umstellen (git checkout v0.11.1, scripts/deploy_pi.sh), danach mit dieser Version sichern. Vorher sichern geht nur von Hand (deploy/README.md, Abschnitt Backup / Restore). Es wurde nichts angehalten." >&2
  exit 1
fi

NEW_DIR=0
HAND_OVER_DIR=0
TMP_ROOT="/proc/$$/fd/7"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
OUT_FILE="nodvard-deck-backup-${TIMESTAMP}.tar.gz"
TMP_DIR=""
TMP_FILE=""
# Eine echte Sicherung (Datenbank, Schlüssel) ist deutlich größer; ein leerer Ordner ergibt nur ~100 Bytes.
MIN_BYTES=1024

# fail [<exit-code>] <meldung>: ohne Code Exit 1.
fail() {
  local code=1
  case "${1:-}" in [0-9]) code="$1"; shift ;; esac
  echo "FEHLER: $*" >&2
  exit "$code"
}

ASK_UNENCRYPTED=1
targets=()
for arg in "$@"; do
  case "$arg" in
    --unverschluesselt) ASK_UNENCRYPTED=0 ;;
    # Sonst landete die Sicherung nach einem Tippfehler in einem Ordner, der wie der Schalter heißt.
    -*) fail "Den Schalter ${arg} gibt es nicht. Nutzung: ./backup.sh [--unverschluesselt] [zielverzeichnis]. Es wurde nichts angehalten." ;;
    *) targets+=("$arg") ;;
  esac
done
OUT_DIR="${targets[0]:-$PWD}"

# uid:gid, dem die fertige Datei (bzw. ein neu angelegter Zielordner) gehören soll; leer = nichts ändern.
# Nur als root gibt es etwas zu tun, sonst gehört alles ohnehin dem Aufrufer.
# - per sudo gestartet: der sudo-Aufrufer (SUDO_UID), sonst gehört die Sicherung root und er kommt nicht heran;
# - als root ohne sudo (etwa aus der root-Crontab): der Besitzer des Zielordners, wenn der nicht root ist.
target_owner() {
  local owner
  [ "$(id -u)" = 0 ] || return 0
  if [ -n "${SUDO_UID:-}" ] && [ "$SUDO_UID" != 0 ]; then
    printf '%s:%s\n' "$SUDO_UID" "${SUDO_GID:-$SUDO_UID}"
    return 0
  fi
  owner="$(stat -c '%u:%g' -- . 2>/dev/null)" || return 0
  case "$owner" in
    0:*) ;;
    *) printf '%s\n' "$owner" ;;
  esac
}

# give_to <uid:gid> <pfad>... : `-h`, damit ein untergeschobener Link selbst und nicht sein Ziel umgehängt wird.
give_to() {
  local owner="$1"
  shift
  [ -n "$owner" ] || return 0
  chown -h "$owner" "$@" 2>/dev/null \
    || echo "Hinweis: Besitzer von $* liess sich nicht auf ${owner} setzen (gehoert root)." >&2
  return 0
}

# Darf nie scheitern: läuft im EXIT-Trap, und ein Fehler dort würde den Neustart des Dienstes verhindern
# (z. B. bei einem nur noch lesbaren oder veralteten Zielordner).
cleanup_partial() {
  if [ -n "$TMP_FILE" ] && ! rm -f -- "$TMP_FILE" 2>/dev/null; then
    echo "Hinweis: Unvollstaendige Sicherung in ${OUT_DIR}/${TMP_DIR##*/}, bitte von Hand entfernen." >&2 || true
  elif [[ -n "$TMP_DIR" && ! -L "$TMP_DIR" && "$TMP_DIR" -ef "$TMP_ROOT" ]]; then
    rmdir -- "$TMP_DIR" 2>/dev/null \
      || echo "Hinweis: ${OUT_DIR}/${TMP_DIR##*/} liess sich nicht loeschen, bitte von Hand entfernen." >&2 || true
  fi
  return 0
}
trap cleanup_partial EXIT

# Antwortet Docker gar nicht (kein Zugriff, Dienst gestoppt), ist das etwas anderes als ein fehlendes Image: dann steht
# Dockers eigene Meldung in der Fehlermeldung.
if ! BACKUP_IMAGE="$(dk image inspect -f '{{.Id}}' nodvard-deck:latest 2>/dev/null)"; then
  if ! docker_err="$(dk info 2>&1 >/dev/null)"; then
    docker_err="$(printf '%s' "$docker_err" | tr '\n' ' ')"
    # Als root (etwa schon mit sudo gestartet) fehlt kein Recht: dann läuft der Docker-Dienst nicht.
    if [ "$(id -u)" = 0 ]; then
      fail "Docker antwortet nicht (${docker_err:-keine Meldung}). Laeuft der Docker-Dienst? Es wurde nichts angehalten."
    fi
    fail "Docker antwortet nicht (${docker_err:-keine Meldung}). Laeuft Docker, und darfst du es benutzen? Starte das Skript mit sudo oder nimm deinen Benutzer in die Gruppe docker auf. Es wurde nichts angehalten."
  fi
  fail "Das Image nodvard-deck:latest gibt es hier nicht (noch nicht gebaut oder ausgeliefert). Erst starten bzw. ausliefern, dann sichern. Es wurde nichts angehalten."
fi

# Der Hilfscontainer braucht nur das Datenvolume. Der Neustart bleibt an dieselben Container gebunden.
DATA_VOLUME="deploy_lattice_data"
if ! container_ids="$(dk container ls --all --quiet --no-trunc \
    --filter label=com.docker.compose.project=deploy \
    --filter label=com.docker.compose.service=nodvard-deck \
    --filter label=com.docker.compose.oneoff=False)" || [[ -z "$container_ids" ]]; then
  fail "Der nodvard-deck-Dienst im Docker-Projekt deploy wurde nicht gefunden. Es wurde nichts angehalten."
fi
mapfile -t SERVICE_IDS <<< "$container_ids"
# Ein Ziel pro Zeile, auch wenn der Pfad selbst einen Zeilenumbruch enthält.
mount_format='{{range .Mounts}}{{json .Destination}} {{.Type}}{{if .Name}} {{.Name}}{{end}}{{println}}{{end}}'
mount_format+='{{range $path, $_ := .HostConfig.Tmpfs}}{{json $path}} tmpfs{{println}}{{end}}'
mount_format+='{{range .HostConfig.Mounts}}{{if and .VolumeOptions .VolumeOptions.Subpath}}{{json .Target}} volume-subpath{{println}}{{end}}{{end}}'
backup_settings=(NODVARD_DECK_DATABASE_URL NODVARD_DECK_MASTER_KEY_PATH NODVARD_DECK_VAULT_KEYRING_PATH
                 NODVARD_DECK_EXT_DATA_DIR NODVARD_DECK_DATA_DIR NODVARD_DECK_JWT_SECRET_PATH NODVARD_DECK_JWT_SECRET)
declare -A service_settings=()
for container_id in "${SERVICE_IDS[@]}"; do
  if ! working_dir="$(dk container inspect -f '{{.Config.WorkingDir}}.' "$container_id")" \
    || [[ "$working_dir" != /app. ]]; then
    fail "Das Arbeitsverzeichnis des nodvard-deck-Dienstes muss /app sein, damit relative Sicherungspfade übereinstimmen. Es wurde nichts angehalten."
  fi
  if ! mounts="$(dk container inspect -f "$mount_format" "$container_id")"; then
    fail "Die Einbindungen des nodvard-deck-Dienstes ließen sich nicht prüfen. Es wurde nichts angehalten."
  fi
  data_volume_found=0
  while IFS= read -r mount; do
    case "$mount" in
      '"/" '*|'"/app" '*|'"/app/.env" '*)
        fail "Eine Einbindung kann /app/.env für den nodvard-deck-Dienst bereitstellen. Übergib die Sicherungseinstellungen in der Umgebung des Compose-Dienstes und entferne diese Einbindung. Es wurde nichts angehalten."
        ;;
      '"/app/data" volume '"$DATA_VOLUME") data_volume_found=1 ;;
      '"/app/data" '*|'"/app/data/'*)
        fail "Eine zusätzliche oder abweichende Einbindung überlagert /app/data. Sichere den Datenbestand mit einem Verfahren, das alle Einbindungen erfasst. Es wurde nichts angehalten."
        ;;
    esac
  done <<< "$mounts"
  if [[ "$data_volume_found" != 1 ]]; then
    fail "Der nodvard-deck-Dienst verwendet unter /app/data nicht das Datenvolume ${DATA_VOLUME}. Es wurde nichts angehalten."
  fi
  for setting in "${backup_settings[@]}"; do
    # Deck liest die Namen ohne Beachtung der Großschreibung. Der Punkt erhält Zeilenumbrüche am Ende des Werts.
    setting_format='{{$entry := ""}}{{range .Config.Env}}{{if eq (lower (index (split . "=") 0)) (lower "'"$setting"'")}}'
    setting_format+='{{if $entry}}{{$entry = "!"}}{{else}}'
    if [[ "$setting" == NODVARD_DECK_JWT_SECRET ]]; then
      # Der Sicherungshelfer braucht nur die Information, ob Deck seinen Anmeldeschlüssel aus der Umgebung liest.
      setting_format+='{{$entry = "NODVARD_DECK_JWT_SECRET="}}{{if ne . (printf "%s=" (index (split . "=") 0))}}{{$entry = "NODVARD_DECK_JWT_SECRET=aus-umgebung"}}{{end}}'
    else
      setting_format+='{{$entry = .}}'
    fi
    setting_format+='{{end}}{{end}}{{end}}{{$entry}}.'
    if ! setting_env="$(dk container inspect -f "$setting_format" "$container_id")" \
      || [[ "$setting_env" != . && "$setting_env" != *=*. && "$setting_env" != '!.' ]]; then
      fail "Die Einstellung ${setting} des nodvard-deck-Dienstes liess sich nicht lesen. Es wurde nichts angehalten."
    fi
    if [[ "$setting_env" == '!.' ]]; then
      fail "Die Einstellung ${setting} ist in mehreren Schreibweisen gesetzt. Setze sie nur einmal. Es wurde nichts angehalten."
    fi
    if [[ "$setting_env" == . ]]; then
      setting_env=""
    else
      setting_env="$setting=${setting_env#*=}"
      setting_env="${setting_env%.}"
    fi
    if [[ "$container_id" != "${SERVICE_IDS[0]}" && "$setting_env" != "${service_settings[$setting]}" ]]; then
      fail "Die nodvard-deck-Container verwenden unterschiedliche Werte fuer ${setting}. Es wurde nichts angehalten."
    fi
    service_settings[$setting]="$setting_env"
  done
done

run_helper() {
  local entrypoint="$1" setting
  local -a options=()
  shift
  if [ "$entrypoint" = python ]; then
    options=(--workdir /app)
    for setting in "${backup_settings[@]}"; do
      # Eine fehlende Variable lässt den Standard des Hilfscontainers greifen.
      [[ -n "${service_settings[$setting]}" ]] || continue
      local -x "${service_settings[$setting]}"
      options+=(--env "$setting")
    done
  fi
  dk run --rm --pull never --log-driver none --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777 \
    --security-opt no-new-privileges=true --cap-drop ALL --user 1000:1000 \
    --mount "type=volume,source=${DATA_VOLUME},target=/app/data,volume-nocopy" \
    "${options[@]}" --entrypoint "$entrypoint" "$BACKUP_IMAGE" "$@" < /dev/null
}

if [[ "$OUT_DIR" != /* ]]; then OUT_DIR="$PWD/$OUT_DIR"; fi
if [[ -d "$OUT_DIR" ]]; then
  cd -P -- "$OUT_DIR"
else
  IFS= read -r -d '' out_parent < <(dirname -z -- "$OUT_DIR")
  IFS= read -r -d '' out_name < <(basename -z -- "$OUT_DIR")
  mkdir -p -- "$out_parent"
  cd -P -- "$out_parent"
  # Für die Übergabe muss der neue Eintrag zwischen mkdir und cd vor Austausch geschützt sein.
  protected_parent=0
  if [[ -O . ]] && parent_mode="$(stat -c '%a' -- .)" && (( (8#$parent_mode & 0022) == 0 )); then
    protected_parent=1
  fi
  if mkdir -- "./$out_name"; then
    NEW_DIR=1
    HAND_OVER_DIR=$protected_parent
  elif [[ ! -d "./$out_name" ]]; then
    fail "In ${OUT_DIR} laesst sich nicht schreiben. Es wurde nichts angehalten."
  fi
  cd -P -- "./$out_name"
fi
[[ "$OUT_DIR" -ef . ]] \
  || fail "Der Zielordner ${OUT_DIR} hat sich geaendert. Es wurde nichts angehalten."

# Das aktuelle Verzeichnis und Deskriptor 7 halten Quelle und Ziel beim Umbenennen fest.
umask 077
if ! TMP_DIR="$(mktemp -d -- "./.backup.XXXXXX" 2>/dev/null)" \
  || ! { exec 7< "$TMP_DIR/."; } 2>/dev/null \
  || [[ -L "$TMP_DIR" || ! -O "$TMP_ROOT" || ! "$TMP_DIR" -ef "$TMP_ROOT" || ! "$TMP_ROOT/.." -ef . ]] \
  || [[ "$(stat -Lc '%a' -- "$TMP_ROOT" 2>/dev/null)" != *700 ]]; then
  fail "In ${OUT_DIR} laesst sich nicht schreiben (Rechte, volles oder schreibgeschuetztes Laufwerk?). Es wurde nichts angehalten."
fi

TMP_FILE="$TMP_ROOT/backup.partial"
if ! {
  set -C
  exec 8> "$TMP_FILE"
} 2>/dev/null; then
  TMP_FILE=""
  fail "In ${OUT_DIR} laesst sich nicht schreiben (Rechte, volles oder schreibgeschuetztes Laufwerk?). Es wurde nichts angehalten."
fi
set +C
TMP_CONTENT="/proc/$$/fd/8"
# Geerbte Standard-ACLs können die umask beim Anlegen übergehen.
chmod -- 0600 "$TMP_CONTENT" 2>/dev/null \
  || fail "Die Zugriffsrechte der Zwischendatei in ${OUT_DIR} liessen sich nicht beschraenken. Es wurde nichts angehalten."

# Steht ein Einspielen mitten im Austausch (siehe restore.sh)? Vor jeder Änderung prüfen: Dann den Dienst weder
# anhalten noch (am Ende) starten -- er ist absichtlich gestoppt, der Datenbestand ist unvollständig.
check_rc=0
# shellcheck disable=SC2016 # läuft im Container
CHECK_SCRIPT='M=/app/data/.restore-austausch
if [ -e "$M" ] || [ -L "$M" ]; then
  p=$(cat "$M" 2>/dev/null) || exit 5
  case "$p" in alt|neu) exit 3 ;; *) exit 5 ;; esac
fi'
run_helper sh -c "$CHECK_SCRIPT" || check_rc=$?
case "$check_rc" in
  0) ;;
  3) fail 3 "Ein Einspielen mit restore.sh ist mitten im Austausch der Daten stehen geblieben (Marke /app/data/.restore-austausch). Der Datenbestand ist unvollstaendig, eine Sicherung jetzt waere unbrauchbar. Bitte zuerst das Einspielen fertig machen: ./restore.sh <dieselbe Sicherungsdatei> -- es macht den Austausch fertig und startet den Dienst danach selbst. Es wurde nichts gesichert, nichts angehalten und nichts gestartet." ;;
  5) fail 5 "Die Marke /app/data/.restore-austausch eines unterbrochenen Einspielens ist leer, unlesbar oder hat einen unbekannten Inhalt. Sie haelt fest, wie weit der Austausch war; ohne sie weiss niemand, welche Daten sicher sind, und eine Sicherung jetzt waere vermutlich unbrauchbar. Es wurde nichts gesichert, nichts angehalten und nichts gestartet, und es wird auch nichts automatisch geloescht. Von Hand: Sieh im Datenvolume nach (deploy_lattice_data, im Container /app/data): docker compose -p deploy run --rm --no-deps --entrypoint ls nodvard-deck -la /app/data -- .restore-alt enthaelt den alten Stand (ganz oder zum Teil), .restore-neu die frisch entpackten neuen Daten, was sonst dort liegt, ist ein Gemisch aus beiden. Hast du entschieden, was gelten soll, entfernst du die Marke: docker compose -p deploy run --rm --no-deps --entrypoint rm nodvard-deck -f /app/data/.restore-austausch -- danach geht die Sicherung wieder (und ./restore.sh <Datei>)." ;;
  *) fail "Der Datenordner liess sich nicht pruefen (Docker meldete einen Fehler, siehe oben). Es wurde nichts angehalten." ;;
esac

# Auch beim Rückfall auf tar muss jede Quelle im einzigen eingebundenen Volume liegen.
# shellcheck disable=SC2016 # läuft im Container
CHECK_SOURCES='
from os import environ
from pathlib import Path
from sys import exit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

volume = Path("/app/data")
database = "NODVARD_DECK_DATABASE_URL"
data_dir = Path(environ.get("NODVARD_DECK_DATA_DIR", volume))
try:
    url = make_url(environ.get(database, "sqlite+aiosqlite:///./data/lattice.db"))
except ArgumentError:
    exit(f"{database} enthält keine gültige Datenbank-URL.")
if not url.drivername.startswith("sqlite") or url.database in (None, "", ":memory:"):
    exit(f"{database} muss auf eine SQLite-Datei in /app/data zeigen.")

modules = "NODVARD_DECK_EXT_DATA_DIR"
sources = [
    (database, url.database),
    ("NODVARD_DECK_DATA_DIR", data_dir),
    ("NODVARD_DECK_MASTER_KEY_PATH", environ.get("NODVARD_DECK_MASTER_KEY_PATH", "./data/master.key")),
    ("NODVARD_DECK_VAULT_KEYRING_PATH", environ.get("NODVARD_DECK_VAULT_KEYRING_PATH", "./data/vault_keyring.json")),
]
jwt_file = "NODVARD_DECK_JWT_SECRET_PATH"
if jwt_file in environ and not environ.get("NODVARD_DECK_JWT_SECRET"):
    sources.append((jwt_file, environ[jwt_file]))
if modules in environ:
    sources.append((modules, environ[modules]))
else:
    sources.extend((modules, path) for path in {data_dir / "ext", volume / "ext"})
for name, path in sources:
    source = Path(path)
    if source.is_symlink() or not source.resolve().is_relative_to(volume):
        exit(f"{name} muss direkt auf eine Quelle in /app/data zeigen. Sichere sonst mit einem Verfahren, das alle Einbindungen erfasst.")
'
if ! run_helper python -c "$CHECK_SOURCES"; then
  fail "Die Sicherungsquellen ließen sich nicht vollständig im Datenvolume prüfen. Es wurde nichts angehalten."
fi

# Gibt es einen Sicherungsschlüssel? Die Antwort landet kurz in der (noch leeren, privaten) Zwischendatei, die Meldungen
# des Hilfscontainers in `key_err`. Der Rückfall für ältere Images gilt nur bei der Standarddatenbank.
ENCRYPT=0
UNENCRYPTED_REASON=""
UNENCRYPTED_ADVICE=""
key_rc=0
key_err="$(run_helper python -m nodvard_deck.admin backup-key 2>&1 > "$TMP_CONTENT")" || key_rc=$?
key_line="$(head -n 1 "$TMP_CONTENT" 2>/dev/null || true)"
: > "$TMP_CONTENT"
case "$key_rc:$key_line" in
  "0:schluessel "?*)
    ENCRYPT=1
    OUT_FILE="nodvard-deck-backup-${TIMESTAMP}.ndbak"
    echo "Die Sicherung wird verschluesselt (Sicherungsschluessel ${key_line#schluessel })."
    ;;
  "0:kein-schluessel")
    UNENCRYPTED_REASON="In Nodvard Deck ist kein Sicherungsschluessel eingerichtet."
    UNENCRYPTED_ADVICE="Empfohlen: Lege in Nodvard Deck unter Einstellungen -> System -> Sicherung ein Sicherungspasswort fest. Danach verschlüsselt dieses Skript von selbst, auch per cron."
    ;;
  *)
    database_url="${service_settings[NODVARD_DECK_DATABASE_URL]#*=}"
    if [[ ( -z "$database_url" || "$database_url" == sqlite+aiosqlite:///./data/lattice.db \
        || "$database_url" == sqlite+aiosqlite:///data/lattice.db || "$database_url" == sqlite+aiosqlite:////app/data/lattice.db ) \
        && ( "$key_err" == *"invalid choice: 'backup-key'"* \
        || "$key_err" == *": No module named nodvard_deck.admin" \
        || "$key_err" == *"Error while finding module specification for 'nodvard_deck.admin' (ModuleNotFoundError: No module named 'nodvard_deck')" ) ]]; then
      UNENCRYPTED_REASON="Das Image nodvard-deck:latest kennt die verschluesselte Sicherung noch nicht (aeltere Version)."
      UNENCRYPTED_ADVICE="Empfohlen: Sichere in Nodvard Deck unter Einstellungen -> System -> Sicherung, dort ist jede Sicherung verschlüsselt."
    else
      key_err="$(printf '%s' "$key_err" | tail -n 3 | tr '\n' ' ')"
      fail "Ob ein Sicherungsschluessel eingerichtet ist, liess sich nicht feststellen (${key_err:-keine Meldung}). Es wurde nichts angehalten."
    fi
    ;;
esac
warn_unencrypted() {
  echo "WARNUNG: Diese Sicherung ist NICHT verschluesselt. ${UNENCRYPTED_REASON} Sie enthaelt den Master-Key: Wer die Datei hat, kann alle gespeicherten Zugangsdaten entschluesseln. Bewahre sie wie ein Passwort auf. Mit einem Sicherungsschluessel (Einstellungen -> Sicherung) verschluesselt backup.sh automatisch." >&2 || true
}

# Frage und Antwort laufen über /dev/tty, damit die Frage auch zu sehen ist, wenn die Ausgabe in eine Datei geht. Eine vergessene
# Frage gilt nach fünf Minuten als Nein, sonst hielte sie die Sperre und jede Sicherung per cron schlüge fehl.
confirm_unencrypted() {
  local answer=""
  printf '\n%s\n%s\n' "Diese Sicherung wäre nicht verschlüsselt und enthält den Schlüssel zu allen gespeicherten Zugangsdaten." \
    "$UNENCRYPTED_ADVICE" > /dev/tty || return 1
  if ! read -r -t 300 -p "Trotzdem unverschlüsselt sichern? [j/N] " answer < /dev/tty 2> /dev/tty; then
    echo > /dev/tty
    return 1
  fi
  [[ "$answer" =~ ^([jJyY]|[jJ][aA])$ ]]
}

# Nach einem Nein bleibt kein neuer leerer Zielordner liegen: Der nächste Lauf übergäbe ihn sonst nicht mehr dem sudo-Aufrufer.
# Gelöscht wird über den Elternordner des aktuellen Verzeichnisses: Ein später ausgetauschter Pfad zeigt sonst auf einen fremden Ordner.
remove_new_dir() {
  if [[ "$NEW_DIR" = 1 && "../$out_name" -ef . ]]; then rmdir -- "../$out_name" 2>/dev/null || true; fi
}

if [ "$ENCRYPT" = 0 ]; then
  warn_unencrypted
  # Maßgeblich ist die Standardeingabe: /dev/tty haben auch ferngesteuerte Läufe, bei denen niemand antwortet.
  if [ "$ASK_UNENCRYPTED" = 1 ] && [ -t 0 ]; then
    trap 'cleanup_partial; remove_new_dir' EXIT
    if ! confirm_unencrypted; then
      echo "Abgebrochen. Es wurde nichts gesichert und nichts angehalten. Ohne Rückfrage geht es mit --unverschluesselt." >&2
      exit 6
    fi
  fi
fi

restart_services() {
  # Die Meldung darf den Start nicht verhindern (z. B. wenn das Terminal schon weg ist).
  echo "Starte den nodvard-deck-Dienst wieder ..." || true
  dk container start "${SERVICE_IDS[@]}" >/dev/null
}
# Erst die halbe Datei löschen, dann den Dienst wieder starten.
trap 'cleanup_partial; restart_services' EXIT

echo "Stoppe den nodvard-deck-Dienst (fuer eine konsistente Kopie) ..."
dk container stop "${SERVICE_IDS[@]}" >/dev/null

echo "Sichere /app/data nach ${OUT_DIR}/${OUT_FILE} ..."
if [ "$ENCRYPT" = 1 ]; then
  if ! run_helper python -m nodvard_deck.admin create-backup > "$TMP_CONTENT"; then
    fail "Das Sichern ist fehlgeschlagen (Docker oder Nodvard Deck meldeten einen Fehler, siehe oben). Die unvollstaendige Datei wurde geloescht."
  fi
elif ! run_helper tar czf - --exclude=./.restore-neu '--exclude=./.restore-alt*' '--exclude=./.restore-austausch*' \
    -C /app/data . > "$TMP_CONTENT"; then
  fail "Das Sichern ist fehlgeschlagen (Docker oder tar meldeten einen Fehler, siehe oben). Die unvollstaendige Datei wurde geloescht."
fi

size=$(( $(wc -c < "$TMP_CONTENT") ))
if [ "$size" -lt "$MIN_BYTES" ]; then
  fail "Die Sicherung ist mit ${size} Bytes zu klein, vermutlich ist das Datenvolume leer oder tar hat nichts geliefert. Die Datei wurde geloescht."
fi
# Ist es wirklich ein tar.gz bzw. eine Sicherung von Nodvard Deck? (fängt auch Fremdausgabe auf stdout oder eine
# abgeschnittene Datei ab; den Inhalt einer verschlüsselten Sicherung prüft erst restore.sh mit dem Passwort)
if [ "$ENCRYPT" = 1 ]; then
  first_line="$(head -n 1 "$TMP_CONTENT" 2>/dev/null | head -c 64 || true)"
  if [ "$first_line" != "NODVARD-DECK-BACKUP/1" ]; then
    fail "Die erzeugte Datei ist keine Sicherung von Nodvard Deck (Fremdausgabe oder beschaedigt). Sie wurde geloescht."
  fi
elif command -v tar >/dev/null 2>&1 && ! tar tzf "$TMP_CONTENT" >/dev/null 2>&1; then
  fail "Die erzeugte Datei ist kein lesbares tar.gz (beschaedigt oder abgeschnitten). Sie wurde geloescht."
fi

if [ ! "$TMP_FILE" -ef "$TMP_CONTENT" ]; then
  fail "Die Zwischendatei wurde ausgetauscht. Es wurde keine Sicherung abgelegt."
fi

# Erst den Besitzer setzen, dann umbenennen: `mv -fT` ersetzt
# einen unter dem Endnamen abgelegten Link, statt ihm zu folgen (oder die Datei in einen gleichnamigen Ordner zu legen).
give_to "$(target_owner)" "$TMP_FILE"
# Erst auf den Datenträger, dann unter dem Endnamen: sonst kann ein Stromausfall kurz danach eine leere Datei mit dem
# fertigen Namen hinterlassen. Ältere `sync`-Versionen kennen keine Dateiangabe, dann gilt das ganze System; ein Fehler
# dabei hält die Sicherung nicht auf.
sync -- "$TMP_FILE" 2>/dev/null || sync 2>/dev/null || true
mv -fT -- "$TMP_FILE" "./$OUT_FILE"
if [ "$HAND_OVER_DIR" = 1 ]; then give_to "$(target_owner)" .; fi

[ "$ENCRYPT" = 1 ] || warn_unencrypted
[[ "${OUT_DIR}/${OUT_FILE}" -ef "$TMP_CONTENT" ]] \
  || fail "Die erstellte Sicherung ist unter ${OUT_DIR}/${OUT_FILE} nicht erreichbar. Pruefe, ob sich der Zielordner geaendert hat."
echo "Fertig: ${OUT_DIR}/${OUT_FILE}"
