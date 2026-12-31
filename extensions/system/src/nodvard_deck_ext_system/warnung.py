"""Warnungen zu Messwerten, Platten und Temperaturen."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from fractions import Fraction
from pathlib import Path
from sys import float_info
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from nodvard_sdk import Notification, Severity
from nodvard_sdk._system_warning_settings import (
    TEMP_LIMIT_MAX as TEMP_LIMIT_MAX,
    TEMP_LIMIT_MIN as TEMP_LIMIT_MIN,
    valid_temp_limit,
)
from nodvard_sdk.errors import NotificationNotDelivered

from .alarm import check_rules
from .live import alarm_values
from .sysinfo import DF_CMD, VIRT_CMD, _sections, important_disks, is_lxc, parse_disks

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext

# Der Zustand je Server bleibt in `data_dir/warnung-state.json` über Neustarts erhalten.
PAGE_PATH = "/ext/system/system"
STATE_FILE = "warnung-state.json"

DEFAULT_DISK_PERCENT = 85
DEFAULT_DISK_FREE_GB = 100
DISK_CRITICAL = 98
GB = 1024**3
DEFAULT_TEMP_C = 75
DEFAULT_INTERVAL_MIN = 10
HYSTERESIS = 5  # Prozentpunkte bzw. Grad, die der Wert wieder darunter liegen muss
REMIND_S = 24 * 3600
# Eine Temperatur meldet erst die zweite Messung in Folge über der Grenze, eine kurze Spitze (Backup, Update) bleibt
# still. Die Messung davor zählt nur, wenn sie höchstens `CONFIRM_WITHIN_S` zurückliegt (größter Prüfabstand 30 Min,
# dazwischen darf der Server einmal nicht antworten).
TEMP_CONFIRM = 2
CONFIRM_WITHIN_S = 2 * 3600
_PARALLEL_HOSTS = 6  # Server, die gleichzeitig abgefragt werden
_RUN_LOCKS: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()

# `DF_CMD` fragt keine Netzlaufwerke ab und hat eine Zeitgrenze, ein hängendes Laufwerk blockiert die Prüfung also nicht.
WARN_SCRIPT = VIRT_CMD + r"""echo @@stat0
grep '^cpu' /proc/stat
sleep 1
echo @@stat1
grep '^cpu' /proc/stat
echo @@mem
cat /proc/meminfo
echo @@load
cat /proc/loadavg
echo @@disks
{DF_CMD}
echo @@thermal
for z in /sys/class/thermal/thermal_zone*; do [ -r "$z/temp" ] || continue; echo "$(basename "$z")|$(cat "$z/type" 2>/dev/null)|$(cat "$z/temp" 2>/dev/null)"; done
echo @@vcgencmd
if command -v vcgencmd >/dev/null 2>&1; then vcgencmd measure_temp 2>/dev/null; fi
echo @@end
""".replace("{DF_CMD}", DF_CMD)

_VCGENCMD_RE = re.compile(r"temp\s*=\s*(-?\d+(?:\.\d+)?)")


# ---------------------------------------------------------------------------
# Lesen
# ---------------------------------------------------------------------------


def _plausible(celsius: float) -> bool:
    return -50.0 <= celsius <= 150.0


def parse_warn_output(text: str, *, host: Any = None) -> dict[str, Any]:
    """Ausgabe von `WARN_SCRIPT` als {"complete", "disks", "temps"}; fehlende oder unsinnige Werte fallen weg."""
    s = _sections(text)
    disks = important_disks(parse_disks(s.get("disks", []), allow_unknown_free=True))

    temps: list[dict[str, Any]] = []
    for line in s.get("thermal", []):
        parts = line.strip().split("|")
        raw = parts[2].strip().lstrip("-") if len(parts) == 3 else ""
        if not (raw.isascii() and raw.isdigit()):
            continue
        celsius = int(parts[2]) / 1000  # Millgrad
        if _plausible(celsius):
            temps.append({"sensor": parts[0], "label": parts[1].strip() or parts[0], "celsius": round(celsius, 1)})
    if not temps:  # Raspberry Pi ohne thermal_zone (selten): `vcgencmd` als Rückfall
        for line in s.get("vcgencmd", []):
            match = _VCGENCMD_RE.search(line)
            if match and _plausible(float(match.group(1))):
                temps.append({"sensor": "vcgencmd", "label": "Raspberry Pi", "celsius": round(float(match.group(1)), 1)})
                break
    result: dict[str, Any] = {"complete": "end" in s, "disks": disks, "temps": [] if is_lxc(s, host) else temps}
    metrics = alarm_values(text, host=host)
    if metrics:
        result["metrics"] = metrics
    if s.get("dfstatus"):
        result["df_status"] = s["dfstatus"][0].strip()
    return result


# ---------------------------------------------------------------------------
# Entscheiden (rein, ohne Netz)
# ---------------------------------------------------------------------------


def whole(value: float) -> int:
    """Kaufmännisch gerundet: Die Zahl, die in der Meldung steht, entscheidet auch."""
    return int(value + 0.5)


def _limits(value: float | Fraction, threshold: float, recovery: float | None, hysteresis: float = HYSTERESIS) -> tuple[bool, bool]:
    return value >= threshold, value <= (threshold - hysteresis if recovery is None else recovery)


def decide(
    entry: dict[str, Any] | None, value: float | Fraction, threshold: float, now: float, *, confirm: int = 1,
    recovery: float | None = None, hysteresis: float = HYSTERESIS,
    limits: tuple[bool, bool] | None = None,
) -> str | None:
    """Was tun bei diesem Messwert? "warn", "remind", "recover", "wait" (über der Grenze, aber noch nicht `confirm`
    Messungen in Folge) oder None."""
    # Hysterese: Nach einer Warnung gilt das Problem erst als behoben, wenn der Wert mindestens `HYSTERESIS` unter der
    # Schwelle liegt; ein pendelnder Wert meldet so nicht jedes Mal neu. Ein anhaltendes Problem erinnert nach `REMIND_S`.
    entry = entry or {}
    warning, recovered = limits or _limits(value, threshold, recovery, hysteresis)
    if not entry.get("alerting"):
        if not warning:
            return None
        return "warn" if _above_in_a_row(entry, threshold, now) + 1 >= confirm else "wait"
    if recovered:
        return "recover"
    if warning and now - float(entry.get("last_sent") or 0) >= REMIND_S:
        return "remind"
    return None


def _above_in_a_row(entry: dict[str, Any], threshold: float, now: float) -> int:
    """Wie viele Messungen direkt davor schon über dieser Grenze lagen (0, wenn die letzte zu lange her ist)."""
    above = entry.get("above")
    if not isinstance(above, int) or isinstance(above, bool) or above < 0:
        return 0
    # Wurde gegen eine andere Grenze gezählt, beginnt die Zählung neu.
    if entry.get("above_limit") != threshold:
        return 0
    return above if now - float(entry.get("above_at") or 0) <= CONFIRM_WITHIN_S else 0


def own_temp_limits(settings: dict[str, Any]) -> dict[str, int]:
    """Die eigenen Temperaturgrenzen je Server (`warn_temp_by_host`, Host-ID -> °C); Unbrauchbares fällt weg."""
    by_host = settings.get("warn_temp_by_host")
    if not isinstance(by_host, dict):
        return {}
    return {
        k: v for k, v in by_host.items()
        if isinstance(k, str) and valid_temp_limit(v)
    }


def own_temp_limit(settings: dict[str, Any], host_id: str) -> int | None:
    """Die eigene Temperaturgrenze dieses Servers oder None, dann gilt `warn_temp_c`."""
    return own_temp_limits(settings).get(host_id)


def global_temp_limit(settings: dict[str, Any]) -> int:
    return int(settings.get("warn_temp_c") or DEFAULT_TEMP_C)


def temp_limit(settings: dict[str, Any], host_id: str) -> int:
    """Die Grenze, ab der dieser Server warnt: seine eigene, sonst die allgemeine."""
    own = own_temp_limit(settings, host_id)
    return own if own is not None else global_temp_limit(settings)


# ---------------------------------------------------------------------------
# Meldungen
# ---------------------------------------------------------------------------


def _bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}".replace(".", ",").replace(",0 ", " ")
        value /= 1024
    return f"{n} B"


def disk_notification(
    kind: str, name: str, host_id: str, disk: dict[str, Any], threshold: int,
    *, reserve: int = DEFAULT_DISK_FREE_GB, note: str = "",
) -> Notification:
    percent = whole(disk["percent"])
    available = disk.get("available")
    limit = f"Warnung ab {threshold} %"
    if reserve and available is not None:
        limit += f" und unter {reserve} GB frei"
    if (reserve and available is not None) or threshold > DISK_CRITICAL:
        limit += f". Ab {DISK_CRITICAL} % immer"
    if kind == "recover":
        title = f"Speicher wieder im grünen Bereich: {disk['mount']} auf {name} bei {percent} %"
        if reserve and available is not None and available >= reserve * GB:
            body = f"Auf {disk['mount']} sind wieder {_bytes(available)} frei."
        else:
            body = f"{disk['mount']} ist nur noch zu {percent} % belegt ({limit})."
        severity = Severity.INFO
    else:
        title = f"Speicher fast voll: {disk['mount']} auf {name} bei {percent} %"
        body = (
            f"{disk['mount']} ({disk['device']}, {disk['fstype']}): {_bytes(disk['used'])} von {_bytes(disk['size'])} belegt"
        )
        if available is not None:
            space = _bytes(available)
            if available < reserve * GB and space in (f"{reserve} GB", _bytes(reserve * GB)):
                space = f"< {reserve} GB"
            body += f", noch {space} frei"
        body += f". {limit}."
        severity = Severity.WARNING
    return Notification(
        title=title, body=f"{body}\n{note}" if note else body, severity=severity,
        correlation_id=f"system-warnung:{host_id}:disk:{disk['mount']}",
        payload={"notification_type": "system.disk", "path": f"{PAGE_PATH}?host={host_id}", "tags": ["floppy_disk" if kind != "recover" else "white_check_mark"], "host_id": host_id},
    )


def temp_notification(
    kind: str, name: str, host_id: str, temp: dict[str, Any], threshold: int, *, several: bool, note: str = "", own: bool = False,
) -> Notification:
    degrees = whole(temp["celsius"])
    where = f" ({temp['label']})" if several else ""
    limit = f"Warnung ab {threshold} °C" + (", eigene Grenze dieses Servers" if own else "")
    if kind == "recover":
        title = f"{name} wieder im grünen Bereich: {degrees} °C{where}"
        body = f"Die Temperatur ist wieder auf {degrees} °C gesunken ({limit})."
        severity = Severity.INFO
    else:
        title = f"{name} ist heiß: {degrees} °C{where}"
        body = f"Sensor {temp['label']}: {degrees} °C. {limit}. Lüfter, Staub und Belüftung prüfen."
        severity = Severity.WARNING
    return Notification(
        title=title, body=f"{body}\n{note}" if note else body, severity=severity,
        correlation_id=f"system-warnung:{host_id}:temp:{temp['sensor']}",
        payload={"notification_type": "system.temperature", "path": f"{PAGE_PATH}?host={host_id}", "tags": ["fire" if kind != "recover" else "white_check_mark"], "host_id": host_id},
    )


# ---------------------------------------------------------------------------
# Lauf
# ---------------------------------------------------------------------------


def _valid_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if any(type(entry[key]) is not bool for key in ("alerting", "muted", "heard", "ok_pending", "removed_pending") if key in entry):
        return False
    if "above" in entry and (type(entry["above"]) is not int or entry["above"] < 0):
        return False
    if any(not isinstance(entry[key], str) or not 0 < len(entry[key]) <= 36
           for key in ("pending_push", "removed_push") if key in entry):
        return False
    for field in ("last_sent", "above_at", "above_limit", "sample_at", "since", "value"):
        if field in entry:
            value = entry[field]
            if type(value) not in (int, float) or not -float_info.max <= value <= float_info.max:
                return False
    retries = entry.get("retries", {})
    return isinstance(retries, dict) and all(
        isinstance(retry, dict) and isinstance(retry.get("id"), str) and isinstance(retry.get("severity"), str)
        for retry in retries.values()
    )


def _load(path: Path, logger: Any) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning("system-Warnungen: Zustandsdatei unlesbar (%s) -- fange neu an", exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("system-Warnungen: Zustandsdatei enthält kein Objekt")
        return {}
    state = {key: entry for key, entry in data.items() if _valid_entry(entry)}
    if len(state) != len(data):
        logger.warning("system-Warnungen: %d ungültige Zustandseinträge übersprungen", len(data) - len(state))
    for entry in state.values():
        # Eine offene Push-Zustellung setzt einen gespeicherten Alarm voraus.
        if "warn" in entry.get("retries", {}):
            entry["alerting"] = True
    return state


def _save(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def pending_metric_alarms(ctx: Any) -> bool:
    if ctx is None:
        return False
    state = _load(Path(str(ctx.data_dir)) / STATE_FILE, ctx.logger)
    return any(
        "|metric|" in key and (entry.get("alerting") or entry.get("ok_pending") or "recover" in entry.get("retries", {}))
        for key, entry in state.items()
    )


def warn_host_is_skipped(host: Any, skip: list[str]) -> bool:
    skipped = {s.strip().lower() for s in skip if isinstance(s, str) and s.strip()}
    return bool({host.id.lower(), host.name.lower(), (host.display_name or "").lower()} & skipped)


def warn_hosts(hosts: list[Any], skip: list[str]) -> list[Any]:
    """Linux-Server mit SSH-Zugang, die in den Einstellungen nicht ausgenommen sind."""
    return [
        h for h in hosts
        if h.os_family == "linux" and h.has_credential and not warn_host_is_skipped(h, skip)
    ]


async def _send(
    ctx: ExtensionContext, state: dict[str, Any], key: str, kind: str, notification: Notification,
    *, rule_version: list[int | bool] | None = None,
) -> bool | None:
    """True bei Wartungsfenstern, None bei Sendefehlern, sonst False."""
    entry = state.get(key, {})
    # Ohne gespeicherte Stufe lässt sich der alte Verlaufseintrag nicht sicher erneut zustellen.
    entry.pop("retry", None)
    retries = entry.get("retries", {})
    retry = retries.get(kind)
    severity = notification.severity.value
    if rule_version is not None and kind in ("warn", "remind", "unmute_warn"):
        rule_version = rule_version[:2]
    if retry is not None and (retry["severity"] != severity or retry.get("rule") != rule_version):
        del retries[kind]
        retry = None
    options = {"retry_notification_id": retry["id"]} if retry else {}
    try:
        result = await ctx.notify.send(notification, raise_on_failure=True, **options)
    except Exception as exc:  # noqa: BLE001 - eine Meldung darf den Job nicht abbrechen
        if isinstance(exc, NotificationNotDelivered) and exc.notification_id is not None:
            retries[kind] = {"id": exc.notification_id, "severity": severity}
            if rule_version is not None:
                retries[kind]["rule"] = rule_version
            state.setdefault(key, {})["retries"] = retries
        ctx.logger.warning("system-Warnungen: Meldung konnte nicht gesendet werden (%s)", type(exc).__name__)
        return None
    retries.pop(kind, None)
    if not retries:
        entry.pop("retries", None)
    return getattr(result, "suppressed", False) is True


async def _window_over(ctx: "ExtensionContext", host_id: str) -> bool:
    """Ist das Wartungsfenster für diesen Server vorbei? Im Zweifel ja: lieber einmal zu oft melden als eine verlieren."""
    try:
        return await ctx.notify.would_suppress(host_id=host_id) is not True
    except Exception:  # noqa: BLE001
        return True


async def _step(
    ctx: ExtensionContext, state: dict[str, Any], key: str, host_id: str, value: float | Fraction, threshold: int, now: float, build: Any,
    *, confirm: int = 1, recovery: float | None = None, rule_version: list[int | bool] | None = None,
    limits: tuple[bool, bool] | None = None,
) -> int:
    """Prüft einen Messwert gegen seinen Zustand, liefert die Zahl gesendeter Meldungen; `build(kind, note)` baut sie."""
    # Eine im Wartungsfenster stumm geschaltete Meldung (`muted`) wird nur still vermerkt; ist das Fenster vorbei und
    # das Problem noch da, kommt sie einmal hörbar nach. Eine gehörte Warnung bekommt immer eine gehörte Entwarnung.
    entry = state.get(key)
    retries = entry.get("retries", {}) if entry else {}
    retry = retries.get("warn")
    if confirm > 1 and retry is not None:
        # Ältere Temperaturwarnungen haben nur die Grenze aus der Bestätigung gespeichert.
        if retry.setdefault("rule", [entry.get("above_limit")]) != rule_version:
            entry = state[key] = {}
            retries = {}
    warning, recovered = limits or _limits(value, threshold, recovery)
    action = decide(entry, value, threshold, now, confirm=confirm, limits=(warning, recovered))
    stored_value = float(value) if isinstance(value, Fraction) else value
    if entry and warning and "warn" in retries:
        entry["value"] = stored_value
        if not await _window_over(ctx, host_id):
            return 0
        action = "warn"
    if "recover" in retries and recovered:
        action = "recover"
    sent = 0
    if action == "wait":
        # Über der Grenze, aber noch nicht oft genug in Folge: nur mitzählen.
        counted = _above_in_a_row(entry or {}, threshold, now)
        state[key] = {**(entry or {}), "above": counted + 1, "above_at": now, "above_limit": threshold, "value": stored_value}
        return 0
    if action in ("warn", "remind"):
        if action == "warn" and entry and not entry.get("alerting"):
            retries.pop("recover", None)
        note = "Die Warnung besteht weiterhin (Erinnerung nach 24 Stunden)." if action == "remind" else ""
        muted = await _send(ctx, state, key, action, build("warn", note), rule_version=rule_version)
        if muted is None:
            current = state.get(key, {})
            if action == "warn" and not current.get("alerting") and "warn" in current.get("retries", {}):
                # Der Verlaufseintrag ist gespeichert. Nur der Push bleibt offen.
                current.update(alerting=True, last_sent=now, muted=False, heard=False, ok_pending=False, value=stored_value)
            return 0
        heard = not muted or bool(entry and entry.get("heard") and action == "remind")
        state[key] = {"alerting": True, "last_sent": now, "muted": muted, "heard": heard,
                      "ok_pending": False, "value": stored_value}
        if action == "remind" and entry:
            pending_recovery = entry.get("retries", {}).get("recover")
            if pending_recovery is not None:
                state[key]["retries"] = {"recover": pending_recovery}
        return 1
    if action == "recover":
        warning_pending = retries.pop("warn", None) is not None
        muted = await _send(ctx, state, key, action, build("recover", ""), rule_version=rule_version)
        if muted is None:
            pending = state.get(key, {}).get("retries", {})
            if "recover" in pending and (confirm > 1 or warning_pending and not entry.get("heard")):
                state[key] = {"alerting": False, "retries": pending, "value": stored_value}
            return 0
        # Fiel die Entwarnung einer gehörten Warnung ins Fenster, kommt sie danach nach (`ok_pending`).
        state[key] = {"alerting": False, "last_sent": now, "muted": False, "heard": False,
                      "ok_pending": bool(muted and entry and entry.get("heard")), "value": stored_value}
        return 1
    if entry is None:
        return 0
    entry["value"] = stored_value
    if not entry.get("alerting"):
        # Unter der Grenze: die Zählung von vorn (`decide` liefert ohne Warnung über der Grenze nie None).
        for stale in ("above", "above_at", "above_limit"):
            entry.pop(stale, None)
        retries = entry.get("retries", {})
        retries.pop("warn", None)
        if not retries:
            entry.pop("retries", None)
    if entry.get("alerting") and warning and entry.get("muted") and await _window_over(ctx, host_id):
        # Im Fenster nur still gemeldet, Fenster vorbei, Problem besteht noch: einmal hörbar.
        note = "Das begann im Wartungsfenster (dort nur im Verlauf, ohne Push) und hält noch an."
        muted = await _send(ctx, state, key, "unmute_warn", build("warn", note), rule_version=rule_version)
        if muted is not None:
            entry.update(muted=muted, heard=not muted, last_sent=now)
            sent = 1
    elif not entry.get("alerting") and entry.get("ok_pending") and await _window_over(ctx, host_id):
        note = "Das wurde im Wartungsfenster wieder gut (dort nur im Verlauf, ohne Push)."
        muted = await _send(ctx, state, key, "unmute_recovery", build("recover", note), rule_version=rule_version)
        if muted is not None:
            entry["ok_pending"] = muted
            sent = 1
    return sent


async def _read_host(ctx: "ExtensionContext", host: Any, sem: asyncio.Semaphore) -> dict[str, Any] | None:
    """Messwerte eines Servers oder None, wenn er nicht antwortet; das ist keine Warnung, nur ein Log-Eintrag."""
    async with sem:
        try:
            # Das äußere Zeitlimit (40 s) liegt über dem des SSH-Aufrufs (30 s), damit auch ein hängender
            # Verbindungsaufbau endet.
            with ctx.exec.read_access(host, timeout_s=40):
                result = await asyncio.wait_for(ctx.exec.run(host, WARN_SCRIPT, timeout_s=30), timeout=40)
        except Exception as exc:  # noqa: BLE001 - ein Host darf die anderen nicht aufhalten
            ctx.logger.info("system-Warnungen: %s nicht erreichbar, übersprungen (%s)", host.name, str(exc) or type(exc).__name__)
            return None
    if "@@end" not in result.stdout:
        ctx.logger.info("system-Warnungen: %s lieferte keine vollständige Antwort, übersprungen", host.name)
        return None
    try:
        return parse_warn_output(result.stdout, host=host)
    except Exception as exc:  # noqa: BLE001 - verformte Ausgabe eines Servers darf die anderen nicht aufhalten
        ctx.logger.warning("system-Warnungen: Ausgabe von %s nicht lesbar, übersprungen (%s)", host.name, type(exc).__name__)
        return None


async def run_warnungen(ctx: ExtensionContext) -> dict[str, int]:
    path = (Path(str(ctx.data_dir)) / STATE_FILE).absolute()
    async with _RUN_LOCKS.setdefault(path, asyncio.Lock()):
        return await _run_warnungen(ctx, path)


async def _run_warnungen(ctx: ExtensionContext, path: Path) -> dict[str, int]:
    settings = await ctx.settings.get()
    disk_on = settings.get("warn_disk_enabled", True) is not False
    temp_on = settings.get("warn_temp_enabled", True) is not False
    metrics_on = settings.get("warn_metrics_enabled", True) is not False
    disk_limit = int(settings.get("warn_disk_percent") or DEFAULT_DISK_PERCENT)
    reserve = settings.get("warn_disk_free_gb")
    if type(reserve) is not int or not 0 <= reserve <= 100000:
        reserve = DEFAULT_DISK_FREE_GB
    state = _load(path, ctx.logger)
    all_hosts = await ctx.hosts.list()
    hosts = warn_hosts(all_hosts, settings.get("warn_skip_hosts") or [])
    # Zustand entfernter Server aufräumen, sonst wächst die Datei ewig.
    known = {h.id for h in all_hosts}
    for key in [k for k in state if k.split("|", 1)[0] not in known]:
        del state[key]

    checks_on = disk_on or temp_on or metrics_on
    candidates = [
        h for h in hosts if getattr(h.status, "value", h.status) != "down"
        and (getattr(h, "metadata", None) or {}).get("power_state") not in ("stopped", "paused")
        and not (getattr(h, "metadata", None) or {}).get("gone_since")
    ] if checks_on else []
    candidate_ids = {host.id for host in candidates}
    sent = 0
    for host in all_hosts:
        if host.id not in candidate_ids and any(k.startswith(f"{host.id}|metric|") for k in state):
            sent += await check_rules(ctx, state, host, {}, settings, time.time(), reset_missing=False)
    if not checks_on:
        _save(path, state)
        return {"checked": 0, "unreachable": 0, "notified": sent}

    for host in hosts:
        if host.id not in candidate_ids:
            ctx.logger.info("system-Warnungen: %s ist aus, übersprungen", host.name)
    sem = asyncio.Semaphore(_PARALLEL_HOSTS)
    readings = await asyncio.gather(*(_read_host(ctx, h, sem) for h in candidates))

    now = time.time()
    unreachable = 0
    for host, reading in zip(candidates, readings):
        if reading is None:
            sent += await check_rules(ctx, state, host, {}, settings, now)
            unreachable += 1
            continue
        name = host.display_name or host.name
        sent += await check_rules(ctx, state, host, reading.get("metrics", {}), settings, now)
        if reading.get("df_status") not in (None, "ok"):
            ctx.logger.warning("system-Warnungen: %s: Plattenbelegung nicht lesbar (%s), keine Platten-Prüfung", name, reading["df_status"])
        if disk_on:
            for disk in reading["disks"]:
                key = f"{host.id}|disk|{disk['mount']}"
                percent = whole(disk["percent"])
                free = disk.get("available")
                check_free = reserve > 0 and free is not None
                critical = percent >= DISK_CRITICAL
                warning, recovered = _limits(percent, disk_limit, None)
                if check_free:
                    warning &= free < reserve * GB
                    recovered |= free * 10 >= reserve * GB * 11
                recovered &= not critical
                sent += await _step(
                    ctx, state, key, host.id, percent, disk_limit, now,
                    lambda kind, note, d=disk: disk_notification(kind, name, host.id, d, disk_limit, reserve=reserve, note=note),
                    limits=(critical or warning, recovered),
                )
        if temp_on:
            several = len(reading["temps"]) > 1
            limit, own = temp_limit(settings, host.id), own_temp_limit(settings, host.id) is not None
            for temp in reading["temps"]:
                sent += await _step(
                    ctx, state, f"{host.id}|temp|{temp['sensor']}", host.id, whole(temp["celsius"]), limit, now,
                    lambda kind, note, t=temp, limit=limit, own=own: temp_notification(
                        kind, name, host.id, t, limit, several=several, note=note, own=own),
                    confirm=TEMP_CONFIRM, rule_version=[limit],
                )
    try:
        _save(path, state)
    except OSError as exc:
        ctx.logger.warning("system-Warnungen: Zustand konnte nicht gespeichert werden (%s)", exc)
    return {"checked": len(candidates) - unreachable, "unreachable": unreachable, "notified": sent}
