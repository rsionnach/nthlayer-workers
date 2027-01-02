"""The runner's half of component state (opensrm-youu).

Core used to drop every key a module saved and answer 200, so no module
restored anything and nothing said so. Core 4.0.13 stores the whole state;
the runner now says when a save fails and whether a restore found anything.

The core responses below are the shapes nthlayer-core sends and
nthlayer_common.api_client.CoreAPIClient turns into APIResult:
- GET after a save by core 4.0.13: the saved object plus `component`
  (core store.get_component_state).
- GET of a row written by core 4.0.12 or earlier: `component`,
  `last_cursor`, `hysteresis_state`, `dedup_cache`, the last three null for
  a worker module (tests/fixtures/released-4.0.12.sqlite3 in nthlayer-core).
- 404 `{"error": "not_found", "detail": {"component": name}}` when nothing
  was ever saved.
- 422 `{"error": "invalid_json" | "reserved_key", "detail": {...}}` for a
  state core refuses (server.put_component_state).
- After retries, `APIResult(ok=False, status_code=0, error="connection_failed")`
  (CoreAPIClient._request).
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog
from nthlayer_common.api_client import APIResult

from nthlayer_workers.runner import ModuleRunner, RegisteredModule
from tests.core_leases import mock_client


class _Module:
    def __init__(self, name: str = "measure", state: dict[str, Any] | None = None,
                 fail_get_state: bool = False):
        self._name = name
        self.state = state if state is not None else {"cursor": "c-1", "levels": {"svc": "advisor"}}
        self.fail_get_state = fail_get_state
        self.restored: Any = "never called"

    @property
    def name(self) -> str:
        return self._name

    async def restore_state(self, state: dict[str, Any] | None) -> None:
        self.restored = state

    async def process_cycle(self) -> None:
        return None

    async def get_state(self) -> dict[str, Any]:
        if self.fail_get_state:
            raise RuntimeError("get_state broke")
        return self.state


def _runner(client: AsyncMock, *modules: _Module) -> ModuleRunner:
    runner = ModuleRunner(core_url="http://core", client=client)
    for module in modules:
        runner.register(module, interval_seconds=60)
    return runner


async def _restore_all(runner: ModuleRunner) -> None:
    for reg in runner._modules:
        await runner._restore_module(reg)


def _events(logs: list[dict], name: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == name]


_NOT_FOUND = APIResult(ok=False, status_code=404, error="not_found",
                       detail={"component": "measure"})
_REFUSED = APIResult(ok=False, status_code=422, error="invalid_json",
                     detail={"message": "component state is nested deeper than 512 levels"})
_RESERVED = APIResult(ok=False, status_code=422, error="reserved_key",
                      detail={"key": "component", "message": "the read adds it"})
_UNREACHABLE = APIResult(ok=False, status_code=0, error="connection_failed",
                         detail={"message": "All 4 attempts failed: refused"})
_STORED = APIResult(ok=True, status_code=200, data={"ok": True, "component": "measure"})


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


class TestSaveAfterACycle:
    async def test_a_stored_save_logs_no_failure(self):
        client = mock_client()
        client.put_component_state.return_value = _STORED
        module = _Module()
        runner = _runner(client, module)
        with structlog.testing.capture_logs() as logs:
            await runner._run_module(runner._modules[0])
        client.put_component_state.assert_awaited_once_with("measure", module.state)
        assert _events(logs, "state_persist_failed") == []

    @pytest.mark.parametrize("result", [_REFUSED, _RESERVED, _UNREACHABLE],
                             ids=["refused", "reserved-key", "unreachable"])
    async def test_a_failed_save_is_logged_with_why(self, result):
        client = mock_client()
        client.put_component_state.return_value = result
        runner = _runner(client, _Module())
        with structlog.testing.capture_logs() as logs:
            await runner._run_module(runner._modules[0])
        assert _events(logs, "state_persist_failed") == [{
            "event": "state_persist_failed", "log_level": "warning",
            "module": "measure", "status_code": result.status_code,
            "error": result.error, "detail": result.detail,
        }]

    async def test_a_failed_save_does_not_stop_the_schedule(self):
        client = mock_client()
        client.put_component_state.return_value = _REFUSED
        runner = _runner(client, _Module())
        reg: RegisteredModule = runner._modules[0]
        assert reg.last_run is None
        await runner._run_module(reg)
        assert reg.last_run > 0.0

    async def test_an_exception_while_saving_is_still_logged_as_before(self):
        client = mock_client()
        runner = _runner(client, _Module(fail_get_state=True))
        with structlog.testing.capture_logs() as logs:
            await runner._run_module(runner._modules[0])
        client.put_component_state.assert_not_awaited()
        failed = _events(logs, "state_persist_failed")
        assert [(e["log_level"], e["module"]) for e in failed] == [("error", "measure")]


class TestSaveAtShutdown:
    async def test_each_module_s_failure_is_logged_and_the_rest_still_save(self):
        client = mock_client()
        client.put_component_state.side_effect = [_REFUSED, _STORED, _UNREACHABLE]
        modules = [_Module("measure"), _Module("correlate"), _Module("respond")]
        runner = _runner(client, *modules)
        with structlog.testing.capture_logs() as logs:
            await runner._persist_all_state()
        assert [call.args[0] for call in client.put_component_state.await_args_list] == [
            "measure", "correlate", "respond"]
        assert _events(logs, "shutdown_persist_failed") == [
            {"event": "shutdown_persist_failed", "log_level": "warning", "module": "measure",
             "status_code": 422, "error": "invalid_json", "detail": _REFUSED.detail},
            {"event": "shutdown_persist_failed", "log_level": "warning", "module": "respond",
             "status_code": 0, "error": "connection_failed", "detail": _UNREACHABLE.detail},
        ]

    async def test_all_stored_logs_no_failure(self):
        client = mock_client()
        client.put_component_state.return_value = _STORED
        runner = _runner(client, _Module("measure"), _Module("learn"))
        with structlog.testing.capture_logs() as logs:
            await runner._persist_all_state()
        assert _events(logs, "shutdown_persist_failed") == []


# ---------------------------------------------------------------------------
# Restoring
# ---------------------------------------------------------------------------


def _restored_event(logs: list[dict]) -> dict:
    (event,) = _events(logs, "state_restored")
    return event


class TestRestore:
    async def test_a_saved_state_is_passed_on_and_logged_by_its_keys(self):
        saved = {"slo_status": {"svc:a": "breach"}, "autonomy_levels": {"svc": "advisor"},
                 "threshold_last_run": None, "component": "measure"}
        client = mock_client()
        client.get_component_state.return_value = APIResult(ok=True, status_code=200, data=saved)
        module = _Module()
        runner = _runner(client, module)
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert module.restored == saved
        assert _restored_event(logs) == {
            "event": "state_restored", "log_level": "info", "module": "measure",
            "had_state": True, "keys": ["autonomy_levels", "slo_status"],
        }

    async def test_a_row_core_kept_nothing_of_reads_as_no_state(self):
        """What every worker got back from core 4.0.12: the row exists, but
        none of the module's keys were kept."""
        legacy = {"component": "measure", "last_cursor": None,
                  "hysteresis_state": None, "dedup_cache": None}
        client = mock_client()
        client.get_component_state.return_value = APIResult(ok=True, status_code=200, data=legacy)
        module = _Module()
        runner = _runner(client, module)
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert module.restored == legacy
        assert _restored_event(logs)["had_state"] is False
        assert _restored_event(logs)["keys"] == []

    async def test_an_empty_saved_state_is_no_state(self):
        client = mock_client()
        client.get_component_state.return_value = APIResult(
            ok=True, status_code=200, data={"component": "measure"})
        runner = _runner(client, _Module())
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert (_restored_event(logs)["had_state"], _restored_event(logs)["keys"]) == (False, [])

    @pytest.mark.parametrize("value", [0, False, "", [], {}])
    async def test_a_saved_falsy_value_still_counts(self, value):
        """Only null is "nothing saved": a 0 cursor or an empty map is state."""
        client = mock_client()
        client.get_component_state.return_value = APIResult(
            ok=True, status_code=200, data={"cursor": value, "component": "measure"})
        runner = _runner(client, _Module())
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert (_restored_event(logs)["had_state"], _restored_event(logs)["keys"]) == (
            True, ["cursor"])

    async def test_no_row_restores_none(self):
        client = mock_client()
        client.get_component_state.return_value = _NOT_FOUND
        module = _Module()
        runner = _runner(client, module)
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert module.restored is None
        assert (_restored_event(logs)["had_state"], _restored_event(logs)["keys"]) == (False, [])

    @pytest.mark.parametrize("data", [["not", "a", "dict"], "text", None, 7])
    async def test_a_body_that_is_not_an_object_is_logged_as_no_state(self, data):
        client = mock_client()
        client.get_component_state.return_value = APIResult(ok=True, status_code=200, data=data)
        module = _Module()
        runner = _runner(client, module)
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert module.restored == data       # passed on as before; the module decides
        assert (_restored_event(logs)["had_state"], _restored_event(logs)["keys"]) == (False, [])

    async def test_every_module_is_restored_with_its_own_state(self):
        client = mock_client()
        client.get_component_state.side_effect = [
            APIResult(ok=True, status_code=200, data={"cursor": "x", "component": "learn"}),
            _NOT_FOUND,
        ]
        learn, respond = _Module("learn"), _Module("respond")
        runner = _runner(client, learn, respond)
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert learn.restored == {"cursor": "x", "component": "learn"}
        assert respond.restored is None
        assert [(e["module"], e["had_state"]) for e in _events(logs, "state_restored")] == [
            ("learn", True), ("respond", False)]


