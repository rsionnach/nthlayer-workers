"""What correlate's session module reads from core, keeps over a restart and
sends [opensrm-xko6, opensrm-iibu]. How each record is read once is
``test_change_feed.py``'s; these run the module over the same feed.

Fixture provenance: the timestamp forms are the ones correlate's producers
write (see test_timestamps.py).
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from nthlayer_common.api_client import APIResult
from nthlayer_common.llm_structured import StructuredCallResult, StructuredCallUsage
from structlog.testing import capture_logs

from nthlayer_workers.correlate.summary import SnapshotSummary
from nthlayer_workers.correlate.worker import CorrelateSessionModule
from tests.core_feed import FeedCore


def _assessment(aid, created_at):
    return {"id": aid, "created_at": created_at, "kind": "slo_status",
            "service": "svc", "data": {"status": "WARNING"}}


def _verdict(vid, created_at):
    return {"id": vid, "created_at": created_at, "type": "quality_breach", "service": "svc"}


class _Core:
    """core_feed.FeedCore behind the module's client, but for the snapshots it
    sends, which ``submit`` answers."""

    def __init__(self):
        self.feed = FeedCore()
        self._client = self.feed.client()
        self.snapshots: list[list[str]] = []  # each one's breach ids
        self.submit = AsyncMock(return_value=APIResult(ok=True, status_code=201))

    def __getattr__(self, name):
        return getattr(self._client, name)

    def add(self, *records: dict) -> None:
        for record in records:
            self.feed._store("verdict" if "type" in record else "assessment", record)

    async def submit_assessment(self, envelope):
        result = await self.submit(envelope)
        if result.ok:
            self.snapshots.append(envelope["data"]["data"]["parent_ids"])
        return result


def _at(seconds: float) -> str:
    return (datetime(2026, 4, 24, 12, 0, tzinfo=UTC) + timedelta(seconds=seconds)).isoformat()


async def _ids(module) -> list[str]:
    events = await module._read_events()
    module._feed.settle()
    return sorted(event.id for event in events)


async def test_a_breach_that_lands_after_a_later_event_was_polled_is_not_lost():
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_assessment("later", _at(10)))
    assert await _ids(module) == ["later"]
    core.add(_verdict("breach", _at(5)))  # its first POST was refused
    assert await _ids(module) == ["breach"]


async def test_timestamps_that_do_not_parse_are_logged_and_left_out():
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_assessment("a", _at(0)), _assessment("bad", "not a time"))
    with capture_logs() as logs:
        assert await _ids(module) == ["a"]
        assert await _ids(module) == []
    assert [e["count"] for e in logs
            if e["event"] == "correlate_event_timestamps_unparseable"] == [1]


async def test_a_restored_window_with_no_events_sends_no_snapshot(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    await module.restore_state({"windows": {"svc:production": {
        "opened_at": _now(-700), "last_event_at": _now(-600), "has_trigger": True}}})
    # Another service's window, closed after it in the same cycle, sends its own.
    core.add({**_assessment("b", _now(-600)), "service": "b"})
    await module.process_cycle()
    assert module._manager.open_windows == {}
    (sent,) = _posted(core)
    assert sent["service"] == "b"


async def test_no_event_is_ingested_twice():
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(*[_verdict("v", _at(0)), _assessment("a", _at(0))])
    assert await _ids(module) == ["a", "v"]
    assert await _ids(module) == []
    core.add(_assessment("b", _at(60)))
    assert await _ids(module) == ["b"]
    assert await _ids(module) == []


async def test_a_restart_neither_repeats_an_event_nor_loses_a_late_one():
    core = _Core()
    before = CorrelateSessionModule(client=core)
    core.add(*[_verdict("v", _at(0)), _assessment("a", _at(10))])
    await _ids(before)

    after = CorrelateSessionModule(client=core)
    await after.restore_state(json.loads(json.dumps(await before.get_state())))
    core.add(_verdict("late", _at(5)))
    assert await _ids(after) == ["late"]


async def test_a_state_saved_before_8_1_repeats_nothing_older_than_its_cursor():
    # That cursor was the latest event itself, with no ids kept.
    core = _Core()
    core.add(*[_verdict("old", _at(0)), _assessment("latest", _at(10))])
    module = CorrelateSessionModule(client=core)
    await module.restore_state({"cursor": _at(10), "windows": {}})
    assert await _ids(module) == []
    core.add(_assessment("new", _at(20)))
    assert await _ids(module) == ["new"]


@pytest.fixture
def no_llm(monkeypatch):
    """The snapshot's summary would call a model."""
    summary = AsyncMock(return_value=None)
    monkeypatch.setattr("nthlayer_workers.correlate.summary.generate_summary", summary)
    return summary


