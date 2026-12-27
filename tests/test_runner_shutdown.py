"""SIGTERM ends `serve` in bounded time, even while core is unreachable [opensrm-c07l].

With core down, every core call made through nthlayer-common's CoreAPIClient
retries with backoff before it returns (about 7s against a refused
connection, far longer against a core that never answers). Before this bead
the shutdown flag was read only between modules, so one call could hold a
SIGTERM for its whole retry ladder, and the restore and final save made one
such call per module. In a pod that meant running out the grace period and
being killed.

A core that never answers is modelled here as calls that never return: the
worst case, and the one a bound has to hold against. Timeouts are shrunk so
each test runs in well under a second; the bound each test asserts is
generous next to them and tiny next to a hang.
"""

from __future__ import annotations

import asyncio
import os
import signal
from typing import Any

import pytest
from nthlayer_common.api_client import APIResult

from nthlayer_workers.runner import ModuleRunner
from tests.core_leases import CoreLeases

SHORT = 0.05  # drain and final-save timeouts in these tests
BOUND = 2.0  # how long run() may take to return after the shutdown request

# Kubernetes' default terminationGracePeriodSeconds: what a pod deletion
# allows before SIGKILL. Source:
# https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/#pod-termination
K8S_DEFAULT_GRACE_SECONDS = 30


class _Core(CoreLeases):
    """A core client double. Methods named in `hang` never return."""

    def __init__(self, *, hang: set[str] = frozenset(), state: dict[str, Any] | None = None):
        super().__init__()
        self.hang = set(hang)
        self.state = state or {}
        self.calls: list[tuple[str, str]] = []
        self.cancelled: list[str] = []  # hanging calls that were cancelled
        self.entered = asyncio.Event()  # set when a hanging call starts

    async def _maybe_hang(self, method: str) -> None:
        if method in self.hang:
            self.entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.append(method)
                raise

    async def get_component_state(self, name: str) -> APIResult:
        self.calls.append(("get", name))
        await self._maybe_hang("get_component_state")
        return APIResult(ok=True, status_code=200, data=self.state.get(name))

    async def put_component_state(self, name: str, state: dict[str, Any]) -> APIResult:
        self.calls.append(("put", name))
        await self._maybe_hang("put_component_state")
        return APIResult(ok=True, status_code=200, data={"stored": True})

    async def heartbeat(self, **kwargs: Any) -> APIResult:
        self.calls.append(("heartbeat", kwargs["component"]))
        await self._maybe_hang("heartbeat")
        return APIResult(ok=True, status_code=200, data={})

    def puts(self) -> list[str]:
        return [name for method, name in self.calls if method == "put"]


class _Module:
    def __init__(self, name: str, *, cycle_seconds: float = 0.0, hang_cycle: bool = False):
        self._name = name
        self.cycle_seconds = cycle_seconds
        self.hang_cycle = hang_cycle
        self.cycles_started = 0
        self.cycles_finished = 0
        self.cycle_started = asyncio.Event()

    @property
    def name(self) -> str:
        return self._name

    async def restore_state(self, state: dict[str, Any] | None) -> None:
        pass

    async def process_cycle(self) -> None:
        self.cycles_started += 1
        self.cycle_started.set()
        if self.hang_cycle:
            await asyncio.Event().wait()
        await asyncio.sleep(self.cycle_seconds)
        self.cycles_finished += 1

    async def get_state(self) -> dict[str, Any]:
        return {"cycles": self.cycles_finished}


def _runner(
    core: _Core, *modules: _Module, drain: float = SHORT, save: float = SHORT
) -> ModuleRunner:
    runner = ModuleRunner(
        client=core, tick_interval=0.01, drain_timeout=drain, final_save_timeout=save
    )
    for module in modules:
        runner.register(module, interval_seconds=3600)
    return runner


async def _shutdown_when(runner: ModuleRunner, started: asyncio.Event) -> asyncio.Task:
    """Start run(), request shutdown once `started` is set, return the run task."""
    task = asyncio.create_task(runner.run())
    await asyncio.wait_for(started.wait(), BOUND)
    runner.request_shutdown()
    return task


