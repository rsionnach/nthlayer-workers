"""Worker module orchestrator.

Runs all configured worker modules on their specified intervals, each in its
own asyncio task, so a slow cycle delays no other module. Each module
implements the WorkerModule protocol: restore_state → process_cycle → persist_state.
A module runs only while this process holds its lease in core, so any number of
processes may register it (leases.py).

One heartbeat for the whole process (not per module). State persisted to
core via the HTTP API after each cycle. Graceful shutdown on SIGTERM: finish
the cycles in flight, persist state, then exit, within a bound even while core
is unreachable (see ModuleRunner).

Usage:
    runner = ModuleRunner(core_url="http://localhost:8000")
    runner.register(observe(), interval_seconds=30, rebuild=observe)
    runner.register(measure(), interval_seconds=60, rebuild=measure)
    await runner.run()  # blocks until SIGTERM
"""

from __future__ import annotations

import asyncio
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import structlog
from nthlayer_common.api_client import CORE_TOKEN_ENV, APIResult, CoreAPIClient, Whoami

from nthlayer_workers.leases import LEASES_SINCE_CORE, LeaseTimes, ModuleLease, new_holder

logger = structlog.get_logger()

# Roles that may write to core (core's auth.WRITE_ROLES): every module writes
# assessments, verdicts or component_state, so a token with neither is refused.
CORE_WRITE_ROLES = frozenset({"writer", "operator"})


class CoreAuthRefused(RuntimeError):
    """Core refused the worker's credentials at startup [opensrm-u9wc].

    Raised before any module is restored or run: a worker whose token core
    refuses, or whose token cannot write, would fail every call it makes, so it
    stops at once with the reason instead of retrying in the background.
    """


@runtime_checkable
class WorkerModule(Protocol):
    """Protocol that all worker modules implement.

    A module may also have a ``confirm_lease`` attribute, which the runner sets
    to ``ModuleLease.confirm``: await it right before a step that two processes
    must not both do, and skip the step when it is false.

    And it may have ``async def wait_for_change()``, which returns when there is
    work that should not wait for the interval. The runner awaits it between two
    cycles, never during one, and cancels it when the next is due. If it raises,
    it is not awaited again until after the next cycle.
    """

    @property
    def name(self) -> str:
        """Module name (e.g. 'observe', 'measure')."""
        ...

    async def restore_state(self, state: dict[str, Any] | None) -> None:
        """Restore processing state from a previous run."""
        ...

    async def process_cycle(self) -> None:
        """Execute one processing cycle."""
        ...

    async def get_state(self) -> dict[str, Any]:
        """Return current state for persistence."""
        ...


