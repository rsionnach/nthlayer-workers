"""SQLite FTS5 implementation of EventStore."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from nthlayer_workers.correlate.timestamps import parse_aware, require_aware
from nthlayer_workers.correlate.types import EventType, SitRepEvent

_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    ts_utc TEXT,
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

CREATE INDEX IF NOT EXISTS idx_events_expiry
    ON events(created_at, ttl);
"""

# Created after _ensure_ts_utc, since an events table written before
# opensrm-ffpk has no ts_utc column until then. Each index on the raw
# timestamp text is replaced by the same index on ts_utc.
_TS_UTC_INDEX_SQL = """\
DROP INDEX IF EXISTS idx_events_timestamp;
DROP INDEX IF EXISTS idx_events_service_time;
DROP INDEX IF EXISTS idx_events_type_time;
DROP INDEX IF EXISTS idx_events_changes;
CREATE INDEX IF NOT EXISTS idx_events_ts_utc
    ON events(ts_utc DESC);
CREATE INDEX IF NOT EXISTS idx_events_service_ts_utc
    ON events(service, ts_utc DESC);
CREATE INDEX IF NOT EXISTS idx_events_type_ts_utc
    ON events(type, ts_utc DESC);
CREATE INDEX IF NOT EXISTS idx_events_changes_ts_utc
    ON events(type, service, ts_utc DESC) WHERE type = 'change';
"""


_FTS_SCHEMA_SQL = """\
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    id, service, source, type, payload_text,
    content=events, content_rowid=rowid,
    tokenize='porter'
);
"""


def _utc_key(at: datetime) -> str:
    """Fixed-width UTC text for an aware instant, so text order is time order.

    ``YYYY-MM-DDTHH:MM:SS.ffffffZ``: every key is the same length with the
    same separators, which is what makes SQL's text comparison of two keys
    agree with comparing the instants [opensrm-ffpk].
    """
    naive = at.astimezone(UTC).replace(tzinfo=None)
    return naive.isoformat(timespec="microseconds") + "Z"


# ts_utc of a row whose timestamp cannot be placed. NULL means something
# else, "not keyed yet", and is re-keyed on every open. The empty string
# sorts before every key, so such a row is below every window's lower
# bound and last in a latest-first order.
_UNPLACED = ""


def _stored_key(ts: Any) -> str:
    """The ts_utc stored for an event timestamp; _UNPLACED when it cannot be placed.

    That covers a timestamp that does not parse and one that parses but has
    no UTC form (``0001-01-01T00:00:00+01:00``): either would otherwise fail
    the insert, or the backfill and so every later open of the database.
    """
    at = parse_aware(ts)
    if at is None:
        return _UNPLACED
    try:
        return _utc_key(at)
    except OverflowError:
        return _UNPLACED


def _lookback_key(anchor: datetime, minutes: int) -> str:
    """The key ``minutes`` before ``anchor``, clamped to datetime's range.

    When the arithmetic overflows, a window of zero or more minutes clamps
    to datetime.min (the lookback starts at the first instant) and a
    negative one to datetime.max (so it matches nothing).
    """
    try:
        return _utc_key(anchor - timedelta(minutes=minutes))
    except OverflowError:
        edge = datetime.min if minutes >= 0 else datetime.max
        return _utc_key(edge.replace(tzinfo=UTC))


def _bound_key(ts: Any) -> str:
    """The ts_utc form of a query bound, which must parse and have a UTC form."""
    at = require_aware(ts, "time bound")
    try:
        return _utc_key(at)
    except OverflowError as exc:
        raise ValueError(f"time bound out of range: {ts!r}") from exc


