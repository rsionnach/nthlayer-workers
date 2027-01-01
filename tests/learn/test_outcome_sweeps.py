"""learn.outcome's two sweeps: resolve at the minimum age, expire at the expiry age [opensrm-lpbi].

Fixture provenance. The verdicts are measure's own ``quality_breach``, taken
from a real ``MeasureModule`` cycle (``_measure_verdicts``) and re-stamped with
an id and a creation time. ``_Core`` adds to ``_FakeCore`` the three behaviours
of nthlayer-core these sweeps depend on, each read from core's source rather
than from learn:

- ``GET /verdicts`` (``store.py`` ``query_verdicts``, core 4.1.0): ``created_at >=
  created_after`` and ``created_at <= created_before``, both inclusive,
  ``ORDER BY created_at <dir>, id <dir> LIMIT ?`` with ``<dir>`` from
  ``order`` (``asc`` or ``desc``, default ``desc``). The comparison is on text: the column holds
  ``created_at`` as the producer sent it and each bound is normalised by
  ``_normalise_timestamp``. That is core before 5.1.1; later ones compare
  instants [opensrm-urxy]. Most stamps here are the ``+00:00`` ISO form that
  measure writes, for which text order is time order. ``server.py`` caps ``limit`` at ``LIMIT_CAP``
  (1000).
- ``POST /verdicts/{id}/outcome`` (``server.py`` ``post_verdict_outcome``):
  creates ``out-<id>`` and never mutates the original; a second POST for the
  same verdict is answered 409 ``duplicate``.
- ``POST /verdicts/{id}/override`` (``server.py`` ``post_verdict_override``)
  before core 4.2.0 sets the original's ``outcome`` in place, and core's
  reads carry no ``derived`` block. Core 4.2.0's override child and derived
  reads are modelled in test_outcome_override_signal.py [opensrm-g6y4].
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog
from nthlayer_common.api_client import APIResult, CoreAPIClient
from nthlayer_common.verdicts import VALID_RELATION_KINDS

from nthlayer_workers.learn.worker import LearnOutcomeModule
from tests.learn.test_outcome_absent_key import _FakeCore, _measure_verdicts, _ok

# nthlayer-core server.py: LIMIT_CAP.
_CORE_LIMIT_CAP = 1000

_T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

_NOT_OUTCOME_KINDS = sorted(VALID_RELATION_KINDS - {"outcome_of", "reverses"})
# annotates, cause, evidence, trigger at common 5.21.0: an empty list would
# collect nothing and pass.
assert len(_NOT_OUTCOME_KINDS) >= 4, _NOT_OUTCOME_KINDS


def _unavailable() -> APIResult:
    return APIResult(ok=False, status_code=503, error="unavailable")


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _core_normalised(bound: str) -> str:
    """nthlayer-core store.py ``_normalise_timestamp``, for a bound that parses."""
    parsed = datetime.fromisoformat(bound)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).isoformat()


class _Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _Core(_FakeCore):
    def __init__(self, verdicts: list[dict]):
        super().__init__(verdicts)
        self.down_with = _unavailable()
        self.lineage_reads: list[str] = []
        self.posts: list[tuple[str, dict]] = []
        self.queries: list[dict] = []
        self.signals: list[dict] = []
        self.lineage_down = False
        self.outcome_down = False

    async def get_verdicts(
        self, *, created_after=None, created_before=None, limit=100, order=None, **_
    ) -> APIResult:
        assert limit <= _CORE_LIMIT_CAP
        assert order in (None, "asc", "desc")  # common raises on anything else
        self.queries.append(
            {"created_after": created_after, "created_before": created_before, "order": order}
        )
        # Core compares text: created_at as its producer sent it against the
        # bound normalised to an ISO string, and orders by that text.
        after = None if created_after is None else _core_normalised(created_after)
        before = None if created_before is None else _core_normalised(created_before)
        rows = [
            v for v in self.verdicts.values()
            if (after is None or v["created_at"] >= after)
            and (before is None or v["created_at"] <= before)
        ]
        rows.sort(key=lambda v: (v["created_at"], v["id"]), reverse=order != "asc")
        return _ok([self._read(v) for v in rows[:limit]])

    async def get_descendants(self, verdict_id: str) -> APIResult:
        if self.lineage_down:
            return self.down_with
        self.lineage_reads.append(verdict_id)
        return await super().get_descendants(verdict_id)

    async def resolve_outcome(self, verdict_id: str, body: dict) -> APIResult:
        if self.outcome_down:
            return self.down_with
        if f"out-{verdict_id}" in self.verdicts:
            return APIResult(ok=False, status_code=409, error="duplicate")
        self.posts.append((verdict_id, body))
        return await super().resolve_outcome(verdict_id, body)

    async def submit_assessment(self, envelope: dict) -> APIResult:
        self.signals.append(envelope["data"])
        return _ok(status_code=201)

    def add(self, verdict: dict) -> None:
        self.verdicts[verdict["id"]] = verdict

    def override_in_place(self, verdict_id: str) -> None:
        self.verdicts[verdict_id] = {**self.verdicts[verdict_id], "outcome": {"status": "overridden"}}

    def client(self) -> AsyncMock:  # type: ignore[override]
        client = AsyncMock()
        client.get_verdicts = AsyncMock(side_effect=self.get_verdicts)
        client.get_descendants = AsyncMock(side_effect=self.get_descendants)
        client.resolve_outcome = AsyncMock(side_effect=self.resolve_outcome)
        client.submit_assessment = AsyncMock(side_effect=self.submit_assessment)
        return client

    def posted(self, status: str) -> list[str]:
        return [vid for vid, body in self.posts if body["outcome_status"] == status]


@pytest.fixture
async def breach() -> dict:
    return (await _measure_verdicts())["quality_breach"]


def _at(template: dict, verdict_id: str, created_at: datetime) -> dict:
    return {**template, "id": verdict_id, "created_at": created_at.isoformat()}


def _module(core: _Core, clock: _Clock, **kwargs) -> LearnOutcomeModule:
    return LearnOutcomeModule(client=core.client(), clock=clock, **kwargs)


def _execution(verdict_id: str, parent_id: str, created_at: datetime) -> dict:
    return {"id": verdict_id, "type": "execution", "service": "fraud-detect",
            "created_at": created_at.isoformat(), "parent_ids": [parent_id],
            "outcome": {"status": "confirmed"}}


class TestExpiryIsReachedInSteadyState:
    async def test_a_pending_verdict_is_expired_when_it_reaches_the_expiry_age(self, breach):
        """Seen at about 1h old with nothing to resolve it, then again at 7 days."""
        core = _Core([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=1, minutes=1))
        module = _module(core, clock)

        await module.process_cycle()
        assert core.lineage_reads == ["vrd-1"]
        assert core.posts == []

        clock.now = _T0 + timedelta(days=3)
        await module.process_cycle()
        assert core.lineage_reads == ["vrd-1"]

        clock.now = _T0 + timedelta(days=7, minutes=1)
        await module.process_cycle()
        assert core.posted("expired") == ["vrd-1"]
        assert core.signals == []

    async def test_a_verdict_short_of_the_expiry_age_is_not_expired(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)
        await module.process_cycle()

        clock.now = _T0 + timedelta(days=7) - timedelta(minutes=1)
        await module.process_cycle()

        assert core.posts == []

    async def test_a_signal_that_arrived_late_is_recorded_instead_of_an_expiry(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)
        await module.process_cycle()

        core.add(_execution("vrd-exec", "vrd-1", _T0 + timedelta(days=2)))
        clock.now = _T0 + timedelta(days=7, minutes=1)
        await module.process_cycle()

        assert core.posted("confirmed") == ["vrd-1"]
        assert core.posted("expired") == []
        assert [s["data"]["verdict_id"] for s in core.signals] == ["vrd-1"]

    async def test_an_expiry_threshold_of_zero_expires_nothing(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(days=30))
        module = _module(core, clock, expiry_threshold_days=0)

        await module.process_cycle()
        await module.process_cycle()

        assert core.posts == []
        assert "expiry_cursor" not in await module.get_state()

    async def test_a_verdict_younger_than_the_threshold_is_never_expired_whatever_core_returns(self, breach):
        """The expiry sweep trusts the verdict's own age, not the window it asked for."""
        verdict = _at(breach, "vrd-1", _T0)
        core = _Core([verdict])
        client = core.client()
        client.get_verdicts = AsyncMock(return_value=_ok([verdict]))
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(days=2)))

        await module.process_cycle()

        assert core.posts == []