async def _restarted(module, core):
    after = CorrelateSessionModule(client=core)
    await after.restore_state(json.loads(json.dumps(await module.get_state())))
    return after


def _now(seconds: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


_REFUSED = APIResult(ok=False, status_code=503, error="http_503")
_TAKEN = APIResult(ok=True, status_code=201)


def _posted(core) -> list[dict]:
    return [call.args[0]["data"] for call in core.submit.await_args_list]


async def test_a_snapshot_core_did_not_take_is_sent_again_as_it_was(no_llm):
    # The same id and content, which core answers as a repeat if it stored
    # the first and the answer was lost; built once, so one model call.
    core = _Core()
    module = CorrelateSessionModule(client=core)
    # An old breach beside a new one: both must survive the refusal.
    core.add(*[_verdict("old", _now(-600)), {**_verdict("new", _now()), "service": "b"}])
    core.submit.return_value = _REFUSED
    await module.process_cycle()
    await module.process_cycle()
    core.submit.return_value = _TAKEN
    for _ in range(3):
        await module.process_cycle()

    posted = _posted(core)
    assert posted[0] == posted[1] == posted[2]
    assert sorted(p["data"]["parent_ids"] for p in posted[2:]) == [["new"], ["old"]]
    assert no_llm.await_count == 2


async def test_snapshots_are_sent_in_the_order_they_were_built(no_llm):
    # respond opens incidents in the order core stored their snapshots.
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("first", _now()))
    core.submit.return_value = _REFUSED
    await module.process_cycle()
    core.add({**_verdict("second", _now()), "service": "b"})
    await module.process_cycle()
    core.submit.return_value = _TAKEN
    core.submit.reset_mock()
    await module.process_cycle()
    posted = _posted(core)
    assert [p["data"]["parent_ids"] for p in posted] == [["first"], ["second"]]
    assert [[e.id for e in call.args[1]] for call in no_llm.await_args_list] == [["first"], ["second"]]
    assert posted[0]["created_at"] < posted[1]["created_at"]


@pytest.mark.parametrize("status_code", [400, 409, 422])
async def test_a_snapshot_core_will_never_take_does_not_hold_back_the_next(no_llm, status_code):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("bad", _now()))
    core.submit.return_value = APIResult(ok=False, status_code=status_code, error="refused")
    await module.process_cycle()
    core.submit.return_value = _TAKEN
    core.add(_verdict("good", _now()))
    await module.process_cycle()
    assert [p["data"]["parent_ids"] for p in _posted(core)] == [["bad"], ["good"]]


def _sending(logs) -> list[dict]:
    return [e for e in logs if e["event"].startswith("correlate_snapshot_")]


async def test_a_snapshot_another_worker_stored_is_not_a_failure(no_llm):
    """A worker that takes the module over builds the last window again, with
    another time in it: core holds the first under the same id."""
    core = FeedCore()
    core._store("verdict", _verdict("breach", _now()))
    await CorrelateSessionModule(client=core.client()).process_cycle()
    ((_, sid),) = [key for key in core.records if key[0] == "assessment"]
    first = json.dumps(core.records["assessment", sid])

    module = CorrelateSessionModule(client=core.client())
    with capture_logs() as logs:
        await module.process_cycle()
    assert _sending(logs) == [{"event": "correlate_snapshot_already_stored", "log_level": "info",
                               "snapshot_id": sid, "domain": "svc:production"}]
    assert json.dumps(core.records["assessment", sid]) == first
    assert "unsent" not in await module.get_state()


