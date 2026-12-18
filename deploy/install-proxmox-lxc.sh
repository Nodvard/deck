#!/usr/bin/env bash
set -euo pipefail

readonly REPO="https://github.com/nodvard/deck"
readonly RAW="https://raw.githubusercontent.com/nodvard/deck"
readonly COMPOSE_SHA256="0f1af6ac1a68e5dfd008dbcfe3581cb247158608243fa0e799c4cdfbf2309edd"
DRY_RUN="${DECK_DRY_RUN:-0}"
CREATED=0

fail() { printf 'Fehler: %s\n' "$*" >&2; exit 1; }
valid_id() { [[ "$1" =~ ^[1-9][0-9]{2,8}$ ]]; }
valid_uint() { [[ "$1" =~ ^[1-9][0-9]*$ ]]; }
valid_hostname() {
  [[ ${#1} -le 253 && "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || return 1
  local label
  IFS=. read -ra labels <<<"$1"
  for label in "${labels[@]}"; do
    [[ ${#label} -le 63 && "$label" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$ ]] || return 1
  done
}
run() {
  if [[ "$DRY_RUN" == 1 ]]; then printf 'Würde ausführen:'; printf ' %q' "$@"; printf '\n'; else "$@"; fi
}
ask() {
  local name="$1" prompt="$2" default="$3" value="${!1:-}"
  if [[ -z "$value" ]]; then
    [[ -t 0 ]] || fail "$name fehlt. Setze die Variable für einen Lauf ohne Rückfragen."
    read -r -p "$prompt [$default]: " value
    value="${value:-$default}"
  fi
  printf -v "$name" %s "$value"
}
storage_exists() { pvesm status --enabled 1 --content "$2" | awk 'NR > 1 {print $1}' | grep -Fxq -- "$1"; }
cleanup() {
  local status=$?
  [[ $status -ne 0 && $CREATED == 1 ]] || return "$status"
  local remove="${DECK_REMOVE_ON_ERROR:-}"
  if [[ -z "$remove" && -t 0 ]]; then read -r -p "Container $DECK_CTID entfernen? [j/N]: " remove; fi
  if [[ "$remove" =~ ^([jJ]|1|ja|JA)$ ]]; then pct stop "$DECK_CTID" >/dev/null 2>&1 || true; pct destroy "$DECK_CTID" --purge 1 || true; fi
  return "$status"
}
trap cleanup EXIT

[[ $EUID -eq 0 ]] || fail "Dieses Skript muss als root auf dem Proxmox-Knoten laufen."
for command in pct pvesm pveam pvesh curl awk grep dpkg; do command -v "$command" >/dev/null || fail "$command fehlt. Läuft das Skript auf einem Proxmox-Knoten?"; done
[[ -r /etc/pve/.version ]] || fail "Kein Proxmox-VE-Knoten erkannt."
[[ "$DRY_RUN" == 0 || "$DRY_RUN" == 1 ]] || fail "DECK_DRY_RUN muss 0 oder 1 sein."
curl -fsS --max-time 10 https://github.com/ >/dev/null || fail "Der Proxmox-Knoten hat keinen Zugriff auf das Internet."

nextid="$(pvesh get /cluster/nextid --output-format json 2>/dev/null | tr -dc '0-9')" || fail "Die nächste freie CT-ID konnte nicht ermittelt werden."
ask DECK_CTID "CT-ID" "$nextid"
ask DECK_HOSTNAME "Hostname" "nodvard-deck"
mapfile -t template_storages < <(pvesm status --enabled 1 --content vztmpl | awk 'NR > 1 {print $1}')
mapfile -t root_storages < <(pvesm status --enabled 1 --content rootdir | awk 'NR > 1 {print $1}')
[[ ${#template_storages[@]} -gt 0 ]] || fail "Kein aktivierter Speicher für Container-Vorlagen gefunden."
[[ ${#root_storages[@]} -gt 0 ]] || fail "Kein aktivierter Speicher für Container gefunden."
ask DECK_TEMPLATE_STORAGE "Speicher für die Debian-Vorlage" "${template_storages[0]}"
ask DECK_STORAGE "Speicher für den Container" "${root_storages[0]}"
ask DECK_CORES "CPU-Kerne" "2"
ask DECK_MEMORY "Arbeitsspeicher in MiB" "2048"
ask DECK_DISK "Plattengröße in GiB" "16"
ask DECK_BRIDGE "Netzwerkbrücke für DHCP" "vmbr0"

valid_id "$DECK_CTID" || fail "Die CT-ID muss eine Zahl mit mindestens drei Stellen sein."
valid_hostname "$DECK_HOSTNAME" || fail "Der Hostname ist nach RFC 1123 ungültig."
valid_uint "$DECK_CORES" && valid_uint "$DECK_MEMORY" && valid_uint "$DECK_DISK" || fail "Kerne, Arbeitsspeicher und Plattengröße müssen positive ganze Zahlen sein."
[[ "$DECK_BRIDGE" =~ ^[A-Za-z][A-Za-z0-9_.-]{0,14}$ ]] || fail "Die Netzwerkbrücke ist ungültig."
storage_exists "$DECK_TEMPLATE_STORAGE" vztmpl || fail "Der Vorlagenspeicher '$DECK_TEMPLATE_STORAGE' ist nicht verfügbar."
storage_exists "$DECK_STORAGE" rootdir || fail "Der Containerspeicher '$DECK_STORAGE' ist nicht verfügbar."
pct status "$DECK_CTID" >/dev/null 2>&1 && fail "Die CT-ID $DECK_CTID ist bereits belegt."

run pveam update
arch="$(dpkg --print-architecture)"
template="$(pveam available --section system | awk -v arch="$arch" '$2 ~ /^debian-13-standard_/ && $2 ~ ("_" arch "[.]tar[.]") {print $2}' | sort -V | tail -1)"
[[ -n "$template" ]] || fail "Keine Debian-13-Standardvorlage für $arch gefunden."
volume="$DECK_TEMPLATE_STORAGE:vztmpl/$template"
if ! pveam list "$DECK_TEMPLATE_STORAGE" | awk 'NR > 1 {print $1}' | grep -Fqx -- "$volume"; then run pveam download "$DECK_TEMPLATE_STORAGE" "$template"; fi

run pct create "$DECK_CTID" "$volume" --hostname "$DECK_HOSTNAME" --unprivileged 1 \
  --features nesting=1,keyctl=1 --cores "$DECK_CORES" --memory "$DECK_MEMORY" \
  --rootfs "$DECK_STORAGE:$DECK_DISK" --net0 "name=eth0,bridge=$DECK_BRIDGE,ip=dhcp,type=veth" --onboot 1 --start 0
[[ "$DRY_RUN" == 1 ]] || CREATED=1
run pct start "$DECK_CTID"
if [[ "$DRY_RUN" == 0 ]]; then
  for _ in {1..30}; do pct exec "$DECK_CTID" -- true >/dev/null 2>&1 && break; sleep 2; done
fi

release_url="$(curl -fsSL -o /dev/null -w '%{url_effective}' "$REPO/releases/latest")"
version="${release_url##*/tag/v}"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Die aktuelle veröffentlichte Version konnte nicht bestimmt werden."
compose_url="$RAW/v$version/deploy/compose.standalone.yml"
install_cmd="set -euo pipefail; export DEBIAN_FRONTEND=noninteractive TMPDIR=/tmp LC_ALL=C.UTF-8 LANG=C.UTF-8; apt-get update; apt-get install -y ca-certificates curl docker.io docker-compose; install -d -m 0755 /opt/nodvard-deck; curl --proto '=https' --proto-redir '=https' -fsSL -o /opt/nodvard-deck/compose.yml '$compose_url'; printf '%s  %s\\n' '$COMPOSE_SHA256' /opt/nodvard-deck/compose.yml | sha256sum -c -; grep -Fqx '    image: ghcr.io/nodvard/deck:latest' /opt/nodvard-deck/compose.yml; sed -i 's|ghcr.io/nodvard/deck:latest|ghcr.io/nodvard/deck:$version|' /opt/nodvard-deck/compose.yml; cd /opt/nodvard-deck; docker compose up -d"
run pct exec "$DECK_CTID" -- bash -c "$install_cmd"

if [[ "$DRY_RUN" == 1 ]]; then
  printf 'Trockenlauf beendet. Es wurde nichts verändert.\n'
else
  address="$(pct exec "$DECK_CTID" -- hostname -I | awk '{print $1}')"
  [[ -n "$address" ]] || fail "Der Container hat keine Adresse per DHCP erhalten."
  printf 'Nodvard Deck %s läuft unter http://%s:8080\nÖffne die Adresse und folge der Ersteinrichtung im Browser.\n' "$version" "$address"
  printf 'Für Einrichtungscode und Updates: Öffne als root die Shell des Proxmox-Knotens und gib ein:\npct enter %s\nIm Container: cd /opt/nodvard-deck\nEinrichtungscode: docker compose logs nodvard-deck\n' "$DECK_CTID"
fi
