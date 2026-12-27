"""Metrik-Verlauf für Hosts ohne eigene Anbieter-Historie in einer eigenen SQLite-Datei (`metrics.db`), die
jederzeit gelöscht werden darf."""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Iterable
from itertools import islice
from pathlib import Path
from typing import Any

from ..services.icmp import PingError

logger = logging.getLogger("nodvard_deck.metrics")

# Stufen: Rohwerte alle `interval_s` für `raw_retention_h`, daraus 5-Minuten-Verdichtung (Mittel/Min/Max) für
# `rollup_retention_d`.
ROLLUP_S = 300

_ROLLUP = """
    INSERT OR REPLACE INTO rollup (host_id, metric, ts, avg, min, max, n)
    SELECT host_id, metric, ts - ts % :step, AVG(value), MIN(value), MAX(value), COUNT(*)
    FROM raw WHERE ts >= :start AND ts < :until
"""
# SQLite nimmt value aus der Zeile mit MAX(ts).
_PING_ROLLUP_LAST = """
    INSERT INTO ping_rollup_last (host_id, metric, ts, last_ts, last_value)
    SELECT host_id, metric, ts - ts % :step, MAX(ts), value
    FROM raw WHERE ts >= :start AND ts < :until AND metric IN ('ping_available', 'ping_error')
"""
_ROLLUP_GROUP = " GROUP BY host_id, metric, ts - ts % :step"
_PING_ROLLUP_UPDATE = """
    ON CONFLICT (host_id, metric, ts) DO UPDATE SET last_ts = excluded.last_ts, last_value = excluded.last_value
    WHERE excluded.last_ts >= ping_rollup_last.last_ts
"""

RANGES: dict[str, int] = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
"""Erlaubte Zeiträume (Sekunden), für jeden Anbieter dieselben."""

_MAX_POINTS = 720
"""Obergrenze je Kurve: mehr Punkte als Pixel bringen nichts, kosten nur JSON."""

# Die Präfixbereiche lassen sich über den Primärschlüssel eingrenzen.
_FS_PREFIX = "fs_used_percent:"
_FS_END = "fs_used_percent;"
_ROOT_FS = _FS_PREFIX + "/"
_FS_TREE_END = _FS_PREFIX + "0"
_MAX_FS_NAME_BYTES = 256
_MAX_EXTRA_FILESYSTEMS = 31  # Ein Platz bleibt für das Wurzel-Dateisystem frei.
_GUEST_POWER_STATES = ("running", "stopped", "paused")

LATEST_WINDOW_S = 600
"""Ältere Werte zählen nicht als "letzter Wert" (Cockpit-Auslastung); der Server fehlt dann ganz."""

STALE_AFTER_S = 120
"""Ab diesem Alter gilt ein letzter Wert als veraltet (der Sammler misst alle 30 s, 4 Messungen fehlen)."""

LATEST_METRICS = ("cpu_percent", "mem_used_bytes", "mem_total_bytes", "root_used_bytes", "root_total_bytes", "uptime_s")
"""Was das Cockpit aus dem Verlauf braucht: CPU, RAM, Platte (Wurzel-Dateisystem), Betriebszeit."""


def without_filesystem_metrics[T](values: dict[str, T]) -> dict[str, T]:
    return {name: value for name, value in values.items() if not name.startswith(_FS_PREFIX)}


def _step_for(range_s: int, native_s: int) -> int:
    step = native_s
    while range_s / step > _MAX_POINTS:
        step *= 2
    return step


