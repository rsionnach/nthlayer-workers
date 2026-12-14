"""Summary sampling and the engine's first/last seen order by instant [opensrm-ma17].

Fixture provenance: the timestamp forms are the ones correlate's producers
write: ``Z`` from core and ``+00:00`` (with microseconds) from
``isoformat()`` (see test_timestamps.py), and any other offset from a
webhook caller, whose timestamp ingestion/webhook.py keeps verbatim. Each
fixture pairs an
offset form with a ``Z`` form whose text order is the reverse of its
instant order, so ordering by text picks a different event.
"""
from __future__ import annotations

import pytest

from nthlayer_workers.correlate.correlation.engine import CorrelationEngine
from nthlayer_workers.correlate.summary import _select_sample_events
from nthlayer_workers.correlate.types import (
    EventType,
    SitRepEvent,
    TemporalGroup,
    TopologyCorrelation,
)


def _event(event_id, timestamp, severity, service="svc"):
    return SitRepEvent(id=event_id, timestamp=timestamp, source="alertmanager",
                       type=EventType.ALERT, service=service, environment="production",
                       severity=severity, payload={"alert_name": "HighLatency"})


def test_samples_pick_first_and_most_recent_by_instant():
    # Instant order: e1 (11:30Z) < e3 (11:45Z) < e2 (12:00Z).
    # Text order:    e3 < e2 < e1, which would make e3 first and e1 latest.
    events = [
        _event("e1", "2026-04-24T12:30:00+01:00", 0.1),
        _event("e2", "2026-04-24T12:00:00Z", 0.2),
        _event("e3", "2026-04-24T11:45:00Z", 0.9),
    ]
    picked = [s["timestamp"] for s in _select_sample_events(events)]
    # first, most severe, most recent for the service
    assert picked == ["2026-04-24T12:30:00+01:00", "2026-04-24T11:45:00Z",
                      "2026-04-24T12:00:00Z"]


def test_samples_order_isoformat_microseconds_against_core_z():
    # As text ".5+00:00" sorts before "Z", so the later event would be first.
    events = [
        _event("iso", "2026-04-24T12:00:00.500000+00:00", 0.1),
        _event("core", "2026-04-24T12:00:00Z", 0.9),
    ]
    picked = [s["timestamp"] for s in _select_sample_events(events)]
    # first (core), most severe (core), most recent (iso)
    assert picked == ["2026-04-24T12:00:00Z", "2026-04-24T12:00:00.500000+00:00"]


def test_samples_most_recent_is_per_service_by_instant():
    events = [
        _event("a1", "2026-04-24T11:50:00Z", 0.1, service="a"),
        _event("a2", "2026-04-24T11:40:00-01:00", 0.1, service="a"),  # 12:40Z
        _event("b1", "2026-04-24T11:00:00Z", 0.9, service="b"),
    ]
    picked = [s["timestamp"] for s in _select_sample_events(events)]
    # By text a1 ("11:50Z") would be a's most recent.
    assert picked == ["2026-04-24T11:00:00Z", "2026-04-24T11:40:00-01:00"]


def test_an_unparseable_timestamp_is_neither_first_nor_most_recent():
    # As text, "" sorts first and "not a time" last.
    events = [
        _event("empty", "", 0.1),
        _event("ok", "2026-04-24T12:00:00Z", 0.9),
        _event("bad", "not a time", 0.1),
    ]
    picked = [s["timestamp"] for s in _select_sample_events(events)]
    assert picked == ["2026-04-24T12:00:00Z"]


def test_samples_survive_no_parseable_timestamp():
    events = [_event("bad", "not a time", 0.9), _event("worse", "", 0.1)]
    picked = [s["timestamp"] for s in _select_sample_events(events)]
    assert picked == ["not a time"]


def _group(service, start, end):
    return TemporalGroup(service=service, time_window=(start, end), events=[],
                         count=1, peak_severity=0.5, duration_seconds=0.0)


def _topology_group(groups):
    tc = TopologyCorrelation(
        primary_service="a",
        related_services=[{"service": "b", "relationship": "depends_on", "events": []}],
        topology_path=["a", "b"],
    )
    return CorrelationEngine().assemble_groups(groups, [tc], {}, None)


def test_first_seen_and_last_updated_go_by_instant():
    # a: 11:20Z to 11:40Z in +01:00 form; b: 11:30Z to 11:50Z in Z form.
    # By text, first would be b's 11:30Z and last a's 12:40+01:00 (11:40Z).
    groups = [
        _group("a", "2026-04-24T12:20:00+01:00", "2026-04-24T12:40:00+01:00"),
        _group("b", "2026-04-24T11:30:00Z", "2026-04-24T11:50:00Z"),
    ]
    [cg] = _topology_group(groups)
    assert (cg.first_seen, cg.last_updated) == (
        "2026-04-24T12:20:00+01:00", "2026-04-24T11:50:00Z")


def test_an_unparseable_signal_time_is_refused():
    groups = [
        _group("a", "not a time", "2026-04-24T11:40:00Z"),
        _group("b", "2026-04-24T11:30:00Z", "2026-04-24T11:50:00Z"),
    ]
    with pytest.raises(ValueError, match="signal timestamp"):
        _topology_group(groups)
