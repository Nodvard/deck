"""Einbruchschutz und Datei-Wächter: prüft je Server SSH-Anmeldungen, Fail2ban, offene Ports und wichtige Dateien
gegen den bestätigten Stand und speichert und meldet Auffälligkeiten als Sicherheitsereignis."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from weakref import WeakSet

from nodvard_sdk import Notification, Severity
from sqlalchemy import and_, func, or_, select

from . import antivirus as av
from . import intrusion as ix
from .hostscope import host_scope
from .ids import EXT_ID, LOGGER, SOC_PATH
from .models import SecurityEventRecord
from .patching import load_baseline, load_baselines, save_baseline, schedule_zone
from .steps import minute_step

if TYPE_CHECKING:
    from nodvard_sdk import Actor, ExtensionContext, Host

    from .defender import Defender

GUARD_TIMEOUT = 90
GUARD_HELPER_VERSION = 37
MAX_PARALLEL = 4
REALERT_S = 24 * 3600
# Überbrückt den Neustart eines Servers, in dem Fail2ban kurz aus ist.
F2B_GRACE_S = 4 * 60

EVENT_LABEL = {
    "bruteforce": "Angriff auf SSH",
    "new_login_ip": "Anmeldung von neuer Adresse",
    "new_port": "Neuer offener Port",
    "file_changed": "Datei geändert",
    "fail2ban_down": "Fail2ban läuft nicht",
}


ACK_RETRY = (
    "Das Ereignis bleibt offen, damit nichts verloren geht. Bitte gleich noch einmal versuchen. Ist der Server "
    "dauerhaft abgeschaltet, nimm ihn aus Deck heraus; dann lässt sich das Ereignis abhaken."
)
GUARD_INCOMPLETE = "Die Antwort des Servers kam nicht vollständig an. Verglichen wird wieder mit der nächsten ganzen Antwort."


class GuardUnavailable(Exception):
    """Der Dateistand lässt sich beim Bestätigen nicht eindeutig übernehmen."""


class GuardAmbiguousFiles(GuardUnavailable):
    """Ein älteres Ereignis nennt einen mehrdeutigen Dateinamen."""


class GuardUnreadableFiles(GuardUnavailable):
    """Der Server antwortet, liefert aber die betroffenen Dateien ohne Root-Rechte nicht."""


class GuardFileChangedAgain(GuardUnavailable):
    """Der gemeldete Dateistand lässt sich bei der Sammelbestätigung nicht übernehmen."""


class GuardStaleFiles(GuardUnavailable):
    """Der bestätigte Dateistand hat sich seit der Abfrage geändert."""


@dataclass(frozen=True)
class _FileSnapshot:
    host_name: str
    is_root: bool
    files: dict[str, Any]


@dataclass(eq=False)
class _FileAcknowledgment:
    host_id: str
    accepted: dict[str, Any]
    snapshot: _FileSnapshot | None = None
    needs_refresh: bool = False
    changed_paths: set[str] = field(default_factory=set)
    changed_legacy_paths: set[str] = field(default_factory=set)


def _file_state(entry: dict[str, Any] | None) -> dict[str, str] | None:
    return {field: entry[field] for field in ("sha256", "mode", "owner")} if entry is not None else None


def _public_detail(detail: dict[str, Any] | None) -> dict[str, Any] | None:
    """Kopie ohne den Dateistand: Den braucht nur der Server beim Sammelbestätigen."""
    if not detail or "changes" not in detail:
        return detail
    return {**detail, "changes": [{k: v for k, v in change.items() if k != "file_state"} for change in detail["changes"]]}


def guard_as_root(watch_files: list[str] | None) -> str:
    """Abfrage für Einbruchschutz und Datei-Wächter, als root, wenn das geht: über das Hilfsskript, sonst direkt."""
    return av.via_helper(
        ix.guard_args(watch_files), ix.guard_command(watch_files), version=GUARD_HELPER_VERSION, required=False
    )


# Titel, die ihre Art nicht selbst nennen; alle anderen fangen schon damit an („Neuer offener Port: …“).
_TITLE_WITHOUT_KIND = frozenset({"bruteforce"})


def event_line(kind: str, title: str) -> str:
    """Ein Ereignis als Zeile einer Meldung: die Art nur davor, wenn der Titel sie nicht schon nennt (sonst stünde dort
    „Neuer offener Port: Neuer offener Port: …“)."""
    return f"{EVENT_LABEL.get(kind, kind)}: {title}" if kind in _TITLE_WITHOUT_KIND else title


def guard_interval_min(settings: dict[str, Any]) -> int:
    return minute_step(int(settings.get("guard_interval_min") or 15), 5)


def bruteforce_threshold(settings: dict[str, Any]) -> int:
    """Mindestens 3 (settings.schema.json): Ein kleinerer gespeicherter Wert würde bei jedem Fehlversuch warnen."""
    return max(3, int(settings.get("bruteforce_threshold") or 20))


def event_out(r: SecurityEventRecord) -> dict[str, Any]:
    from .defender import _ts

    return {
        "id": r.id, "host_id": r.host_id, "host_name": r.host_name, "kind": r.kind, "kind_label": EVENT_LABEL.get(r.kind, r.kind),
        "severity": r.severity, "title": r.title, "detail": _public_detail(r.detail), "acknowledged": r.acknowledged, "created_at": _ts(r.created_at),
    }


def _port_detail(port: ix.Port) -> dict[str, Any]:
    return {
        "key": port.key, "port": port.port, "proto": port.proto, "address": port.address, "process": port.process,
        "public": port.public, "dynamic": port.dynamic, "count": port.count, "unreadable": port.unreadable,
        "span": list(port.span) if port.span else None, "container": port.container,
        **({"container_id": port.container_id} if port.container_id is not None else {}),
    }


def _port_approval_key(port: dict[str, Any]) -> str:
    return ix.port_approval_key(port["key"], port.get("container_id"))


def _new_ports(snap: ix.GuardSnapshot, baseline: dict[str, Any]) -> list[ix.Port]:
    known = set(baseline.get("known", []))
    local = set(baseline.get("known_local", []))
    initial_public = {key: set(ids) for key, ids in baseline.get("initial_public_sockets", {}).items()}

    def public_at_first_scan(port: ix.Port) -> bool:
        initial = initial_public.get(port.approval_key)
        return bool(initial and port.public_socket_ids and not port.unverified_public and all(
            binding in initial or sid in initial for sid, binding in port.public_socket_ids.items()
        ))

    deferred, deferred_local = set(), set()
    if snap.containers_unavailable:
        socket_bindings = {sid: binding for port in snap.ports for sid, binding in port.binding_socket_ids.items()}
        # Nur unverändert beobachtete Sockets einer bestätigten Gruppe warten auf die nächste Docker-Abfrage.
        for key, ids in baseline.get("container_sockets", {}).items():
            bindings = {sid.removeprefix("binding:") for sid in ids if sid.startswith("binding:")}
            bindings.update(socket_bindings[sid] for sid in ids if sid in socket_bindings)
            if key in known:
                deferred.update(bindings)
            else:
                deferred.update(bindings & initial_public.get(key, set()))
                if key in local:
                    deferred_local.update(bindings)
        deferred_local.update(deferred)

    def deferred_during_outage(port: ix.Port) -> bool:
        if port.public:
            return bool(port.public_socket_ids and not port.unverified_public
                        and set(port.public_socket_ids.values()) <= deferred)
        return bool(port.binding_socket_ids and None not in port.socket_ids
                    and set(port.binding_socket_ids.values()) <= deferred_local)

    return [p for p in snap.ports
            if not ix.port_is_known(p, known, dynamic_min=snap.dynamic_min, known_local=local)
            and not public_at_first_scan(p)
            and not deferred_during_outage(p)]


def _migrate_initial_bindings(initial: set[str], socket_id: str, binding: str) -> None:
    if socket_id in initial:
        initial.remove(socket_id)
        initial.add(binding)


def _retain_container_sockets(snap: ix.GuardSnapshot, baseline: dict[str, Any]) -> None:
    previous = {key: set(ids) for key, ids in baseline["container_sockets"].items()}
    initial = {key: set(ids) for key, ids in baseline.get("initial_public_sockets", {}).items()}
    cgroups = baseline.get("container_cgroups", {})
    migrating = {key for key, ids in previous.items() if ids and all(not sid.startswith("binding:") for sid in ids)}
    retained: dict[str, set[str]] = {}
    for port in snap.ports:
        for socket_id, binding in port.binding_socket_ids.items():
            identity = f"binding:{binding}"
            for cid in port.socket_containers[socket_id]:
                key = ix.port_approval_key(port.key, cid)
                old = previous.get(key, set())
                first = initial.get(key, set())
                # Kennungen ohne Inode können einem Ersatzsocket gehören.
                if identity not in old and socket_id not in old and not (key in migrating and binding in first):
                    continue
                owners = port.socket_cgroups[socket_id]
                roots = cgroups.get(cid)
                retained_id = identity
                if roots:
                    if not all(ix.matches_cgroup_roots(owner, roots) for owner in owners):
                        continue
                elif any(owner.keys() != {("0", "")} for owner in owners):
                    # Ohne Wurzeln muss bei mehreren Hierarchien die alte Kennung mit allen Besitzerdaten weiter passen.
                    if socket_id not in old:
                        continue
                    retained_id = socket_id
                retained.setdefault(key, set()).add(retained_id)
                _migrate_initial_bindings(first, socket_id, binding)
    baseline["container_sockets"] = {key: sorted(ids) for key, ids in retained.items()}
    if initial:
        baseline["initial_public_sockets"] = {key: sorted(ids) for key, ids in initial.items()}


class Guard:
    def __init__(self, ctx: ExtensionContext, defender: Defender) -> None:
        self._ctx = ctx
        self._defender = defender
        self._running: set[str] = set()
        # Je Server: Prüfung und Bestätigen lesen und schreiben dieselben Grundlagen, keiner darf den Stand des anderen
        # mit einem älteren überschreiben.
        self._locks: dict[str, asyncio.Lock] = {}
        self._event_write_lock = asyncio.Lock()
        self._file_acknowledgments: WeakSet[_FileAcknowledgment] = WeakSet()

    async def _settings(self) -> dict[str, Any]:
        return await self._ctx.settings.get()

    def _lock(self, host_id: str) -> asyncio.Lock:
        return self._locks.setdefault(host_id, asyncio.Lock())

    # --- Prüfen ---

    async def inspect(self, host: Host, *, notify: bool = True) -> dict[str, Any]:
        from .defender import _describe, _now

        if host.id in self._running:
            return {"skipped": True}
        self._running.add(host.id)
        try:
            settings = await self._settings()
            files = settings.get("guard_watch_files") or ix.DEFAULT_WATCH_FILES
            oversized = False
            try:
                with self._ctx.exec.read_access(host):
                    res = await self._ctx.exec.run(host, guard_as_root(files), timeout_s=GUARD_TIMEOUT, terminal_controls=True)
                output = res.stdout or ""
                # Abgeschnitten sähen die fehlenden Dateien wie gelöscht aus.
                oversized = len(output) > ix.MAX_GUARD_OUTPUT_CHARS
                if oversized:
                    error = "Die Antwort des Servers ist zu groß."
                elif not ix.guard_complete(output):
                    error = GUARD_INCOMPLETE
                else:
                    error = None
                    snap = ix.parse_guard(output, settings.get("guard_dynamic_processes"),
                                          ix.port_ranges(settings.get("guard_port_ranges")))
                    error = snap.root_error
            except Exception as exc:  # noqa: BLE001
                error = _describe(exc)
            if error is not None:
                view: dict[str, Any] = {"error": error, "checked_at": _now().timestamp()}
                if oversized:
                    view["ports_unavailable"] = True
                async with self._lock(host.id):
                    await save_baseline(self._ctx, host.id, "guard", view)
                return {"error": error}
            async with self._lock(host.id):
                events = await self._compare(host, snap, settings)
                view = self._view(snap, await load_baseline(self._ctx, host.id, "ports") or {},
                                  await load_baseline(self._ctx, host.id, "logins") or {},
                                  await load_baseline(self._ctx, host.id, "files") or {})
                view["checked_at"] = _now().timestamp()
                await save_baseline(self._ctx, host.id, "guard", view)
            if events and notify:
                await self._notify(host, events)
            return {"events": len(events)}
        finally:
            self._running.discard(host.id)

    async def inspect_all(self, hosts: list[Host] | None = None) -> dict[str, Any]:
        hosts = hosts if hosts is not None else await self._defender.target_hosts()
        sem = asyncio.Semaphore(MAX_PARALLEL)

        async def one(h: Host) -> dict[str, Any]:
            async with sem:
                return await self.inspect(h)

        results = await asyncio.gather(*(one(h) for h in hosts), return_exceptions=True)
        await self._ctx.ws.broadcast("defender", {"guard": len(hosts)})
        return {"hosts": len(hosts), "events": sum(r.get("events", 0) for r in results if isinstance(r, dict))}

    def start(self, hosts: list[Host]) -> int:
        todo = [h for h in hosts if h.id not in self._running]
        if todo:
            asyncio.ensure_future(self.inspect_all(todo))
        return len(todo)

    def is_running(self, host_id: str) -> bool:
        return host_id in self._running

    async def _compare(self, host: Host, snap: ix.GuardSnapshot, settings: dict[str, Any]) -> list[dict[str, Any]]:
        from .defender import _now

        now = _now().timestamp()
        events: list[dict[str, Any]] = []

        # Beim ersten Blick auf einen Server wird nur der Stand gemerkt (keine Flut "neuer" Ports und Dateien).
        # Danach meldet jede Auffälligkeit genau einmal; eine Bestätigung übernimmt den neuen Stand.

        if port_event := await self._compare_ports(host.id, snap):
            events.append(port_event)

        # Erfolgreiche Anmeldungen von neuen Adressen
        logins = await load_baseline(self._ctx, host.id, "logins")
        seen_now = {lg.ip for lg in snap.logins}
        if logins is None:
            logins = {"known": sorted(seen_now)}
        else:
            known_ips = set(logins.get("known", []))
            new = [lg for lg in snap.logins if lg.ip not in known_ips]
            if new and settings.get("guard_notify_new_login", True):
                first: dict[str, ix.Login] = {}
                for lg in new:
                    first.setdefault(lg.ip, lg)
                events.append({
                    "kind": "new_login_ip", "severity": "warning",
                    "title": "Anmeldung von neuer Adresse: " + ", ".join(f"{lg.user}@{lg.ip}" for lg in list(first.values())[:4]),
                    "detail": {"logins": [{"user": lg.user, "ip": lg.ip, "method": lg.method, "ts": lg.ts} for lg in first.values()]},
                })
            logins["known"] = sorted(known_ips | seen_now)[-500:]
        await save_baseline(self._ctx, host.id, "logins", logins)

        # Brute-Force: viele Fehlversuche von einer (noch) nicht gesperrten Adresse. Kritisch nur, wenn Fail2ban
        # sicher fehlt oder steht; ohne root ist sein Zustand nur unbekannt ("noaccess").
        threshold = bruteforce_threshold(settings)
        state = await load_baseline(self._ctx, host.id, "alerts") or {}
        bf_alerted: dict[str, float] = {ip: ts for ip, ts in (state.get("bruteforce") or {}).items() if ts > now - REALERT_S}
        banned = snap.banned
        attackers = sorted((a for a in snap.failures.values() if a.count >= threshold and a.ip not in banned and a.ip not in bf_alerted),
                           key=lambda a: -a.count)
        if attackers:
            events.append({
                "kind": "bruteforce", "severity": "critical" if snap.fail2ban in ("stopped", "none") else "warning",
                "title": f"{sum(a.count for a in attackers)} fehlgeschlagene SSH-Anmeldungen von {len(attackers)} Adresse(n)",
                "detail": {"attackers": [{"ip": a.ip, "count": a.count, "users": sorted(a.users)[:10]} for a in attackers[:20]],
                           "fail2ban": snap.fail2ban},
            })
            for a in attackers:
                bf_alerted[a.ip] = now
        # Fail2ban installiert, aber gestoppt -> melden, wenn es dabei bleibt, dann einmal am Tag erinnern
        if snap.fail2ban == "stopped":
            since = state.setdefault("f2b_since", now)
            if now - since >= F2B_GRACE_S and (state.get("f2b_down") or 0) < now - REALERT_S:
                events.append({"kind": "fail2ban_down", "severity": "warning",
                               "title": "Fail2ban ist installiert, läuft aber nicht", "detail": {}})
                state["f2b_down"] = now
        else:
            state.pop("f2b_since", None)
            if snap.fail2ban == "running":
                state.pop("f2b_down", None)
        state["bruteforce"] = bf_alerted
        await save_baseline(self._ctx, host.id, "alerts", state)

        # Datei-Wächter
        files = await load_baseline(self._ctx, host.id, "files")
        metadata = getattr(host, "metadata", None) or {}
        run = ix.setup_run(metadata)
        if settings.get("file_watch_enabled", True) and snap.files:
            setup_paths: dict[str, ix.SetupRun] = {}
            setup_evidence: dict[str, dict[str, Any]] = {}
            if files is None:
                files = {"accepted": {p: ix.file_entry_dict(e) for p, e in snap.files.items()}, "alerted": {}}
            else:
                accepted: dict[str, Any] = files.get("accepted", {})
                alerted: dict[str, str] = files.get("alerted", {})
                if not files.get("raw_paths"):
                    ix.migrate_file_keys(accepted, snap.files)
                changes = ix.diff_files(accepted, snap.files)
                report = []
                last_check = files.get("checked_at")
                pending = files.get("setup_pending", [])
                if isinstance(pending, dict):
                    for saved in pending.values():
                        if saved_run := ix.setup_run(saved):
                            setup_paths.update(dict.fromkeys(saved["paths"], saved_run))
                            setup_evidence[saved_run.key] = saved["setup_run"]
                if run is not None:
                    setup_evidence[run.key] = metadata["setup_run"]
                    if files.get("setup_seen") == run.key:
                        if isinstance(pending, list):
                            setup_paths.update(dict.fromkeys(pending, run))
                    elif isinstance(last_check, (int, float)) and last_check <= run.end:
                        changed_files = {
                            path for path, state in run.files.items()
                            if isinstance(state, dict) and {"before", "after"} <= state.keys()
                            and state["before"] != state["after"]
                        }
                        paths = changed_files | run.sudoers.keys() | run.removed_sudoers.keys()
                        if "legacy_rule_removed" in run.actions:
                            paths |= run.legacy_sudoers.keys()
                        setup_paths.update(dict.fromkeys(paths, run))
                by_setup: dict[float, list[ix.Change]] = {}
                for ch in changes:
                    entry = snap.files.get(ch.path)
                    if entry is None and not snap.is_root:
                        continue
                    marker = entry.sha256 + entry.mode + entry.owner if entry else "removed"
                    if ch.auto_accept and entry is not None:
                        accepted[ch.path] = ix.file_entry_dict(entry)
                        alerted.pop(ch.path, None)
                        continue
                    setup = setup_paths.get(ch.path)
                    if setup is not None and ix.adopted_by_setup(ch, entry, accepted.get(ch.path), setup):
                        if entry is None:
                            accepted.pop(ch.path, None)
                        else:
                            accepted[ch.path] = ix.file_entry_dict(entry)
                        alerted.pop(ch.path, None)
                        by_setup.setdefault(setup.start, []).append(ch)
                        continue
                    if alerted.get(ch.path) == marker:
                        continue
                    alerted[ch.path] = marker
                    report.append(ch)
                if report:
                    worst = "critical" if any(c.severity == "critical" for c in report) else ("warning" if any(c.severity == "warning" for c in report) else "info")
                    events.append({
                        "kind": "file_changed", "severity": worst,
                        "title": ("Wichtige Datei geändert: " if len(report) == 1 else f"{len(report)} wichtige Dateien geändert: ")
                        + ", ".join(ix.file_path(c.path) for c in report[:3]),
                        "detail": {"changes": [
                            {"path": ix.file_path(c.path), "file_key": c.path, "change": c.change,
                             "file_state": _file_state(ix.file_entry_dict(entry)) if (entry := snap.files.get(c.path)) else None,
                             "severity": c.severity, "note": c.note} for c in report
                        ]},
                    })
                if by_setup:
                    zone = await schedule_zone(self._ctx)
                    for started, adopted in by_setup.items():
                        at = datetime.fromtimestamp(started, zone).strftime("%H:%M")
                        note = f"durch die Einrichtung von Nodvard Deck um {at}"
                        events.append({
                            "kind": "file_changed", "severity": "info", "acknowledged": True,
                            "title": f"Nach der Einrichtung durch Nodvard Deck um {at} übernommen: "
                            + ", ".join(c.path for c in adopted[:3]) + (" …" if len(adopted) > 3 else ""),
                            "detail": {"by_setup": True, "changes": [
                                {"path": c.path, "change": c.change, "severity": "info", "note": f"{c.note}, {note}"}
                                for c in adopted
                            ]},
                        })
                files = {**files, "accepted": accepted, "alerted": alerted}
            if run is not None and now >= run.end:
                files["setup_seen"] = run.key
            files.pop("setup_pending", None)
            if not snap.is_root:
                # Der Nachweis muss auch nach einer erneuten Einrichtung zum fehlenden Pfad passen.
                for path in sorted(setup_paths.keys() - snap.files.keys()):
                    key = setup_paths[path].key
                    saved = files.setdefault("setup_pending", {}).setdefault(
                        key, {"paths": [], "setup_run": setup_evidence[key]},
                    )
                    saved["paths"].append(path)
            files["raw_paths"] = True
            files["checked_at"] = now
            files.pop("ack_revisions", None)
            await save_baseline(self._ctx, host.id, "files", files)

        if events:
            async with self._event_write_lock, self._ctx.db.session() as session:
                from .defender import _new_id

                for ev in events:
                    ev["id"] = _new_id("ev")
                    session.add(SecurityEventRecord(
                        id=ev["id"], host_id=host.id, host_name=host.display_name or host.name, kind=ev["kind"],
                        severity=ev["severity"], title=ev["title"][:255], detail=ev["detail"],
                        acknowledged=bool(ev.get("acknowledged")), created_at=_now(),
                    ))
            for ev in events:
                await self._ctx.audit.log(
                    action=f"{EXT_ID}.guard_{ev['kind']}", outcome="success", target_type="host", target_id=host.id,
                    reason=ev["title"][:500], detail=_public_detail(ev["detail"]), correlation_id=ev["id"],
                )
        # Erst nach den neuen Ereignissen: deren Stand ist schon gemerkt, sie kämen sonst nie wieder.
        if snap.fail2ban == "running":
            try:
                await self._close_fail2ban_events(host.id)
            except Exception:  # bleibt offen, die nächste Prüfung holt es nach
                logging.getLogger(LOGGER).exception("shield_fail2ban_close_failed")
        return events

    async def _close_fail2ban_events(self, host_id: str) -> None:
        stmt = select(SecurityEventRecord).where(
            SecurityEventRecord.host_id == host_id, SecurityEventRecord.kind == "fail2ban_down",
            SecurityEventRecord.acknowledged.is_(False),
        )
        closed: list[str] = []
        async with self._event_write_lock, self._ctx.db.session() as session:
            for row in (await session.execute(stmt)).scalars():
                row.acknowledged = True
                closed.append(row.id)
        for event_id in closed:
            try:
                await self._ctx.audit.log(
                    action=f"{EXT_ID}.guard_acknowledged", outcome="success", target_type="host", target_id=host_id,
                    reason="Fail2ban läuft wieder", correlation_id=event_id,
                )
            except Exception:  # erledigt ist gespeichert; ein fehlender Protokolleintrag hält die anderen nicht auf
                logging.getLogger(LOGGER).exception("shield_fail2ban_close_log_failed")

    async def _scope_saved_ports(self, host_id: str, ports: dict[str, Any]) -> None:
        known = set(ports.get("known", []))
        unscoped = set(ports.get("unscoped_ports", known))
        if not unscoped:
            ports["unscoped_ports"] = []
            return
        previous = await load_baseline(self._ctx, host_id, "guard") or {}
        bindings = {p["key"]: p for p in previous.get("ports", [])
                    if not p.get("container") and isinstance(p.get("public"), bool)}
        identified = unscoped & bindings.keys()
        local = {key for key in identified if not bindings[key]["public"]}
        if local:
            ports["known"] = sorted(known - local)
            ports["known_local"] = sorted(set(ports.get("known_local", [])) | local)
        ports["unscoped_ports"] = sorted(unscoped - identified)

    async def _compare_ports(self, host_id: str, snap: ix.GuardSnapshot) -> dict[str, Any] | None:
        if snap.ports_unavailable:
            return None
        event = None
        ports = await load_baseline(self._ctx, host_id, "ports")
        if ports is None:
            local = {p.approval_key for p in snap.ports if p.container_id is not None or not p.public}
            current_keys = {p.approval_key for p in snap.ports if p.container_id is None}
            ports = {"known": sorted(current_keys - local), "known_local": sorted(local),
                     "unscoped_ports": [], "alerted": []}
            if initial_public := {p.approval_key: sorted(set(p.public_socket_ids.values())) for p in snap.ports
                                  if p.container_id is not None and p.public_socket_ids}:
                ports["initial_public_sockets"] = initial_public
        else:
            await self._scope_saved_ports(host_id, ports)
            known = set(ports.get("known", []))
            unscoped = set(ports["unscoped_ports"])
            listener_keys = {key for p in snap.ports for key in p.listener_keys}
            public_keys = {key for p in snap.ports for key in p.public_listener_keys}
            standalone_approvals = {p.approval_key for p in snap.ports if p.container_id is None}
            public_keys.update(p.approval_key for p in snap.ports if p.container_id is None and p.public)
            local = unscoped & ((listener_keys | standalone_approvals) - public_keys)
            if local:
                ports["known"] = sorted(known - local)
                ports["known_local"] = sorted(set(ports.get("known_local", [])) | local)
            ports["unscoped_ports"] = sorted(unscoped - local - listener_keys - {p.approval_key for p in snap.ports})
            if snap.containers_unavailable and ports.get("container_sockets"):
                _retain_container_sockets(snap, ports)
            alerted = set(ports.get("alerted", []))
            unknown = _new_ports(snap, ports)
            # Für im Netz erreichbare Ports zählt nur eine bereits offene Warnung.
            exposed = {p.approval_key for p in unknown if p.public and p.approval_key in alerted}
            if exposed:
                exposed -= await self._warned_port_keys(host_id)
            fresh = [p for p in unknown if p.approval_key not in alerted or p.approval_key in exposed]
            if fresh:
                event = {
                    "kind": "new_port", "severity": "warning" if any(p.public for p in fresh) else "info",
                    "title": "Neuer offener Port: " + ", ".join(p.label for p in fresh[:5]),
                    "detail": {"ports": [_port_detail(p) for p in fresh]},
                }
                ports["alerted"] = sorted(alerted | {p.approval_key for p in fresh})
        if not snap.containers_unavailable:
            container_keys = {key for p in snap.ports if p.container_id is not None for key in p.listener_keys}
            standalone_keys = {key for p in snap.ports if p.container_id is None for key in p.listener_keys}
            if retired := container_keys - standalone_keys:
                ports["known"] = sorted(set(ports.get("known", [])) - retired)
                ports["known_local"] = sorted(set(ports.get("known_local", [])) - retired)
                ports["unscoped_ports"] = sorted(set(ports["unscoped_ports"]) - retired)
            sockets = {}
            cgroups = {}
            initial = ports.get("initial_public_sockets", {})
            for p in snap.ports:
                if p.container_id is None:
                    continue
                key = p.approval_key
                sockets[key] = sorted({f"binding:{binding}" for binding in p.binding_socket_ids.values()})
                cgroups[p.container_id] = p.container_cgroups
                if key in initial:
                    first = set(initial[key])
                    for socket_id, binding in p.public_socket_ids.items():
                        _migrate_initial_bindings(first, socket_id, binding)
                    initial[key] = sorted(first)
            ports["container_sockets"] = sockets
            ports["container_cgroups"] = cgroups
        await save_baseline(self._ctx, host_id, "ports", ports)
        return event

    async def _warned_port_keys(self, host_id: str) -> set[str]:
        stmt = select(SecurityEventRecord.detail).where(
            SecurityEventRecord.host_id == host_id, SecurityEventRecord.kind == "new_port",
            SecurityEventRecord.acknowledged.is_(False), SecurityEventRecord.severity == "warning",
        )
        async with self._ctx.db.session() as session:
            details = (await session.execute(stmt)).scalars()
            return {_port_approval_key(port) for detail in details for port in detail.get("ports", []) if port.get("public")}

    def _view(self, snap: ix.GuardSnapshot, ports: dict[str, Any], logins: dict[str, Any], files: dict[str, Any]) -> dict[str, Any]:
        """Was die Oberfläche zeigt, ohne neue SSH-Verbindung."""
        new_keys = {p.approval_key for p in _new_ports(snap, ports)}
        attackers = sorted(snap.failures.values(), key=lambda a: -a.count)
        banned = snap.banned
        accepted = files.get("accepted", {})
        pending = [p for p in files.get("alerted", {}) if p in accepted or p in snap.files]
        return {
            "is_root": snap.is_root,
            "ssh_log_found": snap.ssh_log_found,
            "ssh_log_readable": snap.ssh_log_found,
            "ssh_journal_short": snap.ssh_journal_short,
            "ssh_window_uncertain": snap.ssh_window_uncertain,
            "ssh_window_error": snap.ssh_window_error,
            "ssh_window_error_code": snap.ssh_window_error_code,
            "failed_24h": snap.failed_total,
            "attackers": [{"ip": a.ip, "count": a.count, "users": sorted(a.users)[:8], "last_ts": a.last_ts, "banned": a.ip in banned}
                          for a in attackers[:15]],
            "attacker_count": len(attackers),
            "logins": [{"user": lg.user, "ip": lg.ip, "method": lg.method, "ts": lg.ts} for lg in snap.logins[-8:][::-1]],
            "fail2ban": snap.fail2ban,
            "jails": {name: {k: v for k, v in j.items()} for name, j in snap.jails.items()},
            "banned_count": len(banned),
            "ports": [{**_port_detail(p), "new": p.approval_key in new_keys} for p in snap.ports],
            "ports_unavailable": snap.ports_unavailable,
            "ssh_port": snap.sshd.get("port"),
            "ssh_error": snap.sshd_error,
            # None = nicht lesbar (ohne root liefert `sshd -T` nichts), nicht "keine Auffälligkeiten".
            "ssh_findings": [{"key": f.key, "value": f.value, "severity": f.severity, "text": f.text, "advice": f.advice}
                             for f in snap.ssh_findings] if snap.sshd else None,
            "files_watched": len(snap.files),
            "files_pending": sorted(ix.file_path(p) for p in pending),
        }

    async def _notify(self, host: Host, events: list[dict[str, Any]]) -> None:
        # Schon Erledigtes (die übernommene eigene Einrichtung) steht nur im Verlauf, nie in der Meldung.
        events = [e for e in events if not e.get("acknowledged")]
        if not events:
            return
        worst = "critical" if any(e["severity"] == "critical" for e in events) else ("warning" if any(e["severity"] == "warning" for e in events) else "info")
        if worst == "info":
            return
        name = host.display_name or host.name
        title = events[0]["title"] if len(events) == 1 else f"{len(events)} Sicherheitsereignisse auf {name}"
        body = "\n".join(f"- {event_line(e['kind'], e['title'])}" for e in events)
        payload: dict[str, Any] = {"path": f"{SOC_PATH}?tab=guard&host={host.id}"}
        if worst != "critical":
            # Wartungsfenster stellen nur Warnungen stumm (z. B. neue Ports nach einem Dienst-Neustart);
            # Kritisches (Einbruch, Rootkit-Verdacht) bleibt immer hörbar.
            payload.update(host_scope([host.id]))
        await self._ctx.notify.send(Notification(
            title=f"{name}: {title}" if len(events) == 1 else title, body=body,
            severity=Severity.CRITICAL if worst == "critical" else Severity.WARNING,
            payload={"notification_type": "shield.guard", **payload},
        ))

    # --- Übersicht und Bestätigen ---

    async def overview(self) -> dict[str, Any]:
        hosts = await self._defender.target_hosts()
        views = await load_baselines(self._ctx, "guard")
        async with self._ctx.db.session() as session:
            open_by_host = dict((await session.execute(
                select(SecurityEventRecord.host_id, func.count()).where(SecurityEventRecord.acknowledged.is_(False))
                .group_by(SecurityEventRecord.host_id)
            )).all())
        rows = []
        for h in hosts:
            view = views.get(h.id)
            if view is not None and "ssh_log_readable" not in view:
                # Ein leerer älterer Prüfstand kann von einem lesbaren Journal stammen.
                readable = None
                if view.get("ssh_window_error_code") == "log_unavailable":
                    readable = False
                elif view.get("ssh_log_found"):
                    readable = True
                view = {**view, "ssh_log_readable": readable}
            rows.append({
                "host_id": h.id, "host_name": h.display_name or h.name, "host_status": h.status.value,
                "view": view, "checking": h.id in self._running, "open_events": int(open_by_host.get(h.id, 0)),
            })
        inspected = [r["view"] for r in rows if r["view"]]
        checked = [v for v in inspected if not v.get("error")]
        window_errors = sum(1 for v in inspected if v.get("error") or v.get("ssh_window_error") or v.get("ssh_log_readable") is not True)
        window_errors += len(rows) - len(inspected)
        window_status = "complete"
        if rows and window_errors == len(rows):
            window_status = "unavailable"
        elif window_errors or any(v.get("ssh_window_uncertain") for v in checked):
            window_status = "partial"
        settings = await self._settings()
        return {
            "hosts": rows,
            "open_events_by_host": open_by_host,
            "summary": {
                "failed_24h": sum(v.get("failed_24h", 0) for v in checked),
                "ssh_window_status": window_status,
                "attackers": sum(v.get("attacker_count", 0) for v in checked),
                "banned": sum(v.get("banned_count", 0) for v in checked),
                "open_events": sum(open_by_host.values()),
                "fail2ban_running": sum(1 for v in checked if v.get("fail2ban") == "running"),
                "fail2ban_unreadable": sum(1 for v in checked if v.get("fail2ban") == "noaccess"),
                "hosts": len(rows),
                "new_ports": sum(1 for v in checked for p in v.get("ports", []) if p.get("new")),
                "ports_unavailable": sum(1 for r in rows if (r["view"] or {}).get("ports_unavailable")),
                "files_pending": sum(len(v.get("files_pending", [])) for v in checked),
            },
            "config": {
                "enabled": settings.get("guard_enabled", True),
                "interval_min": guard_interval_min(settings),
                "threshold": bruteforce_threshold(settings),
                "file_watch": settings.get("file_watch_enabled", True),
            },
        }

    async def list_events(self, *, include_acknowledged: bool = False, limit: int = 200,
                          host_id: str | None = None, event_ids: set[str] | None = None,
                          before: tuple[datetime, str] | None = None) -> list[dict[str, Any]]:
        rows = await self._event_rows(include_acknowledged=include_acknowledged, limit=limit, host_id=host_id,
                                      event_ids=event_ids, before=before)
        return [event_out(row) for row in rows]

    async def event_cutoff(self) -> datetime:
        from .defender import _now

        # Erst nach dem Speichern der laufenden Prüfung den Stand für die Rückfrage festhalten.
        async with self._event_write_lock:
            return _now()

    async def _event_rows(self, *, include_acknowledged: bool = False, limit: int = 1000,
                          host_id: str | None = None, event_ids: set[str] | None = None,
                          before: tuple[datetime, str] | None = None, through: datetime | None = None) -> list[SecurityEventRecord]:
        stmt = select(SecurityEventRecord).order_by(SecurityEventRecord.created_at.desc(), SecurityEventRecord.id.desc()).limit(limit)
        if not include_acknowledged:
            stmt = stmt.where(SecurityEventRecord.acknowledged.is_(False))
        if host_id is not None:
            stmt = stmt.where(SecurityEventRecord.host_id == host_id)
        if event_ids is not None:
            stmt = stmt.where(SecurityEventRecord.id.in_(event_ids))
        if through is not None:
            stmt = stmt.where(SecurityEventRecord.created_at < through)
        if before is not None:
            created_at, event_id = before
            stmt = stmt.where(or_(SecurityEventRecord.created_at < created_at, and_(
                SecurityEventRecord.created_at == created_at, SecurityEventRecord.id < event_id,
            )))
        async with self._ctx.db.session() as session:
            return list((await session.execute(stmt)).scalars())

    async def _has_newer_file_event(self, host_id: str, paths: set[str], through: datetime) -> bool:
        if not paths:
            return False
        display_paths = {ix.file_path(path) for path in paths}
        stmt = select(SecurityEventRecord.detail).where(
            SecurityEventRecord.host_id == host_id, SecurityEventRecord.kind == "file_changed",
            SecurityEventRecord.created_at >= through,
        )
        async with self._ctx.db.session() as session:
            async for detail in await session.stream_scalars(stmt):
                if any(c.get("file_key") in paths or ("file_key" not in c and c["path"] in display_paths)
                       for c in (detail or {}).get("changes", [])):
                    return True
        return False

    async def acknowledge(self, event_id: str, actor: Actor | None = None) -> bool:
        """Erledigt ein Ereignis und übernimmt je nach Art den neuen Stand als bekannt.

        Liefert der Server bei geänderten Dateien seinen Stand nicht, bleibt das Ereignis offen (`GuardUnavailable`)."""
        return bool(await self._acknowledge(event_id, actor))

    async def _acknowledge(self, event_id: str, actor: Actor | None, event_ids: set[str] | None = None,
                           *, file_snapshots: dict[str, _FileAcknowledgment] | None = None,
                           through: datetime | None = None) -> int:
        acknowledged = [event_id]
        known: set[str] = set()
        known_local: set[str] = set()
        container_keys: set[str] = set()
        async with self._ctx.db.session() as session:
            row = await session.get(SecurityEventRecord, event_id)
            if row is None or row.acknowledged:
                return 0
            host_id, kind, detail = row.host_id, row.kind, dict(row.detail or {})
        file_check = None
        changes = detail.get("changes", [])
        paths = {c.get("file_key", c["path"]) for c in changes} if kind == "file_changed" else set()
        if kind == "file_changed":
            if file_snapshots is not None:
                file_check = file_snapshots.get(host_id)
                # Nach paralleler Bestätigung neu lesen. Bei alten Pfaden ohne eindeutigen Schlüssel
                # muss die ursprüngliche Abfrage für den Vergleich erhalten bleiben.
                if file_check is not None and file_check.needs_refresh and not file_check.changed_legacy_paths:
                    file_check.needs_refresh = False
                    file_check.snapshot = await self._current_files(host_id)
            if file_check is None:
                async with self._lock(host_id):
                    baseline = await load_baseline(self._ctx, host_id, "files")
                    if baseline is not None:
                        file_check = _FileAcknowledgment(host_id, dict(baseline["accepted"]))
                        self._file_acknowledgments.add(file_check)
                if file_check is not None:
                    file_check.snapshot = await self._current_files(host_id)
                    if file_snapshots is not None:
                        file_snapshots[host_id] = file_check
            snapshot = file_check.snapshot if file_check is not None else None
            if snapshot is not None and not snapshot.is_root and paths - snapshot.files.keys():
                raise GuardUnreadableFiles(
                    f"{snapshot.host_name} hat die betroffenen Dateien ohne Root-Rechte nicht vollständig geliefert. "
                    "Das Ereignis bleibt offen. Richte den Server erneut ein und versuche es noch einmal."
                )
        async with self._lock(host_id):
            async with self._ctx.db.session() as session:
                row = await session.get(SecurityEventRecord, event_id)
                if row is None or row.acknowledged:
                    return 0
            if kind == "file_changed" and through is not None and await self._has_newer_file_event(host_id, paths, through):
                raise GuardFileChangedAgain("Für die Datei ist inzwischen eine weitere Änderung gemeldet worden.")
            if kind == "new_port":
                ports = await load_baseline(self._ctx, host_id, "ports") or {"known": [], "alerted": []}
                await self._scope_saved_ports(host_id, ports)
                keys, local_keys = set(), set()
                for port in detail.get("ports", []):
                    key = _port_approval_key(port)
                    container = port.get("container")
                    if container:
                        container_keys.add(key)
                    if port.get("public") is False:
                        local_keys.add(key)
                    else:
                        keys.add(key)
                known = set(ports.get("known", []))
                unscoped = set(ports["unscoped_ports"])
                known = (known - (unscoped & local_keys)) | keys
                known_local = (set(ports.get("known_local", [])) | local_keys) - known
                if initial_public := ports.get("initial_public_sockets"):
                    for key in keys:
                        initial_public.pop(key, None)
                ports["known"] = sorted(known)
                ports["known_local"] = sorted(known_local)
                ports["unscoped_ports"] = sorted(unscoped - keys - local_keys)
                alerted = set(ports.get("alerted", [])) - keys
                if local_alerts := alerted & (local_keys - container_keys):
                    # Zum selben Schlüssel kann weiterhin eine separate Warnung offen sein.
                    warned = await self._warned_port_keys(host_id)
                    alerted -= local_alerts - warned
                ports["alerted"] = sorted(alerted)
                await save_baseline(self._ctx, host_id, "ports", ports)
            elif file_check is not None and file_check.snapshot is not None:
                current = file_check.snapshot.files
                files = await load_baseline(self._ctx, host_id, "files")
                if files is not None:
                    legacy = ix.legacy_file_keys(current)
                    if any("file_key" not in c and c["path"] in legacy for c in changes):
                        raise GuardAmbiguousFiles(
                            "Mindestens ein Dateiname ist in diesem älteren Ereignis nicht eindeutig. "
                            "Das Ereignis bleibt offen. Prüfe die Dateien erneut auf dem Server."
                        )
                    accepted = files["accepted"]
                    changed_aliases = {
                        key for path, keys in ix.legacy_file_keys(paths).items()
                        if path in file_check.changed_legacy_paths for key in keys
                    }
                    to_accept = {
                        p for p in paths - file_check.changed_paths - changed_aliases
                        if accepted.get(p) == file_check.accepted.get(p)
                    }
                    if any(accepted.get(p) != current.get(p) for p in paths - to_accept):
                        if file_snapshots is not None:
                            file_snapshots.pop(host_id, None)
                        raise GuardStaleFiles(
                            "Der bestätigte Dateistand hat sich während der Abfrage geändert. "
                            "Das Ereignis bleibt offen. Bitte versuche es noch einmal."
                        )
                    if file_snapshots is not None:
                        for change in changes:
                            path = change.get("file_key", change["path"])
                            # Parallel bestätigte Pfade werden hier nicht übernommen und brauchen keinen Abgleich.
                            if path not in to_accept:
                                continue
                            if "file_state" not in change:
                                if through is not None:
                                    raise GuardFileChangedAgain("Das ältere Ereignis enthält keinen überprüfbaren Dateistand.")
                                continue
                            if change["file_state"] != _file_state(current.get(path)):
                                raise GuardFileChangedAgain("Der aktuelle Dateistand weicht von der gemeldeten Änderung ab.")
                    if to_accept:
                        view = await load_baseline(self._ctx, host_id, "guard") or {}
                        for p in to_accept:
                            if p in current:
                                accepted[p] = current[p]
                            else:
                                accepted.pop(p, None)
                            files["alerted"].pop(p, None)
                        files.pop("ack_revisions", None)
                        await save_baseline(self._ctx, host_id, "files", files)
                        for p in to_accept:
                            if p in current:
                                file_check.accepted[p] = current[p]
                            else:
                                file_check.accepted.pop(p, None)
                    # Erst nach dem Speichern, auch bei erneut bestätigter Abwesenheit.
                    legacy_paths = {c["path"] for c in changes if "file_key" not in c}
                    for pending in self._file_acknowledgments:
                        if pending is not file_check and pending.host_id == host_id:
                            pending.needs_refresh = True
                            pending.changed_paths.update(paths)
                            pending.changed_legacy_paths.update(legacy_paths)
                    if to_accept:
                        display_paths = {ix.file_path(p) for p in to_accept}
                        view["files_pending"] = [p for p in view.get("files_pending", []) if p not in display_paths]
                        await save_baseline(self._ctx, host_id, "guard", view)
            # Erst jetzt abhaken: Scheitert das Speichern davor, bleibt das Ereignis offen und lässt sich wiederholen.
            async with self._ctx.db.session() as session:
                row = await session.get(SecurityEventRecord, event_id)
                if row is None:
                    return 0
                row.acknowledged = True
                if container_keys:
                    stmt = select(SecurityEventRecord).where(
                        SecurityEventRecord.host_id == host_id, SecurityEventRecord.kind == "new_port",
                        SecurityEventRecord.acknowledged.is_(False), SecurityEventRecord.severity == "info",
                        SecurityEventRecord.created_at < row.created_at,
                    )
                    if event_ids is not None:
                        stmt = stmt.where(SecurityEventRecord.id.in_(event_ids))
                    known_for_hints = known | known_local
                    for other in (await session.execute(stmt)).scalars():
                        other_keys = {_port_approval_key(p) for p in other.detail.get("ports", [])}
                        if other_keys & container_keys and other_keys <= known_for_hints:
                            other.acknowledged = True
                            acknowledged.append(other.id)
        for closed_id in acknowledged:
            await self._ctx.audit.log(
                action=f"{EXT_ID}.guard_acknowledged", outcome="success", target_type="host", target_id=host_id,
                reason=f"{EVENT_LABEL.get(kind, kind)} bestätigt", correlation_id=closed_id,
                **({"actor": actor} if actor is not None else {}),
            )
        return len(acknowledged)

    async def acknowledge_all(self, actor: Actor | None = None, host_id: str | None = None,
                              *, event_ids: set[str] | None = None, through: datetime | None = None) -> tuple[int, int]:
        """Erledigt die ausgewählten offenen Ereignisse und zählt erledigte sowie nicht prüfbare Fälle."""
        done = 0
        kept: list[str] = []
        file_snapshots: dict[str, _FileAcknowledgment] = {}
        silent: set[str] = set()  # nach dem ersten Fehlschlag nicht für jedes Ereignis erneut auf den Server warten
        before = None
        while rows := await self._event_rows(host_id=host_id, event_ids=event_ids, before=before, through=through):
            before = rows[-1].created_at, rows[-1].id
            for event in rows:
                if event_ids is None and event.kind == "new_port" and any(
                    port.get("container") for port in (event.detail or {}).get("ports", [])
                ):
                    kept.append(event.id)
                    continue
                if event.kind == "file_changed" and event.host_id in silent:
                    kept.append(event.id)
                    continue
                try:
                    done += await self._acknowledge(event.id, actor, event_ids, file_snapshots=file_snapshots, through=through)
                except (GuardAmbiguousFiles, GuardUnreadableFiles, GuardFileChangedAgain, GuardStaleFiles):
                    kept.append(event.id)
                except GuardUnavailable:
                    kept.append(event.id)
                    silent.add(event.host_id)
        still_open = 0
        async with self._ctx.db.session() as session:
            for start in range(0, len(kept), 500):
                stmt = select(func.count()).select_from(SecurityEventRecord).where(
                    SecurityEventRecord.id.in_(kept[start:start + 500]), SecurityEventRecord.acknowledged.is_(False),
                )
                still_open += (await session.execute(stmt)).scalar_one()
        return done, still_open

    async def _current_files(self, host_id: str) -> _FileSnapshot | None:
        """Liest den Dateistand zum Bestätigen erneut; `None`, wenn es den Server nicht mehr gibt."""
        from .defender import _describe

        host = await self._ctx.hosts.get(host_id)
        if host is None:
            return None
        name = host.display_name or host.name
        settings = await self._settings()
        try:
            with self._ctx.exec.read_access(host):
                res = await self._ctx.exec.run(host, guard_as_root(settings.get("guard_watch_files") or None),
                                               timeout_s=GUARD_TIMEOUT)
        except Exception as exc:
            raise GuardUnavailable(f"{name} ist gerade nicht erreichbar ({_describe(exc)}). {ACK_RETRY}") from exc
        output = res.stdout or ""
        if not ix.guard_complete(output):
            raise GuardUnavailable(f"{name} hat den Stand seiner Dateien nicht vollständig geliefert. {ACK_RETRY}")
        snap = ix.parse_guard(output)
        return _FileSnapshot(name, snap.is_root, {p: ix.file_entry_dict(e) for p, e in snap.files.items()})

    async def summary_line(self) -> tuple[str | None, list[str]]:
        """Zeile und Aufgaben für das Morgen-Briefing."""
        o = await self.overview()
        if not o["hosts"]:
            return None, []
        sm = o["summary"]
        window_status = sm.get("ssh_window_status")
        if window_status == "unavailable":
            ssh = "Anzahl fehlgeschlagener SSH-Anmeldungen (24 h) unbekannt"
        else:
            minimum = "mindestens " if window_status == "partial" else ""
            ssh = f"{minimum}{sm['failed_24h']} fehlgeschlagene SSH-Anmeldungen (24 h) von {sm['attackers']} Adresse(n)"
        line = f"Einbruchschutz: {ssh}, {sm['banned']} gesperrt, {sm['open_events']} offene Ereignis(se)"
        todo = []
        if sm["ports_unavailable"]:
            line += f" · Portprüfung fehlgeschlagen ({sm['ports_unavailable']} Server)"
            todo.append("Fehlgeschlagene Portprüfungen wiederholen")
        if sm["files_pending"]:
            todo.append(f"{sm['files_pending']} geänderte Systemdatei(en) prüfen")
        if sm["new_ports"]:
            todo.append(f"{sm['new_ports']} neue offene Port(s) prüfen")
        return line, todo