# ---------------------------------------------------------------------------
# A fetch that failed is not "nothing saved" [opensrm-zlkj]
# ---------------------------------------------------------------------------

# Core's answers that say nothing about what it holds. A 5xx is what
# CoreAPIClient returns once its retries on 502/503/504 run out, or an
# exception in core's handler (Starlette's plain "Internal Server Error":
# get_component_state does not route store errors to a JSON body); a bare 404
# is what a path no core route matches gets (Starlette's plain "Not Found"),
# which _request turns into error=<the text>.
_UNAVAILABLE = APIResult(ok=False, status_code=503, error="http_503")
_SERVER_ERROR = APIResult(ok=False, status_code=500, error="Internal Server Error")
_NO_ROUTE = APIResult(ok=False, status_code=404, error="Not Found")
_NOT_FETCHED = [_UNREACHABLE, _UNAVAILABLE, _SERVER_ERROR, _NO_ROUTE]
_NOT_FETCHED_IDS = ["unreachable", "503", "500", "404-not-core"]
assert len(_NOT_FETCHED) == len(_NOT_FETCHED_IDS) == 4


class _Counting(_Module):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.cycles = 0

    async def process_cycle(self) -> None:
        self.cycles += 1


class TestRestoreNotFetched:
    @pytest.mark.parametrize("result", _NOT_FETCHED, ids=_NOT_FETCHED_IDS)
    async def test_the_module_is_left_unrestored(self, result):
        client = mock_client()
        client.get_component_state.return_value = result
        module = _Module()
        runner = _runner(client, module)
        runner._unsaveable = {"measure": "not_restored"}
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert module.restored == "never called"
        assert runner._modules[0].restored is False
        assert runner._unsaveable == {"measure": "not_restored"}
        (event,) = _events(logs, "state_restore_deferred")
        assert (event["status_code"], event["error"]) == (result.status_code, result.error)
        assert _events(logs, "state_restored") == []

    async def test_nothing_saved_is_a_fresh_start(self):
        client = mock_client()
        client.get_component_state.return_value = _NOT_FOUND
        module = _Module()
        runner = _runner(client, module)
        runner._unsaveable = {"measure": "not_restored"}
        await _restore_all(runner)
        assert (module.restored, runner._modules[0].restored, runner._unsaveable) == (
            None, True, {})

    @pytest.mark.parametrize("result", _NOT_FETCHED, ids=_NOT_FETCHED_IDS)
    async def test_an_unrestored_module_neither_runs_nor_saves(self, result):
        client = mock_client()
        client.get_component_state.return_value = result
        client.put_component_state.return_value = _STORED
        module = _Counting()
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01)
        runner.register(module, interval_seconds=0.01)

        async def stop_after_retries():
            while client.get_component_state.await_count < 3:
                await asyncio.sleep(0.01)
            runner.request_shutdown()

        await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_retries()), timeout=5)
        assert module.cycles == 0
        assert module.restored == "never called"
        client.put_component_state.assert_not_awaited()      # per-cycle and final

    async def test_the_restore_is_retried_until_core_answers(self):
        saved = {"cursor": "c-9", "component": "measure"}
        client = mock_client()
        client.get_component_state.side_effect = [
            _UNREACHABLE, _UNREACHABLE,
            APIResult(ok=True, status_code=200, data=saved),
        ]
        client.put_component_state.return_value = _STORED
        module = _Counting(state={"cursor": "c-10"})
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01)
        runner.register(module, interval_seconds=0.01)

        async def stop_after_a_cycle():
            while module.cycles < 1:
                await asyncio.sleep(0.01)
            runner.request_shutdown()

        await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_a_cycle()), timeout=5)
        assert client.get_component_state.await_count == 3
        assert module.restored == saved
        assert client.put_component_state.await_args_list[0].args == ("measure", {"cursor": "c-10"})


