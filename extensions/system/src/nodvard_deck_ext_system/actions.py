"""Dienst neu starten: die einzige verändernde Aktion der Erweiterung „Server-Zustand“, durch das Aktions-Gate."""

from __future__ import annotations

from http import HTTPStatus
import asyncio
import hashlib
import pathlib
import re
import shlex
import socket
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Path, status
from nodvard_sdk import ActionResult, Actor, DryRunReport, Risk, root_helper_path
from nodvard_sdk.actions import REQUEST_WAIT_S, ActionRequest, ActionSpec
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext, Host

SERVICE_RESTART = "system.service_restart"

ACTION_SPECS = [
    ActionSpec(
        action_type=SERVICE_RESTART,
        label="Dienst neu starten",
        description="Startet einen systemd-Dienst auf einem Server neu (systemctl restart). Wichtige Systemdienste sind gesperrt.",
        icon="cpu",
        default_risk=Risk.MEDIUM,
        permissions=["hosts.execute"],
        host_bound=False,
        confirm_text="Der Dienst ist kurz nicht erreichbar. Fortfahren?",
    ),
]

# Erlaubt ist nur, was systemd als Einheitenname kennt (ohne Platzhalter wie * ? [ ]). Kein Bindestrich am Anfang, sonst
# läse `systemctl` den Namen als Option.
UNIT_RE = re.compile(r"[A-Za-z0-9@._:][A-Za-z0-9@._:-]{0,127}\.(?:service|socket|timer)")
MAX_HOST_ID_LEN = 64

# Sperrliste: Was sich nicht „mal eben“ neu starten lässt, ohne den Server oder den Weg dorthin zu kappen. Verglichen
# wird der Name ohne Endung und ohne Instanz („getty@tty1.service“ -> „getty“), klein geschrieben.
DENY_SSH = (frozenset({"ssh", "sshd"}), ("sshd-", "ssh-"))
DENY_SYSTEM = (frozenset({"dbus", "dbus-broker"}), ("systemd-", "dbus-"))
DENY_NETWORK = (frozenset({"networking", "networkmanager", "dhcpcd", "wpa_supplicant"}), ())
DENY_VIRTUALIZATION = (frozenset({"lxcfs", "pve-cluster", "pveproxy", "pvedaemon"}), ())
# Dashboard-Dienste mit aktuellem oder älterem Namen bleiben gesperrt, weil ihr Neustart die Oberfläche abschaltet.
# "nodvard" ist nur als ganzer Name gesperrt, damit andere Nodvard-Dienste neu startbar bleiben.
DENY_DASHBOARD = (frozenset({"nodvard"}), ("lattice", "nodvard-deck"))
# Server-Markierungen (Tags), die einen Server als Dashboard-Rechner kennzeichnen.
DASHBOARD_HOST_TAGS = ("dashboard", "lattice", "nodvard-deck")
# Vorgabe der Kennungsdatei einer Installation ohne Docker (gelesen aus `ctx.instance_file`) und ihr Dienst.
INSTANCE_FILE = "/etc/nodvard-deck/instance"
DECK_SERVICE = "nodvard-deck.service"
_INSTANCE_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
_SERVICE_RUNNING = "active|activating|deactivating|reloading|refreshing"
# Ein Neustart von Docker oder containerd nimmt alle Container mit, auf dem Dashboard-Server also auch das Dashboard.
DENY_ON_DASHBOARD_HOST = (frozenset({"docker", "containerd"}), ("docker-", "containerd-"))


def _matches(name: str, rule: tuple[frozenset[str], tuple[str, ...]]) -> bool:
    exact, prefixes = rule
    return name in exact or (bool(prefixes) and name.startswith(prefixes))


