"""Proxmox-Gäste für die Update-Zentrale: Erkennung, Weg zum Gast und Standardauswahl, nur lesend."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from nodvard_sdk import ExtensionContext, Host
from nodvard_sdk.capabilities import GuestOps
from nodvard_sdk.types import GuestInfo, GuestReadError

_log = logging.getLogger(__name__)

PROVIDER = "proxmox"
PARALLEL = 4
GUEST_KINDS = {"lxc", "vm"}
# Gäste mit diesen Markierungen bleiben ohne ausdrückliche Auswahl aus (Daten gehen beim Zurückrollen verloren).
DATA_TAGS = {"db", "nextcloud"}

WAY_LABELS = {
    "ssh": "Direkt (SSH)",
    "pct": "Über den Proxmox-Knoten",
    "none": "Kein Zugang",
}

NODE_MISSING = (
    "Der Proxmox-Knoten {node} ist in Deck nicht als Server mit Zugang eingerichtet. Richte ihn unter Server & Zugänge ein, "
    "dann kann Deck Container ohne eigenen SSH-Zugang aktualisieren."
)
VM_NO_ACCESS = "Kein Zugang: Richte SSH für diese VM ein, dann kann Deck sie aktualisieren."
WINDOWS = "Windows-Gäste aktualisiert Deck nicht."
UNREADABLE = "Der Zustand des Gasts ist bei Proxmox gerade nicht lesbar."


def is_guest(host: Host) -> bool:
    return (
        host.provider_ext_id == PROVIDER
        and host.kind in GUEST_KINDS
        and bool(host.metadata.get("vmid"))
        and not host.metadata.get("gone_since")
    )


def node_hosts(hosts: list[Host]) -> dict[tuple[str, str], Host]:
    """Knoten-Hosts je (Verbindung, Knotenname); der Knotenname steht im Anbieterbezug `<verbindung>/node/<knoten>`."""
    found: dict[tuple[str, str], Host] = {}
    for host in hosts:
        parts = (host.provider_ref or "").split("/")
        if host.provider_ext_id == PROVIDER and len(parts) == 3 and parts[1] == "node":
            found[(parts[0], parts[2])] = host
    return found


def choose_way(guest: Host, node: Host | None) -> tuple[str, str | None]:
    """Weg zum Gast und, wenn es keinen gibt oder etwas fehlt, ein Satz dazu.

    Direkter Zugang geht vor; Container ohne eigenen Zugang laufen über den Knoten, VMs brauchen einen eigenen Zugang."""
    if guest.os_family != "linux":
        return "none", WINDOWS
    if guest.has_credential and guest.is_managed:
        return "ssh", None
    if guest.kind == "lxc":
        if node is not None and node.has_credential and node.is_managed and node.os_family == "linux":
            return "pct", None
        return "none", NODE_MISSING.format(node=guest.metadata.get("node") or "")
    return "none", VM_NO_ACCESS


def default_selected(guest: Host, way: str, power: str) -> bool:
    return way in ("ssh", "pct") and power == "running" and not (DATA_TAGS & {t.lower() for t in guest.tags})


def note_for(info: GuestInfo | None, way_note: str | None, busy: str | None, selected: bool, tags: set[str]) -> str | None:
    if info is None:
        return UNREADABLE
    if info.locked in ("backup", "snapshot"):
        return "Auf dem Knoten läuft gerade eine Sicherung oder ein Snapshot für diesen Gast."
    if busy:
        return busy
    if way_note:
        return way_note
    if info.power != "running":
        return "Der Gast ist ausgeschaltet. Deck startet ihn nur, wenn du das später ausdrücklich erlaubst."
    if not selected and DATA_TAGS & tags:
        return "Gäste mit Daten (Datenbank, Nextcloud) bleiben ohne deine Auswahl aus."
    return None


class Guests:
    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx

    async def _ops(self) -> GuestOps | None:
        found = await self._ctx.capabilities.query(GuestOps)
        return found[0] if found else None

    async def overview(self, states: dict[str, Any] | None = None) -> dict[str, Any]:
        """Alle Gäste der Proxmox-Verbindungen mit Zustand, Weg und Standardauswahl.

        `states` ist der Update-Stand je Server-Kennung aus der Update-Zentrale; daraus kommen die offenen Updates."""
        hosts = await self._ctx.hosts.list()
        guests = sorted((h for h in hosts if is_guest(h)), key=lambda h: (h.display_name or h.name).lower())
        if not guests:
            return {"available": await self._ops() is not None, "guests": [], "summary": _summary([])}
        ops = await self._ops()
        nodes = node_hosts(hosts)
        gate = asyncio.Semaphore(PARALLEL)
        rows = await asyncio.gather(*(self._row(ops, g, nodes, states or {}, gate) for g in guests))
        return {"available": ops is not None, "guests": rows, "summary": _summary(rows)}

    async def _row(
        self, ops: GuestOps | None, guest: Host, nodes: dict[tuple[str, str], Host],
        states: dict[str, Any], gate: asyncio.Semaphore,
    ) -> dict[str, Any]:
        node = nodes.get((str(guest.metadata.get("connection") or ""), str(guest.metadata.get("node") or "")))
        way, way_note = choose_way(guest, node)
        info: GuestInfo | None = None
        busy: str | None = None
        busy_read_error = False
        if ops is not None:
            async with gate:
                try:
                    info = await ops.guest_info(guest)
                    busy_result = await ops.busy(guest) if info is not None else None
                    if isinstance(busy_result, GuestReadError):
                        busy = UNREADABLE
                        busy_read_error = True
                    else:
                        busy = busy_result
                except Exception as exc:  # noqa: BLE001 - ein Gast darf die Übersicht nicht kippen
                    _log.info("Gast %s nicht lesbar: %s", guest.name, str(exc) or type(exc).__name__)
        power = info.power if info else "unknown"
        selected = default_selected(guest, way, power) and not busy_read_error
        tags = {t.lower() for t in guest.tags}
        status = states.get(guest.id) if way == "ssh" else None
        checked = bool(status and status.get("manager") and status.get("checked_at"))
        return {
            "host_id": guest.id,
            "name": guest.display_name or guest.name,
            "node": guest.metadata.get("node"),
            "kind": "lxc" if guest.kind == "lxc" else "qemu",
            "vmid": str(guest.metadata.get("vmid")),
            "power": power,
            "locked": info.locked if info else None,
            "way": way,
            "way_label": WAY_LABELS[way],
            "selected": selected,
            "updates": status.get("count") if checked and not status.get("error") else None,
            "updates_unchecked": way == "ssh" and not checked and not (status and status.get("error")),
            "note": note_for(info, way_note, busy, selected, tags),
        }


def _summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "guests": len(rows),
        "reachable": sum(1 for r in rows if r["way"] != "none"),
        "no_access": sum(1 for r in rows if r["way"] == "none"),
        "selected": sum(1 for r in rows if r["selected"]),
    }
