"""Worker module orchestrator.

Runs all configured worker modules on their specified intervals. Each module
implements the WorkerModule protocol: restore_state → process_cycle → persist_state.

One heartbeat emitted per runner cycle (not per module). State persisted to
core via the HTTP API after each cycle. Graceful shutdown on SIGTERM: finish
current cycle, persist state, then exit, within a bound even while core is
unreachable (see ModuleRunner).

Usage:
    runner = ModuleRunner(core_url="http://localhost:8000")
    runner.register(observe_module, interval_seconds=30)
    runner.register(measure_module, interval_seconds=60)
    await runner.run()  # blocks until SIGTERM
"""

from __future__ import annotations

import asyncio
import signal
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import structlog
from nthlayer_common.api_client import CORE_TOKEN_ENV, APIResult, CoreAPIClient, Whoami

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
    """Protocol that all worker modules implement."""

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
    restore_retry_at: float | None = None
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
        }


@dataclass
class ModuleRunner:
    """Orchestrates worker modules on configured intervals.

    Each tick:
      1. Check which modules are due to run
      2. Run due modules (sequentially within a tick)
      3. Persist state for each module that ran
      4. Emit one heartbeat to core (only on ticks where a module ran)

    Graceful shutdown: SIGTERM (or SIGINT) sets the shutdown flag. The current
    cycle completes, state is persisted, then the runner exits.

    Shutdown is explicitly bounded, because with core unreachable every core call retries
    with backoff before it returns, so one call can outlast a pod's grace
    period [opensrm-c07l]. Work still in flight ``drain_timeout`` seconds
    after the signal is cancelled; the final save (each module's state, then
    a heartbeat) gets ``final_save_timeout`` more. A second signal cancels
    whatever is running at once and skips the final save.

    The final save skips a module whose state was never restored, and one
    whose cycle was cut off part way: either would save a blank or
    half-advanced state over core's copy. Core keeps the last state that
    module saved.

    One limit: cancelling stops an await, not a thread. A blocking call a
    module runs through ``asyncio.to_thread`` (an LLM request, say) keeps
    going, and the process exits only once it returns.
    """

    core_url: str = "http://localhost:8000"
    instance_id: str = "workers-1"
    tick_interval: float = 1.0  # seconds between scheduler ticks
    # How soon a module whose state core could not send is asked for it
    # again (or its own interval, if shorter). Not the module's interval: a
    # day-long one would keep it down a day after core came back.
    restore_retry_seconds: float = 30.0
    # After SIGTERM: how long work in flight may run on, then how long the
    # final save may take. Together well inside Kubernetes' default 30s grace.
    drain_timeout: float = 10.0
    final_save_timeout: float = 10.0

    client: CoreAPIClient | None = None  # inject for testing; created lazily if None

    _modules: list[RegisteredModule] = field(default_factory=list, init=False)
    _shutdown: bool = field(default=False, init=False)
    _forced: bool = field(default=False, init=False)
    _work: asyncio.Task | None = field(default=None, init=False)
    _final_save: asyncio.Task | None = field(default=None, init=False)
    _drain_timer: asyncio.TimerHandle | None = field(default=None, init=False)
    # Modules the final save must not save, with why.
    _unsaveable: dict[str, str] = field(default_factory=dict, init=False)
    # Set when a module's status changes without a cycle running (today
    # only a restore_state that raises), so the next tick sends a heartbeat
    # even if no module ran: otherwise a runner whose every module failed
    # that way would never report why [opensrm-mxb5]. After that one
    # heartbeat a runner with nothing left to run sends none, and core
    # marks it stale: the right signal for a worker doing no work.
    _status_changed: bool = field(default=False, init=False)

    def register(self, module: WorkerModule, interval_seconds: float) -> None:
        """Register a module to run at the specified interval."""
        self._modules.append(RegisteredModule(
            module=module,
            interval_seconds=interval_seconds,
        ))
        logger.info("module_registered", module=module.name, interval=interval_seconds)

    async def run(self) -> None:
        """Run the module loop until SIGTERM.

        Raises ``CoreAuthRefused`` before running anything when core refuses
        the worker's token (see ``_check_core_identity``).
        """
        if self.client is None:
            self.client = CoreAPIClient(base_url=self.core_url)
        await self._check_core_identity()
        self._unsaveable = {reg.module.name: "not_restored" for reg in self._modules}
        self._install_signal_handlers()
        try:
            logger.info("runner_starting", modules=[m.module.name for m in self._modules])
            self._work = asyncio.create_task(self._restore_and_loop())
            await _wait_settled(self._work)
            # Cancelled by the drain or a second signal: a clean stop. An
            # error in the loop is raised, and so is a cancellation no
            # shutdown asked for (a module's stray CancelledError is a crash).
            clean_stop = self._shutdown and self._work.cancelled()
            if not clean_stop:
                self._work.result()

            if self._forced:
                logger.warning("runner_stopped", final_save=False)
                return
            logger.info("runner_shutting_down", not_saved=dict(self._unsaveable))
            self._final_save = asyncio.create_task(self._save_and_heartbeat())
            await _wait_settled(self._final_save, self.final_save_timeout)
            if not self._final_save.done():
                logger.warning("final_save_timed_out", seconds=self.final_save_timeout)
                self._final_save.cancel()
                await _wait_settled(self._final_save)
            logger.info("runner_stopped", final_save=True)
        finally:
            if self._drain_timer is not None:
                self._drain_timer.cancel()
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
          unexpected answer) is logged and the runner goes on: restore already
          waits for a core it cannot read (``run()`` step 1, opensrm-zlkj), and
          a 401 or 403 there stops the runner the same way (see
          ``_refuse_on_auth``), so a token core refuses once it is up still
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

        Used by the startup check and by each restore: a worker that starts
        before core never gets an answer from /whoami, so the first restore
        is where a refused token shows.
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

    async def _restore_and_loop(self) -> None:
        await self._restore_all_state()

        # Main loop
        while not self._shutdown:
            cycle_start = time.monotonic()
            ran_any = False

            for reg in self._modules:
                if self._shutdown:
                    break

                now = time.monotonic()
                if not reg.restored:
                    if reg.restore_failed:
                        continue
                    if reg.restore_retry_at is not None and now < reg.restore_retry_at:
                        continue
                    if not await self._restore_module(reg):
                        continue
                if reg.last_run is None or now - reg.last_run >= reg.interval_seconds:
                    await self._run_module(reg)
                    ran_any = True

            # Emit heartbeat if any module ran, or a restore_state raised
            if ran_any or self._status_changed:
                self._status_changed = False
                await self._emit_heartbeat()

            # Sleep until next tick
            elapsed = time.monotonic() - cycle_start
            sleep_time = max(0, self.tick_interval - elapsed)
            if sleep_time > 0 and not self._shutdown:
                await asyncio.sleep(sleep_time)

    async def _save_and_heartbeat(self) -> None:
        await self._persist_all_state()
        await self._emit_heartbeat()

    async def _restore_all_state(self) -> None:
        """Restore state for all modules from core API."""
        for reg in self._modules:
            if self._shutdown:
                break
            await self._restore_module(reg)

    async def _restore_module(self, reg: RegisteredModule) -> bool:
        """Restore one module's state; False when core could not send it.

        Core answers 200 with the saved state, or 404 ``not_found`` when
        nothing was ever saved: a fresh start, restored as None. Any other
        answer (core unreachable after retries, a 5xx, a 404 from something
        that is not core's handler) says nothing about what core holds, so
        the module is left unrestored: it neither runs nor saves, since its
        first save would overwrite the state core still has. The loop tries
        again after ``restore_retry_seconds`` (or the module's interval, if
        shorter) and runs it as soon as it is restored [opensrm-zlkj].
        """
        name = reg.module.name
        try:
            result = await self.client.get_component_state(name)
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

        try:
            await reg.module.process_cycle()
        except asyncio.CancelledError:
            self._unsaveable[name] = "cycle_interrupted"
            raise
        except Exception:
            logger.exception("cycle_failed", module=name)
            reg.record_failure()
            reg.last_run = time.monotonic()
            return

        duration_ms = int((time.monotonic() - start) * 1000)
        logger.info("cycle_complete", module=name, duration_ms=duration_ms)
        reg.record_success()

        try:
            state = await reg.module.get_state()
            result = await self.client.put_component_state(name, state)
            if not result.ok:
                _log_save_failure("state_persist_failed", name, result)
        except Exception:
            logger.exception("state_persist_failed", module=name)

        reg.last_run = time.monotonic()

    async def _persist_all_state(self) -> None:
        """Persist state for all modules (shutdown path)."""
        for reg in self._modules:
            reason = self._unsaveable.get(reg.module.name)
            if reason is not None:
                logger.warning("shutdown_persist_skipped", module=reg.module.name, reason=reason)
                continue
            try:
                state = await reg.module.get_state()
                result = await self.client.put_component_state(reg.module.name, state)
                if not result.ok:
                    _log_save_failure("shutdown_persist_failed", reg.module.name, result)
            except Exception:
                logger.exception("shutdown_persist_failed", module=reg.module.name)

    async def _emit_heartbeat(self) -> None:
        """Emit a single heartbeat to core.

        ``modules`` names every registered module, as before; ``module_status``
        says, per module, whether it is restored, when a cycle last succeeded
        and failed, and how many failures in a row it has had, so a module
        that is failing or never ran no longer hides behind one that ran
        [opensrm-mxb5].
        """
        await self.client.heartbeat(
            component="workers",
            instance_id=self.instance_id,
            state={
                "modules": [r.module.name for r in self._modules],
                "module_status": {r.module.name: r.status() for r in self._modules},
            },
        )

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