class TestAResolvedVerdictIsLeftAlone:
    async def test_expired_once_then_never_posted_again(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(days=8))
        module = _module(core, clock)

        for _ in range(3):
            await module.process_cycle()
            clock.now += timedelta(minutes=1)

        assert core.posted("expired") == ["vrd-1"]
        client = module.client
        assert client.resolve_outcome.await_count == 1

    async def test_its_own_resolution_record_is_not_a_confirmation(self, breach):
        """Core holds out-<id>: nothing is posted and no signal is emitted."""
        core = _Core([_at(breach, "vrd-1", _T0)])
        await core.resolve_outcome("vrd-1", {"outcome_status": "partial"})
        core.posts.clear()
        module = _module(core, _Clock(_T0 + timedelta(hours=2)))

        await module.process_cycle()

        module.client.resolve_outcome.assert_not_awaited()
        assert core.signals == []

    async def test_the_resolution_record_wins_over_a_later_execution(self, breach):
        """Checked first: a resolved verdict is not re-read as confirmed by lineage."""
        core = _Core([_at(breach, "vrd-1", _T0)])
        await core.resolve_outcome("vrd-1", {"outcome_status": "expired"})
        core.add(_execution("vrd-exec", "vrd-1", _T0 + timedelta(minutes=5)))
        module = _module(core, _Clock(_T0 + timedelta(hours=2)))

        await module.process_cycle()

        module.client.resolve_outcome.assert_not_awaited()
        assert core.signals == []

    async def test_a_409_is_already_resolved_not_a_failure(self, breach):
        """Another writer resolved it between the lineage read and the POST."""
        core = _Core([_at(breach, "vrd-1", _T0), _at(breach, "vrd-2", _T0 + timedelta(minutes=1))])
        core.add(_execution("vrd-exec-1", "vrd-1", _T0 + timedelta(minutes=2)))
        core.add(_execution("vrd-exec-2", "vrd-2", _T0 + timedelta(minutes=3)))
        client = core.client()
        answers = [APIResult(ok=False, status_code=409, error="duplicate")]

        async def _resolve(verdict_id, body):
            return answers.pop() if answers else await core.resolve_outcome(verdict_id, body)

        client.resolve_outcome = AsyncMock(side_effect=_resolve)
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(hours=2)))

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.posted("confirmed") == ["vrd-2"]
        assert [s["data"]["verdict_id"] for s in core.signals] == ["vrd-2"]
        assert logs == [{"event": "outcome_resolution_sweep", "log_level": "info", "lineage_reads": 2}]

    async def test_resolved_after_the_page_was_read_is_left_alone(self, breach):
        """Core's read of the page said pending; by the lineage read another
        writer had stored out-<id>. The lineage read finds it naming the
        verdict by outcome_of, so nothing is posted or signalled, though an
        execution would confirm it [opensrm-i0jq]."""
        core = _Core([_at(breach, "vrd-1", _T0)])
        core.add(_execution("vrd-exec", "vrd-1", _T0 + timedelta(minutes=5)))
        client = core.client()
        page_read = client.get_verdicts.side_effect

        async def _then_resolved(**kwargs):
            page = await page_read(**kwargs)
            if "out-vrd-1" not in core.verdicts:
                await core.resolve_outcome("vrd-1", {"outcome_status": "expired"})
                core.posts.clear()
            return page

        client.get_verdicts = AsyncMock(side_effect=_then_resolved)
        # The resolution sweep alone, so its page read is the one raced.
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(hours=2)),
                                    expiry_threshold_days=0)

        await module.process_cycle()

        assert core.lineage_reads == ["vrd-1"]
        client.resolve_outcome.assert_not_awaited()
        assert core.signals == []

    # Every relation kind but the two only outcome children carry (common's
    # RELATION_RULES): a descendant naming the verdict by one of these is not
    # its outcome, and its own type decides what it says.
    @pytest.mark.parametrize("kind", _NOT_OUTCOME_KINDS)
    async def test_a_descendant_naming_it_otherwise_is_not_its_outcome(self, breach, kind):
        core = _Core([_at(breach, "vrd-1", _T0)])
        execution = _execution("vrd-exec", "vrd-1", _T0 + timedelta(minutes=5))
        core.add({**execution,
                  "relations": [{"kind": kind, "id": "vrd-1", "target_kind": "verdict"}]})
        module = _module(core, _Clock(_T0 + timedelta(hours=2)))

        await module.process_cycle()

        assert core.posted("confirmed") == ["vrd-1"]

    async def test_a_verdict_overridden_in_place_is_not_resolved_again(self, breach):
        """Read from a core before 4.2.0, with no ``derived`` block: the
        override is the outcome, so nothing is read, posted or signalled."""
        core = _Core([_at(breach, "vrd-1", _T0)])
        core.derives = False
        core.override_in_place("vrd-1")
        module = _module(core, _Clock(_T0 + timedelta(days=8)))

        await module.process_cycle()

        assert core.lineage_reads == []
        assert core.posts == []
        assert core.signals == []

    async def test_a_childs_resolution_record_does_not_resolve_its_parent(self):
        """An autonomy_change stored before opensrm-hq2z (workers 4.x and
        5.0.x) names its quality_breach in parent_ids, so the change's out-
        record is a descendant of the breach (core's lineage is transitive).
        The breach is still unresolved. Since hq2z the breach is a cause
        relation only; core keeps the old rows."""
        verdicts = await _measure_verdicts("stored_legacy")
        breach = _at(verdicts["quality_breach"], verdicts["quality_breach"]["id"], _T0)
        change = _at(verdicts["autonomy_change"], verdicts["autonomy_change"]["id"], _T0)
        core = _Core([breach, change])
        await core.resolve_outcome(change["id"], {"outcome_status": "expired"})
        core.posts.clear()
        # The premise: the change's resolution record is in the breach's
        # lineage. Without it the breach expires whether or not learn tells
        # the two records apart, and the test would prove nothing.
        assert change["parent_ids"] == [breach["id"]]
        # The base read: _Core's override would count this as learn's read.
        lineage = (await _FakeCore.get_descendants(core, breach["id"])).data
        assert f"out-{change['id']}" in {d["id"] for d in lineage}
        module = _module(core, _Clock(_T0 + timedelta(days=8)))

        await module.process_cycle()

        assert core.posted("expired") == [breach["id"]]


