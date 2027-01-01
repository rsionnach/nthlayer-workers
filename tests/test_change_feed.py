"""ChangeFeed: every new record once, whatever happens between two reads
[opensrm-iibu, opensrm-ace3]. Core is ``core_feed.FeedCore``, read through
common's own client."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from nthlayer_common.api_client import APIResult, CoreAPIClient, CoreAPIError
from structlog.testing import capture_logs

from nthlayer_workers import change_feed
from nthlayer_workers.change_feed import (
    FIRST_LIST_LIMIT,
    LATE_SECONDS,
    LIST_RETRY_SECONDS,
    MAX_LIST_SPAN_SECONDS,
    PATIENCE_SECONDS,
    QUALITY_BREACH,
    RESYNC_SECONDS,
    SHORT_LIST_SECONDS,
    SLO_STATUS,
    ChangeFeed,
    RecordType,
)
from tests.core_feed import FeedCore, Refused

TYPES = (QUALITY_BREACH, SLO_STATUS)


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


class _Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(change_feed, "time", clock)
    return clock


@pytest.fixture
def core() -> FeedCore:
    return FeedCore()


def _feed(core: FeedCore) -> ChangeFeed:
    return ChangeFeed(core.client(), TYPES, module="m")


async def _ids(feed: ChangeFeed, unfinished=()) -> list[str]:
    """One cycle: what it read, in order."""
    read = [record["id"] for _, record in await feed.read()]
    feed.settle(unfinished)
    return read


def _restarted(feed: ChangeFeed, core: FeedCore) -> ChangeFeed:
    after = _feed(core)
    after.restore(json.loads(json.dumps(feed.state())))
    return after


async def test_the_first_read_lists_and_the_next_follows(core):
    core.assessment("a", _ago(10))
    core.verdict("v", _ago(5))
    feed = _feed(core)
    assert await _ids(feed) == ["v", "a"]  # the types in the order named
    core.assessment("b", _ago(4))
    core.verdict("w", _ago(3))
    listed = core.count("/verdicts")
    assert await _ids(feed) == ["b", "w"]  # the order core stored them
    assert core.count("/verdicts") == listed
    assert await _ids(feed) == []


async def test_records_come_with_their_type(core):
    core.verdict("v", _ago(5))
    feed = _feed(core)
    ((listed, _),) = await feed.read()
    core.assessment("a", _ago(4))
    ((followed, record),) = await feed.read()
    assert (listed, followed) == (QUALITY_BREACH, SLO_STATUS)
    assert record == core.records["assessment", "a"]


@pytest.mark.parametrize("size", [101, 1001, 2500])
async def test_a_burst_is_read_whole(core, size):
    feed = _feed(core)
    await _ids(feed)
    for n in range(size):
        core.assessment(f"a{n}", _ago(1))
    assert await _ids(feed) == [f"a{n}" for n in range(size)]


async def test_a_long_backlog_is_read_over_several_reads(core, monkeypatch, clock):
    monkeypatch.setattr(change_feed, "MAX_ROWS_PER_READ", 5)
    feed = _feed(core)
    await _ids(feed)
    clock.now += RESYNC_SECONDS  # the list waits until the backlog is read
    for n in range(12):
        core.assessment(f"a{n}", _ago(1))
    reads = []
    for _ in range(3):
        reads.append((await _ids(feed), feed.up_to_date))
    assert reads == [([f"a{n}" for n in range(5)], False),
                     ([f"a{n}" for n in range(5, 10)], False),
                     (["a10", "a11"], True)]


async def test_a_record_stored_after_a_later_one_was_read_is_read(core):
    feed = _feed(core)
    core.assessment("later", _ago(1))
    await _ids(feed)
    core.verdict("late", _ago(7200))
    assert await _ids(feed) == ["late"]


async def test_records_of_other_types_are_passed_over(core):
    feed = _feed(core)
    await _ids(feed)
    core.verdict("other", _ago(1), "triage")
    core.assessment("snapshot", _ago(1), "correlation_snapshot")
    assert await _ids(feed) == []
    assert feed.state()["after"] == 2


async def test_a_row_whose_record_is_gone_is_passed_over(core):
    feed = _feed(core)
    await _ids(feed)
    core.verdict("gone", _ago(1))
    core.verdict("kept", _ago(1))
    del core.records["verdict", "gone"]
    with capture_logs() as logs:
        assert await _ids(feed) == ["kept"]
    assert [(e["count"], e["first"]) for e in logs if e["event"] == "feed_rows_without_record"] == [
        (1, [{"seq": 1, "kind": "verdict", "id": "gone"}])]


async def test_the_first_rows_without_a_record_are_named_and_all_are_counted(core):
    feed = _feed(core)
    await _ids(feed)
    for n in range(4):
        core.verdict(f"v{n}", _ago(1))
        core.assessment(f"a{n}", _ago(1))
    core.records = {key: r for key, r in core.records.items() if r["id"] == "a0"}
    with capture_logs() as logs:
        assert await _ids(feed) == ["a0"]
    ((count, first),) = [(e["count"], [(r["seq"], r["kind"], r["id"]) for r in e["first"]])
                         for e in logs if e["event"] == "feed_rows_without_record"]
    assert count == 7
    assert first == [(1, "verdict", "v0"), (3, "verdict", "v1"), (4, "assessment", "a1"),
                     (5, "verdict", "v2"), (6, "assessment", "a2")]


# -- first run ---------------------------------------------------------------


async def test_a_first_run_takes_the_newest_hundred_and_not_the_history(core):
    for n in range(150):
        core.verdict(f"v{n:03}", _ago(100_000 - n))
    feed = _feed(core)
    assert await _ids(feed) == [f"v{n:03}" for n in range(50, 150)]
    assert await _ids(_restarted(feed, core)) == []
    # An unfinished one is still read again, the oldest of them too.
    first = _feed(core)
    await _ids(first, unfinished={"v050"})
    assert await _ids(_restarted(first, core)) == ["v050"]


async def test_a_record_stored_while_the_first_lists_are_read_is_read_once(core):
    feed = _feed(core)
    list_newest = feed._newest

    async def newest(record_type, *args):
        records = await list_newest(record_type, *args)
        if record_type == QUALITY_BREACH:
            core.verdict("meanwhile", _ago(1))  # after its own list
            core.assessment("listed", _ago(1))  # before its own
        return records

    feed._newest = newest
    first = await _ids(feed)
    feed._newest = list_newest
    assert sorted(first + await _ids(feed) + await _ids(feed)) == ["listed", "meanwhile"]


# -- restarts ----------------------------------------------------------------


async def test_a_restart_repeats_nothing_and_loses_nothing(core):
    feed = _feed(core)
    core.verdict("before", _ago(10))
    await _ids(feed)
    core.verdict("followed", _ago(9))
    await _ids(feed)
    for n in range(1500):
        core.verdict(f"down{n}", _ago(8))
    after = _restarted(feed, core)
    assert await _ids(after) == [f"down{n}" for n in range(1500)]
    assert await _ids(_restarted(after, core)) == []


@pytest.mark.parametrize("read_by", ["list", "feed"])
@pytest.mark.parametrize("age", [5, 1500], ids=["new", "old"])
async def test_an_unfinished_record_is_read_again_after_a_restart(core, read_by, age):
    feed = _feed(core)
    if read_by == "feed":
        await _ids(feed)
    core.verdict("first", _ago(age + 1))
    core.verdict("open", _ago(age))
    core.verdict("last", _ago(1))
    assert await _ids(feed, unfinished={"open"}) == ["first", "open", "last"]
    assert await _ids(feed, unfinished={"open"}) == []
    after = _restarted(feed, core)
    assert await _ids(after, unfinished={"open"}) == ["open"]
    # And finished: no more.
    assert await _ids(after) == []
    assert await _ids(_restarted(after, core)) == []


async def test_what_was_read_but_not_settled_is_read_again_after_a_restart(core):
    feed = _feed(core)
    await _ids(feed)
    core.verdict("v", _ago(1))
    await feed.read()  # and the cycle fails: its state is not saved
    assert await _ids(_restarted(feed, core)) == ["v"]


async def test_the_ids_kept_do_not_pile_up(core, clock):
    feed = _feed(core)
    for minute in range(60):
        core.verdict(f"v{minute}", _ago(60 * (60 - minute)))
        await _ids(feed)
        clock.now += 60
    kept = feed.state()["types"]["verdict:quality_breach"]["read"]
    assert len(kept) <= (RESYNC_SECONDS + LATE_SECONDS) / 60 + 1


@pytest.mark.parametrize("state", [
    None, [], "text", {}, {"after": "7"}, {"after": True, "types": {}}, {"after": -1},
    {"after": 1, "types": []}, {"after": 1, "types": {"verdict:quality_breach": []}},
    {"after": 1, "types": {"verdict:quality_breach": {"read": ["v"], "list_from": 5}}},
])
async def test_a_state_that_does_not_read_as_one_costs_a_list(core, state):
    core.verdict("v", _ago(5))
    feed = _feed(core)
    feed.restore(state)
    assert await _ids(feed) == ["v"]
    core.verdict("w", _ago(4))
    assert await _ids(feed) == ["w"]


async def test_a_type_added_since_the_state_was_saved_is_read_from_the_start(core):
    core.assessment("a", _ago(6))
    core.verdict("v", _ago(5))
    before = ChangeFeed(core.client(), [QUALITY_BREACH], module="m")
    assert await _ids(before) == ["v"]
    assert await _ids(_restarted(before, core)) == ["a"]


# -- cursors saved before the feed -------------------------------------------


async def test_a_timestamp_cursor_is_taken_up(core):
    # More than the hundred that release read, and up to its own cursor.
    cursor = _ago(600)
    core.verdict("old", _ago(601))
    known = {f"known{n}": _ago(599 - n) for n in range(3)}
    for vid, at in known.items():
        core.verdict(vid, at)
    for n in range(300):
        core.verdict(f"v{n}", _ago(500 - n))
    core.assessment("a", _ago(700))
    feed = _feed(core)
    feed.start_from(QUALITY_BREACH, cursor, known)
    feed.start_from(SLO_STATUS, cursor)
    assert await _ids(feed) == [f"v{n}" for n in range(300)]
    assert await _ids(_restarted(feed, core)) == []


async def test_a_list_that_cannot_reach_its_start_says_so(core):
    for n in range(1001):
        core.verdict(f"v{n:04}", _ago(5000 - n))
    feed = _feed(core)
    feed.start_from(QUALITY_BREACH, _ago(6000))
    with capture_logs() as logs:
        assert len(await _ids(feed)) == 1000
    assert [(e["type"], e["following"]) for e in logs if e["event"] == "feed_list_truncated"] == [
        ("verdict:quality_breach", False)]
    feed = _feed(core)
    feed.start_from(QUALITY_BREACH, core.records["verdict", "v0001"]["created_at"])
    with capture_logs() as logs:
        assert len(await _ids(feed)) == 999
    assert [e for e in logs if e["event"] == "feed_list_truncated"] == []


# -- resync ------------------------------------------------------------------


async def test_a_record_the_feed_missed_is_found_by_the_resync(core, clock):
    feed = _feed(core)
    core.verdict("v", _ago(20))
    await _ids(feed)
    core.verdict("missed", _ago(10))
    core.lose_row("missed")
    core.verdict("w", _ago(5))
    assert await _ids(feed) == ["w"]
    clock.now += RESYNC_SECONDS - 1
    assert await _ids(feed) == []
    clock.now += 1
    assert await _ids(feed) == ["missed"]
    clock.now += RESYNC_SECONDS
    assert await _ids(feed) == []


async def test_a_restart_resyncs_at_once(core, clock):
    feed = _feed(core)
    core.verdict("v", _ago(20))
    await _ids(feed)
    core.verdict("missed", _ago(10))
    core.lose_row("missed")
    assert await _ids(_restarted(feed, core)) == ["missed"]


async def test_a_store_restored_and_written_past_the_cursor_loses_nothing(core, clock):
    # The feed alone cannot tell: its last_seq is above the cursor again.
    feed = _feed(core)
    await _ids(feed)
    for n in range(10):
        core.verdict(f"v{n}", _ago(100 - n))
    await _ids(feed)
    core.restore_backup(4)
    for n in range(9):
        core.verdict(f"new{n}", _ago(50 - n))
    assert await _ids(feed) == ["new6", "new7", "new8"]
    clock.now += RESYNC_SECONDS
    assert await _ids(feed) == [f"new{n}" for n in range(6)]


async def test_a_list_that_fails_is_made_again_from_where_it_was(core, clock):
    feed = _feed(core)
    core.verdict("v", _ago(MAX_LIST_SPAN_SECONDS - 200))
    await _ids(feed)
    core.verdict("missed", _ago(MAX_LIST_SPAN_SECONDS - 300))
    core.lose_row("missed")
    core.verdict("w", _ago(5))
    core.fail["quality_breach"] = 500
    clock.now += RESYNC_SECONDS
    assert await _ids(feed) == ["w"]
    del core.fail["quality_breach"]
    clock.now += LIST_RETRY_SECONDS - 1
    assert await _ids(feed) == []
    clock.now += 1
    assert await _ids(feed) == ["missed"]


async def test_a_list_that_always_fails_does_not_keep_every_id(core, clock):
    feed = _feed(core)
    core.verdict("first", _ago(90 * 60))
    await _ids(feed)
    core.fail["quality_breach"] = 500
    for minute in range(89, 0, -1):
        core.verdict(f"v{minute}", _ago(60 * minute))
        assert await _ids(feed) == [f"v{minute}"]
        clock.now += 60
    kept = feed.state()["types"]["verdict:quality_breach"]["read"]
    assert len(kept) <= MAX_LIST_SPAN_SECONDS / 60 + 1


async def test_a_clock_ahead_of_ours_does_not_move_the_resync_past_now(core, clock):
    feed = _feed(core)
    core.verdict("ahead", _ago(-86400))
    await _ids(feed)
    core.verdict("missed", _ago(1))
    core.lose_row("missed")
    clock.now += RESYNC_SECONDS
    assert await _ids(feed) == ["missed"]


async def test_a_record_whose_time_does_not_parse_is_read_once(core, clock):
    core.verdict("listed", "not a time")
    feed = _feed(core)
    assert await _ids(feed) == ["listed"]
    core.verdict("followed", "not a time")
    core.verdict("v", _ago(1))
    assert await _ids(feed) == ["followed", "v"]
    for _ in range(3):
        clock.now += RESYNC_SECONDS
        assert await _ids(feed) == []


# -- a cursor ahead of the feed (opensrm-ace3) -------------------------------


async def test_a_replaced_store_is_listed_and_then_followed(core):
    feed = _feed(core)
    await _ids(feed)
    for n in range(10):
        core.verdict(f"v{n}", _ago(100 - n))
    await _ids(feed)
    core.restore_backup(4)
    core.verdict("new", _ago(5))
    with capture_logs() as logs:
        assert await _ids(feed) == ["new"]
    (event,) = [e for e in logs if e["event"] == "feed_cursor_ahead"]
    assert (event["after"], event["last_seq"]) == (10, 5)
    core.verdict("next", _ago(4))
    assert await _ids(feed) == ["next"]
    assert feed.state()["after"] == 6


async def test_a_cursor_ahead_for_one_read_only_is_kept(core):
    # opensrm-ja4ai: a database error in core reads as an empty feed.
    feed = _feed(core)
    core.verdict("v", _ago(10))
    await _ids(feed)
    events = core._events
    calls = 0

    async def one_error(params):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"events": [], "next": int(params["after"]), "last_seq": 0}
        return await events(params)

    core._events = one_error
    core.verdict("w", _ago(5))
    listed = core.count("/verdicts")
    with capture_logs() as logs:
        assert await _ids(feed) == ["w"]
    assert [e for e in logs if e["event"] == "feed_cursor_ahead"] == []
    assert core.count("/verdicts") == listed


async def test_a_database_error_at_the_start_is_not_an_empty_feed(core):
    core.verdict("v", _ago(10))
    events = core._events

    async def last_seq_is_0(params):
        return {**await events(params), "last_seq": 0}

    core._events = last_seq_is_0
    feed = _feed(core)
    assert await _ids(feed) == ["v"]
    assert feed.state()["after"] is None  # not 0, which would replay it all
    core._events = events
    assert await _ids(feed) == []
    assert feed.state()["after"] == 1


# -- failures ----------------------------------------------------------------


@pytest.mark.parametrize("status", [0, 401, 403, 408, 429, 500, 503])
async def test_a_core_that_does_not_answer_costs_nothing(core, status):
    feed = _feed(core)
    await _ids(feed)
    for n in range(1500):
        core.verdict(f"v{n}", _ago(9))
    core.fail["/events"] = status
    listed, asked = core.count("/verdicts"), core.count("/events")
    with capture_logs() as logs:
        for _ in range(3):
            assert await _ids(feed) == []
            assert not feed.up_to_date
    assert core.count("/events") == asked + 3
    assert len([e for e in logs if e["event"] == "feed_read_failed"]) == 1
    assert core.count("/verdicts") == listed
    del core.fail["/events"]
    assert len(await _ids(feed)) == 1500
    assert feed.up_to_date


async def test_a_read_that_raises_costs_nothing(core, monkeypatch):
    feed = _feed(core)
    await _ids(feed)
    core.verdict("v", _ago(9))
    events = core._events

    async def damaged(params):
        raise httpx.DecodingError("damaged body")  # the client lets it through

    core._events = damaged
    first = _feed(core)
    for reader, listed in (feed, []), (first, ["v"]):  # following, and at its first read
        with capture_logs() as logs:
            assert await _ids(reader) == listed
        assert [(e["event"], e["status_code"]) for e in logs] == [("feed_read_failed", 0)]
        assert reader.up_to_date == bool(listed)
    core._events = events
    assert await _ids(feed) == ["v"]
    assert await _ids(first) == []


async def test_a_list_that_raises_is_made_again(core, clock):
    core.verdict("v", _ago(9))
    core.assessment("a", _ago(8))
    feed = _feed(core)
    get_verdicts = feed._client.get_verdicts

    async def damaged(**_params):
        raise httpx.DecodingError("damaged body")  # the client lets it through

    feed._client.get_verdicts = damaged
    assert await _ids(feed) == ["a"]
    feed._client.get_verdicts = get_verdicts
    assert await _ids(feed) == ["v"]


@pytest.mark.parametrize("method", ["get_events", "get_verdicts", "get_assessments"])
async def test_a_connection_core_closed_does_not_fail_the_next_request(core, monkeypatch, method):
    core.verdict("v", _ago(9))
    core.assessment("a", _ago(8))
    feed = _feed(core)
    real, calls = getattr(feed._client, method), []

    async def closed_once(**params):
        calls.append(params)
        if len(calls) == 1:
            raise httpx.ReadError("")
        return await real(**params)

    monkeypatch.setattr(feed._client, method, closed_once)
    assert await _ids(feed) == ["v", "a"]
    assert feed.state()["after"] == 2


async def test_a_shortened_list_that_fails_as_well_passes_nothing_over(core, clock):
    core.serves_records = False
    core.verdict("v", _ago(3 * SHORT_LIST_SECONDS))
    core.fail["/verdicts"] = 500
    feed = _feed(core)
    for _ in range(3):
        assert await _ids(feed) == []
        clock.now += SHORT_LIST_SECONDS
    core.fail.clear()
    assert await _ids(feed) == ["v"]


@pytest.mark.parametrize("status", [0, 429, 503])
async def test_an_outage_does_not_shorten_a_list(core, clock, status):
    core.serves_records = False
    feed = _feed(core)
    await _ids(feed)
    core.fail["/verdicts"] = 500  # a moment of this before it says nothing
    await _ids(feed)
    core.fail["/verdicts"] = status
    core.verdict("v", _ago(2 * SHORT_LIST_SECONDS))
    core.verdict("w", _ago(9))
    for _ in range(3):
        clock.now += SHORT_LIST_SECONDS
        assert await _ids(feed) == []
    asked = core.count("/verdicts")
    core.fail["/verdicts"] = 500
    assert await _ids(feed) == []
    assert core.count("/verdicts") == asked + 1  # the wait begins only now
    core.fail.clear()
    assert await _ids(feed) == ["v", "w"]


async def test_a_late_record_still_open_does_not_bring_old_ones_back(core, clock):
    feed = _feed(core)
    core.verdict("old", _ago(5000))
    core.verdict("v", _ago(1000))
    assert set(await _ids(feed)) == {"old", "v"}
    assert await _ids(feed) == []  # past their rows, "old" is forgotten
    core.verdict("late", _ago(6000))
    core.verdict("new", _ago(5))
    clock.now += RESYNC_SECONDS
    assert set(await _ids(feed, {"late"})) == {"late", "new"}
    clock.now += RESYNC_SECONDS
    assert await _ids(feed, {"late"}) == []


async def test_only_the_kinds_of_its_types_are_asked_for(core):
    feed = ChangeFeed(core.client(), (SLO_STATUS,), module="m")
    await _ids(feed)
    await _ids(feed)
    path, params = core.requests[-1]
    assert (path, params["kinds"]) == ("/events", "assessment")


async def test_what_is_no_record_in_a_list_is_passed_over(core):
    core.verdict("v", _ago(9))
    feed = _feed(core)
    get_verdicts = feed._client.get_verdicts

    async def with_others(**params):
        result = await get_verdicts(**params)
        return replace(result, data=[None, "text", {}, *result.data])

    feed._client.get_verdicts = with_others
    assert await _ids(feed) == ["v"]


async def test_the_pages_read_before_a_failure_are_kept(core):
    feed = _feed(core)
    await _ids(feed)
    for n in range(1500):
        core.verdict(f"v{n}", _ago(9))
    events = core._events

    async def second_fails(params):
        if int(params["after"]) >= 1000:
            raise httpx.DecodingError("damaged body")  # the client lets it through
        return await events(params)

    core._events = second_fails
    assert await _ids(feed) == [f"v{n}" for n in range(1000)]
    core._events = events
    assert await _ids(feed) == [f"v{n}" for n in range(1000, 1500)]


async def test_a_core_that_does_not_answer_the_first_read_is_asked_again(core):
    core.verdict("v", _ago(9))
    down = ["/events", "/verdicts", "/assessments"]
    core.fail.update(dict.fromkeys(down, 503))
    feed = _feed(core)
    assert await _ids(feed) == []
    assert not feed.up_to_date
    core.fail.clear()
    assert await _ids(feed) == ["v"]
    assert feed.up_to_date


def _hold_back_a_page(core, rid: str) -> None:
    """Core answers 500 to any page with this record's row, as 5.7.0 does for
    one nested too deep to send, which its POST takes."""
    seq = next(row["seq"] for row in core.rows if row["id"] == rid)
    events = core._events

    async def answer(params):
        page = await events(params)
        if any(row["seq"] == seq for row in page["events"]):
            raise Refused(500)
        return page

    core._events = answer


async def test_a_page_core_can_never_send_holds_nothing_back_for_long(core, clock):
    feed = _feed(core)
    await _ids(feed)
    core.assessment("deep", _ago(9), "topology_drift")
    _hold_back_a_page(core, "deep")
    core.verdict("v", _ago(8))
    assert await _ids(feed) == []
    clock.now += PATIENCE_SECONDS - 1
    assert await _ids(feed) == []
    assert not feed.up_to_date
    clock.now += 1
    with capture_logs() as logs:
        assert await _ids(feed) == ["v"]
        assert feed.up_to_date
        core.verdict("w", _ago(7))
        assert await _ids(feed) == ["w"]
    assert _events_logged(logs) == ["feed_cursor_given_up", "feed_followed"]
    for n in range(1500):
        core.verdict(f"b{n}", _ago(5))
    assert len(await _ids(feed)) == 1500  # it is followed again, from past that page
    assert await _ids(_restarted(feed, core)) == []


async def test_a_feed_that_always_fails_is_listed_in_its_place(core, clock):
    feed = _feed(core)
    await _ids(feed)
    core.fail["/events"] = 500
    core.verdict("v", _ago(9))
    assert await _ids(feed) == []
    clock.now += PATIENCE_SECONDS
    assert await _ids(feed) == ["v"]
    for n in range(3):
        core.verdict(f"w{n}", _ago(8 - n))
        assert await _ids(feed) == [f"w{n}"]
        assert feed.up_to_date
    core.fail.clear()
    assert await _ids(feed) == []
    assert feed.state()["after"] == 4


async def test_a_core_that_is_down_keeps_its_place_in_the_feed(core, clock):
    feed = _feed(core)
    await _ids(feed)
    down = dict.fromkeys(["/events", "/verdicts", "/assessments"], 503)
    core.fail.update(down)
    for _ in range(13):
        assert await _ids(feed) == []
        assert not feed.up_to_date
        clock.now += PATIENCE_SECONDS / 3
    assert core.count("/verdicts") == 1 + 4  # once each time that long has passed
    clock.now += 2 * MAX_LIST_SPAN_SECONDS
    assert await _ids(feed) == []
    core.fail.clear()
    for n in range(1500):
        core.verdict(f"v{n}", _ago(5))
    assert len(await _ids(feed)) == 1500


async def test_failures_with_a_good_read_between_are_not_one_long_one(core, clock):
    feed = _feed(core)
    await _ids(feed)
    listed = core.count("/verdicts")
    for _ in range(3):
        core.fail["/events"] = 500
        assert await _ids(feed) == []
        core.fail.clear()
        assert await _ids(feed) == []
        clock.now += PATIENCE_SECONDS
    assert core.count("/verdicts") == listed


@pytest.mark.parametrize("refused, listed, left", [("slo_status", "v", "a"), ("/verdicts", "a", "v")])
async def test_one_type_that_cannot_be_listed_does_not_hold_back_the_other(
        core, clock, refused, listed, left):
    feed = _feed(core)
    await _ids(feed)
    core.fail.update({"/events": 500, refused: 500})
    core.verdict("v", _ago(9))
    core.assessment("a", _ago(8))
    assert await _ids(feed) == []
    clock.now += PATIENCE_SECONDS
    assert await _ids(feed) == [listed]
    assert feed.up_to_date
    core.fail.clear()
    assert await _ids(feed) == [left]


async def test_an_end_of_feed_of_zero_is_not_taken_when_the_first_row_failed(core):
    # opensrm-ja4ai: following from it would return all of core's records as new.
    for n in range(400):
        core.verdict(f"v{n}", _ago(3600 * 24 * 30))
    events, answers = core._events, [None, 0]

    async def trouble(params):
        if not answers:
            return await events(params)
        last_seq = answers.pop(0)
        if last_seq is None:
            raise Refused(500)
        return {**await events(params), "last_seq": last_seq}

    core._events = trouble
    feed = _feed(core)
    assert len(await _ids(feed)) == 100
    assert await _ids(feed) == []
    assert feed.state()["after"] == 400


async def test_a_feed_that_moves_on_between_failures_is_not_given_up(core, clock):
    feed = _feed(core)
    await _ids(feed)
    for n in range(12_000):
        core.assessment(f"a{n}", _ago(9))
    events, calls = core._events, []

    async def every_fourth(params):
        calls.append(params)
        if len(calls) % 4 == 0:
            raise Refused(500)
        return await events(params)

    core._events = every_fourth
    read = []
    for _ in range(6):
        read += await _ids(feed)
        clock.now += PATIENCE_SECONDS / 2
    assert len(read) == 12_000


async def test_what_is_kept_stays_small_while_the_feed_and_a_list_fail(core, clock):
    feed = _feed(core)
    await _ids(feed)
    core.fail.update({"/events": 500, "/verdicts": 500})
    for n in range(300):
        core.assessment(f"a{n}", _ago(9000 - 30 * n))
        await _ids(feed)
        clock.now += PATIENCE_SECONDS
    assert len(feed.state()["types"][str(SLO_STATUS)]["read"]) < 10


async def test_a_wrong_last_seq_for_one_read_with_rows_waiting_loses_none(core):
    # opensrm-ja4ai: a database error in core reads as last_seq 0.
    feed = _feed(core)
    await _ids(feed)
    for n in range(1500):
        core.assessment(f"a{n}", _ago(9))
    events, calls = core._events, []

    async def once(params):
        calls.append(params)
        page = await events(params)
        return {**page, "last_seq": 0} if len(calls) == 1 else page

    core._events = once
    assert len(await _ids(feed)) == 1500


async def test_a_page_core_answers_wrongly_is_logged_though_the_next_is_right(core):
    feed = _feed(core)
    await _ids(feed)
    events = core._events

    async def wrong(params):
        return ["no page"] if int(params["after"]) else await events(params)

    core.verdict("v", _ago(9))
    await _ids(feed)
    core._events = wrong
    with capture_logs() as logs:
        for _ in range(3):
            await _ids(feed)
    assert _events_logged(logs).count("feed_not_served") == 1


async def test_a_list_that_fails_for_a_moment_is_waited_for(core, clock):
    # Following would pass the records of the type that was not listed.
    core.verdict("v", _ago(9))
    core.assessment("a", _ago(8))
    core.fail["slo_status"] = 500
    feed = _feed(core)
    assert await _ids(feed) == ["v"]
    assert feed.up_to_date
    core.verdict("w", _ago(7))
    clock.now += PATIENCE_SECONDS - 1
    assert await _ids(feed) == ["w"]
    del core.fail["slo_status"]
    clock.now += 1
    assert await _ids(feed) == ["a"]
    assert feed.state()["after"] == 3


@pytest.mark.parametrize("start", ["first", "upgraded", "replaced", "given_up"])
async def test_a_type_core_can_never_list_is_followed_all_the_same(core, clock, start):
    for n in range(9):
        core.verdict(f"other{n}", _ago(2000), "autonomy_change")
    core.assessment("nan", _ago(1000))
    feed = _feed(core)
    if start in ("replaced", "given_up"):
        await _ids(feed)
    core.unsendable.add("nan")
    if start == "upgraded":
        feed.start_from(SLO_STATUS, _ago(500))
    elif start == "replaced":
        core.restore_backup(0)
        core.assessment("nan", _ago(1000))
    elif start == "given_up":
        core.fail["/events"] = 500
        for _ in range(int(MAX_LIST_SPAN_SECONDS / PATIENCE_SECONDS) + 1):
            await _ids(feed)
            clock.now += PATIENCE_SECONDS
        core.fail.clear()
        assert feed.state()["after"] is None
    read = []
    for n in range(8):  # the first ones while it waits for the list
        core.assessment(f"a{n}", _ago(9 - n))
        core.verdict(f"v{n}", _ago(9 - n))
        read += await _ids(feed)
        clock.now += PATIENCE_SECONDS / 3
    # What was there before the first read has only the list.
    assert sorted(read) == sorted(f"{x}{n}" for x in "av" for n in range(8) if (x, n) != ("a", 0))
    assert feed.state()["after"] == core.last_seq
    core.unsendable.clear()
    clock.now += RESYNC_SECONDS
    assert "a0" in await _ids(feed)
    assert await _ids(feed) == []


async def test_the_wait_for_a_list_starts_where_it_began_though_the_feed_fails_too(core, clock):
    core.fail["slo_status"] = 500
    core.verdict("v", _ago(9))
    feed = _feed(core)
    assert await _ids(feed) == ["v"]
    core.assessment("a", _ago(8))
    core.fail["/events"] = 500
    clock.now += PATIENCE_SECONDS
    assert await _ids(feed) == []
    del core.fail["/events"]
    assert await _ids(feed) == []
    assert await _ids(feed) == ["a"]


async def test_what_was_listed_during_the_wait_does_not_come_again_from_the_feed(core, clock):
    core.fail["slo_status"] = 500
    feed = _feed(core)
    core.verdict("v", _ago(1000))
    await _ids(feed)
    core.verdict("late", _ago(900))
    assert await _ids(feed) == ["late"]
    core.verdict("new", _ago(5))  # so far ahead that no list reaches the late one
    assert await _ids(feed) == ["new"]
    clock.now += PATIENCE_SECONDS
    assert await _ids(feed) == []
    assert feed.state()["after"] == 1
    assert await _ids(feed) == []
    assert feed.state()["after"] == 3


async def test_what_is_unfinished_comes_again_though_the_cursor_was_given_up(core, clock):
    feed = _feed(core)
    await _ids(feed)
    core.verdict("open", _ago(9))
    await _ids(feed, ["open"])
    core.fail["/events"] = 500
    await _ids(feed, ["open"])
    clock.now += PATIENCE_SECONDS
    await _ids(feed, ["open"])
    assert feed.state()["after"] is None
    core.fail.clear()
    assert await _ids(_restarted(feed, core)) == ["open"]


@pytest.mark.parametrize("early, kept", [(1, True), (0, False)])
async def test_a_cursor_whose_feed_and_list_both_fail_is_kept_an_hour(core, clock, early, kept):
    feed = _feed(core)
    await _ids(feed)
    core.fail.update({"/events": 500, "slo_status": 500})
    core.assessment("a", _ago(9))
    await _ids(feed)
    clock.now += MAX_LIST_SPAN_SECONDS - early
    await _ids(feed)
    assert (feed.state()["after"] is not None) == kept


@pytest.mark.parametrize("early, kept", [(1, True), (0, False)])
async def test_where_a_wait_for_a_list_began_is_kept_an_hour(core, clock, early, kept):
    core.fail["slo_status"] = 500
    feed = _feed(core)
    await _ids(feed)
    core.assessment("a", _ago(9))
    core.fail["/events"] = 500
    clock.now += MAX_LIST_SPAN_SECONDS - early
    await _ids(feed)
    del core.fail["/events"]
    read = []
    for _ in range(3):
        read += await _ids(feed)
        clock.now += PATIENCE_SECONDS
    assert read == (["a"] if kept else [])


@pytest.fixture
def new_york(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_time_with_no_zone_is_utc_wherever_the_worker_runs(new_york):
    assert change_feed.instant("2026-07-01T12:00:00") == datetime(2026, 7, 1, 12, tzinfo=UTC)


async def test_a_wait_for_a_list_ends_however_long_the_interval(core, clock):
    core.fail["slo_status"] = 500
    feed = _feed(core)
    await _ids(feed)
    core.assessment("a", _ago(8))
    clock.now += 2 * MAX_LIST_SPAN_SECONDS
    await _ids(feed)
    assert await _ids(feed) == ["a"]


async def test_what_is_kept_stays_small_while_it_waits_for_a_list_and_the_feed(core, clock):
    core.fail["slo_status"] = 500
    feed = _feed(core)
    await _ids(feed)
    core.fail["/events"] = 500
    for n in range(300):
        core.verdict(f"v{n}", _ago(9000 - 30 * n))
        await _ids(feed)
        clock.now += PATIENCE_SECONDS
    assert len(feed.state()["types"][str(QUALITY_BREACH)]["read"]) < 10


async def test_an_outage_with_a_type_core_cannot_list_loses_nothing(core, clock):
    feed = _feed(core)
    await _ids(feed)
    core.assessment("nan", _ago(1000))
    core.unsendable.add("nan")
    await _ids(feed)
    core.fail["/events"] = 500
    read = []
    for n in range(20):
        core.assessment(f"a{n}", _ago(100 - n))
        core.verdict(f"v{n}", _ago(100 - n))
        read += await _ids(feed)
        clock.now += PATIENCE_SECONDS
    assert read == [f"v{n}" for n in range(20)]
    core.fail.clear()
    assert await _ids(feed) == [f"a{n}" for n in range(20)]


async def test_an_old_verdict_core_cannot_send_does_not_fail_the_lists_after_it(core):
    core.serves_records = False
    core.verdict("nan", _ago(3601))
    core.unsendable.add("nan")
    feed = _feed(core)
    feed.start_from(QUALITY_BREACH, _ago(3600))
    # Later than its text looks.
    five_minutes_ago = datetime.now(UTC) - timedelta(minutes=5)
    core.verdict("behind", five_minutes_ago.astimezone(timezone(timedelta(hours=-12))).isoformat())
    assert await _ids(feed) == ["behind"]


# A first list of assessments is as short already.
@pytest.mark.parametrize("kind, known", [("verdict", True), ("verdict", False), ("assessment", True)])
async def test_a_type_an_old_core_cannot_list_is_read_again_in_a_while(core, clock, kind, known):
    core.serves_records = False
    store = getattr(core, kind)
    store("history", _ago(10 * 86400))
    feed = _feed(core)
    if known:
        assert await _ids(feed) == ["history"]
    store("nan", _ago(SHORT_LIST_SECONDS + 100))
    core.unsendable.add("nan")
    # An assessment list has no start: it is short enough once 100 came after,
    # of whatever age.
    early, age = (100, 50) if kind == "assessment" else (1, -60)
    for n in range(early):
        store(f"early{n}", _ago(SHORT_LIST_SECONDS + age))
    assert await _ids(feed) == []
    clock.now += SHORT_LIST_SECONDS - 1
    assert await _ids(feed) == []
    clock.now += 1
    with capture_logs() as logs:
        assert "early0" in await _ids(feed)
        for n in range(3):
            store(f"late{n}", _ago(9 - n))
            assert await _ids(feed) == [f"late{n}"]
    assert [e["type"] for e in logs if e["event"] == "feed_list_shortened"] == [
        str(QUALITY_BREACH if kind == "verdict" else SLO_STATUS)]
    core.unsendable.clear()
    assert "history" not in await _ids(feed)
    core.unsendable.add("late2")  # another, later: the wait begins again
    lists = core.count(f"/{kind}s")
    assert await _ids(feed) == []
    assert core.count(f"/{kind}s") == lists + 1


async def test_a_list_is_not_shortened_while_the_feed_leads_to_its_records(core, clock):
    feed = _feed(core)
    await _ids(feed)
    core.verdict("nan", _ago(SHORT_LIST_SECONDS + 100))
    core.unsendable.add("nan")
    for _ in range(4):
        clock.now += SHORT_LIST_SECONDS
        with capture_logs() as logs:
            await _ids(feed)
        assert "feed_list_shortened" not in _events_logged(logs)


async def test_a_list_from_a_cycle_that_did_not_settle_is_not_the_last_one(core):
    feed = _feed(core)
    core.fail["/events"] = 500
    await feed.read()  # both listed, and no settle
    core.fail = {"slo_status": 500}
    await feed.read()
    feed.settle()
    assert feed.state()["after"] is None


# -- a core that cannot serve the feed ---------------------------------------


@pytest.mark.parametrize("old", ["no_records", "no_route"])
async def test_an_old_core_is_listed_at_every_read(core, old):
    if old == "no_records":
        core.serves_records = False
    else:
        core.fail["/events"] = 404
    core.verdict("v", _ago(9))
    feed = _feed(core)
    with capture_logs() as logs:
        assert await _ids(feed) == ["v"]
        core.verdict("w", _ago(8))
        assert await _ids(feed) == ["w"]
        after = _restarted(feed, core)
        core.assessment("a", _ago(7))
        assert await _ids(after) == ["a"]
    assert feed.up_to_date
    assert [e["event"] for e in logs].count("feed_not_served") == 2  # once per process

    core.serves_records = True  # core is upgraded
    core.fail.clear()
    assert await _ids(after) == []
    for n in range(1500):
        core.verdict(f"b{n}", _ago(5))
    assert len(await _ids(after)) == 1500


async def test_a_core_rolled_back_for_a_while_repeats_nothing(core, clock):
    feed = _feed(core)
    await _ids(feed)
    core.verdict("v", _ago(4000))
    await _ids(feed)
    core.serves_records = False
    core.verdict("w", _ago(3000))
    assert await _ids(feed) == ["w"]
    core.verdict("x", _ago(5))  # forgets w's id: it is long before this one
    assert await _ids(feed) == ["x"]
    core.serves_records = True
    clock.now += RESYNC_SECONDS
    assert await _ids(feed) == []
    core.verdict("y", _ago(4))
    assert await _ids(feed) == ["y"]


# -- unfinished records, odd times and ids, and what is logged ---------------


def _events_logged(logs) -> list[str]:
    return [e["event"] for e in logs]


@pytest.mark.parametrize("first, second", [("v", "a"), ("a", "v")])
async def test_a_restart_reads_on_from_the_oldest_unfinished_record(core, first, second):
    # The list alone cannot: a page of it is shorter than what came after.
    feed = _feed(core)
    await _ids(feed)
    store = {"v": core.verdict, "a": core.assessment}
    store[first](first, _ago(20))
    core.verdict("between", _ago(19))
    store[second](second, _ago(18))
    unfinished = [first, second]
    await _ids(feed, unfinished)
    for n in range(1100):
        core.verdict(f"v{n}", _ago(5))
        core.assessment(f"a{n}", _ago(5))
    await _ids(feed, unfinished)
    assert await _ids(_restarted(feed, core)) == [first, second]
    await _ids(feed, [second])
    assert await _ids(_restarted(feed, core)) == [second]


async def test_an_unfinished_record_with_no_time_is_read_again_from_its_row(core):
    feed = _feed(core)
    await _ids(feed)
    core.verdict("bad", "not a time")
    core.verdict("v", _ago(1))
    await _ids(feed, ["bad"])
    assert await _ids(_restarted(feed, core)) == ["bad"]


@pytest.mark.parametrize("oldest_first", [True, False])
async def test_every_unfinished_record_holds_the_list_of_an_old_core(core, oldest_first):
    core.serves_records = False
    feed = _feed(core)
    await _ids(feed)
    unfinished = []
    for age in [300, 200, 250] if oldest_first else [200, 250, 300]:
        core.verdict(f"v{age}", _ago(age))
        unfinished.append(f"v{age}")
        await _ids(feed, unfinished)
    core.verdict("bad", "not a time")
    core.verdict("latest", _ago(1))
    for _ in range(2):
        await _ids(feed, [*unfinished, "bad"])
    assert await _ids(_restarted(feed, core)) == ["v300", "v250", "v200"]


async def test_an_old_core_s_ids_do_not_pile_up_and_a_failed_list_keeps_its_place(core):
    core.serves_records = False
    core.verdict("v0", _ago(1000))
    core.assessment("a0", _ago(1000))
    feed = _feed(core)
    await _ids(feed)
    core.verdict("v1", _ago(1))
    core.assessment("a1", _ago(1))
    await _ids(feed)
    types = feed.state()["types"]
    assert [list(types[name]["read"]) for name in types] == [["v1"], ["a1"]]
    # Nothing but its list can find what it missed, however long it fails.
    feed = _feed(core)
    feed.start_from(QUALITY_BREACH, _ago(8000))
    core.verdict("missed", _ago(7000))
    core.fail["quality_breach"] = 503
    assert await _ids(feed) == ["a0", "a1"]
    del core.fail["quality_breach"]
    assert await _ids(feed) == ["missed", "v0", "v1"]


async def test_a_late_record_of_one_type_is_read_whatever_the_others_did(core):
    core.serves_records = False
    core.assessment("a", _ago(900))
    feed = _feed(core)
    await _ids(feed)
    core.verdict("v", _ago(1))
    await _ids(feed)
    core.assessment("late", _ago(800))
    assert await _ids(feed) == ["late"]


@pytest.mark.parametrize("there_before", [0, 1, 99])
async def test_an_old_core_s_burst_after_a_first_run_is_read_to_a_whole_page(core, there_before):
    core.serves_records = False
    for n in range(there_before):
        core.verdict(f"old{n}", _ago(9000 + n))
    feed = _feed(core)
    assert len(await _ids(feed)) == there_before
    for n in range(500):
        core.verdict(f"v{n:03}", _ago(500 - n))
    assert await _ids(feed) == [f"v{n:03}" for n in range(500)]


@pytest.mark.parametrize("restart", [False, True])
async def test_an_old_record_stored_between_the_follow_and_the_list_is_read_once(core, clock, restart):
    feed = _feed(core)
    core.verdict("v", _ago(1000))
    await _ids(feed)
    lists = core._list

    def store_first(kind, *args):
        core._list = lists
        core.verdict("raced", _ago(300))
        core.verdict("newer", _ago(1))
        return lists(kind, *args)

    core._list = store_first
    clock.now += RESYNC_SECONDS
    assert await _ids(feed) == ["raced", "newer"]
    reader = _restarted(feed, core) if restart else feed
    core.fail["/events"] = 503
    assert await _ids(reader) == []
    del core.fail["/events"]
    assert await _ids(reader) == []
    assert await _ids(reader) == []
    assert list(reader.state()["types"]["verdict:quality_breach"]["read"]) == ["newer"]


async def test_a_record_first_seen_by_a_list_is_known_by_its_row_too(core, clock):
    # Stored between the feed read and the list; an older unfinished record of
    # another type then has the row read again, long after the list forgot it.
    feed = _feed(core)
    await _ids(feed)
    core.assessment("open", _ago(3000))
    lists = core._list

    def store_first(kind, *args):
        if kind == "verdict" and ("verdict", "raced") not in core.records:
            core.verdict("raced", _ago(400))
        return lists(kind, *args)

    core._list = store_first
    clock.now += RESYNC_SECONDS
    assert await _ids(feed, ["open"]) == ["open", "raced"]
    core.verdict("latest", _ago(1))
    clock.now += RESYNC_SECONDS
    assert await _ids(feed, ["open"]) == ["latest"]
    assert await _ids(_restarted(feed, core)) == ["open"]


async def test_records_whose_times_do_not_parse_among_others(core, clock):
    for n in range(100):
        core.verdict(f"bad{n}", f"not a time {n}")
    core.assessment("a", _ago(5))
    core.assessment("bad-a", "not a time")
    core.assessment("zoned", (datetime.now(UTC) - timedelta(seconds=6)).astimezone(
        timezone(timedelta(hours=-5))).isoformat())
    feed = _feed(core)
    read = await _ids(feed)
    assert (len(read), read[-3:]) == (103, ["zoned", "a", "bad-a"])
    core.assessment("bad", "not a time")
    core.verdict("v", _ago(3))
    assert await _ids(feed) == ["bad", "v"]
    for n in range(1000):
        core.verdict(f"more{n}", f"not a time, {n}")
    core.verdict("w", _ago(2))
    clock.now += RESYNC_SECONDS
    assert len(await _ids(feed)) == 1001
    assert await _ids(feed) == []


# Go's zero time, and the last there is. Core checks only that created_at is text.
@pytest.mark.parametrize("at", ["0001-01-01T00:00:00Z", "0001-01-01T00:00:00.000002Z",
                                "0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"])
@pytest.mark.parametrize("serves", [True, False], ids=["followed", "listed"])
async def test_a_time_at_the_edge_of_the_calendar_costs_nothing(core, clock, at, serves):
    core.serves_records = serves
    feed = _feed(core)
    core.verdict("a", _ago(9))
    await _ids(feed)
    core.assessment("edge", at)  # the only one of its type
    read = await _ids(feed, ["edge"])
    core.verdict("b", _ago(8))
    clock.now += RESYNC_SECONDS
    assert await _ids(feed, ["edge"]) == ["b"]
    assert await _ids(_restarted(feed, core)) == read
    if serves:
        assert read == ["edge"]


async def test_a_first_page_of_zero_times_costs_nothing(core):
    for n in range(100):
        core.verdict(f"v{n}", "0001-01-01T00:00:00Z")
    feed = _feed(core)
    assert len(await _ids(feed)) == 100
    assert await _ids(feed) == []


@pytest.mark.parametrize("record", [
    {"id": "", "type": "quality_breach"}, {"id": 7, "type": "quality_breach"},
    {"type": "quality_breach"}, {"id": ["x"], "type": "quality_breach"}])
async def test_a_record_with_no_usable_id_is_passed_over(core, record):
    core._list = lambda kind, *_: [{**record, "created_at": _ago(3)}] if kind == "verdict" else []
    assert await _feed(core).read() == []


@pytest.mark.parametrize("answer", [None, {"error": "x"}, "text", ["not a record"]])
async def test_a_list_that_is_not_one_reads_as_nothing(core, answer):
    core._list = lambda *_: answer
    assert await _feed(core).read() == []


@pytest.mark.parametrize("entry", ["ab", ["x"], [], None, {"a": 1, "b": 2}])
async def test_a_saved_id_that_does_not_read_as_one_is_left_out(core, entry):
    core.verdict("v", _ago(5))
    core.verdict("w", _ago(4))
    feed = _feed(core)
    await _ids(feed)
    state = feed.state()
    state["types"]["verdict:quality_breach"]["read"]["v"] = entry
    after = _feed(core)
    after.restore(state)
    assert await _ids(after) == ["v"]


@pytest.mark.parametrize("seq", [-1, True, "3", 2.0, None])
async def test_a_saved_position_that_is_not_one_costs_a_list(core, seq):
    core.verdict("v", _ago(5))
    feed = _feed(core)
    await _ids(feed)
    core.verdict("w", _ago(4))
    after = _feed(core)
    after.restore({**feed.state(), "after": seq})
    with capture_logs() as logs:
        assert await _ids(after) == ["w"]
    assert _events_logged(logs) == ["feed_followed"]


async def test_a_feed_page_that_is_not_one_is_a_core_that_does_not_serve_it(core):
    core.verdict("v", _ago(5))
    for page in (["no page"], {"events": None}, {"events": [], "last_seq": None}):
        async def answer(_params, page=page):
            return page

        core._events = answer
        feed = _feed(core)
        assert await _ids(feed) == ["v"]
        assert feed.state()["after"] is None


async def test_what_is_logged(core, clock, monkeypatch):
    feed = _feed(core)

    async def cycle() -> list[tuple]:
        with capture_logs() as logs:
            await _ids(feed)
        return [(e["event"], e["log_level"], e.get("count", e.get("rows_read", e.get("status_code"))))
                for e in logs]

    assert await cycle() == [("feed_followed", "info", None)]
    core.verdict("lost", _ago(2))
    core.lose_row("lost")
    clock.now += RESYNC_SECONDS
    assert await cycle() == [("feed_resync_found_records", "info", 1)]
    clock.now += RESYNC_SECONDS
    assert await cycle() == []
    core.verdict("gone", _ago(2))
    core.verdict("kept", _ago(2))
    del core.records["verdict", "gone"]
    assert await cycle() == [("feed_rows_without_record", "warning", 1)]
    monkeypatch.setattr(change_feed, "MAX_ROWS_PER_READ", 2)
    core.verdict("b1", _ago(2))
    core.verdict("b2", _ago(2))
    assert await cycle() == [("feed_backlog", "info", 2)]
    core.fail["/events"] = 503
    assert await cycle() == [("feed_read_failed", "warning", 503)]
    core.fail["/events"] = 500  # another failure
    assert await cycle() == [("feed_read_failed", "warning", 500)]
    assert await cycle() == []
    del core.fail["/events"]
    assert await cycle() == [("feed_read_recovered", "info", None)]
    assert await cycle() == []
    core.fail["/events"] = 500  # the same, after it had passed
    assert await cycle() == [("feed_read_failed", "warning", 500)]
    core.fail["/events"] = 404
    assert await cycle() == [("feed_not_served", "warning", 404)]
    assert feed.state()["after"] is None  # a restart lists too
    core.fail["quality_breach"] = 500
    assert await cycle() == [("feed_list_failed", "warning", 500)]
    core.fail.clear()
    assert await cycle() == [("feed_list_recovered", "info", None), ("feed_followed", "info", None)]
    assert await cycle() == [("feed_read_recovered", "info", None)]
    assert await cycle() == []
    core.fail["/events"] = 404
    assert await cycle() == [("feed_not_served", "warning", 404)]


def _logged(logs, event: str, *keys: str) -> list[tuple]:
    return [tuple(e[key] for key in keys) for e in logs if e["event"] == event]


async def test_a_recovery_says_what_had_failed(core, monkeypatch):
    feed = _feed(core)
    await _ids(feed)
    core.fail["/events"] = 503
    await _ids(feed)
    core.fail["/events"] = 500
    await _ids(feed)
    core.fail.clear()
    # Not while rows are left: the read has not come to the feed's end.
    monkeypatch.setattr(change_feed, "MAX_ROWS_PER_READ", 2)
    for n in range(3):
        core.verdict(f"v{n}", _ago(1))
    with capture_logs() as logs:
        await _ids(feed)
        assert _logged(logs, "feed_read_recovered") == []
        await _ids(feed)
        await _ids(feed)
    assert _logged(logs, "feed_read_recovered", "after", "was") == [(3, "500 http_500")]


async def test_a_feed_that_never_failed_does_not_recover(core):
    with capture_logs() as logs:
        for _ in range(3):
            await _ids(feed := _feed(core))
            await _ids(feed)
    assert set(_events_logged(logs)) == {"feed_followed"}


async def test_a_failed_list_is_logged_once_for_each_type_and_error(core, clock):
    core.fail = {"/events": 404, "quality_breach": 500, "slo_status": 500}
    feed = _feed(core)
    keys = ("type", "status_code", "error")
    breach, slo = str(QUALITY_BREACH), str(SLO_STATUS)

    async def cycles() -> list[tuple]:
        with capture_logs() as logs:
            for _ in range(3):
                clock.now += LIST_RETRY_SECONDS
                await _ids(feed)
        return [(e["event"].removeprefix("feed_list_"), *(e.get(k) for k in (*keys, "was")))
                for e in logs if e["event"].startswith("feed_list_")]

    assert await cycles() == [("failed", breach, 500, "http_500", None),
                              ("failed", slo, 500, "http_500", None)]
    core.fail["slo_status"] = 503
    assert await cycles() == [("failed", slo, 503, "http_503", None)]
    del core.fail["quality_breach"]
    assert await cycles() == [("recovered", breach, None, None, "500 http_500")]
    core.fail["quality_breach"] = 500  # the same, after it had passed
    assert await cycles() == [("failed", breach, 500, "http_500", None)]
    del core.fail["quality_breach"], core.fail["slo_status"]
    assert await cycles() == [("recovered", breach, None, None, "500 http_500"),
                              ("recovered", slo, None, None, "503 http_503")]


async def test_a_list_that_is_not_one_is_a_failure_that_is_logged(core):
    core._list = lambda *_: {"error": "x"}
    with capture_logs() as logs:
        await _ids(_feed(core))
    assert _logged(logs, "feed_list_failed", "type", "status_code") == [
        (str(QUALITY_BREACH), 200), (str(SLO_STATUS), 200)]


@pytest.mark.parametrize("kind", ["verdict", "assessment"])
async def test_a_list_and_its_short_one_say_each_change_once(core, clock, kind):
    """``nan`` is in the way of the whole list only, ``fresh`` of both."""
    core.serves_records = False
    feed = _feed(core)
    await _ids(feed)
    store = getattr(core, kind)
    store("nan", _ago(SHORT_LIST_SECONDS + 100))
    for n in range(100):
        store(f"new{n}", _ago(100))
    store("fresh", _ago(1))
    core.unsendable.update({"nan", "fresh"})

    async def cycle() -> list[str]:
        clock.now += SHORT_LIST_SECONDS
        with capture_logs() as logs:
            await _ids(feed)
        return [e for e in _events_logged(logs)
                if e.startswith("feed_list_") and e != "feed_list_truncated"]

    assert await cycle() == ["feed_list_failed"]
    for _ in range(3):  # the short list is asked for, and fails as well
        assert await cycle() == []
    core.unsendable.remove("fresh")
    assert await cycle() == ["feed_list_shortened"]
    if kind == "assessment":  # its list has no start, so the record stays in the way
        assert await cycle() == []
        core.unsendable.add("fresh")
        assert await cycle() == []
        core.unsendable.remove("fresh")
        assert await cycle() == []
        core.unsendable.clear()
    assert await cycle() == ["feed_list_recovered"]
    assert await cycle() == []
    if kind == "assessment":  # and all of it again, the next time
        core.unsendable.add("nan")
        assert await cycle() == ["feed_list_failed"]
        assert await cycle() == ["feed_list_shortened"]
        core.unsendable.clear()
        assert await cycle() == ["feed_list_recovered"]


async def test_each_event_whole(core, clock, monkeypatch):
    """With three modules on one feed, an event says little without the one that reads."""
    seen: dict[str, dict] = {}  # the first of each
    feed = ChangeFeed(core.client(), TYPES, module="learn.retrospective")

    async def cycle(**fail) -> list[str]:
        """The events of one read."""
        core.fail = {"/" + k if k == "events" else k: v for k, v in fail.items()}
        with capture_logs() as logs:
            await _ids(feed)
        for e in logs:
            assert e.pop("module") == "learn.retrospective"
        names = [e.pop("event") for e in logs]
        for name, e in zip(names, logs, strict=True):
            seen.setdefault(name, e)
        return names

    monkeypatch.setattr(change_feed, "PAGE_LIMIT", 2)
    monkeypatch.setattr(change_feed, "MAX_ROWS_PER_READ", 4)

    # An older core with no feed, and a record that fails the list it is in.
    core.verdict("old", old := _ago(7000))
    core.unsendable.add("old")
    core.serves_records = False
    assert await cycle(events=404) == ["feed_not_served", "feed_list_failed"]
    clock.now += SHORT_LIST_SECONDS
    assert await cycle(events=404) == ["feed_list_shortened"]
    clock.now += SHORT_LIST_SECONDS
    assert await cycle(events=404) == ["feed_list_recovered"]

    # Core is upgraded.
    core.unsendable.clear()
    core.serves_records = True
    assert await cycle() == ["feed_followed"]

    # A record whose row never comes, found by the next whole list.
    core.verdict("lost", _ago(1))
    core.lose_row("lost")
    clock.now += RESYNC_SECONDS
    assert await cycle() == ["feed_read_recovered", "feed_resync_found_records"]

    # More rows than one read takes, the first of a pruned record.
    for n in range(5):
        core.verdict(f"v{n}", _ago(1))
    del core.records["verdict", "v0"]
    assert await cycle() == ["feed_backlog", "feed_rows_without_record"]
    assert await cycle() == []

    # A whole list, longer than one page.
    clock.now += RESYNC_SECONDS
    assert await cycle() == ["feed_list_truncated"]

    # The feed fails for too long to keep the place in it.
    assert await cycle(events=503) == ["feed_read_failed"]
    clock.now += PATIENCE_SECONDS
    assert await cycle(events=503) == ["feed_list_truncated", "feed_cursor_given_up"]
    assert await cycle() == ["feed_list_truncated", "feed_followed"]

    # Core comes back from a backup made before any row.
    core.restore_backup(0)
    assert await cycle() == ["feed_cursor_ahead", "feed_followed"]

    shortened, truncated = seen["feed_list_shortened"], seen["feed_list_truncated"]
    start = datetime.fromisoformat(shortened.pop("start"))
    assert abs((datetime.now(UTC) - start).total_seconds() - SHORT_LIST_SECONDS) < 60
    assert shortened.pop("list_from") == start.isoformat()
    assert old < truncated.pop("list_from") < _ago(0)
    advised = {event for event, e in seen.items() if e.pop("remedy", None)}
    assert advised == {"feed_cursor_ahead", "feed_cursor_given_up", "feed_list_shortened"}
    breach, warning, info = str(QUALITY_BREACH), {"log_level": "warning"}, {"log_level": "info"}
    assert seen == {
        "feed_not_served": {"status_code": 404, "error": "http_404", "detail": None, **warning},
        "feed_list_failed": {
            "type": breach, "status_code": 500, "error": "Internal Server Error",
            "detail": None, **warning},
        "feed_list_shortened": {"type": breach, "limit": FIRST_LIST_LIMIT, **warning},
        "feed_list_recovered": {"type": breach, "was": "500 Internal Server Error", **info},
        "feed_followed": {"after": 1, **info},
        "feed_read_recovered": {"after": 1, "was": "404 http_404", **info},
        "feed_resync_found_records": {"count": 1, **info},
        "feed_rows_without_record": {
            "count": 1, "first": [{"seq": 3, "kind": "verdict", "id": "v0"}], **warning},
        "feed_backlog": {"rows_read": 4, "after": 6, **info},
        "feed_list_truncated": {"type": breach, "limit": 2, "following": True, **warning},
        "feed_read_failed": {"status_code": 503, "error": "http_503", "detail": None, **warning},
        "feed_cursor_given_up": {"after": 7, **warning},
        "feed_cursor_ahead": {"after": 7, "last_seq": 0, **warning},
    }


@pytest.mark.parametrize("answer, said, was", [
    # What the client makes of a core that is down.
    (APIResult(ok=False, status_code=0, error="connection_failed", detail={"message": "refused"}),
     {"status_code": 0, "error": "connection_failed", "detail": {"message": "refused"}},
     "0 connection_failed"),
    # What it makes of a 200 with JSON that core does not send, from a proxy.
    (APIResult(ok=True, status_code=200, data={"status": "ok"}),
     {"status_code": 200, "error": "not_a_list", "detail": None}, "200 not_a_list"),
    # And of a 200 with a page that is not JSON.
    (APIResult(ok=True, status_code=200, data=None),
     {"status_code": 200, "error": "not_a_list", "detail": None}, "200 not_a_list"),
])
async def test_a_failed_list_says_what_came_instead(core, clock, answer, said, was):
    client = core.client()
    lists = client.get_verdicts
    feed = ChangeFeed(client, TYPES, module="respond")

    async def instead(**kwargs):
        return answer

    client.get_verdicts = instead
    with capture_logs() as logs:
        await _ids(feed)
        client.get_verdicts = lists
        clock.now += RESYNC_SECONDS
        await _ids(feed)
    failed, recovered = ([e for e in logs if e["event"] == name]
                         for name in ("feed_list_failed", "feed_list_recovered"))
    about = {"type": str(QUALITY_BREACH), "module": "respond"}
    assert failed == [{"event": "feed_list_failed", "log_level": "warning", **about, **said}]
    assert recovered == [
        {"event": "feed_list_recovered", "log_level": "info", **about, "was": was}]


@pytest.mark.parametrize("first, then", [
    ((503, "draining"), (503, "unavailable")), ((502, "down"), (503, "down"))],
    ids=["same-status", "same-text"])
@pytest.mark.parametrize("ask, event", [
    ("get_verdicts", "feed_list_failed"), ("iter_events", "feed_read_failed")],
    ids=["list", "feed"])
async def test_an_error_that_changes_is_logged_again(
        core, clock, monkeypatch, ask, event, first, then):
    client = core.client()
    feed = ChangeFeed(client, TYPES, module="respond")
    await _ids(feed)
    answers = [first, first, then, then]

    async def fails(**kwargs):
        status, error = answers[0]
        return APIResult(ok=False, status_code=status, error=error)

    async def rows(**kwargs):
        raise CoreAPIError(await fails())
        yield

    monkeypatch.setattr(client, ask, fails if ask == "get_verdicts" else rows)
    said = []
    while answers:
        clock.now += RESYNC_SECONDS
        with capture_logs() as logs:
            await _ids(feed)
        said += [(e["status_code"], e["error"]) for e in logs if e["event"] == event]
        answers.pop(0)
    assert said == [first, then]


def _failure(status: int) -> APIResult:
    """200 is a proxy's answer, 0 a connection that drops."""
    return {200: APIResult(ok=True, status_code=200, data={"status": "ok"}),
            0: APIResult(ok=False, status_code=0, error="ReadError('dropped')"),
            }.get(status, APIResult(ok=False, status_code=status, error=f"http_{status}"))


