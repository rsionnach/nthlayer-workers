"""ChangeFeed: every new record once, whatever happens between two reads
[opensrm-iibu, opensrm-ace3]. Core is ``core_feed.FeedCore``, read through
common's own client."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from nthlayer_common.api_client import CoreAPIClient, CoreAPIError
from structlog.testing import capture_logs

from nthlayer_workers import change_feed
from nthlayer_workers.change_feed import (
    LATE_SECONDS,
    LIST_RETRY_SECONDS,
    MAX_LIST_SPAN_SECONDS,
    QUALITY_BREACH,
    RESYNC_SECONDS,
    SLO_STATUS,
    ChangeFeed,
)
from tests.core_feed import FeedCore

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
    return ChangeFeed(core.client(), TYPES)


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
    assert [e["count"] for e in logs if e["event"] == "feed_rows_without_record"] == [1]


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

    async def newest(record_type, limit):
        records = await list_newest(record_type, limit)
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
    before = ChangeFeed(core.client(), [QUALITY_BREACH])
    assert await _ids(before) == ["v"]
    assert await _ids(_restarted(before, core)) == ["a"]


# -- cursors saved before the feed -------------------------------------------


async def test_a_timestamp_cursor_is_taken_up(core):
    # More than the hundred that release read, and up to its own cursor.
    cursor = _ago(600)
    core.verdict("old", _ago(601))
    core.verdict("known", _ago(599))
    for n in range(300):
        core.verdict(f"v{n}", _ago(500 - n))
    core.assessment("a", _ago(700))
    feed = _feed(core)
    feed.start_from(QUALITY_BREACH, cursor, {"known": _ago(599)})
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
    assert [e["type"] for e in logs if e["event"] == "feed_list_truncated"] == ["verdict:quality_breach"]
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
    core.verdict("v", _ago(1000))
    await _ids(feed)
    core.verdict("missed", _ago(900))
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
    listed = core.count("/verdicts")
    with capture_logs() as logs:
        for _ in range(3):
            assert await _ids(feed) == []
            assert not feed.up_to_date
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

    async def reset(params):
        raise ConnectionResetError("reset")

    core._events = reset
    assert await _ids(feed) == []
    core._events = events
    assert await _ids(feed) == ["v"]


async def test_the_pages_read_before_a_failure_are_kept(core):
    feed = _feed(core)
    await _ids(feed)
    for n in range(1500):
        core.verdict(f"v{n}", _ago(9))
    events = core._events

    async def second_fails(params):
        if int(params["after"]) >= 1000:
            raise ConnectionResetError("reset")
        return await events(params)

    core._events = second_fails
    assert await _ids(feed) == [f"v{n}" for n in range(1000)]
    core._events = events
    assert await _ids(feed) == [f"v{n}" for n in range(1000, 1500)]


async def test_a_core_that_does_not_answer_the_first_read_is_asked_again(core):
    core.verdict("v", _ago(9))
    core.fail["/events"] = 503
    feed = _feed(core)
    assert await _ids(feed) == []
    assert not feed.up_to_date
    assert core.count("/verdicts") == 0  # it would not answer that either
    del core.fail["/events"]
    assert await _ids(feed) == ["v"]


async def test_the_feed_is_followed_only_once_every_type_was_listed(core):
    # Following would pass the records of the one that was not.
    core.verdict("v", _ago(9))
    core.assessment("a", _ago(8))
    core.fail["slo_status"] = 500
    feed = _feed(core)
    assert await _ids(feed) == ["v"]
    assert feed.up_to_date
    core.verdict("w", _ago(7))
    assert await _ids(feed) == ["w"]
    del core.fail["slo_status"]
    assert await _ids(feed) == ["a"]
    assert feed.state()["after"] == 3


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


# -- waiting -----------------------------------------------------------------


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
