"""A breach keeps its incident after respond has pruned it [opensrm-9rij].

Incident ids derive from the first breach that has no incident yet
(``worker_helpers.open_from_snapshot``). Were a pruned incident's breach to
count as new, a snapshot naming it beside a new one would take the old id, and
the old incident's stored verdicts with it.
"""
from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from nthlayer_workers.respond import worker as respond_worker
from nthlayer_workers.respond.types import IncidentState
from tests.respond.test_takeover import (
    BREACH,
    SNAPSHOT,
    _answers,
    _incident,
    _SharedCore,
    _worker,
)


def _snapshot(snap_id: str, *breach_ids: str) -> dict:
    snap = copy.deepcopy(SNAPSHOT)
    snap["id"] = snap_id
    snap["data"]["parent_ids"] = list(breach_ids)
    return snap


async def _pruned(core, *, restart: bool):
    """A module whose incident on ``vrd-breach-1`` has been closed and pruned."""
    module = _worker(core, _answers("first"))
    first = await module._open_incident_from_snapshot(SNAPSHOT)
    incident = _incident(module)
    incident.state = IncidentState.RESOLVED
    incident.updated_at = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    if restart:
        # Saved before the prune, as the save before an approved action is.
        state = json.loads(json.dumps(await module.get_state()))
        assert state["incidents"] == {}
        module = _worker(core, _answers("second"))
        await module.restore_state(state)
    else:
        module._prune_terminal_incidents()
    assert module._incidents == {}
    return module, first


@pytest.mark.parametrize("restart", [False, True])
async def test_a_new_breach_beside_a_pruned_one_opens_its_own_incident(restart):
    core = _SharedCore()
    module, first = await _pruned(core, restart=restart)
    await module._ingest_snapshot(_snapshot("csn-2", "vrd-breach-1", "vrd-breach-2"))
    second = _incident(module)
    assert second.id != first
    assert second.id == respond_worker.open_from_breach(
        {**BREACH, "id": "vrd-breach-2"}, module.config).id


@pytest.mark.parametrize("restart", [False, True])
async def test_a_pruned_incidents_triggers_open_nothing_again(restart):
    module, _ = await _pruned(_SharedCore(), restart=restart)
    await module._ingest_snapshot(_snapshot("csn-2", "vrd-breach-1"))
    await module._ingest_snapshot(_snapshot("csn-1"))
    module._breaches_waiting = {"vrd-breach-1": BREACH}
    await module._ingest_orphan_breaches()
    assert module._incidents == {}
    assert module._breaches_waiting == {}


async def test_the_newest_pruned_triggers_are_kept(monkeypatch):
    assert respond_worker.PRUNED_TRIGGERS_KEPT == 1000  # as docs/upgrading-9.0.md says
    monkeypatch.setattr(respond_worker, "PRUNED_TRIGGERS_KEPT", 3)
    module = _worker(_SharedCore(), _answers("first"))
    old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    for n in (1, 2):
        opened = await module._open_incident_from_snapshot(_snapshot(f"csn-{n}", f"vrd-{n}"))
        module._incidents[opened].state = IncidentState.RESOLVED
        module._incidents[opened].updated_at = old
        saved = (await module.get_state())["pruned_triggers"]
        module._prune_terminal_incidents()
        assert saved == module._pruned_triggers == (await module.get_state())["pruned_triggers"]
    assert module._pruned_triggers == ["vrd-1", "csn-2", "vrd-2"]


@pytest.mark.parametrize("saved", [False, True])
async def test_an_incident_that_comes_due_meanwhile_is_not_dropped_without_its_triggers(saved):
    """Whatever the clock does between two looks, an incident is either still
    held or its triggers are."""
    module = _worker(_SharedCore(), _answers("first"))
    opened = await module._open_incident_from_snapshot(SNAPSHOT)
    looks = iter([True])
    module._retained = lambda _context: next(looks, False)  # due from the second look on
    if saved:
        state = await module.get_state()
        held, triggers = state["incidents"], state.get("pruned_triggers", [])
    else:
        module._prune_terminal_incidents()
        held, triggers = module._incidents, module._pruned_triggers
    assert (opened in held) != ("vrd-breach-1" in triggers)


async def test_incidents_pruned_together_all_leave_their_triggers():
    module = _worker(_SharedCore(), _answers("first"))
    for n in (1, 2, 3):
        opened = await module._open_incident_from_snapshot(_snapshot(f"csn-{n}", f"vrd-{n}"))
        module._incidents[opened].state = IncidentState.FAILED
        module._incidents[opened].updated_at = "2026-01-01T00:00:00+00:00"
    saved = (await module.get_state())["pruned_triggers"]
    module._prune_terminal_incidents()
    assert module._pruned_triggers == saved == [
        "csn-1", "vrd-1", "csn-2", "vrd-2", "csn-3", "vrd-3"]


async def test_a_trigger_of_two_pruned_incidents_is_kept_once_as_the_newer():
    module, _ = await _pruned(_SharedCore(), restart=False)
    opened = await module._open_incident_from_snapshot(
        _snapshot("csn-2", "vrd-breach-1", "vrd-breach-2"))
    module._incidents[opened].state = IncidentState.RESOLVED
    module._incidents[opened].updated_at = "2026-01-01T00:00:00+00:00"
    module._prune_terminal_incidents()
    assert module._pruned_triggers == ["csn-1", "csn-2", "vrd-breach-1", "vrd-breach-2"]


async def test_an_incident_still_kept_is_not_among_the_pruned():
    module = _worker(_SharedCore(), _answers("first"))
    await module._open_incident_from_snapshot(SNAPSHOT)
    module._prune_terminal_incidents()
    # Left out, not empty: the state is then what 9.1.0 saves.
    assert set(await module.get_state()) == {
        "feed", "breaches_waiting", "cooldowns", "incidents"}


@pytest.mark.parametrize(("saved", "kept"), [
    (5, []), ("vrd-1", []), (None, []), ([{"id": "vrd-1"}, "vrd-2", None, "vrd-3"], ["vrd-2", "vrd-3"]),
])
async def test_damaged_pruned_triggers_do_not_stop_the_restore(saved, kept):
    module = _worker(_SharedCore(), _answers("first"))
    await module.restore_state({"feed": None, "pruned_triggers": saved})
    assert module._pruned_triggers == kept


async def test_a_state_saved_before_9_1_1_has_no_pruned_triggers():
    module, _ = await _pruned(_SharedCore(), restart=False)
    state = await module.get_state()
    del state["pruned_triggers"]
    restored = _worker(_SharedCore(), _answers("first"))
    await restored.restore_state(state)
    assert restored._pruned_triggers == []