def _said(status: int) -> str:
    return "200 not_a_list" if status == 200 else f"{status} {_failure(status).error}"


class _LogRule:
    """What a feed must log, from core's answers alone: a failure when it is not
    the one said last, and the end of it, once. ``lists`` has, for each type, the
    status its whole list and its short one fail with, None for a real answer;
    ``feed`` is the same for the feed."""

    def __init__(self, core: FeedCore, client: CoreAPIClient) -> None:
        self.core, self.feed = core, None
        self.lists: dict[RecordType, tuple[int | None, int | None]] = {}
        self.list_error: dict[RecordType, str | None] = dict.fromkeys(TYPES)
        self.feed_error: str | None = None
        self.lists_due: list[tuple] = []
        self._short_said: set[RecordType] = set()
        self._asked: RecordType | None = None
        client.get_verdicts = self._instead(QUALITY_BREACH, client.get_verdicts)
        client.get_assessments = self._instead(SLO_STATUS, client.get_assessments)
        one_row, rows = client.get_events, client.iter_events

        async def get_events(**kwargs) -> APIResult:
            if self.feed == 0:
                raise httpx.ReadError("dropped")
            return await one_row(**kwargs) if self.feed is None else _failure(self.feed)

        async def iter_events(**kwargs):
            if self.feed == 0:
                raise httpx.ReadError("dropped")
            if self.feed is not None:
                raise CoreAPIError(_failure(self.feed))
            async for row in rows(**kwargs):
                yield row

        client.get_events, client.iter_events = get_events, iter_events

    def _instead(self, record_type: RecordType, ask):
        async def answer(**kwargs) -> APIResult:
            # The types take turns, so a second list of one is its short one.
            short, self._asked = self._asked == record_type, record_type
            status = self.lists[record_type][short]
            (self._short if short else self._whole)(record_type, status)
            return await ask(**kwargs) if status is None else _failure(status)
        return answer

    def _whole(self, record_type: RecordType, status: int | None) -> None:
        error, last = None if status is None else _said(status), self.list_error[record_type]
        if status != 500:
            self._short_said.discard(record_type)
        if error != last:
            self.list_error[record_type] = error
            self.lists_due.append(("feed_list_failed", str(record_type), error) if error
                                  else ("feed_list_recovered", str(record_type), last))

    def _short(self, record_type: RecordType, status: int | None) -> None:
        if status is None and record_type not in self._short_said:
            self._short_said.add(record_type)
            self.lists_due.append(("feed_list_shortened", str(record_type), None))

    def feed_due(self, after: int | None) -> list[tuple]:
        """What the next read, from the row ``after``, must say of the feed."""
        last = self.feed_error
        if self.feed is not None:
            self.feed_error = _said(self.feed)
            return [] if self.feed_error == last else [
                ("feed_not_served" if self.feed == 404 else "feed_read_failed", self.feed_error)]
        if last is None or after is None or after > self.core.last_seq or (
                sum(row["seq"] > after for row in self.core.rows) >= change_feed.MAX_ROWS_PER_READ):
            return []  # nothing had failed, or it is not read to its end
        self.feed_error = None
        return [("feed_read_recovered", last)]