class TestOldestFirstAndTruncation:
    def _backlog(self, breach: dict, count: int, *, step: timedelta) -> list[dict]:
        return [_at(breach, f"vrd-{n:05d}", _T0 + n * step) for n in range(count)]

    @pytest.mark.parametrize("cursor", [None, (_T0 - timedelta(hours=1)).isoformat()])
    async def test_a_window_larger_than_a_page_is_worked_from_its_old_end(self, breach, cursor):
        verdicts = self._backlog(breach, 2500, step=timedelta(seconds=10))
        core = _Core(verdicts)
        module = _module(core, _Clock(_T0 + timedelta(days=1)), expiry_threshold_days=0)
        await module.restore_state({"cursor": cursor} if cursor else None)

        seen: list[str] = []
        for _ in range(40):
            before = len(core.lineage_reads)
            await module.process_cycle()
            cycle = core.lineage_reads[before:]
            # Within a cycle: oldest first, and a contiguous run of the backlog.
            assert cycle == sorted(cycle)
            fresh = [vid for vid in cycle if vid not in set(seen)]
            assert fresh == [v["id"] for v in verdicts[len(seen):len(seen) + len(fresh)]]
            seen.extend(fresh)
            # Never past a truncated page: nothing unexamined is older than the cursor.
            cursor_now = (await module.get_state()).get("cursor")
            if cursor_now and len(seen) < len(verdicts):
                assert _instant(cursor_now) <= _instant(verdicts[len(seen)]["created_at"])
            if len(seen) == len(verdicts):
                break

        assert seen == [v["id"] for v in verdicts]

    async def test_a_window_that_fits_one_page_is_processed_oldest_first(self, breach):
        verdicts = self._backlog(breach, 5, step=timedelta(minutes=1))
        core = _Core(list(reversed(verdicts)))
        module = _module(core, _Clock(_T0 + timedelta(hours=3)))

        await module.process_cycle()

        assert core.lineage_reads == [v["id"] for v in verdicts]
        assert len(core.queries) == 2  # one query per sweep

    async def test_a_page_with_no_candidates_still_advances_the_cursor(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        core.override_in_place("vrd-1")
        clock = _Clock(_T0 + timedelta(hours=3))
        module = _module(core, clock)

        await module.process_cycle()

        assert _instant((await module.get_state())["cursor"]) == clock.now - timedelta(hours=1)

    async def test_a_full_page_inside_one_instant_is_not_passed(self, breach):
        """A page of verdicts sharing one created_at, and no cursor: no cursor
        can step past them without dropping some. Nothing is read, no cursor
        is set, and every cycle says so [opensrm-6imd]."""
        verdicts = [_at(breach, f"vrd-{n:05d}", _T0) for n in range(_CORE_LIMIT_CAP)]
        core = _Core(verdicts)
        clock = _Clock(_T0 + timedelta(hours=3))
        module = _module(core, clock, expiry_threshold_days=0)

        with structlog.testing.capture_logs() as logs:
            for _ in range(4):
                await module.process_cycle()
                clock.now += timedelta(minutes=1)

        assert core.lineage_reads == []
        assert await module.get_state() == {}
        assert [e["event"] for e in logs] == ["outcome_page_unadvanceable"] * 4


class TestExpiryCap:
    async def test_expiries_are_capped_per_cycle_and_the_rest_follow(self, breach):
        verdicts = [_at(breach, f"vrd-{n:05d}", _T0 + timedelta(seconds=n)) for n in range(250)]
        core = _Core(verdicts)
        clock = _Clock(_T0 + timedelta(days=8))
        module = _module(core, clock, max_expiries_per_cycle=100)

        counts = []
        logged = []
        for _ in range(4):
            before = len(core.posts)
            with structlog.testing.capture_logs() as logs:
                await module.process_cycle()
            counts.append(len(core.posts) - before)
            logged.append([e for e in logs if e["event"] == "outcome_expiry_sweep"])
            clock.now += timedelta(minutes=1)

        assert counts == [100, 100, 50, 0]
        assert core.posted("expired") == [v["id"] for v in verdicts]
        assert [[(e["lineage_reads"], e["expired"], e["capped"]) for e in cycle] for cycle in logged] == [
            [(100, 100, True)], [(100, 100, True)], [(50, 50, False)], [],
        ]

    async def test_a_cap_above_a_page_expires_what_the_page_holds(self, breach):
        """A full page leaves its last instant to the next read, hence 999."""
        verdicts = [_at(breach, f"vrd-{n:05d}", _T0 + timedelta(seconds=n)) for n in range(1100)]
        core = _Core(verdicts)
        module = _module(core, _Clock(_T0 + timedelta(days=8)), max_expiries_per_cycle=5000)

        await module.process_cycle()
        assert core.posted("expired") == [v["id"] for v in verdicts[:999]]
        await module.process_cycle()
        assert core.posted("expired") == [v["id"] for v in verdicts]


class TestWhatASweepSaysItRead:
    """A sweep's time goes on its lineage reads, one request each: their count
    beside the runner's cycle_complete says why a cycle was slow [opensrm-sacr]."""

    @staticmethod
    async def _said(core: _Core, clock: _Clock, **kwargs) -> tuple[int, list[dict]]:
        """The lineage reads of one cycle, and what its sweeps logged."""
        before = len(core.lineage_reads)
        with structlog.testing.capture_logs() as logs:
            await _module(core, clock, **kwargs).process_cycle()
        said = [e for e in logs if e["event"] in ("outcome_expiry_sweep", "outcome_resolution_sweep")]
        assert all(e.pop("log_level") == "info" for e in said)
        return len(core.lineage_reads) - before, said

    async def test_each_sweep_counts_its_own(self, breach):
        """Three past expiry, one with an execution; two past the minimum age only."""
        old = [_at(breach, f"vrd-old{n}", _T0 + timedelta(seconds=n)) for n in range(3)]
        new = [_at(breach, f"vrd-new{n}", _T0 + timedelta(days=8, seconds=n)) for n in range(2)]
        core = _Core([*old, *new, _execution("vrd-exec", "vrd-old1", _T0 + timedelta(days=1))])

        reads, said = await self._said(core, _Clock(_T0 + timedelta(days=9)))

        assert said == [
            {"event": "outcome_expiry_sweep", "lineage_reads": 3, "expired": 2, "capped": False},
            {"event": "outcome_resolution_sweep", "lineage_reads": 2},
        ]
        assert reads == 5

    async def test_a_verdict_passed_over_unread_is_not_counted(self, breach):
        """Core answers the expiry sweep with one too young for it."""
        now = _T0 + timedelta(days=8)
        core = _Core([_at(breach, "vrd-old", _T0), _at(breach, "vrd-young", now - timedelta(days=1))])
        normal, core.get_verdicts = core.get_verdicts, None

        async def _whatever_is_asked(**query):
            return await normal(**{**query, "created_before": now.isoformat()})

        core.get_verdicts = _whatever_is_asked
        reads, said = await self._said(core, _Clock(now))
        assert said == [
            {"event": "outcome_expiry_sweep", "lineage_reads": 1, "expired": 1, "capped": False},
            {"event": "outcome_resolution_sweep", "lineage_reads": 1},
        ]
        assert reads == 2

    async def test_a_sweep_with_nothing_to_examine_says_nothing(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        assert await self._said(core, _Clock(_T0 + timedelta(minutes=1))) == (0, [])

    async def test_a_verdict_whose_lineage_core_refuses_is_counted(self, breach):
        core = _Core([_at(breach, f"vrd-{n}", _T0 + timedelta(seconds=n)) for n in range(2)])
        core.lineage_down, core.down_with = True, APIResult(ok=False, status_code=404, error="x")
        _, said = await self._said(core, _Clock(_T0 + timedelta(days=8)))
        assert said == [{"event": "outcome_expiry_sweep", "lineage_reads": 2, "expired": 0, "capped": False}]

    async def test_the_verdict_a_sweep_stops_at_is_counted(self, breach):
        """Both sweeps stop at it: the second reads what the first could not."""
        core = _Core([_at(breach, f"vrd-{n}", _T0 + timedelta(seconds=n)) for n in range(2)])
        core.lineage_down = True
        _, said = await self._said(core, _Clock(_T0 + timedelta(days=8)))
        assert said == [
            {"event": "outcome_expiry_sweep", "lineage_reads": 1, "expired": 0, "capped": False},
            {"event": "outcome_resolution_sweep", "lineage_reads": 1},
        ]

    async def test_a_verdict_whose_lineage_read_raises_is_counted(self, breach, monkeypatch):
        core = _Core([_at(breach, f"vrd-{n}", _T0 + timedelta(seconds=n)) for n in range(2)])
        monkeypatch.setattr(core, "get_descendants", AsyncMock(side_effect=httpx.ReadError("gone")))
        with structlog.testing.capture_logs() as logs:
            await _module(core, _Clock(_T0 + timedelta(days=8))).process_cycle()
        assert [(e["event"], e["verdict_id"]) for e in logs if e["log_level"] == "warning"] == [
            ("outcome_resolution_failed", "vrd-0"), ("outcome_resolution_failed", "vrd-1")]
        _, said = await self._said(core, _Clock(_T0 + timedelta(days=8)))
        assert said == [{"event": "outcome_expiry_sweep", "lineage_reads": 2, "expired": 0, "capped": False}]


# nthlayer-common api_client.py: a transport failure comes back as status_code
# 0, and 429 is one of _TRANSIENT_CODES, returned once the retries run out.
_NOT_AN_ANSWER = [503, 0, 429]


class TestCoreUnavailable:
    @pytest.mark.parametrize("status", _NOT_AN_ANSWER)
    async def test_an_unreadable_lineage_expires_nothing_and_is_retried(self, breach, status):
        core = _Core([_at(breach, "vrd-1", _T0), _at(breach, "vrd-2", _T0 + timedelta(minutes=1))])
        core.down_with = APIResult(ok=False, status_code=status, error="unavailable")
        clock = _Clock(_T0 + timedelta(days=8))
        module = _module(core, clock)

        core.lineage_down = True
        await module.process_cycle()
        assert core.posts == []

        core.lineage_down = False
        clock.now += timedelta(minutes=1)
        await module.process_cycle()
        assert core.posted("expired") == ["vrd-1", "vrd-2"]

    @pytest.mark.parametrize("expiring", [False, True])
    async def test_a_lineage_read_core_refuses_does_not_hold_the_verdicts_behind_it(self, breach, expiring):
        """A 4xx is the same answer every cycle (an id with a slash in it
        misses core's route and reads 404): the verdict is passed, not waited on."""
        core = _Core([_at(breach, "a/b", _T0), _at(breach, "vrd-2", _T0 + timedelta(minutes=1))])
        client = core.client()

        async def _descendants(verdict_id):
            if verdict_id == "a/b":
                return APIResult(ok=False, status_code=404, error="not_found")
            return await core.get_descendants(verdict_id)

        client.get_descendants = AsyncMock(side_effect=_descendants)
        clock = _Clock(_T0 + (timedelta(days=8) if expiring else timedelta(hours=2)))
        module = LearnOutcomeModule(client=client, clock=clock)

        await module.process_cycle()

        assert core.lineage_reads == ["vrd-2"]
        assert core.posted("expired") == (["vrd-2"] if expiring else [])
        state = await module.get_state()
        assert _instant(state["cursor"]) == clock.now - timedelta(hours=1)
        if expiring:
            assert _instant(state["expiry_cursor"]) == clock.now - timedelta(days=7)

    @pytest.mark.parametrize("status", _NOT_AN_ANSWER)
    async def test_a_post_core_did_not_answer_is_retried_next_cycle(self, breach, status):
        core = _Core([_at(breach, "vrd-1", _T0)])
        core.down_with = APIResult(ok=False, status_code=status, error="unavailable")
        core.add(_execution("vrd-exec", "vrd-1", _T0 + timedelta(minutes=5)))
        clock = _Clock(_T0 + timedelta(hours=2))
        module = _module(core, clock)

        core.outcome_down = True
        await module.process_cycle()
        assert core.signals == []

        core.outcome_down = False
        clock.now += timedelta(minutes=1)
        await module.process_cycle()
        assert core.posted("confirmed") == ["vrd-1"]
        assert len(core.signals) == 1

    async def test_a_resolution_core_refuses_does_not_hold_the_verdicts_behind_it(self, breach):
        """A 4xx other than 409 will be the same answer next cycle."""
        core = _Core([_at(breach, "vrd-1", _T0), _at(breach, "vrd-2", _T0 + timedelta(minutes=1))])
        core.add(_execution("vrd-exec-1", "vrd-1", _T0 + timedelta(minutes=2)))
        core.add(_execution("vrd-exec-2", "vrd-2", _T0 + timedelta(minutes=3)))
        client = core.client()
        answers = [APIResult(ok=False, status_code=422, error="validation_error")]

        async def _resolve(verdict_id, body):
            return answers.pop() if answers else await core.resolve_outcome(verdict_id, body)

        client.resolve_outcome = AsyncMock(side_effect=_resolve)
        clock = _Clock(_T0 + timedelta(hours=2))
        module = LearnOutcomeModule(client=client, clock=clock)

        await module.process_cycle()

        assert core.posted("confirmed") == ["vrd-2"]
        assert [s["data"]["verdict_id"] for s in core.signals] == ["vrd-2"]
        assert _instant((await module.get_state())["cursor"]) == clock.now - timedelta(hours=1)

    async def test_a_failed_query_leaves_both_cursors_where_they_were(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        client = core.client()
        client.get_verdicts = AsyncMock(return_value=_unavailable())
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(days=8)))
        state = {"cursor": _T0.isoformat(), "expiry_cursor": (_T0 - timedelta(days=1)).isoformat()}
        await module.restore_state(state)

        await module.process_cycle()

        assert await module.get_state() == state


class TestState:
    async def test_both_cursors_round_trip(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        clock = _Clock(_T0 + timedelta(days=8))
        module = _module(core, clock)
        await module.process_cycle()
        state = await module.get_state()

        assert _instant(state["cursor"]) == clock.now - timedelta(hours=1)
        assert _instant(state["expiry_cursor"]) == clock.now - timedelta(days=7)

        restored = _module(core, clock)
        await restored.restore_state(state)
        assert await restored.get_state() == state

    async def test_a_cursor_written_before_this_change_still_reads(self, breach):
        """The cursor used to be a verdict's created_at, as its producer wrote it."""
        core = _Core([_at(breach, "vrd-old", _T0), _at(breach, "vrd-new", _T0 + timedelta(hours=2))])
        module = _module(core, _Clock(_T0 + timedelta(hours=4)), expiry_threshold_days=0)
        await module.restore_state({"cursor": "2026-11-01T13:00:00Z"})

        await module.process_cycle()

        assert core.lineage_reads == ["vrd-new"]

    async def test_an_unreadable_cursor_is_dropped_not_sent_to_core(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        module = _module(core, _Clock(_T0 + timedelta(hours=4)), expiry_threshold_days=0)
        await module.restore_state({"cursor": "not-a-time", "expiry_cursor": 7})

        await module.process_cycle()

        assert core.lineage_reads == ["vrd-1"]


class TestInputsThatCannotBeWorked:
    @pytest.mark.parametrize("cap", [0, -1])
    def test_an_expiry_cap_below_one_is_refused(self, cap):
        with pytest.raises(ValueError):
            LearnOutcomeModule(client=AsyncMock(), max_expiries_per_cycle=cap)

    @pytest.mark.parametrize("row", [{"type": "quality_breach"}, {"id": None}, "not-a-verdict"])
    async def test_a_row_without_an_id_is_passed_over(self, breach, row):
        core = _Core([_at(breach, "vrd-1", _T0)])
        client = core.client()
        client.get_verdicts = AsyncMock(return_value=_ok([core.verdicts["vrd-1"], row]))
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(days=8)))

        await module.process_cycle()

        assert core.lineage_reads == ["vrd-1"]
        assert core.posted("expired") == ["vrd-1"]

    # Core stores created_at as the producer sent it (server.py post_verdict
    # checks only that the field is there), so any string can come back.
    @pytest.mark.parametrize("stamp", ["2026-11-01T12:00:00", "2026-11-01T12:00:00Z"])
    @pytest.mark.parametrize(
        ("past_the_stamp", "expired"),
        [
            # Exactly 7 days after 12:00 UTC: expired. A reading later than
            # UTC would not expire it yet.
            pytest.param(timedelta(days=7), ["vrd-odd"], id="at_the_threshold"),
            # One second short: not expired. A reading earlier than UTC would
            # already expire it.
            pytest.param(timedelta(days=7, seconds=-1), [], id="a_second_short"),
        ],
    )
    async def test_a_created_at_without_an_offset_is_read_as_utc(
        self, breach, stamp, past_the_stamp, expired
    ):
        odd = {**breach, "id": "vrd-odd", "created_at": stamp}
        core = _Core([odd, _at(breach, "vrd-2", _T0 + timedelta(minutes=1))])
        client = core.client()
        client.get_verdicts = AsyncMock(return_value=_ok([core.verdicts["vrd-2"], odd]))
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + past_the_stamp))

        await module.process_cycle()

        # vrd-2, a minute younger, is short of the threshold in both cases.
        assert core.posted("expired") == expired

    @pytest.mark.parametrize("stamp", ["yesterday", "", None, 20261101])
    async def test_a_created_at_that_is_not_a_time_is_never_expired_and_holds_nothing(self, breach, stamp):
        odd = {**breach, "id": "vrd-odd", "created_at": stamp}
        core = _Core([odd, _at(breach, "vrd-2", _T0)])
        client = core.client()
        client.get_verdicts = AsyncMock(return_value=_ok([core.verdicts["vrd-2"], odd]))
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(days=8)))

        await module.process_cycle()

        assert core.posted("expired") == ["vrd-2"]

    @pytest.mark.parametrize("body", [None, {}, {"verdicts": []}, "not json"])
    async def test_a_page_that_is_not_a_list_is_not_an_empty_window(self, breach, body):
        core = _Core([_at(breach, "vrd-1", _T0)])
        client = core.client()
        client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=body))
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(days=8)))
        state = {"cursor": _T0.isoformat(), "expiry_cursor": (_T0 - timedelta(days=1)).isoformat()}
        await module.restore_state(state)

        await module.process_cycle()

        assert await module.get_state() == state