class TestRestoreRetryCadence:
    async def test_a_long_interval_module_runs_once_core_answers(self):
        """Its retry does not wait out its day-long interval."""
        saved = {"cursor": "c-9", "component": "topology"}
        client = mock_client()
        client.get_component_state.side_effect = [
            _UNREACHABLE, _UNREACHABLE, APIResult(ok=True, status_code=200, data=saved)]
        client.put_component_state.return_value = _STORED
        module = _Counting("topology")
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01,
                              restore_retry_seconds=0.05)
        runner.register(module, interval_seconds=86400)

        async def stop_after_a_cycle():
            while module.cycles < 1:
                await asyncio.sleep(0.01)
            runner.request_shutdown()

        await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_a_cycle()), timeout=5)
        assert (module.restored, module.cycles) == (saved, 1)

    async def test_retries_wait_the_retry_interval(self):
        client = mock_client()
        client.get_component_state.return_value = _UNREACHABLE
        module = _Counting()
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01,
                              restore_retry_seconds=60)
        runner.register(module, interval_seconds=86400)

        async def stop_after_ticks():
            await asyncio.sleep(0.2)                # ~20 ticks
            runner.request_shutdown()

        with structlog.testing.capture_logs() as logs:
            await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_ticks()), timeout=5)
        # The startup restore, then nothing for the 60s retry interval.
        assert client.get_component_state.await_count == 1
        assert [e["retry_seconds"] for e in _events(logs, "state_restore_deferred")] == [60]

    async def test_a_short_interval_bounds_the_retry(self):
        client = mock_client()
        client.get_component_state.return_value = _UNREACHABLE
        module = _Counting()
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01,
                              restore_retry_seconds=60)
        runner.register(module, interval_seconds=0.02)

        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert [e["retry_seconds"] for e in _events(logs, "state_restore_deferred")] == [0.02]