async def test_each_failure_and_its_end_is_logged_once_whatever_else_happens(clock, monkeypatch):
    """Reads in any order of failures, waits and new stores of core."""
    monkeypatch.setattr(change_feed, "PAGE_LIMIT", 2)
    monkeypatch.setattr(change_feed, "MAX_ROWS_PER_READ", 4)
    while_failing: Counter[str] = Counter()  # what was logged while a list kept failing
    for seed in range(80):
        chance, core = random.Random(seed), FeedCore()
        client = core.client()
        rule, feed, after = _LogRule(core, client), ChangeFeed(client, TYPES, module="m"), None
        lasting = chance.choice([0.05, 0.4])
        for read in range(40):
            if not read or chance.random() < lasting:
                rule.lists = {t: (chance.choice([None, 200, 500, 500, 500, 503]),
                                  chance.choice([None, 500, 503])) for t in TYPES}
            if chance.random() < 0.3:
                rule.feed = chance.choice([None, None, None, 0, 404, 500, 503])
            for n in range(chance.choice([0, 0, 1, 5])):
                core.verdict(f"v{read}.{n}", _ago(1))
                if chance.random() < 0.3:  # pruned before it is read
                    del core.records["verdict", f"v{read}.{n}"]
                elif chance.random() < 0.2:  # only a list has it
                    core.lose_row(f"v{read}.{n}")
            if chance.random() < 0.05:
                core.restore_backup(0)
            clock.now += chance.choice([1, LIST_RETRY_SECONDS, PATIENCE_SECONDS,
                                        SHORT_LIST_SECONDS, RESYNC_SECONDS,
                                        MAX_LIST_SPAN_SECONDS])
            rule.lists_due, feed_due = [], rule.feed_due(after)
            failing = {t: e for t, e in rule.list_error.items() if e}
            with capture_logs() as logs:
                await _ids(feed)
            after = feed.state()["after"]
            said = [(e["event"], *([e["type"]] if "type" in e else []),
                     f"{e['status_code']} {e['error']}" if "error" in e else e.get("was"))
                    for e in logs]
            where = f"seed {seed}, read {read}"
            assert [s for s in said if s[0] in (
                "feed_list_failed", "feed_list_recovered", "feed_list_shortened")] == (
                    rule.lists_due), where
            assert [s for s in said if s[0] in (
                "feed_not_served", "feed_read_failed", "feed_read_recovered")] == feed_due, where
            if any(rule.list_error[t] == e for t, e in failing.items()):
                while_failing.update(_events_logged(logs))
    assert set(while_failing) >= {
        "feed_backlog", "feed_cursor_ahead", "feed_cursor_given_up", "feed_followed",
        "feed_list_failed", "feed_list_recovered", "feed_list_shortened", "feed_not_served",
        "feed_read_failed", "feed_read_recovered", "feed_resync_found_records",
        "feed_rows_without_record"}


