"""system-Extension: Zustand eines Linux-Servers mit SSH-Zugang auf einer Seite (Auslastung, Platten, Dienste, Updates)."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from functools import partial
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from nodvard_sdk import (
    Actor,
    Badge,
    ExtensionContext,
    FilePlace,
    GridSize,
    HealthReport,
    HostRequirementSpec,
    HostToolSpec,
    ListItem,
    ListView,
    NodvardExtension,
    PageSpec,
    Refresh,
    WidgetSpec,
)
from nodvard_sdk._system_warning_settings import AlarmRulesIn
from nodvard_sdk.capabilities import HostProvider
from nodvard_sdk.errors import error_message
from pydantic import BaseModel, ConfigDict, Field

from .actions import (
    ACTION_SPECS,
    SystemActionExecutor,
    build_action_router,
    is_dashboard_host,
    is_restartable,
    needs_dashboard_check,
)
from .alarm import host_rule_overrides, rules_for
from .demo import is_demo_host
from .demo import live_info as demo_live_info
from .demo import system_info as demo_system_info
from .dienste import UNIT_PATTERN, DiensteJobSpec, interval_min, selected_units
from .live import BOOT_TIME_SCRIPT, LIVE_SCRIPT, metrics_from_live, parse_boot_sample, parse_live
from .sysinfo import SCRIPT, apply_thresholds, parse_system_info, summary_findings
from .warnung import (
    DEFAULT_DISK_PERCENT,
    DEFAULT_INTERVAL_MIN,
    TEMP_LIMIT_MAX,
    TEMP_LIMIT_MIN,
    global_temp_limit,
    own_temp_limit,
    own_temp_limits,
    pending_metric_alarms,
    run_warnungen,
    temp_limit,
    warn_host_is_skipped,
)

# Das Lesende läuft über `ctx.exec.run()` und braucht deshalb `hosts.execute`; schreibend ist nur „Dienst neu starten“
# (`actions.py`), als Vorschlag ans Aktions-Gate.
_WIDGET_CACHE_S = 300
_WIDGET_PROVIDER_TIMEOUT_S = 5.0
_TONE_ORDER = {"danger": 0, "warn": 1, "good": 2, "neutral": 3}


class WidgetCache:
    """Zwischenspeicher des Widgets „Server-Zustand“; gilt nur, solange `key` (die Serverliste) gleich bleibt."""
    # Ein neuer Server oder Zugang soll nicht bis zu fünf Minuten fehlen.

    def __init__(self, ttl_s: float) -> None:
        self._ttl_s = ttl_s
        self._entry: tuple[float, Any, list[dict[str, Any]]] | None = None

    def get(self, key: Any, now: float) -> list[dict[str, Any]] | None:
        if self._entry is None:
            return None
        stored_at, stored_key, rows = self._entry
        return rows if stored_key == key and now - stored_at < self._ttl_s else None

    def put(self, key: Any, now: float, rows: list[dict[str, Any]]) -> None:
        self._entry = (now, key, rows)


def hosts_key(hosts: list[Any]) -> tuple[tuple[str, str, str, bool], ...]:
    """Woran das Widget erkennt, dass sich die Serverliste geändert hat: Kennung, Adresse, Name und An/Aus."""
    return tuple(sorted((str(h.id), str(h.address), str(h.display_name or h.name), switched_off(h)) for h in hosts))


def error_text(exc: BaseException) -> str:
    """Warum ein Server nicht antwortet, in einem Satz; Ausnahmen wie `TimeoutError` haben oft keinen Text."""
    if isinstance(exc, TimeoutError):  # auch asyncio.TimeoutError (seit Python 3.11 derselbe Typ)
        return "keine Antwort innerhalb der Zeitgrenze – ist der Server an?"
    if isinstance(exc, ConnectionRefusedError):
        return "Verbindung abgelehnt – läuft der SSH-Dienst?"
    return error_message(exc)


async def apply_provider_updates(
    ctx: ExtensionContext, host: Any, info: dict[str, Any], *, timeout_s: float | None = None,
) -> None:
    provider_id = getattr(host, "provider_ext_id", None)
    provider_ref = getattr(host, "provider_ref", None)
    if not provider_id or not provider_ref:
        return
    for provider in await ctx.capabilities.query(HostProvider):
        query = getattr(provider, "host_updates", None)
        if provider.provider_id != provider_id or query is None:
            continue
        ssh_security = dict.fromkeys(u["package"] for u in info.get("updates") or [] if u["security"])
        try:
            async with asyncio.timeout(timeout_s):
                packages = await query(provider_ref)
        except Exception as exc:  # noqa: BLE001
            ctx.logger.warning("Server-Zustand: Updates beim Anbieter nicht abrufbar (%s)", type(exc).__name__)
            info["updates"] = None
            info["updates_error"] = "Updates nicht abrufbar: Die Verbindung zum Anbieter ist gestört."
        else:
            if packages is None:
                if info.get("updates") is not None:
                    info["updates_source"] = "ssh"
                return
            info["updates"] = [{"package": name, "security": name in ssh_security} for name in packages]
            info.pop("updates_error", None)
            if getattr(packages, "note", None):
                info["updates_error"] = packages.note
        if ssh_security:
            info["ssh_security_updates"] = list(ssh_security)
        return


_KIND_WORDS = {"vm": "VM", "lxc": "LXC"}
_KIND_ORDER = {"Knoten": 0, "Server": 0, "VM": 1, "LXC": 2}


def kind_label(host: Any) -> str:
    """„Knoten“, „Server“, „VM“ oder „LXC“, bei Gästen mit dem Host dahinter („LXC auf pve1“); dieselben Wörter wie
    `kindLabel` in `extensions/_shared/frontend/src/hostKind.tsx`."""
    kind = getattr(host, "kind", None)
    word = _KIND_WORDS.get(kind or "")
    if word is None:
        return "Knoten" if kind in ("hypervisor", "node") else "Server"
    parent = (getattr(host, "metadata", None) or {}).get("parent_label")
    return f"{word} auf {parent}" if isinstance(parent, str) and parent else word


def _gone(host: Any) -> bool:
    return bool((getattr(host, "metadata", None) or {}).get("gone_since"))


def switched_off(host: Any) -> bool:
    """Laut Anbieter ausgeschaltet (gestoppt oder pausiert) oder dort nicht mehr vorhanden: dann gibt es nichts per SSH
    zu fragen."""
    return (getattr(host, "metadata", None) or {}).get("power_state") in ("stopped", "paused") or _gone(host)


def off_row(host: Any) -> dict[str, Any]:
    """Zeile für einen ausgeschalteten oder gelöschten Gast: neutral statt „nicht erreichbar“."""
    gone = _gone(host)
    return {
        "name": host.display_name or host.name, "host_id": host.id, "kind": kind_label(host),
        "summary": "beim Anbieter nicht mehr vorhanden" if gone else "ausgeschaltet",
        "badge": "nicht mehr vorhanden" if gone else "aus", "tone": "neutral",
    }


def widget_row(host: Any, info: dict[str, Any] | None, error: str | None) -> dict[str, Any]:
    """Eine Zeile des Widgets "Server-Zustand": schlimmster Befund zuerst."""
    name = host.display_name or host.name
    kind = kind_label(host)
    if info is None:
        return {
            "name": name, "host_id": host.id, "kind": kind, "summary": error or "nicht erreichbar",
            "badge": "nicht erreichbar", "tone": "danger",
            "reachable": False,
        }
    # Nach Schwere sortiert, damit Text und Ton vom selben (schlimmsten) Eintrag kommen.
    findings = sorted(info["findings"], key=lambda f: _TONE_ORDER.get(f["tone"], 2))
    tone = findings[0]["tone"] if findings else "good"
    mem_total, mem_available = info.get("mem_total"), info.get("mem_available")
    return {
        "name": name,
        "host_id": host.id,
        "kind": kind,
        "summary": findings[0]["text"] if findings else f"{info.get('os') or 'Linux'} – alles in Ordnung",
        "badge": "OK" if not findings else f"{len(findings)} Befund{'e' if len(findings) > 1 else ''}",
        "tone": tone,
        "reachable": True,
        # Auslastung zur Zeit der Abfrage (für die Server-Kacheln); None, wenn unbekannt.
        "cpu_percent": info.get("cpu_percent"),
        "mem_percent": (
            round(100 * (mem_total - mem_available) / mem_total)
            if isinstance(mem_total, int | float) and isinstance(mem_available, int | float) and mem_total > 0
            else None
        ),
    }


class SshMetricsProvider:
    """Messwerte für Linux-Server mit SSH-Zugang, auch für Gäste beim Anbieter."""
    # Live-Ansicht, Live-Ringe der Server-Seite und der Verlaufs-Sammler des Kerns teilen sich eine kurz
    # zwischengespeicherte Messung, statt den Server mehrfach parallel abzufragen.

    _LIVE_CACHE_S = 2.5
    _SAMPLE_CACHE_S = 10

    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def supports(self, host: Any) -> bool:
        return (
            host.os_family == "linux" and (
                is_demo_host(host) or (
                    bool(host.has_credential)
                    and getattr(host, "credential_kind", None) in (None, "ssh_key", "ssh_password")
                )
            )
        )

    async def metric_names(self) -> list[str]:
        return [
            "cpu_percent", "cpu_iowait_percent", "load_1", "load_5", "load_15",
            "mem_used_bytes", "mem_total_bytes", "swap_used_bytes", "swap_total_bytes",
            "net_in_bps", "net_out_bps", "disk_read_bps", "disk_write_bps", "disk_busy_percent",
            "temp_c", "root_used_bytes", "root_total_bytes", "uptime_s",
        ]

    async def live(self, host: Any, *, max_age_s: float | None = None) -> dict[str, Any]:
        if is_demo_host(host):
            if host.status.value != "up":
                raise ConnectionRefusedError("Beispiel-Server ist offline oder ausgeschaltet.")
            return demo_live_info(host)
        max_age = self._LIVE_CACHE_S if max_age_s is None else max_age_s
        lock = self._locks.setdefault(host.id, asyncio.Lock())
        async with lock:  # gleichzeitige Leser warten auf dieselbe Messung
            cached = self._cache.get(host.id)
            if cached and time.monotonic() - cached[0] < max_age:
                return cached[1]
            result = await self._ctx.exec.run(host, LIVE_SCRIPT, timeout_s=20)
            if "@@end" not in result.stdout:
                detail = result.stderr.strip() or f"Exit-Code {result.exit_code}"
                raise RuntimeError(f"Messung unvollständig: {detail}")
            live = parse_live(result.stdout, host=host)
            self._cache[host.id] = (time.monotonic(), live)
            return live

    async def boot_sample(self, host: Any) -> tuple[float | None, float | None] | None:
        result = await self._ctx.exec.run(host, BOOT_TIME_SCRIPT, timeout_s=10)
        if result.exit_code != 0:
            return None
        return parse_boot_sample(result.stdout, host)

    async def sample(self, host: Any) -> dict[str, float]:
        if switched_off(host):
            return {}
        live = await self.live(host, max_age_s=self._SAMPLE_CACHE_S)
        values = metrics_from_live(live)
        if (started := live.get("boot_time_s")) is not None:
            values["boot_time_s"] = float(started)
        if (uptime := live.get("boot_uptime_s")) is not None:
            values["boot_uptime_s"] = uptime
        return values

    def sample_demo(self, host: Any) -> dict[str, float]:
        if host.os_family != "linux" or not is_demo_host(host) or host.status.value != "up":
            return {}
        return metrics_from_live(demo_live_info(host))


class SystemFilePlaces:
    """Bietet bei einem Linux-Server mit SSH-Zugang `/var/log` an; das gibt es überall, es braucht keine Abfrage."""

    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx

    async def places_for_host(self, host_id: str) -> list[FilePlace]:
        host = await self._ctx.hosts.get(host_id)
        if host is None or host.os_family != "linux" or not host.has_credential:
            return []
        return [FilePlace(label="Protokolle", path="/var/log", icon="file-text", hint="Systemprotokolle dieses Servers")]


_NEVER = "0 0 31 2 *"  # 31. Februar: der Job existiert, läuft aber nie (Warnungen aus)

# Nur Teiler von 60 laufen als `*/N` gleichmäßig (`*/7` liefe um :56 und gleich wieder um :00); ein anderer Wert wird
# auf den nächstkleineren gesetzt.
_MINUTE_STEPS = (5, 6, 10, 12, 15, 20, 30)


def warn_interval_min(settings: dict[str, Any]) -> int:
    value = int(settings.get("warn_interval_min") or DEFAULT_INTERVAL_MIN)
    return max(step for step in _MINUTE_STEPS if step <= max(value, _MINUTE_STEPS[0]))


class _WarnJobSpec:
    """Prüft Messwerte, Platten und Temperaturen nach dem eingestellten Zeitplan."""

    id = "warnung"
    name = "Warnungen: Messwerte, Platte und Temperatur"
    params: dict[str, Any] = {}

    def __init__(
        self, ctx: ExtensionContext, settings: dict[str, Any], refresh: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._ctx = ctx
        self._refresh = refresh
        interval = warn_interval_min(settings)
        self.enabled = pending_metric_alarms(ctx) or any(settings.get(key, True) is not False for key in (
            "warn_disk_enabled", "warn_temp_enabled", "warn_metrics_enabled",
        ))
        self.schedule = f"*/{interval} * * * *" if self.enabled else _NEVER

    async def handler(self, **_: Any) -> dict[str, int]:
        result = await run_warnungen(self._ctx)
        if self._refresh is not None:
            await self._refresh()
        return result


def _thresholds(settings: dict[str, Any], host_id: str) -> tuple[int, int]:
    """(Plattenschwelle %, Temperaturschwelle °C dieses Servers), dieselben Werte wie bei den Warnungen."""
    return int(settings.get("warn_disk_percent") or DEFAULT_DISK_PERCENT), temp_limit(settings, host_id)


def _temp_limit_out(settings: dict[str, Any], host_id: str) -> dict[str, Any]:
    return {
        "host_id": host_id, "own_c": own_temp_limit(settings, host_id),
        "global_c": global_temp_limit(settings), "effective_c": temp_limit(settings, host_id),
    }


class _TempLimitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Pflichtfeld: nur ein ausdrückliches `null` nimmt die eigene Grenze heraus (dann gilt `warn_temp_c`).
    own_c: int | None = Field(..., ge=TEMP_LIMIT_MIN, le=TEMP_LIMIT_MAX, strict=True)


class _ServicesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    units: list[str] = Field(..., max_length=50)


class Extension(NodvardExtension):
    def __init__(self) -> None:
        self._warn_job_lock = asyncio.Lock()
        self._warn_schedule: str | None = None
        self._stopped = False

    async def _sync_warn_job(self, ctx: ExtensionContext, *, force: bool = False) -> None:
        async with self._warn_job_lock:
            if self._stopped:
                return
            spec = _WarnJobSpec(ctx, await ctx.settings.get(), partial(self._sync_warn_job, ctx))
            if force or spec.schedule != self._warn_schedule:
                await ctx.scheduler.register_job(spec)
                self._warn_schedule = spec.schedule

    async def on_settings_changed(self, ctx: ExtensionContext, values: dict[str, Any]) -> None:
        await self._sync_warn_job(ctx, force=True)
        await ctx.scheduler.register_job(DiensteJobSpec(ctx, values))

    async def on_stop(self, ctx: ExtensionContext) -> None:
        async with self._warn_job_lock:
            self._stopped = True

    async def setup(self, ctx: ExtensionContext) -> None:
        await self._sync_warn_job(ctx)
        await ctx.scheduler.register_job(DiensteJobSpec(ctx, await ctx.settings.get()))
        metrics = SshMetricsProvider(ctx)
        ctx.capabilities.provide(metrics)
        ctx.capabilities.provide(SystemFilePlaces(ctx))
        ctx.capabilities.provide(SystemActionExecutor(ctx))
        for spec in ACTION_SPECS:
            ctx.actions.register(spec)
        router = APIRouter()
        widget_cache = WidgetCache(_WIDGET_CACHE_S)
        widget_refresh = asyncio.Lock()

        async def _query(host: Any) -> dict[str, Any]:
            if switched_off(host):
                return off_row(host)
            if is_demo_host(host):
                if host.status.value == "down":
                    return widget_row(host, None, "Beispiel-Server ist offline")
                info = demo_system_info(host)
                apply_thresholds(info, *_thresholds(await ctx.settings.get(), host.id))
                info["findings"] = summary_findings(info)
                return widget_row(host, info, None)
            try:
                # Das äußere Zeitlimit (25 s) liegt über dem des SSH-Aufrufs (20 s), damit auch ein hängender
                # Verbindungsaufbau endet.
                with ctx.exec.read_access(host):
                    result = await asyncio.wait_for(ctx.exec.run(host, SCRIPT, timeout_s=20), timeout=25)
            except Exception as exc:  # noqa: BLE001 - ein Host darf die anderen nicht verstecken
                return widget_row(host, None, f"nicht erreichbar: {error_text(exc)}")
            if "@@os" not in result.stdout:
                return widget_row(host, None, "Abfrage fehlgeschlagen")
            info = parse_system_info(result.stdout, host=host)
            await apply_provider_updates(ctx, host, info, timeout_s=_WIDGET_PROVIDER_TIMEOUT_S)
            apply_thresholds(info, *_thresholds(await ctx.settings.get(), host.id))
            info["findings"] = summary_findings(info)
            return widget_row(host, info, None)

        @router.get("/widgets/health")
        async def health_widget() -> dict:
            """Alle Linux-Server mit SSH-Zugang, schlimmster zuerst; fünf Minuten zwischengespeichert."""
            # Je Server ein SSH-Aufruf mit 1 s CPU-Messung, das soll nicht bei jedem Refresh laufen.
            hosts = [h for h in await ctx.hosts.list() if h.os_family == "linux" and (h.has_credential or is_demo_host(h))]
            key = hosts_key(hosts)
            async with widget_refresh:
                cached = widget_cache.get(key, time.monotonic())
                if cached is not None:
                    return {"data": cached, "meta": {"cached": True}}
                rows = list(await asyncio.gather(*(_query(h) for h in hosts)))
                # Schlimmster zuerst, bei gleichem Zustand nach Art (Server, VM, LXC) wie die anderen Server-Listen.
                rows.sort(key=lambda r: (
                    _TONE_ORDER.get(r["tone"], 2), _KIND_ORDER.get(r["kind"].split(" ", 1)[0], 0), r["name"].lower(),
                ))
                widget_cache.put(key, time.monotonic(), rows)
            return {"data": rows, "meta": {"cached": False}}

        @router.get(
            "/hosts/{host_id}/live",
            responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                       for code in (400, 404, 409, 502,)},
        )
        async def host_live(host_id: str) -> dict:
            """Task-Manager-Ansicht: Kerne, Takt, Temperaturen, RAM, Platten, Netzwerkkarten, Dateisysteme, Top-Prozesse."""
            host = await ctx.hosts.get(host_id)
            if host is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
            if host.os_family != "linux":
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Live-Werte gibt es nur für Linux-Server.")
            if not host.has_credential and not is_demo_host(host):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Für „{host.display_name or host.name}“ ist kein SSH-Zugang eingerichtet. "
                    "Hinterlege ihn unter Einstellungen → Server & Zugänge.",
                )
            if is_demo_host(host):
                if host.status.value == "down":
                    raise HTTPException(status_code=502, detail="Beispiel-Server ist offline oder ausgeschaltet.")
                return {**demo_live_info(host), "host": {"id": host.id, "name": host.display_name or host.name}}
            try:
                live = await metrics.live(host)
            except Exception as exc:  # noqa: BLE001 - dem Nutzer zeigen, nicht als 500 verstecken
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Nicht erreichbar: {error_text(exc)}") from exc
            return {
                **{key: value for key, value in live.items() if key != "boot_uptime_s"},
                "host": {"id": host.id, "name": host.display_name or host.name},
            }

        @router.get(
            "/hosts/{host_id}/info",
            responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                       for code in (400, 404, 409, 422, 502,)},
        )
        async def host_info(host_id: str) -> dict:
            host = await ctx.hosts.get(host_id)
            if host is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
            if host.os_family != "linux":
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Die Seite „Server-Zustand“ gibt es nur für Linux-Server.")
            if not host.has_credential and not is_demo_host(host):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Für „{host.display_name or host.name}“ ist kein SSH-Zugang eingerichtet. "
                    "Hinterlege ihn unter Einstellungen → Server & Zugänge.",
                )
            if is_demo_host(host):
                if host.status.value == "down":
                    raise HTTPException(status_code=502, detail="Beispiel-Server ist offline oder ausgeschaltet.")
                info = demo_system_info(host)
            else:
                try:
                    result = await ctx.exec.run(host, SCRIPT, timeout_s=30)
                except Exception as exc:  # noqa: BLE001 - dem Nutzer zeigen, nicht als 500 verstecken
                    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Nicht erreichbar: {error_text(exc)}") from exc
                if "@@os" not in result.stdout:
                    detail = error_message(RuntimeError(result.stderr), "Abfrage fehlgeschlagen.")
                    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail)
                info = parse_system_info(result.stdout, host=host)
                await apply_provider_updates(ctx, host, info)
            settings = await ctx.settings.get()
            apply_thresholds(info, *_thresholds(settings, host.id))
            info["temp_warn_own_c"] = own_temp_limit(settings, host.id)
            info["findings"] = summary_findings(info)
            units = list(dict.fromkeys([*info["failed_units"], *info["running_units"]]))
            # Docker und containerd nur anbieten, wo dort nicht das Dashboard läuft (wie die Route, aber schon vor dem
            # Knopf). Gefragt wird nur, wenn so eine Einheit in der Liste steht; „nicht feststellbar“ gilt als gesperrt.
            dashboard = await is_dashboard_host(ctx, host) if any(needs_dashboard_check(u) for u in units) else False
            info["restartable_units"] = [u for u in units if is_restartable(u, dashboard_host=dashboard)]
            info["host"] = {"id": host.id, "name": host.display_name or host.name, "address": host.address}
            return info

        router.include_router(build_action_router(ctx))
        ctx.api.include_router(router, permission="hosts.execute", ssh_preflight=True)

        # Eigene Temperaturgrenze je Server (`warn_temp_by_host`, im Formular versteckt): lesen mit `hosts.read`,
        # ändern wie die übrigen Einstellungen mit `settings.write`.
        limit_read = APIRouter()
        limit_write = APIRouter()
        service_watch_lock = asyncio.Lock()
        host_not_found = {404: {"description": HTTPStatus.NOT_FOUND.phrase, "content": {"application/json": {}}}}

        async def _known_host(host_id: str) -> Any:
            host = await ctx.hosts.get(host_id)
            if host is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
            return host

        def _rules_out(settings: dict[str, Any], host_id: str | None = None) -> dict[str, Any]:
            own = host_id is not None and host_id in host_rule_overrides(settings)
            return {"rules": rules_for(settings, host_id), "own": own,
                    "enabled": settings.get("warn_metrics_enabled", True) is not False}

        @limit_read.get("/alarm-rules")
        async def get_alarm_rules() -> dict[str, Any]:
            return _rules_out(await ctx.settings.get())

        @limit_read.get("/hosts/{host_id}/alarm-rules", responses=host_not_found)
        async def get_host_alarm_rules(host_id: str) -> dict[str, Any]:
            host = await _known_host(host_id)
            return _rules_out(await ctx.settings.get(), host.id)

        async def _orphaned_overrides(key: str) -> set[str]:
            # Nur bereits gelesene Einträge prüfen. Inzwischen angelegte Server können neue Einträge speichern.
            overrides = (await ctx.settings.get()).get(key)
            if not isinstance(overrides, dict) or not overrides:
                return set()
            return overrides.keys() - {host.id for host in await ctx.hosts.list()}

        async def _save_rules(payload: AlarmRulesIn, actor: Actor, host_id: str | None = None) -> dict[str, Any]:
            values = {key: rule.model_dump() for key, rule in payload.rules.items()} if payload.rules is not None else None
            key = "warn_metric_rules" if host_id is None else "warn_metric_by_host"
            orphaned = await _orphaned_overrides(key) if host_id is not None else set()
            previous: Any = None
            saved: dict[str, Any] = {}

            def change(current: Any, target_id: str | None = None) -> dict[str, Any]:
                nonlocal previous, saved
                previous = current
                if target_id is None:
                    saved = values or {}
                    return saved
                saved = {
                    host: rules for host, rules in (current or {}).items() if host not in orphaned and host != target_id
                }
                if values is not None:
                    saved[target_id] = values
                return saved

            if host_id is None:
                await ctx.settings.update(key, change)
            else:
                host_id = await ctx.settings.update_for_host(key, host_id, change)
                if host_id is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
            settings = await ctx.settings.get()
            before = _rules_out({**settings, key: previous}, host_id)
            out = _rules_out({**settings, key: saved}, host_id)
            if before != out:
                try:
                    await ctx.audit.log(
                        action="ext_system.alarm_rules_changed", outcome="success",
                        target_type="host" if host_id else "extension", target_id=host_id or "system",
                        detail={"before": before, "after": out}, actor=actor,
                    )
                except Exception:  # noqa: BLE001
                    ctx.logger.warning("Protokolleintrag zu Alarm-Regeln fehlgeschlagen", exc_info=True)
            return out

        @limit_write.put("/alarm-rules")
        async def set_alarm_rules(payload: AlarmRulesIn, actor: Actor = Depends(ctx.api.current_actor)) -> dict[str, Any]:  # noqa: B008
            return await _save_rules(payload, actor)

        @limit_write.put("/hosts/{host_id}/alarm-rules", responses=host_not_found)
        async def set_host_alarm_rules(
            host_id: str, payload: AlarmRulesIn, actor: Actor = Depends(ctx.api.current_actor),  # noqa: B008
        ) -> dict[str, Any]:
            return await _save_rules(payload, actor, host_id)

        @limit_read.get("/hosts/{host_id}/temp-limit", responses=host_not_found)
        async def get_temp_limit(host_id: str) -> dict[str, Any]:
            """Ab welcher Temperatur dieser Server warnt: eigene Grenze (`own_c`, sonst null), allgemeine, gültige."""
            host = await _known_host(host_id)
            return _temp_limit_out(await ctx.settings.get(), host.id)

        @limit_write.put("/hosts/{host_id}/temp-limit", responses=host_not_found)
        async def set_temp_limit(
            host_id: str, payload: _TempLimitIn, actor: Actor = Depends(ctx.api.current_actor),  # noqa: B008
        ) -> dict[str, Any]:
            """Setzt die eigene Grenze dieses Servers; `own_c: null` nimmt sie heraus (dann gilt die allgemeine)."""
            orphaned = await _orphaned_overrides("warn_temp_by_host")
            before = None
            saved: dict[str, int] = {}

            def change(current: Any, target_id: str) -> dict[str, int]:
                nonlocal before, saved
                limits = own_temp_limits({"warn_temp_by_host": current})
                before = limits.get(target_id)
                saved = {k: v for k, v in limits.items() if k not in orphaned and k != target_id}
                if payload.own_c is not None:
                    saved[target_id] = payload.own_c
                return saved

            target_id = await ctx.settings.update_for_host("warn_temp_by_host", host_id, change)
            if target_id is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
            settings = await ctx.settings.get()
            out = _temp_limit_out({**settings, "warn_temp_by_host": saved}, target_id)
            if out["own_c"] != before:
                await _audit_temp_limit(target_id, before, out, actor)
            return out

        async def _audit_temp_limit(host_id: str, before: int | None, out: dict[str, Any], actor: Actor) -> None:
            try:
                await ctx.audit.log(
                    action="ext_system.temp_limit_changed", outcome="success", target_type="host", target_id=host_id,
                    detail={"own_c_before": before, "own_c": out["own_c"], "effective_c": out["effective_c"]}, actor=actor,
                )
            except Exception:  # noqa: BLE001 - die gespeicherte Grenze gilt auch ohne Protokollzeile
                ctx.logger.warning("Protokolleintrag zur Temperaturgrenze von %s fehlgeschlagen", host_id, exc_info=True)

        @limit_read.get(
            "/hosts/{host_id}/service-watch",
            responses={404: {"description": HTTPStatus.NOT_FOUND.phrase, "content": {"application/json": {}}}},
        )
        async def get_service_watch(host_id: str) -> dict[str, Any]:
            host = await _known_host(host_id)
            settings = await ctx.settings.get()
            return {"units": selected_units(settings).get(host.id, []),
                    "enabled": settings.get("warn_services_enabled", True) is not False,
                    "interval_min": interval_min(settings),
                    "excluded": warn_host_is_skipped(host, settings.get("warn_skip_hosts") or [])}

        @limit_write.put(
            "/hosts/{host_id}/service-watch",
            responses={code: {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                       for code in (400, 404)},
        )
        async def set_service_watch(
            host_id: str, payload: _ServicesIn, actor: Actor = Depends(ctx.api.current_actor),  # noqa: B008
        ) -> dict[str, Any]:
            host = await _known_host(host_id)
            if host.os_family != "linux":
                raise HTTPException(status_code=400, detail="Dienstprüfungen gibt es nur für Linux-Server.")
            if any(re.fullmatch(UNIT_PATTERN, unit) is None for unit in payload.units):
                raise HTTPException(status_code=422, detail="Bitte Dienstnamen wie nginx.service eingeben.")
            units = sorted(set(payload.units))
            before: list[str] = []

            def update_selection(raw: Any) -> dict[str, Any]:
                nonlocal before
                by_host = raw if isinstance(raw, dict) else {}
                before = selected_units({"warn_services_by_host": by_host}).get(host.id, [])
                updated = {key: value for key, value in by_host.items() if key in known}
                updated[host.id] = units
                return updated

            async with service_watch_lock:
                known = {h.id for h in await ctx.hosts.list()}
                await ctx.settings.update("warn_services_by_host", update_selection)
                if before != units:
                    try:
                        await ctx.audit.log(
                            action="ext_system.service_watch_changed", outcome="success", target_type="host",
                            target_id=host.id, detail={"units_before": before, "units": units}, actor=actor,
                        )
                    except Exception:
                        ctx.logger.warning("Protokolleintrag zur Dienstauswahl von %s fehlgeschlagen", host.id, exc_info=True)
                return await get_service_watch(host.id)

        ctx.api.include_router(limit_read, permission="hosts.read")
        ctx.api.include_router(limit_write, permission="settings.write")

        ctx.ui.register_page(
            PageSpec(
                id="system",
                path="/system",
                title="Server-Zustand",
                icon="cpu",
                nav_section="Infrastruktur",
                nav_order=40,
                component="SystemPage",
            )
        )
        ctx.ui.register_widget(
            WidgetSpec(
                id="health",
                title="Server-Zustand",
                icon="cpu",
                size=GridSize(w=2, h=2),
                refresh=Refresh(interval_s=300),
                data_endpoint="widgets/health",
                permissions=["hosts.execute"],
                view=ListView(
                    item=ListItem(
                        title="{{ name }}",
                        subtitle="{{ kind }} · {{ summary }}",
                        badge=Badge(text="{{ badge }}", tone="{{ tone }}"),
                    ),
                    empty_text="Keine Linux-Server mit SSH-Zugang",
                ),
            )
        )
        ctx.ui.register_host_tool(HostToolSpec(
            id="system", title="Server-Zustand", icon="cpu", category="monitoring",
            description="Live wie im Task-Manager: Kerne, Temperaturen, Platten, Netz, Prozesse – dazu Dienste und Updates",
            path="/system?host={host_id}", os_families=["linux"], permissions=["hosts.execute"], order=50,
        ))
        # Dienste neu starten geht über `sudo -n` (`actions.as_root`); der Einrichtungsbefehl bietet dafür „Root-Rechte
        # ohne Passwort“ an, „Verbindung prüfen“ testet es.
        ctx.ui.register_host_requirement(HostRequirementSpec(
            id="root", label="Root-Rechte (Server-Zustand)", needs_root=True, root_reason="Dienste neu starten", order=20,
        ))

    async def health(self, ctx: ExtensionContext) -> HealthReport:
        return HealthReport(healthy=True)