@dataclass
class RegisteredModule:
    """A module registered with the runner."""

    module: WorkerModule
    interval_seconds: float
    # Restores and saves this module's state; None is the runner's client.
    client: CoreAPIClient | None = None
    # Builds a new instance of the module, to replace one whose lease was lost.
    rebuild: Callable[[], WorkerModule] | None = None
    # This process's claim on the module, once run() has begun.
    lease: ModuleLease | None = None
    # Whether the lease was lost with no ``rebuild`` to replace the instance:
    # it is not run again.
    spent: bool = False
    # The last failure to ask for the lease, logged once until it changes.
    lease_error: tuple[int, str | None] | None = None
    # time.monotonic() of the last run; None until the first, which is due at
    # once. (A 0.0 start made the first run wait until the host's uptime
    # passed the interval: a day for topology on a fresh node [opensrm-8in7].)
    last_run: float | None = None
    # Whether restore_state has run. A module whose state core could not
    # send is not run (so not saved per cycle) until it has [opensrm-zlkj].
    # The final save reads ModuleRunner._unsaveable instead, which
    # _restore_module clears in the same step it sets this.
    restored: bool = False
    # time.monotonic() before which a failed restore is not tried again.
    restore_retry_at: float = 0.0
    # Whether restore_state raised. The instance may then hold part of the
    # bad state, which no later restore_state call is bound to clear (a
    # module may skip an empty one, or only add to what it holds), so it is
    # never restored again in this process: it stays unrun and unsaved until
    # the worker restarts with a fresh instance [opensrm-mxb5].
    restore_failed: bool = False
    # What the heartbeat reports for this module [opensrm-mxb5]: when a
    # cycle last completed and last failed (wall-clock ISO 8601, UTC), and
    # how many cycles or restore attempts in a row have failed since.
    last_success: str | None = None
    last_failure: str | None = None
    consecutive_failures: int = 0
    # When the cycle in progress began, or None between cycles. A cycle that
    # hangs does not stop the heartbeat, which has its own task, so this is
    # what shows it [opensrm-xko6].
    running_since: str | None = None

    @property
    def can_run(self) -> bool:
        """Whether it may still run in this process, now or later."""
        return not (self.restore_failed or self.spent)

    @property
    def lost_lease(self) -> bool:
        """Whether this process may not run the module now. For one that was
        never granted the lease as well."""
        return self.lease is not None and not self.lease.held

    def record_success(self) -> None:
        self.last_success = _utc_now()
        self.consecutive_failures = 0

    def record_failure(self) -> None:
        self.last_failure = _utc_now()
        self.consecutive_failures += 1

    def status(self) -> dict[str, Any]:
        """This module's line in the heartbeat's ``module_status``."""
        return {
            "restored": self.restored,
            "restore_failed": self.restore_failed,
            "last_success": self.last_success,
            "last_failure": self.last_failure,
            "consecutive_failures": self.consecutive_failures,
            "running_since": self.running_since,
            "lease_held": self.lease is not None and self.lease.held,
            "lease_holder": None if self.lease is None else self.lease.current_holder,
        }


