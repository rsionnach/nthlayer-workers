"""The session poll cursor advances by instant, not by text [opensrm-4epo].

Fixture provenance: the timestamp forms are the ones correlate's producers
write (see test_timestamps.py): ``+00:00`` from ``isoformat()``, ``Z`` from
core, other offsets from adapters.

The cursor stays ``late_seconds`` behind the latest event, because modules run
at the same time and a producer stamps ``created_at`` before it posts: a
verdict still being retried must not fall behind the cursor [opensrm-xko6].
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from nthlayer_common.api_client import APIResult, CoreAPIClient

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


def _behind(latest: str) -> str:
    """The cursor after ``latest`` was the latest event."""
    late = timedelta(seconds=CorrelateSessionModule.late_seconds)
    return (datetime.fromisoformat(latest) - late).isoformat()


async def test_mixed_offsets_pick_the_latest_instant_not_the_latest_text():
    # As text, "12:30:00+01:00" sorts after "12:00:00Z"; as an instant it is
    # 11:30 UTC, half an hour earlier.
    cursor = await _poll(assessments=[_assessment("a", "2026-04-24T12:30:00+01:00"),
                                      _assessment("b", "2026-04-24T12:00:00Z")])
    assert cursor == _behind("2026-04-24T12:00:00+00:00")


async def test_a_datetime_timestamp_competes_with_strings():
    # Defensive: core serves created_at as a JSON string, so no datetime
    # arrives on this path today; parse_aware accepts one, and so must the
    # cursor, stored as text like every other cursor.
    cursor = await _poll(assessments=[_assessment("a", "2026-04-24T12:00:00+00:00"),
                                      _assessment("b", datetime(2026, 4, 24, 12, 5, tzinfo=UTC))])
    assert cursor == _behind("2026-04-24T12:05:00+00:00")


async def test_an_unparseable_timestamp_is_passed_over():
    cursor = await _poll(assessments=[_assessment("a", None),
                                      _assessment("b", "2026-04-24T12:00:00Z"),
                                      _assessment("c", "not a time")])
    assert cursor == _behind("2026-04-24T12:00:00+00:00")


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
    assert cursor == _behind("2026-04-24T12:00:00+00:00")


class _Core:
    """Answers the two reads as core does: GET /verdicts with created_at >=
    created_after (store.query_verdicts), both newest first, one page of
    ``limit``. A row is there once a producer's POST has landed."""

    def __init__(self):
        self.rows: list[dict] = []
        self.snapshots: list[list[str]] = []  # each one's breach ids
        self.submit = AsyncMock(return_value=APIResult(ok=True, status_code=201))

    async def submit_assessment(self, envelope):
        result = await self.submit(envelope)
        self.snapshots.append(envelope["data"]["data"]["parent_ids"])
        return result

    async def get_manifest(self, service):
        return APIResult(ok=False, status_code=404, error="not_found")

    async def get_changes(self, **_):
        return APIResult(ok=True, status_code=200, data={"changes": [], "truncated": False})

    async def get_verdicts(self, *, verdict_type, limit, created_after=None):
        after = datetime.fromisoformat(created_after) if created_after else None
        return self._page(limit, lambda r: r.get("type") == verdict_type and (
            after is None or datetime.fromisoformat(r["created_at"]) >= after))

    async def get_assessments(self, *, kind, limit):
        return self._page(limit, lambda r: r.get("kind") == kind)

    def _page(self, limit, wanted):
        rows = sorted(filter(wanted, self.rows), key=lambda r: r["created_at"], reverse=True)
        return APIResult(ok=True, status_code=200, data=rows[:limit])


def _at(seconds: float) -> str:
    return (datetime(2026, 4, 24, 12, 0, tzinfo=UTC) + timedelta(seconds=seconds)).isoformat()


async def _ids(module) -> list[str]:
    return sorted(event.id for event in await module._poll_events())


async def test_a_breach_that_lands_after_a_later_event_was_polled_is_not_lost():
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows.append(_assessment("later", _at(10)))
    assert await _ids(module) == ["later"]
    core.rows.append(_verdict("breach", _at(5)))  # its first POST was refused
    assert await _ids(module) == ["breach"]


