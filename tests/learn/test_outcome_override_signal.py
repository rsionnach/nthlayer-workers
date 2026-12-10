"""learn.outcome emits one calibration_signal for an operator override [opensrm-g6y4].

Fixture provenance. The overridden verdict is measure's own ``quality_breach``
from a real ``MeasureModule`` cycle (``_measure_verdicts``). ``_OverrideCore``
adds to ``_Core`` (test_outcome_sweeps.py) the three nthlayer-core 4.2.0
behaviours an override depends on (core 570cc53), each read from core's
source rather than from learn:

- ``POST /verdicts/{id}/override`` (``server.py`` ``post_verdict_override``,
  ``_override_child``, ``_child_of``): stores child ``override-<id>``, a common
  ``Verdict`` serialised by ``to_dict``: type ``outcome_resolution``,
  ``parent_ids=[<id>]``, relations ``reverses`` and ``outcome_of`` naming the
  original, ``outcome`` status ``overridden`` with an ``Override`` built as
  ``_build_override`` builds it under ``OVERRIDE_PRIVACY`` (pre-redacted, reason
  kept), ``created_at`` the event's own time in UTC, confidence 0.0, plus the
  legacy top-level ``outcome_status``, ``resolution`` and ``reasoning``. The
  original is never mutated.
- Every verdict read (``store.py`` ``_with_derived``: ``get_verdict``,
  ``query_verdicts``, ``descendants_of``): the original's ``outcome`` becomes
  that of its latest outcome child (``outcome_of`` relation, or a legacy
  ``outcome_resolution`` child in ``parent_ids`` with no ``outcome_of``), and
  each verdict carries ``derived = {reversed, outcome_in_effect_id}``;
  ``reversed`` is true when a ``reverses`` relation names it, or when its stored
  status is ``overridden`` and it names nothing by ``outcome_of`` or
  ``reverses`` (an override made in place by a core before opensrm-9pz6).
- ``POST /assessments`` (``server.py`` ``post_assessment``): an id core already
  holds is answered 409 ``duplicate``.

The core under these tests is 4.2.0; the sweeps' paging and bounds are those
test_outcome_sweeps.py cites.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import structlog
from nthlayer_common.api_client import APIResult
from nthlayer_common.verdicts.models import (
    Judgment,
    Outcome,
    Override,
    Producer,
    Relation,
    Subject,
    Verdict,
)
from nthlayer_common.verdicts.serialise import to_dict

from nthlayer_workers.learn.worker import LearnOutcomeModule
from tests.learn.test_outcome_absent_key import _measure_verdicts, _ok
from tests.learn.test_outcome_sweeps import _T0, _at, _Clock, _Core, _module

# nthlayer-core server.py OUTCOME_PRODUCER_SYSTEM.
_CORE_PRODUCER = "nthlayer-core"


def _override_child(original: dict, at: datetime) -> dict:
    """What core 4.2.0 stores for ``POST /verdicts/{id}/override``."""
    original_id = original["id"]
    recorded_at = at.astimezone(UTC)
    outcome = original.get("outcome")
    override = Override(
        by="reviewer@example.com",
        at=at,
        action="reject",
        reasoning="the breach was a scrape gap",
        original_action="flag",
        confidence_at_decision=1.0,
        source_system="override-adapter",
    )
    child = Verdict(
        id=f"override-{original_id}",
        version=1,
        timestamp=recorded_at,
        producer=Producer(system=_CORE_PRODUCER),
        subject=Subject(
            type="custom",
            ref=original_id,
            summary=f"Override of verdict {original_id}",
            service=original.get("service"),
        ),
        judgment=Judgment(action="custom", confidence=0.0,
                          reasoning="the breach was a scrape gap"),
        outcome=Outcome(
            status="overridden",
            resolution=outcome.get("resolution") if isinstance(outcome, dict) else None,
            override=override,
            closed_at=recorded_at,
        ),
        verdict_type="outcome_resolution",
        chain_depth=(original.get("chain_depth", 0) or 0) + 1,
        parent_ids=[original_id],
        service=original.get("service"),
        relations=[
            Relation(kind="reverses", id=original_id, target_kind="verdict"),
            Relation(kind="outcome_of", id=original_id, target_kind="verdict"),
        ],
    )
    record = to_dict(child)
    record["outcome_status"] = "overridden"
    record["resolution"] = record["outcome"].get("resolution")
    record["reasoning"] = "the breach was a scrape gap"
    return record


def _outcome_child(original: dict, status: str, at: datetime) -> dict:
    """What core 4.2.0 stores for ``POST /verdicts/{id}/outcome``
    (``server.py`` ``_outcome_child``): the body's status, an ``outcome_of``
    relation only, stamped at receipt (``at`` here)."""
    original_id = original["id"]
    child = Verdict(
        id=f"out-{original_id}",
        version=1,
        timestamp=at,
        producer=Producer(system=_CORE_PRODUCER),
        subject=Subject(
            type="custom",
            ref=original_id,
            summary=f"Outcome of verdict {original_id}",
            service=original.get("service"),
        ),
        judgment=Judgment(action="custom", confidence=0.0, reasoning=None),
        outcome=Outcome(status=status, resolution="Overridden by vrd-exec", closed_at=at),
        verdict_type="outcome_resolution",
        chain_depth=(original.get("chain_depth", 0) or 0) + 1,
        parent_ids=[original_id],
        service=original.get("service"),
        relations=[Relation(kind="outcome_of", id=original_id, target_kind="verdict")],
    )
    record = to_dict(child)
    record["outcome_status"] = status
    record["resolution"] = record["outcome"].get("resolution")
    record["reasoning"] = None
    return record


def _names(verdict: dict, kinds: set[str]) -> set[str]:
    relations = verdict.get("relations")
    if not isinstance(relations, list):
        return set()
    return {r["id"] for r in relations if isinstance(r, dict) and r.get("kind") in kinds}


class _OverrideCore(_Core):
    def __init__(self, verdicts: list[dict]):
        super().__init__(verdicts)
        self.assessment_ids: list[str] = []  # every POST /assessments, answered or not
        self.held: set[str] = set()
        self.assessment_down: APIResult | None = None
        self.verdict_reads: list[str] = []
        self.verdict_answer: APIResult | None = None

    def override(self, verdict_id: str, at: datetime) -> dict:
        child = _override_child(self._read(self.verdicts[verdict_id]), at)
        self.add(child)
        return child

    def override_in_place(self, verdict_id: str) -> None:
        """A core before opensrm-9pz6 set ``outcome`` on the original."""
        self.verdicts[verdict_id] = {
            **self.verdicts[verdict_id], "outcome": {"status": "overridden"},
        }

    # -- store.py _with_derived ----------------------------------------------

    def _outcome_children(self, verdict_id: str) -> list[dict]:
        children = []
        for v in self.verdicts.values():
            if verdict_id in _names(v, {"outcome_of"}) or (v.get("type") == "outcome_resolution"
                  and verdict_id in (v.get("parent_ids") or [])
                  and not _names(v, {"outcome_of"})):
                children.append(v)
        return children

    def _read(self, stored: dict) -> dict:
        verdict = copy.deepcopy(stored)
        vid = verdict["id"]
        reversed_ = any(vid in _names(v, {"reverses"}) for v in self.verdicts.values())
        stored_outcome = stored.get("outcome")
        if (isinstance(stored_outcome, dict) and stored_outcome.get("status") == "overridden"
                and not _names(stored, {"outcome_of", "reverses"})):
            reversed_ = True
        children = self._outcome_children(vid)
        in_effect = None
        if children:
            # Insertion order stands in for rowid; the stamps here never tie.
            in_effect = max(children, key=lambda c: c.get("created_at") or "")
            outcome = in_effect.get("outcome")
            verdict["outcome"] = (
                copy.deepcopy(outcome) if isinstance(outcome, dict)
                else {"status": in_effect.get("outcome_status"),
                      "resolution": in_effect.get("resolution")}
            )
        verdict["derived"] = {
            "reversed": reversed_,
            "outcome_in_effect_id": in_effect["id"] if in_effect else None,
        }
        return verdict

    async def get_verdicts(self, **kwargs) -> APIResult:
        result = await super().get_verdicts(**kwargs)
        return _ok([self._read(v) for v in result.data])

    async def get_descendants(self, verdict_id: str) -> APIResult:
        result = await super().get_descendants(verdict_id)
        if not result.ok:
            return result
        return _ok([self._read(v) for v in result.data])

    async def get_verdict(self, verdict_id: str) -> APIResult:
        self.verdict_reads.append(verdict_id)
        if self.verdict_answer is not None:
            return self.verdict_answer
        if verdict_id not in self.verdicts:
            return APIResult(ok=False, status_code=404, error="not_found")
        return _ok(self._read(self.verdicts[verdict_id]))

    async def submit_assessment(self, envelope: dict) -> APIResult:
        assessment = envelope["data"]
        self.assessment_ids.append(assessment["id"])
        if self.assessment_down is not None:
            return self.assessment_down
        if assessment["id"] in self.held:
            return APIResult(ok=False, status_code=409, error="duplicate")
        self.held.add(assessment["id"])
        self.signals.append(assessment)
        return _ok({"id": assessment["id"]}, status_code=201)

    def client(self) -> AsyncMock:  # type: ignore[override]
        client = super().client()
        client.get_verdict = AsyncMock(side_effect=self.get_verdict)
        return client


def _signal(verdict_id: str = "vrd-1") -> str:
    return f"cal-override-{verdict_id}"


@pytest.fixture
async def breach() -> dict:
    return (await _measure_verdicts())["quality_breach"]


async def _no_override_child(core: _OverrideCore) -> None:
    """The premise of a test about the original's own row: no override child
    is in either sweep's window when the original is met."""
    assert not any(v.get("type") == "outcome_resolution" for v in core.verdicts.values())


