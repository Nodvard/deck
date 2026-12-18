"""Dünner Client für die Proxmox-VE-Backup-API, nur über `ctx.http`, nie mit einem eigenen `httpx`-Client."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from .certificate import CHANGED_CODE, INVALID_CODE, INVALID_TEXT, normalize_fingerprint
from .job_edit import VZDUMP_JOB_KEYS, VZDUMP_RETENTION_KEYS
from .transport import (
    carries_foreign_text,
    certificate_changed,
    http_error_text,
    json_body,
    redirect_text,
    transport_text,
    unexpected_format_text,
)

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext

# Die Erweiterung führt eine eigene Proxmox-Verbindung: Erweiterungen importieren einander nicht, und die
# Proxmox-Erweiterung bietet keine Capability für Backup-Jobs und Tasks. Wer beide nutzt, trägt dieselbe Instanz
# zweimal ein.

NODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
"""Name eines Proxmox-Knotens, so wie er im Pfad einer Anfrage landet."""
TASK_LOG_LINES = 5000
READ_SECONDS = 90.0
READ_MAX_BYTES = 64 * 1024 * 1024
PAGE_MAX_BYTES = 4 * 1024 * 1024
TIME_LIMIT = "Zeitlimit erreicht."
SIZE_LIMIT = "Größenlimit erreicht."
TASK_ACCESS_DENIED = "Zugriff auf die Aufgaben eines Knotens fehlt."
TASK_ARCHIVE_UNCONFIRMED = "Aufgabenarchiv konnte nicht bestätigt werden."
LOG_UNCONFIRMED = "Protokoll konnte nicht bestätigt werden."


class ReadResult(list):
    complete = True
    order_known = True
    total: int | None = None
    loaded = 0
    memory = 0
    more = False
    units = ("Backup-Lauf", "Backup-Läufe", "Backup-Läufen")
    problem: str | None = None

    def __init__(self, rows: Iterable[Any] = (), *, coverage: ReadResult | None = None) -> None:
        super().__init__(rows)
        if coverage is not None:
            self.complete, self.order_known = coverage.complete, coverage.order_known
            self.total, self.loaded = coverage.total, coverage.loaded
            self.units, self.problem = coverage.units, coverage.problem

    @property
    def note(self) -> str | None:
        if self.complete:
            return None
        problem = self.problem
        if not self.order_known and problem is None:
            problem = TASK_ARCHIVE_UNCONFIRMED
        parts = [problem] if problem else []
        if self.order_known or self.loaded != self.total:
            singular, plural, dative = self.units
            if self.total is None:
                count = f"{self.loaded} {singular if self.loaded == 1 else plural}"
            else:
                count = f"{self.loaded} von {self.total} {singular if self.total == 1 else dative}"
            parts.append(f"Nur {count} gelesen.")
        if problem in (TIME_LIMIT, TASK_ARCHIVE_UNCONFIRMED, LOG_UNCONFIRMED):
            parts.append("Versuch es später erneut.")
        elif problem == TASK_ACCESS_DENIED:
            parts.append("Gib dem Zugang in Proxmox das Recht Sys.Audit auf dem Knoten.")
        return " ".join(parts)


class TaskReadResult(ReadResult):
    def __init__(self) -> None:
        super().__init__()
        self.unread_after: dict[str, int | None] = {}
        self.by_node: dict[str, ReadResult] = {}

    def coverage_for(self, node: str | None) -> ReadResult:
        return self.by_node.get(node, self) if node else self

    def latest_known(self, task: dict[str, Any] | None, *, node: str | None = None) -> bool:
        if self.coverage_for(node).complete:
            return True
        if not task or not isinstance(start := task.get("starttime"), int):
            return False
        tails = {node: self.unread_after[node]} if node in self.unread_after else self.unread_after
        # Auf demselben Knoten steht der bekannte Lauf bei gleichem Startzeitpunkt zuerst.
        return bool(tails) and all(
            tail is not None and (start > tail or (start == tail and task_node == task.get("node")))
            for task_node, tail in tails.items()
        )


def _reported_total(body: dict[str, Any]) -> int | None:
    total = body.get("total")
    return total if isinstance(total, int) and not isinstance(total, bool) and total >= 0 else None


def _matches_anchor(rows: Any, last: dict[str, Any]) -> bool:
    anchor = rows[0] if isinstance(rows, list) and rows else None
    return isinstance(anchor, dict) and (anchor.get("upid") or anchor) == (last.get("upid") or last)


def _valid_task_times(row: dict[str, Any]) -> bool:
    for key in ("starttime", "endtime"):
        stamp = row.get(key, 0)
        if type(stamp) is not int or stamp < 0:
            return False
    return True


class ProxmoxBackupApiError(Exception):
    """`status_code`: HTTP-Status der Antwort, falls es eine gab. `code`: fester Grund (`"certificate_changed"`,
    `"certificate_invalid"`), sonst `None`."""

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class ProxmoxBackupConnector:
    def __init__(
        self,
        ctx: "ExtensionContext",
        *,
        base_url: str,
        token_id: str,
        token_secret: str,
        tls_insecure_skip_verify: bool = False,
        tls_fingerprint_sha256: str | None = None,
    ) -> None:
        self._ctx = ctx
        self._base_url = base_url.rstrip("/")
        self._auth_header = {"Authorization": f"PVEAPIToken={token_id}={token_secret}"}
        self._token_id = token_id
        self._tls_insecure_skip_verify = tls_insecure_skip_verify
        self._pin: str | None = None
        self._pin_invalid = False
        try:
            self._pin = normalize_fingerprint(tls_fingerprint_sha256)
        except ValueError:
            self._pin_invalid = True

    @property
    def pinned(self) -> bool:
        """Ob die Verbindung an einen gemerkten Fingerabdruck gebunden ist."""
        return self._pin is not None

    def _tls(self) -> dict[str, Any]:
        """TLS-Angaben für `ctx.http`: der Fingerabdruck, wenn einer gemerkt ist, sonst der alte Schalter."""
        # Ein ungültiger Eintrag fällt nie auf den Schalter zurück (nie still „nicht prüfen“), sondern sperrt die
        # Verbindung; ein anderes Zertifikat ergibt später den Code "certificate_changed".
        if self._pin_invalid:
            raise ProxmoxBackupApiError(f"TLS -> {INVALID_TEXT}", code=INVALID_CODE)
        if self._pin is not None:
            return {"pinned_sha256": self._pin}
        return {"insecure_tls": self._tls_insecure_skip_verify}

    @property
    def host(self) -> str:
        return urlsplit(self._base_url).hostname or self._base_url

    @property
    def token_id(self) -> str:
        """Die Token-ID (`benutzer@bereich!name`), nie das Geheimnis; für Anleitungen mit fertigem `pveum`-Befehl."""
        return self._token_id

    async def _request(self, method: str, path: str, *, page: bool = False, **kwargs: Any) -> Any:
        url = f"{self._base_url}/api2/json{path}"
        headers = {**self._auth_header, **kwargs.pop("headers", {})}
        # Weder Ausnahmetext noch Antwort kommen in die Meldung (transport.py). Geworfen wird erst außerhalb des
        # `except`-Blocks, sonst hinge die httpx-Ausnahme (mit Teilen der fremden Antwort) als `__context__` dran.
        if self._pin_invalid:
            raise ProxmoxBackupApiError(f"{method} {path} -> {INVALID_TEXT}", code=INVALID_CODE)
        problem: str | None = None
        code: str | None = None
        cause: BaseException | None = None
        response: Any = None
        try:
            if page:
                headers["Accept-Encoding"] = "identity"
                async with self._ctx.http.stream(method, url, headers=headers, **self._tls(), **kwargs) as stream:
                    if stream.headers.get("content-encoding", "identity").strip().lower() != "identity":
                        raise ProxmoxBackupApiError("Proxmox hat eine nicht unterstützte Inhaltskodierung geliefert.")
                    body = bytearray()
                    async for chunk in stream.aiter_bytes(chunk_size=65536):
                        if len(body) + len(chunk) > PAGE_MAX_BYTES:
                            raise ProxmoxBackupApiError("Die Antwortseite von Proxmox ist zu groß.", code="read_limit")
                        body.extend(chunk)
                    response = httpx.Response(stream.status_code, content=bytes(body), headers=stream.headers)
            else:
                response = await self._ctx.http.request(method, url, headers=headers, **self._tls(), **kwargs)
        except ProxmoxBackupApiError:
            raise
        except Exception as exc:  # noqa: BLE001 - jeder Fehler wird hier vereinheitlicht
            problem = transport_text(exc, url)
            code = CHANGED_CODE if certificate_changed(exc) else None
            if page and isinstance(exc, httpx.TimeoutException):
                code = "read_timeout"
            cause = None if carries_foreign_text(exc) else exc
        if problem is not None:
            raise ProxmoxBackupApiError(f"{method} {path} -> {problem}", code=code) from cause
        if response.status_code >= 400:
            raise ProxmoxBackupApiError(http_error_text(method, path, response), status_code=response.status_code)
        if 300 <= response.status_code < 400:
            # `ctx.http` folgt keinen Weiterleitungen: die 3xx-Antwort kommt hier an. Die Adresse
            # steht bewusst nicht im Text (sie stammt vom Server).
            raise ProxmoxBackupApiError(redirect_text(response.status_code), status_code=response.status_code)
        body = json_body(response)
        if not isinstance(body, dict):
            raise ProxmoxBackupApiError(unexpected_format_text(response.status_code))
        return body if page else body.get("data")

    async def _pages(
        self, path: str, params: dict[str, Any], *, logs: bool = False,
        deadline: float | None = None, max_bytes: int | None = None,
        result: ReadResult | None = None, first_page: bool = False, stop_upid: str | None = None,
        page_lengths: list[int] | None = None,
    ) -> ReadResult:
        from .failure_text import relevant_lines

        result = result if result is not None else ReadResult()
        if logs:
            result.units = ("Protokollzeile", "Protokollzeilen", "Protokollzeilen")
        result.complete, result.more = True, False
        deadline = deadline if deadline is not None else time.monotonic() + READ_SECONDS
        # Der Ereignisloop kann einen Timer um bis zu einen Takt vorziehen.
        minimum_remaining = time.get_clock_info("monotonic").resolution if logs else 0.0
        max_bytes = READ_MAX_BYTES if max_bytes is None else max_bytes
        limit = params["limit"]
        previous = None
        seen = {str(row["upid"]) for row in result if row.get("upid")} if not logs else set()
        single_rows = checked_anchor = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= minimum_remaining:
                result.complete = False
                result.problem = TIME_LIMIT
                break
            overlap = bool(result) and not logs and not checked_anchor
            start = result.loaded - int(overlap)
            page_limit = max(limit, 2) if overlap else limit
            if single_rows:
                page_limit = 1
            anchor_body = None
            try:
                async with asyncio.timeout(remaining):
                    body = await self._request(
                        "GET", path, page=True, params={**params, "start": start, "limit": page_limit},
                        timeout=min(30.0, remaining),
                    )
                    if checked_anchor:
                        # Der Anker kann zwischen getrennten Abrufen verschwinden.
                        anchor_body = await self._request(
                            "GET", path, page=True, params={**params, "start": start - 1, "limit": 1},
                            timeout=min(30.0, remaining),
                        )
            except ProxmoxBackupApiError as exc:
                minimum = 2 if overlap else 1
                if exc.code == "read_limit" and page_limit > minimum:
                    limit = max(minimum, page_limit // 2)
                    continue
                if exc.code == "read_limit" and overlap and not single_rows:
                    single_rows = True
                    continue
                if not result.loaded and exc.code not in ("read_limit", "read_timeout"):
                    raise
                result.complete = False
                if exc.status_code == 403 and not logs:
                    result.problem = TASK_ACCESS_DENIED
                else:
                    result.problem = {
                        "read_limit": SIZE_LIMIT, "read_timeout": TIME_LIMIT,
                    }.get(exc.code, "Weitere Einträge waren nicht abrufbar.")
                break
            except TimeoutError:
                result.complete = False
                result.problem = TIME_LIMIT
                break
            rows = body.get("data")
            if not isinstance(rows, list):
                result.complete = False
                break
            total = _reported_total(body)
            anchor_total = _reported_total(anchor_body) if anchor_body is not None else None
            if not logs and len({result.total, total, anchor_total} - {None}) > 1:
                result.complete = result.order_known = False
                break
            if total is None:
                total = anchor_total
            if total is not None:
                if total < start + len(rows):
                    result.complete = result.order_known = False
                    if logs:
                        result.problem = LOG_UNCONFIRMED
                    break
                result.total = total
            if overlap or checked_anchor:
                anchor_rows = anchor_body.get("data") if anchor_body is not None else rows
                if not _matches_anchor(anchor_rows, result[-1]):
                    result.complete = result.order_known = False
                    break
            if overlap:
                if single_rows:
                    checked_anchor = True
                    continue
                rows = rows[1:]
            elif logs:
                signature = json.dumps(rows, ensure_ascii=False)
                if rows and signature == previous:
                    result.complete = False
                    break
                previous = signature
            if page_lengths is not None:
                page_lengths.append(len(rows))
            for row in rows:
                if not isinstance(row, dict):
                    result.complete = False
                    return result
                if not logs and not _valid_task_times(row):
                    result.complete = result.order_known = False
                    return result
                if not logs and row.get("upid"):
                    upid = str(row["upid"])
                    if upid in seen:
                        result.complete = result.order_known = False
                        return result
                    seen.add(upid)
                kept = relevant_lines([str(row.get("t") or "")]) if logs else []
                cost = sum(len(line) * 4 + 128 for line in kept) if logs else (
                    len(json.dumps(row)) * 4 + 1024
                )
                if result.memory + cost > max_bytes or time.monotonic() >= deadline:
                    result.complete = False
                    result.problem = SIZE_LIMIT if result.memory + cost > max_bytes else TIME_LIMIT
                    return result
                if not logs:
                    try:
                        json.dumps(row, ensure_ascii=False).encode("utf-8")
                    except UnicodeEncodeError:
                        result.complete = result.order_known = False
                        return result
                result.memory += cost
                result.loaded += 1
                if logs:
                    result.extend(kept)
                else:
                    result.append(row)
                    if stop_upid is not None and row.get("upid") == stop_upid:
                        return result
            checked_anchor = False
            if not rows:
                result.complete = result.total is None or result.loaded >= result.total
                if result.complete:
                    result.total = result.loaded
                return result
            if result.total is not None and result.loaded >= result.total:
                result.total = result.loaded
                return result
            if first_page:
                result.complete, result.more = False, True
                return result
        return result

    async def _archive_unchanged(
        self, path: str, params: dict[str, Any], rows: ReadResult, page_lengths: list[int], deadline: float,
    ) -> bool:
        """Bestätigt die Seiten vor dem zuletzt gelesenen Abschnitt."""
        start = 0
        for length in page_lengths[:-1]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                async with asyncio.timeout(remaining):
                    body = await self._request(
                        "GET", path, page=True, params={**params, "start": start, "limit": length},
                        timeout=min(30.0, remaining),
                    )
            except (TimeoutError, ProxmoxBackupApiError):
                return False
            end = start + length
            total = _reported_total(body)
            if (total is not None and total != rows.total) or body.get("data") != rows[start:end]:
                return False
            start = end
        return time.monotonic() < deadline

    async def list_jobs(self) -> list[dict[str, Any]]:
        """`GET /cluster/backup`: die konfigurierten VZDump-Zeitpläne (entspricht `/etc/pve/jobs.cfg`)."""
        return await self._request("GET", "/cluster/backup") or []

    async def not_backed_up(self) -> list[dict[str, Any]]:
        """`GET /cluster/backup-info/not-backed-up`: Proxmox' eigene Auswertung, welche Gäste kein Job erfasst.

        Sie berücksichtigt `all`, `exclude` und `pool`. Einträge: `vmid`, `name`, `type` ("qemu"/"lxc")."""
        return await self._request("GET", "/cluster/backup-info/not-backed-up") or []

    async def list_nodes(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/nodes") or []

    async def backup_storages(self, node: str) -> list[dict[str, Any]]:
        """Speicher des Knotens, die Backups aufnehmen können (`storage`, `shared`, `active`)."""
        return await self._request("GET", f"/nodes/{node}/storage", params={"content": "backup"}) or []

    async def backup_files(self, node: str, storage: str) -> list[dict[str, Any]]:
        """Backup-Dateien auf einem Speicher (`volid`, `vmid`, `ctime`, `size`)."""
        return await self._request(
            "GET", f"/nodes/{node}/storage/{storage}/content", params={"content": "backup"}, timeout=30.0
        ) or []

    async def guest_resources(self) -> list[dict[str, Any]]:
        """Alle Gäste der Verbindung (`vmid`, `node`, `pool`, `type`) für Jobs ohne VMID-Liste („alle Gäste“, Pool)."""
        return await self._request("GET", "/cluster/resources", params={"type": "vm"}) or []

    async def guest_config(self, node: str, guest_type: str, vmid: str) -> dict[str, Any]:
        """`GET /nodes/{node}/{qemu|lxc}/{vmid}/config`: Plattengrößen für die Platzprüfung (space.py).

        Braucht `VM.Audit`; fehlt das, fällt space.py auf `maxdisk` aus `/cluster/resources` zurück."""
        kind = "lxc" if guest_type == "lxc" else "qemu"
        return await self._request("GET", f"/nodes/{node}/{kind}/{vmid}/config") or {}

    async def list_tasks(
        self, *, limit: int = 500, deadline: float | None = None, upid: str | None = None,
        verify_archive: bool = False, active_only: bool = False, first_page_only: bool = False,
    ) -> TaskReadResult:
        """Liest zuerst die neuesten Backup-Aufgaben aller Knoten."""
        # Nicht `/cluster/tasks`: ein Ringpuffer der letzten ~25 Tasks, in dem Konsolen und VM-Starts die vzdump-Einträge
        # verdrängen (ein gesundes Backup stünde dann auf „unbekannt“).
        tasks = TaskReadResult()

        def found(node: str, rows: ReadResult) -> TaskReadResult | None:
            if upid is None or not rows or rows[-1].get("upid") != upid:
                return None
            row = rows[-1]
            row.setdefault("node", node)
            match = TaskReadResult()
            match.append(row)
            match.loaded = match.total = 1
            return match

        deadline = deadline if deadline is not None else time.monotonic() + READ_SECONDS
        try:
            async with asyncio.timeout(deadline - time.monotonic()):
                nodes = await self._request("GET", "/nodes") or []
        except TimeoutError:
            tasks.complete = False
            tasks.problem = TIME_LIMIT
            return tasks
        by_node = tasks.by_node
        used = 0
        names = list(dict.fromkeys(entry["node"] for entry in nodes if entry.get("node")))
        params = {"typefilter": "vzdump", "source": "active" if active_only else "all", "limit": limit}
        page_lengths: dict[str, list[int]] = {node: [] for node in names} if verify_archive else {}
        for index, node in enumerate(names):
            now = time.monotonic()
            first_deadline = now + (deadline - now) / (len(names) - index)
            try:
                by_node[node] = await self._pages(
                    f"/nodes/{node}/tasks",
                    params=params,
                    deadline=first_deadline, max_bytes=READ_MAX_BYTES - used, first_page=True, stop_upid=upid,
                    page_lengths=page_lengths.get(node),
                )
            except ProxmoxBackupApiError as exc:
                by_node[node] = ReadResult()
                by_node[node].complete = False
                by_node[node].problem = (
                    TASK_ACCESS_DENIED if exc.status_code == 403
                    else "Aufgaben eines Knotens waren nicht abrufbar."
                )
            if match := found(node, by_node[node]):
                return match
            used += by_node[node].memory
        tasks.total = 0
        problems: set[str] = set()
        for node, rows in by_node.items():
            path = f"/nodes/{node}/tasks"
            if rows.more and not first_page_only:
                old_memory = rows.memory
                await self._pages(
                    path, params=params,
                    deadline=deadline, max_bytes=READ_MAX_BYTES - used + old_memory, result=rows,
                    stop_upid=upid, page_lengths=page_lengths.get(node),
                )
                used += rows.memory - old_memory
                if match := found(node, rows):
                    return match
            lengths = page_lengths.get(node)
            if (
                rows.complete and lengths and len(lengths) > 1
                and not await self._archive_unchanged(path, params, rows, lengths, deadline)
            ):
                rows.complete = rows.order_known = False
            for row in rows:
                row.setdefault("node", node)
            tasks.extend(rows)
            tasks.loaded += rows.loaded
            tasks.memory += rows.memory
            tasks.complete = tasks.complete and rows.complete
            tasks.order_known = tasks.order_known and rows.order_known
            if not rows.complete:
                if problem := rows.problem or (None if rows.order_known else TASK_ARCHIVE_UNCONFIRMED):
                    problems.add(problem)
                last_start = rows[-1].get("starttime") if rows and rows.order_known else None
                tasks.unread_after[node] = last_start if isinstance(last_start, int) else None
            tasks.total = tasks.total + rows.total if tasks.total is not None and rows.total is not None else None
        if len(problems) > 1:
            tasks.problem = "Beim Lesen der Aufgaben sind mehrere Probleme aufgetreten."
        elif problems:
            tasks.problem = problems.pop()
        return tasks

    async def get_job(self, job_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/cluster/backup/{job_id}") or {}

    async def create_job(self, params: dict[str, Any]) -> Any:
        """Nur mit Parametern aus job_edit.build_job_create."""
        return await self._request("POST", "/cluster/backup", json=params)

    async def update_job(self, job_id: str, params: dict[str, Any]) -> Any:
        """Nur mit Parametern aus job_edit.build_job_update, nie mit Nutzereingaben direkt."""
        return await self._request("PUT", f"/cluster/backup/{job_id}", json=params)

    async def run_vzdump(
        self, node: str, vmid: str, *, storage: str | None = None, options: dict[str, Any] | None = None
    ) -> str:
        """`POST /nodes/{node}/vzdump`: startet sofort einen Lauf für eine VMID und gibt die UPID zurück.

        Wartet nicht auf das Ende: Erfolg heißt nur „Proxmox hat den Auftrag angenommen“."""
        # `options` sind die Einstellungen des Jobs, es gehen nur Schlüssel aus job_edit mit.
        payload: dict[str, Any] = {"vmid": vmid}
        allowed = (*VZDUMP_JOB_KEYS, *VZDUMP_RETENTION_KEYS)
        for key, value in (options or {}).items():
            if key in allowed:
                payload[key] = value
        if storage and "storage" not in payload:
            payload["storage"] = storage
        # Die Aufbewahrung geht immer mit, fehlt sie, gilt `keep-all=1`. Sonst räumt Proxmox nach der Regel des
        # Speichers auf und kann Sicherungen löschen, die der Job behalten hätte.
        if "prune-backups" not in payload and "maxfiles" not in payload:
            payload["prune-backups"] = "keep-all=1"
        return await self._request("POST", f"/nodes/{node}/vzdump", data=payload)

    # --- Wiederherstellen als Kopie (restore.py) -------------------------------------------------

    async def guest_backup_files(self, node: str, storage: str, vmid: str) -> list[dict[str, Any]]:
        """Nur die Sicherungen eines Gastes auf einem Speicher (Proxmox filtert nach `vmid`)."""
        return await self._request(
            "GET", f"/nodes/{node}/storage/{storage}/content",
            params={"content": "backup", "vmid": vmid}, timeout=30.0,
        ) or []

    async def guest_storages(self, node: str, content: str) -> list[dict[str, Any]]:
        """Speicher des Knotens, die `content` (`images` für VMs, `rootdir` für Container) aufnehmen."""
        return await self._request("GET", f"/nodes/{node}/storage", params={"content": content, "enabled": 1}) or []

    async def storage_status(self, node: str, storage: str) -> dict[str, Any]:
        """`type`, `content`, `active`, `enabled`, `avail`, `total` eines Speichers auf dem Knoten."""
        return await self._request("GET", f"/nodes/{node}/storage/{storage}/status") or {}

    async def next_vmid(self) -> int | None:
        value = await self._request("GET", "/cluster/nextid")
        return int(value) if str(value).isdigit() else None

    async def vmid_is_free(self, vmid: int) -> bool:
        """`GET /cluster/nextid?vmid=N`: Proxmox antwortet mit N, wenn die Nummer im ganzen Cluster frei ist, sonst
        mit 400. Sieht auch Gäste, die der Token nicht lesen darf."""
        try:
            value = await self._request("GET", "/cluster/nextid", params={"vmid": vmid})
        except ProxmoxBackupApiError as exc:
            if exc.status_code == 400:
                return False
            raise
        return str(value) == str(vmid)

    async def backup_config(self, node: str, volid: str) -> str:
        """Die Gast-Einstellungen in der Sicherung, als Text (`GET /nodes/{n}/vzdump/extractconfig`, nur lesend)."""
        value = await self._request("GET", f"/nodes/{node}/vzdump/extractconfig", params={"volume": volid}, timeout=60.0)
        return value if isinstance(value, str) else ""

    async def restore_guest(self, node: str, kind: str, params: dict[str, Any]) -> str:
        """`POST /nodes/{n}/qemu` bzw. `/lxc` mit Sicherung, gibt die UPID zurück.

        Nur Schlüssel aus `RESTORE_KEYS` (nie `force`, `start`, `live-restore`); der Pool ist immer `COPY_POOL`."""
        allowed = RESTORE_KEYS["lxc" if kind == "lxc" else "qemu"]
        payload = {key: value for key, value in params.items() if key in allowed}
        payload["pool"] = COPY_POOL
        path = f"/nodes/{node}/{'lxc' if kind == 'lxc' else 'qemu'}"
        return await self._request("POST", path, data=payload)

    async def task_status(self, node: str, upid: str) -> dict[str, Any]:
        # Die UPID landet im Pfad, daher vorher gegen das feste Muster prüfen.
        if not UPID_RE.fullmatch(upid):
            raise ProxmoxBackupApiError("Ungültige Aufgaben-Kennung von Proxmox.")
        return await self._request("GET", f"/nodes/{node}/tasks/{upid}/status") or {}

    async def task_log(
        self, node: str, upid: str, *, limit: int = TASK_LOG_LINES, deadline: float | None = None,
    ) -> ReadResult:
        """Relevante Protokollzeilen einer Aufgabe, seitenweise gelesen.

        Für fremde Aufgaben wie die nächtlichen Backups braucht der Zugang `Sys.Audit` auf dem Knoten."""
        # UPID und Knotenname landen im Pfad, daher vorher gegen feste Muster prüfen.
        if not UPID_RE.fullmatch(upid) or not NODE_RE.fullmatch(node):
            raise ProxmoxBackupApiError("Ungültige Aufgaben-Kennung von Proxmox.")
        return await self._pages(f"/nodes/{node}/tasks/{upid}/log", {"limit": limit}, logs=True, deadline=deadline)

    async def restore_tasks(self, node: str, vmid: int, worker: str) -> list[dict[str, Any]]:
        """Wiederherstellungs-Aufgaben (`qmrestore`/`vzrestore`) zu einer Nummer, um eine Kopie wiederzufinden,
        deren Kennung nie ankam (Verbindung beim Anlegen abgerissen)."""
        return await self._request(
            "GET", f"/nodes/{node}/tasks", params={"typefilter": worker, "vmid": vmid, "source": "all", "limit": 50},
        ) or []

    async def update_guest_config(self, node: str, kind: str, vmid: str, params: dict[str, Any]) -> Any:
        """`PUT .../config` nur für die neu angelegte Kopie (restore.py prüft die Nummer vorher) und nur mit den
        Schlüsseln aus `FINISH_KEYS` und `net<N>`."""
        payload = {k: v for k, v in params.items() if k in FINISH_KEYS or NET_KEY_RE.fullmatch(k)}
        return await self._request("PUT", f"/nodes/{node}/{'lxc' if kind == 'lxc' else 'qemu'}/{vmid}/config", data=payload)

    async def permissions(self, path: str) -> dict[str, Any]:
        """Die wirksamen Rechte des Tokens auf `path` (`GET /access/permissions`, jeder darf das für sich selbst).

        Ergebnis wie `{"VM.Allocate": 1, ...}`, leer ohne Rechte."""
        data = await self._request("GET", "/access/permissions", params={"path": path}) or {}
        rights = data.get(path) if isinstance(data, dict) else None
        return rights if isinstance(rights, dict) else {}

    async def version(self) -> str:
        data = await self._request("GET", "/version") or {}
        return str(data.get("version") or "") if isinstance(data, dict) else ""

    async def ha_resources(self) -> list[dict[str, Any]]:
        """`GET /cluster/ha/resources` (`Sys.Audit` auf `/`): HA-Regeln, die einen Gast von selbst starten können."""
        return await self._request("GET", "/cluster/ha/resources") or []


UPID_RE = re.compile(
    r"UPID:[A-Za-z0-9-]+:[0-9A-Fa-f]{8,16}:[0-9A-Fa-f]{8,16}:[0-9A-Fa-f]{8,16}:[A-Za-z0-9_-]+:[A-Za-z0-9_.-]*:[^\s:/?#%]+:"
)
"""Aufgaben-Kennung von Proxmox (`UPID:<knoten>:<pid>:<pstart>:<start>:<art>:<nummer>:<benutzer>:`). Sie landet im Pfad
einer Anfrage, darum nichts, was den Pfad verlassen oder eine Abfrage anhängen könnte (`/`, `?`, `#`, `%`)."""
NET_KEY_RE = re.compile(r"net\d+")
FINISH_KEYS = frozenset({"onboot", "name", "hostname", "description", "digest"})

COPY_POOL = "nodvard-kopien"
"""Der Pool, in dem jede Kopie entsteht. Fest, nie aus einer Anfrage oder dem Payload der Aktion: der Zugang hat
`VM.Allocate` nur auf diesem Pool, so kann Nodvard Deck nirgends sonst einen Gast anlegen. Die Proxmox-Erweiterung
legt Pool und Rechte an und trägt denselben Namen selbst ein (kein Import zwischen Erweiterungen)."""

RESTORE_KEYS: dict[str, frozenset[str]] = {
    "qemu": frozenset({"vmid", "archive", "storage", "unique", "name", "onboot", "pool"}),
    "lxc": frozenset({"vmid", "ostemplate", "restore", "storage", "unique", "hostname", "onboot", "pool"}),
}
"""Was beim Wiederherstellen als Kopie an Proxmox geht; `pool` setzt `restore_guest` selbst auf `COPY_POOL`.
Bewusst nicht dabei: `force` (überschriebe einen vorhandenen Gast mit derselben Nummer), `start`, `live-restore`,
`ha-managed`."""
