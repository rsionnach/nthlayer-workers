"""A module runs in one process at a time [opensrm-6aww].

Decision: workers-module-leases.md in the front door
(nthlayer/docs/superpowers/decisions/). Core's side is tests/core_leases.py.
Two runners that share one core are two workers processes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from nthlayer_common.api_client import APIResult
from structlog.testing import capture_logs

from nthlayer_workers.leases import LeaseTimes, ModuleLease, new_holder
from nthlayer_workers.runner import ModuleRunner
from tests.core_leases import CoreLeases

BOUND = 5.0
QUICK = LeaseTimes(ttl=30, stop_after=25.0, renew_every=0.02, retry_every=0.02)
M = "workers:m"

_OK = APIResult(ok=True, status_code=200, data={})
_NOT_FOUND = APIResult(ok=False, status_code=404, error="not_found")
_UNREACHABLE = APIResult(ok=False, status_code=0, error="connection_failed")
# Starlette's answer for a path with no route, as the client reports it.
_NO_ROUTE = APIResult(ok=False, status_code=404, error="Not Found")


class _Core(CoreLeases):
    token = "tkn"

    def __init__(self) -> None:
        super().__init__()
        self.state: dict[str, dict[str, Any]] = {}
        self.log: list[str] = []
        self.lease_answer: APIResult | None = None  # instead of the real one
        self.statuses: dict[str, dict[str, Any]] = {}  # last module_status by instance

    async def acquire_named_lease(self, name: str, holder: str, ttl_seconds: int) -> APIResult:
        if self.lease_answer is not None:
            return self.lease_answer
        return await super().acquire_named_lease(name, holder, ttl_seconds)

    async def release_named_lease(self, name: str, holder: str) -> APIResult:
        self.log.append("release")
        return await super().release_named_lease(name, holder)

    async def get_component_state(self, name: str) -> APIResult:
        if name not in self.state:
            return _NOT_FOUND
        return APIResult(ok=True, status_code=200, data=dict(self.state[name]))

    async def put_component_state(self, name: str, state: dict[str, Any]) -> APIResult:
        self.log.append("save")
        self.state[name] = dict(state)
        return _OK

    async def heartbeat(self, *, component: str, instance_id: str,
                        state: dict[str, Any]) -> APIResult:
        self.statuses[instance_id] = state["module_status"]
        return _OK


class _Module:
    """Counts cycles on top of the count it was restored with, and so shows
    which state it went on from."""

    def __init__(self, name: str = "m", on_cycle: Callable[[], Any] | None = None) -> None:
        self.name = name
        self.on_cycle = on_cycle
        self.restored: list[Any] = []
        self.count = 0
        self.cycles = 0
        self.confirm_lease = None

    async def restore_state(self, state: dict[str, Any] | None) -> None:
        self.restored.append(state)
        self.count += (state or {}).get("count", 0)  # adds to what it holds

    async def process_cycle(self) -> None:
        self.cycles += 1
        if self.on_cycle is not None:
            await self.on_cycle()
        self.count += 1

    async def get_state(self) -> dict[str, Any]:
        return {"count": self.count}


class _Process:
    """One workers process: a runner and every instance of its module."""

    def __init__(self, core: _Core, *, instance_id: str = "workers-1", times: LeaseTimes = QUICK,
                 on_cycle: Callable[[], Any] | None = None, rebuild: bool = True,
                 interval: float = 0.01) -> None:
        self.on_cycle = on_cycle
        self.built: list[_Module] = []
        self.runner = ModuleRunner(client=core, instance_id=instance_id, tick_interval=0.005,
                                   heartbeat_interval=0.01, drain_timeout=0.05,
                                   final_save_timeout=1.0, lease_times=times)
        self.runner.register(self.build(), interval_seconds=interval,
                             rebuild=self.build if rebuild else None)
        self.task: asyncio.Task | None = None

    def build(self) -> _Module:
        self.built.append(_Module(on_cycle=self.on_cycle))
        return self.built[-1]

    @property
    def cycles(self) -> int:
        return sum(m.cycles for m in self.built)

    def start(self) -> None:
        self.task = asyncio.create_task(self.runner.run())

    async def stop(self) -> None:
        self.runner.request_shutdown()
        await asyncio.wait_for(self.task, BOUND)

    async def kill(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(BOUND):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture
async def start():
    """Start processes, and end those a failed test leaves running."""
    processes: list[_Process] = []

    def _start(core: _Core, **kwargs: Any) -> _Process:
        processes.append(_Process(core, **kwargs))
        processes[-1].start()
        return processes[-1]

    yield _start
    for process in processes:
        await process.kill()


def _named(logs: list[dict], event: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == event]


class TestTwoProcesses:
    async def test_one_runs_and_the_other_stands_by(self, start):
        # Both on the default --instance-id, which must not make them one holder.
        core = _Core()
        first = start(core)
        await _until(lambda: first.cycles > 0)
        second = start(core)
        await _until(lambda: core.lease_calls.count(("refused", M)) > 3)
        ran = first.cycles
        await _until(lambda: first.cycles > ran)
        assert (second.cycles, second.built[0].restored) == (0, [])

    async def test_a_clean_stop_hands_over_the_saved_state(self, start):
        core = _Core()
        first = start(core)
        await _until(lambda: first.cycles > 2)
        second = start(core)
        await _until(lambda: ("refused", M) in core.lease_calls)
        await first.stop()
        assert core.log[-2:] == ["save", "release"]  # the save is under the lease
        saved = first.built[0].count
        await _until(lambda: second.cycles > 0)
        assert second.built[0].restored == [{"count": saved}]

    async def test_after_a_crash_the_standby_waits_for_the_lease_to_expire(self, start):
        core = _Core()
        first = start(core)
        await _until(lambda: first.cycles > 0)
        await first.kill()
        assert core.holder_of(M) is not None  # nothing released it
        second = start(core)
        await _until(lambda: core.lease_calls.count(("refused", M)) > 3)
        assert second.cycles == 0
        core.expire(M)
        await _until(lambda: second.cycles > 0)

    async def test_the_heartbeat_says_who_runs_it(self, start):
        core = _Core()
        first = start(core, instance_id="one")
        await _until(lambda: first.cycles > 0)
        start(core, instance_id="two")
        await _until(lambda: core.statuses.get("two", {}).get("m", {}).get("lease_holder")
                     and core.statuses["one"]["m"]["lease_held"])
        holder = core.holder_of(M)
        assert holder.startswith("one/")
        assert (core.statuses["one"]["m"]["lease_holder"],
                core.statuses["two"]["m"]["lease_holder"]) == (holder, holder)
        assert core.statuses["two"]["m"]["lease_held"] is False
        # A standby is not failing.
        assert core.statuses["two"]["m"]["consecutive_failures"] == 0


class TestLosingTheLease:
    async def _lose_mid_cycle(self, core: _Core, start, **kwargs: Any):
        """A process whose second cycle hangs, and loses the lease in it."""
        calls: list[int] = []

        async def hang_in_the_second() -> None:
            calls.append(1)
            if len(calls) == 2:
                await asyncio.Event().wait()

        process = start(core, on_cycle=hang_in_the_second, **kwargs)
        await _until(lambda: len(calls) == 2)
        return process

    @pytest.mark.parametrize("taken", [True, False], ids=["taken", "lapsed"])
    async def test_the_cycle_is_cut_off_and_a_new_instance_restored(self, start, taken):
        core = _Core()
        process = await self._lose_mid_cycle(core, start)
        core.state["m"] = {"count": 40}  # what another holder saved since
        core.expire(M)
        if taken:
            await core.acquire_named_lease(M, "other/1", 30)
            await _until(lambda: len(process.built) == 2)
            assert process.built[1].restored == []  # not before it has the lease
            assert core.state["m"] == {"count": 40}
            core.expire(M)
        await _until(lambda: len(process.built) == 2 and process.built[1].cycles > 0)
        old, new = process.built
        assert (old.cycles, old.count) == (2, 1)
        assert new.restored == [{"count": 40}]

    async def test_a_cycle_that_outruns_its_cancellation_is_not_saved(self, start):
        core = _Core()
        swallowed = asyncio.Event()

        async def stubborn() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                swallowed.set()

        process = start(core, on_cycle=stubborn)
        await _until(lambda: process.cycles == 1)
        core.leases[M] = ("other/1", core.leases[M][1])
        await asyncio.wait_for(swallowed.wait(), BOUND)
        await _until(lambda: len(process.built) == 2)
        assert process.built[0].cycles == 1
        assert core.log == []
        await process.stop()
        assert core.log == []  # nor by the final save

    async def test_without_a_way_to_rebuild_it_stays_stopped(self, start):
        core = _Core()
        process = await self._lose_mid_cycle(core, start, rebuild=False)
        core.expire(M)
        await _until(lambda: core.statuses["workers-1"]["m"]["lease_held"] is False)
        asked = len(core.lease_calls)
        await asyncio.sleep(0.1)
        assert (len(process.built), process.cycles) == (1, 2)
        assert len(core.lease_calls) == asked
        await process.stop()
        assert core.log == ["save"]  # its first cycle's

    async def test_a_core_that_stops_answering_ends_the_term_in_time(self, start):
        core = _Core()
        times = LeaseTimes(ttl=30, stop_after=0.15, renew_every=0.02, retry_every=0.02)
        process = await self._lose_mid_cycle(core, start, times=times)
        core.lease_answer = _UNREACHABLE
        with capture_logs() as logs:
            await _until(lambda: len(process.built) == 2)
            core.lease_answer = None
            await _until(lambda: process.built[1].cycles > 0)
        assert [e["reason"] for e in _named(logs, "lease_lost")] == ["not_renewed"]

    async def test_a_short_outage_costs_nothing(self, start):
        core = _Core()
        process = start(core)
        await _until(lambda: process.cycles > 0)
        core.lease_answer = _UNREACHABLE
        await asyncio.sleep(0.1)
        core.lease_answer = None
        renewed = core.lease_calls.count(("renewed", M))
        await _until(lambda: core.lease_calls.count(("renewed", M)) > renewed)
        assert len(process.built) == 1

    async def test_a_long_cycle_keeps_its_lease(self, start):
        core = _Core()
        times = LeaseTimes(ttl=30, stop_after=0.1, renew_every=0.02, retry_every=0.02)

        async def three_terms_long() -> None:
            await asyncio.sleep(0.3)

        process = start(core, on_cycle=three_terms_long, times=times)
        await _until(lambda: process.built[0].count == 1)
        assert len(process.built) == 1


class TestNoLease:
    @pytest.mark.parametrize(("answer", "event"), [
        (_NO_ROUTE, "lease_unsupported"), (_UNREACHABLE, "lease_not_taken")],
        ids=["core-without-leases", "unreachable"])
    async def test_nothing_runs_and_it_is_said_once(self, start, answer, event):
        core = _Core()
        core.lease_answer = answer
        with capture_logs() as logs:
            process = start(core)
            await asyncio.sleep(0.15)
            assert (process.cycles, process.built[0].restored) == (0, [])
            assert len(_named(logs, event)) == 1
            core.lease_answer = None
            await _until(lambda: process.cycles > 0)

    async def test_a_state_that_cannot_be_restored_frees_the_lease(self, start):
        core = _Core()
        core.state["m"] = {"count": "not a number"}
        process = start(core)
        await _until(lambda: ("released", M) in core.lease_calls)
        assert process.cycles == 0

    async def test_a_forced_stop_releases_nothing(self, start):
        core = _Core()
        process = start(core)
        await _until(lambda: process.cycles > 0)
        process.runner.request_shutdown()
        process.runner.request_shutdown()
        await asyncio.wait_for(process.task, BOUND)
        assert "release" not in core.log


class TestConfirm:
    async def test_the_runner_gives_it_to_every_instance(self, start):
        core = _Core()
        process = start(core)
        await _until(lambda: process.cycles > 0)
        assert await process.built[0].confirm_lease() is True
        core.expire(M)
        await _until(lambda: len(process.built) == 2 and process.built[1].cycles > 0)
        assert await process.built[1].confirm_lease() is True

    async def _lease(self, core: _Core) -> ModuleLease:
        lease = ModuleLease(core, "m", new_holder("one"), LeaseTimes())
        await lease.take()
        return lease

    async def test_a_lease_held_without_a_gap(self):
        assert await (await self._lease(_Core())).confirm() is True

    async def test_a_lapsed_lease_is_not_confirmed_then_or_later(self):
        # Core grants it afresh, then would answer "renewed".
        core = _Core()
        lease = await self._lease(core)
        core.expire(M)
        assert await lease.confirm() is False
        assert (lease.held, await lease.confirm()) == (False, False)

    async def test_a_lease_another_took_is_not_confirmed(self):
        core = _Core()
        lease = await self._lease(core)
        core.leases[M] = ("other/1", core.leases[M][1])
        assert await lease.confirm() is False
        assert (lease.held, lease.current_holder) == (False, "other/1")

    async def test_no_answer_is_not_confirmed_but_does_not_end_the_term(self):
        core = _Core()
        lease = await self._lease(core)
        core.lease_answer = _UNREACHABLE
        assert await lease.confirm() is False
        core.lease_answer = None
        assert await lease.confirm() is True

    async def test_a_failed_confirmation_ends_the_keeping(self):
        core = _Core()
        lease = await self._lease(core)
        keeping = asyncio.create_task(lease.keep())
        await asyncio.sleep(0)
        core.expire(M)
        await lease.confirm()
        assert await asyncio.wait_for(keeping, BOUND) == "lapsed"


class TestTheTerm:
    async def test_it_is_counted_from_when_the_request_was_sent(self):
        # A slow answer must not lengthen the term past core's.
        class _Slow(_Core):
            async def acquire_named_lease(self, *args: Any) -> APIResult:
                result = await super().acquire_named_lease(*args)
                await asyncio.sleep(0.1)
                return result

        lease = ModuleLease(_Slow(), "m", "one/1", LeaseTimes(stop_after=0.05))
        result = await lease.take()
        assert (result.ok, lease.held) == (True, False)

    async def test_a_core_that_hangs_is_given_up_on(self):
        class _Hung(_Core):
            async def acquire_named_lease(self, *args: Any) -> APIResult:
                await asyncio.Event().wait()

        lease = ModuleLease(_Hung(), "m", "one/1", LeaseTimes(retry_every=0.02))
        result = await asyncio.wait_for(lease.take(), BOUND)
        assert (result.ok, lease.held) == (False, False)

    def test_the_default_times_leave_room(self):
        times = LeaseTimes()
        assert times.stop_after < times.ttl
        # Two renewals can fail before the module has to stop.
        assert times.renew_every + 2 * times.retry_every < times.stop_after

    def test_no_two_holders_are_alike(self):
        assert new_holder("workers-1") != new_holder("workers-1")
