"""Tests for CorrelateSessionModule — session window worker module."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from nthlayer_common.api_client import APIResult

from nthlayer_workers.correlate.types import EventType
from nthlayer_workers.correlate.worker import (
    CorrelateSessionModule,
    assessment_to_event,
    verdict_to_event,
)


class TestCorrelateSessionModuleProtocol:
    def test_name(self):
        module = CorrelateSessionModule(client=AsyncMock())
        assert module.name == "correlate"

    async def test_restore_state_accepts_none(self):
        module = CorrelateSessionModule(client=AsyncMock())
        await module.restore_state(None)

    async def test_restore_state_accepts_empty_dict(self):
        module = CorrelateSessionModule(client=AsyncMock())
        await module.restore_state({})

    async def test_get_state_returns_cursor_and_windows(self):
        module = CorrelateSessionModule(client=AsyncMock())
        state = await module.get_state()
        assert "windows" in state

    def test_satisfies_worker_module_protocol(self):
        from nthlayer_workers.runner import WorkerModule

        module = CorrelateSessionModule(client=AsyncMock())
        assert isinstance(module, WorkerModule)


class TestProcessCycle:
    async def test_no_events_no_crash(self):
        client = AsyncMock()
        client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
        client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
        client.submit_assessment = AsyncMock()

        module = CorrelateSessionModule(client=client)
        await module.process_cycle()

        client.submit_assessment.assert_not_awaited()

    async def test_events_open_window_no_immediate_close(self):
        """Events arrive but gap hasn't elapsed — no snapshot yet."""
        now = datetime.now(UTC)
        client = AsyncMock()
        client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
        client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[
            {
                "id": "asm-001",
                "created_at": now.isoformat(),
                "kind": "slo_status",
                "service": "fraud-detect",
                "data": {"status": "CRITICAL"},
            }
        ]))
        client.submit_assessment = AsyncMock()

        module = CorrelateSessionModule(client=client, gap_seconds=60.0)
        await module.process_cycle()

        # Window opened but not closed — no snapshot
        client.submit_assessment.assert_not_awaited()
        assert len(module._manager.open_windows) == 1

    async def test_trigger_verdict_force_closes_window(self):
        """quality_breach verdict closes window immediately."""
        now = datetime.now(UTC)
        breach = {
            "id": "vrd-001",
            "created_at": now.isoformat(),
            "type": "quality_breach",
            "service": "fraud-detect",
        }
        client = AsyncMock()

        async def verdict_side_effect(*, verdict_type=None, **_):
            if verdict_type == "quality_breach":
                return APIResult(ok=True, status_code=200, data=[breach])
            return APIResult(ok=True, status_code=200, data=[])

        client.get_verdicts = AsyncMock(side_effect=verdict_side_effect)
        client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={"id": "csn-001"}))

        module = CorrelateSessionModule(client=client)
        await module.process_cycle()

        # Window force-closed by trigger, snapshot emitted
        client.submit_assessment.assert_awaited_once()
        submitted = client.submit_assessment.call_args[0][0]
        submitted = submitted.get('data', submitted)
        assert submitted["kind"] == "correlation_snapshot"
        assert submitted["service"] == "fraud-detect"
        assert "nl_summary" in submitted["data"]  # P3-D.3 wiring

    async def test_gap_timeout_closes_window(self):
        """Window closes when gap timeout elapses across cycles."""
        old_time = datetime.now(UTC) - timedelta(seconds=120)
        client = AsyncMock()

        # First cycle: events arrive
        client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
        client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[
            {
                "id": "asm-001",
                "created_at": old_time.isoformat(),
                "kind": "slo_status",
                "service": "fraud-detect",
                "data": {"status": "WARNING"},
            }
        ]))
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={"id": "csn-001"}))

        module = CorrelateSessionModule(client=client, gap_seconds=60.0)
        await module.process_cycle()
        assert len(module._manager.open_windows) == 0  # Gap already exceeded

        # Should have closed and emitted
        client.submit_assessment.assert_awaited_once()

    async def test_state_persistence_roundtrip(self):
        """Cursor and window state persist and restore."""
        now = datetime.now(UTC)
        client = AsyncMock()
        client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
        client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[
            {
                "id": "asm-001",
                "created_at": now.isoformat(),
                "kind": "slo_status",
                "service": "payment-api",
                "data": {"status": "HEALTHY"},
            }
        ]))
        client.submit_assessment = AsyncMock()

        module = CorrelateSessionModule(client=client, gap_seconds=60.0)
        await module.process_cycle()

        state = await module.get_state()
        assert state.get("cursor") is not None
        assert "payment-api:production" in state["windows"]

        # Restore into new module
        module2 = CorrelateSessionModule(client=client)
        await module2.restore_state(state)
        assert module2._cursor == state["cursor"]
        assert len(module2._manager.open_windows) == 1

    async def test_api_failure_no_crash(self):
        client = AsyncMock()
        client.get_verdicts = AsyncMock(return_value=APIResult(ok=False, status_code=503, error="unavailable"))
        client.get_assessments = AsyncMock(return_value=APIResult(ok=False, status_code=503, error="unavailable"))
        client.submit_assessment = AsyncMock()

        module = CorrelateSessionModule(client=client)
        await module.process_cycle()  # should not raise

        client.submit_assessment.assert_not_awaited()


