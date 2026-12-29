"""correlate's shared timestamp parser [opensrm-c6sf].

Fixture provenance: the accepted forms are ISO 8601 as Python's
``datetime.fromisoformat`` reads it (3.11+, which accepts ``Z``), with and
without an offset, because that is
what correlate's producers write: measure and observe stamp
``datetime.now(UTC).isoformat()`` (``+00:00``), core returns ``Z``, and older
fixtures and adapters write no offset. Naive reads as UTC, as the three
parsers this replaced already did for snapshots and session windows.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from nthlayer_common.api_client import APIResult

from nthlayer_workers.correlate.session import SessionWindowManager
from nthlayer_workers.correlate.timestamps import parse_aware
from nthlayer_workers.correlate.types import EventType, SitRepEvent
from nthlayer_workers.correlate.worker import CorrelateSessionModule

NOON = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize("ts", [
    "2026-04-24T12:00:00+00:00",
    "2026-04-24T12:00:00Z",
    "2026-04-24T12:00:00",          # naive: read as UTC
    "2026-04-24T13:00:00+01:00",    # same instant, another offset
    NOON,
    NOON.replace(tzinfo=None),      # a naive datetime: read as UTC
])
def test_every_form_of_one_instant_parses_to_it(ts):
    parsed = parse_aware(ts)
    assert parsed == NOON
    assert parsed.tzinfo is not None


def test_an_offset_is_kept_not_rewritten_to_utc():
    parsed = parse_aware("2026-04-24T13:00:00+01:00")
    assert parsed.utcoffset() == timedelta(hours=1)


@pytest.mark.parametrize("ts", [None, "", "not a time", "2026-13-01T00:00:00", 1714000000, b"2026-04-24"])
def test_anything_else_is_none(ts):
    assert parse_aware(ts) is None


async def test_a_naive_cursor_filters_aware_assessments():
    """The session cursor and an assessment's created_at may come in different
    forms. Before the shared parser, the cursor filter compared a naive time
    with an aware one and raised TypeError, failing the whole cycle."""
    client = AsyncMock()
    client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
    older = {"id": "asm-old", "created_at": "2026-04-24T11:00:00+00:00", "kind": "slo_status",
             "service": "svc", "data": {"status": "WARNING"}}
    newer = {"id": "asm-new", "created_at": "2026-04-24T13:00:00Z", "kind": "slo_status",
             "service": "svc", "data": {"status": "WARNING"}}
    client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200,
                                                               data=[older, newer]))
    module = CorrelateSessionModule(client=client)
    await module.restore_state({"cursor": "2026-04-24T12:00:00", "windows": {}})  # naive

    events = await module._read_events()

    assert sorted({e.id for e in events}) == ["asm-new"]


async def test_an_aware_cursor_filters_naive_assessments():
    client = AsyncMock()
    client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
    older = {"id": "asm-old", "created_at": "2026-04-24T11:00:00", "kind": "slo_status",
             "service": "svc", "data": {"status": "WARNING"}}
    newer = {"id": "asm-new", "created_at": "2026-04-24T13:00:00", "kind": "slo_status",
             "service": "svc", "data": {"status": "WARNING"}}
    client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200,
                                                               data=[older, newer]))
    module = CorrelateSessionModule(client=client)
    await module.restore_state({"cursor": datetime(
        2026, 4, 24, 13, 0, tzinfo=timezone(timedelta(hours=1))).isoformat(), "windows": {}})

    events = await module._read_events()

    assert sorted({e.id for e in events}) == ["asm-new"]


def _session_event(timestamp, event_id):
    return SitRepEvent(id=event_id, timestamp=timestamp, source="assessment:slo_status",
                       type=EventType.ALERT, service="svc", environment="production",
                       severity=0.5, payload={})


def test_session_windows_read_every_form_as_one_clock():
    """Session windows use parse_aware too: a naive and a Z event join an aware
    one's window, ordered by instant (a naive parse here would raise
    comparing with the aware window times)."""
    manager = SessionWindowManager(gap_seconds=3600, max_duration_seconds=3600)
    manager.ingest(_session_event("2026-04-24T12:00:00+00:00", "aware"))
    manager.ingest(_session_event("2026-04-24T12:00:30", "naive"))
    manager.ingest(_session_event("2026-04-24T12:01:00Z", "zulu"))

    (window,) = manager.open_windows.values()
    assert [e.id for e in window.events] == ["aware", "naive", "zulu"]
    assert window.last_event_at == datetime(2026, 4, 24, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize("timestamp", ["not a time", 1714000000, None])
def test_session_refuses_an_unparseable_timestamp(timestamp):
    with pytest.raises(ValueError, match="unparseable event timestamp"):
        SessionWindowManager().ingest(_session_event(timestamp, "bad"))