async def test_a_snapshot_already_stored_does_not_hold_back_the_next(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("a", _now()), {**_verdict("b", _now()), "service": "b"})
    core.submit.side_effect = [
        APIResult(ok=False, status_code=409, error="duplicate", detail={"id": "x"}), _TAKEN]
    with capture_logs() as logs:
        await module.process_cycle()
    a, b = _posted(core)
    assert [(e["event"], e["snapshot_id"], e["domain"]) for e in _sending(logs)] == [
        ("correlate_snapshot_already_stored", a["id"], f"{a['service']}:production"),
        ("correlate_snapshot_emitted", b["id"], f"{b['service']}:production")]


async def test_a_stored_snapshot_ends_the_300_seconds_of_refusals(no_llm, clock):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("first", _now()))
    core.submit.return_value = _REFUSED
    await module.process_cycle()
    clock.now += 299
    core.submit.return_value = APIResult(ok=False, status_code=409, error="duplicate")
    await module.process_cycle()
    core.add(_verdict("second", _now()))
    core.submit.return_value = _REFUSED
    clock.now += 299
    await module.process_cycle()
    core.submit.return_value = _TAKEN
    await module.process_cycle()
    assert core.snapshots == [["second"]]


@pytest.mark.parametrize("answer, dropped", [
    (APIResult(ok=False, status_code=503, error="http_503"), False),
    (APIResult(ok=False, status_code=0, error="connection_failed", detail={"message": "m"}), False),
    (APIResult(ok=False, status_code=422, error="assessment_invalid", detail={"field": "f"}), True),
    # Not core's answer for an id it holds.
    (APIResult(ok=False, status_code=409, error="conflict"), True),
    (APIResult(ok=False, status_code=503, error="duplicate"), False),
])
async def test_a_snapshot_core_did_not_take_is_logged_with_why(no_llm, answer, dropped):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(*[{**_verdict(f"v{n}", _now()), "service": f"s{n}"} for n in range(3)])
    core.submit.return_value = answer
    with capture_logs() as logs:
        await module.process_cycle()
    posted = _posted(core)
    assert len(posted) == (3 if dropped else 1)
    assert _sending(logs) == [
        {"event": "correlate_snapshot_submit_failed", "log_level": "warning",
         "snapshot_id": p["id"], "domain": f"{p['service']}:production",
         "status_code": answer.status_code, "error": answer.error, "detail": answer.detail,
         "dropped": dropped, "unsent": 2 - n if dropped else 3}
        for n, p in enumerate(posted)]


async def test_a_snapshot_core_took_is_logged_with_its_id(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("v", _now()))
    with capture_logs() as logs:
        await module.process_cycle()
    (sent,) = _posted(core)
    assert _sending(logs) == [{
        "event": "correlate_snapshot_emitted", "log_level": "info", "snapshot_id": sent["id"],
        "domain": "svc:production", "event_count": 1,
        "close_reason": sent["data"]["window"]["close_reason"]}]


async def test_an_unsent_snapshot_is_sent_after_a_restart(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("breach", _now()))
    core.submit.return_value = _REFUSED
    await module.process_cycle()

    core.submit.return_value = _TAKEN
    after = await _restarted(module, core)
    await after.process_cycle()
    await after.process_cycle()
    first, second = _posted(core)
    assert first == second


async def test_a_submit_that_raises_loses_no_snapshot(no_llm):
    # httpx.DecodingError and the like pass through CoreAPIClient: a damaged
    # answer with 25 windows closed, more than one round of summaries.
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(*[{**_verdict(f"v{n:02}", _now()), "service": f"s{n:02}"} for n in range(25)])
    core.submit.side_effect = httpx.DecodingError("damaged body")
    await module.process_cycle()
    core.submit.side_effect = None
    await module.process_cycle()
    assert sorted(core.snapshots) == [[f"v{n:02}"] for n in range(25)]


