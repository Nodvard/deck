"""Alarm-Regeln für die Linux-Messwerte."""

from __future__ import annotations

from fractions import Fraction
from functools import partial
from typing import Any

from nodvard_sdk import Notification, Severity
from nodvard_sdk._system_warning_settings import AlarmRule, AlarmRulesIn

LABELS = {"cpu": "CPU", "load": "Last je Kern", "ram": "RAM", "swap": "Swap"}
NOTIFICATION_TYPES = {"cpu": "system.cpu", "load": "system.load", "ram": "system.ram", "swap": "system.swap"}


def template() -> dict[str, dict[str, Any]]:
    return {
        "cpu": AlarmRule(threshold=90, duration_min=10, recovery=80).model_dump(),
        "load": AlarmRule(threshold=100, duration_min=10, recovery=80).model_dump(),
        "ram": AlarmRule(threshold=90, duration_min=10, recovery=85).model_dump(),
        "swap": AlarmRule(threshold=80, duration_min=20, recovery=60).model_dump(),
    }


def host_rule_overrides(settings: dict[str, Any]) -> dict[str, Any]:
    by_host = settings.get("warn_metric_by_host")
    return by_host if isinstance(by_host, dict) else {}


def rules_for(settings: dict[str, Any], host_id: str | None = None) -> dict[str, dict[str, Any]]:
    rules = template()
    sources = [settings.get("warn_metric_rules")]
    if host_id is not None:
        sources.append(host_rule_overrides(settings).get(host_id))
    for source in sources:
        if isinstance(source, dict):
            try:
                parsed = AlarmRulesIn(rules=source)
            except ValueError:
                continue
            rules.update({key: rule.model_dump() for key, rule in (parsed.rules or {}).items()})
    return rules


def notification(
    kind: str, note: str, *, host: Any, metric: str, value: float, rule: dict[str, Any], disabled: bool = False,
) -> Notification:
    label = LABELS[metric]
    name = host.display_name or host.name
    shown = f"{value:.1f}".replace(".", ",")
    if kind == "recover":
        title = f"Entwarnung: {label} auf {name}"
        body = f"{label} liegt bei {shown} %. Entwarnung bis {rule['recovery']} %."
        severity = Severity.INFO
    else:
        title = f"{label} auf {name} zu hoch: {shown} %"
        body = f"{label} liegt seit mindestens {rule['duration_min']} Minuten bei {rule['threshold']} % oder darüber."
        severity = Severity(rule["severity"])
    if disabled:
        note = "Die Regel wurde abgeschaltet."
    return Notification(
        title=title, body=f"{body}\n{note}" if note else body, severity=severity,
        correlation_id=f"system-alarm:{host.id}:{metric}",
        payload={"notification_type": NOTIFICATION_TYPES[metric], "host_id": host.id,
                 "path": f"/ext/system/system?host={host.id}"},
    )


async def check_rules(
    ctx: Any, state: dict[str, Any], host: Any, values: dict[str, float | Fraction], settings: dict[str, Any], now: float,
    *, reset_missing: bool = True,
) -> int:
    from .warnung import _step

    interval = int(settings.get("warn_interval_min") or 10) * 60
    sent = 0
    for metric, rule in rules_for(settings, host.id).items():
        key = f"{host.id}|metric|{metric}"
        entry = state.get(key, {})
        enabled = settings.get("warn_metrics_enabled", True) is not False and rule["enabled"]
        config = [rule["threshold"], rule["duration_min"]]
        rule_version = [*config, rule["recovery"], not enabled]
        value = values.get(metric)
        if not enabled:
            if entry.get("alerting") or entry.get("ok_pending") or "recover" in entry.get("retries", {}):
                sent += await _step(
                    ctx, state, key, host.id, 0, rule["threshold"], now,
                    partial(notification, host=host, metric=metric, value=entry.get("value", 0), rule=rule, disabled=True),
                    recovery=rule["recovery"], rule_version=rule_version,
                )
            else:
                state.pop(key, None)
            continue
        if entry.get("ok_pending"):
            recovered = entry.get("value", rule["recovery"])
            sent += await _step(
                ctx, state, key, host.id, min(recovered, rule["recovery"]), rule["threshold"], now,
                partial(notification, host=host, metric=metric, value=recovered, rule=rule), recovery=rule["recovery"],
                rule_version=rule_version,
            )
            if entry.get("ok_pending"):
                entry.pop("since", None)
                continue
        if value is None:
            if reset_missing:
                entry.pop("since", None)
            continue
        state[key] = entry
        retry = entry.get("retries", {}).get("warn")
        retry_config = retry.setdefault("rule", entry.get("config")) if retry else None
        changed_while_pending = retry is not None and retry_config != config
        if (not entry.get("alerting") or changed_while_pending) and value >= rule["threshold"]:
            last = entry.get("sample_at", now)
            if entry.get("config") != config or not 0 <= now - last <= interval * 1.5:
                entry.pop("since", None)
            entry.setdefault("since", now)
            entry.update(sample_at=now, config=config, value=float(value))
            if now - entry["since"] < rule["duration_min"] * 60:
                continue
        else:
            entry.pop("since", None)
        sent += await _step(
            ctx, state, key, host.id, value, rule["threshold"], now,
            partial(notification, host=host, metric=metric, value=float(value), rule=rule), recovery=rule["recovery"],
            rule_version=rule_version,
        )
    return sent
