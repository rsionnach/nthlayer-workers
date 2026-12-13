"""correlate's one timestamp parser [opensrm-c6sf].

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

from nthlayer_workers.correlate.timestamps import parse_utc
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
    parsed = parse_utc(ts)
    assert parsed == NOON
    assert parsed.tzinfo is not None


def test_an_offset_is_kept_not_rewritten_to_utc():
    parsed = parse_utc("2026-04-24T13:00:00+01:00")
    assert parsed.utcoffset() == timedelta(hours=1)


@pytest.mark.parametrize("ts", [None, "", "not a time", "2026-13-01T00:00:00", 1714000000, b"2026-04-24"])
def test_anything_else_is_none(ts):
    assert parse_utc(ts) is None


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
    module._cursor = "2026-04-24T12:00:00"  # naive

    events = await module._poll_events()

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
    module._cursor = datetime(2026, 4, 24, 13, 0, tzinfo=timezone(timedelta(hours=1))).isoformat()

    events = await module._poll_events()

    assert sorted({e.id for e in events}) == ["asm-new"]
