"""Liest wartende Pakete und Kernel-Stand je Knoten und kennzeichnet bei Fehlern den letzten bekannten Stand."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .config import build_connectors
from .connector import ProxmoxApiError

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext

KERNEL_PACKAGE_RE = re.compile(r"^(proxmox|pve)-kernel-")
# Konkretes, installierbares Kernel-Image ("proxmox-kernel-6.8.12-4-pve-signed", älter: "pve-kernel-5.15.108-1-pve"), im
# Gegensatz zu Meta-Paketen wie "proxmox-kernel-6.8", die nur auf das neueste Image zeigen.
KERNEL_IMAGE_RE = re.compile(r"^(?:proxmox|pve)-kernel-(\d+\.\d+\.\d+-\d+)-pve(?:-signed)?$")


# Proxmox startet den nächtlichen Check (`pve-daily-update.timer`) mit zufälliger Verzögerung von mehreren Stunden; zwei
# gesunde Läufe liegen bis zu rund 29 Stunden auseinander. Erst deutlich darüber gilt der Check als ausgeblieben.
CHECK_STALE_AFTER_S = 36 * 3600
# Höchstens 32 MiB JSON-Nutzdaten im Snapshot-Speicher; Live-Antworten bleiben vollständig.
MAX_SNAPSHOT_NODES = 128
MAX_SNAPSHOT_BYTES = 256 * 1024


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


def _unavailable(
    conn_name: str, node_name: str, error: str, previous: dict[str, Any] | None,
) -> dict[str, Any]:
    if previous is not None:
        stamp = datetime.fromtimestamp(previous["observed_at"], UTC).strftime("%d.%m.%Y %H:%M:%S UTC")
        return {
            **previous, "error": error, "stale": True, "badge": f"{previous['count']} (alt)", "tone": "warn",
            "summary": f"Stand von {stamp}: {previous['summary']} · Nicht abrufbar: {error}",
        }
    return {
        "connection": conn_name, "node": node_name, "error": error, "count": None,
        "summary": f"Nicht abrufbar: {error}", "badge": "?", "tone": "neutral", "packages": [],
        "observed_at": None, "stale": True,
    }


async def _node_updates(
    connector: Any, conn_name: str, node_name: str, *, details: bool, previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"connection": conn_name, "node": node_name, "error": None}
    try:
        packages = await connector.apt_updates(node_name)
        observed_at = time.time()
        status = await connector.node_status(node_name)
        versions = await connector.apt_versions(node_name)
        last = await connector.node_tasks(node_name, limit=1, typefilter="aptupdate")
    except ProxmoxApiError as exc:
        return _unavailable(conn_name, node_name, str(exc), previous)

    running = str((status.get("current-kernel") or {}).get("release") or "") or None
    newest = newest_installed_kernel(versions)
    running_version = re.sub(r"-pve$", "", running) if running else None
    # Nach der Installation eines Kernels läuft bis zum Neustart der alte weiter.
    reboot_pending = bool(newest and running_version and version_key(newest) > version_key(running_version))
    kernel_update = any(KERNEL_PACKAGE_RE.match(str(p.get("Package") or "")) for p in packages)
    summary, badge, tone = summarize(len(packages), kernel_update, reboot_pending, newest)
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
        "kernel_update": kernel_update,
        "count": len(packages),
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


def _remember(previous: dict[tuple[str, str], dict[str, Any]], current: dict[str, Any]) -> None:
    key = (current["connection"], current["node"])
    previous.pop(key, None)
    if len(json.dumps(current, ensure_ascii=False).encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        return
    previous[key] = current
    while len(previous) > MAX_SNAPSHOT_NODES:
        del previous[next(iter(previous))]


async def collect_updates(
    ctx: "ExtensionContext", *, details: bool, previous: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """`details=False` (Widget): nur Zusammenfassung je Knoten, ohne Paketliste."""
    nodes: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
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
            nodes.extend(
                _unavailable(conn_name, node_name, str(exc), old)
                for (connection, node_name), old in previous.items() if connection == conn_name
            )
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
                nodes.append(_unavailable(conn_name, node_name, "Knoten offline", old) if old else {
                    "connection": conn_name, "node": node_name, "error": "Knoten offline", "count": None,
                    "summary": "Knoten offline", "badge": "offline", "tone": "danger", "packages": [],
                })
                continue
            current = await _node_updates(connector, conn_name, node_name, details=True, previous=old)
            if not current["error"]:
                _remember(previous, current)
            nodes.append(current)
    nodes.sort(key=lambda n: (n["connection"], n["node"]))
    if not details:
        nodes = [{k: v for k, v in node.items() if k != "packages" or node.get("count") is None} for node in nodes]
    return {"nodes": nodes, "errors": errors}