class TestEventConversion:
    def test_verdict_to_event_quality_breach(self):
        v = {"id": "vrd-001", "created_at": "2026-04-24T12:00:00+00:00", "type": "quality_breach", "service": "svc"}
        e = verdict_to_event(v)
        assert e.type == EventType.QUALITY_SCORE
        assert e.service == "svc"
        assert e.severity == 0.9

    def test_verdict_to_event_other_type(self):
        v = {"id": "vrd-002", "created_at": "2026-04-24T12:00:00+00:00", "type": "autonomy_change", "service": "svc"}
        e = verdict_to_event(v)
        assert e.type == EventType.VERDICT
        assert e.severity == 0.5

    def test_assessment_to_event_breach(self):
        a = {"id": "asm-001", "created_at": "2026-04-24T12:00:00+00:00", "kind": "slo_status", "service": "svc", "data": {"status": "EXHAUSTED"}}
        e = assessment_to_event(a)
        assert e.type == EventType.METRIC_BREACH
        assert e.severity == 1.0

    def test_assessment_to_event_healthy(self):
        a = {"id": "asm-002", "created_at": "2026-04-24T12:00:00+00:00", "kind": "slo_status", "service": "svc", "data": {"status": "HEALTHY"}}
        e = assessment_to_event(a)
        assert e.type == EventType.ALERT
        assert e.severity == 0.1

    def test_assessment_environment_defaults_to_production(self):
        a = {"id": "asm-003", "created_at": "2026-04-24T12:00:00+00:00", "kind": "slo_status", "service": "svc", "data": {}}
        e = assessment_to_event(a)
        assert e.environment == "production"


# ---------------------------------------------------------------------------
# Deploy and config changes on snapshots (opensrm-l6qh.3, plan Task 6)
# ---------------------------------------------------------------------------


def _breach_client(breach_ts, *, changes_result=None, manifest_result=None):
    """A client whose one quality_breach verdict force-closes a window."""
    breach = {
        "id": "vrd-001",
        "created_at": breach_ts.isoformat(),
        "type": "quality_breach",
        "service": "checkout",
    }
    client = AsyncMock()

    async def verdict_side_effect(*, verdict_type=None, **_):
        if verdict_type == "quality_breach":
            return APIResult(ok=True, status_code=200, data=[breach])
        return APIResult(ok=True, status_code=200, data=[])

    client.get_verdicts = AsyncMock(side_effect=verdict_side_effect)
    client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
    client.submit_assessment = AsyncMock(
        return_value=APIResult(ok=True, status_code=201, data={"id": "csn-001"})
    )
    client.get_manifest = AsyncMock(
        return_value=manifest_result
        or APIResult(ok=True, status_code=200, data={
            "name": "checkout",
            "dependencies": [{"name": "component:default/db", "type": "database", "critical": True}],
        })
    )
    client.get_changes = AsyncMock(
        return_value=changes_result
        or APIResult(ok=True, status_code=200,
                     data={"changes": [], "truncated": False, "next_offset": None})
    )
    return client


def _submitted_data(client):
    submitted = client.submit_assessment.call_args[0][0]
    return submitted.get("data", submitted)["data"]