class _Clock:
    """Stands in for the worker's ``time`` module."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("nthlayer_workers.correlate.worker.time", clock)
    monkeypatch.setattr("nthlayer_workers.change_feed.time", clock)
    return clock


async def test_one_snapshot_core_cannot_store_does_not_hold_the_rest_for_good(no_llm, clock):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("bad", _now()))

    async def submit(envelope):
        bad = envelope["data"]["data"]["parent_ids"] == ["bad"]
        return APIResult(ok=False, status_code=500, error="http_500") if bad else _TAKEN

    core.submit = submit
    await module.process_cycle()
    core.add(_verdict("good", _now()))
    clock.now += 299
    await module.process_cycle()
    assert core.snapshots == []  # core may only be busy: the order is kept
    clock.now += 2
    await module.process_cycle()
    assert core.snapshots == [["good"]]


async def test_each_snapshot_is_refused_for_its_own_300_seconds(no_llm, clock):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    for breach in ("first", "second"):
        core.add(_verdict(breach, _now()))
        core.submit.return_value = _REFUSED
        await module.process_cycle()
        core.submit.return_value = _TAKEN
        await module.process_cycle()
        clock.now += 1000
    assert core.snapshots == [["first"], ["second"]]


async def test_the_next_snapshot_starts_its_own_300_seconds_in_the_same_cycle(no_llm, clock):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.submit.return_value = _REFUSED
    for breach in ("first", "second"):
        core.add(_verdict(breach, _now()))
        await module.process_cycle()
    clock.now += 301
    await module.process_cycle()  # gives up the first, and tries the second
    core.submit.return_value = _TAKEN
    await module.process_cycle()
    assert core.snapshots == [["second"]]


@pytest.mark.parametrize("raises", [False, True], ids=["connection_failed", "ReadError"])
async def test_an_outage_costs_no_snapshot_however_long(no_llm, clock, raises):
    # Unreachable for a day, then refusing for a moment as it comes back: the
    # 300 seconds are of refusals, not of the snapshot's age.
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("breach", _now()))
    unreachable = APIResult(ok=False, status_code=0, error="connection_failed")
    for answer in (_REFUSED, unreachable, unreachable, _REFUSED, _TAKEN):
        core.submit.return_value = answer
        core.submit.side_effect = (
            httpx.ReadError("reset") if raises and answer is unreachable else None)
        await module.process_cycle()
        clock.now += 86400
    assert core.snapshots == [["breach"]]


async def test_a_window_that_cannot_be_built_does_not_hold_back_the_others(no_llm, monkeypatch):
    from nthlayer_workers.correlate import worker

    real = worker.snapshot_breaches
    monkeypatch.setattr(worker, "snapshot_breaches", lambda events: (
        1 / 0 if events[0].id == "bad" else real(events)))
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(*[_verdict("bad", _now()), {**_verdict("good", _now()), "service": "b"}])
    await module.process_cycle()
    await module.process_cycle()
    assert core.snapshots == [["good"]]


async def test_a_breach_with_no_service_is_sent_and_holds_nothing_back(monkeypatch):
    # nthlayer_common's Verdict.service defaults to None, core stores the null.
    monkeypatch.setattr("nthlayer_workers.correlate.summary.structured_call_with_usage",
                        lambda **_: StructuredCallResult(
                            data=SnapshotSummary(summary="s"), usage=StructuredCallUsage()))
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(*[{**_verdict("null", _now()), "service": None, "environment": None},
                  {**_verdict("good", _now()), "environment": "staging"}])
    await module.process_cycle()
    assert sorted((p["data"]["domain"]["service"], p["data"]["domain"]["environment"])
                  for p in _posted(core)) == [("svc", "staging"), ("unknown", "production")]
    sent = {p["service"]: p["data"]["nl_summary"]["summary"] for p in _posted(core)}
    assert sent == {"unknown": "s", "svc": "s"}


async def test_a_summary_that_raises_costs_only_the_summary(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("breach", _now()))
    no_llm.side_effect = TypeError("a bug")
    await module.process_cycle()
    (sent,) = _posted(core)
    assert (sent["data"]["parent_ids"], sent["data"]["nl_summary"]) == (["breach"], None)


async def test_an_event_that_cannot_be_ingested_does_not_cost_the_others(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(*[{**_verdict("odd", _now()), "service": ["a", "list"]}, _verdict("good", _now())])
    await module.process_cycle()
    assert core.snapshots == [["good"]]


@pytest.mark.parametrize("failing", ["slo_status", "drift_signal", "autonomy_change"])
async def test_a_failed_read_after_a_restart_does_not_pass_the_window_s_events(no_llm, clock, failing):
    # Down for 20 minutes, so the new event is far past the window's. One of
    # the four reads fails, the one that would give the window its events.
    def event(kind, eid, created_at):
        if kind == "autonomy_change":
            return {**_verdict(eid, created_at), "type": kind}
        return {**_assessment(eid, created_at), "kind": kind}

    other = "autonomy_change" if failing != "autonomy_change" else "slo_status"
    read = "get_verdicts" if failing == "autonomy_change" else "get_assessments"
    core = _Core()
    module = CorrelateSessionModule(client=core, gap_seconds=4000, max_duration_seconds=5000)
    core.add(*[event(failing, f"a{ago}", _now(-ago)) for ago in range(1900, 1200, -50)])
    await module.process_cycle()
    after = CorrelateSessionModule(client=core, gap_seconds=4000, max_duration_seconds=5000)
    await after.restore_state(json.loads(json.dumps(await module.get_state())))

    readable = getattr(core, read)

    async def one_fails(**params):
        if failing in params.values():
            return _REFUSED
        return await readable(**params)

    setattr(core, read, one_fails)
    # For longer than a window can last.
    for n in range(5):
        core.add({**event(other, f"b{n}", _now()), "service": "b"})
        await after.process_cycle()
        clock.now += 1249
    setattr(core, read, readable)
    await after.process_cycle()
    windows = {domain.service: w for domain, w in after._manager.open_windows.items()}
    assert len(windows["svc"].events) == 14


async def test_a_breach_s_snapshot_is_sent_before_the_others(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core, gap_seconds=1000)
    # More than are summarised at once, so the breach goes in the first round.
    core.add(*[{**_assessment(f"a{n}", _now()), "service": f"s{n}"} for n in range(25)])
    await module.process_cycle()
    assert core.snapshots == []  # their windows are open, and older
    module.gap_seconds = module._manager.gap_seconds = 0  # now they all close
    core.add(_verdict("breach", _now()))
    await module.process_cycle()
    assert core.snapshots == [["breach"]] + [[]] * 25


async def test_the_breaches_of_a_burst_are_summarised_at_the_same_time(monkeypatch):
    # One after another, a burst's summaries (up to 6 s each) take longer than
    # respond waits for a snapshot, and it opens the incidents without them.
    running = most = done = 0
    summarised_before_send = []

    async def summary(*_):
        nonlocal running, most, done
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        done += 1

    async def submit(_):
        summarised_before_send.append(done)
        return _TAKEN

    monkeypatch.setattr("nthlayer_workers.correlate.summary.generate_summary", summary)
    core = _Core()
    core.submit = submit
    core.add(*[{**_verdict(f"v{n:02}", _now()), "service": f"s{n:02}"} for n in range(25)])
    await CorrelateSessionModule(client=core).process_cycle()
    assert sorted(core.snapshots) == [[f"v{n:02}"] for n in range(25)]
    assert most == 20  # and no more than that
    assert summarised_before_send == [20] * 20 + [25] * 5  # the first do not wait for the rest


async def test_an_open_window_s_events_are_read_again_however_old(no_llm):
    # A window lasts up to 900 s, longer than late_seconds.
    core = _Core()
    module = CorrelateSessionModule(client=core, gap_seconds=1000)
    for ago in range(700, 0, -50):
        core.add(_assessment(f"a{ago}", _now(-ago)))
        await module.process_cycle()
    after = await _restarted(module, core)
    await after.process_cycle()
    (window,) = after._manager.open_windows.values()
    assert len(window.events) == 14


@pytest.mark.parametrize("polls", [1, 2])
async def test_every_open_window_s_events_are_read_again(no_llm, polls):
    # Read in one poll, newest first, b's window opens before the older one;
    # read in two, after it.
    core = _Core()
    module = CorrelateSessionModule(client=core, gap_seconds=1000)
    core.add(*[_assessment(f"a{ago}", _now(-ago)) for ago in range(400, 0, -50)])
    if polls == 2:
        await module.process_cycle()
    core.add({**_assessment("b", _now()), "service": "b"})
    await module.process_cycle()
    after = await _restarted(module, core)
    await after.process_cycle()
    assert sorted(len(w.events) for w in after._manager.open_windows.values()) == [1, 8]


async def test_a_restart_reads_an_open_window_s_events_again():
    # A window is saved without its events, so they must be read again for
    # its snapshot to hold them.
    core = _Core()
    now = datetime.now(UTC).isoformat()
    core.add(_assessment("open", now))
    module = CorrelateSessionModule(client=core)
    await module.process_cycle()
    after = await _restarted(module, core)
    await after.process_cycle()
    (window,) = after._manager.open_windows.values()
    assert [event.id for event in window.events] == ["open"]


async def test_a_burst_over_a_page_all_reaches_its_window(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    await module.process_cycle()
    core.add(*[_assessment(f"a{n}", _now(-1)) for n in range(1200)])
    core.add(_verdict("breach", _now()))
    await module.process_cycle()
    (sent,) = _posted(core)
    assert sent["data"]["event_count"] == 1201


@pytest.mark.parametrize("data", [None, "text"])
async def test_a_record_that_cannot_be_read_does_not_cost_the_others(no_llm, data):
    # Core requires an assessment's id, service, kind and created_at only.
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.add(_verdict("before", _now(-2)), {**_assessment("bad", _now(-1)), "data": data})
    with capture_logs() as logs:
        await module.process_cycle()
        await module.process_cycle()
    assert core.snapshots == [["before"]]
    assert [e["record_id"] for e in logs if e["event"] == "correlate_record_unreadable"] == ["bad"]


async def test_a_state_saved_by_9_0_goes_on_where_it_was(no_llm):
    # As 9.0.0's get_state wrote it: the cursor just before the open window's
    # event, the ids read since, and none of the window's.
    core = _Core()
    core.add(_assessment("before", _now(-300)), _assessment("open", _now(-30)),
             {**_assessment("closed", _now(-20)), "service": "b"})
    created = core.feed.records["assessment", "open"]["created_at"]
    cursor = datetime.fromisoformat(created) - timedelta(microseconds=1)
    module = CorrelateSessionModule(client=core)
    await module.restore_state({
        "component": "correlate",
        "cursor": cursor.isoformat(),
        "seen": {"closed": core.feed.records["assessment", "closed"]["created_at"]},
        "windows": {"svc:production": {"opened_at": created, "last_event_at": created,
                                       "event_count": 1, "has_trigger": False}},
    })
    core.add(*[{**_assessment(f"down{n}", _now(-10)), "service": "c"} for n in range(300)])
    await module.process_cycle()
    windows = {d.service: [e.id for e in w.events] for d, w in module._manager.open_windows.items()}
    assert windows == {"svc": ["open"], "c": [f"down{n}" for n in range(300)]}
    assert set(await module.get_state()) == {"feed", "windows"}


def test_correlate_is_not_woken_by_the_feed():
    # One cycle for each row would close a window at an incident's first
    # breach, and give each of the others a snapshot of its own.
    assert not hasattr(CorrelateSessionModule(client=_Core()), "wait_for_change")
