"""The SQLite event store compares instants, not timestamp text [opensrm-ffpk].

Fixture provenance: the stored timestamp forms are the ones correlate's
producers write: ``Z`` from core, ``+00:00`` with microseconds from
``isoformat()`` (see test_timestamps.py), and any other offset from a
webhook caller, whose timestamp ingestion/webhook.py keeps verbatim. Each
window fixture pairs forms whose text order is the reverse of their instant
order. ``OLD_SCHEMA`` is the events table as the store created it before
this bead (store/sqlite.py at 035975d), which is what an existing database
on disk holds.
"""
from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest

from nthlayer_workers.correlate.store.sqlite import SQLiteEventStore
from nthlayer_workers.correlate.types import EventType, SitRepEvent

OLD_SCHEMA = """\
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    source TEXT NOT NULL,
    type TEXT NOT NULL,
    service TEXT NOT NULL,
    environment TEXT NOT NULL,
    severity REAL NOT NULL DEFAULT 0.5,
    payload TEXT NOT NULL,
    dependencies TEXT,
    dependents TEXT,
    ttl INTEGER NOT NULL DEFAULT 86400,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_events_timestamp
    ON events(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_events_service_time
    ON events(service, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_events_type_time
    ON events(type, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_events_changes
    ON events(type, service, timestamp DESC) WHERE type = 'change';
CREATE INDEX IF NOT EXISTS idx_events_expiry
    ON events(created_at, ttl);
"""


def _event(event_id, timestamp, *, type_=EventType.ALERT, service="svc",
           dependencies=None):
    return SitRepEvent(id=event_id, timestamp=timestamp, source="alertmanager",
                       type=type_, service=service, environment="production",
                       severity=0.5, payload={"alert_name": "HighLatency"},
                       dependencies=dependencies or [])


def _ids(events):
    return [e.id for e in events]


def test_window_holds_an_offset_timestamp_by_its_instant(sqlite_store):
    sqlite_store.insert_batch([
        _event("in", "2026-04-24T12:30:00+01:00"),   # 11:30Z: inside
        _event("out", "2026-04-24T11:50:00Z"),       # after the window
    ])
    # As text, "12:30+01:00" is after the end bound and "11:50Z" is inside.
    got = sqlite_store.get_by_time_window("2026-04-24T11:00:00Z", "2026-04-24T11:45:00Z")
    assert _ids(got) == ["in"]


def test_window_bounds_compare_microseconds_against_z(sqlite_store):
    sqlite_store.insert_batch([
        _event("core", "2026-04-24T12:00:00Z"),
        _event("iso", "2026-04-24T12:00:00.500000+00:00"),
    ])
    got = sqlite_store.get_by_time_window(
        "2026-04-24T11:59:00Z", "2026-04-24T12:00:00.250000+00:00")
    assert _ids(got) == ["core"]


def test_window_orders_latest_instant_first(sqlite_store):
    sqlite_store.insert_batch([
        _event("a", "2026-04-24T12:30:00+01:00"),    # 11:30Z
        _event("b", "2026-04-24T11:40:00Z"),
    ])
    got = sqlite_store.get_by_time_window("2026-04-24T11:00:00Z", "2026-04-24T13:00:00+01:00")
    assert _ids(got) == ["b", "a"]


def test_an_unparseable_timestamp_is_in_no_window(sqlite_store):
    sqlite_store.insert_batch([
        _event("bad", "not a time"),
        _event("ok", "2026-04-24T12:00:00Z"),
    ])
    got = sqlite_store.get_by_time_window("0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z")
    assert _ids(got) == ["ok"]


@pytest.mark.parametrize("bound", ["", "not a time"])
def test_a_bound_that_does_not_parse_is_refused(sqlite_store, bound):
    with pytest.raises(ValueError, match="time bound"):
        sqlite_store.get_by_time_window(bound, "2026-04-24T12:00:00Z")
    with pytest.raises(ValueError, match="time bound"):
        sqlite_store.get_by_time_window("2026-04-24T12:00:00Z", bound)