class TestSnapshotChanges:
    async def test_snapshot_carries_change_fields(self):
        breach_ts = datetime.now(UTC)
        change = {
            "id": "chg-1",
            "service": "db",
            "change_type": "config",
            "occurred_at": (breach_ts - timedelta(minutes=3)).isoformat(),
            "environment": "production",
            "summary": "pool size 50 -> 5",
        }
        client = _breach_client(breach_ts, changes_result=APIResult(
            ok=True, status_code=200,
            data={"changes": [change], "truncated": False, "next_offset": None},
        ))
        module = CorrelateSessionModule(client=client)
        await module.process_cycle()

        data = _submitted_data(client)
        assert data["change_lookup"] == {"status": "ok", "lookback_seconds": 1800, "skew_seconds": 60}
        [cand] = data["change_candidates"]
        assert cand["id"] == "chg-1"
        assert cand["dependency_of"] == "checkout"
        assert abs(cand["seconds_before_anchor"] - 180.0) < 1e-6

    async def test_lookup_anchored_on_first_breach_with_window_environment(self):
        breach_ts = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        client = _breach_client(breach_ts)
        module = CorrelateSessionModule(
            client=client, change_lookback_seconds=600.0, change_skew_seconds=30.0
        )
        await module.process_cycle()

        kwargs = client.get_changes.call_args.kwargs
        assert datetime.fromisoformat(kwargs["occurred_after"]) == breach_ts - timedelta(seconds=600)
        assert datetime.fromisoformat(kwargs["occurred_before"]) == breach_ts + timedelta(seconds=30)
        assert kwargs["environment"] == "production"
        assert sorted(kwargs["services"]) == ["checkout", "db"]
        assert _submitted_data(client)["change_lookup"]["lookback_seconds"] == 600

    async def test_snapshot_emitted_when_change_lookup_fails(self):
        client = _breach_client(
            datetime.now(UTC),
            changes_result=APIResult(ok=False, status_code=500, error="internal_error"),
        )
        module = CorrelateSessionModule(client=client)
        await module.process_cycle()

        client.submit_assessment.assert_awaited_once()
        data = _submitted_data(client)
        assert data["change_candidates"] == []
        assert data["change_lookup"]["status"] == "failed"

    async def test_change_never_opens_window(self):
        now = datetime.now(UTC)
        client = AsyncMock()
        client.get_verdicts = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
        client.get_assessments = AsyncMock(return_value=APIResult(ok=True, status_code=200, data=[]))
        client.submit_assessment = AsyncMock()
        client.get_changes = AsyncMock(return_value=APIResult(
            ok=True, status_code=200,
            data={"changes": [{
                "id": "chg-1", "service": "checkout", "change_type": "deploy",
                "occurred_at": now.isoformat(), "environment": "production",
            }], "truncated": False, "next_offset": None},
        ))
        module = CorrelateSessionModule(client=client)
        await module.process_cycle()
        await module.process_cycle()

        client.submit_assessment.assert_not_awaited()
        client.get_changes.assert_not_awaited()
        assert len(module._manager.open_windows) == 0


class TestSnapshotBreaches:
    """snapshot_data["breaches"] (opensrm-pf17.1, plan Task 1)."""

    async def test_snapshot_carries_breaches_in_time_order(self):
        from nthlayer_workers.measure.verdict_shape import slo_breach_verdict
        from nthlayer_workers.observe.assessment import to_dict
        from nthlayer_workers.observe.slo.collector import SLOResult, results_to_assessments

        t0 = datetime.now(UTC) - timedelta(minutes=10)
        [late, early, healthy] = [
            to_dict(a) for a in results_to_assessments([
                SLOResult(name="latency", objective=99.0, window="30d",
                          total_budget_minutes=432.0, current_sli=97.1, status="CRITICAL"),
                SLOResult(name="availability", objective=99.9, window="30d",
                          total_budget_minutes=43.2, current_sli=82.0, status="EXHAUSTED"),
                SLOResult(name="freshness", objective=99.0, window="30d",
                          total_budget_minutes=432.0, current_sli=99.9, status="HEALTHY"),
            ], "checkout")
        ]
        # Offsets differ, so string order and instant order disagree.
        late["created_at"] = (t0 + timedelta(minutes=4)).isoformat()
        early["created_at"] = (t0 + timedelta(minutes=1)).astimezone(
            timezone(timedelta(hours=5))).isoformat()
        healthy["created_at"] = (t0 + timedelta(minutes=2)).isoformat()
        quality = slo_breach_verdict(
            verdict_id="vrd-q1", service="checkout", slo_name="Decision accuracy",
            slo_key="decision-accuracy", severity="high", judgment_type="reversal_rate",
            target=95.0, current_value=88.5, evaluation_id=None,
        )
        quality["created_at"] = (t0 + timedelta(minutes=6)).isoformat()

        client = _breach_client(t0)

        async def verdict_side_effect(*, verdict_type=None, **_):
            data = [quality] if verdict_type == "quality_breach" else []
            return APIResult(ok=True, status_code=200, data=data)

        async def assessment_side_effect(*, kind=None, **_):
            data = [late, early, healthy] if kind == "slo_status" else []
            return APIResult(ok=True, status_code=200, data=data)

        client.get_verdicts = AsyncMock(side_effect=verdict_side_effect)
        client.get_assessments = AsyncMock(side_effect=assessment_side_effect)
        module = CorrelateSessionModule(client=client)
        await module.process_cycle()

        breaches = _submitted_data(client)["breaches"]
        assert [(b["source_id"], b["kind"], b["slo"]) for b in breaches] == [
            (early["id"], "slo_status", "availability"),
            (late["id"], "slo_status", "latency"),
            ("vrd-q1", "quality_breach", "Decision accuracy"),
        ]
        assert breaches[0]["current"] == 82.0
        assert breaches[0]["target"] == 99.9


