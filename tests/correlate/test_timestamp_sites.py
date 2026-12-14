"""The correlate readers moved onto the shared parser [opensrm-o7kk].

Fixture provenance: the timestamp forms are the ones correlate's producers
write (see test_timestamps.py): ``+00:00`` from ``isoformat()``, ``Z`` from
core, no offset from older fixtures and adapters, and other offsets from
adapters. Persisted window times are what ``SessionWindowManager.to_state``
writes (``isoformat()`` of an aware datetime); the naive one stands for state
written before windows were aware.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from nthlayer_workers.correlate import cli
from nthlayer_workers.correlate.correlation.changes import find_change_candidates
from nthlayer_workers.correlate.correlation.dedup import deduplicate
from nthlayer_workers.correlate.correlation.temporal import group_temporal
from nthlayer_workers.correlate.session import CorrelationDomain, SessionWindowManager
from nthlayer_workers.correlate.timestamps import require_aware
from nthlayer_workers.correlate.types import EventType, SitRepEvent, TemporalGroup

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


@pytest.mark.parametrize("position", [0, 1, 2])
def test_dedup_passes_over_an_unparseable_timestamp(position):
    events = [_event("2026-04-24T12:00:00Z", "b"), _event("2026-04-24T12:10:00Z", "c")]
    events.insert(position, _event("not a time", "a"))

    (event,) = deduplicate(events)

    assert event.payload["_dedup_count"] == 3
    assert event.payload["_dedup_duration_seconds"] == 600.0


@pytest.mark.parametrize(("opened_at", "last_event_at"), [
    ("2026-04-24T12:00:00", "2026-04-24T12:05:00"),            # state from before aware windows
    ("2026-04-24T12:00:00+00:00", "2026-04-24T13:05:00+01:00"),  # what to_state writes
])
def test_restored_window_times_are_aware(opened_at, last_event_at):
    manager = SessionWindowManager()
    domain = CorrelationDomain(service="svc", environment="production")

    manager.restore_window(domain, {"opened_at": opened_at, "last_event_at": last_event_at})

    (window,) = manager._windows.values()
    assert (window.opened_at, window.last_event_at) == (NOON, NOON.replace(minute=5))
    assert window.opened_at.tzinfo is not None
    assert window.last_event_at.tzinfo is not None


@pytest.mark.parametrize("field", ["opened_at", "last_event_at"])
def test_a_restored_window_with_an_unparseable_time_is_refused(field):
    manager = SessionWindowManager()
    domain = CorrelationDomain(service="svc", environment="production")
    metadata = {"opened_at": "2026-04-24T12:00:00Z", "last_event_at": "2026-04-24T12:00:00Z"}
    metadata[field] = "garbage"

    with pytest.raises(ValueError, match=f"unparseable window {field}"):
        manager.restore_window(domain, metadata)


def test_change_proximity_reads_the_alert_offset(sqlite_store):
    # The alert at 13:00+01:00 is 12:00 UTC; the deploy at 11:50Z is ten
    # minutes before it. Reading the anchor without its offset (13:00 UTC)
    # puts the deploy 70 minutes back, outside the 30-minute lookback.
    change = SitRepEvent(id="deploy", timestamp="2026-04-24T11:50:00Z", source="argo",
                         type=EventType.CHANGE, service="svc", environment="production",
                         severity=0.3, payload={"change_type": "deploy"})
    alert = _event("2026-04-24T13:00:00+01:00", "alert")
    sqlite_store.insert(change)
    sqlite_store.insert(alert)
    group = TemporalGroup(service="svc", time_window=(alert.timestamp, alert.timestamp),
                          events=[alert], count=1, peak_severity=0.5, duration_seconds=0.0)

    result = find_change_candidates(sqlite_store, [group], window_minutes=30)

    assert [c.temporal_proximity_seconds for c in result["svc"]] == [600.0]


def test_replay_window_spans_the_first_event_to_the_last(tmp_path):
    # cascading-failure.yaml runs T+0m to T+14m: one 15-minute window over
    # all four events.
    scenario = os.path.join(os.path.dirname(__file__), "scenarios", "synthetic",
                            "cascading-failure.yaml")
    calls = []

    def recording(events, window_minutes=5):
        calls.append((len(events), window_minutes))
        return group_temporal(events, window_minutes=window_minutes)

    with patch.object(cli, "group_temporal", recording):
        assert cli.replay_command(scenario_path=scenario, config_path=None,
                                  no_model=True, store_dir=str(tmp_path)) == 0

    assert calls == [(4, 15)]