class TestRestoreTransportError:
    """httpx errors CoreAPIClient._request does not catch: it answers for a
    TransportError or an OSError, and these are neither."""

    @pytest.mark.parametrize("error", [httpx.DecodingError("damaged body"),
                                       httpx.TooManyRedirects("20 redirects")],
                             ids=["decoding-error", "too-many-redirects"])
    async def test_a_raised_fetch_defers_the_module(self, error):
        client = mock_client()
        client.get_component_state.side_effect = error
        module = _Module()
        runner = _runner(client, module)
        runner._unsaveable = {"measure": "not_restored"}
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        assert (module.restored, runner._unsaveable) == ("never called", {"measure": "not_restored"})
        (event,) = _events(logs, "state_restore_deferred")
        assert (event["status_code"], event["error"]) == (None, repr(error))

    async def test_a_raised_retry_does_not_stop_the_runner(self):
        """Core flapping: the startup fetch fails, a retry raises, the next
        one answers. The module still restores and runs."""
        saved = {"cursor": "c-9", "component": "measure"}
        client = mock_client()
        client.get_component_state.side_effect = [
            _UNREACHABLE, httpx.DecodingError("damaged body"),
            APIResult(ok=True, status_code=200, data=saved)]
        client.put_component_state.return_value = _STORED
        module = _Counting()
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01,
                              restore_retry_seconds=0.02)
        runner.register(module, interval_seconds=60)

        async def stop_after_a_cycle():
            while module.cycles < 1:
                await asyncio.sleep(0.01)
            runner.request_shutdown()

        await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_a_cycle()), timeout=5)
        assert (module.restored, module.cycles) == (saved, 1)