async def test_no_event_is_ingested_twice():
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows += [_verdict("v", _at(0)), _assessment("a", _at(0))]
    assert await _ids(module) == ["a", "v"]
    assert await _ids(module) == []
    core.rows.append(_assessment("b", _at(60)))
    assert await _ids(module) == ["b"]
    assert await _ids(module) == []


async def test_a_restart_neither_repeats_an_event_nor_loses_a_late_one():
    core = _Core()
    before = CorrelateSessionModule(client=core)
    core.rows += [_verdict("v", _at(0)), _assessment("a", _at(10))]
    await before._poll_events()

    after = CorrelateSessionModule(client=core)
    await after.restore_state(json.loads(json.dumps(await before.get_state())))
    core.rows.append(_verdict("late", _at(5)))
    assert await _ids(after) == ["late"]


async def test_a_state_saved_before_8_1_repeats_nothing_older_than_its_cursor():
    # That cursor was the latest event itself, with no ids kept.
    core = _Core()
    core.rows += [_verdict("old", _at(0)), _assessment("latest", _at(10))]
    module = CorrelateSessionModule(client=core)
    await module.restore_state({"cursor": _at(10), "windows": {}})
    assert await _ids(module) == []
    core.rows.append(_assessment("new", _at(20)))
    assert await _ids(module) == ["new"]


async def test_the_ids_kept_do_not_pile_up():
    core = _Core()
    module = CorrelateSessionModule(client=core)
    for minute in range(30):
        core.rows.append(_verdict(f"v{minute}", _at(60 * minute)))
        await module._poll_events()
    # The latest event and those up to 180 seconds behind it.
    assert sorted((await module.get_state())["seen"]) == ["v26", "v27", "v28", "v29"]


async def test_an_unusable_seen_map_is_read_as_empty():
    core = _Core()
    core.rows.append(_verdict("v", _at(0)))
    for seen in (None, ["v"], "v", {"v": None}, {"v": "not a time"}):
        module = CorrelateSessionModule(client=core)
        await module.restore_state({"cursor": _at(-60), "windows": {}, "seen": seen})
        assert await _ids(module) == ["v"]


@pytest.fixture
def no_llm(monkeypatch):
    """The snapshot's summary would call a model."""
    monkeypatch.setattr(
        "nthlayer_workers.correlate.summary.generate_summary", AsyncMock(return_value=None))


async def _restarted(module, core):
    after = CorrelateSessionModule(client=core)
    await after.restore_state(json.loads(json.dumps(await module.get_state())))
    return after


async def test_a_breach_whose_snapshot_core_did_not_take_is_sent_again(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows.append(_verdict("breach", _at(0)))
    core.submit.return_value = APIResult(ok=False, status_code=503, error="http_503")
    await module.process_cycle()
    core.submit.return_value = APIResult(ok=True, status_code=201)
    for _ in range(3):
        await module.process_cycle()
    assert core.snapshots == [["breach"], ["breach"]]  # refused, taken, then no more


async def test_a_breach_whose_snapshot_a_shutdown_cut_off_is_sent_after_the_restart(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows.append(_verdict("breach", _at(0)))
    core.submit.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await module.process_cycle()

    core.submit.side_effect = None
    after = await _restarted(module, core)
    await after.process_cycle()
    assert core.snapshots == [["breach"]]


async def test_a_restart_reads_an_open_window_s_events_again():
    # A window is saved without its events, so they must be read again for
    # its snapshot to hold them.
    core = _Core()
    now = datetime.now(UTC).isoformat()
    core.rows.append(_assessment("open", now))
    module = CorrelateSessionModule(client=core)
    await module.process_cycle()
    after = await _restarted(module, core)
    await after.process_cycle()
    (window,) = after._manager.open_windows.values()
    assert [event.id for event in window.events] == ["open"]


def test_the_overlap_outlasts_the_client_s_retries():
    # A producer's POST can be this late: every attempt timing out, with the
    # doubling waits between them (CoreAPIClient._request).
    client = CoreAPIClient(token="t")
    waits = sum(client.initial_backoff * 2**n for n in range(client.max_retries))
    assert CorrelateSessionModule.late_seconds > (client.max_retries + 1) * client.timeout + waits
