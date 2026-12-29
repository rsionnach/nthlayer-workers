"""What opens an incident, read from core's change feed [opensrm-iibu]. Core is
``core_feed.FeedCore``, read through common's own client.

A snapshot names its breaches in ``data.parent_ids`` (correlate's
``_build_snapshot``), so core always stores it after them."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.worker import RespondModule
from tests.core_feed import FeedCore


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def core() -> FeedCore:
    return FeedCore()


def _module(core: FeedCore) -> RespondModule:
    return RespondModule(client=core.client(), config=RespondConfig(fallback_threshold_seconds=60.0))


def _snapshot(core: FeedCore, sid: str, breaches: list[str], seconds_ago: float = 0) -> None:
    core.assessment(sid, _ago(seconds_ago), "correlation_snapshot", data={
        "domain": {"service": "svc", "environment": "production"}, "parent_ids": breaches})


def _triggers(module: RespondModule) -> list[list[str]]:
    return [i.trigger_verdict_ids for i in module._incidents.values()]


async def _restarted(module: RespondModule, core: FeedCore) -> RespondModule:
    after = _module(core)
    await after.restore_state(json.loads(json.dumps(await module.get_state())))
    return after


async def test_a_burst_of_snapshots_opens_every_incident(core):
    module = _module(core)
    await module._ingest_triggers()
    for n in range(150):
        core.verdict(f"vrd-{n}", _ago(1))
    for n in range(150):
        _snapshot(core, f"csn-{n}", [f"vrd-{n}"])
    await module._ingest_triggers()
    assert _triggers(module) == [[f"csn-{n}", f"vrd-{n}"] for n in range(150)]
    assert module._breaches_waiting == {}


async def test_a_snapshot_stored_after_a_later_one_opens_its_incident(core):
    module = _module(core)
    _snapshot(core, "csn-later", ["vrd-1"])
    await module._ingest_triggers()
    _snapshot(core, "csn-late", ["vrd-2"], seconds_ago=600)
    await module._ingest_triggers()
    assert _triggers(module) == [["csn-later", "vrd-1"], ["csn-late", "vrd-2"]]


async def test_a_snapshot_stored_between_the_two_first_lists_covers_its_breaches(core):
    listed, lists = core._list, []

    def then_store(*args):
        found = listed(*args)
        lists.append(args)
        if len(lists) == 1:
            core.verdict("vrd-1", _ago(100))  # older than the fallback waits
            core.verdict("vrd-2", _ago(100))
            _snapshot(core, "csn", ["vrd-1", "vrd-2"])
        return found

    core._list = then_store
    module = _module(core)
    for _ in range(3):
        await module._ingest_triggers()
    (triggers,) = _triggers(module)
    assert triggers[0] == "csn" and set(triggers) == {"csn", "vrd-1", "vrd-2"}


async def test_a_breach_is_as_old_as_its_time_says_whatever_the_utc_offset(core):
    module = _module(core)
    for vid, seconds, offset in (("due", 100, 5), ("new", 10, -5)):
        at = datetime.now(UTC) - timedelta(seconds=seconds)
        core.verdict(vid, at.astimezone(timezone(timedelta(hours=offset))).isoformat())
    await module._ingest_triggers()
    assert _triggers(module) == [["due"]]


async def test_a_breach_time_with_no_zone_is_utc(core):
    module = _module(core)
    core.verdict("due", _ago(100).removesuffix("+00:00"))
    core.verdict("new", _ago(10).removesuffix("+00:00"))
    await module._ingest_triggers()
    assert _triggers(module) == [["due"]]


async def test_a_saved_breach_that_is_not_one_is_left_out(core):
    module = _module(core)
    core.verdict("due", _ago(59))
    await module._ingest_triggers()
    state = await module.get_state()
    state["breaches_waiting"]["damaged"] = "text"
    after = _module(core)
    await after.restore_state(state)
    assert list(after._breaches_waiting) == ["due"]


async def test_a_snapshot_takes_every_breach_it_names_out_of_waiting(core):
    module = _module(core)
    await module._ingest_triggers()
    for n in range(3):
        core.verdict(f"vrd-{n}", _ago(1))
    await module._ingest_triggers()
    assert len(module._breaches_waiting) == 3
    _snapshot(core, "csn", ["vrd-0", "vrd-1", "vrd-2"])
    await module._ingest_triggers()
    assert module._breaches_waiting == {}


async def test_a_breach_waits_for_its_snapshot_then_opens_an_incident_of_its_own(core):
    module = _module(core)
    await module._ingest_triggers()
    core.verdict("covered", _ago(59))
    core.verdict("orphan", _ago(59))
    await module._ingest_triggers()
    assert _triggers(module) == []
    _snapshot(core, "csn-1", ["covered"])
    for breach in module._breaches_waiting.values():
        breach["created_at"] = _ago(61)
    await module._ingest_triggers()
    assert _triggers(module) == [["csn-1", "covered"], ["orphan"]]


async def test_a_burst_of_orphan_breaches_opens_every_incident_oldest_first(core):
    module = _module(core)
    await module._ingest_triggers()
    for n in range(150):
        core.verdict(f"vrd-{n}", _ago(100 + n))
    await module._ingest_triggers()
    assert _triggers(module) == [[f"vrd-{n}"] for n in reversed(range(150))]


async def test_a_waiting_breach_survives_a_restart(core):
    module = _module(core)
    for vid in ("covered-1", "covered-2", "orphan-1", "orphan-2"):
        core.verdict(vid, _ago(59))
    await module._ingest_triggers()
    after = await _restarted(module, core)
    for breach in after._breaches_waiting.values():
        breach["created_at"] = _ago(61)
    _snapshot(core, "csn-1", ["covered-1", "covered-2"])
    await after._ingest_triggers()
    # The snapshot's order of its breaches does not matter.
    (first, *orphans) = _triggers(after)
    assert (first[0], sorted(first[1:])) == ("csn-1", ["covered-1", "covered-2"])
    assert orphans == [["orphan-1"], ["orphan-2"]]


async def test_a_breach_is_not_taken_for_an_orphan_while_rows_are_unread(core, monkeypatch):
    # Its snapshot may be among them.
    monkeypatch.setattr("nthlayer_workers.change_feed.MAX_ROWS_PER_READ", 2)
    module = _module(core)
    await module._ingest_triggers()
    core.verdict("vrd-1", _ago(600))
    core.verdict("vrd-2", _ago(600))
    _snapshot(core, "csn-1", ["vrd-1", "vrd-2"])
    await module._ingest_triggers()
    assert _triggers(module) == []
    await module._ingest_triggers()
    assert _triggers(module) == [["csn-1", "vrd-1", "vrd-2"]]


async def test_a_breach_is_not_taken_for_an_orphan_while_core_does_not_answer(core):
    module = _module(core)
    core.verdict("vrd-1", _ago(59))
    await module._ingest_triggers()
    _snapshot(core, "csn-1", ["vrd-1"])
    module._breaches_waiting["vrd-1"]["created_at"] = _ago(61)
    core.fail["/events"] = 503
    await module._ingest_triggers()
    assert _triggers(module) == []
    core.fail.clear()
    await module._ingest_triggers()
    assert _triggers(module) == [["csn-1", "vrd-1"]]


async def test_nothing_is_opened_again_once_its_incident_is_pruned(core):
    module = _module(core)
    await module._ingest_triggers()
    core.verdict("orphan", _ago(100))
    core.verdict("covered", _ago(100))
    _snapshot(core, "csn-1", ["covered"])
    await module._ingest_triggers()
    assert len(module._incidents) == 2
    module._incidents.clear()
    await module._ingest_triggers()
    after = await _restarted(module, core)  # which lists again
    await after._ingest_triggers()
    assert (_triggers(module), _triggers(after)) == ([], [])


@pytest.mark.parametrize("ids_kept", [True, False], ids=["9.0", "before 8.1"])
async def test_the_cursors_9_0_saved_are_taken_up(core, ids_kept):
    # As Cursors.to_dict wrote them: the latest snapshot and breach read, and
    # from 8.1 the ids of the breaches up to 180 seconds before that one.
    core.verdict("opened", _ago(400))
    core.verdict("latest", _ago(300))
    _snapshot(core, "handled", [], seconds_ago=350)
    cursors = {"snapshot_after": core.records["assessment", "handled"]["created_at"],
               "breach_after": core.records["verdict", "latest"]["created_at"]}
    if ids_kept:
        cursors["breaches_read"] = {
            vid: core.records["verdict", vid]["created_at"] for vid in ("opened", "latest")}
    core.verdict("late", _ago(450))
    core.verdict("down", _ago(200))
    _snapshot(core, "csn-down", ["gone"], seconds_ago=190)
    module = _module(core)
    await module.restore_state({"component": "respond", "cursors": cursors, "incidents": {}})
    await module._ingest_triggers()
    late = [["late"]] if ids_kept else []  # before 8.1 it was lost, as it was then
    assert _triggers(module) == [["csn-down", "gone"], *late, ["down"]]
    assert "cursors" not in await module.get_state()


async def test_a_breach_too_old_for_the_ids_9_0_kept_is_not_opened_again(core):
    core.verdict("opened", _ago(500))  # 200 seconds before the latest
    core.verdict("latest", _ago(300))
    latest = core.records["verdict", "latest"]["created_at"]
    module = _module(core)
    await module.restore_state(
        {"cursors": {"breach_after": latest, "breaches_read": {"latest": latest}}})
    await module._ingest_triggers()
    assert _triggers(module) == []


async def test_a_zero_time_neither_stops_a_restore_nor_a_cycle(core):
    zero = "0001-01-01T00:00:00Z"
    core.verdict("zero", zero)
    module = _module(core)
    await module.restore_state({"cursors": {"breach_after": zero, "breaches_read": {"x": zero}}})
    core.verdict("down", _ago(200))
    await module._ingest_triggers()
    assert _triggers(module) == [["down"]]


@pytest.mark.parametrize("wakes", ["snapshot", "approval"])
async def test_a_snapshot_or_an_approval_wakes_it(core, wakes):
    module = _module(core)
    await module._ingest_triggers()
    waiting = asyncio.create_task(module.wait_for_change())
    # Its own writes among them, which must not wake it again.
    core.verdict("vrd-1", _ago(1))
    core.verdict("trg-1", _ago(1), "triage")
    core.assessment("slo-1", _ago(1))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    if wakes == "snapshot":
        _snapshot(core, "csn-1", ["vrd-1"])
    else:
        core.verdict("approval-1", _ago(1), "approval")
    async with asyncio.timeout(2):
        await waiting