class TestWhereASweepStops:
    """The cursor after a sweep that could not finish its page."""

    async def test_the_expiry_cap_leaves_the_cursor_at_the_first_verdict_not_expired(self, breach):
        stamps = [_T0, _T0 + timedelta(minutes=1), _T0 + timedelta(minutes=2)]
        core = _Core([_at(breach, f"vrd-{n}", at) for n, at in enumerate(stamps)])
        module = _module(core, _Clock(_T0 + timedelta(days=8)), max_expiries_per_cycle=2)

        await module.process_cycle()

        assert core.posted("expired") == ["vrd-0", "vrd-1"]
        assert _instant((await module.get_state())["expiry_cursor"]) == stamps[2]

    @pytest.mark.parametrize("expiring", [False, True])
    async def test_an_unreadable_lineage_leaves_the_cursor_at_that_verdict(self, breach, expiring):
        stamps = [_T0, _T0 + timedelta(minutes=1)]
        core = _Core([_at(breach, f"vrd-{n}", at) for n, at in enumerate(stamps)])
        client = core.client()

        async def _descendants(verdict_id):
            return _unavailable() if verdict_id == "vrd-1" else await core.get_descendants(verdict_id)

        client.get_descendants = AsyncMock(side_effect=_descendants)
        clock = _Clock(_T0 + (timedelta(days=8) if expiring else timedelta(hours=2)))
        module = LearnOutcomeModule(client=client, clock=clock)

        await module.process_cycle()

        state = await module.get_state()
        assert _instant(state["expiry_cursor" if expiring else "cursor"]) == stamps[1]

    @pytest.mark.parametrize("status", _NOT_AN_ANSWER)
    async def test_an_expiry_core_did_not_answer_is_retried_next_cycle(self, breach, status):
        core = _Core([_at(breach, "vrd-1", _T0)])
        core.down_with = APIResult(ok=False, status_code=status, error="unavailable")
        clock = _Clock(_T0 + timedelta(days=8))
        module = _module(core, clock)

        core.outcome_down = True
        await module.process_cycle()
        assert core.posts == []
        assert _instant((await module.get_state())["expiry_cursor"]) == _T0

        core.outcome_down = False
        clock.now += timedelta(minutes=1)
        await module.process_cycle()
        assert core.posted("expired") == ["vrd-1"]

    async def test_a_verdict_that_raises_is_passed_and_the_next_one_examined(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0), _at(breach, "vrd-2", _T0 + timedelta(minutes=1))])
        client = core.client()

        async def _descendants(verdict_id):
            if verdict_id == "vrd-1":
                raise RuntimeError("not a client result")
            return await core.get_descendants(verdict_id)

        client.get_descendants = AsyncMock(side_effect=_descendants)
        clock = _Clock(_T0 + timedelta(days=8))
        module = LearnOutcomeModule(client=client, clock=clock)

        await module.process_cycle()

        assert core.posted("expired") == ["vrd-2"]
        assert _instant((await module.get_state())["expiry_cursor"]) == clock.now - timedelta(days=7)

    async def test_a_cursor_ahead_of_the_cutoff_is_not_moved_back(self, breach):
        """A clock that stepped back, or a threshold that was raised."""
        core = _Core([_at(breach, "vrd-1", _T0)])
        module = _module(core, _Clock(_T0 + timedelta(days=8)))
        state = {
            "cursor": (_T0 + timedelta(days=8)).isoformat(),
            "expiry_cursor": (_T0 + timedelta(days=2)).isoformat(),
        }
        await module.restore_state(state)

        await module.process_cycle()

        assert await module.get_state() == state
        assert core.queries == []

    async def test_only_an_expiry_core_recorded_counts_towards_the_cap(self, breach):
        """An expiry answered 409 was someone else's write, not one of this cycle's."""
        core = _Core([_at(breach, f"vrd-{n}", _T0 + timedelta(minutes=n)) for n in range(3)])
        client = core.client()
        answers = [APIResult(ok=False, status_code=409, error="duplicate")]

        async def _resolve(verdict_id, body):
            return answers.pop() if answers else await core.resolve_outcome(verdict_id, body)

        client.resolve_outcome = AsyncMock(side_effect=_resolve)
        module = LearnOutcomeModule(
            client=client, clock=_Clock(_T0 + timedelta(days=8)), max_expiries_per_cycle=2
        )

        await module.process_cycle()

        assert core.posted("expired") == ["vrd-1", "vrd-2"]

    async def test_a_verdict_exactly_at_the_expiry_age_is_expired(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        module = _module(core, _Clock(_T0 + timedelta(days=7)))

        await module.process_cycle()

        assert core.posted("expired") == ["vrd-1"]


class TestTheCursorNeverMovesBack:
    async def test_a_halt_at_a_verdict_older_than_the_cursor_leaves_the_cursor(self, breach):
        """Core compares created_at as text, so a stamp written with ``Z`` can
        come back for a cursor it is earlier than: ``12:00:00Z`` sorts after
        ``12:00:00.5+00:00``. A sweep that stops there stays where it was."""
        cursor = _T0 + timedelta(milliseconds=500)
        core = _Core([{**breach, "id": "vrd-z", "created_at": "2026-11-01T12:00:00Z"}])
        core.lineage_down = True
        module = _module(core, _Clock(_T0 + timedelta(hours=2)), expiry_threshold_days=0)
        await module.restore_state({"cursor": cursor.isoformat()})

        await module.process_cycle()

        assert len(core.queries) == 1
        assert await module.get_state() == {"cursor": cursor.isoformat()}


    async def test_a_halt_at_a_verdict_with_no_time_leaves_the_cursor(self, breach):
        """Core keeps a created_at that does not parse as it was sent, and it
        sorts as text: "2026-11-01Tnoon" comes after the cursor."""
        core = _Core([{**breach, "id": "vrd-x", "created_at": "2026-11-01Tnoon"}])
        core.lineage_down = True
        module = _module(core, _Clock(_T0 + timedelta(days=1)), expiry_threshold_days=0)
        await module.restore_state({"cursor": _T0.isoformat()})

        await module.process_cycle()

        assert len(core.queries) == 1
        assert await module.get_state() == {"cursor": _T0.isoformat()}


class TestFullPages:
    """Core serves oldest first [opensrm-6imd]; a full page ends at its last instant."""

    async def test_every_page_is_asked_for_oldest_first(self, breach):
        core = _Core([_at(breach, "vrd-1", _T0)])
        module = _module(core, _Clock(_T0 + timedelta(days=30)))

        await module.process_cycle()

        assert [q["order"] for q in core.queries] == ["asc", "asc"]

    async def test_a_tie_cut_by_the_page_is_read_next_cycle_once(self, breach):
        """998 verdicts, then five sharing one instant: the page of 1000 cuts
        the five after two. All five are left to the next read, so none is
        dropped and none is read twice."""
        tied_at = _T0 + timedelta(hours=1)
        older = [_at(breach, f"vrd-a{n:04d}", _T0 + n * timedelta(seconds=1)) for n in range(998)]
        tied = [_at(breach, f"vrd-b{n}", tied_at) for n in range(5)]
        core = _Core(older + tied)
        clock = _Clock(_T0 + timedelta(days=1))
        module = _module(core, clock, expiry_threshold_days=0)

        await module.process_cycle()
        assert core.lineage_reads == [v["id"] for v in older]
        assert _instant((await module.get_state())["cursor"]) == tied_at - timedelta(microseconds=1)

        await module.process_cycle()
        assert core.lineage_reads == [v["id"] for v in older + tied]

    @pytest.mark.parametrize("stamp", [
        "2026-11-01T13:00:00.5+00:00",  # RFC 3339: a fraction of any length
        "2026-11-01T13:00:00+0000",     # ISO 8601 basic offset
    ])
    async def test_a_cut_tail_written_otherwise_than_isoformat_is_not_passed(self, breach, stamp):
        """Core compares created_at as text, as its producer wrote it. A tail
        stamped 13:00:00.5+00:00 sorts below 13:00:00.500000+00:00, so a next
        read starting at the tail's own rendered instant would miss it."""
        older = [_at(breach, f"vrd-a{n:04d}", _T0 + n * timedelta(seconds=1)) for n in range(998)]
        tied = [{**breach, "id": f"vrd-b{n}", "created_at": stamp} for n in range(5)]
        core = _Core(older + tied)
        module = _module(core, _Clock(_T0 + timedelta(days=1)), expiry_threshold_days=0)

        for _ in range(2):
            await module.process_cycle()

        assert [vid for vid in core.lineage_reads if vid.startswith("vrd-b")] == [v["id"] for v in tied]

    async def test_a_full_page_at_the_cursors_own_instant_is_given_up_on(self, breach):
        """Every verdict of the page shares the cursor's instant: no cursor
        steps past them. The page is not processed and the cursor stays."""
        verdicts = [_at(breach, f"vrd-{n:05d}", _T0) for n in range(_CORE_LIMIT_CAP)]
        core = _Core(verdicts)
        module = _module(core, _Clock(_T0 + timedelta(hours=3)), expiry_threshold_days=0)
        await module.restore_state({"cursor": _T0.isoformat()})

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.lineage_reads == []
        assert await module.get_state() == {"cursor": _T0.isoformat()}
        assert [e["event"] for e in logs] == ["outcome_page_unadvanceable"]

    async def test_a_page_ending_at_or_before_the_cursor_does_not_move_it_back(self, breach):
        """Core orders the text: 13:00+02:00 sorts after 12:30+00:00 and is
        11:00 UTC, before the cursor. Moving there would read the page again."""
        cursor = _T0
        verdicts = [_at(breach, f"vrd-{n:05d}", _T0 + timedelta(minutes=30)) for n in range(999)]
        verdicts.append({**breach, "id": "vrd-last", "created_at": "2026-11-01T13:00:00+02:00"})
        core = _Core(verdicts)
        module = _module(core, _Clock(_T0 + timedelta(days=1)), expiry_threshold_days=0)
        await module.restore_state({"cursor": cursor.isoformat()})

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.lineage_reads == []
        assert await module.get_state() == {"cursor": cursor.isoformat()}
        assert [e["event"] for e in logs] == ["outcome_page_unadvanceable"]

    async def test_a_tail_one_microsecond_above_the_cursor_is_not_passed(self, breach):
        """999 verdicts at the cursor's instant and the page's last a microsecond
        later: the page would end at the cursor itself, so the next read would
        return this page again. It is not read, and the cursor stays."""
        at_cursor = [_at(breach, f"vrd-a{n:04d}", _T0) for n in range(999)]
        tail = [_at(breach, f"vrd-b{n}", _T0 + timedelta(microseconds=1)) for n in range(2)]
        core = _Core(at_cursor + tail)
        module = _module(core, _Clock(_T0 + timedelta(days=1)), expiry_threshold_days=0)
        await module.restore_state({"cursor": _T0.isoformat()})

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.lineage_reads == []
        assert await module.get_state() == {"cursor": _T0.isoformat()}
        assert [e["event"] for e in logs] == ["outcome_page_unadvanceable"]

    @pytest.mark.parametrize("last", [
        "junk",
        {"id": "vrd-last", "created_at": "not-a-time"},
        # One microsecond before it is not a datetime.
        {"id": "vrd-last", "created_at": "0001-01-01T00:00:00+00:00"},
    ])
    async def test_a_full_page_whose_last_row_has_no_time_is_not_passed(self, breach, last):
        page = [_at(breach, f"vrd-{n:05d}", _T0 + n * timedelta(seconds=1)) for n in range(999)]
        core = _Core([])
        module = _module(core, _Clock(_T0 + timedelta(days=1)), expiry_threshold_days=0)
        module.client.get_verdicts = AsyncMock(return_value=_ok([*page, last]))

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.lineage_reads == []
        assert await module.get_state() == {}
        assert [e["event"] for e in logs] == ["outcome_page_unadvanceable"]

    async def test_a_row_that_is_not_a_verdict_inside_the_tail_ends_it(self, breach):
        """The tie at the page's end is trimmed back to the first row that is
        not a verdict; that row is passed over like any other."""
        page = [_at(breach, f"vrd-{n:05d}", _T0 + n * timedelta(seconds=1)) for n in range(998)]
        last = _at(breach, "vrd-last", _T0 + timedelta(hours=1))
        core = _Core([*page, last])
        module = _module(core, _Clock(_T0 + timedelta(days=1)), expiry_threshold_days=0)
        module.client.get_verdicts = AsyncMock(return_value=_ok([*page, "junk", last]))

        await module.process_cycle()

        assert core.lineage_reads == [v["id"] for v in page]
        assert _instant((await module.get_state())["cursor"]) == _T0 + timedelta(hours=1) - timedelta(microseconds=1)

    async def test_a_first_run_over_a_long_backlog_starts_at_its_old_end(self, breach):
        """3000 verdicts and no cursor: the first page is the oldest 1000."""
        step = timedelta(days=30) / 3000
        verdicts = [_at(breach, f"vrd-{n:05d}", _T0 + n * step) for n in range(3000)]
        core = _Core(verdicts)
        module = _module(core, _Clock(_T0 + timedelta(days=31)), expiry_threshold_days=0)

        await module.process_cycle()

        assert core.lineage_reads == [v["id"] for v in verdicts[:999]]
        assert core.queries[0]["created_after"] is None


class TestACoreOlderThanTheOrderParameter:
    async def test_a_page_without_the_order_echo_is_not_read(self, breach):
        """nthlayer-common 5.16.0 checks X-Verdict-Order; a core older than
        4.1.0 ignores ``order`` and sends no echo. Its newest-first page
        must not be read as oldest first: nothing is examined and the
        cursor stays [opensrm-6imd]."""
        verdicts = [_at(breach, f"vrd-{n}", _T0 + n * timedelta(minutes=1)) for n in range(3)]
        lineage_reads: list[str] = []

        def _old_core(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/verdicts":
                return httpx.Response(200, json=list(reversed(verdicts)))
            lineage_reads.append(request.url.path)
            return httpx.Response(200, json=[])

        client = CoreAPIClient(base_url="http://core")
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(_old_core), base_url="http://core"
        )
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(days=1)))
        await module.restore_state({"cursor": _T0.isoformat()})

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert lineage_reads == []
        assert await module.get_state() == {"cursor": _T0.isoformat()}
        failures = [e for e in logs if e["event"] == "outcome_query_failed"]
        assert [e["error"] for e in failures] == ["order_not_applied", "order_not_applied"]


