from __future__ import annotations

import asyncio
import re
import shlex
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from nodvard_sdk import ExtensionContext, Notification, Severity, log_job_message
from nodvard_sdk.errors import NodvardError, NotificationNotDelivered

from .warnung import HYSTERESIS, PAGE_PATH, _above_in_a_row, _load, _save, _window_over, decide, warn_host_is_skipped, warn_hosts

STATE_FILE = "dienste-state.json"
DEFAULT_INTERVAL_MIN = 2
INTERVALS = (1, 2, 5, 10, 15, 30)
UNIT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.@:\\-]{0,246}\.service"
_UNIT_RE = re.compile(UNIT_PATTERN)
_MAX_OUTPUT_BYTES = 64 * 1024
_REMINDER_NOTE = "Die Warnung besteht weiterhin (Erinnerung nach 24 Stunden)."
_run_lock = asyncio.Lock()
_unsaved_state: dict[Path, dict[str, Any]] = {}


def _window_warning_note(entry: dict[str, Any]) -> str:
    if entry.get("heard"):
        return "Die Erinnerung fiel ins Wartungsfenster. Der Ausfall hält noch an."
    return "Das begann im Wartungsfenster (dort nur im Verlauf, ohne Push) und hält noch an."


async def _send(
    ctx: "ExtensionContext", notification: Notification, entry: dict[str, Any],
    *, can_send: Callable[[], Awaitable[bool]] | None = None, pending_key: str = "pending_push",
    refresh_body: bool = False,
) -> bool | None:
    """Merkt die gespeicherte Meldung bei Push-Fehlern für den nächsten Versuch vor."""
    retry_id = entry.get(pending_key)
    try:
        if can_send is not None and not await can_send():
            return None
        if retry_id:
            updates = {"body": notification.body} if refresh_body else {}
            result = await ctx.notify.retry(
                retry_id, correlation_id=notification.correlation_id, raise_on_failure=True, **updates,
            )
        else:
            result = await ctx.notify.send(notification, raise_on_failure=True)
    except NotificationNotDelivered as exc:
        if exc.notification_id is not None:
            entry[pending_key] = exc.notification_id
        ctx.logger.warning("system-Warnungen: Push konnte nicht zugestellt werden")
        return None
    except Exception as exc:  # noqa: BLE001 - eine Meldung darf den Job nicht abbrechen
        ctx.logger.warning("system-Warnungen: Meldung konnte nicht gesendet werden (%s)", type(exc).__name__)
        return None
    muted = getattr(result, "suppressed", False) is True
    if retry_id and not muted:
        entry.pop(pending_key, None)
        if result is None:
            return None
    return muted


