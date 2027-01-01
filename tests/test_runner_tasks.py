"""Each module runs in its own task [opensrm-xko6].

The runner used to await due modules one after another, so a slow cycle (an
LLM call in respond, a drift query) held every module behind it and the
heartbeat. Decision: workers-event-triggered-reconcilers.md, point 5, in the
front door (nthlayer/docs/superpowers/decisions/).

Core's answers are APIResults as CoreAPIClient builds them: 404 ``not_found``
for a component that never saved, 401 ``unauthorized`` for a refused token,
status 0 ``connection_failed`` once its retries run out. An answer it cannot
decode escapes the client as httpx.DecodingError.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx
import pytest
from nthlayer_common.api_client import APIResult
from structlog.testing import capture_logs

from nthlayer_workers.runner import CoreAuthRefused, ModuleRunner
from tests.core_leases import CoreLeases

BOUND = 5.0  # how long a run may take before the test fails instead of hanging
SOON = 0.05  # long enough for several ticks of 0.01s

_NOT_FOUND = APIResult(ok=False, status_code=404, error="not_found")
_UNREACHABLE = APIResult(ok=False, status_code=0, error="connection_failed")
_UNAUTHORIZED = APIResult(ok=False, status_code=401, error="unauthorized",
                          detail={"token_sent": True})
_OK = APIResult(ok=True, status_code=200, data={})


async def _hang() -> None:
    await asyncio.Event().wait()


class _Core(CoreLeases):
    """A core client double: ``restores`` queues a module's restore answers
    (an APIResult, or a coroutine function to await), the last one repeating."""

    token = "tkn"

    def __init__(self, restores: dict[str, list[Any]] | None = None,
                 on_heartbeat: Callable[[int], Awaitable[APIResult | None]] | None = None):
        super().__init__()
        self.restores = restores or {}
        self.on_heartbeat = on_heartbeat
        self.asked_for: list[str] = []
        self.saved: list[str] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.senders: set[tuple[Any, ...]] = set()

    async def get_component_state(self, name: str) -> APIResult:
        self.asked_for.append(name)
        queue = self.restores.get(name, [_NOT_FOUND])
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, APIResult):
            return answer
        return await answer()

    async def put_component_state(self, name: str, state: dict[str, Any]) -> APIResult:
        self.saved.append(name)
        return _OK

    async def heartbeat(self, *, component: str, instance_id: str,
                        state: dict[str, Any]) -> APIResult:
        self.heartbeats.append(state["module_status"])
        self.senders.add((component, instance_id, *state["modules"]))
        answer = None
        if self.on_heartbeat is not None:
            answer = await self.on_heartbeat(len(self.heartbeats))
        return answer or _OK


class _Module:
    def __init__(self, name: str, cycle: Callable[[], Awaitable[None]] | None = None,
                 restore_error: Exception | None = None):
        self.name = name
        self._cycle = cycle
        self._restore_error = restore_error
        self.started = 0
        self.finished = 0
        self.running = 0
        self.most_at_once = 0
        self.cut_off = False

    async def restore_state(self, state: dict[str, Any] | None) -> None:
        if self._restore_error is not None:
            raise self._restore_error

    async def process_cycle(self) -> None:
        self.started += 1
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        try:
            if self._cycle is not None:
                await self._cycle()
            self.finished += 1
        except asyncio.CancelledError:
            self.cut_off = True
            raise
        finally:
            self.running -= 1

    async def get_state(self) -> dict[str, Any]:
        return {"cycles": self.finished}


def _runner(core: _Core, *modules: _Module, interval: float = 0.01, **kwargs: Any) -> ModuleRunner:
    kwargs.setdefault("drain_timeout", SOON)
    runner = ModuleRunner(client=core, tick_interval=0.01, final_save_timeout=1.0, **kwargs)
    for module in modules:
        runner.register(module, interval_seconds=interval)
    return runner


async def _run_until(runner: ModuleRunner, condition: Callable[[], bool]) -> None:
    """Run until ``condition`` holds, then shut down and wait for the end.
    A condition that never holds is a TimeoutError."""
    task = asyncio.create_task(runner.run())
    try:
        async with asyncio.timeout(BOUND):
            while not condition():
                if task.done():
                    break
                await asyncio.sleep(0.005)
            runner.request_shutdown()
            await task
    finally:
        task.cancel()


class TestASlowModuleHoldsNoOther:
    async def test_a_cycle_that_never_ends_does_not_delay_the_others(self):
        stuck, before, after = _Module("stuck", _hang), _Module("before"), _Module("after")
        core = _Core()
        await _run_until(_runner(core, before, stuck, after),
                         lambda: before.finished >= 3 and after.finished >= 3)
        assert (stuck.started, stuck.finished) == (1, 0)
        assert "stuck" not in core.saved

    async def test_a_restore_retry_that_never_ends_does_not_delay_the_others(self):
        waiting, ok = _Module("waiting"), _Module("ok")
        core = _Core(restores={"waiting": [_UNREACHABLE, _hang]})
        await _run_until(_runner(core, waiting, ok), lambda: ok.finished >= 3)
        assert waiting.started == 0
        assert "waiting" not in core.saved

    async def test_a_heartbeat_that_never_ends_does_not_delay_the_modules(self):
        async def hang(_count: int) -> None:
            await _hang()

        module = _Module("a")
        core = _Core(on_heartbeat=hang)
        runner = _runner(core, module)
        await _run_until(runner, lambda: bool(core.heartbeats) and module.finished >= 5)

    async def test_a_module_never_overlaps_itself(self):
        async def longer_than_the_interval() -> None:
            await asyncio.sleep(0.03)

        module = _Module("a", longer_than_the_interval)
        await _run_until(_runner(_Core(), module), lambda: module.finished >= 3)
        assert module.most_at_once == 1


class TestStartAndStop:
    async def test_a_restore_that_takes_long_holds_no_other_module(self):
        # Each is restored once its own lease is taken [opensrm-6aww].
        a, b = _Module("a"), _Module("b")
        await _run_until(_runner(_Core({"b": [_hang]}), a, b), lambda: a.finished > 1)
        assert b.started == 0

    async def test_a_token_refused_during_the_drain_is_still_an_error(self):
        async def refused() -> APIResult:
            runner.request_shutdown()
            await asyncio.sleep(0.02)
            return _UNAUTHORIZED

        async def stuck(_: int) -> None:
            await _hang()  # so that only the heartbeat is left when a's task ends

        core = _Core({"a": [_UNREACHABLE, refused]}, on_heartbeat=stuck)
        runner = _runner(core, _Module("a"), interval=1, restore_retry_seconds=SOON,
                         heartbeat_interval=0.01, drain_timeout=1.0)
        with pytest.raises(CoreAuthRefused):
            await asyncio.wait_for(runner.run(), BOUND)
        assert len(core.heartbeats) == 1  # it was still on its way


class TestAModuleIsWaitedForWhenItIsStopped:
    async def test_its_clean_up_ends_before_the_run_does(self):
        cleaned = False

        async def cycle() -> None:
            nonlocal cleaned
            try:
                await _hang()
            finally:
                await asyncio.sleep(0.05)
                cleaned = True

        async def refused() -> None:
            await asyncio.sleep(0.02)
            raise asyncio.CancelledError  # a stray one: the runner's crash path

        runner = _runner(_Core(), _Module("a", cycle), _Module("b", refused))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner.run(), BOUND)
        assert cleaned


class TestStateCallsUseTheModulesOwnClient:
    """CoreAPIClient closes its connections when a call cannot connect, so a
    client shared by modules saving at the same time loses their saves."""

    async def test_each_module_restores_and_saves_through_the_client_it_registered(self):
        shared, own_a, own_b = _Core(), _Core(), _Core()
        a, b = _Module("a"), _Module("b")
        runner = _runner(shared)
        runner.register(a, interval_seconds=3600, client=own_a)
        runner.register(b, interval_seconds=3600, client=own_b)
        await _run_until(runner, lambda: a.finished == b.finished == 1)
        # Restored, saved after the cycle, saved at shutdown.
        assert (own_a.asked_for, own_a.saved) == (["a"], ["a", "a"])
        assert (own_b.asked_for, own_b.saved) == (["b"], ["b", "b"])
        assert (shared.asked_for, shared.saved) == ([], [])
        # The heartbeat is the process's: the runner's client sends it.
        assert shared.heartbeats and not own_a.heartbeats and not own_b.heartbeats


class TestOneFailureStopsThemAll:
    """What ends the process ends it as before: raised, bare, with nothing
    left running."""

    async def test_a_refused_restore_retry_is_raised_and_the_rest_cancelled(self):
        refused, busy = _Module("refused"), _Module("busy", _hang)
        core = _Core(restores={"refused": [_UNREACHABLE, _UNAUTHORIZED]})
        with pytest.raises(CoreAuthRefused):
            await asyncio.wait_for(_runner(core, refused, busy).run(), BOUND)
        assert busy.cut_off is True
        assert (refused.started, core.saved) == (0, [])

    async def test_a_refusal_is_raised_when_other_tasks_end_in_the_same_instant(self):
        # 20 modules end for good, on the turn of the loop core refuses one.
        answer_now = asyncio.Event()

        async def bad_state() -> APIResult:
            await answer_now.wait()
            return _NOT_FOUND

        async def refused() -> APIResult:
            await answer_now.wait()
            await asyncio.sleep(0)  # the others' last tick
            return _UNAUTHORIZED

        ending = [_Module(f"m{n}", restore_error=ValueError("bad state")) for n in range(20)]
        core = _Core({m.name: [_UNREACHABLE, bad_state] for m in ending}
                     | {"a": [_UNREACHABLE, refused]})
        runner = _runner(core, *ending, _Module("a"), restore_retry_seconds=0)
        runner.tick_interval = 0
        asyncio.get_running_loop().call_later(SOON, answer_now.set)
        asyncio.get_running_loop().call_later(4 * SOON, runner.request_shutdown)
        # capture_logs: printing 20 tracebacks can take longer than BOUND.
        with capture_logs(), pytest.raises(CoreAuthRefused):
            await asyncio.wait_for(runner.run(), BOUND)

    async def test_a_stray_cancellation_is_raised_and_the_rest_cancelled(self):
        busy = _Module("busy", _hang)

        async def cancelled_once_busy_runs() -> None:
            while not busy.started:
                await asyncio.sleep(0)
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(
                _runner(_Core(), _Module("stray", cancelled_once_busy_runs), busy).run(), BOUND)
        assert busy.cut_off is True

    async def test_a_module_that_swallows_its_cancellation_does_not_hold_the_exit(self):
        # asyncio.wait_for can do this before Python 3.12, when what it waits
        # for finishes as the cancellation arrives
        # (https://github.com/python/cpython/issues/86296).
        async def swallow() -> None:
            try:
                await _hang()
            except asyncio.CancelledError:
                return

        core = _Core(restores={"refused": [_UNREACHABLE, _UNAUTHORIZED]})
        runner = _runner(core, _Module("refused"), _Module("swallows", swallow))
        task = asyncio.create_task(runner.run())
        done, _ = await asyncio.wait({task}, timeout=1.0)
        runner.request_shutdown()  # ends the run if the refusal did not
        await asyncio.wait({task}, timeout=BOUND)
        assert done == {task}
        assert isinstance(task.exception(), CoreAuthRefused)


class TestShutdown:
    async def test_every_cycle_in_flight_gets_the_whole_drain(self):
        # Both are running when the signal comes. Run one after another, the
        # second would not have started.
        async def a_while() -> None:
            await asyncio.sleep(0.2)

        first, second = _Module("first", a_while), _Module("second", a_while)
        core = _Core()
        await _run_until(_runner(core, first, second, interval=3600, drain_timeout=0.3),
                         lambda: first.started == 1)
        assert (first.finished, second.finished) == (1, 1)
        assert sorted(core.saved) == ["first", "first", "second", "second"]

    async def test_the_first_to_finish_its_drain_does_not_cut_off_the_rest(self):
        # Nor when a heartbeat is still on its way.
        async def stuck(count: int) -> None:
            if count == 1:
                await _hang()

        first = _Module("first", lambda: asyncio.sleep(0.1))
        second = _Module("second", lambda: asyncio.sleep(0.3))
        core = _Core(on_heartbeat=stuck)
        await _run_until(_runner(core, first, second, interval=3600, drain_timeout=3),
                         lambda: second.started == 1 and len(core.heartbeats) == 1)
        assert (first.finished, second.finished) == (1, 1)
        assert {"first", "second"} <= set(core.saved)

    async def test_a_module_restored_after_the_signal_starts_no_cycle(self):
        restoring, answer = asyncio.Event(), asyncio.Event()

        async def answer_later() -> APIResult:
            restoring.set()
            await answer.wait()
            return _NOT_FOUND

        module = _Module("late")
        core = _Core(restores={"late": [_UNREACHABLE, answer_later]})
        runner = _runner(core, module, drain_timeout=BOUND)
        task = asyncio.create_task(runner.run())
        await asyncio.wait_for(restoring.wait(), BOUND)
        runner.request_shutdown()
        answer.set()
        await asyncio.wait_for(task, BOUND)
        assert module.started == 0

    async def test_every_cycle_cut_off_is_left_unsaved(self):
        one, two, done = _Module("one", _hang), _Module("two", _hang), _Module("done")
        core = _Core()
        await _run_until(_runner(core, one, two, done, interval=3600),
                         lambda: one.started == two.started == done.finished == 1)
        assert (one.cut_off, two.cut_off) == (True, True)
        assert core.saved == ["done", "done"]  # its cycle, then the final save

    async def test_a_heartbeat_in_flight_does_not_use_up_the_drain(self):
        async def hang_the_first(count: int) -> None:
            if count == 1:
                await _hang()

        core = _Core(on_heartbeat=hang_the_first)
        runner = _runner(core, _Module("a"), interval=3600, drain_timeout=3600)
        await _run_until(runner, lambda: len(core.heartbeats) == 1)
        assert len(core.heartbeats) == 2  # the final save's still goes out


class TestHeartbeat:
    async def test_it_shows_a_cycle_still_running(self):
        stuck, ok = _Module("stuck", _hang), _Module("ok")
        core = _Core()
        await _run_until(_runner(core, stuck, ok), lambda: len(core.heartbeats) >= 3)
        status = core.heartbeats[2]
        started = datetime.fromisoformat(status["stuck"]["running_since"])
        assert started.utcoffset().total_seconds() == 0
        assert status["stuck"]["last_success"] is None
        # The final heartbeat goes out after the drain cut the cycle off.
        assert core.heartbeats[-1]["stuck"]["running_since"] is None

    @pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
    async def test_a_finished_cycle_is_no_longer_running(self, fails):
        async def cycle() -> None:
            if fails:
                raise RuntimeError("prometheus down")

        module = _Module("a", cycle)
        runner = _runner(_Core(), module)
        await runner._run_module(runner._modules[0])
        assert module.started == 1
        assert runner._modules[0].status()["running_since"] is None

    async def test_a_failed_cycle_is_reported_at_once(self):
        # Not at the next keep-alive, 10 seconds on, or after the next cycle.
        async def cycle() -> None:
            await asyncio.sleep(0.05)  # past the heartbeat of its start
            raise RuntimeError("prometheus down")

        core = _Core()
        await _run_until(
            _runner(core, _Module("a", cycle), interval=3600),
            lambda: any(h["a"]["consecutive_failures"] == 1 for h in core.heartbeats))

    async def test_a_send_that_raises_stops_nothing(self):
        async def damage_the_first(count: int) -> None:
            if count == 1:
                raise httpx.DecodingError("damaged body")

        module = _Module("a")
        core = _Core(on_heartbeat=damage_the_first)
        await _run_until(_runner(core, module), lambda: len(core.heartbeats) >= 3)
        assert module.finished >= 2

    @pytest.mark.parametrize("answer", [
        _UNREACHABLE, APIResult(ok=False, status_code=503, error="http_503"),
        httpx.DecodingError("damaged body"),
    ], ids=["unreachable", "503", "raises"])
    async def test_one_core_did_not_take_is_logged_and_sent_again(self, answer):
        # The only heartbeat this runner has to send: its one module will
        # never run, so nothing else would report why.
        async def refuse_the_first(count: int) -> APIResult | None:
            if count == 1 and isinstance(answer, Exception):
                raise answer
            return answer if count == 1 else None

        module = _Module("a", restore_error=ValueError("cannot read the saved levels"))
        core = _Core(on_heartbeat=refuse_the_first)
        runner = _runner(core, module, heartbeat_interval=0.02)
        with capture_logs() as logs:
            task = asyncio.create_task(runner.run())
            await asyncio.sleep(0.3)
            sent = len(core.heartbeats)
            runner.request_shutdown()
            await asyncio.wait_for(task, BOUND)
        assert sent == 2  # refused, then taken, then quiet
        (event,) = [e for e in logs if e["event"] == "heartbeat_failed"]
        assert (event["status_code"], event["error"]) == (
            (None, repr(answer)) if isinstance(answer, Exception)
            else (answer.status_code, answer.error))

    async def test_what_changes_during_a_send_is_sent_next(self):
        # b fails for good while the heartbeat about a is on its way. Nothing
        # will run, so no later heartbeat would say so.
        b_failed = asyncio.Event()

        async def hold_the_first(count: int) -> None:
            if count == 1:
                await b_failed.wait()

        async def restored_late() -> APIResult:
            asyncio.get_running_loop().call_later(0.03, b_failed.set)
            return _NOT_FOUND

        a, b = (_Module(name, restore_error=ValueError("bad state")) for name in "ab")
        core = _Core({"b": [_UNREACHABLE, restored_late]}, on_heartbeat=hold_the_first)
        runner = _runner(core, a, b, restore_retry_seconds=0.05)
        await _run_until(runner, lambda: len(core.heartbeats) >= 2)
        assert [h["b"]["restore_failed"] for h in core.heartbeats][:2] == [False, True]

    @pytest.mark.parametrize("bad_first", [True, False])
    async def test_an_idle_runner_still_reports_in(self, bad_first):
        # `serve --modules observe.topology` runs once a day; core calls a
        # component degraded after 30s of silence (its GET /heartbeats).
        # One module that will never run does not silence the other.
        bad, module = _Module("bad", restore_error=ValueError("bad state")), _Module("a")
        modules = [bad, module] if bad_first else [module, bad]
        core = _Core()
        await _run_until(
            _runner(core, *modules, interval=3600, heartbeat_interval=0.03,
                    instance_id="split-a"),
            lambda: len(core.heartbeats) >= 8)
        assert core.senders == {("workers", "split-a", *(m.name for m in modules))}
        assert module.finished == 1

    async def test_the_keep_alive_waits_its_interval_each_time(self):
        core = _Core()
        runner = _runner(core, _Module("a"), interval=3600, heartbeat_interval=0.1)
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.55)  # some 55 ticks
        assert 2 <= len(core.heartbeats) <= 8
        runner.request_shutdown()
        await asyncio.wait_for(task, BOUND)

    async def test_the_default_keep_alive_fits_core_s_silence_limit(self):
        assert ModuleRunner().heartbeat_interval * 2 < 30

    async def test_a_runner_with_nothing_left_to_run_goes_quiet(self):
        module = _Module("a", restore_error=ValueError("cannot read the saved levels"))
        core = _Core()
        runner = _runner(core, module, heartbeat_interval=0.02)
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.3)  # fifteen keep-alives, were any sent
        assert [h["a"]["restore_failed"] for h in core.heartbeats] == [True]
        assert not task.done()  # it waits for its shutdown, as before
        runner.request_shutdown()
        await asyncio.wait_for(task, BOUND)


class _Woken(_Module):
    """A module with ``wait_for_change``, which returns when ``change`` is set."""

    def __init__(self, name: str, **kwargs: Any):
        super().__init__(name, **kwargs)
        self.change = asyncio.Event()
        self.waits = 0
        self.waiting = 0
        self.waited_in_a_cycle = False
        self.error: BaseException | None = None

    async def wait_for_change(self) -> None:
        self.waits += 1
        self.waiting += 1
        try:
            if self.error is not None:
                raise self.error
            await self.change.wait()
            self.change.clear()
        finally:
            self.waiting -= 1

    async def process_cycle(self) -> None:
        self.waited_in_a_cycle |= self.waiting > 0
        await super().process_cycle()


class TestAChangeWakesAModule:
    """[opensrm-iibu]"""

    async def test_it_runs_at_once_and_not_at_its_interval(self):
        module = _Woken("a")
        core = _Core()

        def two_changes() -> bool:
            if module.waiting and module.finished < 3:
                module.change.set()
            return module.finished >= 3

        await _run_until(_runner(core, module, interval=3600), two_changes)
        assert core.saved == ["a"] * 4  # each cycle, then the final save
        assert not module.waited_in_a_cycle

    async def test_without_a_change_it_runs_at_its_interval(self):
        module = _Woken("a")
        await _run_until(_runner(_Core(), module, interval=0.03), lambda: module.finished >= 3)
        assert (module.waiting, module.waited_in_a_cycle) == (0, False)
        assert module.waits >= 2

    async def test_changes_without_a_pause_do_not_run_it_without_one(self):
        module = _Woken("a")
        module.change.clear = lambda: None
        module.change.set()
        runner = _runner(_Core(), module, interval=3600)
        runner.tick_interval = 0.05
        loop = asyncio.get_running_loop()
        start = loop.time()
        await _run_until(runner, lambda: module.finished >= 4)
        assert loop.time() - start >= 3 * 0.05

    @pytest.mark.parametrize("error", [RuntimeError("no feed"), asyncio.CancelledError()],
                             ids=["raises", "cancelled"])
    async def test_a_wait_that_fails_is_tried_once_a_cycle(self, error):
        module, other = _Woken("a"), _Module("b")
        module.error = error
        core = _Core()
        runner = _runner(core, other)
        runner.register(module, interval_seconds=0.1)
        await _run_until(runner, lambda: module.finished >= 3)
        assert module.waits <= module.finished

    async def test_a_wait_that_fails_neither_runs_it_nor_delays_the_shutdown(self):
        module, other = _Woken("a"), _Module("b")
        module.error = RuntimeError("no feed")
        runner = _runner(_Core(), other, drain_timeout=BOUND)
        runner.register(module, interval_seconds=3600)
        with capture_logs() as logs:
            await _run_until(runner, lambda: other.finished >= 10)
        assert (module.finished, module.waits) == (1, 1)
        assert "drain_timed_out" not in [e["event"] for e in logs]

    async def test_it_does_not_wait_before_it_is_restored(self):
        module, other = _Woken("a"), _Module("b")
        core = _Core(restores={"a": [_UNREACHABLE]})
        runner = _runner(core, other)
        runner.register(module, interval_seconds=3600)  # and so its next try is far off
        await _run_until(runner, lambda: other.finished >= 5)
        assert (core.asked_for.count("a"), module.waits) == (1, 0)

    @pytest.mark.parametrize("error", [None, RuntimeError("no feed")], ids=["waiting", "failed"])
    async def test_it_does_not_hold_the_exit_when_it_swallows_its_cancellation(self, error):
        async def swallow() -> None:
            with contextlib.suppress(asyncio.CancelledError):
                await _hang()

        core = _Core(restores={"refused": [_UNREACHABLE, _UNAUTHORIZED]})
        module = _Woken("swallows", cycle=swallow)
        module.error = error
        runner = _runner(core, _Module("refused"))
        runner.register(module, interval_seconds=3600)
        with pytest.raises(CoreAuthRefused):
            await asyncio.wait_for(runner.run(), BOUND)

    async def test_a_shutdown_ends_the_wait_and_saves(self):
        module = _Woken("a")
        core = _Core()
        with capture_logs() as logs:
            await _run_until(_runner(core, module, interval=3600, drain_timeout=BOUND),
                             lambda: module.waiting == 1)
        assert module.waiting == 0
        assert core.saved == ["a", "a"]
        assert "drain_timed_out" not in [e["event"] for e in logs]