# A window from 11:25Z (written at +01:00) to 11:45Z. "early" (11:20Z) is
# before it by instant but after its lower bound as text; "late" (11:50Z)
# is after it by instant but before its upper bound as text; "in" (11:30Z)
# is inside it by instant but after its upper bound as text. As written,
# the lower bound sorts after every event, so raw text bounds find none.
WINDOW = ("2026-04-24T12:25:00+01:00", "2026-04-24T11:45:00Z")
WINDOW_EVENTS = [
    ("early", "2026-04-24T12:20:00+01:00"),
    ("in", "2026-04-24T12:30:00+01:00"),
    ("late", "2026-04-24T11:50:00Z"),
]


def test_search_window_compares_instants(sqlite_store):
    sqlite_store.insert_batch([_event(i, ts) for i, ts in WINDOW_EVENTS])
    assert _ids(sqlite_store.search("HighLatency", time_window=WINDOW)) == ["in"]


@pytest.mark.parametrize("bound", ["", "not a time"])
def test_search_refuses_a_bound_that_does_not_parse(sqlite_store, bound):
    with pytest.raises(ValueError, match="time bound"):
        sqlite_store.search("HighLatency", time_window=(bound, "2026-04-24T12:00:00Z"))


def test_recent_changes_window_is_anchored_by_instant(sqlite_store):
    sqlite_store.insert_batch([
        # 11:50Z, inside [11:30Z, 12:00Z]; as text it is after the anchor.
        _event("in", "2026-04-24T12:50:00+01:00", type_=EventType.CHANGE),
        # 11:20Z in -01:00 form: before the window; as text it is inside.
        _event("early", "2026-04-24T10:20:00-01:00", type_=EventType.CHANGE),
        # 12:10Z: after the anchor.
        _event("late", "2026-04-24T12:10:00Z", type_=EventType.CHANGE),
    ])
    got = sqlite_store.get_recent_changes("svc", 30, reference_time="2026-04-24T12:00:00Z")
    assert _ids(got) == ["in"]


def test_recent_changes_window_reads_an_offset_anchor(sqlite_store):
    sqlite_store.insert_batch([
        _event("in", "2026-04-24T11:50:00Z", type_=EventType.CHANGE),
        _event("late", "2026-04-24T12:10:00Z", type_=EventType.CHANGE),
    ])
    # 12:00Z written as +01:00; as text "12:10Z" is before "13:00+01:00".
    got = sqlite_store.get_recent_changes("svc", 30, reference_time="2026-04-24T13:00:00+01:00")
    assert _ids(got) == ["in"]


def test_recent_changes_without_anchor_look_back_from_the_clock(sqlite_store):
    now = datetime.now(UTC)
    minus5 = timezone(timedelta(hours=-5))
    sqlite_store.insert_batch([
        # Ten minutes ago, written at -05:00, so its text sorts before the bound.
        _event("recent", (now - timedelta(minutes=10)).astimezone(minus5).isoformat(),
               type_=EventType.CHANGE),
        _event("old", (now - timedelta(minutes=50)).isoformat(), type_=EventType.CHANGE),
    ])
    assert _ids(sqlite_store.get_recent_changes("svc", 30)) == ["recent"]


def test_state_hash_covers_the_window_by_instant(sqlite_store):
    sqlite_store.insert_batch([_event(i, ts) for i, ts in WINDOW_EVENTS])
    assert sqlite_store.get_state_hash(WINDOW) == hashlib.sha256(b"in").hexdigest()


def test_time_window_compares_both_bounds_by_instant(sqlite_store):
    sqlite_store.insert_batch([_event(i, ts) for i, ts in WINDOW_EVENTS])
    assert _ids(sqlite_store.get_by_time_window(*WINDOW)) == ["in"]


def test_topology_events_order_latest_instant_first(sqlite_store):
    sqlite_store.insert_batch([
        _event("a", "2026-04-24T12:30:00+01:00", service="api", dependencies=["db"]),  # 11:30Z
        _event("b", "2026-04-24T11:40:00Z", service="db"),
    ])
    assert _ids(sqlite_store.get_by_topology("api")) == ["b", "a"]


def test_stats_report_the_earliest_and_latest_instants(sqlite_store):
    sqlite_store.insert_batch([
        _event("a", "2026-04-24T12:30:00+01:00"),    # 11:30Z: earliest
        _event("b", "2026-04-24T11:40:00Z"),         # latest
        _event("bad", "not a time"),
    ])
    assert sqlite_store.get_stats() == {
        "event_count": 3,
        "min_timestamp": "2026-04-24T12:30:00+01:00",
        "max_timestamp": "2026-04-24T11:40:00Z",
    }