REFUSAL_SSH = "Der SSH-Dienst wird hier nicht neu gestartet – darüber erreicht das Dashboard den Server. Geht dabei etwas schief, ist er ausgesperrt."
REFUSAL_SYSTEM = "Systemdienste (systemd-…, dbus) werden hier nicht neu gestartet – das kann den ganzen Server lahmlegen."
REFUSAL_NETWORK = "Netzwerkdienste werden hier nicht neu gestartet – die Verbindung zum Server könnte abreißen."
REFUSAL_VIRTUALIZATION = "Dieser Dienst gehört zur Virtualisierung oder Verwaltung des Servers und wird hier nicht neu gestartet."
REFUSAL_DASHBOARD = "Das Dashboard startet sich nicht selbst neu – dabei würde diese Seite mitten in der Aktion wegbrechen."
REFUSAL_DASHBOARD_HOST = "Auf diesem Server läuft das Dashboard selbst. Ein Neustart von Docker würde auch das Dashboard beenden."
REFUSAL_UNKNOWN_HOST = (
    "Konnte nicht prüfen, ob auf diesem Server das Dashboard läuft (das Dashboard-Konto darf Docker dort nicht ohne "
    "„sudo“ ansprechen, oder Docker antwortet nicht) – Docker wird deshalb nicht neu gestartet. "
    "Tipp: Läuft hier das Dashboard, gib dem Server den Tag „dashboard“."
)

NO_ROOT = "@@noroot"
NO_ROOT_MESSAGE = (
    "Auf diesem Server fehlen die Rechte: das Dashboard ist dort nicht als root angemeldet, und „sudo“ ohne "
    "Passwort ist nicht eingerichtet. Bitte für den Dashboard-Benutzer einrichten und noch einmal versuchen."
)


class PayloadError(ValueError):
    pass


def _base_name(unit: str) -> str:
    return unit.rsplit(".", 1)[0].split("@", 1)[0].lower()


def validate_unit(value: Any) -> str:
    """Nur normale Dienst-, Socket- und Timer-Namen; `fullmatch`, damit auch ein angehängter Zeilenumbruch durchfällt."""
    if not isinstance(value, str) or UNIT_RE.fullmatch(value) is None:
        raise PayloadError("Ungültiger Dienstname – erlaubt sind nur Namen wie „nginx.service“.")
    return value


def deny_reason(unit: str, *, dashboard_host: bool | None) -> str | None:
    """Grund, warum `unit` nicht neu gestartet wird, sonst `None`; bei `dashboard_host=None` bleibt Docker gesperrt."""
    name = _base_name(unit)
    for rule, text in (
        (DENY_SSH, REFUSAL_SSH), (DENY_SYSTEM, REFUSAL_SYSTEM), (DENY_NETWORK, REFUSAL_NETWORK),
        (DENY_VIRTUALIZATION, REFUSAL_VIRTUALIZATION), (DENY_DASHBOARD, REFUSAL_DASHBOARD),
    ):
        if _matches(name, rule):
            return text
    if _matches(name, DENY_ON_DASHBOARD_HOST):
        if dashboard_host is None:
            return REFUSAL_UNKNOWN_HOST
        if dashboard_host:
            return REFUSAL_DASHBOARD_HOST
    return None


def is_restartable(unit: str, *, dashboard_host: bool | None = False) -> bool:
    """Darf `unit` grundsätzlich neu gestartet werden? Nur nach Namen, ohne Rückfrage beim Server (für die Knöpfe)."""
    try:
        validate_unit(unit)
    except PayloadError:
        return False
    return deny_reason(unit, dashboard_host=dashboard_host) is None


def needs_dashboard_check(unit: str) -> bool:
    return _matches(_base_name(unit), DENY_ON_DASHBOARD_HOST)