class TestWindowAnchor:
    def test_anchor_is_earliest_event_not_opened_at(self):
        from nthlayer_workers.correlate.session import CorrelationDomain, SessionWindow
        from nthlayer_workers.correlate.worker import _window_anchor

        early = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)
        window = SessionWindow(domain=CorrelationDomain("checkout", "production"))
        window.events = [
            verdict_to_event({"id": "b", "created_at": (early + timedelta(minutes=2)).isoformat(),
                              "type": "quality_breach", "service": "checkout"}),
            verdict_to_event({"id": "a", "created_at": early.isoformat().replace("+00:00", "Z"),
                              "type": "quality_breach", "service": "checkout"}),
        ]
        assert _window_anchor(window) == early

    def test_offset_timestamps_compared_as_instants(self):
        from nthlayer_workers.correlate.session import CorrelationDomain, SessionWindow
        from nthlayer_workers.correlate.worker import _window_anchor

        window = SessionWindow(domain=CorrelationDomain("checkout", "production"))
        window.events = [
            verdict_to_event({"id": "a", "created_at": "2026-12-10T11:30:00+00:00",
                              "type": "quality_breach", "service": "checkout"}),
            # 12:10+01:00 is 11:10Z, the earlier instant despite the later text.
            verdict_to_event({"id": "b", "created_at": "2026-12-10T12:10:00+01:00",
                              "type": "quality_breach", "service": "checkout"}),
        ]
        assert _window_anchor(window) == datetime(2026, 12, 10, 11, 10, tzinfo=UTC)

    def test_naive_timestamp_read_as_utc_alongside_aware(self):
        from nthlayer_workers.correlate.session import CorrelationDomain, SessionWindow
        from nthlayer_workers.correlate.worker import _window_anchor

        window = SessionWindow(domain=CorrelationDomain("checkout", "production"))
        window.events = [
            verdict_to_event({"id": "a", "created_at": "2026-12-10T11:30:00+00:00",
                              "type": "quality_breach", "service": "checkout"}),
            verdict_to_event({"id": "b", "created_at": "2026-12-10T11:05:00",
                              "type": "quality_breach", "service": "checkout"}),
        ]
        assert _window_anchor(window) == datetime(2026, 12, 10, 11, 5, tzinfo=UTC)

    def test_unparseable_timestamps_fall_back_to_opened_at(self):
        from nthlayer_workers.correlate.session import CorrelationDomain, SessionWindow
        from nthlayer_workers.correlate.worker import _window_anchor

        window = SessionWindow(domain=CorrelationDomain("checkout", "production"))
        window.events = [verdict_to_event({"id": "a", "created_at": "not-a-time",
                                           "type": "quality_breach", "service": "checkout"})]
        assert _window_anchor(window) == window.opened_at


class TestServeChangeFlags:
    def test_defaults(self):
        from nthlayer_workers.cli import build_parser, correlate_session_module

        args = build_parser().parse_args(["serve"])
        module = correlate_session_module(AsyncMock(), args)
        assert (module.change_lookback_seconds, module.change_skew_seconds) == (1800.0, 60.0)

    def test_flags_reach_the_module(self):
        from nthlayer_workers.cli import build_parser, correlate_session_module

        args = build_parser().parse_args(
            ["serve", "--change-lookback-seconds", "900", "--change-skew-seconds", "15"]
        )
        module = correlate_session_module(AsyncMock(), args)
        assert (module.change_lookback_seconds, module.change_skew_seconds) == (900.0, 15.0)


class TestServeChangeFlagValidation:
    @pytest.mark.parametrize("flag", ["--change-lookback-seconds", "--change-skew-seconds"])
    @pytest.mark.parametrize("value", ["inf", "nan", "-1", "1e11", "2592001"])
    def test_rejects_non_finite_or_negative(self, flag, value):
        from nthlayer_workers.cli import build_parser

        with pytest.raises(SystemExit):
            build_parser().parse_args(["serve", flag, value])

    def test_thirty_days_allowed(self):
        from nthlayer_workers.cli import build_parser

        args = build_parser().parse_args(["serve", "--change-lookback-seconds", "2592000"])
        assert args.change_lookback_seconds == 2592000.0

    def test_zero_skew_allowed(self):
        from nthlayer_workers.cli import build_parser

        args = build_parser().parse_args(["serve", "--change-skew-seconds", "0"])
        assert args.change_skew_seconds == 0.0
