"""Erfüllt `nodvard_sdk.capabilities.GuestOps`: begrenzte Eingriffe in Gäste für andere Erweiterungen.

Jede Methode prüft selbst Host, Snapshot-Name und Aktion. Der Aufrufer ist nicht vertrauenswürdig.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, NamedTuple

from nodvard_sdk.types import GuestInfo, GuestReadError, GuestResult, GuestSnapshot, Host as SdkHost, StorageFree

from .capabilities import _SHUTDOWN_GRACE_S, SNAPNAME_RE, ProxmoxHostProvider, _connector_for, _parse_ref, _power_state
from .connector import ProxmoxApiError, ProxmoxConnector
from .transport import task_outcome

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext

_log = logging.getLogger("nodvard_deck.ext.proxmox")

# Nur Snapshots mit diesem Präfix legt GuestOps an, rollt es zurück oder löscht es; fremde bleiben unberührt.
SNAPSHOT_PREFIX = "nodvard-upd-"
MAX_WAIT_S = 1800.0
_POWER_ACTIONS = frozenset({"start", "shutdown"})
_RESTORE_STATES = frozenset({"running", "stopped"})
_DISK_KEY = re.compile(r"^(rootfs|mp\d+|(scsi|virtio|sata|ide|efidisk|tpmstate)\d+)$")
_NODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
_CONNECTION_RE = re.compile(r"[^/\s]+")


class GuestRef(NamedTuple):
    connection: str
    kind: str
    node: str
    vmid: str


def _valid_name(name: str) -> bool:
    return bool(SNAPNAME_RE.fullmatch(name)) and name.startswith(SNAPSHOT_PREFIX) and len(name) > len(SNAPSHOT_PREFIX)


class ProxmoxGuestOps:
    def __init__(self, ctx: "ExtensionContext") -> None:
        self._ctx = ctx

    async def _guest(self, host: SdkHost) -> GuestRef | None:
        if host.provider_ext_id != self._ctx.ext_id or not host.provider_ref:
            return None
        known = await self._ctx.hosts.get(host.id)
        if known is None or known.provider_ext_id != self._ctx.ext_id or known.provider_ref != host.provider_ref:
            return None
        try:
            connection, kind, node, vmid = _parse_ref(host.provider_ref)
        except IndexError:
            return None
        if kind not in ("qemu", "lxc") or not vmid or not (vmid.isascii() and vmid.isdigit()):
            return None
        if not _NODE_RE.fullmatch(node) or not _CONNECTION_RE.fullmatch(connection):
            return None
        return GuestRef(connection, kind, node, vmid)

    async def _connector(self, guest: GuestRef) -> ProxmoxConnector:
        return await _connector_for(self._ctx, guest.connection)

    async def guest_info(self, host: SdkHost) -> GuestInfo | None:
        guest = await self._guest(host)
        if guest is None:
            return None
        try:
            connector = await self._connector(guest)
            status = await (
                connector.lxc_status(guest.node, guest.vmid)
                if guest.kind == "lxc"
                else connector.qemu_status(guest.node, guest.vmid)
            )
            config = await connector.guest_config(guest.node, guest.kind, guest.vmid)
        except (ProxmoxApiError, RuntimeError) as exc:
            _log.info("Proxmox: Gast %s nicht lesbar: %s", guest.vmid, str(exc) or type(exc).__name__)
            return None
        lock = status.get("lock") or config.get("lock")
        agent = str(config.get("agent") or "")
        return GuestInfo(
            kind=guest.kind, vmid=guest.vmid, node=guest.node,
            power=_power_state(status) or "unknown",
            locked=str(lock) if lock else None,
            agent=guest.kind == "qemu" and agent.split(",", 1)[0] in ("1", "enabled=1"),
        )

    async def snapshots(self, host: SdkHost) -> list[GuestSnapshot] | GuestReadError:
        guest = await self._guest(host)
        if guest is None:
            return []
        try:
            connector = await self._connector(guest)
            rows = await connector.list_snapshots(guest.node, guest.kind, guest.vmid)
        except (ProxmoxApiError, RuntimeError):
            return GuestReadError(error="Snapshot-Liste des Gasts nicht lesbar.")
        return _snapshot_rows(rows)

    async def storage_free(self, host: SdkHost) -> StorageFree | None:
        guest = await self._guest(host)
        if guest is None:
            return None
        try:
            connector = await self._connector(guest)
            config = await connector.guest_config(guest.node, guest.kind, guest.vmid)
            pools = await connector.node_storage(guest.node)
        except (ProxmoxApiError, RuntimeError):
            return None
        return _tightest_storage(config, pools)

    async def busy(self, host: SdkHost) -> str | GuestReadError | None:
        guest = await self._guest(host)
        if guest is None:
            return None
        try:
            connector = await self._connector(guest)
            tasks = await connector.node_tasks(guest.node, limit=100)
        except (ProxmoxApiError, RuntimeError):
            return GuestReadError(error="Zustand des Knotens nicht lesbar.")
        for task in tasks:
            if task.get("status") != "running" and (task.get("endtime") or task.get("status")):
                continue
            if task.get("type") == "vzdump":
                return "Auf dem Proxmox-Knoten läuft gerade eine Sicherung."
            if str(task.get("id") or "") == guest.vmid:
                return "Für diesen Gast läuft gerade eine andere Aufgabe in Proxmox."
        return None

    async def snapshot_and_wait(self, host: SdkHost, name: str, timeout_s: float) -> GuestResult:
        return await self._recorded("snapshot", host, name, self._snapshot_and_wait(host, name, timeout_s))

    async def _snapshot_and_wait(self, host: SdkHost, name: str, timeout_s: float) -> GuestResult:
        guest = await self._guest(host)
        if guest is None:
            return _no_guest()
        if not _valid_name(name):
            return _bad_name(name)
        timeout = _bounded(timeout_s)
        if timeout is None:
            return GuestResult(success=False, error="Die Wartezeit muss eine endliche Zahl sein.")
        try:
            connector = await self._connector(guest)
            create = connector.lxc_snapshot if guest.kind == "lxc" else connector.qemu_snapshot
            upid = await create(guest.node, guest.vmid, name)
            status = await connector.wait_for_task(guest.node, upid, timeout_s=timeout)
            failure = _task_failure(status, f"Snapshot '{name}'", timeout)
            if failure is not None:
                return failure
            rows = await connector.list_snapshots(guest.node, guest.kind, guest.vmid)
        except (ProxmoxApiError, RuntimeError) as exc:
            return GuestResult(success=False, error=str(exc))
        if name not in {s.name for s in _snapshot_rows(rows)}:
            return GuestResult(success=False, error=f"Snapshot '{name}' ist nach der Aufgabe nicht in der Liste.")
        return GuestResult(success=True, output=f"Snapshot '{name}' ist fertig.")

    async def delete_snapshot(self, host: SdkHost, name: str) -> GuestResult:
        return await self._recorded("snapshot_delete", host, name, self._delete_snapshot(host, name))

    async def _delete_snapshot(self, host: SdkHost, name: str) -> GuestResult:
        guest = await self._guest(host)
        if guest is None:
            return _no_guest()
        if not _valid_name(name):
            return _bad_name(name)
        try:
            connector = await self._connector(guest)
            upid = await connector.snapshot_delete(guest.node, guest.kind, guest.vmid, name)
            status = await connector.wait_for_task(guest.node, upid, timeout_s=120.0)
        except (ProxmoxApiError, RuntimeError) as exc:
            return GuestResult(success=False, error=str(exc))
        failure = _task_failure(status, f"Löschen von Snapshot '{name}'", 120.0)
        return failure or GuestResult(success=True, output=f"Snapshot '{name}' gelöscht.")

    async def power(self, host: SdkHost, action: str, timeout_s: float) -> GuestResult:
        return await self._recorded("power", host, action, self._power(host, action, timeout_s))

    async def _power(self, host: SdkHost, action: str, timeout_s: float) -> GuestResult:
        guest = await self._guest(host)
        if guest is None:
            return _no_guest()
        if not isinstance(action, str) or action not in _POWER_ACTIONS:
            return GuestResult(success=False, error=f"Aktion '{action}' ist hier nicht erlaubt.")
        timeout = _bounded(timeout_s)
        if timeout is None:
            return GuestResult(success=False, error="Die Wartezeit muss eine endliche Zahl sein.")
        try:
            connector = await self._connector(guest)
            return await self._run_power(connector, guest, action, timeout)
        except (ProxmoxApiError, RuntimeError) as exc:
            return GuestResult(success=False, error=str(exc))

    async def _recorded(self, operation: str, host: SdkHost, subject: str, work: Awaitable[GuestResult]) -> GuestResult:
        """Hält jeden ändernden Aufruf im Protokoll fest, auch einen, der mit einer Ausnahme endet."""
        try:
            result = await work
        except Exception as exc:
            await self._log_change(operation, host, subject, False, type(exc).__name__)
            raise
        await self._log_change(operation, host, subject, result.success, result.error)
        if operation in ("power", "rollback") and result.success:
            await self._refresh_hosts()
        return result

    async def _log_change(self, operation: str, host: SdkHost, subject: str, ok: bool, error: str | None) -> None:
        try:
            await self._ctx.audit.log(
                action="proxmox.guest_ops", outcome="success" if ok else "failure",
                target_type="host", target_id=host.id,
                detail={
                    "operation": operation, "subject": repr(subject)[:80],
                    "error": repr(error)[:80] if error is not None else None,
                },
            )
        except Exception as exc:  # noqa: BLE001 - die Änderung ist schon gelaufen
            _log.warning("Proxmox: Protokolleintrag zu %s fehlgeschlagen (%s)", operation, type(exc).__name__)

    async def _refresh_hosts(self) -> None:
        # Sonst zeigt die Liste bis zur nächsten Discovery den alten Zustand.
        try:
            await ProxmoxHostProvider(self._ctx).sync()
        except Exception:  # noqa: BLE001 - die Änderung selbst war erfolgreich
            _log.warning("Proxmox: Host-Status nach der Änderung nicht aufgefrischt", exc_info=True)

    async def _run_power(self, connector: ProxmoxConnector, guest: GuestRef, action: str, timeout: float) -> GuestResult:
        run = connector.lxc_action if guest.kind == "lxc" else connector.qemu_action
        params = {"timeout": int(timeout)} if action == "shutdown" else None
        label = "Herunterfahren" if action == "shutdown" else "Starten"
        try:
            upid = await run(guest.node, guest.vmid, action, params)
            wait = timeout + _SHUTDOWN_GRACE_S if action == "shutdown" else timeout
            status = await connector.wait_for_task(guest.node, upid, timeout_s=wait)
        except (ProxmoxApiError, RuntimeError) as exc:
            return GuestResult(success=False, error=f"{label} nicht bestätigt ({exc}), der Zustand ist unklar.")
        failure = _task_failure(status, label, wait)
        return failure or GuestResult(success=True, output=f"{label} abgeschlossen.")

    async def rollback_and_restore(self, host: SdkHost, name: str, restore_power: str) -> GuestResult:
        return await self._recorded("rollback", host, name, self._rollback_and_restore(host, name, restore_power))

    async def _rollback_and_restore(self, host: SdkHost, name: str, restore_power: str) -> GuestResult:
        guest = await self._guest(host)
        if guest is None:
            return _no_guest()
        if not _valid_name(name):
            return _bad_name(name)
        if restore_power not in _RESTORE_STATES:
            return GuestResult(success=False, error=f"Zustand '{restore_power}' ist hier nicht erlaubt.")
        try:
            connector = await self._connector(guest)
            rows = await connector.list_snapshots(guest.node, guest.kind, guest.vmid)
            if name not in {s.name for s in _snapshot_rows(rows)}:
                return GuestResult(success=False, error=f"Snapshot '{name}' gibt es nicht mehr, nichts verändert.")
            shut_down = False
            if guest.kind == "lxc":
                shut_down, refused = await self._stop_for_rollback(connector, guest)
                if refused is not None:
                    return refused
            try:
                upid = await connector.snapshot_rollback(guest.node, guest.kind, guest.vmid, name)
                status = await connector.wait_for_task(guest.node, upid, timeout_s=MAX_WAIT_S)
                failure = _task_failure(status, f"Zurückrollen auf '{name}'", MAX_WAIT_S)
            except (ProxmoxApiError, RuntimeError) as exc:
                failure = GuestResult(success=False, error=str(exc))
            if failure is not None:
                return await self._after_failed_rollback(connector, guest, failure) if shut_down else failure
        except (ProxmoxApiError, RuntimeError) as exc:
            return GuestResult(success=False, error=str(exc))
        try:
            result = await self._restore(connector, guest, restore_power, name)
        except (ProxmoxApiError, RuntimeError) as exc:
            result = GuestResult(success=False, error=f"Zurückgerollt auf '{name}', aber der Zustand danach ist unklar: {exc}")
        return result.model_copy(update={"rolled_back": True})

    async def _stop_for_rollback(
        self, connector: ProxmoxConnector, guest: GuestRef
    ) -> tuple[bool, GuestResult | None]:
        """(wurde heruntergefahren, Ablehnung). Ein laufender Container muss für das Zurückrollen aus sein."""
        status = await connector.lxc_status(guest.node, guest.vmid)
        if _power_state(status) != "running":
            return False, None
        result = await self._run_power(connector, guest, "shutdown", 180.0)
        if result.success:
            return True, None
        return False, GuestResult(
            success=False,
            error=f"Container ließ sich vor dem Zurückrollen nicht herunterfahren: {result.error} Bitte Zustand prüfen.",
        )

    async def _after_failed_rollback(
        self, connector: ProxmoxConnector, guest: GuestRef, failure: GuestResult
    ) -> GuestResult:
        started = await self._run_power(connector, guest, "start", 120.0)
        note = (
            "Der Container wurde dafür heruntergefahren und läuft wieder."
            if started.success
            else f"Der Container wurde dafür heruntergefahren und ist jetzt aus ({started.error})."
        )
        return GuestResult(success=False, error=f"{failure.error} {note}")

    async def _restore(self, connector: ProxmoxConnector, guest: GuestRef, restore_power: str, name: str) -> GuestResult:
        status = await (
            connector.lxc_status(guest.node, guest.vmid)
            if guest.kind == "lxc"
            else connector.qemu_status(guest.node, guest.vmid)
        )
        running = _power_state(status) in ("running", "paused")
        if restore_power == "running" and not running:
            started = await self._run_power(connector, guest, "start", 120.0)
            if not started.success:
                return GuestResult(success=False, error=f"Zurückgerollt auf '{name}', aber der Start schlug fehl: {started.error}")
        elif restore_power == "stopped" and running:
            stopped = await self._run_power(connector, guest, "shutdown", 180.0)
            if not stopped.success:
                return GuestResult(success=False, error=f"Zurückgerollt auf '{name}', aber das Herunterfahren schlug fehl: {stopped.error}")
        return GuestResult(success=True, output=f"Zurückgerollt auf '{name}'.")


def _bounded(timeout_s: float) -> float | None:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        return None
    try:
        timeout = float(timeout_s)
    except OverflowError:
        return None
    return max(1.0, min(timeout, MAX_WAIT_S)) if math.isfinite(timeout) else None


def _no_guest() -> GuestResult:
    return GuestResult(success=False, error="Das ist kein Proxmox-Gast dieser Erweiterung.")


def _bad_name(name: str) -> GuestResult:
    return GuestResult(success=False, error=f"Snapshot-Name '{name}' ist nicht erlaubt (nur '{SNAPSHOT_PREFIX}...').")


def _snapshot_rows(rows: list[dict[str, Any]]) -> list[GuestSnapshot]:
    found = []
    for row in rows if isinstance(rows, list) else []:
        name = row.get("name")
        if not isinstance(name, str) or name == "current":
            continue
        stamp = row.get("snaptime")
        found.append(GuestSnapshot(name=name, time=stamp if isinstance(stamp, int) else None))
    return found


def _task_failure(status: dict[str, Any], label: str, timeout_s: float) -> GuestResult | None:
    """`None`, wenn die Aufgabe mit `OK` endete; sonst der Fehler. Eine noch laufende Aufgabe gilt als Fehler."""
    if status.get("status") == "running":
        return GuestResult(success=False, error=f"{label} ist nach {timeout_s:g}s noch nicht fertig.")
    exitstatus = status.get("exitstatus")
    if exitstatus == "OK":
        return None
    return GuestResult(success=False, error=f"{label} fehlgeschlagen: {task_outcome(exitstatus) or 'unbekannter Ausgang'}")


def _tightest_storage(config: dict[str, Any], pools: list[dict[str, Any]]) -> StorageFree | None:
    wanted: set[str] = set()
    for key, value in config.items():
        if not _DISK_KEY.match(key) or not isinstance(value, str) or "media=cdrom" in value:
            continue
        head = value.split(",", 1)[0]
        if ":" not in head:
            return None  # Platte ohne Speicher-Pool (etwa ein Bind-Mount): Platz lässt sich nicht sagen
        wanted.add(head.split(":", 1)[0])
    if not wanted:
        return None
    by_name = {p.get("storage"): p for p in pools if isinstance(p, dict)}
    best: StorageFree | None = None
    for storage in wanted:
        pool = by_name.get(storage)
        total, avail = (pool or {}).get("total"), (pool or {}).get("avail")
        if not isinstance(total, int) or not isinstance(avail, int) or total <= 0:
            return None
        entry = StorageFree(storage=storage, free_bytes=avail, total_bytes=total, free_percent=round(avail * 100 / total, 1))
        if best is None or entry.free_percent < best.free_percent:
            best = entry
    return best