async def _step(
    ctx: "ExtensionContext", state: dict[str, Any], key: str, host_id: str, value: float, threshold: int, now: float, build: Any,
    *, confirm: int = 1, hysteresis: float = HYSTERESIS, can_send: Callable[[], Awaitable[bool]] | None = None,
    refresh_retry_body: bool = False,
) -> int:
    """Prüft einen Messwert gegen seinen Zustand, liefert die Zahl gesendeter Meldungen; `build(kind, note)` baut sie."""
    # Eine im Wartungsfenster stumm geschaltete Meldung (`muted`) wird nur still vermerkt; ist das Fenster vorbei und
    # das Problem noch da, kommt sie einmal hörbar nach. Eine gehörte Warnung bekommt immer eine gehörte Entwarnung.
    entry = state.get(key)
    action = decide(entry, value, threshold, now, confirm=confirm, hysteresis=hysteresis)
    sent = 0
    if action == "wait":
        # Über der Grenze, aber noch nicht oft genug in Folge: nur mitzählen.
        counted = _above_in_a_row(entry or {}, threshold, now)
        state[key] = {**(entry or {}), "above": counted + 1, "above_at": now, "above_limit": threshold, "value": value}
        return 0
    if action is None and entry is not None and not entry.get("alerting"):
        for stale in ("above", "above_at", "above_limit"):
            entry.pop(stale, None)
    if entry and entry.get("pending_push") and action not in ("warn", "recover"):
        entry["value"] = value
        if await _window_over(ctx, host_id):
            alerting = bool(entry.get("alerting"))
            note = ""
            if alerting:
                if entry.get("muted"):
                    note = _window_warning_note(entry)
                elif entry.get("pending_reminder"):
                    note = _REMINDER_NOTE
            muted = await _send(ctx, build("warn" if alerting else "recover", note), entry, can_send=can_send,
                                refresh_body=refresh_retry_body and alerting)
            if muted is False:
                entry.pop("pending_reminder", None)
                entry.update(last_sent=now, muted=False, heard=alerting, ok_pending=False)
                return 1
        return 0
    if action in ("warn", "remind"):
        next_entry = {"alerting": True, "last_sent": now, "value": value}
        was_muted = action == "remind" and bool(entry and entry.get("muted"))
        note = _REMINDER_NOTE if action == "remind" else ""
        if entry and was_muted:
            note = _window_warning_note(entry)
        muted = await _send(ctx, build("warn", note), next_entry, can_send=can_send)
        if next_entry.get("pending_push") and action == "remind":
            next_entry["pending_reminder"] = True
        if muted is not None or next_entry.get("pending_push"):
            next_entry.update(muted=muted is True or (muted is None and was_muted),
                              heard=muted is False or bool(entry and entry.get("heard")),
                              ok_pending=bool(muted is not False and entry and entry.get("ok_pending")))
            state[key] = next_entry
        return int(muted is not None)
    if action == "recover":
        next_entry = {"alerting": False, "last_sent": now, "muted": False, "heard": False, "value": value}
        muted = await _send(ctx, build("recover", ""), next_entry, can_send=can_send)
        # Fiel die Entwarnung einer gehörten Warnung ins Fenster, kommt sie danach nach (`ok_pending`).
        if muted is not None or next_entry.get("pending_push"):
            next_entry["ok_pending"] = bool(muted and entry and (entry.get("heard") or entry.get("ok_pending")))
            state[key] = next_entry
        return int(muted is not None)
    if entry is None:
        return 0
    entry["value"] = value
    if entry.get("alerting") and value >= threshold and entry.get("muted") and await _window_over(ctx, host_id):
        # Im Fenster nur still gemeldet, Fenster vorbei, Problem besteht noch: einmal hörbar.
        muted = await _send(ctx, build("warn", _window_warning_note(entry)),
                            entry, can_send=can_send)
        if muted is not None:
            entry.update(muted=muted, last_sent=now)
            if not muted:
                entry.update(heard=True, ok_pending=False)
            sent = 1
    elif not entry.get("alerting") and entry.get("ok_pending") and await _window_over(ctx, host_id):
        muted = await _send(ctx, build("recover", "Das wurde im Wartungsfenster wieder gut (dort nur im Verlauf, ohne Push)."),
                            entry, can_send=can_send)
        if muted is not None:
            entry["ok_pending"] = muted
            sent = 1
    return sent


def selected_units(settings: dict[str, Any]) -> dict[str, list[str]]:
    raw = settings.get("warn_services_by_host")
    if not isinstance(raw, dict):
        return {}
    return {
        host_id: sorted({u for u in units if isinstance(u, str) and _UNIT_RE.fullmatch(u)})[:50]
        for host_id, units in raw.items() if isinstance(host_id, str) and isinstance(units, list)
    }


def interval_min(settings: dict[str, Any]) -> int:
    value = settings.get("warn_services_interval_min", DEFAULT_INTERVAL_MIN)
    return value if type(value) is int and value in INTERVALS else DEFAULT_INTERVAL_MIN


def service_script(units: list[str]) -> str:
    commands = []
    for unit in units:
        commands.append(
            f"printf '%s\\n' {shlex.quote('@@unit:' + unit)}; "
            f"systemctl show --property=LoadState,ActiveState -- {shlex.quote(unit)} 2>/dev/null; echo @@rc=$?"
        )
    return "\n".join([*commands, "echo @@end\n"])


def parse_services(text: str, units: list[str]) -> dict[str, str]:
    if "@@end" not in text.splitlines():
        return {}
    result: dict[str, str] = {}
    unit = None
    values: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("@@unit:"):
            unit = line.removeprefix("@@unit:")
            values = {}
        elif line.startswith("@@rc="):
            if unit not in units:
                continue
            load = values.get("LoadState")
            if load == "not-found":
                result[unit] = "nicht gefunden"
            elif line == "@@rc=0" and load in {"loaded", "masked", "error", "bad-setting"}:
                active = values.get("ActiveState")
                if active in {"active", "reloading", "inactive", "failed", "activating", "deactivating", "maintenance"}:
                    result[unit] = "masked" if load == "masked" and active not in {"active", "reloading"} else active
            unit = None
        elif "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return result