def test_stats_with_no_parseable_timestamp(sqlite_store):
    sqlite_store.insert(_event("bad", "not a time"))
    assert sqlite_store.get_stats() == {
        "event_count": 1, "min_timestamp": None, "max_timestamp": None}


def _old_database(path, rows):
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.executemany(
        "INSERT INTO events (id, timestamp, source, type, service, environment, payload)"
        " VALUES (?, ?, 'alertmanager', 'alert', 'svc', 'production', '{}')",
        rows,
    )
    conn.commit()
    conn.close()


def _columns_and_indexes(path):
    conn = sqlite3.connect(path)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(events)")]
    indexes = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'events'")}
    stored = dict(conn.execute("SELECT id, ts_utc FROM events"))
    conn.close()
    return columns, indexes, stored


def test_an_old_database_gains_and_backfills_ts_utc(tmp_path):
    path = str(tmp_path / "old.db")
    _old_database(path, [
        ("in", "2026-04-24T12:30:00+01:00"),
        ("out", "2026-04-24T11:50:00Z"),
        ("bad", "not a time"),
    ])
    with SQLiteEventStore(path) as store:
        got = store.get_by_time_window("2026-04-24T11:00:00Z", "2026-04-24T11:45:00Z")
    assert _ids(got) == ["in"]

    columns, indexes, stored = _columns_and_indexes(path)
    assert columns.count("ts_utc") == 1
    assert stored == {"in": "2026-04-24T11:30:00.000000Z",
                      "out": "2026-04-24T11:50:00.000000Z", "bad": ""}
    assert {"idx_events_ts_utc", "idx_events_service_ts_utc", "idx_events_type_ts_utc",
            "idx_events_changes_ts_utc"} <= indexes
    assert not indexes & {"idx_events_timestamp", "idx_events_service_time",
                          "idx_events_type_time", "idx_events_changes"}


def test_reopening_a_migrated_database_changes_nothing(tmp_path):
    path = str(tmp_path / "old.db")
    _old_database(path, [("in", "2026-04-24T12:30:00+01:00")])
    SQLiteEventStore(path).close()
    before = _columns_and_indexes(path)
    with SQLiteEventStore(path) as store:
        store.insert(_event("new", "2026-04-24T11:40:00Z"))
    columns, indexes, stored = _columns_and_indexes(path)
    assert (columns, indexes) == before[:2]
    assert stored == {"in": "2026-04-24T11:30:00.000000Z",
                      "new": "2026-04-24T11:40:00.000000Z"}


def test_a_second_store_opens_a_database_another_has_migrated(tmp_path):
    path = str(tmp_path / "old.db")
    _old_database(path, [("in", "2026-04-24T12:30:00+01:00")])
    first = SQLiteEventStore(path)
    second = SQLiteEventStore(path)
    try:
        assert _ids(second.get_by_time_window(
            "2026-04-24T11:00:00Z", "2026-04-24T11:45:00Z")) == ["in"]
    finally:
        first.close()
        second.close()


def test_the_column_is_rechecked_under_the_write_lock(tmp_path, monkeypatch):
    """Another opener may add ts_utc between the first check and the lock."""
    path = str(tmp_path / "old.db")
    _old_database(path, [("in", "2026-04-24T12:30:00+01:00")])
    SQLiteEventStore(path).close()          # the other opener migrates it

    real = SQLiteEventStore._has_ts_utc
    seen = []

    def stale_first(self):
        if not seen:                        # this opener's first look missed it
            seen.append(True)
            return False
        return real(self)

    monkeypatch.setattr(SQLiteEventStore, "_has_ts_utc", stale_first)
    with SQLiteEventStore(path) as store:
        assert _ids(store.get_by_time_window(
            "2026-04-24T11:00:00Z", "2026-04-24T11:45:00Z")) == ["in"]


# The edges of datetime's range: these parse, but their UTC form does not exist.
OUT_OF_RANGE = ["0001-01-01T00:00:00+01:00", "9999-12-31T23:30:00-01:00"]


