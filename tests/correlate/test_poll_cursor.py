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

import httpx
import pytest
from nthlayer_common.api_client import APIResult, CoreAPIClient
from structlog.testing import capture_logs

from nthlayer_workers.correlate.summary import SnapshotSummary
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
    module._advance_cursor()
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
        if result.ok:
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
    events = await module._poll_events()
    module._advance_cursor()
    return sorted(event.id for event in events)


async def test_a_breach_that_lands_after_a_later_event_was_polled_is_not_lost():
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows.append(_assessment("later", _at(10)))
    assert await _ids(module) == ["later"]
    core.rows.append(_verdict("breach", _at(5)))  # its first POST was refused
    assert await _ids(module) == ["breach"]


async def test_timestamps_that_do_not_parse_are_logged_and_left_out():
    core = _Core()
    core.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
    core.get_assessments = AsyncMock(side_effect=lambda kind, limit: APIResult(
        ok=True, status_code=200,
        data=[_assessment("a", _at(0)), _assessment("b", _at(1)), _assessment("bad", "not a time")] if kind == "slo_status" else []))
    module = CorrelateSessionModule(client=core)
    seen = []
    for cursor in ("garbage", None, _at(-60)):
        module._cursor, module._seen = cursor, {}
        with capture_logs() as logs:
            assert await _ids(module) == ["a", "b"]
        seen += [(e["count"], e["cursor_unparseable"]) for e in logs
                 if e["event"] == "correlate_cursor_timestamps_unparseable"]
    assert seen == [(2, True), (1, False), (1, False)]

    module._seen = {}
    core.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
    with capture_logs() as logs:
        await _ids(module)
    assert logs == []