class TestTheOverrideChild:
    async def test_an_override_after_the_resolution_sweep_passed_emits_one_signal(self, breach):
        """The original was examined and found silent; the override comes later,
        so only the child is in the window. Learn reads the original for the
        confidence it expressed and emits [opensrm-g6y4]."""
        core = _OverrideCore([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)
        await module.process_cycle()
        assert core.lineage_reads == ["vrd-1"]
        assert core.signals == []

        core.override("vrd-1", _T0 + timedelta(hours=3))
        clock.now = _T0 + timedelta(hours=5)
        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.verdict_reads == ["vrd-1"]
        assert core.assessment_ids == [_signal()]
        [signal] = core.signals
        assert signal["kind"] == "calibration_signal"
        assert signal["service"] == breach["service"]
        assert signal["data"] == {
            "verdict_id": "vrd-1",
            "verdict_type": breach["type"],
            "expressed_confidence": breach["judgment"]["confidence"],
            "observed_outcome": "overridden",
            "calibration_delta": round(abs(breach["judgment"]["confidence"] - 0.0), 4),
            "resolution_path": "override",
            "producer_system": breach["producer"]["system"],
        }
        assert core.posts == []  # the override is the outcome; learn records none
        assert logs == []

    async def test_the_child_met_again_by_the_expiry_sweep_is_not_signalled_twice(self, breach):
        core = _OverrideCore([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)
        await module.process_cycle()
        core.override("vrd-1", _T0 + timedelta(hours=3))
        clock.now = _T0 + timedelta(hours=5)
        await module.process_cycle()
        assert len(core.signals) == 1

        clock.now = _T0 + timedelta(days=8)
        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        # Core's 409 says the signal is held: one signal, and nothing logged.
        assert [s["id"] for s in core.signals] == [_signal()]
        assert core.assessment_ids[1:] and set(core.assessment_ids) == {_signal()}
        assert logs == []

    async def test_a_reverses_relation_without_the_overridden_status_is_not_an_override(
        self, breach
    ):
        core = _OverrideCore([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)
        await module.process_cycle()
        child = core.override("vrd-1", _T0 + timedelta(hours=3))
        child["outcome"] = {**child["outcome"], "status": "confirmed"}
        clock.now = _T0 + timedelta(hours=5)

        await module.process_cycle()

        assert core.verdict_reads == []
        assert core.assessment_ids == []


    async def test_an_overridden_outcome_without_a_reverses_relation_is_not_an_override(
        self, breach
    ):
        """Learn's own divergence path posts ``outcome_status`` overridden for a
        verdict whose execution was overridden; core stores that as an
        ``outcome_of``-only child. It records an outcome, not an operator
        reversal of this verdict, so it gets no override signal."""
        core = _OverrideCore([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)
        await module.process_cycle()
        core.add(_outcome_child(core._read(core.verdicts["vrd-1"]), "overridden",
                                _T0 + timedelta(hours=3)))
        # The premise: the child is in the window and reads as overridden,
        # and the original reads overridden but not reversed.
        assert core._read(core.verdicts["out-vrd-1"])["outcome"]["status"] == "overridden"
        assert core._read(core.verdicts["vrd-1"])["derived"]["reversed"] is False
        clock.now = _T0 + timedelta(hours=5)

        await module.process_cycle()

        assert core.verdict_reads == []
        assert core.assessment_ids == []

    @pytest.mark.parametrize("confidence", [True, "0.9", None])
    async def test_a_confidence_that_is_not_a_number_is_sent_as_none(self, breach, confidence):
        """Core stores a verdict's judgment as its producer sent it."""
        original = _at(breach, "vrd-1", _T0)
        original["judgment"] = {**original["judgment"], "confidence": confidence}
        core = _OverrideCore([original])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)
        await module.process_cycle()
        core.override("vrd-1", _T0 + timedelta(hours=3))
        clock.now = _T0 + timedelta(hours=5)

        await module.process_cycle()

        [signal] = core.signals
        assert signal["data"]["expressed_confidence"] is None
        assert signal["data"]["calibration_delta"] is None
        assert signal["data"]["observed_outcome"] == "overridden"


class TestTheOverriddenVerdict:
    async def test_an_override_older_than_the_cursor_is_caught_at_the_expiry_sweep(self, breach):
        """The override's own time is before the resolution cursor (delivered
        late), so the child is never in that sweep's window. The expiry sweep
        meets the original, reads as reversed, and emits from that read."""
        core = _OverrideCore([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)
        await module.process_cycle()
        core.override("vrd-1", _T0 + timedelta(minutes=30))
        clock.now = _T0 + timedelta(hours=5)
        await module.process_cycle()
        assert core.assessment_ids == []  # the premise: the child was passed

        clock.now = _T0 + timedelta(days=7, hours=1)
        await module.process_cycle()

        # The original (T0) is met before its child (T0+30m): one POST, made
        # from the original's own read, and the child is skipped this cycle.
        assert core.assessment_ids == [_signal()]
        assert core.verdict_reads == []
        assert core.signals[0]["data"]["expressed_confidence"] == breach["judgment"]["confidence"]
        assert core.signals[0]["data"]["resolution_path"] == "override"
        assert core.posts == []

    async def test_an_override_made_in_place_by_an_older_core_gets_a_signal(self, breach):
        core = _OverrideCore([_at(breach, "vrd-1", _T0)])
        core.override_in_place("vrd-1")
        await _no_override_child(core)
        module = _module(core, _Clock(_T0 + timedelta(days=8)))

        await module.process_cycle()

        assert core.assessment_ids == [_signal()]
        assert core.signals[0]["data"]["observed_outcome"] == "overridden"
        assert core.lineage_reads == []
        assert core.posts == []

    async def test_a_resolved_verdict_that_was_not_overridden_gets_no_override_signal(
        self, breach
    ):
        core = _OverrideCore([_at(breach, "vrd-1", _T0)])
        await core.resolve_outcome("vrd-1", {"outcome_status": "confirmed"})
        core.posts.clear()
        module = _module(core, _Clock(_T0 + timedelta(days=8)))

        await module.process_cycle()

        assert core.assessment_ids == []


class TestCoreUnavailable:
    @pytest.mark.parametrize("status_code", [503, 0])
    async def test_a_signal_core_cannot_take_halts_the_sweep_at_the_original(
        self, breach, status_code
    ):
        """The backstop halts as the child path does: the expiry sweep stops at
        the overridden original and a later verdict is not examined."""
        core = _OverrideCore([
            _at(breach, "vrd-1", _T0),
            _at(breach, "vrd-2", _T0 + timedelta(minutes=1)),
        ])
        core.override_in_place("vrd-1")
        await _no_override_child(core)
        core.assessment_down = APIResult(ok=False, status_code=status_code, error="down")
        clock = _Clock(_T0 + timedelta(days=8))
        module = _module(core, clock)

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.assessment_ids[0] == _signal()
        assert "vrd-2" not in core.lineage_reads
        assert "override_signal_unavailable" in [e["event"] for e in logs]
        state = await module.get_state()
        assert datetime.fromisoformat(state["expiry_cursor"]) == _T0

        core.assessment_down = None
        clock.now += timedelta(minutes=1)
        await module.process_cycle()

        assert [s["id"] for s in core.signals] == [_signal()]
        assert "vrd-2" in core.lineage_reads

    async def _child_in_window(self, breach) -> tuple[_OverrideCore, _Clock, LearnOutcomeModule]:
        core = _OverrideCore([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock, expiry_threshold_days=0)
        await module.process_cycle()
        core.override("vrd-1", _T0 + timedelta(hours=3))
        # A pending verdict after the child: whether it is examined shows
        # whether the sweep went on past the child.
        core.add(_at(breach, "vrd-2", _T0 + timedelta(hours=3, minutes=1)))
        clock.now = _T0 + timedelta(hours=5)
        return core, clock, module

    @pytest.mark.parametrize("status_code", [503, 0])
    async def test_a_signal_core_cannot_take_halts_the_sweep_at_the_child(
        self, breach, status_code
    ):
        core, clock, module = await self._child_in_window(breach)
        core.assessment_down = APIResult(ok=False, status_code=status_code, error="down")

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert "vrd-2" not in core.lineage_reads
        assert core.signals == []
        assert [e["event"] for e in logs] == ["override_signal_unavailable"]
        state = await module.get_state()
        assert datetime.fromisoformat(state["cursor"]) == _T0 + timedelta(hours=3)

        core.assessment_down = None
        clock.now += timedelta(minutes=1)
        await module.process_cycle()

        assert [s["id"] for s in core.signals] == [_signal()]
        assert "vrd-2" in core.lineage_reads

    async def test_a_refused_signal_is_logged_and_passed(self, breach):
        core, _clock, module = await self._child_in_window(breach)
        core.assessment_down = APIResult(ok=False, status_code=422, error="invalid")

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert [e["event"] for e in logs] == ["override_signal_refused"]
        assert "vrd-2" in core.lineage_reads

    @pytest.mark.parametrize("status_code", [503, 0])
    async def test_an_original_core_cannot_read_halts_the_sweep_at_the_child(
        self, breach, status_code
    ):
        core, _clock, module = await self._child_in_window(breach)
        core.verdict_answer = APIResult(ok=False, status_code=status_code, error="down")

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.assessment_ids == []
        assert "vrd-2" not in core.lineage_reads
        assert [e["event"] for e in logs] == ["override_target_unreadable"]

    async def test_an_original_core_no_longer_holds_is_logged_and_passed(self, breach):
        core, _clock, module = await self._child_in_window(breach)
        core.verdict_answer = APIResult(ok=False, status_code=404, error="not_found")

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.assessment_ids == []
        assert "vrd-2" in core.lineage_reads
        assert [e["event"] for e in logs] == ["override_target_refused"]

    async def test_an_original_read_that_is_not_a_verdict_halts_the_sweep(self, breach):
        core, _clock, module = await self._child_in_window(breach)
        core.verdict_answer = _ok([])

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.assessment_ids == []
        assert "vrd-2" not in core.lineage_reads
        assert [e["event"] for e in logs] == ["override_target_unreadable"]

    async def test_an_override_that_raises_does_not_hold_the_rest(self, breach):
        core, _clock, module = await self._child_in_window(breach)
        module.client.get_verdict = AsyncMock(side_effect=RuntimeError("boom"))

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert [e["event"] for e in logs] == ["override_signal_failed"]
        assert "vrd-2" in core.lineage_reads
