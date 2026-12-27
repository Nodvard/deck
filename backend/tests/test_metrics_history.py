"""Metrik-Verlauf (core/metrics_history.py): eigener Speicher fuer Hosts ohne Historie
beim Anbieter, Verdichtung, Aufbewahrung, Sammler und API."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from contextlib import closing

import pytest
from nodvard_deck.core.metrics_history import (
    ROLLUP_S,
    MetricsCollector,
    MetricsStore,
    reset_metrics_collector,
)
from nodvard_deck.services.icmp import PingError

T0 = 1_760_000_000 - 1_760_000_000 % ROLLUP_S  # auf ein 5-Minuten-Fenster ausgerichtet


def test_demo_metrics_and_guest_fallback_share_the_provider_registry(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from nodvard_deck.core.metrics_history import (
        demo_latest_metrics,
        guest_metrics_fallback,
    )

    demo = SimpleNamespace(id="demo")
    real = SimpleNamespace(id="gast", kind="vm", provider_ext_id="proxmox")
    owner = SimpleNamespace(sample=Mock(side_effect=AssertionError("keine Messung")))
    provider = SimpleNamespace(sample_demo=lambda host: {"cpu_percent": 0.0} if host is demo else {})
    caps = SimpleNamespace(query=lambda _: [owner, provider], provided_by=lambda _, ext_id: owner)
    monkeypatch.setattr("nodvard_deck.ext.runtime.get_extension_runtime", lambda: SimpleNamespace(capabilities=caps))

    assert demo_latest_metrics([demo, real], T0) == {"demo": {"cpu_percent": (T0, 0.0)}}
    assert guest_metrics_fallback(real, provider) is owner
    assert guest_metrics_fallback(real, owner) is None
    assert guest_metrics_fallback(SimpleNamespace(kind="server", provider_ext_id="proxmox"), provider) is None
    owner.sample.assert_not_called()


@pytest.mark.parametrize("range_name", ["1h", "24h"])
def test_linked_history_fills_gaps_without_overwriting_manual_samples(tmp_path, range_name):
    store = MetricsStore(tmp_path / "m.db")
    store.insert("hand", T0, {"cpu_percent": 10.0})
    store.insert("source", T0, {"cpu_percent": 99.0, "root_used_bytes": 25.0})
    store.insert("source", T0 + ROLLUP_S, {"cpu_percent": 20.0})
    now = T0 + 2 * ROLLUP_S
    store.maintain(now, raw_retention_s=3600, rollup_retention_s=86400)
    result = store.query_hosts("hand", ["source"], range_name, now, interval_s=30, raw_retention_s=3600)
    assert [v for v in result["series"]["cpu_percent"] if v is not None] == [10.0, 20.0]
    assert [v for v in result["max"]["cpu_percent"] if v is not None] == [10.0, 20.0]
    assert 25.0 in result["series"]["root_used_bytes"]
    assert 99.0 in store.query("source", range_name, now, interval_s=30, raw_retention_s=3600)["series"]["cpu_percent"]
    store.close()


def test_raw_query_returns_a_shared_time_axis_with_gaps(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.insert("h1", T0 + 30, {"cpu_percent": 10.0, "mem_used_bytes": 100.0})
    store.insert("h1", T0 + 60, {"cpu_percent": 30.0})
    # T0+90 fehlt (Host war nicht erreichbar) -> Luecke, keine erfundene Null
    store.insert("h1", T0 + 120, {"cpu_percent": 50.0})
    store.insert("other", T0 + 60, {"cpu_percent": 99.0})

    data = store.query("h1", "1h", T0 + 120, interval_s=30, raw_retention_s=48 * 3600)
    assert data["step_s"] == 30
    ts = data["timestamps"]
    cpu = dict(zip(ts, data["series"]["cpu_percent"]))
    assert (cpu[T0 + 30], cpu[T0 + 60], cpu[T0 + 90], cpu[T0 + 120]) == (10.0, 30.0, None, 50.0)
    assert dict(zip(ts, data["series"]["mem_used_bytes"]))[T0 + 60] is None
    assert ts[-1] == T0 + 120 and ts[1] - ts[0] == 30


def test_long_ranges_use_the_5_minute_rollup_with_true_min_max(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    for i, value in enumerate([10.0, 90.0, 20.0]):
        store.insert("h1", T0 + i * 30, {"cpu_percent": value})
    store.maintain(T0 + ROLLUP_S + 1, raw_retention_s=48 * 3600, rollup_retention_s=35 * 86400)

    data = store.query("h1", "7d", T0 + ROLLUP_S + 1, interval_s=30, raw_retention_s=48 * 3600)
    assert data["step_s"] >= ROLLUP_S
    values = [v for v in data["series"]["cpu_percent"] if v is not None]
    peaks = [v for v in data["max"]["cpu_percent"] if v is not None]
    assert values == [40.0] and peaks == [90.0], "Mittel und Spitze bleiben beim Verdichten erhalten"


def test_retention_drops_old_raw_and_rollup_rows(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    store.insert("h1", T0, {"cpu_percent": 1.0})
    store.maintain(T0 + ROLLUP_S, raw_retention_s=3600, rollup_retention_s=86400)
    now = T0 + 2 * 86400
    store.maintain(now, raw_retention_s=3600, rollup_retention_s=86400)
    db = store._db()
    assert db.execute("SELECT COUNT(*) FROM raw").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM rollup").fetchone()[0] == 0


def test_late_ping_sample_updates_a_closed_rollup(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    try:
        options = {"raw_retention_s": 3600, "rollup_retention_s": 86400}
        store.insert("h1", T0 + 1, {"ping_loss_percent": 20.0})
        store.maintain(T0 + ROLLUP_S, **options)

        store.insert("h1", T0 + 2, {"ping_loss_percent": 100.0})
        store.insert("h1", T0 + 2, {"ping_loss_percent": 80.0})
        now = T0 + 2 * ROLLUP_S
        store.maintain(now, **options)
        data = store.query("h1", "24h", now, interval_s=30, raw_retention_s=3600)
        index = data["timestamps"].index(T0)
        assert data["series"]["ping_loss_percent"][index] == 50.0
        assert data["max"]["ping_loss_percent"][index] == 80.0
    finally:
        store.close()


def _maintain_previous_version(path, now, *, raw_retention_s, rollup_retention_s):
    with closing(sqlite3.connect(path)) as db, db:
        done = db.execute("SELECT value FROM state WHERE key = 'rolled_until'").fetchone()
        start = done[0] if done else 0
        until = now - now % ROLLUP_S
        if until > start:
            db.execute(
                """INSERT OR REPLACE INTO rollup
                   SELECT host_id, metric, ts - ts % :step, AVG(value), MIN(value), MAX(value), COUNT(*)
                   FROM raw WHERE ts >= :start AND ts < :until
                   GROUP BY host_id, metric, ts - ts % :step""",
                {"step": ROLLUP_S, "start": start - start % ROLLUP_S, "until": until},
            )
            db.execute("INSERT OR REPLACE INTO state VALUES ('rolled_until', ?)", (until,))
        db.execute("DELETE FROM raw WHERE ts < ?", (now - raw_retention_s,))
        db.execute("DELETE FROM rollup WHERE ts < ?", (now - rollup_retention_s,))


def test_rollup_remains_writable_by_the_previous_version(tmp_path):
    path = tmp_path / "metrics.db"
    store = MetricsStore(path)
    options = {"raw_retention_s": 0, "rollup_retention_s": 86400}
    store.insert("h1", T0 + 1, {"ping_available": 1.0, "ping_error": 0.0})
    store.insert("h1", T0 + 2, {"ping_available": 0.0, "ping_error": PingError.UNRESOLVED.value})
    store.maintain(T0 + ROLLUP_S, **options)
    store.insert("h2", T0 + ROLLUP_S + 1, {"ping_available": 1.0, "ping_error": 0.0})
    store.insert("h2", T0 + ROLLUP_S + 2, {"ping_available": 0.0, "ping_error": PingError.TIMEOUT.value})
    store.close()

    with closing(sqlite3.connect(path)) as old, old:
        old.execute("INSERT INTO raw VALUES ('h1', 'cpu_percent', ?, 42)", (T0 + ROLLUP_S,))
    now = T0 + 2 * ROLLUP_S
    _maintain_previous_version(path, now, raw_retention_s=ROLLUP_S, rollup_retention_s=86400)
    try:
        store.maintain(now, **options)
        data = store.query_hosts("h1", [], "24h", now, interval_s=30, raw_retention_s=0)
        assert 42.0 in data["series"]["cpu_percent"]
        assert data["ping_available_latest"] == 0.0
        assert data["ping_error_latest"] == "unresolved"
        data = store.query_hosts("h2", [], "24h", now, interval_s=30, raw_retention_s=0)
        assert data["ping_available_latest"] == 0.0
        assert data["ping_error_latest"] == "timeout"
    finally:
        store.close()


def test_previous_version_prunes_expired_ping_rollups(tmp_path):
    path = tmp_path / "metrics.db"
    store = MetricsStore(path)
    options = {"raw_retention_s": 0, "rollup_retention_s": 86400}
    store.insert("h1", T0, {"ping_available": 0.0, "ping_error": PingError.TIMEOUT.value})
    store.maintain(T0 + ROLLUP_S, **options)
    assert store._db().execute("SELECT COUNT(*) FROM ping_rollup_last").fetchone()[0] == 2
    store.close()

    _maintain_previous_version(path, T0 + 2 * 86400, **options)
    with closing(sqlite3.connect(path)) as old:
        assert old.execute("SELECT COUNT(*) FROM rollup").fetchone()[0] == 0
        assert old.execute("SELECT COUNT(*) FROM ping_rollup_last").fetchone()[0] == 0


@pytest.mark.parametrize(
    "old_raw_retention_s", [3600, ROLLUP_S - 2, 0],
    ids=["all-raw", "latest-raw-only", "no-raw"],
)
@pytest.mark.parametrize("latest, error, reason", [
    (0.0, PingError.TIMEOUT.value, "timeout"),
    (1.0, 0.0, None),
    (-1.0, 0.0, None),
])
def test_ping_rollup_recovers_after_return_from_previous_version(tmp_path, old_raw_retention_s, latest, error, reason):
    path = tmp_path / "metrics.db"
    store = MetricsStore(path)
    store.insert("h1", T0 + 1, {"ping_available": -1.0, "ping_error": 0.0})
    store.insert("h1", T0 + 2, {"ping_available": 0.0, "ping_error": PingError.UNRESOLVED.value})
    store.close()

    with closing(sqlite3.connect(path)) as old, old:
        old.executemany("INSERT INTO raw VALUES ('h1', ?, ?, ?)", [
            ("ping_available", T0 + 3, latest), ("ping_error", T0 + 3, error),
        ])
    now = T0 + ROLLUP_S
    _maintain_previous_version(path, now, raw_retention_s=old_raw_retention_s, rollup_retention_s=86400)

    store = MetricsStore(path)
    try:
        store.maintain(now, raw_retention_s=0, rollup_retention_s=86400)
        data = store.query_hosts("h1", [], "24h", now, interval_s=30, raw_retention_s=0)
        assert [value for value in data["series"]["ping_available"] if value is not None] == [(latest - 1) / 3]
        assert store.latest(["h1"], now, max_age_s=ROLLUP_S, metrics=("ping_available", "ping_error")) == {}
        assert (data["ping_available_latest"], data["ping_error_latest"]) == (latest, reason)
    finally:
        store.close()


def test_existing_rollups_keep_the_last_ping_samples_during_conversion(tmp_path):
    path = tmp_path / "metrics.db"
    with sqlite3.connect(path) as db:
        db.execute(
            """CREATE TABLE rollup (
                host_id TEXT, metric TEXT, ts INTEGER, avg REAL, min REAL, max REAL, n INTEGER,
                last_ts INTEGER, last_value REAL, PRIMARY KEY (host_id, metric, ts)
            ) WITHOUT ROWID"""
        )
        db.executemany("INSERT INTO rollup VALUES ('h1', ?, ?, ?, ?, ?, 2, ?, ?)", [
            ("ping_available", T0, 0.5, 0.0, 1.0, T0 + 2, 0.0),
            ("ping_error", T0, 1.0, 0.0, 2.0, T0 + 2, PingError.TIMEOUT.value),
        ])
    db.close()
    store = MetricsStore(path)
    try:
        data = store.query_hosts("h1", [], "24h", T0 + ROLLUP_S, interval_s=30, raw_retention_s=0)
        assert data["ping_available_latest"] == 0.0
        assert data["ping_error_latest"] == "timeout"
        assert len(list(store._db().execute("PRAGMA table_info(rollup)"))) == 7
    finally:
        store.close()


def test_ping_history_reads_state_and_reason_from_one_measurement(tmp_path, monkeypatch):
    store = MetricsStore(tmp_path / "metrics.db")
    store.insert("h1", T0 + 1, {"ping_available": 0.0, "ping_error": PingError.UNRESOLVED.value})
    written = threading.Event()
    lookup = store._latest_ping_metric

    def write():
        store.insert("h1", T0 + 2, {"ping_available": 1.0, "ping_error": 0.0})
        written.set()

    writer = threading.Thread(target=write)

    def read(host_ids, metric, *args, **kwargs):
        result = lookup(host_ids, metric, *args, **kwargs)
        if metric == "ping_available":
            writer.start()
            written.wait(timeout=0.25)
        return result

    monkeypatch.setattr(store, "_latest_ping_metric", read)
    try:
        data = store.query_hosts("h1", [], "1h", T0 + 30, interval_s=30, raw_retention_s=3600)
        assert (data["ping_available_latest"], data["ping_error_latest"]) == (0.0, "unresolved")
    finally:
        writer.join(timeout=3)
        store.close()
    assert written.is_set()


@pytest.mark.parametrize("range_name", ["1h", "24h"])
def test_history_reports_the_last_ping_state_in_a_mixed_bucket(tmp_path, range_name):
    store = MetricsStore(tmp_path / "m.db")
    try:
        store.insert("h1", T0 + 2, {"ping_available": -1.0})
        store.insert("h1", T0 + 1, {"ping_available": 1.0})
        store.maintain(T0 + ROLLUP_S, raw_retention_s=3600, rollup_retention_s=86400)
        now = T0 + (ROLLUP_S if range_name == "1h" else 7200)
        store.maintain(now, raw_retention_s=3600, rollup_retention_s=86400)
        data = store.query_hosts("h1", [], range_name, now, interval_s=30, raw_retention_s=3600)
        assert [x for x in data["series"]["ping_available"] if x is not None] == [0.0]
        assert data["ping_available_latest"] == -1.0
    finally:
        store.close()


@pytest.mark.parametrize("range_name", ["1h", "24h"])
@pytest.mark.parametrize("latest_code,reason", [(0.0, None), (PingError.TIMEOUT.value, "timeout")])
def test_history_uses_the_latest_ping_error_without_averaging_codes(tmp_path, range_name, latest_code, reason):
    store = MetricsStore(tmp_path / "m.db")
    try:
        store.insert("h1", T0 + 30, {"ping_available": 0.0, "ping_error": PingError.UNRESOLVED.value})
        store.maintain(T0 + ROLLUP_S, raw_retention_s=3600, rollup_retention_s=86400)
        store.insert("h1", T0 + 60, {"ping_available": 0.0, "ping_error": latest_code})
        now = T0 + (ROLLUP_S if range_name == "1h" else 7200)
        store.maintain(now, raw_retention_s=3600, rollup_retention_s=86400)
        data = store.query_hosts("h1", [], range_name, now, interval_s=30, raw_retention_s=3600)
        assert data["ping_error_latest"] == reason
        assert "ping_error" not in data["series"]
    finally:
        store.close()


def test_many_points_are_downsampled_to_a_readable_count(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    now = T0 + 86400
    for i in range(0, 86400, 30):
        store.insert("h1", T0 + i, {"cpu_percent": float(i % 100)})
    data = store.query("h1", "24h", now, interval_s=30, raw_retention_s=48 * 3600)
    assert len(data["timestamps"]) <= 720
    assert data["step_s"] == 120


def test_filesystem_series_limit_survives_rollup_and_restart(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    mount = "fs_used_percent:/srv/"
    first = {f"{mount}{i:02d}": 42.0 for i in range(31)}
    store.insert("h1", T0, first)
    store.maintain(T0 + ROLLUP_S, raw_retention_s=0, rollup_retention_s=86400)
    store.close()

    store.insert("h1", T0 + ROLLUP_S, {
        **dict.fromkeys(first, 43.0),
        **{f"{mount}neu-{i}": 99.0 for i in range(40)}, f"{mount}{'x' * 4096}": 99.0,
        "fs_used_percent:/": 20.0, "cpu_percent": 2.0,
    })
    data = store.query("h1", "1h", T0 + 2 * ROLLUP_S, interval_s=30, raw_retention_s=3600)
    assert set(data["series"]) == {*first, "fs_used_percent:/", "cpu_percent"}
    store.maintain(T0 + 86400 + ROLLUP_S, raw_retention_s=0, rollup_retention_s=86400)
    store.insert("h1", T0 + 86400 + ROLLUP_S, {f"{mount}neu": 60.0, f"{mount}{'x' * 4096}": 99.0})
    data = store.query("h1", "1h", T0 + 86400 + 2 * ROLLUP_S, interval_s=30, raw_retention_s=3600)
    assert set(data["series"]) == {f"{mount}neu"}
    assert store._db().execute("SELECT DISTINCT metric FROM raw WHERE host_id = 'h1'").fetchall() == [(f"{mount}neu",)]
    store.close()


@pytest.mark.parametrize("range_name", ["1h", "24h"])
def test_sql_in_host_and_filesystem_names_stays_plain_data(tmp_path, range_name):
    hostile_host = "x' OR '1'='1"
    hostile_fs = "fs_used_percent:/a') OR 1=1; DROP TABLE raw; --"
    store = MetricsStore(tmp_path / "m.db")
    store.insert("other", T0, {"cpu_percent": 99.0, "fs_used_percent:/other": 98.0})
    store.insert(hostile_host, T0, {"cpu_percent": 10.0, hostile_fs: 20.0})
    # Voll belegt: Die nächste Einhängung verdrängt eine alte und läuft damit durch das Löschen.
    store.insert(hostile_host, T0 + 30, {f"fs_used_percent:/b{n:02}": 30.0 for n in range(30)})
    store.insert(hostile_host, T0 + 60, {"fs_used_percent:/neu": 40.0})
    now = T0 + 2 * ROLLUP_S
    store.maintain(now, raw_retention_s=3600, rollup_retention_s=86400)

    own = store.query(hostile_host, range_name, now, interval_s=30, raw_retention_s=3600)["series"]
    assert [v for v in own["cpu_percent"] if v is not None] == [10.0]
    assert hostile_fs not in own and "fs_used_percent:/other" not in own
    assert "fs_used_percent:/neu" in own
    other = store.query("other", range_name, now, interval_s=30, raw_retention_s=3600)["series"]
    assert set(other) == {"cpu_percent", "fs_used_percent:/other"}
    store.close()


def test_new_filesystem_replaces_the_least_recent_unmounted_one(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    mount = "fs_used_percent:/srv/"
    oldest = f"{mount}oldest"
    active = f"{mount}active"
    newer = {f"{mount}{i:02d}": 42.0 for i in range(29)}
    store.insert("h1", T0, {oldest: 10.0, active: 20.0})
    store.maintain(T0 + ROLLUP_S, raw_retention_s=0, rollup_retention_s=86400)
    store.insert("h1", T0 + ROLLUP_S, {oldest: 15.0})
    store.insert("h1", T0 + 2 * ROLLUP_S, newer)
    store.insert("other", T0, {oldest: 90.0})
    store.close()

    added = f"{mount}new"
    now = T0 + 2 * ROLLUP_S + 30
    store.insert("h1", T0 - 30, {f"{mount}late": 50.0})
    store.insert("h1", now, {active: 21.0, added: 60.0, "fs_used_percent:/": 80.0})
    data = store.query("h1", "1h", now, interval_s=30, raw_retention_s=3600)
    assert data["series"][added][-1] == 60.0
    assert data["series"][active][-1] == 21.0
    db = store._db()
    names = {name for (name,) in db.execute(
        "SELECT metric FROM raw WHERE host_id = 'h1' UNION SELECT metric FROM rollup WHERE host_id = 'h1'",
    )}
    assert names == {*newer, active, added, "fs_used_percent:/"}
    assert db.execute("SELECT metric FROM raw WHERE host_id = 'other'").fetchall() == [(oldest,)]
    store.close()


def test_legacy_filesystems_in_both_tables_do_not_raise_the_write_limit(tmp_path):
    store = MetricsStore(tmp_path / "m.db")
    mount = "fs_used_percent:/srv/"
    rolled = {f"{mount}a{i:02d}": 42.0 for i in range(31)}
    raw = {f"{mount}b{i:02d}": 42.0 for i in range(31)}
    store.insert("h1", T0, rolled)
    store.maintain(T0 + ROLLUP_S, raw_retention_s=0, rollup_retention_s=86400)
    db = store._db()
    with db:
        db.executemany("INSERT INTO raw VALUES (?, ?, ?, ?)", [
            ("h1", name, T0 + ROLLUP_S, value) for name, value in raw.items()
        ])

    now = T0 + ROLLUP_S + 30
    store.insert("h1", now, {**rolled, **raw})
    assert db.execute("SELECT COUNT(*) FROM raw WHERE host_id = 'h1' AND ts = ?", (now,)).fetchone() == (31,)
    store.close()


@pytest.mark.parametrize("range_name", ["1h", "7d"])
def test_legacy_and_linked_filesystem_series_are_bounded(tmp_path, range_name):
    store = MetricsStore(tmp_path / "m.db")
    rows = [("h1", f"fs_used_percent:/srv/{i:02d}", T0, 42.0) for i in range(50)]
    rows += [("h1", "fs_used_percent:/" + "x" * 4096, T0, 42.0), ("h1", "cpu_percent", T0, 30.0)]
    rows += [("alias", "fs_used_percent:/", T0, 12.0), ("alias", "fs_used_percent:/alias", T0, 10.0)]
    db = store._db()
    with db:
        db.executemany("INSERT INTO raw VALUES (?, ?, ?, ?)", rows)
    store.maintain(T0 + ROLLUP_S, raw_retention_s=3600, rollup_retention_s=86400)
    kwargs = {"interval_s": 30, "raw_retention_s": 3600}
    data = store.query_hosts("h1", ["alias"], range_name, T0 + ROLLUP_S, **kwargs)
    assert set(data["series"]) == {"cpu_percent", "fs_used_percent:/", *(f"fs_used_percent:/srv/{i:02d}" for i in range(31))}
    assert set(data["max"]) == set(data["series"])
    store.close()


def test_combined_history_keeps_older_provider_data_and_local_gaps():
    from nodvard_deck.core.metrics_history import combine_history

    now = T0 + 300
    local = {
        "step_s": 30, "timestamps": [now - 180, now - 150, now - 120, now - 90, now - 60, now - 30, now],
        "series": {"cpu_percent": [None, None, 30.0, 50.0, None, None, 70.0]},
        "max": {"cpu_percent": [None, None, 36.0, 55.0, None, None, 75.0]},
    }
    provider = {
        "step_s": 60, "timestamps": [now - 180, now - 120, now - 60, now],
        "series": {"cpu_percent": [5.0, 9.0, 10.0, 11.0], "disk_read_bps": [20.0] * 4},
        "max": {},
    }

    result = combine_history(local, provider, "1h", now)

    assert result["step_s"] == 30
    assert result["series"]["cpu_percent"] == [5.0, 5.0, 30.0, 50.0, None, None, 70.0]
    assert result["max"]["cpu_percent"] == [None, None, 36.0, 55.0, None, None, 75.0]
    assert result["series"]["disk_read_bps"] == [20.0] * 7
    assert combine_history(local, {**provider, "series": {"cpu_percent": [None, 9.0, 10.0, 11.0]}}, "1h", now) is None


def test_combined_history_keeps_local_filesystem_at_start_of_range(tmp_path):
    from nodvard_deck.core.metrics_history import combine_history

    now = T0 + 15
    start = now - 3600
    mount = "fs_used_percent:/srv"
    store = MetricsStore(tmp_path / "m.db")
    store.insert("h1", start + 15, {mount: 60.0})
    local = store.query("h1", "1h", now, interval_s=30, raw_retention_s=3600)
    store.close()
    provider = {
        "step_s": 60, "timestamps": [T0 - 120, T0 - 60, T0],
        "series": {"cpu_percent": [10.0, None, 20.0]}, "max": {},
    }

    result = combine_history(local, provider, "1h", now)

    assert result["series"][mount] == local["series"][mount]
    assert result["max"][mount] == local["max"][mount]
    assert result["timestamps"] == local["timestamps"]
    assert result["step_s"] == local["step_s"]
    assert result["series"]["cpu_percent"][-5:] == [10.0, 10.0, None, None, 20.0]


def test_store_takes_concurrent_calls_from_many_threads(tmp_path):
    """Sammler (ein Thread je Host), Oberfläche (liest) und Verdichtung treffen in wechselnden Threads auf dieselbe
    Datei; jeder Aufruf muss ohne sqlite-Fehler durchgehen und nichts darf verloren gehen."""
    store = MetricsStore(tmp_path / "m.db")  # bewusst noch ohne Verbindung: auch das erste Öffnen läuft nebenläufig
    n_threads, per_thread = 8, 40
    now = T0 + ROLLUP_S + 1
    start = threading.Barrier(n_threads)
    errors: list[str] = []

    def work(i: int) -> None:
        start.wait(timeout=10)
        for k in range(per_thread):
            try:
                store.insert(f"h{i}", T0 + k, {"cpu_percent": float(k), "mem_used_bytes": 2.0})
                if k % 8 == 0:
                    store.latest([f"h{i}"], now, max_age_s=3600)
                    store.query(f"h{i}", "1h", now, interval_s=30, raw_retention_s=48 * 3600)
                    store.maintain(now, raw_retention_s=48 * 3600, rollup_retention_s=35 * 86400)
            except Exception as exc:  # noqa: BLE001 - gesammelt, damit der Test alle Fehlerarten zeigt
                errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "ein Thread hängt (Sperre nie freigegeben?)"

    assert sorted(set(errors)) == []
    assert store._db().execute("SELECT COUNT(*) FROM raw").fetchone()[0] == n_threads * per_thread * 2
    assert store.latest(["h3"], now, max_age_s=3600)["h3"]["cpu_percent"] == (T0 + per_thread - 1, per_thread - 1.0)
    store.close()


class _SshLike:
    """Anbieter OHNE eigene Historie -> der Sammler legt ab."""

    def __init__(self) -> None:
        self.calls = 0

    async def supports(self, host):
        return host.os_family == "linux"

    async def sample(self, host):
        self.calls += 1
        return {"cpu_percent": 42.0, "temp_c": 51.5}

    async def metric_names(self):
        return ["cpu_percent", "temp_c"]


class _WithHistory(_SshLike):
    async def history(self, host, range_name):
        return {"step_s": 60, "timestamps": [1, 61], "series": {"cpu_percent": [5.0, 6.0]}, "max": {}}


async def _owner_token(client) -> str:
    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    return (await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})).json()["access_token"]


@pytest.mark.asyncio
async def test_collector_stores_hosts_without_provider_history_and_api_reads_them(client, db_session, test_settings, monkeypatch, tmp_path):
    from nodvard_deck import config
    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk.capabilities import MetricsProvider

    monkeypatch.setattr(config, "_settings", test_settings)
    reset_metrics_collector()
    token = await _owner_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    pi_id = (await client.post("/api/v1/hosts", json={"name": "pi-host", "address": "10.0.0.2"}, headers=headers)).json()["id"]
    await db_session.commit()

    ssh = _SshLike()
    get_extension_runtime().capabilities.provide("system", MetricsProvider, ssh)
    collector = MetricsCollector(MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=48 * 3600, rollup_retention_s=86400)
    monkeypatch.setattr(metrics_history, "_collector", collector)

    async def _same_session_scope():
        yield db_session

    from contextlib import asynccontextmanager

    monkeypatch.setattr("nodvard_deck.db.session.session_scope", asynccontextmanager(_same_session_scope))
    assert await collector.collect_once() == 1
    assert ssh.calls == 1

    r = await client.get(f"/api/v1/hosts/{pi_id}/metrics/history?range=1h", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "lattice"
    assert [v for v in body["series"]["cpu_percent"] if v is not None] == [42.0]
    assert [v for v in body["series"]["temp_c"] if v is not None] == [51.5]

    assert (await client.get(f"/api/v1/hosts/{pi_id}/metrics/history?range=2y", headers=headers)).status_code == 422
    reset_metrics_collector()


@pytest.mark.asyncio
async def test_provider_with_own_history_is_asked_directly_and_never_stored(client, db_session, monkeypatch, tmp_path):
    from contextlib import asynccontextmanager

    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk.capabilities import MetricsProvider

    token = await _owner_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    host_id = (await client.post("/api/v1/hosts", json={"name": "pve2", "address": "10.0.0.3"}, headers=headers)).json()["id"]
    await db_session.commit()
    provider = _WithHistory()
    get_extension_runtime().capabilities.provide("system", MetricsProvider, provider)

    r = await client.get(f"/api/v1/hosts/{host_id}/metrics/history?range=24h", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"range": "24h", "source": "provider", "step_s": 60, "timestamps": [1, 61],
                        "series": {"cpu_percent": [5.0, 6.0]}, "max": {}, "unavailable_sources": [],
                        "ping_available_latest": None, "ping_error_latest": None}

    async def _same_session_scope():
        yield db_session

    monkeypatch.setattr("nodvard_deck.db.session.session_scope", asynccontextmanager(_same_session_scope))
    collector = MetricsCollector(MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    assert await collector.collect_once() == 0
    now = int(time.time())
    assert collector.store.latest([host_id], now, max_age_s=600) == {}
    assert provider.calls == 1
    ts, cpu = collector.current([host_id], now, max_age_s=600)[host_id]["cpu_percent"]
    assert cpu == 42.0
    assert collector.current([host_id], ts + 601, max_age_s=600) == {}


class _Bundled(_WithHistory):
    def __init__(self) -> None:
        super().__init__()
        self.many: list[list[str]] = []
        self.fail = False
        self.hang = False
        self.stopped: set[str] = set()
        self.uptime_s = 600.0

    async def sample_many(self, hosts):
        self.many.append(sorted(h.id for h in hosts))
        if self.fail:
            raise RuntimeError("Proxmox antwortet nicht")
        if self.hang:
            await asyncio.sleep(5)
        values = {"cpu_percent": 7.0, "mem_used_bytes": 1024.0, "mem_total_bytes": 4096.0, "uptime_s": self.uptime_s}
        return {h.id: {} if h.id in self.stopped else values for h in hosts}


class _Failing(_WithHistory):
    async def sample(self, host):
        raise RuntimeError("keine Antwort")


@pytest.mark.parametrize("failed_source", [None, "provider", "lattice"])
async def test_ping_history_keeps_filesystem_permissions_on_partial_responses(history_env, db_session, monkeypatch, failed_source):
    import sqlite3

    from nodvard_deck.api.v1.hosts import get_host_metrics_history
    from nodvard_deck.models import User

    class Provider(_WithHistory):
        async def history(self, host, range_name):
            if failed_source == "provider":
                raise OSError("Anbieter antwortet nicht")
            return {
                "step_s": 60, "timestamps": [T0],
                "series": {"cpu_percent": [12.0], "fs_used_percent:/srv": [80.0]},
                "max": {"cpu_percent": [12.0], "fs_used_percent:/srv": [80.0]},
            }

    collector, _, ids = await history_env(Provider(), ["server"])
    collector.store.insert(ids[0], int(time.time()), {
        "ping_available": 0.0, "ping_error": PingError.TIMEOUT.value, "port_down_percent": 0.0,
        "fs_used_percent:/srv": 70.0,
    })
    if failed_source == "lattice":
        def unreadable(*args, **kwargs):
            raise sqlite3.DatabaseError("Ungültige Metrik-Datenbank")

        monkeypatch.setattr(collector.store, "query_hosts", unreadable)
    try:
        result = await get_host_metrics_history(ids[0], db_session, User(is_owner=False), include_partial=True)
        assert result.unavailable_sources == ([] if failed_source is None else [failed_source])
        assert result.source == ("lattice" if failed_source == "provider" else "provider")
        assert "fs_used_percent:/srv" not in result.series
        assert "fs_used_percent:/srv" not in result.max
        if failed_source != "lattice":
            assert result.ping_available_latest == 0.0
            assert result.ping_error_latest == "timeout"
            assert 0.0 in result.series["port_down_percent"]
            assert "ping_error" not in result.series
        else:
            assert result.series["cpu_percent"] == [12.0]
    finally:
        reset_metrics_collector()


@pytest.fixture
def history_env(client, db_session, monkeypatch, tmp_path):
    """Baut Hosts, einen Anbieter mit eigener Historie und einen Sammler; liefert (Sammler, Header, Host-IDs)."""
    return lambda provider, names: _collector_with_hosts(client, db_session, monkeypatch, tmp_path, provider, names)


async def _collector_with_hosts(client, db_session, monkeypatch, tmp_path, provider, names):
    from contextlib import asynccontextmanager

    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk.capabilities import MetricsProvider

    token = await _owner_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    ids = []
    for i, name in enumerate(names):
        r = await client.post("/api/v1/hosts", json={"name": name, "address": f"10.0.1.{i + 1}"}, headers=headers)
        ids.append(r.json()["id"])
    await db_session.commit()
    get_extension_runtime().capabilities.provide("system", MetricsProvider, provider)

    async def _same_session_scope():
        yield db_session

    monkeypatch.setattr("nodvard_deck.db.session.session_scope", asynccontextmanager(_same_session_scope))
    collector = MetricsCollector(
        MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)
    return collector, headers, ids


@pytest.mark.asyncio
async def test_guests_come_in_one_call_and_show_up_in_latest(history_env, client):
    provider = _Bundled()
    collector, headers, ids = await history_env(provider, ["vm-a", "vm-b"])

    assert await collector.collect_once() == 0
    assert provider.many == [sorted(ids)]
    assert provider.calls == 0

    r = await client.get("/api/v1/hosts/metrics/latest", headers=headers)
    assert r.status_code == 200, r.text
    hosts = r.json()["hosts"]
    assert set(hosts) == set(ids)
    for host_id in ids:
        assert hosts[host_id]["cpu"] == 7.0
        assert hosts[host_id]["mem"] == 25.0
        assert hosts[host_id]["uptime_s"] == 600.0
        assert hosts[host_id]["disk"] is None
        assert hosts[host_id]["stale"] is False
    assert provider.many == [sorted(ids)], "die Übersicht selbst fragt den Anbieter nicht"
    reset_metrics_collector()


@pytest.mark.asyncio
async def test_latest_combines_a_normal_server_with_200_guests(client, db_session, monkeypatch, tmp_path):
    from contextlib import asynccontextmanager

    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk.capabilities import MetricsProvider

    token = await _owner_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    names = ["server-a", *(f"vm-{i}" for i in range(200))]
    ids = []
    for i, name in enumerate(names):
        response = await client.post(
            "/api/v1/hosts",
            json={"name": name, "address": f"10.2.{i // 250}.{i % 250 + 1}"},
            headers=headers,
        )
        ids.append(response.json()["id"])
    await db_session.commit()

    normal = _SshLike()
    guests = _Bundled()
    runtime = get_extension_runtime()
    runtime.capabilities.provide("system", MetricsProvider, normal)
    runtime.capabilities.provide("virtualization", MetricsProvider, guests)

    async def resolve(host, provider_ext_id):
        return guests if host.name.startswith("vm-") else normal

    async def same_session_scope():
        yield db_session

    monkeypatch.setattr(metrics_history, "resolve_metrics_provider", resolve)
    monkeypatch.setattr("nodvard_deck.db.session.session_scope", asynccontextmanager(same_session_scope))
    collector = MetricsCollector(
        MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
    )
    monkeypatch.setattr(metrics_history, "_collector", collector)

    assert await collector.collect_once() == 1
    response = await client.get("/api/v1/hosts/metrics/latest", headers=headers)
    assert response.status_code == 200, response.text
    found = response.json()["hosts"]
    assert set(found) == set(ids)
    assert found[ids[0]]["cpu"] == 42.0
    assert all(found[host_id]["cpu"] == 7.0 for host_id in ids[1:])
    assert guests.many == [sorted(ids[1:])]
    reset_metrics_collector()


@pytest.mark.asyncio
async def test_failed_or_hanging_round_keeps_the_value_and_removed_hosts_drop_out(history_env, client, db_session):
    provider = _Bundled()
    collector, headers, ids = await history_env(provider, ["vm-a", "vm-b"])
    await collector.collect_once()
    first = collector.current(ids, int(time.time()), max_age_s=600)
    collector._power_states = dict.fromkeys(ids, ("running", time.time()))

    provider.fail = True
    await collector.collect_once()
    assert collector.current(ids, int(time.time()), max_age_s=600) == first

    provider.fail, provider.hang = False, True
    collector.sample_timeout_s = 0.05
    await collector.collect_once()
    assert collector.current(ids, int(time.time()), max_age_s=600) == first

    r = await client.delete(f"/api/v1/hosts/{ids[0]}", headers=headers)
    assert r.status_code in (200, 204), r.text
    await db_session.commit()
    await collector.collect_once()
    assert set(collector.current(ids, int(time.time()), max_age_s=600)) == {ids[1]}
    assert set(collector._power_states) == {ids[1]}
    reset_metrics_collector()


@pytest.mark.asyncio
async def test_a_stopped_guest_loses_its_value_at_once(history_env):
    provider = _Bundled()
    collector, _, ids = await history_env(provider, ["vm-a", "vm-b"])
    await collector.collect_once()
    provider.stopped = {ids[0]}
    await collector.collect_once()
    assert set(collector.current(ids, int(time.time()), max_age_s=600)) == {ids[1]}
    reset_metrics_collector()


@pytest.mark.asyncio
async def test_without_sample_many_each_host_is_asked_and_a_failure_is_a_gap(history_env):
    collector, _, ids = await history_env(_Failing(), ["vm-a"])
    assert await collector.collect_once() == 0
    assert collector.current(ids, int(time.time()), max_age_s=600) == {}
    reset_metrics_collector()


@pytest.mark.asyncio
async def test_stored_sample_authorizes_only_its_host_provider_and_commands(history_env, monkeypatch):
    from unittest.mock import AsyncMock

    from nodvard_deck.core import gate, metrics_history
    from nodvard_sdk.errors import ActionBlocked

    class Provider(_SshLike):
        async def sample(self, host):
            gate.require_execution(host.id, ext_id="system")
            for host_id, ext_id, operation in (
                ("other-host", "system", "command"),
                (host.id, "other-provider", "command"),
                (host.id, "system", "shell"),
                (host.id, "system", "sftp"),
            ):
                with pytest.raises(ActionBlocked):
                    gate.require_execution(host_id, ext_id=ext_id, operation=operation)
            return await super().sample(host)

    provider = Provider()
    collector, _, ids = await history_env(provider, ["server-a", "server-b"])
    resolve = AsyncMock(wraps=metrics_history.resolve_metrics_provider)
    monkeypatch.setattr(metrics_history, "resolve_metrics_provider", resolve)

    assert await collector.collect_once() == 2
    assert provider.calls == 2
    assert resolve.await_count == 2
    assert set(collector.store.latest(ids, int(time.time()), max_age_s=600)) == set(ids)
    for host_id in ids:
        with pytest.raises(ActionBlocked):
            gate.require_execution(host_id, ext_id="system")


@pytest.mark.asyncio
async def test_stored_sample_respects_configured_timeout(history_env):
    cancelled = asyncio.Event()

    class Provider(_SshLike):
        async def sample(self, host):
            try:
                await asyncio.sleep(5)
                return await super().sample(host)
            finally:
                cancelled.set()

    collector, _, ids = await history_env(Provider(), ["server-a"])
    collector.sample_timeout_s = 0.05

    assert await collector.collect_once() == 0
    assert cancelled.is_set()
    assert collector.store.latest(ids, int(time.time()), max_age_s=600) == {}


@pytest.mark.asyncio
async def test_stop_waits_for_delivery_cleanup_before_closing_the_store(file_db, monkeypatch, tmp_path, caplog):
    from nodvard_deck.services import metrics_alerts
    from sqlalchemy import select

    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finished = asyncio.Event()
    closed = []
    collector = MetricsCollector(
        MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
    )

    async def deliver_next(session, lock):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
            await release.wait()
            await session.execute(select(1))
            finished.set()

    close = collector.store.close

    def close_store():
        closed.append(finished.is_set())
        close()

    monkeypatch.setattr(metrics_alerts, "deliver_next", deliver_next)
    monkeypatch.setattr(collector.store, "close", close_store)
    collector._start_delivery()
    delivery = collector._delivery_task
    stopping = None
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        stopping = asyncio.create_task(collector.stop())
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        assert not stopping.done()
        assert closed == []
        release.set()
        await asyncio.wait_for(stopping, timeout=2)
        assert delivery.cancelled()
        assert collector._delivery_task is None
        assert closed == [True]
        assert "metrics_notification_delivery_failed" not in caplog.text
    finally:
        release.set()
        if stopping is not None:
            await stopping
        await collector.stop()


@pytest.fixture
def collector_env(db_session, monkeypatch, tmp_path):
    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime, reset_extension_runtime
    from nodvard_deck.models import Host
    from nodvard_sdk.capabilities import MetricsProvider

    reset_extension_runtime()

    async def setup(provider):
        rows = [Host(name=f"server-{suffix}", address=f"192.0.2.{i}") for i, suffix in enumerate(("a", "b"), 1)]
        db_session.add_all(rows)
        await db_session.commit()
        runtime = get_extension_runtime()
        runtime.capabilities.provide("system", MetricsProvider, provider)

        async def resolve(host, ext_id):
            return provider

        monkeypatch.setattr(metrics_history, "resolve_metrics_provider", resolve)
        collector = MetricsCollector(
            MetricsStore(tmp_path / "metrics.db"), interval_s=30, raw_retention_s=3600, rollup_retention_s=86400,
        )
        return collector, [row.id for row in rows]

    yield setup
    reset_extension_runtime()


@pytest.mark.asyncio
@pytest.mark.parametrize("storage_fails", [False, True])
async def test_bad_measurement_or_storage_failure_keeps_other_hosts_monitored(
    collector_env, db_session, monkeypatch, storage_fails,
):
    import sqlite3
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.models import Notification
    from sqlalchemy import select

    class Provider(_SshLike):
        async def sample(self, host):
            if host.name == "server-a":
                return {"cpu_percent": 42.0, "load_1": float("nan"), "load_5": float("inf")}
            return {}

    collector, ids = await collector_env(Provider())
    clock = [T0]
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    if storage_fails:
        insert = collector.store.insert

        def insert_with_failure(host_id, ts, values):
            if host_id == ids[0]:
                raise sqlite3.OperationalError("Speicherfehler")
            insert(host_id, ts, values)

        monkeypatch.setattr(collector.store, "insert", insert_with_failure)
    try:
        await collector.collect_once()
        clock[0] += 301
        await collector.collect_once()
        await collector._delivery_task
        alarm, = (await db_session.execute(select(Notification))).scalars()
        assert alarm.payload["host_id"] == ids[1]
        saved = collector.store.latest(ids, clock[0], max_age_s=600, metrics=("cpu_percent", "load_1", "load_5"))
        assert saved == ({} if storage_fails else {ids[0]: {"cpu_percent": (clock[0], 42.0)}})
    finally:
        await collector.stop()


@pytest.mark.asyncio
async def test_slow_push_does_not_hold_up_measurement_rounds(collector_env, db_session, monkeypatch):
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from nodvard_deck.services import metrics_alerts, settings
    from nodvard_sdk.capabilities import NotificationChannel
    from sqlalchemy import select

    started, release = asyncio.Event(), asyncio.Event()
    sent = []

    class Channel:
        channel_id = "test-push"

        async def send(self, message):
            started.set()
            await release.wait()
            sent.append(message.payload["host_id"])

    collector, ids = await collector_env(_Failing())
    get_extension_runtime().capabilities.provide("system", NotificationChannel, Channel())
    clock = [T0]
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    try:
        await collector.collect_once()
        clock[0] += 301
        await asyncio.wait_for(collector.collect_once(), timeout=2)
        await asyncio.wait_for(started.wait(), timeout=2)
        clock[0] += 30
        await asyncio.wait_for(collector.collect_once(), timeout=2)
        notices = (await db_session.execute(select(Notification).order_by(Notification.ts))).scalars().all()
        assert {note.payload["host_id"] for note in notices} == set(ids)
        state = await settings.get_global(db_session, metrics_alerts.KEY_STATE)
        assert all(state[host_id]["alerting"] for host_id in ids)
        assert sent == []
        await db_session.commit()
        release.set()
        assert collector._delivery_task is not None
        await asyncio.wait_for(asyncio.shield(collector._delivery_task), timeout=2)
        assert sent == [note.payload["host_id"] for note in notices]
        deliveries = (await db_session.execute(select(NotificationDelivery))).scalars().all()
        assert {delivery.notification_id for delivery in deliveries if delivery.status == "sent"} == {
            note.id for note in notices
        }
    finally:
        release.set()
        await collector.stop()


@pytest.mark.asyncio
async def test_slow_reboot_push_does_not_delay_another_hosts_missing_metrics(collector_env, db_session, monkeypatch):
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification
    from nodvard_sdk.capabilities import NotificationChannel
    from sqlalchemy import select

    started, release = asyncio.Event(), asyncio.Event()
    clock = [T0]
    sent = []

    class Provider(_SshLike):
        async def sample(self, host):
            if host.name == "server-a":
                return {"uptime_s": 10000 if clock[0] == T0 else 10}
            return {}

    class Channel:
        channel_id = "test-push"

        async def send(self, message):
            kind = message.payload["notification_type"]
            if kind == "host.reboot":
                started.set()
                await release.wait()
            sent.append(kind)

    collector, ids = await collector_env(Provider())
    get_extension_runtime().capabilities.provide("system", NotificationChannel, Channel())
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    round_task = None
    try:
        await collector.collect_once()
        clock[0] += 301
        round_task = asyncio.create_task(collector.collect_once())
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(asyncio.shield(round_task), timeout=2)
        notices = (await db_session.execute(select(Notification))).scalars().all()
        assert {(note.payload["host_id"], note.payload["notification_type"]) for note in notices} == {
            (ids[0], "host.reboot"), (ids[1], "host.metrics_missing"),
        }
        assert sent == []
        await db_session.commit()
        release.set()
        await asyncio.wait_for(asyncio.shield(collector._delivery_task), timeout=2)
        assert sent == ["host.reboot", "host.metrics_missing"]
    finally:
        release.set()
        if round_task is not None:
            await round_task
        await collector.stop()


@pytest.mark.asyncio
async def test_deleting_a_waiting_warning_does_not_cancel_its_push(collector_env, client, db_session, monkeypatch):
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from nodvard_sdk.capabilities import NotificationChannel
    from sqlalchemy import select

    token = await _owner_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    started, release = asyncio.Event(), asyncio.Event()
    sent = []

    class Channel:
        channel_id = "test-push"

        async def send(self, message):
            sent.append(message.payload["host_id"])
            started.set()
            await release.wait()

    collector, ids = await collector_env(_Failing())
    get_extension_runtime().capabilities.provide("system", NotificationChannel, Channel())
    clock = [T0]
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    try:
        await collector.collect_once()
        clock[0] += 301
        await collector.collect_once()
        await asyncio.wait_for(started.wait(), timeout=2)
        first, = sent
        second, = set(ids) - {first}
        notices = (await db_session.execute(select(Notification))).scalars().all()
        deleted = next(note for note in notices if note.payload["host_id"] == second)
        response = await client.delete(f"/api/v1/notifications/{deleted.id}", headers=headers)
        assert response.status_code == 204, response.text
        await db_session.commit()
        release.set()
        await asyncio.wait_for(asyncio.shield(collector._delivery_task), timeout=2)

        assert sent == [first, second]
        assert await db_session.get(Notification, deleted.id) is None
        assert deleted.id not in (await db_session.scalars(select(NotificationDelivery.notification_id))).all()
    finally:
        release.set()
        await collector.stop()


@pytest.mark.asyncio
async def test_restart_resumes_pushes_waiting_behind_a_slow_channel(collector_env, db_session, monkeypatch):
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from nodvard_sdk.capabilities import NotificationChannel
    from sqlalchemy import select

    started, resumed = asyncio.Event(), asyncio.Event()
    attempts, sent = [], []

    class Channel:
        channel_id = "test-push"

        async def send(self, message):
            host_id = message.payload["host_id"]
            attempts.append(host_id)
            if len(attempts) == 1:
                started.set()
                await asyncio.Future()
            sent.append(host_id)
            if host_id != attempts[0]:
                resumed.set()

    collector, ids = await collector_env(_Failing())
    get_extension_runtime().capabilities.provide("system", NotificationChannel, Channel())
    clock = [T0]
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    restarted = MetricsCollector(collector.store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    try:
        await collector.collect_once()
        clock[0] += 301
        await collector.collect_once()
        await asyncio.wait_for(started.wait(), timeout=2)
        assert len(attempts) == 1
        await collector.stop()

        restarted.start()
        await asyncio.wait_for(resumed.wait(), timeout=2)
        await asyncio.wait_for(asyncio.shield(restarted._delivery_task), timeout=2)
        assert set(sent) == set(ids)
        notices = (await db_session.execute(select(Notification))).scalars().all()
        assert len(notices) == 2
        deliveries = (await db_session.execute(select(NotificationDelivery))).scalars().all()
        assert len(deliveries) == 2
        assert {delivery.notification_id for delivery in deliveries if delivery.status == "sent"} == {
            note.id for note in notices
        }
    finally:
        await collector.stop()
        await restarted.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_channel_id", [False, True], ids=["distinct", "shared"])
async def test_restart_does_not_repeat_a_confirmed_push(collector_env, db_session, monkeypatch, shared_channel_id):
    from collections import Counter
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from nodvard_sdk.capabilities import NotificationChannel
    from sqlalchemy import select

    blocked = asyncio.Event()
    sent = []

    class FirstChannel:
        channel_id = "first-push"

        async def send(self, message):
            sent.append(("first", message.payload["host_id"]))

    class SecondChannel:
        channel_id = "first-push" if shared_channel_id else "second-push"

        async def send(self, message):
            if not blocked.is_set():
                blocked.set()
                await asyncio.Future()
            sent.append(("second", message.payload["host_id"]))

    collector, ids = await collector_env(_Failing())
    registry = get_extension_runtime().capabilities
    registry.provide("first", NotificationChannel, FirstChannel())
    registry.provide("first" if shared_channel_id else "second", NotificationChannel, SecondChannel())
    clock = [T0]
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    restarted = MetricsCollector(collector.store, interval_s=30, raw_retention_s=3600, rollup_retention_s=86400)
    try:
        await collector.collect_once()
        clock[0] += 301
        await collector.collect_once()
        await asyncio.wait_for(blocked.wait(), timeout=2)
        assert len(sent) == 1
        await collector.stop()

        restarted.start()
        await asyncio.wait_for(asyncio.shield(restarted._delivery_task), timeout=2)
        expected = {(channel, host_id) for channel in ("first", "second") for host_id in ids}
        assert set(sent) == expected
        assert len(sent) == len(expected)
        deliveries = (await db_session.execute(
            select(NotificationDelivery.channel_id, Notification.payload, NotificationDelivery.status)
            .join(Notification, NotificationDelivery.notification_id == Notification.id),
        )).all()
        assert len(deliveries) == len(expected)
        assert Counter((channel_id, payload["host_id"]) for channel_id, payload, status in deliveries if status == "sent") == Counter(
            (channel_id, host_id) for channel_id in (FirstChannel.channel_id, SecondChannel.channel_id) for host_id in ids
        )
    finally:
        await collector.stop()
        await restarted.stop()


@pytest.mark.asyncio
async def test_waiting_push_is_muted_when_maintenance_starts(collector_env, db_session, monkeypatch, window_clock):
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Notification, NotificationDelivery
    from nodvard_deck.services import metrics_alerts, settings
    from nodvard_sdk.capabilities import NotificationChannel
    from sqlalchemy import select
    from window_helpers import window

    started, release = asyncio.Event(), asyncio.Event()
    sent = []

    class Channel:
        channel_id = "test-push"

        async def send(self, message):
            sent.append(message.payload["host_id"])
            started.set()
            await release.wait()

    collector, ids = await collector_env(_Failing())
    get_extension_runtime().capabilities.provide("system", NotificationChannel, Channel())
    clock = [T0]
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    try:
        await collector.collect_once()
        clock[0] += 301
        await collector.collect_once()
        await asyncio.wait_for(started.wait(), timeout=2)
        first, = sent
        second, = set(ids) - {first}
        await settings.set_global(db_session, "maintenance.windows", [window(host_ids=[second])])
        await db_session.commit()
        release.set()
        await asyncio.wait_for(asyncio.shield(collector._delivery_task), timeout=2)

        assert sent == [first]
        state = await settings.get_global(db_session, metrics_alerts.KEY_STATE)
        assert state[second]["muted"] is True
        assert state[second]["heard"] is False
        notices = (await db_session.execute(select(Notification))).scalars().all()
        status_rows = await db_session.execute(select(NotificationDelivery.notification_id, NotificationDelivery.status))
        statuses = dict(status_rows.all())
        assert {note.payload["host_id"]: statuses[note.id] for note in notices} == {first: "sent", second: "suppressed"}

        await settings.set_global(db_session, "maintenance.windows", [])
        await db_session.commit()
        clock[0] += 30
        await collector.collect_once()
        await asyncio.wait_for(asyncio.shield(collector._delivery_task), timeout=2)
        assert sent == [first, second]
    finally:
        release.set()
        await collector.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("own_history", [False, True])
@pytest.mark.parametrize("failure", ["login", "hang", "empty"])
async def test_collector_monitors_successful_measurements_and_recovers(history_env, db_session, monkeypatch, own_history, failure):
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.models import Notification
    from sqlalchemy import select

    class Provider(_WithHistory if own_history else _SshLike):
        broken = False

        async def sample(self, host):
            if self.broken:
                if failure == "login":
                    raise PermissionError("Anmeldung fehlgeschlagen")
                if failure == "hang":
                    await asyncio.sleep(5)
                return {}
            return {"cpu_percent": 0.0}

    provider = Provider()
    collector, _, ids = await history_env(provider, ["server-a"])
    clock = [T0]
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    collector.sample_timeout_s = 0.01
    await collector.collect_once()
    provider.broken = True
    clock[0] += 300
    await collector.collect_once()
    assert list((await db_session.execute(select(Notification))).scalars()) == []
    clock[0] += 1
    await collector.collect_once()
    await collector._delivery_task
    alarm, = (await db_session.execute(select(Notification))).scalars()
    assert alarm.payload["host_id"] == ids[0]
    assert alarm.severity == "warning"
    provider.broken = False
    clock[0] += 1
    await collector.collect_once()
    await collector._delivery_task
    rows = (await db_session.execute(select(Notification).order_by(Notification.ts))).scalars().all()
    assert [row.severity for row in rows] == ["warning", "info"]
    await collector.stop()


@pytest.mark.asyncio
async def test_bundled_missing_host_alarms_without_refreshing_its_last_success(history_env, db_session, monkeypatch):
    from types import SimpleNamespace

    from nodvard_deck.core import metrics_history
    from nodvard_deck.models import Notification
    from sqlalchemy import select

    provider = _Bundled()
    collector, _, ids = await history_env(provider, ["vm-a", "vm-b"])
    clock = [T0]
    monkeypatch.setattr(metrics_history, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    await collector.collect_once()
    provider.stopped = {ids[0]}
    clock[0] += 301
    provider.uptime_s += 301
    await collector.collect_once()
    await collector._delivery_task
    alarm, = (await db_session.execute(select(Notification))).scalars()
    assert alarm.payload["host_id"] == ids[0]
    provider.stopped.clear()
    clock[0] += 1
    provider.uptime_s += 1
    await collector.collect_once()
    await collector._delivery_task
    assert [row.severity for row in (await db_session.execute(select(Notification).order_by(Notification.ts))).scalars()] == ["warning", "info"]
    await collector.stop()


@pytest.mark.parametrize("values, expected", [
    ({}, False), ({"cpu_percent": 0.0}, True), ({"cpu_percent": None}, False),
    ({"cpu_percent": float("nan")}, False), ({"cpu_percent": float("inf")}, False),
    ({"cpu_percent": True}, False),
])
def test_only_numeric_measurements_count_as_success(values, expected):
    from nodvard_deck.core.metrics_history import _has_values

    assert _has_values(values) is expected
