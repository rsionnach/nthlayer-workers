"""The session poll cursor advances by instant, not by text [opensrm-4epo].

Fixture provenance: the timestamp forms are the ones correlate's producers
write (see test_timestamps.py): ``+00:00`` from ``isoformat()``, ``Z`` from
core, other offsets from adapters. ``created_after`` is passed to core as the
stored cursor, so the cursor keeps the chosen event's own value.
"""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

from nthlayer_common.api_client import APIResult

from nthlayer_workers.correlate.worker import CorrelateSessionModule


def _assessment(aid, created_at):
    return {"id": aid, "created_at": created_at, "kind": "slo_status",
            "service": "svc", "data": {"status": "WARNING"}}


def _verdict(vid, created_at):
    return {"id": vid, "created_at": created_at, "type": "quality_breach", "service": "svc"}


async def _poll(cursor=None, assessments=(), verdicts=()):
    client = AsyncMock()
    client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=list(verdicts)))
    client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=list(assessments)))
    module = CorrelateSessionModule(client=client)
    module._cursor = cursor
    await module._poll_events()
    return module._cursor


async def test_mixed_offsets_pick_the_latest_instant_not_the_latest_text():
    # As text, "12:30:00+01:00" sorts after "12:00:00Z"; as an instant it is
    # 11:30 UTC, half an hour earlier.
    cursor = await _poll(assessments=[_assessment("a", "2026-04-24T12:30:00+01:00"),
                                      _assessment("b", "2026-04-24T12:00:00Z")])
    assert cursor == "2026-04-24T12:00:00Z"


async def test_a_datetime_timestamp_competes_with_strings():
    # Defensive: core serves created_at as a JSON string, so no datetime
    # arrives on this path today; parse_aware accepts one, and so must the
    # cursor, stored as text like every other cursor.
    cursor = await _poll(assessments=[_assessment("a", "2026-04-24T12:00:00+00:00"),
                                      _assessment("b", datetime(2026, 4, 24, 12, 5, tzinfo=UTC))])
    assert cursor == "2026-04-24T12:05:00+00:00"


async def test_an_unparseable_timestamp_is_passed_over():
    cursor = await _poll(assessments=[_assessment("a", None),
                                      _assessment("b", "2026-04-24T12:00:00Z"),
                                      _assessment("c", "not a time")])
    assert cursor == "2026-04-24T12:00:00Z"


async def test_the_cursor_never_moves_back():
    # Verdicts are filtered by core (created_after), which this double does
    # not do: an older one must still not pull the cursor back.
    cursor = await _poll(cursor="2026-04-24T13:00:00Z",
                         verdicts=[_verdict("v", "2026-04-24T12:00:00+00:00")])
    assert cursor == "2026-04-24T13:00:00Z"


async def test_no_parseable_timestamp_leaves_no_cursor():
    cursor = await _poll(assessments=[_assessment("a", "not a time")])
    assert cursor is None


async def test_an_unparseable_restored_cursor_is_replaced():
    # A corrupt cursor from component_state cannot be compared, so the first
    # event that parses takes its place.
    cursor = await _poll(cursor="garbage",
                         assessments=[_assessment("a", "2026-04-24T12:00:00Z")])
    assert cursor == "2026-04-24T12:00:00Z"