def _is_measurement(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _has_values(values: dict[str, float]) -> bool:
    return any(_is_measurement(value) for value in values.values())


class MetricsStore:
    """Dünne, synchrone sqlite3-Schicht; die eine Verbindung verträgt keine parallelen Threads, darum läuft jeder
    Zugriff unter `_lock`."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    def _db(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(self._path, check_same_thread=False, timeout=10)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript(
                    f"""
                    CREATE TABLE IF NOT EXISTS raw (
                        host_id TEXT NOT NULL, metric TEXT NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,
                        PRIMARY KEY (host_id, metric, ts)
                    ) WITHOUT ROWID;
                    CREATE TABLE IF NOT EXISTS rollup (
                        host_id TEXT NOT NULL, metric TEXT NOT NULL, ts INTEGER NOT NULL,
                        avg REAL NOT NULL, min REAL NOT NULL, max REAL NOT NULL, n INTEGER NOT NULL,
                        PRIMARY KEY (host_id, metric, ts)
                    ) WITHOUT ROWID;
                    CREATE TABLE IF NOT EXISTS ping_rollup_last (
                        host_id TEXT NOT NULL, metric TEXT NOT NULL, ts INTEGER NOT NULL,
                        last_ts INTEGER NOT NULL, last_value REAL NOT NULL,
                        PRIMARY KEY (host_id, metric, ts)
                    ) WITHOUT ROWID;
                    CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
                    -- Auch ältere Versionen löschen Rohwerte und verdichtete Fenster direkt.
                    CREATE TRIGGER IF NOT EXISTS keep_pruned_ping_sample AFTER DELETE ON raw
                    WHEN OLD.metric IN ('ping_available', 'ping_error')
                        AND EXISTS (
                            SELECT 1 FROM rollup WHERE host_id = OLD.host_id AND metric = OLD.metric
                            AND ts = OLD.ts - OLD.ts % {ROLLUP_S}
                        )
                    BEGIN
                        INSERT INTO ping_rollup_last (host_id, metric, ts, last_ts, last_value)
                        VALUES (OLD.host_id, OLD.metric, OLD.ts - OLD.ts % {ROLLUP_S}, OLD.ts, OLD.value)
                        {_PING_ROLLUP_UPDATE};
                    END;
                    CREATE TRIGGER IF NOT EXISTS prune_ping_rollup_last AFTER DELETE ON rollup
                    WHEN OLD.metric IN ('ping_available', 'ping_error')
                    BEGIN
                        DELETE FROM ping_rollup_last WHERE host_id = OLD.host_id AND metric = OLD.metric AND ts = OLD.ts;
                    END;
                    """
                )
                # Ältere Deck-Versionen schreiben rollup ohne Spaltenliste.
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    columns = {row[1] for row in conn.execute("PRAGMA table_info(rollup)")}
                    extra = columns & {"last_ts", "last_value"}
                    if len(extra) == 2:
                        conn.execute(
                            "INSERT OR REPLACE INTO ping_rollup_last "
                            "SELECT host_id, metric, ts, last_ts, last_value FROM rollup "
                            "WHERE last_ts IS NOT NULL AND last_value IS NOT NULL"
                        )
                    for column in sorted(extra):
                        conn.execute(f"ALTER TABLE rollup DROP COLUMN {column}")
                self._conn = conn
            return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _filesystem_metrics(db: sqlite3.Connection, table: str, host_id: str, since: int = 0) -> set[str]:
        return {name for (name,) in db.execute(
            f"SELECT DISTINCT metric FROM {table} WHERE host_id = ? "  # nosec B608 - feste Tabellennamen
            "AND metric > ? AND metric < ? AND ts >= ? AND length(CAST(metric AS BLOB)) <= ? ORDER BY metric LIMIT ?",
            (host_id, _ROOT_FS, _FS_TREE_END, since, _MAX_FS_NAME_BYTES, _MAX_EXTRA_FILESYSTEMS),
        )}

    @staticmethod
    def _filesystem_last_seen(db: sqlite3.Connection, host_id: str, metric: str) -> int:
        (last_seen,) = db.execute(
            "SELECT MAX(ts) FROM ("
            "SELECT MAX(ts) AS ts FROM raw WHERE host_id = :host AND metric = :metric UNION ALL "
            "SELECT MAX(ts) FROM rollup WHERE host_id = :host AND metric = :metric)",
            {"host": host_id, "metric": metric},
        ).fetchone()
        return last_seen

    def insert(self, host_id: str, ts: int, values: dict[str, float]) -> None:
        rows = []
        filesystems = {}
        for name, value in values.items():
            if not _is_measurement(value):
                continue
            if not name.startswith(_FS_PREFIX) or name == _ROOT_FS:
                rows.append((host_id, name, ts, float(value)))
            elif name.startswith(_ROOT_FS) and len(name.encode()) <= _MAX_FS_NAME_BYTES:
                filesystems[name] = float(value)
        if not rows and not filesystems:
            return
        with self._lock:
            db = self._db()
            with db:
                if filesystems:
                    known = self._filesystem_metrics(db, "raw", host_id) | self._filesystem_metrics(db, "rollup", host_id)
                    known = set(sorted(known)[:_MAX_EXTRA_FILESYSTEMS])
                    free = _MAX_EXTRA_FILESYSTEMS - len(known)
                    new_names = [name for name in filesystems if name not in known]
                    if len(new_names) > free:
                        absent = [(self._filesystem_last_seen(db, host_id, name), name) for name in known - filesystems.keys()]
                        replaceable = ((host_id, name) for last_seen, name in sorted(absent) if last_seen < ts)
                        replaced = list(islice(replaceable, len(new_names) - free))
                        for table in ("raw", "rollup"):
                            db.executemany(
                                f"DELETE FROM {table} WHERE host_id = ? AND metric = ?",  # nosec B608 - feste Tabellennamen
                                replaced,
                            )
                        free += len(replaced)
                    admitted = known.intersection(filesystems) | set(new_names[:free])
                    rows.extend((host_id, name, ts, filesystems[name]) for name in admitted)
                db.executemany("INSERT OR REPLACE INTO raw VALUES (?, ?, ?, ?)", rows)
                progress = dict(db.execute("SELECT key, value FROM state"))
                bucket = ts - ts % ROLLUP_S
                # Nachzügler in abgeschlossenen Fenstern sofort nachziehen, solange alle Rohwerte vorliegen.
                if progress.get("raw_pruned_before", 0) <= bucket < progress.get("rolled_until", 0):
                    for _, metric, _, _ in rows:
                        where = " AND host_id = :host_id AND metric = :metric" + _ROLLUP_GROUP
                        params = {"step": ROLLUP_S, "start": bucket, "until": bucket + ROLLUP_S,
                                  "host_id": host_id, "metric": metric}
                        db.execute(_ROLLUP + where, params)
                        if metric in ("ping_available", "ping_error"):
                            db.execute(_PING_ROLLUP_LAST + where + _PING_ROLLUP_UPDATE, params)

    def maintain(self, now: int, *, raw_retention_s: int, rollup_retention_s: int) -> None:
        """Verdichtet abgeschlossene 5-Minuten-Fenster und löscht Altes."""
        with self._lock:
            db = self._db()
            progress = dict(db.execute("SELECT key, value FROM state"))
            start = progress.get("rolled_until", 0)
            until = now - now % ROLLUP_S
            # Nach einem Rückwechsel können schon verdichtete Fenster noch Rohwerte haben.
            ping_start = min(start, progress.get("ping_rolled_until", 0))
            ping_until = max(start, until)
            # Bereits entfernte Rohwerte stehen für eine erneute Verdichtung nicht mehr zur Verfügung.
            raw_cutoff = max(now - raw_retention_s, progress.get("raw_pruned_before", 0))
            with db:
                if until > start:
                    params = {"step": ROLLUP_S, "start": start - start % ROLLUP_S, "until": until}
                    db.execute(_ROLLUP + _ROLLUP_GROUP, params)
                    db.execute("INSERT OR REPLACE INTO state VALUES ('rolled_until', ?)", (until,))
                if ping_until > ping_start:
                    params = {"step": ROLLUP_S, "start": ping_start - ping_start % ROLLUP_S, "until": ping_until}
                    db.execute(_PING_ROLLUP_LAST + _ROLLUP_GROUP + _PING_ROLLUP_UPDATE, params)
                    db.execute("INSERT OR REPLACE INTO state VALUES ('ping_rolled_until', ?)", (ping_until,))
                db.execute("DELETE FROM raw WHERE ts < ?", (raw_cutoff,))
                db.execute("INSERT OR REPLACE INTO state VALUES ('raw_pruned_before', ?)", (raw_cutoff,))
                db.execute("DELETE FROM rollup WHERE ts < ?", (now - rollup_retention_s,))
                db.execute("DELETE FROM ping_rollup_last WHERE ts < ?", (now - rollup_retention_s,))

    def latest(
        self, host_ids: Iterable[str], now: int, *, max_age_s: int, metrics: Iterable[str] = LATEST_METRICS,
    ) -> dict[str, dict[str, tuple[int, float]]]:
        """Letzter Rohwert je (Host, Metrik) innerhalb von `max_age_s` als `{host_id: {metrik: (ts, wert)}}`, Hosts
        ohne Wert fehlen."""
        since = now - max_age_s
        names = tuple(metrics)
        found: dict[str, dict[str, tuple[int, float]]] = {}
        with self._lock:
            db = self._db()
            # Je Paar ein Sprung auf den Primärschlüssel: Ein Bereichsscan über `ts` läse die ganze Tabelle, denn
            # `ts` steht im Schlüssel hinten.
            for host_id in host_ids:
                for metric in names:
                    row = db.execute(
                        "SELECT ts, value FROM raw WHERE host_id = ? AND metric = ? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                        (host_id, metric, since),
                    ).fetchone()
                    if row is not None:
                        found.setdefault(host_id, {})[metric] = (int(row[0]), float(row[1]))
        return found

    def query(self, host_id: str, range_name: str, now: int, *, interval_s: int, raw_retention_s: int) -> dict[str, Any]:
        range_s = RANGES[range_name]
        since = now - range_s
        use_raw = range_s <= raw_retention_s
        step = _step_for(range_s, interval_s if use_raw else ROLLUP_S)
        with self._lock:
            db = self._db()
            table = "raw" if use_raw else "rollup"
            stats = "AVG(value), MAX(value)" if use_raw else "SUM(avg * n) / SUM(n), MAX(max)"
            filesystems = [_ROOT_FS, *self._filesystem_metrics(db, table, host_id, since)]
            placeholders = ", ".join("?" for _ in filesystems)
            rows = db.execute(
                f"SELECT metric, ts - ts % ?, {stats} FROM {table} "  # nosec B608 - feste Bezeichner
                "WHERE host_id = ? AND ts >= ? "
                f"AND metric != 'ping_error' AND (metric < ? OR metric >= ? OR metric IN ({placeholders})) "
                "GROUP BY metric, ts - ts % ?",
                (step, host_id, since, _FS_PREFIX, _FS_END, *filesystems, step),
            ).fetchall()
        return columnar(((m, ts, avg, mx) for m, ts, avg, mx in rows), step=step, since=since, now=now)

    def query_hosts(
        self, host_id: str, aliases: Iterable[str], range_name: str, now: int, *, interval_s: int, raw_retention_s: int,
    ) -> dict[str, Any]:
        aliases = tuple(aliases)
        result = self.query(host_id, range_name, now, interval_s=interval_s, raw_retention_s=raw_retention_s)
        extra_filesystems = sum(m.startswith(_FS_PREFIX) and m != _ROOT_FS for m in result["series"])
        for alias in aliases:
            data = self.query(alias, range_name, now, interval_s=interval_s, raw_retention_s=raw_retention_s)
            for metric, values in data["series"].items():
                if metric.startswith(_FS_PREFIX) and metric != _ROOT_FS and metric not in result["series"]:
                    if extra_filesystems >= _MAX_EXTRA_FILESYSTEMS:
                        continue
                    extra_filesystems += 1
                series = result["series"].setdefault(metric, [None] * len(values))
                peaks = result["max"].setdefault(metric, [None] * len(values))
                for index, value in enumerate(values):
                    if series[index] is None:
                        series[index] = value
                        peaks[index] = data["max"][metric][index]
        range_s = RANGES[range_name]
        host_ids = (host_id, *aliases)
        since = now - range_s
        include_rollup = range_s > raw_retention_s
        with self._lock, self._db() as db:
            db.execute("BEGIN")
            latest = self._latest_ping_metric(
                host_ids, "ping_available", since, now, include_rollup=include_rollup,
            )
            availability = latest[2] if latest is not None else None
            error = self._latest_ping_metric(
                host_ids, "ping_error", since, now, include_rollup=include_rollup,
            ) if availability == 0 else None
        result["ping_available_latest"] = availability
        code = error[2] if error is not None and latest is not None and error[:2] == latest[:2] else None
        result["ping_error_latest"] = next(
            (reason.name.lower() for reason in PingError if reason.value == code), None,
        )
        return result

    def _latest_ping_metric(
        self, host_ids: Iterable[str], metric: str, since: int, now: int, *, include_rollup: bool,
    ) -> tuple[str, int, float | None] | None:
        latest = None
        db = self._db()
        for host_id in host_ids:
            raw = db.execute(
                "SELECT ts, value FROM raw WHERE host_id = ? AND metric = ? "
                "AND ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 1",
                (host_id, metric, since, now),
            ).fetchone()
            if raw is not None and (latest is None or raw[0] > latest[1]):
                latest = (host_id, *raw)
            if include_rollup:
                # Ohne letzten Wert ist der Zustand nur bei gleichen Messwerten bekannt.
                rolled = db.execute(
                    "SELECT COALESCE(last_ts, r.ts), COALESCE(last_value, CASE WHEN min = max THEN max END) "
                    "FROM rollup r LEFT JOIN ping_rollup_last USING (host_id, metric, ts) "
                    "WHERE r.host_id = ? AND r.metric = ? AND r.ts BETWEEN ? AND ? "
                    "AND COALESCE(last_ts, r.ts) BETWEEN ? AND ? ORDER BY r.ts DESC LIMIT 1",
                    (host_id, metric, since - since % ROLLUP_S, now, since, now),
                ).fetchone()
                if rolled is not None and (latest is None or rolled[0] > latest[1]):
                    latest = (host_id, *rolled)
        return latest


def columnar(rows: Iterable[tuple[str, int, float, float | None]], *, step: int, since: int, now: int) -> dict[str, Any]:
    """Macht aus `(metric, bucket_ts, avg, max)` eine gemeinsame Zeitachse mit einer Werteliste je Metrik; Lücken
    bleiben `None`, damit die Kurve sie als Lücke zeigt."""
    by_metric: dict[str, dict[int, tuple[float, float | None]]] = {}
    for metric, ts, avg, mx in rows:
        if avg is None:
            continue
        by_metric.setdefault(metric, {})[int(ts)] = (float(avg), float(mx) if mx is not None else None)
    first = since - since % step + step
    timestamps = list(range(first, now + 1, step))
    series = {m: [points.get(t, (None,))[0] for t in timestamps] for m, points in by_metric.items()}
    peaks = {m: [points.get(t, (None, None))[1] for t in timestamps] for m, points in by_metric.items()}
    return {"step_s": step, "timestamps": timestamps, "series": series, "max": peaks}


def _history_buckets(data: dict[str, Any], step: int, since: int, now: int) -> dict[str, dict[int, tuple[float, float | None]]]:
    result = {}
    for metric, series in data["series"].items():
        peaks = data.get("max", {}).get(metric, ())
        buckets: dict[int, tuple[list[float], list[float]]] = {}
        for i, (ts, value) in enumerate(zip(data["timestamps"], series)):
            bucket = ts - ts % step
            if not since < bucket <= ts <= now or not _is_measurement(value):
                continue
            values, maxima = buckets.setdefault(bucket, ([], []))
            values.append(value)
            if i < len(peaks) and _is_measurement(peaks[i]):
                maxima.append(peaks[i])
        if buckets:
            result[metric] = {
                ts: (sum(values) / len(values), max(maxima, default=None))
                for ts, (values, maxima) in buckets.items()
            }
    return result


def combine_history(local: dict[str, Any], provider: dict[str, Any], range_name: str, now: int) -> dict[str, Any] | None:
    """Ergänzt ältere Anbieterwerte je Metrik und erhält Lücken ab der ersten eigenen Messung."""
    timestamps = local["timestamps"]
    step = local["step_s"]
    span = max(step, provider["step_s"])
    series = local["series"].copy()
    peaks = local["max"].copy()
    added = False
    for metric, points in _history_buckets(provider, step, now - RANGES[range_name], now).items():
        values = series.get(metric, [None] * len(timestamps)).copy()
        maxima = peaks.get(metric, [None] * len(timestamps)).copy()
        first_local = next((i for i, value in enumerate(values) if _is_measurement(value)), len(timestamps))
        # Ein grober Anbieterwert gilt bis zum nächsten erwarteten Messpunkt.
        point = (None, None)
        until = float("-inf")
        for i, ts in enumerate(timestamps[:first_local]):
            if ts in points:
                point = points[ts]
                until = ts + span
            if ts < until:
                values[i], maxima[i] = point
                added = True
        series[metric] = values
        peaks[metric] = maxima
    return {**local, "series": series, "max": peaks} if added else None


class MetricsCollector:
    """Sammelt Metriken für `metrics.db` (Hosts ohne eigene Historie, alle `interval_s`); von Hosts mit eigener
    Anbieter-Historie hält er nur den aktuellen Wert im Speicher."""

    def __init__(self, store: MetricsStore, *, interval_s: int, raw_retention_s: int, rollup_retention_s: int) -> None:
        self.store = store
        self.interval_s = interval_s
        self.raw_retention_s = raw_retention_s
        self.rollup_retention_s = rollup_retention_s
        self.sample_timeout_s: float = max(10, interval_s - 2)
        self._task: asyncio.Task[None] | None = None
        self._delivery_task: asyncio.Task[None] | None = None
        self._delivery_lock = asyncio.Lock()
        self._delivery_requested = False
        self._last_maintain = 0.0
        self._current: dict[str, tuple[int, dict[str, float]]] = {}
        self._power_states: dict[str, tuple[str, float]] = {}
        self._successes: dict[str, int] = {}

    def start(self) -> None:
        if self.interval_s > 0 and self._task is None:
            self._start_delivery()
            self._task = asyncio.create_task(self._loop(), name="metrics-collector")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._delivery_task is not None:
            self._delivery_task.cancel()
            try:
                await self._delivery_task
            except asyncio.CancelledError:
                pass
            self._delivery_task = None
        await asyncio.to_thread(self.store.close)

    def _start_delivery(self) -> None:
        self._delivery_requested = True
        if self._delivery_task is None or self._delivery_task.done():
            self._delivery_task = asyncio.create_task(self._deliver_pending(), name="metrics-notifications")

    async def _deliver_pending(self) -> None:
        from ..db.session import get_sessionmaker
        from ..services import metrics_alerts

        try:
            while True:
                self._delivery_requested = False
                async with get_sessionmaker()() as session:
                    delivered = await metrics_alerts.deliver_next(session, self._delivery_lock)
                if not delivered and not self._delivery_requested:
                    return
        except Exception:
            logger.exception("metrics_notification_delivery_failed")

    async def _loop(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.collect_once()
            except Exception:  # noqa: BLE001 - der Sammler darf nie sterben
                logger.exception("metrics_collect_failed")
            await asyncio.sleep(max(1.0, self.interval_s - (time.monotonic() - started)))

    async def collect_once(self) -> int:
        from sqlalchemy import select

        from ..db.session import session_scope
        from ..models import Host
        from ..services import hosts as hosts_service
        from ..services import metrics_alerts
        from . import gate
        from .demo_seed import still_demo_host_ids

        async with session_scope() as session:
            hosts = (await session.execute(select(Host).where(Host.enabled.is_(True)))).scalars().all()
            demo_ids = await still_demo_host_ids(session)
            targets = [(h.id, hosts_service.host_to_sdk(h), h.provider_ext_id) for h in hosts if h.id not in demo_ids]

        semaphore = asyncio.Semaphore(4)
        now = int(time.time())
        self._successes = {}
        power_states: dict[str, tuple[str, float]] = {}
        providers = await asyncio.gather(
            *(resolve_metrics_provider(sdk_host, ext_id) for _, sdk_host, ext_id in targets),
        )
        own_history: dict[int, tuple[Any, list[Any]]] = {}
        sampled: list[tuple[str, Any, Any, int | None]] = []
        uptimes: dict[str, tuple[int, float | None]] = {}
        boot_times: dict[str, float] = {}
        ssh_samples: set[str] = set()
        for (host_id, sdk_host, _), provider in zip(targets, providers, strict=True):
            if provider is None:
                continue
            if getattr(provider, "history", None) is not None:
                own_history.setdefault(id(provider), (provider, []))[1].append(sdk_host)
                continue
            fallback = guest_metrics_fallback(sdk_host, provider)
            batch_id = None
            if getattr(fallback, "history", None) is not None:
                batch_id = id(fallback)
                own_history.setdefault(batch_id, (fallback, []))[1].append(sdk_host)
            sampled.append((host_id, sdk_host, provider, batch_id))

        batches = {
            batch_id: asyncio.create_task(self._sample_current(provider, hosts, semaphore, power_states))
            for batch_id, (provider, hosts) in own_history.items()
        }

        async def _one(host_id: str, sdk_host: Any, provider: Any, batch_id: int | None) -> bool:
            if batch_id is not None:
                # Der gebündelte Gastzustand entscheidet auch bei SSH-Messungen, ob der Gast läuft.
                await batches[batch_id]
                metadata = sdk_host.metadata
                state = self.power_state(host_id, metadata)
                if metadata.get("gone_since") or state in ("stopped", "paused"):
                    return False
                if state != metadata.get("power_state"):
                    sdk_host = sdk_host.model_copy(update={"metadata": {**metadata, "power_state": state}})
            async with semaphore:
                try:
                    owner = metrics_provider_owner(provider)
                    if owner is None:
                        raise ValueError("Kein eindeutiger MetricsProvider registriert.")
                    with gate.authorized_ssh(host_id, operations=frozenset({"command"}), ext_id=owner):
                        values = await asyncio.wait_for(provider.sample(sdk_host), timeout=self.sample_timeout_s)
                except Exception as exc:  # noqa: BLE001 - Lücke statt Absturz
                    logger.info("metrics_sample_failed host=%s error=%s", host_id, str(exc) or type(exc).__name__)
                    return False
            sampled_at = int(time.time())
            started = values.get("boot_time_s")
            ssh = callable(getattr(provider, "boot_sample", None))
            uptime = values.get("boot_uptime_s")
            if uptime is None and (not ssh or _is_measurement(started)):
                uptime = values.get("uptime_s")
            values = {name: value for name, value in values.items() if name not in ("boot_time_s", "boot_uptime_s")}
            if _has_values(values):
                self._successes[host_id] = sampled_at
            try:
                await asyncio.to_thread(self.store.insert, host_id, sampled_at if batch_id is not None else now, values)
            except (OSError, sqlite3.Error):
                logger.exception("metrics_store_failed host=%s", host_id)
                return False
            if _is_measurement(started) or _is_measurement(uptime):
                uptimes[host_id] = (sampled_at, uptime)
                if _is_measurement(started):
                    boot_times[host_id] = started
                if ssh:
                    ssh_samples.add(host_id)
            return True

        # Die Anbieter mit eigener Historie laufen neben den Einzelmessungen, damit langsame Server sie nicht aufhalten.
        results = await asyncio.gather(
            *(_one(*entry) for entry in sampled),
            *batches.values(),
        )
        stored = sum(1 for ok in results[: len(sampled)] if ok)
        from ..services import reboots

        ssh_targets = {host_id for host_id, _, provider, _ in sampled if callable(getattr(provider, "boot_sample", None))}
        for _, history_hosts in own_history.values():
            for host in history_hosts:
                current = self._current.get(host.id)
                if host.id not in ssh_targets and current and current[0] >= now and "uptime_s" in current[1]:
                    uptimes.setdefault(host.id, (current[0], current[1]["uptime_s"]))
        await self._read_boot_times(targets, providers, uptimes, semaphore, boot_times=boot_times, ssh_samples=ssh_samples)
        monitored = {host_id for (host_id, _, _), provider in zip(targets, providers, strict=True) if provider is not None}
        async with self._delivery_lock:
            if await reboots.check(uptimes, boot_times=boot_times, interval_s=self.interval_s, ssh_samples=ssh_samples):
                self._start_delivery()
            async with session_scope() as session:
                queued = await metrics_alerts.check(
                    session, monitored, self._successes, int(time.time()), power_states=power_states,
                )
        if queued or self._task is not None:
            self._start_delivery()
        known = {host_id for host_id, _, _ in targets}
        self._current = {host_id: entry for host_id, entry in self._current.items() if host_id in known}
        history_ids = {host.id for _, hosts in own_history.values() for host in hosts}
        self._power_states = {host_id: entry for host_id, entry in self._power_states.items() if host_id in history_ids}
        await self.maintain_if_due(now)
        return stored

    async def maintain_if_due(self, now: int) -> None:
        started = time.monotonic()
        if self._last_maintain == 0.0 or started - self._last_maintain >= ROLLUP_S:
            await asyncio.to_thread(
                self.store.maintain, now,
                raw_retention_s=self.raw_retention_s, rollup_retention_s=self.rollup_retention_s,
            )
            self._last_maintain = started

    async def _read_boot_times(
        self, targets: list[tuple[str, Any, str | None]], providers: list[Any],
        uptimes: dict[str, tuple[int, float | None]], semaphore: asyncio.Semaphore,
        *, boot_times: dict[str, float] | None = None, ssh_samples: set[str] | None = None,
    ) -> None:
        from nodvard_sdk.capabilities import MetricsProvider

        from ..ext.runtime import get_extension_runtime
        from . import gate

        readers = [p for p in get_extension_runtime().capabilities.query(MetricsProvider)
                   if callable(getattr(p, "boot_sample", None))]

        async def read(host_id, host, provider):
            if not host.has_credential or host.os_family != "linux" or callable(getattr(provider, "boot_sample", None)):
                return
            if host.metadata.get("gone_since") or self.power_state(host_id, host.metadata) in ("stopped", "paused"):
                return
            for reader in readers:
                if not await reader.supports(host):
                    continue
                owner = metrics_provider_owner(reader)
                if owner is None:
                    continue
                async with semaphore:
                    try:
                        with gate.authorized_ssh(host_id, operations=frozenset({"command"}), ext_id=owner):
                            sample = await asyncio.wait_for(reader.boot_sample(host), timeout=self.sample_timeout_s)
                    except Exception as exc:  # noqa: BLE001
                        logger.info("metrics_boot_time_failed host=%s error=%s", host_id, type(exc).__name__)
                        sample = None
                # Die Knotenlaufzeit misst den Host selbst, die Gastlaufzeit ggf. nur den VM-Prozess.
                if sample is None and host.kind == "hypervisor":
                    return
                uptimes.pop(host_id, None)
                if boot_times is not None:
                    boot_times.pop(host_id, None)
                if sample is not None:
                    started, uptime = sample
                    uptimes[host_id] = (int(time.time()), uptime)
                    if started is not None and boot_times is not None:
                        boot_times[host_id] = started
                    if ssh_samples is not None:
                        ssh_samples.add(host_id)
                return

        await asyncio.gather(*(read(host_id, host, provider)
                               for (host_id, host, _), provider in zip(targets, providers, strict=True)))

    async def _sample_current(
        self, provider: Any, hosts: list[Any], semaphore: asyncio.Semaphore, power_states: dict[str, tuple[str, float]],
    ) -> None:
        if (
            getattr(provider, "sample_many_with_observations", None) is not None
            or getattr(provider, "sample_many_with_timestamps", None) is not None
            or getattr(provider, "sample_many_with_power_state", None) is not None
            or getattr(provider, "sample_many", None) is not None
        ):
            await self._sample_bundled(provider, hosts, power_states)
        else:
            await asyncio.gather(*(self._sample_each(provider, host, semaphore) for host in hosts))

    async def _sample_bundled(self, provider: Any, hosts: list[Any], power_states: dict[str, tuple[str, float]]) -> None:
        timestamps: dict[str, float] = {}
        observed: dict[str, str] = {}
        try:
            sample_with_timestamps = getattr(provider, "sample_many_with_observations", None) or getattr(
                provider, "sample_many_with_timestamps", None,
            )
            sample_with_state = getattr(provider, "sample_many_with_power_state", None)
            if sample_with_timestamps is not None:
                found, observed, timestamps = await asyncio.wait_for(sample_with_timestamps(hosts), timeout=self.sample_timeout_s)
            elif sample_with_state is not None:
                found, observed = await asyncio.wait_for(sample_with_state(hosts), timeout=self.sample_timeout_s)
            else:
                found = await asyncio.wait_for(provider.sample_many(hosts), timeout=self.sample_timeout_s)
        except Exception as exc:  # noqa: BLE001 - Lücke statt Absturz
            reason = str(exc) or type(exc).__name__
            logger.info("metrics_sample_many_failed provider=%s error=%s", type(provider).__name__, reason)
            return
        now = time.time()
        for host in hosts:
            received_at = timestamps.get(host.id, now)
            if host.id in observed:
                state = observed[host.id]
                power_states[host.id] = (state, received_at)
                previous = self._power_states.get(host.id)
                if (
                    state in _GUEST_POWER_STATES and _is_measurement(received_at)
                    and (previous is None or received_at >= previous[1])
                ):
                    self._power_states[host.id] = (state, received_at)
            if host.id in found:
                self._remember(host.id, int(received_at), found[host.id])

    async def _sample_each(self, provider: Any, host: Any, semaphore: asyncio.Semaphore) -> None:
        async with semaphore:
            try:
                values = await asyncio.wait_for(provider.sample(host), timeout=self.sample_timeout_s)
            except Exception as exc:  # noqa: BLE001 - Lücke statt Absturz
                logger.info("metrics_sample_failed host=%s error=%s", host.id, str(exc) or type(exc).__name__)
                return
        self._remember(host.id, int(time.time()), values)

    def _remember(self, host_id: str, now: int, values: dict[str, float]) -> None:
        # Ein leeres Ergebnis heißt „gerade kein Wert“ (Gast gestoppt): Der alte Wert darf dann nicht stehen bleiben.
        values = {name: value for name, value in values.items() if _is_measurement(value)}
        if values:
            self._current[host_id] = (now, values)
            self._successes[host_id] = now
        else:
            self._current.pop(host_id, None)

    def power_state(self, host_id: str, metadata: dict[str, Any]) -> str | None:
        state = metadata.get("power_state")
        discovered_at = metadata.get("guest_state_observed_at")
        observed = self._power_states.get(host_id)
        if observed is None or (
            state in _GUEST_POWER_STATES and _is_measurement(discovered_at) and discovered_at > observed[1]
        ):
            return state
        return observed[0]

    def current(
        self, host_ids: Iterable[str], now: int, *, max_age_s: int, metrics: Iterable[str] = LATEST_METRICS,
    ) -> dict[str, dict[str, tuple[int, float]]]:
        """Wie `MetricsStore.latest()`, für die Hosts mit eigener Anbieter-Historie."""
        names = tuple(metrics)
        found: dict[str, dict[str, tuple[int, float]]] = {}
        for host_id in host_ids:
            entry = self._current.get(host_id)
            if entry is None or entry[0] < now - max_age_s:
                continue
            ts, values = entry
            picked = {m: (ts, float(values[m])) for m in names if isinstance(values.get(m), (int, float))}
            if picked:
                found[host_id] = picked
        return found


def metrics_provider_owner(provider: Any) -> str | None:
    from nodvard_sdk.capabilities import MetricsProvider

    from ..ext.runtime import get_extension_runtime

    owners = {
        ext_id for ext_id, impl in get_extension_runtime().capabilities.query_named(MetricsProvider)
        if impl is provider
    }
    return owners.pop() if len(owners) == 1 else None


def demo_latest_metrics(hosts: Iterable[Any], now: int) -> dict[str, dict[str, tuple[int, float]]]:
    """Liest feste Beispielwerte der Anbieter ohne Messung oder Verlauf."""
    from nodvard_sdk.capabilities import MetricsProvider

    from ..ext.runtime import get_extension_runtime

    samplers = [
        sample for provider in get_extension_runtime().capabilities.query(MetricsProvider)
        if (sample := getattr(provider, "sample_demo", None)) is not None
    ]
    found = {}
    for host in hosts:
        for sample in samplers:
            values = sample(host)
            picked = {name: (now, values[name]) for name in LATEST_METRICS if name in values}
            if picked:
                found[host.id] = picked
                break
    return found


def guest_metrics_fallback(sdk_host: Any, provider: Any) -> Any | None:
    """Der Anbieter eines Gastes kann eine zweite Messwertquelle sein."""
    from nodvard_sdk.capabilities import MetricsProvider

    from ..ext.runtime import get_extension_runtime

    if sdk_host.kind not in ("vm", "lxc") or not sdk_host.provider_ext_id:
        return None
    owner = get_extension_runtime().capabilities.provided_by(MetricsProvider, sdk_host.provider_ext_id)
    return owner if owner is not provider else None


async def resolve_metrics_provider(sdk_host: Any, provider_ext_id: str | None) -> Any | None:
    """Linux-Gäste mit Zugang bevorzugen SSH, sonst gilt der eigene Anbieter oder ein allgemeiner."""
    from nodvard_sdk.capabilities import MetricsProvider

    from ..ext.runtime import get_extension_runtime

    runtime = get_extension_runtime()
    ssh_guest = (
        sdk_host.kind in ("vm", "lxc") and sdk_host.os_family == "linux"
        and sdk_host.has_credential and sdk_host.credential_kind in ("ssh_key", "ssh_password")
    )
    if sdk_host.metadata.get("manual_entry") or ssh_guest:
        for candidate in runtime.capabilities.query(MetricsProvider):
            supports = getattr(candidate, "supports", None)
            if supports is not None and await supports(sdk_host):
                return candidate
    if provider_ext_id:
        provider = runtime.capabilities.provided_by(MetricsProvider, provider_ext_id)
        if provider is not None:
            return provider
    for candidate in runtime.capabilities.query(MetricsProvider):
        supports = getattr(candidate, "supports", None)
        if supports is not None and await supports(sdk_host):
            return candidate
    return None


_collector: MetricsCollector | None = None


def get_metrics_collector() -> MetricsCollector:
    global _collector
    if _collector is None:
        from ..config import get_settings

        settings = get_settings()
        _collector = MetricsCollector(
            MetricsStore(settings.data_dir / "metrics.db"),
            interval_s=settings.metrics_interval_s,
            raw_retention_s=settings.metrics_raw_retention_h * 3600,
            rollup_retention_s=settings.metrics_rollup_retention_d * 86400,
        )
    return _collector


def reset_metrics_collector() -> None:
    """Nur für Tests."""
    global _collector
    _collector = None