class SQLiteEventStore:
    """SQLite FTS5 event store with WAL mode and BM25 ranking."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.executescript(_FTS_SCHEMA_SQL)
        self._conn.commit()
        self._ensure_ts_utc()
        self._conn.executescript(_TS_UTC_INDEX_SQL)
        self._conn.commit()

    def _has_ts_utc(self) -> bool:
        columns = self._conn.execute("PRAGMA table_info(events)").fetchall()
        return any(col["name"] == "ts_utc" for col in columns)

    def _has_unkeyed_rows(self) -> bool:
        row = self._conn.execute("SELECT 1 FROM events WHERE ts_utc IS NULL LIMIT 1")
        return row.fetchone() is not None

    def _ensure_ts_utc(self) -> None:
        """Add ts_utc if missing, and key every row that has none.

        Stored timestamps are the producers' own text (``Z``, ``+00:00``,
        other offsets), which SQL cannot order. ts_utc is each one as a
        fixed-width UTC key, _UNPLACED when it cannot be placed [opensrm-ffpk].
        A table written before the column existed gains it here. Rows with
        no key are keyed on every open, not only at that migration: a writer
        still running the old code inserts rows without one. The checks are
        repeated under a write lock, so two processes opening the same
        database do not both add the column.
        """
        if self._has_ts_utc() and not self._has_unkeyed_rows():
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if not self._has_ts_utc():
                self._conn.execute("ALTER TABLE events ADD COLUMN ts_utc TEXT")
            rows = self._conn.execute(
                "SELECT rowid, timestamp FROM events WHERE ts_utc IS NULL"
            ).fetchall()
            self._conn.executemany(
                "UPDATE events SET ts_utc = ? WHERE rowid = ?",
                [(_stored_key(row["timestamp"]), row["rowid"]) for row in rows],
            )
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    # -- context manager ------------------------------------------------

    def __enter__(self) -> SQLiteEventStore:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the database connection."""
        self._conn.close()

    # -- helpers --------------------------------------------------------

    @staticmethod
    def _flatten_payload(payload: dict[str, Any]) -> str:
        """Recursively flatten a dict to searchable text.

        Example: {"alert_name": "latency_breach", "value": 0.5}
              -> "alert_name latency_breach value 0.5"
        """
        parts: list[str] = []

        def _walk(obj: Any) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    parts.append(str(k))
                    _walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    _walk(item)
            else:
                parts.append(str(obj))

        _walk(payload)
        return " ".join(parts)

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> SitRepEvent:
        """Deserialize a database row into a SitRepEvent."""
        deps_raw = row["dependencies"]
        deps = json.loads(deps_raw) if deps_raw else []
        depts_raw = row["dependents"]
        depts = json.loads(depts_raw) if depts_raw else []

        return SitRepEvent(
            id=row["id"],
            timestamp=row["timestamp"],
            source=row["source"],
            type=EventType(row["type"]),
            service=row["service"],
            environment=row["environment"],
            severity=row["severity"],
            payload=json.loads(row["payload"]),
            dependencies=deps,
            dependents=depts,
            ttl=row["ttl"],
        )

    # -- mutations ------------------------------------------------------

    def insert(self, event: SitRepEvent) -> None:
        """Insert a single event into the store."""
        payload_json = json.dumps(event.payload)
        deps_json = json.dumps(event.dependencies) if event.dependencies else None
        depts_json = json.dumps(event.dependents) if event.dependents else None
        payload_text = self._flatten_payload(event.payload)

        self._conn.execute(
            """INSERT INTO events
               (id, timestamp, ts_utc, source, type, service, environment,
                severity, payload, dependencies, dependents, ttl)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event.id,
                event.timestamp,
                _stored_key(event.timestamp),
                event.source,
                event.type.value,
                event.service,
                event.environment,
                event.severity,
                payload_json,
                deps_json,
                depts_json,
                event.ttl,
            ),
        )

        # Insert into FTS5 index
        self._conn.execute(
            """INSERT INTO events_fts
               (rowid, id, service, source, type, payload_text)
               SELECT rowid, id, service, source, type, ?
               FROM events WHERE id = ?""",
            (payload_text, event.id),
        )
        self._conn.commit()

    def insert_batch(self, events: list[SitRepEvent]) -> None:
        """Insert multiple events in a single transaction."""
        if not events:
            return
        with self._conn:
            for event in events:
                payload_json = json.dumps(event.payload)
                deps_json = (
                    json.dumps(event.dependencies) if event.dependencies else None
                )
                depts_json = (
                    json.dumps(event.dependents) if event.dependents else None
                )
                payload_text = self._flatten_payload(event.payload)

                self._conn.execute(
                    """INSERT INTO events
                       (id, timestamp, ts_utc, source, type, service, environment,
                        severity, payload, dependencies, dependents, ttl)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event.id,
                        event.timestamp,
                        _stored_key(event.timestamp),
                        event.source,
                        event.type.value,
                        event.service,
                        event.environment,
                        event.severity,
                        payload_json,
                        deps_json,
                        depts_json,
                        event.ttl,
                    ),
                )

                self._conn.execute(
                    """INSERT INTO events_fts
                       (rowid, id, service, source, type, payload_text)
                       SELECT rowid, id, service, source, type, ?
                       FROM events WHERE id = ?""",
                    (payload_text, event.id),
                )

    # -- queries --------------------------------------------------------

    def get_by_time_window(
        self,
        start: str,
        end: str,
        *,
        service: str | None = None,
        event_type: EventType | None = None,
        min_severity: float | None = None,
    ) -> list[SitRepEvent]:
        """Query events within a time window with optional filters.

        The window compares instants, not text; an event whose timestamp
        does not parse is in no window [opensrm-ffpk].

        Raises:
            ValueError: a bound does not parse or has no UTC form.
        """
        clauses = ["ts_utc >= ?", "ts_utc <= ?"]
        params: list[Any] = [_bound_key(start), _bound_key(end)]

        if service is not None:
            clauses.append("service = ?")
            params.append(service)
        if event_type is not None:
            clauses.append("type = ?")
            params.append(event_type.value)
        if min_severity is not None:
            clauses.append("severity >= ?")
            params.append(min_severity)

        where = " AND ".join(clauses)
        sql = f"SELECT * FROM events WHERE {where} ORDER BY ts_utc DESC"
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_event(row) for row in rows]

    def search(
        self,
        query: str,
        *,
        limit: int = 100,
        time_window: tuple[str, str] | None = None,
        service: str | None = None,
    ) -> list[SitRepEvent]:
        """Full-text search using FTS5 with BM25 ranking.

        Raises:
            ValueError: a time_window bound does not parse or has no UTC form.
        """
        clauses = ["events_fts MATCH ?"]
        params: list[Any] = [query]

        if time_window is not None:
            clauses.append("e.ts_utc >= ?")
            clauses.append("e.ts_utc <= ?")
            params.extend(_bound_key(bound) for bound in time_window)
        if service is not None:
            clauses.append("e.service = ?")
            params.append(service)

        params.append(limit)

        where = " AND ".join(clauses)
        sql = f"""\
            SELECT e.* FROM events e
            JOIN events_fts ON e.rowid = events_fts.rowid
            WHERE {where}
            ORDER BY bm25(events_fts)
            LIMIT ?
        """
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_event(row) for row in rows]

    def get_by_topology(
        self, service: str, hops: int = 1
    ) -> list[SitRepEvent]:
        """Query events related to a service via topology (deps/dependents).

        For hops > 1, iteratively expand the set of related services.
        """
        visited: set[str] = {service}
        frontier: set[str] = {service}

        for _ in range(hops):
            next_frontier: set[str] = set()
            for svc in frontier:
                # Find events where this service is the primary service
                rows = self._conn.execute(
                    "SELECT dependencies, dependents FROM events WHERE service = ?",
                    (svc,),
                ).fetchall()
                for row in rows:
                    if row["dependencies"]:
                        for dep in json.loads(row["dependencies"]):
                            if dep not in visited:
                                next_frontier.add(dep)
                    if row["dependents"]:
                        for dept in json.loads(row["dependents"]):
                            if dept not in visited:
                                next_frontier.add(dept)

                # Find events that list this service in their dependencies or dependents
                all_events = self._conn.execute(
                    """SELECT service, dependencies, dependents FROM events
                       WHERE dependencies LIKE ? OR dependents LIKE ?""",
                    (f'%"{svc}"%', f'%"{svc}"%'),
                ).fetchall()
                for row in all_events:
                    if row["service"] not in visited:
                        next_frontier.add(row["service"])

            visited.update(next_frontier)
            frontier = next_frontier
            if not frontier:
                break

        # Now fetch all events for the visited services
        if not visited:
            return []

        placeholders = ",".join("?" for _ in visited)
        rows = self._conn.execute(
            f"""\
            SELECT DISTINCT e.* FROM events e
            WHERE e.service IN ({placeholders})
            ORDER BY e.ts_utc DESC
            """,
            list(visited),
        ).fetchall()

        # Also get events that mention any visited service in dependencies/dependents
        seen_ids: set[str] = {row["id"] for row in rows}
        result = [self._row_to_event(row) for row in rows]

        for svc in visited:
            extra_rows = self._conn.execute(
                """SELECT * FROM events
                   WHERE (dependencies LIKE ? OR dependents LIKE ?)
                     AND service NOT IN ({})""".format(
                    ",".join("?" for _ in visited)
                ),
                (f'%"{svc}"%', f'%"{svc}"%', *visited),
            ).fetchall()
            for row in extra_rows:
                if row["id"] not in seen_ids:
                    seen_ids.add(row["id"])
                    result.append(self._row_to_event(row))

        return result

    def get_recent_changes(
        self, service: str, window_minutes: int = 30,
        reference_time: str | None = None,
    ) -> list[SitRepEvent]:
        """Get recent change events for a service.

        Args:
            service: Service name to query changes for.
            window_minutes: How far back to look.
            reference_time: ISO 8601 timestamp to use as "now".
                            Defaults to actual current time if None.
                            Essential for replay with historical timestamps.

        Raises:
            ValueError: reference_time does not parse or has no UTC form.
        """
        # Bounds are computed here as instants, not by SQLite's strftime on
        # the raw text, and compared against ts_utc [opensrm-ffpk].
        if reference_time is not None:
            anchor = require_aware(reference_time, "reference time")
            sql = """\
                SELECT * FROM events
                WHERE type = 'change'
                  AND service = ?
                  AND ts_utc >= ?
                  AND ts_utc <= ?
                ORDER BY ts_utc DESC
            """
            rows = self._conn.execute(
                sql,
                (
                    service,
                    _lookback_key(anchor, window_minutes),
                    _bound_key(anchor),
                ),
            ).fetchall()
        else:
            sql = """\
                SELECT * FROM events
                WHERE type = 'change'
                  AND service = ?
                  AND ts_utc >= ?
                ORDER BY ts_utc DESC
            """
            since = _lookback_key(datetime.now(UTC), window_minutes)
            rows = self._conn.execute(sql, (service, since)).fetchall()
        return [self._row_to_event(row) for row in rows]

    def expire_old(self) -> int:
        """Delete events whose TTL has been exceeded. Return count deleted."""
        # Find IDs to delete (for FTS cleanup)
        rows = self._conn.execute(
            """\
            SELECT id, rowid FROM events
            WHERE (julianday('now') - julianday(created_at)) * 86400 > ttl
            """
        ).fetchall()

        if not rows:
            return 0

        ids = [row["id"] for row in rows]
        rowids = [row["rowid"] for row in rows]

        # Delete from FTS5 first — must pass exact original values
        for rowid in rowids:
            row = self._conn.execute(
                "SELECT rowid, id, service, source, type, payload FROM events WHERE rowid = ?",
                (rowid,),
            ).fetchone()
            if row:
                payload_text = self._flatten_payload(json.loads(row["payload"]))
                self._conn.execute(
                    """INSERT INTO events_fts(events_fts, rowid, id, service, source, type, payload_text)
                       VALUES ('delete', ?, ?, ?, ?, ?, ?)""",
                    (row["rowid"], row["id"], row["service"], row["source"], row["type"], payload_text),
                )

        # Delete from events table
        placeholders = ",".join("?" for _ in ids)
        self._conn.execute(
            f"DELETE FROM events WHERE id IN ({placeholders})", ids
        )
        self._conn.commit()

        return len(ids)

    def get_state_hash(self, time_window: tuple[str, str]) -> str:
        """SHA256 hash of sorted event IDs in the time window.

        Raises:
            ValueError: a bound does not parse or has no UTC form.
        """
        rows = self._conn.execute(
            "SELECT id FROM events WHERE ts_utc >= ? AND ts_utc <= ? ORDER BY id",
            (_bound_key(time_window[0]), _bound_key(time_window[1])),
        ).fetchall()
        ids = [row["id"] for row in rows]
        content = ",".join(ids)
        return hashlib.sha256(content.encode()).hexdigest()

    def get_stats(self) -> dict[str, Any]:
        """Return basic store statistics.

        min/max_timestamp are the stored strings of the earliest and latest
        instants, not the text min/max [opensrm-ffpk]; None when no stored
        timestamp parses.
        """
        count = self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        earliest = self._conn.execute(
            "SELECT timestamp FROM events WHERE ts_utc > ? ORDER BY ts_utc ASC LIMIT 1",
            (_UNPLACED,),
        ).fetchone()
        latest = self._conn.execute(
            "SELECT timestamp FROM events WHERE ts_utc > ? ORDER BY ts_utc DESC LIMIT 1",
            (_UNPLACED,),
        ).fetchone()

        return {
            "event_count": count,
            "min_timestamp": earliest["timestamp"] if earliest else None,
            "max_timestamp": latest["timestamp"] if latest else None,
        }
