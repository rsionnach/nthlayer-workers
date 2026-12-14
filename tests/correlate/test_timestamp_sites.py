"""The correlate readers moved onto the shared parser [opensrm-o7kk].

Fixture provenance: the timestamp forms are the ones correlate's producers
write (see test_timestamps.py): ``+00:00`` from ``isoformat()``, ``Z`` from
core, no offset from older fixtures and adapters, and other offsets from
adapters. Persisted window times are what ``SessionWindowManager.to_state``
writes (``isoformat()`` of an aware datetime); the naive one stands for state
written before windows were aware.
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from nthlayer_workers.correlate.correlation.dedup import deduplicate
from nthlayer_workers.correlate.correlation.temporal import group_temporal
from nthlayer_workers.correlate.session import CorrelationDomain, SessionWindowManager
from nthlayer_workers.correlate.timestamps import require_aware
from nthlayer_workers.correlate.types import EventType, SitRepEvent

NOON = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)


def _event(timestamp, event_id="e"):
    return SitRepEvent(id=event_id, timestamp=timestamp, source="alertmanager",
                       type=EventType.ALERT, service="svc", environment="production",
                       severity=0.5, payload={"alert_name": "HighLatency"})


def test_require_aware_returns_the_instant():
    assert require_aware("2026-04-24T13:00:00+01:00") == NOON


@pytest.mark.parametrize("ts", [None, "", "not a time", 1714000000])
def test_require_aware_refuses_what_does_not_parse(ts):
    with pytest.raises(ValueError, match="unparseable change timestamp"):
        require_aware(ts, "change timestamp")


def test_temporal_groups_in_instant_order_not_text_order():
    # "12:30+01:00" is 11:30 UTC: half an hour BEFORE "12:00Z", though it
    # sorts after it as text. Five-minute windows keep them apart.
    groups = group_temporal([_event("2026-04-24T12:00:00Z", "late"),
                             _event("2026-04-24T12:30:00+01:00", "early")],
                            window_minutes=5)

    assert [[e.id for e in g.events] for g in groups] == [["early"], ["late"]]


def test_temporal_reads_a_naive_timestamp_as_utc():
    groups = group_temporal([_event("2026-04-24T12:00:00", "naive"),
                             _event("2026-04-24T12:01:00Z", "aware")], window_minutes=5)

    assert [[e.id for e in g.events] for g in groups] == [["naive", "aware"]]
    assert groups[0].duration_seconds == 60.0


def test_dedup_duration_runs_from_the_earliest_instant_to_the_latest():
    (event,) = deduplicate([_event("2026-04-24T12:00:00Z", "a"),
                            _event("2026-04-24T12:30:00+01:00", "b")])

    assert event.payload["_dedup_duration_seconds"] == 1800.0


def test_dedup_reads_naive_as_utc_beside_aware():
    (event,) = deduplicate([_event("2026-04-24T12:00:00", "a"),
                            _event("2026-04-24T12:10:00Z", "b")])

    assert event.payload["_dedup_duration_seconds"] == 600.0


def test_dedup_passes_over_an_unparseable_timestamp():
    (event,) = deduplicate([_event("not a time", "a"),
                            _event("2026-04-24T12:00:00Z", "b"),
                            _event("2026-04-24T12:10:00Z", "c")])

    assert event.payload["_dedup_count"] == 3
    assert event.payload["_dedup_duration_seconds"] == 600.0


def test_restored_window_times_are_aware():
    manager = SessionWindowManager()
    domain = CorrelationDomain(service="svc", environment="production")

    manager.restore_window(domain, {"opened_at": "2026-04-24T12:00:00",
                                    "last_event_at": "2026-04-24T13:05:00+01:00"})

    (window,) = manager._windows.values()
    assert (window.opened_at, window.last_event_at) == (NOON, NOON.replace(minute=5))
    assert window.opened_at.tzinfo is not None


def test_a_restored_window_with_an_unparseable_time_is_refused():
    manager = SessionWindowManager()
    domain = CorrelationDomain(service="svc", environment="production")

    with pytest.raises(ValueError, match="unparseable window opened_at"):
        manager.restore_window(domain, {"opened_at": "garbage",
                                        "last_event_at": "2026-04-24T12:00:00Z"})
