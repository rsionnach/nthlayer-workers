"""A module runs in one process at a time [opensrm-6aww].

Decision: workers-module-leases.md in the front door
(nthlayer/docs/superpowers/decisions/). Core's side is tests/core_leases.py.
Two runners that share one core are two workers processes.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from nthlayer_common.api_client import APIResult, CoreAPIClient
from structlog.testing import capture_logs

from nthlayer_workers.leases import LeaseTimes, ModuleLease, _now, new_holder
from nthlayer_workers.runner import CoreAuthRefused, ModuleRunner
from tests.core_leases import CoreLeases

BOUND = 5.0
QUICK = LeaseTimes(ttl=30, stop_after=25.0, renew_every=0.02, retry_every=0.02)
M = "workers:m"

_OK = APIResult(ok=True, status_code=200, data={})
_NOT_FOUND = APIResult(ok=False, status_code=404, error="not_found")
_UNREACHABLE = APIResult(ok=False, status_code=0, error="connection_failed")
# Starlette's answer for a path with no route, as the client reports it.
_NO_ROUTE = APIResult(ok=False, status_code=404, error="Not Found")
# A proxy's page: the client reports a 200 whose body is not JSON this way.
_PAGE = APIResult(ok=True, status_code=200, data=None)


class _Core(CoreLeases):
    token = "tkn"

    def __init__(self) -> None:
        super().__init__()
        self.state: dict[str, dict[str, Any]] = {}
        self.log: list[str] = []
        self.saved_under: list[str | None] = []  # who held the lease at each save
        self.lease_answer: APIResult | None = None  # instead of the real one
        self.statuses: dict[str, dict[str, Any]] = {}  # last module_status by instance
        self.heartbeats = 0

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
        self.saved_under.append(self.holder_of(f"workers:{name}"))
        self.state[name] = dict(state)
        return _OK

    async def heartbeat(self, *, component: str, instance_id: str,
                        state: dict[str, Any]) -> APIResult:
        self.heartbeats += 1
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
                 interval: float = 0.01, heartbeat_interval: float = 0.01,
                 drain_timeout: float = 0.05,
                 wait: Callable[[], Any] | None = None) -> None:
        self.on_cycle = on_cycle
        self.wait = wait  # each instance's wait_for_change, if any
        self.built: list[_Module] = []
        self.runner = ModuleRunner(client=core, instance_id=instance_id, tick_interval=0.005,
                                   heartbeat_interval=heartbeat_interval,
                                   drain_timeout=drain_timeout,
                                   final_save_timeout=1.0, lease_times=times)
        self.runner.register(self.build(), interval_seconds=interval,
                             rebuild=self.build if rebuild else None)
        self.task: asyncio.Task | None = None

    def build(self) -> _Module:
        self.built.append(_Module(on_cycle=self.on_cycle))
        if self.wait is not None:
            self.built[-1].wait_for_change = self.wait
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
        second = start(core, instance_id="workers-2")
        await _until(lambda: ("refused", M) in core.lease_calls)
        holder = core.holder_of(M)
        await first.stop()
        # One save a cycle and the final one, all under the lease.
        assert core.saved_under == [holder] * (first.cycles + 1)
        assert core.log[-2:] == ["save", "release"]
        assert core.statuses["workers-1"]["m"]["lease_held"] is False
        saved = first.built[0].count
        await _until(lambda: second.cycles > 0)
        assert second.built[0].restored == [{"count": saved}]

    async def test_the_lease_is_renewed_until_the_final_save_is_done(self, start):
        core = _Core()
        process = start(core, interval=3600)
        await _until(lambda: core.log == ["save"])
        save = core.put_component_state

        async def slow(name: str, state: dict[str, Any]) -> APIResult:
            renewed = core.lease_calls.count(("renewed", M))
            await _until(lambda: core.lease_calls.count(("renewed", M)) > renewed + 1)
            return await save(name, state)

        core.put_component_state = slow
        await process.stop()
        assert core.log == ["save", "save", "release"]

    async def test_lease_calls_do_not_use_the_modules_own_client(self, start):
        # That client drops its connections when a call cannot connect, and
        # the module's own calls with them.
        core, own = _Core(), _Core()
        process = _Process(core)
        process.runner._modules[0].client = own
        process.start()
        await _until(lambda: ("renewed", M) in core.lease_calls)
        await process.stop()
        assert core.lease_calls[-1] == ("released", M)
        assert (own.lease_calls, core.saved_under) == ([], [])
        assert own.log.count("save") == process.cycles + 1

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


    async def test_a_lease_that_changes_hands_is_reported_at_once(self, start):
        # Not by the keep-alive, which is an hour away.
        async def hang() -> None:
            await asyncio.Event().wait()

        core = _Core()
        start(core, instance_id="one", on_cycle=hang, heartbeat_interval=3600)
        await _until(lambda: core.statuses.get("one", {}).get("m", {}).get("lease_held"))
        start(core, instance_id="two", heartbeat_interval=3600)
        await _until(lambda: core.statuses.get("two", {}).get("m", {}).get("lease_holder"))

    async def test_a_standby_says_once_who_it_waits_for(self, start):
        core = _Core()
        await core.acquire_named_lease(M, "other/1", 30)
        with capture_logs() as logs:
            start(core)
            await _until(lambda: core.lease_calls.count(("refused", M)) > 3)
            core.leases[M] = ("other/2", core.leases[M][1])
            await _until(lambda: core.lease_calls.count(("refused", M)) > 7)
        assert [e["holder"] for e in _named(logs, "lease_held_elsewhere")] == ["other/1", "other/2"]

    async def test_a_standby_asks_every_retry_interval(self, start):
        core = _Core()
        await core.acquire_named_lease(M, "other/1", 30)
        process = start(core, times=LeaseTimes(retry_every=60), drain_timeout=60)
        await _until(lambda: ("refused", M) in core.lease_calls)
        await asyncio.sleep(0.1)  # 20 ticks
        assert core.lease_calls.count(("refused", M)) == 1
        await process.stop()  # within BOUND: the wait does not hold a shutdown

    async def test_and_not_every_renewal_interval(self, start):
        core = _Core()
        await core.acquire_named_lease(M, "other/1", 30)
        start(core, times=LeaseTimes(renew_every=60, retry_every=0.02))
        await _until(lambda: core.lease_calls.count(("refused", M)) > 2)

    async def test_a_client_that_swallows_a_cancellation_does_not_hold_the_end(self):
        class _Refusing(_Core):
            async def acquire_named_lease(self, name: str, *args: Any) -> APIResult:
                if name != M:
                    await asking.wait()
                    return APIResult(ok=False, status_code=401, error="unauthorized")
                asking.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.Event().wait()
                return _UNREACHABLE

        asking = asyncio.Event()
        process = _Process(_Refusing(), times=LeaseTimes(retry_every=0.5))
        process.runner.register(_Module("other"), interval_seconds=1)
        with pytest.raises(CoreAuthRefused):
            await asyncio.wait_for(process.runner.run(), BOUND)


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

    @pytest.mark.parametrize("fails", [True, False], ids=["failed", "waiting"])
    async def test_a_module_waiting_for_a_change_is_replaced_too(self, start, fails):
        ended: list[int] = []

        async def wait() -> None:
            try:
                if fails:
                    raise RuntimeError("no feed")
                await asyncio.Event().wait()
            finally:
                ended.append(1)

        core = _Core()
        process = start(core, interval=3600, wait=wait)
        await _until(lambda: process.cycles == 1 and (ended or not fails))
        core.leases[M] = ("other/1", core.leases[M][1])
        await _until(lambda: len(process.built) == 2)
        assert ended == [1]
        core.expire(M)
        await _until(lambda: process.built[1].cycles == 1)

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
        with capture_logs() as logs:
            await asyncio.wait_for(swallowed.wait(), BOUND)
            await _until(lambda: len(process.built) == 2)
        assert [e["reason"] for e in _named(logs, "state_not_persisted")] == ["lease_lost"]
        assert [e["will_run_again"] for e in _named(logs, "lease_lost")] == [True]
        assert process.built[0].cycles == 1
        assert core.log == []
        await process.stop()
        assert core.log == []  # nor by the final save

    async def test_without_a_way_to_rebuild_it_stays_stopped(self, start):
        core = _Core()
        process = await self._lose_mid_cycle(core, start, rebuild=False)
        core.expire(M)
        with capture_logs() as logs:
            await _until(lambda: core.statuses["workers-1"]["m"]["lease_held"] is False)
        assert [e["will_run_again"] for e in _named(logs, "lease_lost")] == [False]
        asked, beats = len(core.lease_calls), core.heartbeats
        await asyncio.sleep(0.1)  # 10 keep-alives
        assert (len(process.built), process.cycles) == (1, 2)
        assert len(core.lease_calls) == asked
        # Doing no work, it goes silent, and core calls it stale.
        assert core.heartbeats <= beats + 1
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

    @pytest.mark.parametrize("mid_cycle", [True, False], ids=["mid-cycle", "between-cycles"])
    async def test_a_new_instance_not_yet_restored_is_not_saved(self, start, mid_cycle):
        # The lease is back, the state is not: a save would blank core's copy.
        core = _Core()
        if mid_cycle:
            process = await self._lose_mid_cycle(core, start)
        else:
            process = start(core, interval=3600)
            await _until(lambda: core.log == ["save"])
        core.state["m"] = {"count": 40}
        asked = asyncio.Event()

        async def never(name: str) -> APIResult:
            asked.set()
            await asyncio.Event().wait()

        core.get_component_state = never
        core.expire(M)
        await asyncio.wait_for(asked.wait(), BOUND)
        with capture_logs() as logs:
            await process.stop()
        assert core.state["m"] == {"count": 40}
        assert [e["reason"] for e in _named(logs, "shutdown_persist_skipped")] == ["lease_lost"]

    async def test_a_new_instance_does_not_wait_out_the_old_ones_restore_retry(self, start):
        core = _Core()
        restore = core.get_component_state

        async def unreadable(name: str) -> APIResult:
            return _UNREACHABLE

        core.get_component_state = unreadable
        process = start(core, interval=3600)  # so the retry is 30 seconds away
        reg = process.runner._modules[0]
        await _until(lambda: reg.restore_retry_at > 0)
        core.get_component_state = restore
        core.expire(M)
        await _until(lambda: len(process.built) == 2 and process.built[1].cycles > 0)

    async def test_no_cycle_starts_when_the_lease_goes_during_the_restore(self, start):
        class _Stubborn(_Module):
            async def restore_state(self, state: dict[str, Any] | None) -> None:
                restoring.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.Event().wait()

        restoring = asyncio.Event()
        core = _Core()
        process = start(core)
        module = process.runner._modules[0].module = _Stubborn()
        await asyncio.wait_for(restoring.wait(), BOUND)
        core.leases[M] = ("other/1", core.leases[M][1])
        await _until(lambda: len(process.built) == 2)
        assert module.cycles == 0

    async def test_the_final_save_skips_a_module_whose_lease_just_went(self):
        core = _Core()
        process = _Process(core)
        (reg,) = process.runner._modules
        reg.lease = ModuleLease(core, "m", "one/1", LeaseTimes(stop_after=0))
        await reg.lease.take()
        with capture_logs() as logs:
            await process.runner._persist_all_state()
        assert core.log == []
        assert [e["reason"] for e in _named(logs, "shutdown_persist_skipped")] == ["lease_lost"]

    async def test_a_final_save_is_cut_off_when_the_term_ends(self):
        # Core may be slow to take it, and another holder may have saved.
        core = _Core()
        process = _Process(core)
        (reg,) = process.runner._modules
        process.runner._unsaveable = {}
        reg.lease = ModuleLease(core, "m", "one/1", LeaseTimes(stop_after=0.05))
        await reg.lease.take()

        async def slow(name: str, state: dict[str, Any]) -> APIResult:
            await asyncio.Event().wait()

        core.put_component_state = slow
        with capture_logs() as logs:
            await asyncio.wait_for(process.runner._persist_all_state(), BOUND)
        (failed,) = _named(logs, "shutdown_persist_failed")
        assert (failed["module"], failed["error"]) == ("m", "lease_lost")

    async def test_a_final_save_that_raises_is_logged_as_that(self):
        core = _Core()
        process = _Process(core)
        process.runner._unsaveable = {}

        async def reset(name: str, state: dict[str, Any]) -> APIResult:
            raise httpx.ReadError("reset")

        core.put_component_state = reset
        with capture_logs() as logs:
            await process.runner._persist_all_state()
        (failed,) = _named(logs, "shutdown_persist_failed")
        assert (failed["module"], failed.get("error"), failed["exc_info"]) == ("m", None, True)

    async def test_a_term_that_ran_out_while_the_host_slept_ends_at_once(self, start):
        # The keeper still sleeps: its timer did not count the suspended time.
        core = _Core()
        process = start(core, times=LeaseTimes(renew_every=60))
        await _until(lambda: process.cycles > 0)
        process.runner._modules[0].lease._stop_at = 0.0
        await _until(lambda: len(process.built) == 2 and process.built[1].cycles > 0)
        assert len(process.runner._keepers) == 1  # the old one does not renew too

    async def test_a_renewal_still_on_its_way_does_not_keep_the_old_instance(self, start):
        # The module sees the term end while its keeper is still giving up on
        # a renewal, as a connection that is slow to close makes it do.
        class _SlowToClose(_Core):
            async def acquire_named_lease(self, *args: Any) -> APIResult:
                if M not in self.leases:
                    return await super().acquire_named_lease(*args)
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0.1)
                    self.leases.clear()

        core = _SlowToClose()
        times = LeaseTimes(stop_after=0.1, renew_every=0.02, retry_every=1.0)
        with capture_logs() as logs:
            process = start(core, times=times)
            await _until(lambda: len(process.built) == 2 and process.built[1].cycles > 0)
        assert process.built[1].restored == [{"count": process.built[0].count}]
        assert _named(logs, "lease_lost")[0]["reason"] == "not_renewed"

    @pytest.mark.parametrize("answer", [_UNREACHABLE, _PAGE], ids=["unreachable", "a-page"])
    async def test_a_short_outage_costs_nothing(self, start, answer):
        core = _Core()
        process = start(core)
        await _until(lambda: process.cycles > 0)
        core.lease_answer = answer
        with capture_logs() as logs:
            await _until(lambda: len(_named(logs, "lease_renewal_failed")) > 1)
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


class _LateRenewal(_Core):
    """Renewals reach the lease table only after the lease was released."""

    def __init__(self) -> None:
        super().__init__()
        self.renewing, self.released = asyncio.Event(), asyncio.Event()

    async def acquire_named_lease(self, *args: Any) -> APIResult:
        if M in self.leases:
            self.renewing.set()
            await self.released.wait()
        return await super().acquire_named_lease(*args)

    async def release_named_lease(self, *args: Any) -> APIResult:
        result = await super().release_named_lease(*args)
        self.released.set()
        await asyncio.sleep(0.01)  # a renewal still waiting goes through now
        return result


class TestNoLease:
    @pytest.mark.parametrize(("answer", "event"), [
        (_NO_ROUTE, "lease_unsupported"), (_UNREACHABLE, "lease_not_taken"),
        (_PAGE, "lease_not_taken"),
        (APIResult(ok=True, status_code=200, data={"status": "ok"}), "lease_not_taken"),
        (APIResult(ok=False, status_code=409, error="conflict"), "lease_not_taken")],
        ids=["core-without-leases", "unreachable", "a-page", "another-status", "another-conflict"])
    async def test_nothing_runs_and_it_is_said_once(self, start, answer, event):
        core = _Core()
        core.lease_answer = answer
        with capture_logs() as logs:
            process = start(core)
            await asyncio.sleep(0.15)
            assert (process.cycles, process.built[0].restored) == (0, [])
            (said,) = _named(logs, event)
            assert (said["status_code"], said["detail"]) == (answer.status_code, answer.detail)
            assert said["error"] == ("not_a_lease" if answer.ok else answer.error)
            if event == "lease_unsupported":  # core is too old, or this is not core
                assert all(part in said["remedy"] for part in (
                    "nthlayer-core 5.3.0", "--core-url", "proxy"))
            assert core.statuses["workers-1"]["m"]["consecutive_failures"] > 0
            core.lease_answer = None
            await _until(lambda: process.cycles > 0)

    async def test_what_core_objects_to_is_said(self, start):
        core = _Core()
        core.lease_answer = APIResult(ok=False, status_code=422, error="invalid_parameter",
                                      detail={"param": "holder"})
        with capture_logs() as logs:
            start(core)
            await _until(lambda: len(_named(logs, "lease_not_taken")) == 1)
        assert _named(logs, "lease_not_taken")[0]["detail"] == {"param": "holder"}

    @pytest.mark.parametrize("error, detail", [
        # What the client makes of a page, and of JSON with these two keys.
        ("<html>nginx</html>", None), ("no_route", {"path": "/leases"})], ids=["page", "json"])
    async def test_a_404_says_who_answered(self, start, error, detail):
        core = _Core()
        core.lease_answer = APIResult(ok=False, status_code=404, error=error, detail=detail)
        with capture_logs() as logs:
            start(core)
            await _until(lambda: len(_named(logs, "lease_unsupported")) == 1)
        (said,) = _named(logs, "lease_unsupported")
        assert (said["error"], said["detail"]) == (error, detail)

    @pytest.mark.parametrize("first, then", [
        ((503, "draining"), (503, "unavailable")), ((502, "down"), (503, "down"))],
        ids=["same-status", "same-text"])
    async def test_a_failure_that_changes_is_said_again(self, start, first, then):
        core = _Core()
        with capture_logs() as logs:
            for n, (status, error) in enumerate((first, then), 1):
                core.lease_answer = APIResult(ok=False, status_code=status, error=error)
                if n == 1:
                    start(core)
                await _until(lambda n=n: len(_named(logs, "lease_not_taken")) == n)
            said = [(e["status_code"], e["error"]) for e in _named(logs, "lease_not_taken")]
        assert said == [first, then]

    async def test_a_core_that_hangs_is_named_so(self, start):
        core = _Core()
        hangs = asyncio.Event()

        async def never(*args: Any) -> APIResult:
            await hangs.wait()
            raise AssertionError("not reached")

        core.acquire_named_lease = never
        with capture_logs() as logs:
            start(core)
            await _until(lambda: len(_named(logs, "lease_not_taken")) == 1)
        (said,) = _named(logs, "lease_not_taken")
        assert (said["status_code"], said["error"], said["detail"]) == (
            0, "timeout", {"message": "core did not answer within 0.0s"})

    async def test_the_same_failure_is_said_again_after_core_answered(self, start):
        core = _Core()
        await core.acquire_named_lease(M, "other/1", 30)

        def failures() -> int:
            return core.statuses.get("workers-1", {}).get("m", {}).get("consecutive_failures", 0)

        with capture_logs() as logs:
            core.lease_answer = _UNREACHABLE
            start(core)
            await _until(lambda: failures() > 0)
            core.lease_answer = None
            await _until(lambda: failures() == 0)  # standing by is not failing
            core.lease_answer = _UNREACHABLE
            await _until(lambda: len(_named(logs, "lease_not_taken")) == 2)

    async def test_and_again_after_the_lease_was_held(self, start):
        core = _Core()
        with capture_logs() as logs:
            core.lease_answer = _UNREACHABLE
            process = start(core, times=LeaseTimes(
                stop_after=0.1, renew_every=0.02, retry_every=0.02))
            await _until(lambda: len(_named(logs, "lease_not_taken")) == 1)
            core.lease_answer = None
            await _until(lambda: process.cycles > 0)
            core.lease_answer = _UNREACHABLE
            await _until(lambda: len(_named(logs, "lease_not_taken")) == 2)
        assert _named(logs, "lease_taken")[0]["holder"] == core.leases[M][0]

    async def test_a_lease_that_cannot_be_asked_for_is_reported_at_once(self, start):
        # Not by the keep-alive, which is an hour away.
        core = _Core()
        core.lease_answer = _UNREACHABLE
        start(core, heartbeat_interval=3600)
        await _until(lambda: core.heartbeats > 0)
        assert core.statuses["workers-1"]["m"]["consecutive_failures"] > 0

    async def test_a_state_that_cannot_be_restored_frees_the_lease(self, start):
        core = _Core()
        core.state["m"] = {"count": "not a number"}
        process = start(core)
        await _until(lambda: ("released", M) in core.lease_calls)
        assert process.cycles == 0

    async def test_that_release_is_not_undone_by_a_renewal_on_its_way(self, start):
        core = _LateRenewal()

        async def unusable(name: str) -> APIResult:
            await core.renewing.wait()
            return APIResult(ok=True, status_code=200, data={"count": "not a number"})

        core.get_component_state = unusable
        start(core, times=LeaseTimes(renew_every=0.02))
        await asyncio.wait_for(core.released.wait(), BOUND)
        await asyncio.sleep(0.05)  # for a renewal that was let through
        assert core.holder_of(M) is None

    async def test_a_forced_stop_releases_nothing(self, start):
        core = _Core()
        process = start(core)
        await _until(lambda: process.cycles > 0)
        process.runner.request_shutdown()
        process.runner.request_shutdown()
        await asyncio.wait_for(process.task, BOUND)
        assert "release" not in core.log


    async def test_a_renewal_on_its_way_does_not_take_a_released_lease_back(self, start):
        core = _LateRenewal()
        process = start(core, times=LeaseTimes(renew_every=0.02))
        await asyncio.wait_for(core.renewing.wait(), BOUND)
        beat = core.heartbeat

        async def slow_heartbeat(**kwargs: Any) -> APIResult:
            if core.released.is_set():
                await asyncio.sleep(0.05)  # run() goes on past the release
            return await beat(**kwargs)

        core.heartbeat = slow_heartbeat
        await process.stop()
        assert core.log[-1] == "release"
        assert core.holder_of(M) is None

async def _held_lease(core: _Core, times: LeaseTimes | None = None) -> ModuleLease:
    lease = ModuleLease(core, "m", new_holder("one"), times or LeaseTimes())
    await lease.take()
    return lease


class TestTheLeaseClient:
    """A lease is asked for again every few seconds, so the client's own
    retries only add their log lines, for every module [opensrm-ekl8]."""

    async def test_every_lease_request_goes_through_it_and_nothing_else_does(self):
        core, leases = _Core(), _Core()
        module, second = _Module(), _Module("second")
        runner = ModuleRunner(client=core, lease_client=leases, tick_interval=0.005,
                              heartbeat_interval=0.01, lease_times=QUICK)
        runner.register(module, interval_seconds=0.01, rebuild=_Module)
        runner.register(second, interval_seconds=0.01, rebuild=lambda: _Module("second"))
        names = {M, "workers:second"}
        task = asyncio.create_task(runner.run())
        await _until(lambda: module.cycles > 0 and second.cycles > 0 and core.heartbeats > 0
                     and {("renewed", name) for name in names} <= set(leases.lease_calls))
        runner.request_shutdown()
        await asyncio.wait_for(task, BOUND)
        assert set(leases.lease_calls) == {
            (what, name) for what in ("granted", "renewed", "released") for name in names}
        assert core.lease_calls == []
        assert (leases.heartbeats, leases.state) == (0, {})
        assert core.state == {
            "m": {"count": module.count}, "second": {"count": second.count}}

    @pytest.mark.parametrize("given", [False, True])
    async def test_a_runner_that_makes_its_own_client_makes_one_for_the_leases(
            self, monkeypatch, given):
        made: list[_Core] = []

        def client(**kwargs: Any) -> _Core:
            made.append(_Core())
            made[-1].made_with = kwargs
            return made[-1]

        monkeypatch.setattr("nthlayer_workers.runner.CoreAPIClient", client)
        leases = _Core()
        runner = ModuleRunner(core_url="http://core:9", tick_interval=0.005, lease_times=QUICK,
                              lease_client=leases if given else None)
        module = _Module()
        runner.register(module, interval_seconds=0.01, rebuild=_Module)
        task = asyncio.create_task(runner.run())
        await _until(lambda: module.cycles > 0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert [c.made_with for c in made] == [{"base_url": "http://core:9"}] + (
            [] if given else [{"base_url": "http://core:9", "max_retries": 0}])
        assert made[0].lease_calls == []
        assert (leases if given else made[1]).lease_calls

    async def test_a_core_that_is_down_is_asked_once_each_time(self, caplog):
        """Common's client logs each retry of its own, and says why it failed."""
        def refuse(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        client = CoreAPIClient(base_url="http://core", token="t", max_retries=0)
        client._client = httpx.AsyncClient(
            base_url="http://core", transport=httpx.MockTransport(refuse))
        lease = ModuleLease(client, "m", "one/1")
        result = await asyncio.wait_for(lease.take(), 1.0)
        assert (result.status_code, result.error) == (0, "connection_failed")
        assert "refused" in result.detail["message"]
        assert [r for r in caplog.records if r.name.startswith("nthlayer_common")] == []


class TestRegisteredWithoutRebuild:
    @pytest.mark.parametrize("rebuild", [None, _Module])
    def test_it_is_said_at_once(self, rebuild):
        with capture_logs() as logs:
            runner = ModuleRunner()
            for name in ("a", "b"):
                runner.register(_Module(name), interval_seconds=1, rebuild=rebuild)
        said = _named(logs, "module_registered_without_rebuild")
        assert [(e["module"], e["log_level"], "rebuild" in e["remedy"]) for e in said] == (
            [("a", "warning", True), ("b", "warning", True)] if rebuild is None else [])
        assert len(_named(logs, "module_registered")) == 2


class TestConfirm:
    async def test_the_runner_gives_it_to_every_instance(self, start):
        core = _Core()
        process = start(core)
        await _until(lambda: process.cycles > 0)
        assert await process.built[0].confirm_lease() is True
        core.expire(M)
        await _until(lambda: len(process.built) == 2 and process.built[1].cycles > 0)
        assert await process.built[1].confirm_lease() is True

    async def test_a_lease_held_without_a_gap(self):
        assert await (await _held_lease(_Core())).confirm() is True

    async def test_a_lapsed_lease_is_not_confirmed_then_or_later(self):
        # Core grants it afresh, then would answer "renewed".
        core = _Core()
        lease = await _held_lease(core)
        core.expire(M)
        assert await lease.confirm() is False
        assert (lease.held, await lease.confirm()) == (False, False)

    async def test_a_lapse_shows_even_when_the_answer_that_said_so_was_lost(self):
        core = _Core()
        lease = await _held_lease(core)
        core.expire(M)
        await core.acquire_named_lease(M, "other/1", 30)
        await core.release_named_lease(M, "other/1")
        await core.acquire_named_lease(M, lease.holder, 30)  # granted, unheard
        assert await lease.confirm() is False  # core says "renewed"
        assert (core.lease_calls[-1], lease.held) == (("renewed", M), False)

    async def test_only_a_renewal_confirms(self):
        core = _Core()
        lease = await _held_lease(core)
        core.lease_answer = APIResult(ok=True, status_code=200, data={
            "status": "granted", "acquired_at": core.acquired[M]})
        assert await lease.confirm() is False

    async def test_a_lease_another_took_is_not_confirmed(self):
        core = _Core()
        lease = await _held_lease(core)
        core.leases[M] = ("other/1", core.leases[M][1])
        assert await lease.confirm() is False
        assert (lease.held, lease.current_holder) == (False, "other/1")
        assert lease.lost_because == "taken"

    async def test_no_answer_is_not_confirmed_but_does_not_end_the_term(self):
        core = _Core()
        lease = await _held_lease(core)
        core.lease_answer = _UNREACHABLE
        assert await lease.confirm() is False
        core.lease_answer = None
        assert await lease.confirm() is True

    async def test_a_failed_confirmation_ends_the_keeping(self):
        core = _Core()
        lease = await _held_lease(core)
        keeping = asyncio.create_task(lease.keep())
        await asyncio.sleep(0)
        core.expire(M)
        await lease.confirm()
        asked = len(core.lease_calls)
        assert await asyncio.wait_for(keeping, BOUND) == "lapsed"
        assert len(core.lease_calls) == asked  # not asked for again

    async def test_a_term_that_is_over_is_not_confirmed(self):
        # Nor is core asked: it would give this process the lease again.
        core = _Core()
        lease = ModuleLease(core, "m", "one/1", LeaseTimes(stop_after=0))
        await lease.take()
        assert await lease.confirm() is False
        assert core.lease_calls == [("granted", M)]

    async def test_an_answer_that_comes_after_the_term_is_not_confirmed(self):
        core = _Core()
        lease = ModuleLease(core, "m", "one/1", LeaseTimes(stop_after=0.1))
        await lease.take()

        async def late(*args: Any) -> APIResult:
            result = await CoreLeases.acquire_named_lease(core, *args)
            time.sleep(0.2)  # a blocked loop: the timeout cannot fire first
            return result

        core.acquire_named_lease = late
        assert await lease.confirm() is False

    async def test_a_term_that_ended_is_not_revived_by_a_late_answer(self, monkeypatch):
        # Core is right to say "renewed", but the module may have stopped.
        now = [100.0]
        monkeypatch.setattr("nthlayer_workers.leases._now", lambda: now[0])
        core = _Core()
        lease = await _held_lease(core)

        async def late(*args: Any) -> APIResult:
            now[0] = 126.0
            return APIResult(ok=True, status_code=200, data={
                "status": "renewed", "acquired_at": core.acquired[M]})

        core.acquire_named_lease = late
        now[0] = 124.0
        assert await lease.confirm() is False
        assert lease.held is False

    async def test_an_answer_to_a_lease_lost_meanwhile_does_not_revive_it(self):
        core = _Core()
        lease = await _held_lease(core)
        answered = asyncio.Event()

        async def held_up(*args: Any) -> APIResult:
            result = await CoreLeases.acquire_named_lease(core, *args)
            await answered.wait()
            return result

        core.acquire_named_lease = held_up
        confirming = asyncio.create_task(lease.confirm())
        await asyncio.sleep(0)
        await lease.release()
        answered.set()
        assert await confirming is False
        assert lease.held is False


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
        core = _Core()

        async def hang(*args: Any) -> APIResult:
            await asyncio.Event().wait()

        times = LeaseTimes(stop_after=60, renew_every=60, retry_every=0.02)
        lease = ModuleLease(core, "m", "one/1", times)
        await lease.take()
        core.acquire_named_lease = hang
        assert await asyncio.wait_for(lease.confirm(), BOUND) is False
        assert lease.held is True  # to be asked again, well before the term ends
        result = await asyncio.wait_for(lease.take(), BOUND)
        assert (result.ok, lease.held, lease.time_left) == (False, False, 0.0)

    async def test_core_is_asked_for_the_whole_ttl(self):
        core = _Core()
        lease = await _held_lease(core)
        assert core.leases[M][1] - time.monotonic() > lease.times.stop_after + 1

    async def test_an_answer_that_is_no_lease_is_named(self):
        core = _Core()
        core.lease_answer = _PAGE
        assert (await ModuleLease(core, "m", "one/1").take()).error == "not_a_lease"

    async def test_renewals_keep_their_interval(self):
        core = _Core()
        lease = ModuleLease(core, "m", "one/1", LeaseTimes(renew_every=0.2, retry_every=0.01))
        renew, asked = core.acquire_named_lease, [time.monotonic()]
        await lease.take()

        async def noted(*args: Any) -> APIResult:
            asked.append(time.monotonic())
            return await renew(*args)

        core.acquire_named_lease = noted
        keeping = asyncio.create_task(lease.keep())
        await _until(lambda: len(asked) == 4)
        keeping.cancel()
        assert min(b - a for a, b in itertools.pairwise(asked)) > 0.15

    async def test_a_renewal_is_counted_from_when_it_was_sent_too(self, monkeypatch):
        now = [100.0]
        monkeypatch.setattr("nthlayer_workers.leases._now", lambda: now[0])
        core = _Core()
        lease = ModuleLease(core, "m", "one/1", LeaseTimes(stop_after=25.0))
        await lease.take()

        async def four_seconds(*args: Any) -> APIResult:
            now[0] += 4
            return APIResult(ok=True, status_code=200, data={
                "status": "renewed", "acquired_at": core.acquired[M]})

        core.acquire_named_lease = four_seconds
        now[0] = 110.0
        assert await lease.confirm() is True
        now[0] = 134.9
        assert lease.held is True
        now[0] = 135.0
        assert lease.held is False

    async def test_an_earlier_renewal_answered_last_does_not_shorten_it(self, monkeypatch):
        now = [100.0]
        monkeypatch.setattr("nthlayer_workers.leases._now", lambda: now[0])
        core = _Core()
        lease = ModuleLease(core, "m", "one/1", LeaseTimes(stop_after=25.0))
        await lease.take()
        renew, first_may_answer = core.acquire_named_lease, asyncio.Event()

        async def held_up(*args: Any) -> APIResult:
            await first_may_answer.wait()
            return await renew(*args)

        core.acquire_named_lease = held_up
        now[0] = 110.0
        first = asyncio.create_task(lease.confirm())
        await asyncio.sleep(0)
        core.acquire_named_lease = renew
        now[0] = 113.0
        assert await lease.confirm() is True
        first_may_answer.set()
        assert await first is True
        now[0] = 137.9
        assert lease.held is True

    async def test_asking_again_starts_afresh(self):
        core = _Core()
        lease = ModuleLease(core, "m", "one/1", LeaseTimes(stop_after=0.05, renew_every=0.01,
                                                            retry_every=0.01))
        await lease.take()
        core.expire(M)
        assert await lease.confirm() is False  # lapsed
        await lease.take()
        core.lease_answer = _UNREACHABLE
        assert await asyncio.wait_for(lease.keep(), BOUND) == "not_renewed"
        await lease.take()
        assert lease.held is False

        held = await _held_lease(_Core())
        held.client.lease_answer = _UNREACHABLE
        await held.take()
        assert held.held is False

    @pytest.mark.parametrize("hangs", [False, True], ids=["between-renewals", "in-a-renewal"])
    async def test_it_ends_on_time(self, hangs):
        core = _Core()
        times = LeaseTimes(stop_after=0.1, renew_every=0.02 if hangs else 60, retry_every=60)
        lease = ModuleLease(core, "m", "one/1", times)
        await lease.take()

        async def hang(*args: Any) -> APIResult:
            await asyncio.Event().wait()

        core.acquire_named_lease = hang
        assert await asyncio.wait_for(lease.keep(), BOUND) == "not_renewed"

    async def test_a_failed_renewal_is_retried_sooner(self):
        core = _Core()
        lease = ModuleLease(core, "m", "one/1", LeaseTimes(renew_every=0.5, retry_every=0.01))
        await lease.take()
        asked: list[float] = []

        async def fail(*args: Any) -> APIResult:
            asked.append(time.monotonic())
            return _UNREACHABLE

        core.acquire_named_lease = fail
        keeping = asyncio.create_task(lease.keep())
        await _until(lambda: len(asked) >= 5)
        keeping.cancel()
        assert asked[4] - asked[0] < 4 * 0.5

    @pytest.mark.parametrize("back", [False, True], ids=["core-stays-down", "core-is-back"])
    async def test_a_renewal_that_fails_is_tried_once_more_before_the_end(self, back):
        """The client does not retry a lease request, so this is what an outage
        that ends just in time does not cost the lease [opensrm-ekl8]."""
        core = _Core()
        times = LeaseTimes(stop_after=1.0, renew_every=0.2, retry_every=60, last_try=0.4)
        lease = await _held_lease(core, times)
        renews, left = core.acquire_named_lease, []

        async def fails_at_first(*args: Any) -> APIResult:
            left.append(lease.time_left)
            return await renews(*args) if back and len(left) > 1 else _UNREACHABLE

        core.acquire_named_lease = fails_at_first
        keeping = asyncio.create_task(lease.keep())
        if back:
            await _until(lambda: len(left) == 2 and lease.time_left > 0.5)
            keeping.cancel()
        else:
            assert await asyncio.wait_for(keeping, BOUND) == "not_renewed"
            assert len(left) == 2
        assert 0.5 < left[0] <= 0.8
        assert 0 < left[1] <= 0.4

    async def test_a_renewal_core_does_not_answer_is_named_so(self):
        lease = await _held_lease(_Core(), times=LeaseTimes(retry_every=0.1))

        async def never(*args: Any) -> APIResult:
            await asyncio.Event().wait()
            raise AssertionError("not reached")

        lease.client.acquire_named_lease = never
        with capture_logs() as logs:
            assert await lease.confirm() is False
        (said,) = _named(logs, "lease_renewal_failed")
        assert (said["error"], said["detail"]) == (
            "timeout", {"message": "core did not answer within 0.1s"})
        assert 20 < said["seconds_left"] <= 24.9  # of 25, less the 0.1 asked and a slow machine
        assert lease.held is True

    async def test_an_error_the_client_raises_is_not_called_a_timeout(self):
        lease = await _held_lease(_Core())

        async def damaged(*args: Any) -> APIResult:
            raise httpx.DecodingError("damaged body")  # the client lets it through

        lease.client.acquire_named_lease = damaged
        with capture_logs() as logs:
            assert await lease.confirm() is False
        (said,) = _named(logs, "lease_renewal_failed")
        assert (said["status_code"], said["error"], said["detail"]) == (
            0, "DecodingError('damaged body')", None)

    async def test_what_core_says_to_a_renewal_or_a_release_is_logged_whole(self):
        core = _Core()
        lease = await _held_lease(core)
        answer = APIResult(ok=False, status_code=500, error="internal", detail={"id": 7})
        core.lease_answer = answer

        async def refuses(*args: Any) -> APIResult:
            return answer

        core.release_named_lease = refuses
        with capture_logs() as logs:
            await lease.confirm()
            await lease.release()
        for event in ("lease_renewal_failed", "lease_release_failed"):
            (said,) = _named(logs, event)
            assert (said["status_code"], said["error"], said["detail"]) == (500, "internal", {"id": 7})

    async def test_an_error_that_escapes_the_client_is_no_answer(self):
        core = _Core()

        async def damaged(*args: Any) -> APIResult:
            raise httpx.DecodingError("damaged body")

        core.acquire_named_lease = core.release_named_lease = damaged
        lease = ModuleLease(core, "m", "one/1")
        assert (await lease.take()).ok is False
        lease = await _held_lease(_Core())
        lease.client.release_named_lease = damaged
        with capture_logs() as logs:
            await lease.release()
        assert len(_named(logs, "lease_release_failed")) == 1
        assert lease.held is False

    @pytest.mark.parametrize(("held_by", "warnings"), [("us", 0), ("no-one", 0), ("another", 1)])
    async def test_a_release_that_fails_is_logged(self, held_by, warnings):
        core = _Core()
        lease = await _held_lease(core)
        if held_by == "no-one":
            core.expire(M)
        elif held_by == "another":
            core.leases[M] = ("other/1", core.leases[M][1])
        with capture_logs() as logs:
            await lease.release()
        assert len(_named(logs, "lease_release_failed")) == warnings

    def test_the_default_times_are_the_decided_ones(self):
        # workers-module-leases.md, item 3. README promises a takeover within
        # 35 seconds: the TTL and one standby interval.
        times = LeaseTimes()
        assert times == LeaseTimes(
            ttl=30, stop_after=25.0, renew_every=10.0, retry_every=5.0, last_try=1.0)
        assert times.stop_after < times.ttl
        # Two renewals can fail before the module has to stop.
        assert times.renew_every + 2 * times.retry_every < times.stop_after

    @pytest.mark.parametrize("instance_id", ["workers-1", "p" * 300], ids=["short", "long"])
    async def test_no_two_holders_are_alike_and_core_takes_them(self, instance_id):
        first, second = new_holder(instance_id), new_holder(instance_id)
        assert first != second
        assert first.startswith(instance_id[:200])
        lease = ModuleLease(_Core(), "m", first)
        assert (await lease.take()).ok is True

    @pytest.mark.parametrize("has_boottime", [True, False])
    def test_the_clock_counts_suspended_time_where_it_can(self, monkeypatch, has_boottime):
        monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
        monkeypatch.setattr(time, "clock_gettime", lambda clock: {7: -1.0}[clock], raising=False)
        if not has_boottime:
            monkeypatch.delattr(time, "CLOCK_BOOTTIME")
        assert _now() == (-1.0 if has_boottime else pytest.approx(time.monotonic(), abs=BOUND))