class TestLineageSignals:
    @pytest.mark.parametrize("overridden_first", [True, False])
    async def test_an_overridden_descendant_outranks_an_execution(self, breach, overridden_first):
        """An execution that was overridden is a divergence, not a confirmation."""
        core = _Core([_at(breach, "vrd-1", _T0)])
        names = ["vrd-over", "vrd-exec"] if overridden_first else ["vrd-exec", "vrd-over"]
        for n, name in enumerate(names):
            core.add(_execution(name, "vrd-1", _T0 + timedelta(minutes=n + 1)))
        core.override_in_place("vrd-over")
        module = _module(core, _Clock(_T0 + timedelta(hours=2)))

        await module.process_cycle()

        assert core.posted("overridden") == ["vrd-1"]
        assert core.posts[0][1]["path"] == "divergence"
        assert core.signals[0]["data"]["observed_outcome"] == "overridden"

    @pytest.mark.parametrize("body", [None, {}, "not json"])
    async def test_a_lineage_body_that_is_not_a_list_is_unreadable_not_silent(self, breach, body):
        """Expiring on it would record that nothing resolved a verdict whose
        lineage was never read."""
        core = _Core([_at(breach, "vrd-1", _T0)])
        client = core.client()
        client.get_descendants = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=body))
        module = LearnOutcomeModule(client=client, clock=_Clock(_T0 + timedelta(days=8)))

        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()

        assert core.posts == []
        assert _instant((await module.get_state())["expiry_cursor"]) == _T0
        # Once per sweep: both stop at this verdict.
        assert [(e["event"], e.get("verdict_id")) for e in logs] == [
            ("outcome_lineage_unreadable", "vrd-1"), ("outcome_expiry_sweep", None),
            ("outcome_lineage_unreadable", "vrd-1"), ("outcome_resolution_sweep", None),
        ]