# ---------------------------------------------------------------------------
# A restore_state that raises [opensrm-mxb5]
# ---------------------------------------------------------------------------


class _RaisingRestore(_Counting):
    """restore_state raises the first ``failures`` times it is called, as a
    module raises on a saved state it cannot read."""

    def __init__(self, failures: int, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.failures = failures
        self.restore_calls = 0

    async def restore_state(self, state: dict[str, Any] | None) -> None:
        self.restore_calls += 1
        if self.restore_calls <= self.failures:
            raise ValueError("cannot read the saved levels")
        await super().restore_state(state)


_SAVED = APIResult(ok=True, status_code=200,
                   data={"cursor": "c-9", "levels": {"svc": "observer"}, "component": "measure"})


class TestRestoreStateRaises:
    async def test_the_module_is_left_unrestored_and_unsaveable(self):
        client = mock_client()
        client.get_component_state.return_value = _SAVED
        module = _RaisingRestore(failures=1)
        runner = _runner(client, module)
        runner._unsaveable = {"measure": "not_restored"}
        with structlog.testing.capture_logs() as logs:
            await _restore_all(runner)
        reg = runner._modules[0]
        assert (reg.restored, reg.restore_failed) == (False, True)
        assert runner._unsaveable == {"measure": "restore_failed"}
        assert reg.consecutive_failures == 1
        failed = _events(logs, "state_restore_failed")
        assert [e["log_level"] for e in failed] == ["error"]
        assert failed[0]["remedy"] == (
            "fix the saved state, or PUT {} to /component-state/measure, "
            "then restart the worker")
        assert _events(logs, "state_restore_deferred") == []
        assert _events(logs, "state_restored") == []

    async def test_it_is_never_retried_run_or_saved(self):
        # A retry, even of {}, need not clear what the failed call left in
        # the instance, so the runner does not make one [opensrm-mxb5].
        client = mock_client()
        client.get_component_state.return_value = _SAVED
        client.put_component_state.return_value = _STORED
        module = _RaisingRestore(failures=1)        # a retry would succeed
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01,
                              restore_retry_seconds=0.01)
        runner.register(module, interval_seconds=0.01)

        async def stop_after_some_ticks():
            await asyncio.sleep(0.2)
            runner.request_shutdown()

        await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_some_ticks()), timeout=5)
        assert (module.restore_calls, module.cycles) == (1, 0)
        assert client.get_component_state.await_count == 1
        client.put_component_state.assert_not_awaited()      # per-cycle and final

    async def test_the_other_modules_still_restore_and_run(self):
        client = mock_client()
        client.get_component_state.return_value = _SAVED
        client.put_component_state.return_value = _STORED
        broken, ok = _RaisingRestore(failures=1, name="measure"), _Counting(name="observe")
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01)
        runner.register(broken, interval_seconds=60)
        runner.register(ok, interval_seconds=60)

        async def stop_after_a_cycle():
            while ok.cycles < 1:
                await asyncio.sleep(0.01)
            runner.request_shutdown()

        await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_a_cycle()), timeout=5)
        assert (broken.cycles, ok.cycles) == (0, 1)
        saved = [c.args[0] for c in client.put_component_state.await_args_list]
        assert "measure" not in saved and "observe" in saved

    async def test_a_heartbeat_reports_it_when_no_module_ran(self):
        client = mock_client()
        client.get_component_state.return_value = _SAVED
        module = _RaisingRestore(failures=1)
        runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01)
        runner.register(module, interval_seconds=0.01)

        async def stop_after_some_ticks():
            await asyncio.sleep(0.2)
            runner.request_shutdown()

        await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_some_ticks()), timeout=5)
        states = [c.kwargs["state"] for c in client.heartbeat.await_args_list]
        # One from the loop when it raised (no module ran), one at shutdown.
        assert len(states) == 2
        assert {s["module_status"]["measure"]["restore_failed"] for s in states} == {True}
        assert {s["module_status"]["measure"]["restored"] for s in states} == {False}


