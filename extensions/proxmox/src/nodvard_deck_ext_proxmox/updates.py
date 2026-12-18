"""Liest wartende Pakete und Kernel-Stand je Knoten und kennzeichnet bei Fehlern den letzten bekannten Stand."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .config import build_connectors
from .connector import ProxmoxApiError
from .package_list import SIZE_LIMIT, partial_package_note

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext

KERNEL_PACKAGE_RE = re.compile(r"^(proxmox|pve)-kernel-")
# Konkretes, installierbares Kernel-Image ("proxmox-kernel-6.8.12-4-pve-signed", älter: "pve-kernel-5.15.108-1-pve"), im
# Gegensatz zu Meta-Paketen wie "proxmox-kernel-6.8", die nur auf das neueste Image zeigen.
KERNEL_IMAGE_RE = re.compile(r"^(?:proxmox|pve)-kernel-(\d+\.\d+\.\d+-\d+)-pve(?:-signed)?$")


# Proxmox startet den nächtlichen Check (`pve-daily-update.timer`) mit zufälliger Verzögerung von mehreren Stunden; zwei
# gesunde Läufe liegen bis zu rund 29 Stunden auseinander. Erst deutlich darüber gilt der Check als ausgeblieben.
CHECK_STALE_AFTER_S = 36 * 3600
# Die Paketdetails belegen höchstens 32 MiB JSON-Nutzdaten.
MAX_SNAPSHOT_NODES = 128
MAX_SNAPSHOT_BYTES = 256 * 1024
MAX_RESPONSE_PACKAGE_BYTES = 64 * 1024 * 1024
KERNEL_FIELDS = ("running_kernel", "newest_kernel", "reboot_pending", "kernel_observed_at")


@dataclass(frozen=True)
class UpdateSnapshot:
    summary: dict[str, Any]
    details: dict[str, Any] | None
    kernel: dict[str, Any]


def check_age(last_check: Any, now: float | None = None) -> tuple[int | None, bool]:
    """-> (Alter des letzten Prüflaufs in Sekunden, ob er länger als `CHECK_STALE_AFTER_S` her ist). Ohne (lesbare)
    Zeitangabe: (None, False), denn "kein Lauf gefunden" ist etwas anderes als "alt"."""
    if isinstance(last_check, bool) or not isinstance(last_check, int | float):
        return None, False
    age = max(0, int((time.time() if now is None else now) - last_check))
    return age, age > CHECK_STALE_AFTER_S


def version_key(version: str) -> tuple[int, ...]:
    """"6.8.12-4" -> (6, 8, 12, 4). Reicht für Kernel-Versionen; nicht-numerische Teile werden ignoriert statt zu raten."""
    return tuple(int(part) for part in re.split(r"[.-]", version) if part.isdigit())


def newest_installed_kernel(versions: list[dict[str, Any]]) -> str | None:
    installed = [
        match.group(1)
        for row in versions
        if row.get("CurrentState") == "Installed" and (match := KERNEL_IMAGE_RE.match(str(row.get("Package") or "")))
    ]
    return max(installed, key=version_key) if installed else None


def summarize(count: int, kernel_update: bool, reboot_pending: bool, newest_kernel: str | None) -> tuple[str, str, str]:
    """-> (Zusammenfassung, Badge-Text, Ton). Ein ausstehender Neustart wiegt schwerer
    als wartende Pakete: der laufende Kernel ist dann schon veraltet."""
    parts: list[str] = []
    if reboot_pending:
        parts.append(f"Neustart ausstehend: Kernel {newest_kernel} installiert, läuft noch nicht")
    if count:
        text = f"{count} Update{'s' if count != 1 else ''} verfügbar"
        if kernel_update:
            text += ", darunter ein neuer Kernel (danach Neustart nötig)"
        parts.append(text)
    if not parts:
        return "Auf dem neuesten Stand", "aktuell", "good"
    badge = "Neustart" if reboot_pending else f"{count} Update{'s' if count != 1 else ''}"
    return " · ".join(parts), badge, "warn"


def _partial_label(coverage: str, reboot_pending: bool, newest_kernel: str | None) -> tuple[str, str]:
    if not reboot_pending:
        return coverage, "unvollständig"
    reboot, badge, _ = summarize(0, False, reboot_pending, newest_kernel)
    return f"{coverage} · {reboot}", f"{badge} · unvollständig"


def _unavailable(
    conn_name: str, node_name: str, error: str, previous: UpdateSnapshot | None, *, details: bool,
) -> dict[str, Any]:
    if previous is not None:
        saved = previous.summary
        kernel = previous.kernel
        package_details = previous.details if details else None
        stamp = datetime.fromtimestamp(saved["observed_at"], UTC).strftime("%d.%m.%Y %H:%M:%S UTC")
        missing_details = details and package_details is None and bool(saved["count"])
        label = saved["summary"]
        if kernel["kernel_observed_at"] != saved["kernel_observed_at"]:
            label, _, _ = summarize(saved["count"], saved["kernel_update"], kernel["reboot_pending"], kernel["newest_kernel"])
            kernel_stamp = datetime.fromtimestamp(kernel["kernel_observed_at"], UTC).strftime("%d.%m.%Y %H:%M:%S UTC")
            label += f" · Kernel-Stand vom {kernel_stamp}"
        summary = f"Stand von {stamp}: {label} · Nicht abrufbar: {error}"
        package_stamp = package_details["observed_at"] if package_details is not None else None
        if package_stamp is not None and package_stamp != saved["observed_at"]:
            formatted = datetime.fromtimestamp(package_stamp, UTC).strftime("%d.%m.%Y %H:%M:%S UTC")
            summary += f" · Paketliste vom {formatted}"
        if missing_details:
            summary += " · Paketliste nicht gespeichert"
        return {
            **saved, **kernel, "error": error, "stale": True, "badge": f"{saved['count']} (alt)", "tone": "warn",
            "packages": package_details["packages"] if package_details is not None else [],
            **({"packages_observed_at": package_stamp} if details else {}),
            "complete": saved.get("complete", True) and not missing_details,
            "summary": summary,
        }
    return {
        "connection": conn_name, "node": node_name, "error": error, "count": None,
        "summary": f"Nicht abrufbar: {error}", "badge": "?", "tone": "neutral", "packages": [],
        "observed_at": None, "stale": True,
    }


async def _node_updates(
    connector: Any, conn_name: str, node_name: str, *, details: bool, previous: UpdateSnapshot | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"connection": conn_name, "node": node_name, "error": None}
    try:
        packages = await connector.apt_updates(node_name)
        observed_at = time.time()
        status = await connector.node_status(node_name)
        versions = await connector.apt_versions(node_name)
        kernel_observed_at = time.time()
        last = await connector.node_tasks(node_name, limit=1, typefilter="aptupdate")
    except ProxmoxApiError as exc:
        return _unavailable(conn_name, node_name, str(exc), previous, details=details)

    running = str((status.get("current-kernel") or {}).get("release") or "") or None
    newest = newest_installed_kernel(versions)
    running_version = re.sub(r"-pve$", "", running) if running else None
    # Nach der Installation eines Kernels läuft bis zum Neustart der alte weiter.
    reboot_pending = bool(newest and running_version and version_key(newest) > version_key(running_version))
    kernel_update = any(KERNEL_PACKAGE_RE.match(str(p.get("Package") or "")) for p in packages)
    summary, badge, tone = summarize(len(packages), kernel_update, reboot_pending, newest)
    coverage = getattr(packages, "note", None)
    if coverage:
        summary, badge = _partial_label(coverage, reboot_pending, newest)
        tone = "warn"
    manager = str(status.get("pveversion") or "")
    last_start = last[0].get("starttime") if last else None
    last_age, last_stale = check_age(last_start)
    # Ergebnis des letzten Laufs im Klartext ("OK", "WARNINGS: 1", Fehlertext); leer, solange er noch läuft.
    last_status = str(last[0].get("status")) if last and last[0].get("endtime") and last[0].get("status") else None
    result.update({
        "pve_version": manager.split("/")[1] if manager.count("/") >= 1 else manager or None,
        "running_kernel": running,
        "newest_kernel": newest,
        "reboot_pending": reboot_pending,
        "kernel_observed_at": kernel_observed_at,
        "kernel_update": kernel_update,
        "count": len(packages),
        "complete": getattr(packages, "complete", True),
        "total": getattr(packages, "total", len(packages)),
        "observed_at": observed_at,
        "stale": False,
        "last_check": last_start,
        "last_check_ok": (last[0].get("status") == "OK") if last and last[0].get("endtime") else None,
        "last_check_status": last_status,
        "last_check_age_s": last_age,
        "last_check_stale": last_stale,
        "summary": summary,
        "badge": badge,
        "tone": tone,
    })
    if details:
        result["packages_observed_at"] = observed_at
        result["packages"] = sorted(
            (
                {
                    "package": p.get("Package"),
                    "title": p.get("Title"),
                    "old_version": p.get("OldVersion"),
                    "version": p.get("Version"),
                    "origin": p.get("Origin"),
                    "new_package": p.get("OldVersion") is None,
                }
                for p in packages
            ),
            key=lambda p: str(p["package"]),
        )
    return result


def _remember(previous: dict[tuple[str, str], UpdateSnapshot], current: dict[str, Any], *, details: bool) -> None:
    key = (current["connection"], current["node"])
    old = previous.get(key)
    summary = {name: value for name, value in current.items() if name not in ("packages", "packages_observed_at")}
    if len(json.dumps(summary, ensure_ascii=False).encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        return
    kernel = {name: current[name] for name in KERNEL_FIELDS}
    if old is not None and old.summary["complete"] and not current["complete"]:
        summary, detail = old.summary, old.details
    elif not current["complete"]:
        detail = None
    elif details:
        detail = current if len(json.dumps(current, ensure_ascii=False).encode("utf-8")) <= MAX_SNAPSHOT_BYTES else None
    else:
        detail = old.details if old is not None else None
        if detail is not None and detail["count"] != summary["count"]:
            detail = None
    previous.pop(key, None)
    previous[key] = UpdateSnapshot(summary, detail, kernel)
    while len(previous) > MAX_SNAPSHOT_NODES:
        del previous[next(iter(previous))]


def _limit_packages(node: dict[str, Any], remaining: int) -> tuple[dict[str, Any], int]:
    packages = node["packages"]
    for index, package in enumerate(packages):
        cost = len(json.dumps(package, ensure_ascii=False).encode("utf-8")) * 4 + 1024
        if cost > remaining:
            total = node.get("total")
            coverage = partial_package_note(index, total, SIZE_LIMIT)
            summary, badge = _partial_label(coverage, node.get("reboot_pending", False), node.get("newest_kernel"))
            return {
                **node, "packages": packages[:index], "count": index, "complete": False,
                "summary": f"{coverage} · {node['summary']}" if node.get("stale") else summary,
                "badge": f"{badge} (alt)" if node.get("stale") else badge, "tone": "warn",
            }, remaining
        remaining -= cost
    return node, remaining


async def collect_updates(
    ctx: "ExtensionContext", *, details: bool, previous: dict[tuple[str, str], UpdateSnapshot] | None = None,
) -> dict[str, Any]:
    """`details=False` (Widget): nur Zusammenfassung je Knoten, ohne Paketliste."""
    from . import demo

    example = await demo.node(ctx)
    nodes: list[dict[str, Any]] = [demo.updates(example.metadata["demo_time"])] if example is not None else []
    errors: list[dict[str, str]] = []
    remaining = MAX_RESPONSE_PACKAGE_BYTES

    def append(node: dict[str, Any]) -> None:
        nonlocal remaining
        if details:
            node, remaining = _limit_packages(node, remaining)
        elif node.get("count") is not None and "packages" in node:
            node = {key: value for key, value in node.items() if key != "packages"}
        nodes.append(node)

    previous = previous if previous is not None else {}
    connectors = await build_connectors(ctx)
    for key in list(previous):
        if key[0] not in connectors:
            del previous[key]
    for conn_name, connector in connectors.items():
        try:
            listed = await connector.list_nodes()
        except ProxmoxApiError as exc:
            errors.append({"connection": conn_name, "error": str(exc)})
            for (connection, node_name), old in previous.items():
                if connection == conn_name:
                    append(_unavailable(conn_name, node_name, str(exc), old, details=details))
            continue
        node_names = {node.get("node") for node in listed if node.get("node")}
        for key in list(previous):
            if key[0] == conn_name and key[1] not in node_names:
                del previous[key]
        for node in listed:
            node_name = node.get("node")
            if not node_name:
                continue
            old = previous.get((conn_name, node_name))
            if node.get("status") not in (None, "online"):
                append(_unavailable(conn_name, node_name, "Knoten offline", old, details=details) if old else {
                    "connection": conn_name, "node": node_name, "error": "Knoten offline", "count": None,
                    "summary": "Knoten offline", "badge": "offline", "tone": "danger", "packages": [],
                })
                continue
            current = await _node_updates(connector, conn_name, node_name, details=details, previous=old)
            if not current["error"]:
                _remember(previous, current, details=details)
            append(current)
            del current
    nodes.sort(key=lambda n: (n["connection"], n["node"]))
    return {"nodes": nodes, "errors": errors}