def service_notification(
    kind: str, name: str, host_id: str, unit: str, status: str, severity: Severity, note: str,
) -> Notification:
    if kind == "recover":
        title = f"Dienst {unit} auf {name} läuft wieder"
        body = "Der überwachte Dienst ist wieder aktiv."
        severity = Severity.INFO
    elif kind == "removed":
        title = f"Dienst {unit} auf {name} wird nicht mehr überwacht"
        body = "Der Dienst wurde aus der Auswahl entfernt. Deck prüft seinen Zustand nicht mehr."
        severity = Severity.INFO
    else:
        title = f"Dienst {unit} auf {name} läuft nicht"
        if status == "nicht gefunden":
            body = "Der Dienst existiert auf dem Server nicht. Entferne ihn aus der Auswahl, prüfe den Namen oder installiere ihn."
        elif status == "masked":
            body = "Der Dienst ist maskiert und kann deshalb nicht gestartet werden. Hebe die Maskierung auf, wenn er laufen soll."
        else:
            label = {"inactive": "gestoppt", "failed": "fehlgeschlagen", "activating": "wird gestartet",
                     "deactivating": "wird gestoppt", "maintenance": "in Wartung"}.get(status, status)
            body = f"Der überwachte Dienst ist nicht aktiv (Zustand: {label}). Prüfe das Dienstprotokoll auf dem Server."
    return Notification(
        title=title, body=f"{body}\n{note}" if note else body, severity=severity,
        correlation_id=f"system-dienst:{host_id}:{unit}",
        payload={"notification_type": "system.service", "host_id": host_id, "unit": unit,
                 "path": f"{PAGE_PATH}?host={host_id}"},
    )


async def _read_services(ctx: ExtensionContext, host: Any, units: list[str], sem: asyncio.Semaphore) -> dict[str, str]:
    async with sem:
        try:
            with ctx.exec.read_access(host, timeout_s=40):
                result = await asyncio.wait_for(
                    ctx.exec.run(host, service_script(units), timeout_s=30, max_output_bytes=_MAX_OUTPUT_BYTES),
                    timeout=40,
                )
            return parse_services(result.stdout, units)
        except Exception as exc:  # noqa: BLE001
            ctx.logger.info("Dienstprüfung: %s nicht lesbar (%s)", host.name, type(exc).__name__)
            return {}


async def _can_send(ctx: ExtensionContext, host: Any, unit: str, *, expect_selected: bool = True) -> bool:
    settings = await ctx.settings.get()
    return (
        settings.get("warn_services_enabled", True) is not False
        and not warn_host_is_skipped(host, settings.get("warn_skip_hosts") or [])
        and (unit in selected_units(settings).get(host.id, [])) == expect_selected
    )


async def _remove_unselected(
    ctx: ExtensionContext, state: dict[str, Any], hosts: dict[str, Any], settings: dict[str, Any],
) -> int:
    sent = 0
    selection = selected_units(settings)
    for key, entry in list(state.items()):
        host_id, _, unit = key.partition("|service|")
        host = hosts.get(host_id)
        if host is None or not _UNIT_RE.fullmatch(unit):
            del state[key]
            continue
        if unit not in selection.get(host_id, []):
            settings = await ctx.settings.get()
            if settings.get("warn_services_enabled", True) is False:
                break
            selection = selected_units(settings)
        if unit in selection.get(host_id, []):
            entry.pop("removed_pending", None)
            entry.pop("removed_push", None)
            continue
        if (not warn_host_is_skipped(host, settings.get("warn_skip_hosts") or [])
                and (entry.get("alerting") or entry.get("ok_pending") or entry.get("pending_push"))):
            retrying = bool(entry.get("removed_push"))
            if (retrying or entry.get("removed_pending")) and not await _window_over(ctx, host_id):
                continue
            notification = service_notification("removed", host.display_name or host.name, host_id, unit, "", Severity.INFO, "")
            muted = await _send(
                ctx, notification, entry, pending_key="removed_push",
                can_send=lambda host=host, unit=unit: _can_send(ctx, host, unit, expect_selected=False),
            )
            if muted is None:
                if retrying and not entry.get("removed_push"):
                    del state[key]
                continue
            sent += 1
            if muted:
                entry["removed_pending"] = True
                continue
        del state[key]
    return sent