def validate_payload(payload: Any) -> tuple[str, str]:
    """`{"host_id": ..., "unit": ...}`, genau diese beiden Felder."""
    # Der Payload liegt zwischen Vorschlag und Ausführung in der Datenbank, deshalb prüft der Executor ihn noch einmal
    # streng. Der Befehl entsteht nur aus dem geprüften Einheitennamen (mit `shlex.quote`), nie aus mitgeschicktem Text.
    if not isinstance(payload, dict):
        raise PayloadError("Ungültige Aktion: Daten fehlen.")
    extra = sorted(set(payload) - {"host_id", "unit"})
    if extra:
        raise PayloadError(f"Ungültige Aktion: unerwartete Angaben ({', '.join(extra)}).")
    host_id = payload.get("host_id")
    if not isinstance(host_id, str) or not 1 <= len(host_id) <= MAX_HOST_ID_LEN or not host_id.isprintable() or host_id != host_id.strip():
        raise PayloadError("Ungültige Aktion: der Server fehlt.")
    return host_id, validate_unit(payload.get("unit"))


def as_root(command: str) -> str:
    """Führt `command` als root aus, direkt oder über `sudo -n` ohne Passwortabfrage; sonst Abbruch mit NO_ROOT."""
    # Auf manchen Servern (z. B. einem Raspberry Pi) ist das Dashboard nicht als root angemeldet. `sudo -n` fragt nie
    # nach einem Passwort, das niemand eintippen könnte; fehlt das Recht, gibt es NO_ROOT und keinen Neustart-Versuch.
    inner = shlex.quote(command)
    return (
        f"if [ \"$(id -u)\" -eq 0 ]; then sh -c {inner}; "
        f"elif sudo -n true 2>/dev/null; then sudo -n sh -c {inner}; "
        f"else echo '{NO_ROOT}'; exit 126; fi"
    )


HELPER = root_helper_path("system")
"""Das Hilfsskript dieses Moduls auf dem Server (`root-helper/system-root.sh`, eingerichtet vom Einrichtungsbefehl)."""
HELPER_RESTART_VERSION = 2
"""Ab dieser Version kennt das Hilfsskript `service-restart`."""
NO_ROOT_HELPER = "@@noroot-helper"
"""Zusätzlich zu NO_ROOT: Auf dem Server liegt ein Hilfsskript, das nicht das mitgelieferte ist."""
NO_ROOT_HELPER_UNREADABLE = "@@noroot-helper-unreadable"
"""Statt NO_ROOT_HELPER: Das Hilfsskript liegt da, der angemeldete Benutzer kann es aber nicht lesen."""
_RERUN = "Bitte den Server neu einrichten (Einrichtungsbefehl mit „Root-Rechte ohne Passwort“)."
NO_ROOT_HELPER_MESSAGE = f"Das Hilfsskript auf dem Server ist veraltet oder verändert, darum fehlen die root-Rechte. {_RERUN}"
NO_ROOT_HELPER_UNREADABLE_MESSAGE = (
    f"Das Hilfsskript auf dem Server lässt sich nicht lesen, darum fehlen die root-Rechte. {_RERUN}"
)