@dataclass
class ModuleRunner:
    """Orchestrates worker modules on configured intervals.

    Each module has its own task. It takes the module's lease, restores its
    state, then looks every ``tick_interval`` whether the module is due, runs
    its cycle and persists its state. A module never overlaps itself, and a
    slow one delays no other [opensrm-xko6]. Modules share the event loop, so a
    cycle must await its I/O or hand it to a thread: a blocking call holds
    them all, and one longer than the lease loses it.

    While another process holds the lease the task stands by, asking again
    every ``lease_times.retry_every``. A module that loses its lease is cancelled
    where it is and not saved. A new instance takes its place, restored from
    core once the lease is back [opensrm-6aww].

    The heartbeat has a task too: one per tick in which a module's status
    changed, and one after ``heartbeat_interval`` without any.

    Graceful shutdown: SIGTERM (or SIGINT) sets the shutdown flag. The cycles
    in flight complete, state is persisted, then the runner exits.

    Shutdown is explicitly bounded, because with core unreachable every core call retries
    with backoff before it returns, so one call can outlast a pod's grace
    period [opensrm-c07l]. Work still in flight ``drain_timeout`` seconds
    after the signal is cancelled; the final save (each module's state, then
    a heartbeat) gets ``final_save_timeout`` more. A second signal cancels
    whatever is running at once and skips the final save.

    The final save skips a module whose state was never restored, one whose
    cycle was cut off part way and one whose lease was lost: each would save a
    blank, half-advanced or outdated state over core's copy. Core keeps the last state that
    module saved.

    The leases are renewed until the final save is done, then given up.

    One limit: cancelling stops an await, not a thread. A blocking call a
    module runs through ``asyncio.to_thread`` (an LLM request, say) keeps
    going, and the process exits only once it returns.
    """

    core_url: str = "http://localhost:8000"
    instance_id: str = "workers-1"
    tick_interval: float = 1.0  # seconds between checks for a module being due
    # The longest the heartbeat stays silent while a module can still run. Core
    # calls a component degraded after 30s of silence, and a process running
    # only slow modules (`serve --modules`) would be, between cycles.
    heartbeat_interval: float = 10.0
    # How soon a module whose state core could not send is asked for it
    # again (or its own interval, if shorter). Not the module's interval: a
    # day-long one would keep it down a day after core came back.
    restore_retry_seconds: float = 30.0
    lease_times: LeaseTimes = LeaseTimes()
    # After SIGTERM: how long work in flight may run on, then how long the
    # final save may take. Together well inside Kubernetes' default 30s grace.
    drain_timeout: float = 10.0
    final_save_timeout: float = 10.0

    # The startup check and the heartbeat, and the state of a module
    # registered without a client. Inject for testing; created lazily if None.
    client: CoreAPIClient | None = None
    # For the leases, made with ``max_retries=0``: a lease is asked for again
    # every ``lease_times.retry_every`` in any case, and the client's own
    # retries would log each of theirs, for every module, while core is down
    # [opensrm-ekl8]. If None, run() makes one when it makes ``client``, and
    # uses ``client`` when one was injected.
    lease_client: CoreAPIClient | None = None

    _modules: list[RegisteredModule] = field(default_factory=list, init=False)
    _shutdown: bool = field(default=False, init=False)
    _forced: bool = field(default=False, init=False)
    # Set when _run_tasks cancels its tasks. A cycle can swallow the
    # cancellation, and its module must still not run another.
    _tasks_ending: bool = field(default=False, init=False)
    _work: asyncio.Task | None = field(default=None, init=False)
    _final_save: asyncio.Task | None = field(default=None, init=False)
    _drain_timer: asyncio.TimerHandle | None = field(default=None, init=False)
    # Renew the leases, until the final save is done.
    _keepers: set[asyncio.Task] = field(default_factory=set, init=False)
    # Modules the final save must not save, with why.
    _unsaveable: dict[str, str] = field(default_factory=dict, init=False)
    # Set when a cycle ends, a restore_state raises or a lease changes hands:
    # the next heartbeat tick sends one. A runner whose every module failed to
    # restore sends no more once core has taken that one, and core marks it
    # stale: the right signal for a worker doing no work [opensrm-mxb5].
    _status_changed: bool = field(default=False, init=False)

    def register(self, module: WorkerModule, interval_seconds: float,
                 client: CoreAPIClient | None = None,
                 rebuild: Callable[[], WorkerModule] | None = None) -> None:
        """Register a module to run at the specified interval.

        Give each module a ``client`` of its own, the one it was built with.
        When a call cannot connect, ``CoreAPIClient`` closes its connections,
        which fails every other call in flight on it, and modules run and
        save their state at the same time [opensrm-xko6].

        ``rebuild`` returns a new instance of the module, on the same client.
        Without it, a module that loses its lease stays stopped until the
        worker restarts, and a warning says so now.
        """
        self._modules.append(RegisteredModule(
            module=module,
            interval_seconds=interval_seconds,
            client=client,
            rebuild=rebuild,
        ))
        logger.info("module_registered", module=module.name, interval=interval_seconds)
        if rebuild is None:
            logger.warning("module_registered_without_rebuild", module=module.name,
                           remedy="pass rebuild to register(): without it the module stops "
                                  "for good the first time its lease is lost")

    async def run(self) -> None:
        """Run the module loop until SIGTERM.

        Raises ``CoreAuthRefused`` before running anything when core refuses
        the worker's token (see ``_check_core_identity``).
        """
        if self.client is None:
            self.client = CoreAPIClient(base_url=self.core_url)
            self.lease_client = self.lease_client or CoreAPIClient(
                base_url=self.core_url, max_retries=0)
        await self._check_core_identity()
        self._unsaveable = {reg.module.name: "not_restored" for reg in self._modules}
        holder = new_holder(self.instance_id)
        for reg in self._modules:
            # Not on the module's own client: a renewal that cannot connect
            # must not close that under it (see register()).
            reg.lease = ModuleLease(self.lease_client or self.client, reg.module.name,
                                    holder, self.lease_times)
            self._set_confirm_lease(reg)
        self._install_signal_handlers()
        try:
            logger.info("runner_starting", modules=[m.module.name for m in self._modules])
            self._work = asyncio.create_task(self._run_tasks())
            await _wait_settled(self._work)
            # Cancelled by the drain or a second signal: a clean stop. An
            # error in a module's task is raised, and so is a cancellation no
            # shutdown asked for (a module's stray CancelledError is a crash).
            clean_stop = self._shutdown and self._work.cancelled()
            if not clean_stop:
                self._work.result()

            if self._forced:
                logger.warning("runner_stopped", final_save=False)
                return
            logger.info("runner_shutting_down", not_saved=dict(self._unsaveable))
            self._final_save = asyncio.create_task(self._save_and_leave())
            await _wait_settled(self._final_save, self.final_save_timeout)
            if not self._final_save.done():
                logger.warning("final_save_timed_out", seconds=self.final_save_timeout)
                self._final_save.cancel()
                await _wait_settled(self._final_save)
            logger.info("runner_stopped", final_save=True)
        finally:
            if self._drain_timer is not None:
                self._drain_timer.cancel()
            await self._stop_keeping(list(self._keepers))
            self._remove_signal_handlers()

    async def _check_core_identity(self) -> None:
        """Ask core who this worker is (GET /whoami) before anything runs.

        - 401 or 403: core refused the token (``NTHLAYER_CORE_TOKEN``): logged
          as an error and raised as ``CoreAuthRefused``.
        - An admitted caller without a write role: the same, since every write
          would come back 403. (Core's open modes give their anonymous caller
          every role, so in practice this is a reader token.)
        - Admitted: the principal, roles and auth mode are logged once.
        - Anything else (core unreachable, a core older than /whoami, an
          unexpected answer) is logged and the runner goes on: the modules wait
          for a core that gives no lease or that they cannot read, and a 401 or
          403 there stops the runner the same way (see ``_refuse_on_auth``), so a token core refuses once it is up still
          ends in ``CoreAuthRefused``.
        """
        token_sent = bool(getattr(self.client, "token", None))
        try:
            result = await self.client.whoami()
        except Exception as exc:  # noqa: BLE001 - never stop startup on the check itself
            logger.warning("core_identity_unchecked", error=str(exc), error_class=type(exc).__name__)
            return
        if not isinstance(result, APIResult):
            logger.warning("core_identity_unchecked", error="unexpected_result")
            return
        self._refuse_on_auth(result)
        if not isinstance(result.data, Whoami):  # a failed call carries none
            logger.warning(
                "core_identity_unchecked", status_code=result.status_code, error=result.error,
            )
            return
        whoami = result.data
        # Mode is not consulted: an open core answers its anonymous caller
        # with every role, so only a token without a write role is refused.
        if not whoami.roles & CORE_WRITE_ROLES:
            logger.error(
                "core_auth_refused", status_code=result.status_code, error="no_write_role",
                principal=whoami.principal, roles=sorted(whoami.roles),
                token_sent=token_sent, token_env=CORE_TOKEN_ENV,
            )
            raise CoreAuthRefused(
                f"core admits this worker as {whoami.principal!r} with roles "
                f"{sorted(whoami.roles)}, none of which can write; it needs writer or operator"
            )
        logger.info(
            "core_identity", principal=whoami.principal, roles=sorted(whoami.roles),
            auth=whoami.auth, token_sent=token_sent,
        )

    def _refuse_on_auth(self, result: APIResult) -> None:
        """Raise ``CoreAuthRefused`` when core answered 401 or 403.

        Used by the startup check, by each request for a lease and by each
        restore: a worker that starts before core never gets an answer from
        /whoami, so the first lease request is where a refused token shows.
        """
        if not (result.unauthorized or result.forbidden):
            return
        token_sent = bool(getattr(self.client, "token", None))
        logger.error(
            "core_auth_refused", status_code=result.status_code, error=result.error,
            token_sent=token_sent, token_env=CORE_TOKEN_ENV,
        )
        raise CoreAuthRefused(
            f"core refused this worker's credentials ({result.status_code} "
            f"{result.error}); {'check' if token_sent else 'set'} {CORE_TOKEN_ENV}"
        )

    def request_shutdown(self) -> None:
        """Stop the runner: drain, save, exit. A second request stops it now."""
        if self._shutdown:
            logger.warning("shutdown_forced")
            self._forced = True
            for task in (self._work, self._final_save):
                if task is not None:
                    task.cancel()
            return
        self._shutdown = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # not running yet: run() will see the flag
            return
        self._drain_timer = loop.call_later(self.drain_timeout, self._end_drain)

    def _end_drain(self) -> None:
        if self._work is not None and not self._work.done():
            logger.warning("drain_timed_out", seconds=self.drain_timeout)
            self._work.cancel()

    async def _run_tasks(self) -> None:
        """Run every module's task and the heartbeat's until shutdown.

        The first task to fail (a refused token, a stray cancellation: a
        cycle's own errors are caught in _run_module) ends this with that
        error, and nothing is left running. Not an ``asyncio.TaskGroup``,
        which ignores a child that was cancelled and would wrap
        ``CoreAuthRefused`` in an ExceptionGroup.
        """
        heartbeat = asyncio.create_task(self._heartbeat_loop(), name="heartbeat")
        tasks = [heartbeat]
        tasks += [
            asyncio.create_task(self._module_loop(reg), name=f"module:{reg.module.name}")
            for reg in self._modules
        ]
        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                if self._shutdown and pending == {heartbeat}:
                    break  # the final save sends the last one
        finally:
            self._tasks_ending = True
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _module_loop(self, reg: RegisteredModule) -> None:
        """Run one module whenever this process holds its lease."""
        while reg.can_run and not (self._shutdown or self._tasks_ending):
            if await self._take_lease(reg):
                await self._run_until_lost(reg)
            else:
                await self._pause(self.lease_times.retry_every)

    async def _pause(self, seconds: float) -> None:
        """Sleep, but not through a shutdown."""
        until = time.monotonic() + seconds
        while not self._shutdown and (left := until - time.monotonic()) > 0:
            await asyncio.sleep(min(left, self.tick_interval))

    async def _take_lease(self, reg: RegisteredModule) -> bool:
        """Ask core for the module's lease; False when this process may not
        run it now. Raises ``CoreAuthRefused`` when core refuses the token."""
        name = reg.module.name
        before = reg.lease.other_holder
        result = await reg.lease.take()
        if reg.lease.held:
            reg.lease_error = None
            self._status_changed = True
            logger.info("lease_taken", module=name, holder=reg.lease.holder)
            return True
        if reg.lease.other_holder is not None:
            reg.lease_error = None
            reg.consecutive_failures = 0  # core answers, and a standby runs no cycles
            if reg.lease.other_holder != before:
                self._status_changed = True
                logger.info("lease_held_elsewhere", module=name, holder=reg.lease.other_holder)
            return False
        self._refuse_on_auth(result)
        reg.record_failure()
        error = (result.status_code, result.error)
        if error != reg.lease_error:
            reg.lease_error = error
            self._status_changed = True
            if result.status_code == 404:  # core has no such answer for a lease
                logger.error("lease_unsupported", module=name, status_code=result.status_code,
                             error=result.error, detail=result.detail,
                             remedy=f"run nthlayer-core {LEASES_SINCE_CORE} or later; if core is "
                                    "that new, check that --core-url is its own address and "
                                    "that a proxy before it passes /leases on")
            else:
                logger.warning("lease_not_taken", module=name, status_code=result.status_code,
                               error=result.error, detail=result.detail)
        return False

    async def _run_until_lost(self, reg: RegisteredModule) -> None:
        """Run the module until its lease is lost, or it stops by itself: a
        shutdown, or a state it could not restore."""
        keeper = asyncio.create_task(reg.lease.keep(), name=f"lease:{reg.module.name}")
        self._keepers.add(keeper)
        keeper.add_done_callback(self._keepers.discard)
        work = asyncio.create_task(self._run_while_held(reg), name=f"work:{reg.module.name}")
        try:
            done, _ = await asyncio.wait({keeper, work}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
        for task in done:
            task.result()  # raises what ended it, a stray cancellation included
        if reg.lost_lease:
            # The work can see it before the keeper does, which may be asleep
            # or still giving up on a renewal.
            await self._stop_keeping([keeper])
            self._replace(reg, reg.lease.lost_because)
        elif not reg.can_run:
            await self._stop_keeping([keeper])
            await reg.lease.release()  # another process may do better

    def _replace(self, reg: RegisteredModule, reason: str) -> None:
        """Drop an instance that lost its lease: what it holds is stale, and
        no later restore is bound to clear it."""
        name = reg.module.name
        logger.warning("lease_lost", module=name, reason=reason,
                       holder=reg.lease.other_holder, will_run_again=reg.rebuild is not None)
        self._unsaveable[name] = "lease_lost"
        self._status_changed = True
        reg.restored = False
        reg.restore_retry_at = 0.0  # not the old instance's
        if reg.rebuild is None:
            reg.spent = True
            return
        reg.module = reg.rebuild()
        self._set_confirm_lease(reg)

    @staticmethod
    def _set_confirm_lease(reg: RegisteredModule) -> None:
        if hasattr(reg.module, "confirm_lease"):
            reg.module.confirm_lease = reg.lease.confirm

    @staticmethod
    async def _stop_keeping(keepers: list[asyncio.Task]) -> None:
        """Always before a release: a renewal on its way could take the lease
        back."""
        for keeper in keepers:
            keeper.cancel()
        await asyncio.gather(*keepers, return_exceptions=True)

    async def _run_while_held(self, reg: RegisteredModule) -> None:
        """Run the module on its interval, or sooner when its
        ``wait_for_change`` returns, restoring it first if need be."""
        while reg.can_run and not self._must_stop(reg):
            if (
                self._is_due(reg)
                and (reg.restored or await self._restore_module(reg))
                # Either may have come during the restore.
                and not (self._shutdown or reg.lost_lease)
            ):
                await self._run_module(reg)
            # At least this long between two cycles, so that a burst of
            # changes is a few cycles and not one each.
            await asyncio.sleep(self.tick_interval)
            if reg.restored and hasattr(reg.module, "wait_for_change"):
                await self._wait_until_due(reg)

    async def _wait_until_due(self, reg: RegisteredModule) -> None:
        """Return when the module is due, by its interval or by a change
        [opensrm-iibu], or may not run any more."""
        change = asyncio.create_task(
            reg.module.wait_for_change(), name=f"change:{reg.module.name}")
        try:
            while not (self._is_due(reg) or self._must_stop(reg)):
                await asyncio.wait({change}, timeout=self.tick_interval)
                if not change.done():
                    continue
                if change.cancelled() or (error := change.exception()) is not None:
                    logger.debug("wait_for_change_failed", module=reg.module.name,
                                 error="cancelled" if change.cancelled() else repr(error))
                    return await self._pause_until_due(reg)
                logger.debug("module_woken", module=reg.module.name)
                reg.last_run = None
        finally:
            change.cancel()
            await asyncio.gather(change, return_exceptions=True)

    async def _pause_until_due(self, reg: RegisteredModule) -> None:
        while not (self._is_due(reg) or self._must_stop(reg)):
            await asyncio.sleep(self.tick_interval)

    def _must_stop(self, reg: RegisteredModule) -> bool:
        return self._shutdown or self._tasks_ending or reg.lost_lease

    @staticmethod
    def _is_due(reg: RegisteredModule) -> bool:
        """Whether to run the module now or, if unrestored, to try restoring
        it. One restored late has never run, so it is due at once."""
        now = time.monotonic()
        if not reg.restored:
            return now >= reg.restore_retry_at
        return reg.last_run is None or now - reg.last_run >= reg.interval_seconds

    def _state_client(self, reg: RegisteredModule) -> CoreAPIClient:
        return reg.client if reg.client is not None else self.client

    async def _heartbeat_loop(self) -> None:
        """Send a heartbeat when a module's status changes, as a keep-alive
        while a module can still run, and again until core takes the last."""
        last_tried = time.monotonic()
        delivered = True
        while not self._shutdown:
            silent_too_long = time.monotonic() - last_tried >= self.heartbeat_interval
            can_run = any(reg.can_run for reg in self._modules)
            if self._status_changed or (silent_too_long and (can_run or not delivered)):
                self._status_changed = False
                delivered = await self._emit_heartbeat()
                last_tried = time.monotonic()
            await asyncio.sleep(self.tick_interval)

    async def _save_and_leave(self) -> None:
        await self._persist_all_state()
        await self._stop_keeping(list(self._keepers))
        await asyncio.gather(*(reg.lease.release() for reg in self._modules))
        await self._emit_heartbeat()

    async def _restore_module(self, reg: RegisteredModule) -> bool:
        """Restore one module's state; False when core could not send it.

        Core answers 200 with the saved state, or 404 ``not_found`` when
        nothing was ever saved: a fresh start, restored as None. Any other
        answer (core unreachable after retries, a 5xx, a 404 from something
        that is not core's handler) says nothing about what core holds, so
        the module is left unrestored: it neither runs nor saves, since its
        first save would overwrite the state core still has. Its task tries
        again after ``restore_retry_seconds`` (or the module's interval, if
        shorter) and runs it as soon as it is restored [opensrm-zlkj].
        """
        name = reg.module.name
        try:
            result = await self._state_client(reg).get_component_state(name)
        except Exception as exc:
            # The client returns most failures, but some transport errors
            # (a connection reset mid-response, as a core restart causes)
            # escape it. They say no more about core's state than a failed
            # result, and must not stop the runner and every module with it.
            return self._defer_restore(reg, status_code=None, error=repr(exc))
        if result.ok:
            state = result.data
        elif result.status_code == 404 and result.error == "not_found":
            state = None
        else:
            # A refused token is not a core that cannot be read: waiting
            # would idle the worker for good [opensrm-u9wc].
            self._refuse_on_auth(result)
            return self._defer_restore(reg, status_code=result.status_code, error=result.error)
        try:
            await reg.module.restore_state(state)
        except Exception:
            # The module may hold part of the state, or none: running it
            # would save that over core's whole copy (the autonomy ratchet
            # included). It stays unrestored, unrun and unsaved, and is not
            # tried again: a retry, even of {}, need not clear what the
            # failed call left behind. A restart gives it a fresh instance
            # [opensrm-mxb5].
            logger.exception(
                "state_restore_failed", module=name,
                remedy=f"fix the saved state, or PUT {{}} to /component-state/{name}, "
                       "then restart the worker",
            )
            reg.restore_failed = True
            self._unsaveable[name] = "restore_failed"
            reg.record_failure()
            self._status_changed = True
            return False
        keys = _saved_keys(state)
        logger.info("state_restored", module=name, had_state=bool(keys), keys=keys)
        # A cancellation above leaves it marked not_restored.
        reg.restored = True
        self._unsaveable.pop(name, None)
        return True

    def _defer_restore(self, reg: RegisteredModule, *, status_code: int | None,
                       error: str | None) -> bool:
        """Log the failed restore and schedule its retry; always False
        (not restored), for _restore_module to return."""
        retry = min(self.restore_retry_seconds, reg.interval_seconds)
        reg.restore_retry_at = time.monotonic() + retry
        reg.record_failure()
        logger.warning("state_restore_deferred", module=reg.module.name, retry_seconds=retry,
                       status_code=status_code, error=error)
        return False

    async def _run_module(self, reg: RegisteredModule) -> None:
        """Run a single module's processing cycle."""
        name = reg.module.name
        start = time.monotonic()
        reg.running_since = _utc_now()

        try:
            await reg.module.process_cycle()
        except asyncio.CancelledError:
            self._unsaveable[name] = "cycle_interrupted"
            raise
        except Exception:
            logger.exception("cycle_failed", module=name)
            reg.record_failure()
            self._status_changed = True
            reg.last_run = time.monotonic()
            return
        finally:
            reg.running_since = None

        duration_ms = int((time.monotonic() - start) * 1000)
        logger.info("cycle_complete", module=name, duration_ms=duration_ms)
        reg.record_success()
        self._status_changed = True

        if reg.lost_lease:
            # The cycle outran its cancellation. Core's copy is now another's.
            logger.warning("state_not_persisted", module=name, reason="lease_lost")
            return
        try:
            state = await reg.module.get_state()
            result = await self._state_client(reg).put_component_state(name, state)
            if not result.ok:
                _log_save_failure("state_persist_failed", name, result)
        except Exception:
            logger.exception("state_persist_failed", module=name)

        reg.last_run = time.monotonic()

    async def _persist_all_state(self) -> None:
        """Persist state for all modules (shutdown path)."""
        for reg in self._modules:
            reason = self._unsaveable.get(reg.module.name)
            if reason is None and reg.lost_lease:
                reason = "lease_lost"
            if reason is not None:
                logger.warning("shutdown_persist_skipped", module=reg.module.name, reason=reason)
                continue
            term = asyncio.timeout(reg.lease.time_left if reg.lease is not None else None)
            try:
                async with term:  # past it, core's copy may be another's
                    state = await reg.module.get_state()
                    result = await self._state_client(reg).put_component_state(
                        reg.module.name, state)
                if not result.ok:
                    _log_save_failure("shutdown_persist_failed", reg.module.name, result)
            except Exception:
                if term.expired():
                    logger.warning("shutdown_persist_failed", module=reg.module.name,
                                   error="lease_lost")
                else:
                    logger.exception("shutdown_persist_failed", module=reg.module.name)

    async def _emit_heartbeat(self) -> bool:
        """Emit a single heartbeat to core; False, and logged, when core did
        not take it.

        ``modules`` names every registered module, as before; ``module_status``
        says, per module, whether it is restored, when a cycle last succeeded
        and failed, how many failures in a row it has had, and since when a
        cycle has been running, so a module that is failing, hanging or never
        ran does not hide behind one that ran [opensrm-mxb5, opensrm-xko6].
        It also says whether this process holds the module's lease, and who
        does: a standby's modules are neither restored nor run [opensrm-6aww].
        """
        try:
            result = await self.client.heartbeat(
                component="workers",
                instance_id=self.instance_id,
                state={
                    "modules": [r.module.name for r in self._modules],
                    "module_status": {r.module.name: r.status() for r in self._modules},
                },
            )
        except Exception as exc:  # noqa: BLE001 - as in _restore_module, some transport errors escape
            logger.warning("heartbeat_failed", status_code=None, error=repr(exc))
            return False
        if not result.ok:
            logger.warning("heartbeat_failed", status_code=result.status_code, error=result.error)
        return bool(result.ok)

    def _install_signal_handlers(self) -> None:
        """Install SIGTERM/SIGINT handlers for graceful shutdown."""
        loop = asyncio.get_running_loop()

        def _handle_signal(signum: int) -> None:
            sig_name = signal.Signals(signum).name
            logger.info("signal_received", signal=sig_name)
            self.request_shutdown()

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _handle_signal, sig)

    def _remove_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