async def test_a_proxys_page_is_not_an_empty_list(core, clock):
    """The client gives None for a 200 it cannot read as JSON. Taken for a list,
    it would say that core has no records of the type."""
    core.verdict("v", _ago(5))
    answer, in_front = core._answer, [True]

    async def through_a_proxy(request: httpx.Request) -> httpx.Response:
        if in_front:
            return httpx.Response(200, text="<html>Sign in</html>")
        return await answer(request)

    core._answer = through_a_proxy
    feed = ChangeFeed(core.client(), TYPES, module="respond")
    with capture_logs() as logs:
        assert await _ids(feed) == []
        assert feed.up_to_date is False
        in_front.clear()
        clock.now += RESYNC_SECONDS
        assert await _ids(feed) == ["v"]
    said = [(e["event"], e["type"]) for e in logs if e["event"].startswith("feed_list")]
    assert said == [(event, str(record_type))
                    for event in ("feed_list_failed", "feed_list_recovered")
                    for record_type in TYPES]


async def test_a_row_without_its_record_is_named_though_the_read_then_fails(core, monkeypatch):
    """The next read starts after it, so it is named now or never."""
    monkeypatch.setattr(change_feed, "PAGE_LIMIT", 1)
    feed = _feed(core)
    await _ids(feed)
    core.verdict("v0", _ago(1))
    core.verdict("v1", _ago(1))
    del core.records["verdict", "v0"]
    events = core._events

    async def one_page(params):
        if int(params["after"]) >= 1:
            raise Refused(503)
        return await events(params)

    core._events = one_page
    with capture_logs() as logs:
        assert await _ids(feed) == []
    assert _events_logged(logs) == ["feed_rows_without_record", "feed_read_failed"]
    assert logs[0]["first"] == [{"seq": 1, "kind": "verdict", "id": "v0"}]
    core._events = events
    with capture_logs() as logs:
        assert await _ids(feed) == ["v1"]
    assert _events_logged(logs) == ["feed_read_recovered"]