@pytest.mark.parametrize("ts", OUT_OF_RANGE)
def test_a_timestamp_with_no_utc_form_is_stored_unplaced(sqlite_store, ts):
    sqlite_store.insert(_event("edge", ts))
    sqlite_store.insert_batch([_event("edge2", ts), _event("ok", "2026-04-24T12:00:00Z")])
    got = sqlite_store.get_by_time_window("0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z")
    assert _ids(got) == ["ok"]


@pytest.mark.parametrize("ts", OUT_OF_RANGE)
def test_an_old_database_with_no_utc_form_still_opens(tmp_path, ts):
    path = str(tmp_path / "old.db")
    _old_database(path, [("edge", ts), ("ok", "2026-04-24T12:00:00Z")])
    SQLiteEventStore(path).close()
    assert _columns_and_indexes(path)[2] == {"edge": "", "ok": "2026-04-24T12:00:00.000000Z"}


@pytest.mark.parametrize("ts", OUT_OF_RANGE)
def test_a_bound_with_no_utc_form_is_refused(sqlite_store, ts):
    with pytest.raises(ValueError, match="time bound out of range"):
        sqlite_store.get_by_time_window(ts, "2026-04-24T12:00:00Z")


def test_recent_changes_lookback_stops_at_the_first_instant(sqlite_store):
    sqlite_store.insert(_event("first", "0001-01-01T00:05:00Z", type_=EventType.CHANGE))
    got = sqlite_store.get_recent_changes("svc", 30, reference_time="0001-01-01T00:10:00Z")
    assert _ids(got) == ["first"]


def test_recent_changes_lookback_clamps_when_only_utc_underflows(sqlite_store):
    # 06:00+05:00 is 01:00Z; 120 minutes back is before the first instant
    # in UTC, though not in local time.
    sqlite_store.insert(_event("first", "0001-01-01T00:30:00Z", type_=EventType.CHANGE))
    got = sqlite_store.get_recent_changes(
        "svc", 120, reference_time="0001-01-01T06:00:00+05:00")
    assert _ids(got) == ["first"]


def test_recent_changes_from_the_clock_with_an_unbounded_window(sqlite_store):
    sqlite_store.insert(_event("old", "2001-01-01T00:00:00Z", type_=EventType.CHANGE))
    assert _ids(sqlite_store.get_recent_changes("svc", 10**12)) == ["old"]


def test_rows_an_old_writer_adds_after_migration_are_keyed_on_reopen(tmp_path):
    """A process still on the pre-ffpk code inserts without ts_utc."""
    path = str(tmp_path / "old.db")
    _old_database(path, [])
    SQLiteEventStore(path).close()              # migrated
    conn = sqlite3.connect(path)                # the old writer's insert
    conn.execute(
        "INSERT INTO events (id, timestamp, source, type, service, environment, payload)"
        " VALUES ('late', '2026-04-24T12:30:00+01:00', 'alertmanager', 'alert', 'svc',"
        " 'production', '{}')")
    conn.commit()
    conn.close()
    with SQLiteEventStore(path) as store:
        got = store.get_by_time_window("2026-04-24T11:00:00Z", "2026-04-24T11:45:00Z")
    assert _ids(got) == ["late"]


def test_an_unplaced_row_does_not_make_opening_write(tmp_path):
    """Opening a keyed database takes no write lock, unplaced rows or not."""
    path = str(tmp_path / "events.db")
    with SQLiteEventStore(path) as store:
        store.insert_batch([_event("bad", "not a time"),
                            _event("edge", "0001-01-01T00:00:00+01:00")])
    writer = sqlite3.connect(path, timeout=0)
    writer.execute("BEGIN IMMEDIATE")           # another process mid-write
    try:
        store = SQLiteEventStore(path)
        store._conn.execute("PRAGMA busy_timeout=0")
        assert store.get_stats()["event_count"] == 2
        store.close()
    finally:
        writer.rollback()
        writer.close()


def test_a_negative_window_from_the_clock_finds_nothing(sqlite_store):
    sqlite_store.insert(_event("c", datetime.now(UTC).isoformat(), type_=EventType.CHANGE))
    assert sqlite_store.get_recent_changes("svc", -10) == []
    assert sqlite_store.get_recent_changes("svc", -10**15) == []