async def run_dienste(ctx: ExtensionContext) -> dict[str, int]:
    if _run_lock.locked():
        return {"checked": 0, "unreachable": 0, "notified": 0}
    async with _run_lock:
        settings = await ctx.settings.get()
        if settings.get("warn_services_enabled", True) is False:
            return {"checked": 0, "unreachable": 0, "notified": 0}
        selected = selected_units(settings)
        all_hosts = {h.id: h for h in await ctx.hosts.list()}
        hosts = [h for h in warn_hosts(list(all_hosts.values()), settings.get("warn_skip_hosts") or [])
                 if selected.get(h.id) and getattr(h.status, "value", h.status) != "down"
                 and not (getattr(h, "metadata", None) or {}).get("gone_since")
                 and (getattr(h, "metadata", None) or {}).get("power_state") not in ("stopped", "paused")]
        path = Path(str(ctx.data_dir)) / STATE_FILE
        state = _unsaved_state.get(path)
        if state is None:
            state = _load(path, ctx.logger)
        sem = asyncio.Semaphore(6)
        readings = await asyncio.gather(*(_read_services(ctx, h, selected[h.id], sem) for h in hosts))
        # Die Auswahl kann sich während der SSH-Abfragen ändern.
        current_settings = await ctx.settings.get()
        if current_settings.get("warn_services_enabled", True) is False:
            return {"checked": 0, "unreachable": 0, "notified": 0}
        checked = unreachable = 0
        now = time.time()
        try:
            sent = await _remove_unselected(ctx, state, all_hosts, current_settings)
            current_settings = await ctx.settings.get()
            if current_settings.get("warn_services_enabled", True) is False:
                return {"checked": 0, "unreachable": 0, "notified": sent}
            current_selection = selected_units(current_settings)
            current_skip = current_settings.get("warn_skip_hosts") or []
            severity = current_settings.get("warn_services_severity", "critical")
            severity = Severity(severity if severity in {"info", "warning", "critical"} else "critical")
            for host, reading in zip(hosts, readings):
                if warn_host_is_skipped(host, current_skip):
                    continue
                requested = set(selected[host.id]).intersection(current_selection.get(host.id, []))
                missing = requested - reading.keys()
                if missing:
                    unreachable += 1
                    log_job_message(f"{host.display_name or host.name}: Keine Messung für {', '.join(sorted(missing))}")
                for unit, status in reading.items():
                    if unit not in requested:
                        continue
                    key = f"{host.id}|service|{unit}"
                    checked += 1
                    sent += await _step(
                        ctx, state, key, host.id,
                        0 if status in {"active", "reloading"} else 1, 1, now,
                        lambda kind, note, unit=unit, status=status, host=host: service_notification(
                            kind, host.display_name or host.name, host.id, unit, status, severity, note),
                        hysteresis=1, can_send=lambda host=host, unit=unit: _can_send(ctx, host, unit),
                        refresh_retry_body=True,
                    )
        finally:
            try:
                _save(path, state)
            except OSError as exc:
                _unsaved_state[path] = state
                ctx.logger.warning("Dienstprüfung: Zustand konnte nicht gespeichert werden (%s)", exc)
            else:
                _unsaved_state.pop(path, None)
        return {"checked": checked, "unreachable": unreachable, "notified": sent}


class DiensteJobSpec:
    id = "dienste"
    name = "Ausgewählte Dienste prüfen"

    def __init__(self, ctx: ExtensionContext, settings: dict[str, Any]) -> None:
        self._ctx = ctx
        self.params: dict[str, Any] = {}
        self.enabled = settings.get("warn_services_enabled", True) is not False
        self.schedule = f"*/{interval_min(settings)} * * * *" if self.enabled else "0 0 31 2 *"

    async def handler(self, **_: Any) -> dict[str, int]:
        result = await run_dienste(self._ctx)
        if not result["checked"] and result["unreachable"]:
            raise NodvardError("Kein ausgewählter Dienst konnte geprüft werden.")
        return result