async def test_a_cursor_ahead_that_cannot_be_confirmed_is_kept(core):
    core.verdict("v", _ago(5))
    feed = _feed(core)
    await _ids(feed)
    core.restore_backup(0)
    events, calls = core._events, []

    async def then_no_answer(params):
        calls.append(params)
        if len(calls) > 1:
            raise httpx.DecodingError("damaged body")  # the client lets it through
        return await events(params)

    core._events = then_no_answer
    with capture_logs() as logs:
        assert await _ids(feed) == []
    assert _events_logged(logs) == ["feed_read_failed"]
    assert (feed.up_to_date, feed.state()["after"]) == (False, 1)


# -- wait() ------------------------------------------------------------------


async def test_wait_returns_at_a_row_of_the_type(core):
    feed = _feed(core)
    core.verdict("v", _ago(9))
    await _ids(feed)
    waiting = asyncio.create_task(feed.wait({SLO_STATUS}))
    core.verdict("w", _ago(8))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    core.assessment("a", _ago(7))
    async with asyncio.timeout(2):
        await waiting
    assert await _ids(feed) == ["w", "a"]  # it read nothing itself


async def test_wait_returns_for_a_row_that_is_already_there(core):
    feed = _feed(core)
    await _ids(feed)
    core.assessment("a", _ago(7))
    async with asyncio.timeout(2):
        await feed.wait({SLO_STATUS})


async def test_wait_raises_when_the_feed_cannot_be_followed(core):
    feed = _feed(core)
    with pytest.raises(RuntimeError):
        await feed.wait({SLO_STATUS})
    await _ids(feed)
    core.fail["/events"] = 503
    with pytest.raises(CoreAPIError):
        await feed.wait({SLO_STATUS})


def test_the_overlap_outlasts_the_client_s_retries():
    # A producer's POST can be this late: every attempt timing out, with the
    # doubling waits between them (CoreAPIClient._request).
    client = CoreAPIClient(token="t")
    waits = sum(client.initial_backoff * 2**n for n in range(client.max_retries))
    assert (client.max_retries + 1) * client.timeout + waits < LATE_SECONDS