async def test_a_restored_window_with_no_events_sends_no_snapshot(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    await module.restore_state({"windows": {"svc:production": {
        "opened_at": _now(-700), "last_event_at": _now(-600), "has_trigger": True}}})
    # Another service's window, closed after it in the same cycle, sends its own.
    core.rows.append({**_assessment("b", _now(-600)), "service": "b"})
    await module.process_cycle()
    assert module._manager.open_windows == {}
    (sent,) = _posted(core)
    assert sent["service"] == "b"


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
    await _ids(before)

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
        await _ids(module)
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
    core.rows += [_verdict("old", _now(-600)), {**_verdict("new", _now()), "service": "b"}]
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
    # respond and learn read past a snapshot older than their cursors.
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows.append(_verdict("first", _now()))
    core.submit.return_value = _REFUSED
    await module.process_cycle()
    core.rows.append({**_verdict("second", _now()), "service": "b"})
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
    core.rows.append(_verdict("bad", _now()))
    core.submit.return_value = APIResult(ok=False, status_code=status_code, error="refused")
    await module.process_cycle()
    core.submit.return_value = _TAKEN
    core.rows.append(_verdict("good", _now()))
    await module.process_cycle()
    assert [p["data"]["parent_ids"] for p in _posted(core)] == [["bad"], ["good"]]


async def test_an_unsent_snapshot_is_sent_after_a_restart(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows.append(_verdict("breach", _now()))
    core.submit.return_value = _REFUSED
    await module.process_cycle()

    core.submit.return_value = _TAKEN
    after = await _restarted(module, core)
    await after.process_cycle()
    await after.process_cycle()
    first, second = _posted(core)
    assert first == second


async def test_a_submit_that_raises_loses_no_snapshot(no_llm):
    # httpx.ReadError and the like pass through CoreAPIClient: core going
    # away with 25 windows closed, more than one round of summaries.
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows += [{**_verdict(f"v{n:02}", _now()), "service": f"s{n:02}"} for n in range(25)]
    core.submit.side_effect = httpx.ReadError("core went away")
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
    return clock


async def test_one_snapshot_core_cannot_store_does_not_hold_the_rest_for_good(no_llm, clock):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows.append(_verdict("bad", _now()))

    async def submit(envelope):
        bad = envelope["data"]["data"]["parent_ids"] == ["bad"]
        return APIResult(ok=False, status_code=500, error="http_500") if bad else _TAKEN

    core.submit = submit
    await module.process_cycle()
    core.rows.append(_verdict("good", _now()))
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
        core.rows.append(_verdict(breach, _now()))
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
        core.rows.append(_verdict(breach, _now()))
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
    core.rows.append(_verdict("breach", _now()))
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
    core.rows += [_verdict("bad", _now()), {**_verdict("good", _now()), "service": "b"}]
    await module.process_cycle()
    await module.process_cycle()
    assert core.snapshots == [["good"]]


async def test_a_breach_with_no_service_is_sent_and_holds_nothing_back(monkeypatch):
    # nthlayer_common's Verdict.service defaults to None, core stores the null.
    monkeypatch.setattr("nthlayer_workers.correlate.summary.structured_call",
                        lambda **_: SnapshotSummary(summary="s"))
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows += [{**_verdict("null", _now()), "service": None, "environment": None},
                  {**_verdict("good", _now()), "environment": "staging"}]
    await module.process_cycle()
    assert sorted((p["data"]["domain"]["service"], p["data"]["domain"]["environment"])
                  for p in _posted(core)) == [("svc", "staging"), ("unknown", "production")]
    sent = {p["service"]: p["data"]["nl_summary"]["summary"] for p in _posted(core)}
    assert sent == {"unknown": "s", "svc": "s"}


async def test_a_summary_that_raises_costs_only_the_summary(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows.append(_verdict("breach", _now()))
    no_llm.side_effect = TypeError("a bug")
    await module.process_cycle()
    (sent,) = _posted(core)
    assert (sent["data"]["parent_ids"], sent["data"]["nl_summary"]) == (["breach"], None)


async def test_an_event_that_cannot_be_ingested_does_not_cost_the_others(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core)
    core.rows += [{**_verdict("odd", _now()), "service": ["a", "list"]}, _verdict("good", _now())]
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
    core.rows += [event(failing, f"a{ago}", _now(-ago)) for ago in range(1900, 1200, -50)]
    await module.process_cycle()
    after = CorrelateSessionModule(client=core, gap_seconds=4000, max_duration_seconds=5000)
    await after.restore_state(json.loads(json.dumps(await module.get_state())))

    readable = getattr(core, read)

    async def one_fails(**params):
        if failing in params.values():
            return _REFUSED
        return await readable(**params)

    setattr(core, read, one_fails)
    # For just under the longest a window can last.
    for n in range(5):
        core.rows.append({**event(other, f"b{n}", _now()), "service": "b"})
        await after.process_cycle()
        clock.now += 1249
    clock.now -= 1249
    setattr(core, read, readable)
    await after.process_cycle()
    windows = {domain.service: w for domain, w in after._manager.open_windows.items()}
    assert len(windows["svc"].events) == 14


async def test_each_outage_of_a_read_holds_the_cursor(clock):
    # The second starts its own wait: a read worked in between. The other
    # reads all work, those made after this one too.
    core = _Core()
    module = CorrelateSessionModule(client=core)
    readable = core.get_verdicts

    async def no_breaches(*, verdict_type, **params):
        if verdict_type == "quality_breach":
            return _REFUSED
        return await readable(verdict_type=verdict_type, **params)

    core.get_verdicts = no_breaches
    await _ids(module)
    core.get_verdicts = readable
    await _ids(module)
    clock.now += 1000

    core.get_verdicts = no_breaches
    core.rows += [_verdict("breach", _at(0)), _assessment("newer", _at(200))]
    assert await _ids(module) == ["newer"]
    core.get_verdicts = readable
    assert await _ids(module) == ["breach"]


async def test_a_read_that_always_fails_does_not_hold_the_cursor_for_good(clock):
    core = _Core()
    core.get_assessments = AsyncMock(return_value=_REFUSED)
    module = CorrelateSessionModule(client=core)
    for minute in range(60):
        core.rows.append(_verdict(f"v{minute}", _at(60 * minute)))
        await _ids(module)
        clock.now += 60
    # Held for max_duration_seconds, then late_seconds behind as ever.
    assert sorted((await module.get_state())["seen"]) == ["v56", "v57", "v58", "v59"]


async def test_a_breach_s_snapshot_is_sent_before_the_others(no_llm):
    core = _Core()
    module = CorrelateSessionModule(client=core, gap_seconds=1000)
    # More than are summarised at once, so the breach goes in the first round.
    core.rows += [{**_assessment(f"a{n}", _now()), "service": f"s{n}"} for n in range(25)]
    await module.process_cycle()
    assert core.snapshots == []  # their windows are open, and older
    module.gap_seconds = module._manager.gap_seconds = 0  # now they all close
    core.rows.append(_verdict("breach", _now()))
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
    core.rows += [{**_verdict(f"v{n:02}", _now()), "service": f"s{n:02}"} for n in range(25)]
    await CorrelateSessionModule(client=core).process_cycle()
    assert sorted(core.snapshots) == [[f"v{n:02}"] for n in range(25)]
    assert most == 20  # and no more than that
    assert summarised_before_send == [20] * 20 + [25] * 5  # the first do not wait for the rest


async def test_an_open_window_s_events_are_read_again_however_old(no_llm):
    # A window lasts up to 900 s, longer than late_seconds.
    core = _Core()
    module = CorrelateSessionModule(client=core, gap_seconds=1000)
    for ago in range(700, 0, -50):
        core.rows.append(_assessment(f"a{ago}", _now(-ago)))
        await module.process_cycle()
    after = await _restarted(module, core)
    await after.process_cycle()
    (window,) = after._manager.open_windows.values()
    assert len(window.events) == 14


@pytest.mark.parametrize("polls", [1, 2])
async def test_every_open_window_holds_the_cursor(no_llm, polls):
    # Read in one poll, newest first, b's window opens before the older one;
    # read in two, after it.
    core = _Core()
    module = CorrelateSessionModule(client=core, gap_seconds=1000)
    core.rows += [_assessment(f"a{ago}", _now(-ago)) for ago in range(400, 0, -50)]
    if polls == 2:
        await module.process_cycle()
    core.rows.append({**_assessment("b", _now()), "service": "b"})
    await module.process_cycle()
    after = await _restarted(module, core)
    await after.process_cycle()
    assert sorted(len(w.events) for w in after._manager.open_windows.values()) == [1, 8]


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
