"""`UTCDateTime` rechnet Zeiten mit Zeitzone vor dem Speichern und Vergleichen in UTC um."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta, timezone

import pytest
from nodvard_deck.db.base import UTCDateTime
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, insert, select

rows = Table("rows", MetaData(), Column("id", Integer, primary_key=True), Column("at", UTCDateTime))

EAST = timezone(timedelta(hours=2))
WEST = timezone(timedelta(hours=-5))

ZONED = [
    pytest.param(datetime(2026, 7, 1, 12, 0, tzinfo=EAST), datetime(2026, 7, 1, 10, 0, tzinfo=UTC), id="ost"),
    pytest.param(datetime(2026, 7, 1, 12, 0, tzinfo=WEST), datetime(2026, 7, 1, 17, 0, tzinfo=UTC), id="west"),
    pytest.param(datetime(2026, 7, 1, 0, 30, tzinfo=EAST), datetime(2026, 6, 30, 22, 30, tzinfo=UTC), id="ost-vortag"),
    pytest.param(datetime(2026, 7, 1, 22, 0, tzinfo=WEST), datetime(2026, 7, 2, 3, 0, tzinfo=UTC), id="west-folgetag"),
]


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        rows.metadata.create_all(conn)
        yield conn
    engine.dispose()


def _stored(connection, value):
    connection.execute(insert(rows).values(id=1, at=value))
    return connection.scalar(select(rows.c.at))


@pytest.mark.parametrize(("value", "expected"), ZONED)
def test_zoned_time_is_stored_as_utc(connection, value, expected):
    stored = _stored(connection, value)
    assert stored == expected
    assert stored.utcoffset() == timedelta(0)


@pytest.mark.parametrize(("value", "expected"), ZONED)
def test_zoned_time_is_compared_as_utc(connection, value, expected):
    minute = timedelta(minutes=1)
    connection.execute(insert(rows), [
        {"id": 1, "at": expected - minute}, {"id": 2, "at": expected}, {"id": 3, "at": expected + minute},
    ])
    assert connection.scalars(select(rows.c.id).where(rows.c.at < value)).all() == [1]
    assert connection.scalars(select(rows.c.id).where(rows.c.at == value)).all() == [2]


@pytest.fixture
def local_time_is_not_utc(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("Zeitzone des Prozesses lässt sich hier nicht umstellen")
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "XXX-2")
        time.tzset()
        yield
    time.tzset()


def test_naive_time_counts_as_utc(connection, local_time_is_not_utc):
    assert _stored(connection, datetime(2026, 7, 1, 12, 0)) == datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    assert connection.scalars(select(rows.c.id).where(rows.c.at < datetime(2026, 7, 1, 12, 1))).all() == [1]
    assert connection.scalars(select(rows.c.id).where(rows.c.at < datetime(2026, 7, 1, 12, 0))).all() == []


def test_none_stays_none(connection):
    assert _stored(connection, None) is None