def _bundled_sha256(path: pathlib.Path) -> str | None:
    """sha256 des mitgelieferten Skripts, genau der Datei, die der Einrichtungsbefehl auf die Server legt."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


HELPER_SHA256 = _bundled_sha256(pathlib.Path(__file__).resolve().parents[2] / "root-helper" / "system-root.sh")


def restart_as_root(unit: str) -> str:
    """Neustart als root. Als root angemeldet direkt; sonst zuerst über das Hilfsskript (`sudo -n <skript>
    service-restart <dienst>`), wenn es Byte für Byte das mitgelieferte ist (sha256) und sudo es erlaubt; sonst über
    die volle sudo-Regel (`as_root`). Die Ausgabe ist in jedem Fall die von `restart_command`."""
    unit = validate_unit(unit)
    if HELPER_SHA256 is None:
        return as_root(restart_command(unit))
    helper = shlex.quote(HELPER)
    inner = shlex.quote(restart_command(unit))
    # Zuerst die Prüfsumme, die der angemeldete Benutzer selbst liest, ohne das Skript auszuführen: Ein verändertes oder
    # veraltetes Skript läuft nie, und ohne passendes Skript gibt es keinen sudo-Aufruf (jeder landet im Protokoll, ohne
    # sudo-Recht sogar als Mail an root). `version` prüft danach, ob sudo das Skript erlaubt; ohne Recht ist die Ausgabe
    # leer, der Vergleich scheitert, und es geht über die volle sudo-Regel weiter. Liegt ein unpassendes Skript da und sudo
    # erlaubt sonst nichts, sagt NO_ROOT_HELPER das, bei einem unlesbaren NO_ROOT_HELPER_UNREADABLE.
    matches = f"[ -x {helper} ] && [ \"$(sha256sum < {helper} 2>/dev/null)\" = \"{HELPER_SHA256}  -\" ]"
    return (
        f"if [ \"$(id -u)\" -eq 0 ]; then sh -c {inner}; "
        f"elif {matches} && [ \"$(sudo -n {helper} version 2>/dev/null)\" -ge {HELPER_RESTART_VERSION} ] 2>/dev/null; then "
        f"sudo -n {helper} service-restart {shlex.quote(unit)}; "
        f"elif sudo -n true 2>/dev/null; then sudo -n sh -c {inner}; "
        f"else echo '{NO_ROOT}'; if [ -e {helper} ] && ! {{ {matches}; }}; then if [ -r {helper} ]; then "
        f"echo '{NO_ROOT_HELPER}'; else echo '{NO_ROOT_HELPER_UNREADABLE}'; fi; fi; exit 126; fi"
    )


def restart_command(unit: str) -> str:
    """Neu starten, Rückgabewert festhalten, danach den Zustand nennen; `--` verhindert, dass ein Name als Option gilt."""
    quoted = shlex.quote(validate_unit(unit))
    return f"systemctl restart -- {quoted}; echo \"@@rc=$?\"; systemctl is-active -- {quoted}"


def deck_instance_file(ctx: ExtensionContext) -> str:
    """Pfad der Kennungsdatei aus den Einstellungen des Kerns; ein Kontext ohne den Wert (Tests) nimmt die Vorgabe."""
    return str(getattr(ctx, "instance_file", None) or INSTANCE_FILE)


def own_instance_id(instance_file: str) -> str | None:
    """Kennung dieser Installation aus der Kennungsdatei, `None` ohne Datei (Image) oder bei unbrauchbarem Inhalt."""
    try:
        with open(instance_file, encoding="ascii") as fh:
            line = fh.readline(256).strip()
    except (OSError, UnicodeError):
        return None
    return line if _INSTANCE_RE.fullmatch(line) else None


def hidden_by_parents(path: str) -> str:
    """Shell-Text, der `d=1` setzt, wenn ein Ordner über `path` nicht durchsucht werden kann: Ob es die Datei gibt,
    bleibt dann offen, und offen ist nie ein Nein."""
    parents = [str(p) for p in reversed(pathlib.PurePosixPath(path).parents) if str(p).startswith("/")]
    if not parents:
        return ""
    quoted = " ".join(shlex.quote(p) for p in parents)
    return (f'for a in {quoted}; do if [ -L "$a" ] && [ ! -e "$a" ]; then d=1; '
            'elif [ -d "$a" ] && [ ! -x "$a" ]; then d=1; fi; done; ')


def own_container_probe(container_id: str, instance_id: str | None = None, instance_file: str = INSTANCE_FILE) -> str:
    """Läuft das Dashboard auf dem Server? Antwort: `@@own`, `@@deck` (eine Deck-Installation, nicht sicher diese),
    `@@other` oder `@@unknown`."""
    # Im Image ist der Hostname des Dashboards die kurze Container-ID. `@@other` gilt nur, wenn Docker antwortet, den
    # Container nicht kennt und weder Kennungsdatei, ein Ordner, der sie verdecken kann, noch laufender Dienst von Deck
    # da sind; ohne Rechte, ohne erreichbaren Dienst oder ohne docker-Programm heißt es `@@unknown`, denn ein
    # abgestürzter dockerd lässt die Container unter containerd weiterlaufen. Bewusst ohne `sudo`-Rückweg: Die Abfrage
    # läuft mit den Rechten des Dashboard-Kontos und nimmt sich keine fremden dazu. Sicher erkannt wird ein Server mit
    # dem Tag „dashboard“.
    quoted = shlex.quote(container_id)
    inspect = f"docker inspect --format '{{{{.Id}}}}' {quoted}"
    missing = "*'No such object'*|*'No such container'*|*'No such image, container'*"
    docker = f'o=$({inspect} 2>&1) && echo @@own || case "$o" in {missing}) echo @@other;; *) echo @@unknown;; esac'
    path = shlex.quote(instance_file)
    same = f'i=; {{ read -r i <{path}; }} 2>/dev/null; [ "$i" = {shlex.quote(instance_id)} ] && m=1; ' if instance_id else ""
    return (
        f"d=0; m=0; if [ -e {path} ] || [ -L {path} ]; then d=1; fi; {hidden_by_parents(instance_file)}{same}"
        f'case "$(systemctl is-active {DECK_SERVICE} 2>/dev/null)" in {_SERVICE_RUNNING}) d=1;; esac; '
        f'if [ "$m" = 1 ]; then echo @@own; elif [ "$d" = 1 ]; then {inspect} >/dev/null 2>&1 && echo @@own || echo @@deck; '
        f"else {docker}; fi"
    )


async def is_dashboard_host(ctx: ExtensionContext, host: Host) -> bool | None:
    """Läuft das Dashboard auf `host`? `True` oder `False`, `None` wenn nicht feststellbar."""
    # Dieselbe Erkennung steht in Nodvard Shield (`patching.UpdateCenter._is_dashboard_host`), bewusst doppelt: Module
    # importieren einander nicht, und ins SDK gehört das nicht. Wer eine Stelle ändert, ändert die andere mit.
    if any(tag in DASHBOARD_HOST_TAGS for tag in host.tags):
        return True
    own = socket.gethostname().strip()
    if not own or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", own):
        return None
    try:
        path = deck_instance_file(ctx)
        result = await ctx.exec.run(host, own_container_probe(own, own_instance_id(path), path), timeout_s=20)
    except Exception:  # noqa: BLE001 - nicht erreichbar heißt: unbekannt, nicht "nein"
        return None
    if "@@own" in result.stdout:
        return True
    if "@@other" in result.stdout:
        return False
    return None


async def refusal_for(ctx: ExtensionContext, host: Host, unit: str) -> str | None:
    dashboard = await is_dashboard_host(ctx, host) if needs_dashboard_check(unit) else False
    return deny_reason(unit, dashboard_host=dashboard)


def host_name(host: Host) -> str:
    return host.display_name or host.name


def parse_restart_output(stdout: str) -> tuple[int | None, str]:
    """`@@rc=<n>` und die Zeile von `systemctl is-active` danach."""
    rc: int | None = None
    state = ""
    seen_rc = False
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if line.startswith("@@rc="):
            rc = int(line[5:]) if line[5:].isdigit() else None
            seen_rc = True
        elif seen_rc and line:
            state = line
    return rc, state


# `systemctl restart` meldet Erfolg, sobald der Dienst gestartet ist; ein Absturz Sekunden später fällt nur beim erneuten
# Lesen auf (`systemctl show`, ohne root). Gelesen wird bis `CHECK_TIMEOUT_S`; stabil ist ein Dienst erst nach zwei
# Lesungen im Abstand `CHECK_STABLE_S` ohne neuen Start (`NRestarts`, `MainPID`).
CHECK_TIMEOUT_S = 45
CHECK_INTERVAL_S = 3
CHECK_STABLE_S = 10
CHECK_CALL_TIMEOUT_S = 20
STATE_PROPS = "ActiveState,SubState,Result,NRestarts,MainPID,ExecMainStatus,Type"
LOG_HINT = "Das Protokoll des Dienstes zeigt den Grund."
CRASH_LOOP_TEXT = f"startet aber immer wieder neu (stürzt ab, systemd startet ihn erneut). {LOG_HINT}"
ONE_RESTART_NOTE = " Dabei ist er einmal neu gestartet (vielleicht war etwas noch nicht bereit)."


def state_command(unit: str) -> str:
    """Zustand der Einheit, nur lesend (braucht kein root)."""
    return f"systemctl show -p {STATE_PROPS} -- {shlex.quote(validate_unit(unit))}"


@dataclass(frozen=True)
class UnitState:
    active: str
    sub: str
    result: str
    restarts: int | None  # `NRestarts`, ab systemd 235; bei Sockets und Timern gibt es den Wert nicht
    main_pid: int | None
    exit_status: int | None
    type: str = ""


def _int(value: str | None) -> int | None:
    return int(value) if value is not None and value.isdigit() else None


def parse_state(stdout: str) -> UnitState | None:
    """`Schlüssel=Wert` je Zeile (`systemctl show`). `None`, wenn `ActiveState` fehlt."""
    values: dict[str, str] = {}
    for line in (stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    if not values.get("ActiveState"):
        return None
    return UnitState(
        active=values["ActiveState"].lower(), sub=values.get("SubState", "").lower(), result=values.get("Result", "").lower(),
        restarts=_int(values.get("NRestarts")), main_pid=_int(values.get("MainPID")), exit_status=_int(values.get("ExecMainStatus")),
        type=values.get("Type", "").lower(),
    )


def _failure_detail(st: UnitState) -> str:
    """Warum der Hauptprozess endete, kurz. `ExecMainStatus` ist bei einem Signal die Signalnummer, kein Exit-Code."""
    if st.result == "oom-kill":
        return "Speicher voll, vom System beendet"
    if st.result in ("signal", "core-dump"):
        return f"Signal {st.exit_status}" if st.exit_status else "durch ein Signal beendet"
    if st.result in ("timeout", "start-limit-hit"):
        return "Zeitüberschreitung beim Start" if st.result == "timeout" else "zu viele Startversuche"
    return f"Exit-Code {st.exit_status}" if st.exit_status else ""


def judge_state(st: UnitState, final: bool) -> tuple[bool, str] | None:
    """(läuft wie gewollt?, Satz) oder `None`, solange noch nicht klar ist, wie es ausgeht. Die Sätze schließen an
    „… neu gestartet –“ bzw. „… wurde neu gestartet,“ an."""
    if st.active == "failed":
        detail = _failure_detail(st)
        return False, f"ist aber gleich wieder ausgefallen (Zustand: failed{', ' + detail if detail else ''}). {LOG_HINT}"
    if st.active == "activating" and st.sub == "auto-restart":
        # Zwischen zwei Versuchen: Einmal kann eine Abhängigkeit noch nicht bereit sein. Bleibt es so, ist es eine
        # Schleife.
        return (False, CRASH_LOOP_TEXT) if final else None
    if st.active == "active":
        if st.sub == "exited":
            return True, "hat seine Aufgabe erledigt (aktiv, ohne laufenden Prozess)."
        return True, "läuft stabil."
    if st.active == "inactive":
        if st.result in ("success", ""):
            if st.type == "oneshot":
                return True, "hat seine Aufgabe erledigt (Dienst für einmalige Aufgaben)."
            return True, "hat sich gleich wieder ohne Fehler beendet. Soll er dauerhaft laufen, zeigt das Protokoll den Grund."
        detail = _failure_detail(st)
        return False, f"ist aber nicht mehr aktiv (Ergebnis: {st.result}{', ' + detail if detail else ''}). {LOG_HINT}"
    if not final:
        return None
    if st.active == "deactivating":
        return False, f"fährt aber gerade herunter (Zustand: deactivating). {LOG_HINT}"
    return True, f"startet noch (Zustand: {st.active}) – bitte später nachsehen."


async def check_after_restart(ctx: ExtensionContext, host: Host, unit: str) -> tuple[bool, str] | None:
    """Läuft der Dienst nach dem Neustart wie gewollt und bleibt er dabei? `None`: nicht prüfbar (keine Antwort)."""
    # Gezählt werden automatische Neustarts seit der ersten Lesung (`NRestarts`; fehlt der Wert, ein Wechsel von
    # `MainPID`). Einer wird hingenommen (die ruhige Beobachtung beginnt neu), erst der zweite ist eine Schleife.
    deadline = time.monotonic() + CHECK_TIMEOUT_S
    first: tuple[UnitState, float, int] | None = None  # erste ruhige Lesung, Zeit, Neustarts bis dahin
    baseline: UnitState | None = None
    last_pid: int | None = None
    pid_changes = 0
    while True:
        try:
            res = await ctx.exec.run(host, state_command(unit), timeout_s=CHECK_CALL_TIMEOUT_S)
            st = parse_state(res.stdout)
        except Exception:  # noqa: BLE001 - kurzer Aussetzer: weiter versuchen
            st = None
        now = time.monotonic()
        final = now >= deadline
        if st is not None:
            baseline = baseline or st
            if st.restarts is not None and baseline.restarts is not None:
                seen = max(0, st.restarts - baseline.restarts)
            else:  # alte systemd-Versionen: der Hauptprozess wechselt bei jedem Neustart
                if st.main_pid and last_pid and st.main_pid != last_pid:
                    pid_changes += 1
                seen = pid_changes
            if st.main_pid:
                last_pid = st.main_pid
            if seen >= 2:
                return False, CRASH_LOOP_TEXT
            if first is not None and seen > first[2]:
                first = None  # dazwischen neu gestartet: noch einmal ruhig beobachten
            verdict = judge_state(st, final)
            if verdict is not None and verdict[0] and seen:
                verdict = (True, verdict[1] + ONE_RESTART_NOTE)
            if verdict is not None:
                running = verdict[0] and st.active == "active" and st.sub != "exited"
                if not running:
                    return verdict
                if first is None:
                    first = (st, now, seen)  # erste ruhige Lesung: mindestens eine zweite muss folgen
                    if final:
                        return verdict
                elif now - first[1] >= CHECK_STABLE_S or final:
                    return verdict
            else:
                first = None
        elif final:
            return None
        await asyncio.sleep(CHECK_INTERVAL_S)


class SystemActionExecutor:
    """Erfüllt `nodvard_sdk.capabilities.ActionExecutor`."""

    action_types = frozenset({SERVICE_RESTART})

    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx

    async def _resolve(self, req: ActionRequest) -> tuple[Host, str]:
        host_id, unit = validate_payload(req.payload)
        if req.host_ref and req.host_ref != host_id:
            raise PayloadError("Ungültige Aktion: der Server passt nicht zum Vorschlag.")
        host = await self._ctx.hosts.get(host_id)
        if host is None:
            raise PayloadError("Server nicht gefunden.")
        if host.os_family != "linux":
            raise PayloadError("Dienste lassen sich nur auf Linux-Servern neu starten.")
        refusal = await refusal_for(self._ctx, host, unit)
        if refusal:
            raise PayloadError(refusal)
        return host, unit

    async def execute(self, req: ActionRequest) -> ActionResult:
        if req.action_type != SERVICE_RESTART:
            return ActionResult(success=False, error=f"Unbekannte Aktion '{req.action_type}'.")
        try:
            host, unit = await self._resolve(req)
        except PayloadError as exc:
            return ActionResult(success=False, error=str(exc))
        where = host_name(host)
        # Ohne root, Hilfsskript oder sudo meldet `restart_as_root` NO_ROOT, dann wird nichts ausgeführt.
        result = await self._ctx.exec.run(host, restart_as_root(unit), timeout_s=90)
        if NO_ROOT in (result.stdout or ""):
            lines = (result.stdout or "").splitlines()
            error = (
                NO_ROOT_HELPER_UNREADABLE_MESSAGE if NO_ROOT_HELPER_UNREADABLE in lines
                else NO_ROOT_HELPER_MESSAGE if NO_ROOT_HELPER in lines else NO_ROOT_MESSAGE
            )
            return ActionResult(success=False, exit_code=result.exit_code, error=error)
        rc, state = parse_restart_output(result.stdout)
        detail = {"host_id": host.id, "unit": unit, "state": state or None}
        if rc != 0:
            reason = (result.stderr or "").strip()[-500:] or f"systemctl meldet Fehler {rc if rc is not None else '(keine Antwort)'}"
            return ActionResult(success=False, exit_code=result.exit_code, error=f"{unit} auf {where} ließ sich nicht neu starten: {reason}", detail=detail)
        if state == "failed":
            return ActionResult(success=False, exit_code=result.exit_code, error=f"{unit} auf {where} wurde neu gestartet, ist aber gleich wieder ausgefallen (Zustand: failed). {LOG_HINT}", detail=detail)
        check = await check_after_restart(self._ctx, host, unit)
        if check is None:
            text = f"{unit} auf {where} neu gestartet – Zustand jetzt: {state or 'unbekannt'}. Prüfung danach nicht möglich (keine Antwort)."
            return ActionResult(success=True, exit_code=result.exit_code, output=text, detail=detail)
        ok, why = check
        detail["check"] = {"ok": ok, "text": why}
        if not ok:
            return ActionResult(success=False, exit_code=result.exit_code, error=f"{unit} auf {where} wurde neu gestartet, {why}", detail=detail)
        return ActionResult(success=True, exit_code=result.exit_code, output=f"{unit} auf {where} neu gestartet – Prüfung danach: {why}", detail=detail)

    async def dry_run(self, req: ActionRequest) -> DryRunReport | None:
        if req.action_type != SERVICE_RESTART:
            return None
        try:
            host, unit = await self._resolve(req)
        except PayloadError as exc:
            return DryRunReport(would_change=False, summary=str(exc))
        return DryRunReport(would_change=True, summary=f"Würde {unit} auf {host_name(host)} neu starten.")


class _RestartIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    unit: str


def build_action_router(ctx: ExtensionContext) -> APIRouter:
    """Die eine Route der Seite: prüft vorab dasselbe wie der Executor (damit Nutzer
    die Ablehnung sofort sehen) und schlägt dann ans Gate vor."""
    router = APIRouter()

    @router.post(
        "/hosts/{host_id}/services/restart",
        responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                   for code in (400, 404, 409, 422,)},
    )
    async def restart_service(
        payload: _RestartIn,
        host_id: str = Path(min_length=1, max_length=MAX_HOST_ID_LEN),
        actor: Actor = Depends(ctx.api.current_actor),  # noqa: B008
    ) -> dict[str, Any]:
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
        if host.os_family != "linux":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Dienste lassen sich nur auf Linux-Servern neu starten.")
        try:
            unit = validate_unit(payload.unit)
        except PayloadError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        refusal = await refusal_for(ctx, host, unit)
        if refusal:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=refusal)
        decision = await ctx.actions.propose(
            ActionRequest(
                action_type=SERVICE_RESTART,
                payload={"host_id": host.id, "unit": unit},
                host_ref=host.id,
                risk=Risk.MEDIUM,
                proposed_by=actor,
                reason=f"Dienst {unit} auf {host_name(host)} über die Seite „Server-Zustand“ neu gestartet.",
                correlation_id="system:restart",  # höchstens 36 Zeichen; Server und Dienst stehen im Payload
            ),
            wait_s=REQUEST_WAIT_S,
        )
        out: dict[str, Any] = {"action_id": decision.action_id, "status": decision.status.value, "risk": Risk.MEDIUM.value, "detail": decision.detail}
        if decision.status.value in ("succeeded", "failed"):
            row = await ctx.actions.result(decision.action_id)
            out["result"] = row.result if row is not None else None
        return out

    return router