async def test_a_runner_that_can_restore_nothing_still_sends_heartbeats():
    """Core answers a heartbeat but no module's state: the runner keeps saying
    that it is up, with nothing restored [opensrm-4jas]."""
    client = mock_client()
    client.get_component_state.return_value = _UNREACHABLE
    runner = ModuleRunner(core_url="http://core", client=client, tick_interval=0.01,
                          heartbeat_interval=0.03)
    for name in ("measure", "learn"):
        runner.register(_Counting(name), interval_seconds=60)

    async def stop_after_four():
        while client.heartbeat.await_count < 4:
            await asyncio.sleep(0.01)
        runner.request_shutdown()

    await asyncio.wait_for(asyncio.gather(runner.run(), stop_after_four()), timeout=5)
    last = _heartbeat_state(client)["module_status"]
    assert {name: (s["restored"], s["restore_failed"], s["consecutive_failures"])
            for name, s in last.items()} == {
        "measure": (False, False, 1), "learn": (False, False, 1)}


# ---------------------------------------------------------------------------
# Per-module status in the heartbeat [opensrm-mxb5]
# ---------------------------------------------------------------------------


class _FailingCycle(_Counting):
    async def process_cycle(self) -> None:
        self.cycles += 1
        raise RuntimeError("prometheus down")


def _heartbeat_state(client: AsyncMock) -> dict[str, Any]:
    return client.heartbeat.await_args.kwargs["state"]


class TestHeartbeatModuleStatus:
    async def test_a_fresh_module_reports_nothing_yet(self):
        client = mock_client()
        runner = _runner(client, _Module())
        await runner._emit_heartbeat()
        assert _heartbeat_state(client) == {
            "modules": ["measure"],
            "module_status": {"measure": {
                "restored": False, "restore_failed": False,
                "last_success": None, "last_failure": None,
                "consecutive_failures": 0, "running_since": None,
                "lease_held": False, "lease_holder": None,
            }},
        }

    async def test_a_failing_module_is_told_apart_from_one_that_ran(self):
        client = mock_client()
        client.get_component_state.return_value = _NOT_FOUND
        client.put_component_state.return_value = _STORED
        ok, failing = _Counting(name="observe"), _FailingCycle(name="measure")
        runner = _runner(client, ok, failing)
        await _restore_all(runner)
        for _ in range(3):
            for reg in runner._modules:
                await runner._run_module(reg)
        await runner._emit_heartbeat()

        status = _heartbeat_state(client)["module_status"]
        assert (status["observe"]["consecutive_failures"], status["observe"]["last_failure"]) == (0, None)
        assert status["observe"]["last_success"] is not None
        assert (status["measure"]["consecutive_failures"], status["measure"]["last_success"]) == (3, None)
        assert status["measure"]["last_failure"] is not None
        assert {s["restored"] for s in status.values()} == {True}

    async def test_a_success_resets_the_failure_count_and_keeps_the_last_failure(self):
        client = mock_client()
        client.get_component_state.return_value = _NOT_FOUND
        client.put_component_state.return_value = _STORED
        module = _FailingCycle()
        runner = _runner(client, module)
        await _restore_all(runner)
        reg = runner._modules[0]
        await runner._run_module(reg)
        await runner._run_module(reg)
        failed_at = reg.last_failure
        module.process_cycle = _Counting.process_cycle.__get__(module)   # recovers
        await runner._run_module(reg)

        assert (reg.consecutive_failures, reg.last_failure) == (0, failed_at)
        assert reg.last_success is not None and reg.last_success >= failed_at

    async def test_failed_restores_count_as_failures(self):
        client = mock_client()
        client.get_component_state.return_value = _UNREACHABLE
        runner = _runner(client, _Module())
        await _restore_all(runner)
        await runner._restore_module(runner._modules[0])
        await runner._emit_heartbeat()
        status = _heartbeat_state(client)["module_status"]["measure"]
        assert (status["restored"], status["consecutive_failures"]) == (False, 2)
        assert status["last_failure"] is not None

    async def test_the_times_are_utc_iso_8601(self):
        from datetime import datetime

        client = mock_client()
        client.get_component_state.return_value = _NOT_FOUND
        client.put_component_state.return_value = _STORED
        runner = _runner(client, _Counting())
        await _restore_all(runner)
        await runner._run_module(runner._modules[0])
        stamp = runner._modules[0].last_success
        assert datetime.fromisoformat(stamp).utcoffset().total_seconds() == 0
