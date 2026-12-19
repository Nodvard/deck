#!/bin/sh
set -u

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
export ROOT
PYTHONPATH="$ROOT/sdk/python"
export PYTHONPATH

shield_antivirus() {
    python -c "$(cat <<'PY'
import importlib.util
import os
import sys
from pathlib import Path

path = Path(os.environ["ROOT"]) / "extensions/shield/src/nodvard_deck_ext_shield/antivirus.py"
spec = importlib.util.spec_from_file_location("shield_antivirus", path)
antivirus = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = antivirus
spec.loader.exec_module(antivirus)
operation = sys.argv[1]
if operation == "status":
    print(antivirus.STATUS_COMMAND)
elif operation in ("status-before", "status-after", "status-after-clamav"):
    output = "\n" + sys.stdin.read().rstrip("\n") + "\n"
    if "\n@@init\nnone\n" not in output or not output.endswith("\n@@end\n"):
        sys.exit("Die Statusabfrage muss vollständig sein und den Init-Typ none melden.")
    if operation == "status-before":
        if "\n@@clam\nnone\n" not in output or "\n@@lynis\nnone\n" not in output:
            sys.exit("Vor der Installation dürfen ClamAV und Lynis nicht vorhanden sein.")
    else:
        status = antivirus.parse_status(output)
        wanted = (("ClamAV", status.clamav_installed), ("Lynis", status.lynis_installed))
        missing = [name for name, installed in wanted[:1 if operation == "status-after-clamav" else 2] if not installed]
        if missing:
            sys.exit("In der Nachprüfung fehlt der Nachweis für: " + ", ".join(missing))
elif operation in ("install-clamav", "install-lynis"):
    section, program = ("clam", "ClamAV") if operation == "install-clamav" else ("lynis", "Lynis")
    # Der Installationsbefehl gibt den Nachweis nach den Paketmanager-Ausgaben aus.
    version = sys.stdin.read().strip().rpartition("\n")[2]
    status = antivirus.parse_status(f"@@{section}\n{version}")
    if not (status.clamav_installed or status.lynis_installed):
        sys.exit(f"Versionsnachweis für {program} fehlt.")
elif operation == "signatures-no-init":
    if antivirus.FRESHCLAM_NO_INIT not in sys.stdin.read().splitlines():
        sys.exit("Die Begründung für den Abbruch ohne systemd fehlt.")
else:
    print(antivirus.INSTALL_COMMANDS[operation])
PY
    )" "$1"
}

command_text() {
    if ! generated=$(shield_antivirus "$1") || [ -z "$generated" ]; then
        printf 'Befehl für %s konnte nicht erzeugt werden.\n' "$1" >&2
        return 1
    fi
    printf '%s\n' "$generated"
}

run_step() {
    container=$1
    step=$2
    command=$3
    expected=$4
    printf '\n===== %s: %s =====\n' "$container" "$step"
    if [ "$#" -eq 5 ]; then
        result=$(docker exec "$container" sh -c "$command" 2>&1)
        rc=$?
        printf '%s\n' "$result"
    else
        docker exec "$container" sh -c "$command" 2>&1
        rc=$?
    fi
    printf '[Rückgabewert: %s]\n' "$rc"
    if [ "$rc" -ne "$expected" ]; then
        printf 'Erwarteter Rückgabewert: %s\n' "$expected" >&2
        return 1
    fi
    if [ "$#" -eq 5 ]; then
        printf '%s\n' "$result" | shield_antivirus "$5"
    fi
}

if ! command -v docker >/dev/null 2>&1; then
    echo 'Docker fehlt. Erwartung: Die erste Erkennung meldet ClamAV und Lynis als nicht installiert. Die Paketinstallation muss mit Rückgabewert 0 enden und die Programmversion ausgeben. Die Signatur-Aktion muss ohne aktives systemd mit Rückgabewert 2 und einer klaren Begründung abbrechen. Die Nachprüfung muss beide Programme erkennen und den Init-Typ none nennen.'
    exit 1
fi

status=$(command_text status) || exit 1
clamav=$(command_text clamav) || exit 1
lynis=$(command_text lynis) || exit 1
signatures=$(command_text signatures) || exit 1

failed=0
for image in alpine:3.20 debian:12 ubuntu:24.04; do
    name="shield-nachstellen-$(printf '%s' "$image" | tr ':.' '--')-$$"
    if ! docker run -d --rm --name "$name" "$image" sh -c 'trap : TERM INT; sleep 86400 & wait'; then
        failed=1
        continue
    fi
    run_step "$name" 'Erkennung vor der Installation' "$status" 0 status-before || failed=1
    run_step "$name" 'ClamAV installieren und nachweisen' "$clamav" 0 install-clamav || failed=1
    if [ "${image%%:*}" = alpine ]; then
        # Alpine führt Lynis in keiner stabilen Paketquelle: Die Installation endet mit 1.
        run_step "$name" 'Lynis ist für Alpine nicht verfügbar' "$lynis" 1 || failed=1
        after=status-after-clamav
    else
        run_step "$name" 'Lynis installieren und nachweisen' "$lynis" 0 install-lynis || failed=1
        after=status-after
    fi
    run_step "$name" 'Signaturen aktualisieren und Auto-Update einschalten' "$signatures" 2 signatures-no-init || failed=1
    run_step "$name" 'Nachprüfung' "$status" 0 "$after" || failed=1
    docker rm -f "$name" >/dev/null || failed=1
done
exit "$failed"