async def _wait_settled(task: asyncio.Task, timeout: float | None = None) -> None:
    """Wait for a task to finish, or time out, without raising its outcome.

    Unlike ``asyncio.wait_for``, a timeout neither cancels the task nor
    raises: the caller decides. Unlike ``await task``, a task cancelled by
    the drain timer or a second signal does not raise here; cancelling run()
    itself still does.
    """
    try:
        await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        task.cancel()
        raise


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _saved_keys(state: object) -> list[str]:
    """The keys a module's restored state actually holds, sorted: every key
    but `component` (core adds it on read) whose value is not null.

    A row written by nthlayer-core 4.0.12 or earlier reads as `component`
    plus three null columns: core had dropped everything the module sent
    (opensrm-youu). Counting the row as state would log had_state=True for a
    module that restored nothing, which is how the bug went unnoticed."""
    if not isinstance(state, dict):
        return []
    return sorted(key for key, value in state.items()
                  if key != "component" and value is not None)


def _log_save_failure(event: str, module: str, result: APIResult) -> None:
    """A PUT core answered with an error (status_code 422 when core cannot
    return the state as sent), or never answered (status_code 0). Either
    way core still holds the module's previous save, so after a restart the
    module would restore that older state: say so, with core's reason."""
    logger.warning(event, module=module, status_code=result.status_code,
                   error=result.error, detail=result.detail)