class TestCoreUnreachable:
    async def test_a_restore_that_never_returns_does_not_hold_shutdown(self):
        core = _Core(hang={"get_component_state"})
        runner = _runner(core, _Module("a"), _Module("b"))
        task = await _shutdown_when(runner, core.entered)
        await asyncio.wait_for(task, BOUND)

    async def test_modules_never_restored_are_not_saved_over_cores_state(self):
        # A module that never got its state back holds a blank one; saving it
        # would overwrite what core has kept for it.
        core = _Core(hang={"get_component_state"})
        runner = _runner(core, _Module("a"), _Module("b"))
        task = await _shutdown_when(runner, core.entered)
        await asyncio.wait_for(task, BOUND)
        assert core.puts() == []

    async def test_a_save_that_never_returns_does_not_hold_shutdown(self):
        core = _Core(hang={"put_component_state"})
        module = _Module("a")
        runner = _runner(core, module)
        task = await _shutdown_when(runner, core.entered)
        await asyncio.wait_for(task, BOUND)
        assert module.cycles_finished == 1

    async def test_a_cycle_that_never_returns_is_cut_off_and_not_saved(self):
        core = _Core()
        stuck, done = _Module("stuck", hang_cycle=True), _Module("done")
        runner = _runner(core, done, stuck)
        task = await _shutdown_when(runner, stuck.cycle_started)
        await asyncio.wait_for(task, BOUND)
        # The cut-off cycle may have advanced its state half way: core keeps
        # the last state that module saved. The finished one is saved.
        assert "stuck" not in core.puts()
        assert core.puts().count("done") == 2  # after its cycle, and at shutdown

    async def test_a_final_save_that_never_returns_is_bounded(self):
        core = _Core(hang={"heartbeat"})
        module = _Module("a", cycle_seconds=5)  # the drain always cuts it off
        runner = _runner(core, module)
        task = await _shutdown_when(runner, module.cycle_started)
        await asyncio.wait_for(task, BOUND)
        # The drain cut the cycle off, so the only heartbeat is the final
        # save's, and its timeout cancelled it before run() returned: nothing
        # is left talking to core after run() says it stopped.
        assert core.cancelled == ["heartbeat"]

    async def test_a_second_signal_stops_at_once_without_a_final_save(self):
        core = _Core(hang={"put_component_state", "heartbeat"})
        module = _Module("a", hang_cycle=True)
        runner = _runner(core, module, drain=3600, save=3600)
        task = await _shutdown_when(runner, module.cycle_started)
        await asyncio.sleep(SHORT)
        assert not task.done()
        runner.request_shutdown()
        await asyncio.wait_for(task, BOUND)
        assert core.calls == [("get", "a")]  # no save, no heartbeat

    async def test_a_second_signal_cuts_off_a_final_save(self):
        core = _Core(hang={"heartbeat"})
        runner = _runner(core, _Module("a"), drain=3600, save=3600)
        runner.request_shutdown()  # before run(): no cycle, so no loop heartbeat
        task = asyncio.create_task(runner.run())
        await asyncio.wait_for(core.entered.wait(), BOUND)  # the final heartbeat
        assert not task.done()
        runner.request_shutdown()
        await asyncio.wait_for(task, BOUND)


class TestShutdownDuringRestore:
    async def test_modules_after_the_signal_are_not_restored_or_saved(self):
        core = _Core()
        first, second = _Module("first"), _Module("second")
        runner = _runner(core, first, second)

        async def signal_while_restoring(state: dict[str, Any] | None) -> None:
            runner.request_shutdown()

        first.restore_state = signal_while_restoring
        await asyncio.wait_for(runner.run(), BOUND)
        assert ("get", "second") not in core.calls
        assert core.puts() == ["first"]


class TestCoreReachable:
    async def test_the_cycle_in_flight_finishes_and_is_saved(self):
        # The contract before this bead: finish the current cycle, save, exit.
        core = _Core()
        module = _Module("a", cycle_seconds=0.1)
        runner = _runner(core, module, drain=5, save=5)
        task = await _shutdown_when(runner, module.cycle_started)
        await asyncio.wait_for(task, BOUND)
        assert module.cycles_finished == 1
        assert core.puts() == ["a", "a"]
        assert core.calls[-1] == ("heartbeat", "workers")


class TestCancellation:
    async def test_cancelling_run_without_a_shutdown_still_cancels_it(self):
        core = _Core(hang={"get_component_state"})
        runner = _runner(core, _Module("a"))
        task = asyncio.create_task(runner.run())
        await asyncio.wait_for(core.entered.wait(), BOUND)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, BOUND)
        await asyncio.sleep(0)  # let the inner cancellation land
        assert core.cancelled == ["get_component_state"]


    async def test_a_cancellation_no_shutdown_asked_for_is_still_raised(self):
        # A module's own stray CancelledError is a crash: run() must not
        # turn it into a clean exit 0 that a restart policy would ignore.
        core = _Core()
        module = _Module("a")

        async def raise_cancelled() -> None:
            raise asyncio.CancelledError

        module.process_cycle = raise_cancelled
        runner = _runner(core, module)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner.run(), BOUND)
        assert core.puts() == []


class TestSignals:
    async def test_sigterm_requests_the_bounded_shutdown(self):
        core = _Core(hang={"get_component_state"})
        runner = _runner(core, _Module("a"))
        task = asyncio.create_task(runner.run())
        await asyncio.wait_for(core.entered.wait(), BOUND)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, BOUND)

    async def test_run_removes_its_signal_handlers_when_it_returns(self):
        runner = _runner(_Core(), _Module("a"))
        runner.request_shutdown()
        await asyncio.wait_for(runner.run(), BOUND)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            assert loop.remove_signal_handler(sig) is False

    def test_the_default_bounds_fit_in_kubernetes_default_grace(self):
        runner = ModuleRunner()
        assert runner.drain_timeout + runner.final_save_timeout < K8S_DEFAULT_GRACE_SECONDS
