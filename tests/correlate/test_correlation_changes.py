"""Tests for change candidate indexing."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from nthlayer_workers.correlate.correlation.changes import (
    find_change_candidates,
    rank_change_candidates,
)
from nthlayer_workers.correlate.types import EventType, SitRepEvent, TemporalGroup


def _make_event(
    id,
    service="payment-api",
    ts="2026-03-01T14:12:00Z",
    severity=0.8,
    etype=EventType.ALERT,
    payload=None,
):
    return SitRepEvent(
        id=id,
        timestamp=ts,
        source="prometheus",
        type=etype,
        service=service,
        environment="production",
        severity=severity,
        payload=payload or {"alert_name": "latency_p99_breach"},
    )


def _make_temporal_group(service, events, peak_severity=0.8):
    first_ts = events[0].timestamp
    last_ts = events[-1].timestamp
    return TemporalGroup(
        service=service,
        time_window=(first_ts, last_ts),
        events=events,
        count=len(events),
        peak_severity=peak_severity,
        duration_seconds=0.0,
    )


class TestFindChangeCandidates:
    def test_same_service_change_found(self, sqlite_store):
        """Alert on service X, change on same service 8 min ago -> ChangeCandidate."""
        # Use timestamps relative to "now" so SQLite datetime('now') works
        now = datetime.now(UTC)
        change_ts = (now - timedelta(minutes=8)).isoformat()
        alert_ts = now.isoformat()

        change_event = _make_event(
            id="evt-change-001",
            service="payment-api",
            ts=change_ts,
            severity=0.3,
            etype=EventType.CHANGE,
            payload={"change_type": "deploy", "to_version": "2.3.1"},
        )
        alert_event = _make_event(
            id="evt-alert-001",
            service="payment-api",
            ts=alert_ts,
        )

        sqlite_store.insert(change_event)
        sqlite_store.insert(alert_event)

        group = _make_temporal_group("payment-api", [alert_event])

        result = find_change_candidates(
            sqlite_store, [group], window_minutes=30
        )
        assert "payment-api" in result
        candidates = result["payment-api"]
        assert len(candidates) >= 1
        assert candidates[0].same_service is True
        # 8 minutes = ~480 seconds
        assert 400 < candidates[0].temporal_proximity_seconds < 560

    def test_dependency_change_found(self, sqlite_store):
        """Alert on service X, change on dependency Y -> dependency_related=True."""
        now = datetime.now(UTC)
        change_ts = (now - timedelta(minutes=5)).isoformat()
        alert_ts = now.isoformat()

        change_event = _make_event(
            id="evt-change-dep",
            service="database-primary",
            ts=change_ts,
            severity=0.3,
            etype=EventType.CHANGE,
            payload={"change_type": "config", "detail": "connection pool resize"},
        )
        alert_event = _make_event(
            id="evt-alert-dep",
            service="payment-api",
            ts=alert_ts,
        )

        sqlite_store.insert(change_event)
        sqlite_store.insert(alert_event)

        topology = {
            "payment-api": {
                "tier": "critical",
                "dependencies": ["database-primary"],
                "dependents": [],
            },
            "database-primary": {
                "tier": "critical",
                "dependencies": [],
                "dependents": ["payment-api"],
            },
        }

        group = _make_temporal_group("payment-api", [alert_event])

        result = find_change_candidates(
            sqlite_store, [group], topology=topology, window_minutes=30
        )
        assert "payment-api" in result
        dep_candidates = [c for c in result["payment-api"] if c.dependency_related]
        assert len(dep_candidates) >= 1

    def test_no_recent_changes_empty(self, sqlite_store):
        """No recent changes -> empty list."""
        now = datetime.now(UTC)
        alert_ts = now.isoformat()

        alert_event = _make_event(
            id="evt-alert-lonely",
            service="payment-api",
            ts=alert_ts,
        )
        sqlite_store.insert(alert_event)

        group = _make_temporal_group("payment-api", [alert_event])

        result = find_change_candidates(
            sqlite_store, [group], window_minutes=30
        )
        # No changes exist, so either key absent or empty list
        candidates = result.get("payment-api", [])
        assert len(candidates) == 0

    def test_changes_sorted_by_proximity(self, sqlite_store):
        """Changes sorted by proximity (closest first)."""
        now = datetime.now(UTC)
        change_ts_far = (now - timedelta(minutes=20)).isoformat()
        change_ts_close = (now - timedelta(minutes=3)).isoformat()
        alert_ts = now.isoformat()

        change_far = _make_event(
            id="evt-change-far",
            service="payment-api",
            ts=change_ts_far,
            severity=0.3,
            etype=EventType.CHANGE,
            payload={"change_type": "deploy", "to_version": "2.3.0"},
        )
        change_close = _make_event(
            id="evt-change-close",
            service="payment-api",
            ts=change_ts_close,
            severity=0.3,
            etype=EventType.CHANGE,
            payload={"change_type": "deploy", "to_version": "2.3.1"},
        )
        alert_event = _make_event(
            id="evt-alert-sort",
            service="payment-api",
            ts=alert_ts,
        )

        sqlite_store.insert(change_far)
        sqlite_store.insert(change_close)
        sqlite_store.insert(alert_event)

        group = _make_temporal_group("payment-api", [alert_event])

        result = find_change_candidates(
            sqlite_store, [group], window_minutes=30
        )
        candidates = result["payment-api"]
        assert len(candidates) == 2
        # Closest first
        assert candidates[0].temporal_proximity_seconds < candidates[1].temporal_proximity_seconds


# ---------------------------------------------------------------------------
# rank_change_candidates (opensrm-l6qh.3, plan Task 5). Fixtures follow the
# spec's time-range rule: anchor - lookback <= occurred_at <= anchor + skew,
# ranked by signed seconds before the anchor.
# ---------------------------------------------------------------------------

_ANCHOR = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


def _change(id, service="checkout", ts=None, minutes_before=None):
    if ts is None:
        ts = (_ANCHOR - timedelta(minutes=minutes_before)).isoformat()
    return _make_event(
        id=id, service=service, ts=ts, severity=0.3, etype=EventType.CHANGE,
        payload={"change_type": "deploy"},
    )


def _rank(changes, *, dependency_of=None, lookback=1800.0, skew=60.0):
    return rank_change_candidates(
        changes,
        affected_service="checkout",
        dependency_of=dependency_of or {},
        anchor=_ANCHOR,
        lookback_seconds=lookback,
        skew_seconds=skew,
    )


class TestRankChangeCandidates:
    def test_closest_before_ranks_first(self):
        ranked = _rank([_change("far", minutes_before=10), _change("near", minutes_before=2)])
        assert [c.change.id for c in ranked] == ["near", "far"]
        assert [c.temporal_proximity_seconds for c in ranked] == [120.0, 600.0]

    def test_change_after_anchor_plus_skew_excluded(self):
        after = _change("after", ts=(_ANCHOR + timedelta(minutes=5)).isoformat())
        in_skew = _change("skew", ts=(_ANCHOR + timedelta(seconds=30)).isoformat())
        before = _change("before", minutes_before=25)
        ranked = _rank([after, in_skew, before], skew=60.0)
        assert [c.change.id for c in ranked] == ["before", "skew"]
        assert ranked[1].temporal_proximity_seconds == -30.0

    def test_change_at_skew_edge_included_and_just_past_excluded(self):
        edge = _change("edge", ts=(_ANCHOR + timedelta(seconds=60)).isoformat())
        past = _change("past", ts=(_ANCHOR + timedelta(seconds=61)).isoformat())
        assert [c.change.id for c in _rank([edge, past], skew=60.0)] == ["edge"]

    def test_change_older_than_lookback_excluded(self):
        old = _change("old", minutes_before=31)
        edge = _change("edge", minutes_before=30)
        assert [c.change.id for c in _rank([old, edge], lookback=1800.0)] == ["edge"]

    def test_unrelated_service_excluded(self):
        ranked = _rank([_change("other", service="billing", minutes_before=1)],
                       dependency_of={"db": "checkout"})
        assert ranked == []

    def test_same_service_beats_dependency_at_equal_distance(self):
        dep = _change("a-dep", service="db", minutes_before=5)
        same = _change("z-same", service="checkout", minutes_before=5)
        ranked = _rank([dep, same], dependency_of={"db": "checkout"})
        assert [c.change.id for c in ranked] == ["z-same", "a-dep"]
        assert (ranked[0].same_service, ranked[0].dependency_related) == (True, False)
        assert (ranked[1].same_service, ranked[1].dependency_related) == (False, True)

    def test_equal_distance_same_kind_ordered_by_id(self):
        ranked = _rank([_change("b", minutes_before=5), _change("a", minutes_before=5)])
        assert [c.change.id for c in ranked] == ["a", "b"]

    def test_dependency_ref_form_matches(self):
        ranked = _rank([_change("c1", service="db", minutes_before=3)],
                       dependency_of={"component:default/db": "checkout"})
        assert [c.change.id for c in ranked] == ["c1"]
        assert ranked[0].dependency_related is True

    def test_change_service_ref_form_matches_same_service(self):
        ranked = _rank([_change("c1", service="component:default/checkout", minutes_before=3)])
        assert ranked[0].same_service is True

    def test_duplicate_change_id_reported_once(self):
        ranked = _rank([_change("dup", minutes_before=4), _change("dup", minutes_before=4)])
        assert [c.change.id for c in ranked] == ["dup"]

    def test_duplicate_id_keeps_same_service_entry(self):
        dep = _change("dup", service="db", minutes_before=4)
        same = _change("dup", service="checkout", minutes_before=4)
        ranked = _rank([dep, same], dependency_of={"db": "checkout"})
        assert len(ranked) == 1
        assert ranked[0].same_service is True

    def test_offset_timestamp_compared_in_utc(self):
        # 12:58+01:00 is 11:58Z: two minutes before the 12:00Z anchor, though
        # its wall-clock text reads an hour later.
        ranked = _rank([_change("tz", ts="2026-12-10T12:58:00+01:00")])
        assert [c.change.id for c in ranked] == ["tz"]
        assert ranked[0].temporal_proximity_seconds == 120.0

    def test_z_suffix_timestamp_parsed(self):
        ranked = _rank([_change("z", ts="2026-12-10T11:55:00Z")])
        assert ranked[0].temporal_proximity_seconds == 300.0

    def test_duplicate_id_keeps_same_service_entry_whichever_comes_first(self):
        same = _change("dup", service="checkout", minutes_before=4)
        dep = _change("dup", service="db", minutes_before=4)
        ranked = _rank([same, dep], dependency_of={"db": "checkout"})
        assert len(ranked) == 1
        assert ranked[0].same_service is True

    def test_unparseable_timestamp_skipped_others_ranked(self):
        bad = _change("bad", ts="not-a-time")
        ranked = _rank([bad, _change("good", minutes_before=2)])
        assert [c.change.id for c in ranked] == ["good"]
