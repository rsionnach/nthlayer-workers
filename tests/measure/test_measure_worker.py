"""Tests for MeasureModule — three-type output from judgment SLO evaluation."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
import structlog
from nthlayer_common.api_client import APIResult
from nthlayer_common.manifest import V2_JUDGMENT_SLO_TYPES

from nthlayer_workers.measure.governance.ratchet import Reaction
from nthlayer_workers.measure.worker import (
    MeasureModule,
    _detect_transitions,
    classify_severity,
)

# Guards the parametrize over these types below: an empty set would collect
# no case and pass.
assert sorted(V2_JUDGMENT_SLO_TYPES)


def _manifest_with_judgment_slos():
    return APIResult(ok=True, status_code=200, data=[
        {
            "name": "fraud-detect",
            "tier": "critical",
            "type": "ai-gate",
            "slos": [
                {
                    "name": "reversal_rate",
                    "target": 98.5,  # 0-100 percentage canonical (opensrm-5fff.1)
                    "slo_type": "availability",
                    "window": "2m",
                    "judgment_type": "reversal_rate",
                    "indicator_query": '1 - (sum(rate(gen_ai_overrides_total[2m])) / clamp_min(sum(rate(gen_ai_decisions_total[2m])), 1))',
                },
            ],
            "dependencies": [],
            "contracts": [],
        },
    ])


def _manifest_no_judgment_slos():
    return APIResult(ok=True, status_code=200, data=[
        {
            "name": "payment-api",
            "tier": "critical",
            "type": "api",
            "slos": [
                {"name": "availability", "target": 99.9, "slo_type": "availability", "window": "30d"},
            ],
            "dependencies": [],
            "contracts": [],
        },
    ])


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


class TestMeasureModuleProtocol:
    def test_name(self):
        module = MeasureModule(client=AsyncMock(), prometheus_url="http://prom:9090")
        assert module.name == "measure"

    async def test_restore_state_accepts_none(self):
        module = MeasureModule(client=AsyncMock(), prometheus_url="http://prom:9090")
        await module.restore_state(None)

    async def test_restore_state_restores_all_fields(self):
        module = MeasureModule(client=AsyncMock(), prometheus_url="http://prom:9090")
        await module.restore_state({
            "slo_status": {"fraud-detect:reversal_rate": "breach"},
            "breach_decisions": {},
            "autonomy_levels": {"fraud-detect": "limited_autonomous"},
            "breach_severities": {"fraud-detect:reversal_rate": "high"},
        })
        assert module._slo_status == {"fraud-detect:reversal_rate": "breach"}
        assert module._autonomy_levels == {"fraud-detect": "limited_autonomous"}
        assert module._breach_severities == {"fraud-detect:reversal_rate": "high"}

    async def test_get_state_includes_all_fields(self):
        module = MeasureModule(client=AsyncMock(), prometheus_url="http://prom:9090")
        module._slo_status = {"svc:slo": "healthy"}
        module._breach_decisions = {"svc:slo": {"decided": True}}
        module._autonomy_levels = {"svc": "full"}
        state = await module.get_state()
        assert "slo_status" in state
        assert "breach_decisions" in state
        assert "breach_severities" in state
        assert "autonomy_levels" in state

    def test_satisfies_protocol(self):
        from nthlayer_workers.runner import WorkerModule
        module = MeasureModule(client=AsyncMock(), prometheus_url="http://prom:9090")
        assert isinstance(module, WorkerModule)


# ---------------------------------------------------------------------------
# Phase 1: Evaluation
# ---------------------------------------------------------------------------


class TestEvaluation:
    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_evaluation_produces_assessment(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=0.99)
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        submitted = []
        client.submit_assessment = AsyncMock(
            side_effect=lambda a: (submitted.append(a.get('data', a)), APIResult(ok=True, status_code=201, data={}))[1]
        )
        client.submit_verdict = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()

        assessments = [a for a in submitted if a.get("kind") == "judgment_slo_evaluation"]
        assert len(assessments) == 1
        assert assessments[0]["service"] == "fraud-detect"
        assert assessments[0]["data"]["status"] == "healthy"
        # A reading carries no reason; only the no-data envelope does.
        assert "reason" not in assessments[0]["data"]

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_evaluation_breach(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=0.92)  # below 0.985 target
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        submitted = []
        client.submit_assessment = AsyncMock(
            side_effect=lambda a: (submitted.append(a.get('data', a)), APIResult(ok=True, status_code=201, data={}))[1]
        )
        client.submit_verdict = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()

        assessments = [a for a in submitted if a.get("kind") == "judgment_slo_evaluation"]
        assert assessments[0]["data"]["status"] == "breach"
        assert "reason" not in assessments[0]["data"]

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_breach_verdict_names_this_cycles_evaluation_as_evidence(self, mock_prov_cls):
        """opensrm-bdpr: the assessment the breach was judged on is an
        evidence relation, not a parent."""
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=0.92)
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        submitted, verdicts = [], []
        client.submit_assessment = AsyncMock(
            side_effect=lambda a: (submitted.append(a["data"]), APIResult(ok=True, status_code=201, data={}))[1]
        )
        client.submit_verdict = AsyncMock(
            side_effect=lambda v: (verdicts.append(v["data"]), APIResult(ok=True, status_code=201, data={}))[1]
        )

        await MeasureModule(client=client, prometheus_url="http://prom:9090").process_cycle()

        (evaluation,) = [a for a in submitted if a["kind"] == "judgment_slo_evaluation"]
        (breach,) = [v for v in verdicts if v["type"] == "quality_breach"]
        assert breach["relations"] == [
            {"kind": "evidence", "id": evaluation["id"], "target_kind": "assessment"}]
        assert breach["parent_ids"] == []
        assert breach["metadata"]["custom"]["slo_key"] == f"{breach['service']}:{breach['metadata']['custom']['slo_name']}"

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_no_judgment_slos_no_assessment(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_no_judgment_slos())
        client.submit_assessment = AsyncMock()
        client.submit_verdict = AsyncMock()

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()

        client.submit_assessment.assert_not_awaited()


# ---------------------------------------------------------------------------
# Phase 2: Breach transitions
# ---------------------------------------------------------------------------


class TestBreachTransitions:
    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_healthy_to_breach_emits_verdict(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=0.92)  # breach
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
        verdicts = []
        client.submit_verdict = AsyncMock(
            side_effect=lambda v: (verdicts.append(v.get('data', v)), APIResult(ok=True, status_code=201, data={}))[1]
        )

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        # First cycle: unknown→breach = transition
        await module.process_cycle()

        breach_verdicts = [v for v in verdicts if v.get("type") == "quality_breach"]
        assert len(breach_verdicts) == 1
        assert breach_verdicts[0]["service"] == "fraud-detect"

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_breach_to_breach_no_verdict(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=0.92)
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
        verdicts = []
        client.submit_verdict = AsyncMock(
            side_effect=lambda v: (verdicts.append(v.get('data', v)), APIResult(ok=True, status_code=201, data={}))[1]
        )

        # Pre-set state: already breaching
        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        module._slo_status = {"fraud-detect:reversal_rate": "breach"}
        module._breach_decisions = {"fraud-detect:reversal_rate": {"decided": True}}

        await module.process_cycle()

        breach_verdicts = [v for v in verdicts if v.get("type") == "quality_breach"]
        assert len(breach_verdicts) == 0

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_breach_to_healthy_clears_decision(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=0.99)  # healthy
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
        client.submit_verdict = AsyncMock()

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        module._slo_status = {"fraud-detect:reversal_rate": "breach"}
        module._breach_decisions = {"fraud-detect:reversal_rate": {"decided": True}}

        await module.process_cycle()

        # Breach decision should be cleared on recovery
        assert "fraud-detect:reversal_rate" not in module._breach_decisions
        assert module._slo_status.get("fraud-detect:reversal_rate") == "healthy"


# ---------------------------------------------------------------------------
# Phase 3: Autonomy governance
# ---------------------------------------------------------------------------


class TestAutonomyGovernance:
    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_breach_triggers_governance(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=0.92)
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
        verdicts = []
        client.submit_verdict = AsyncMock(
            side_effect=lambda v: (verdicts.append(v.get('data', v)), APIResult(ok=True, status_code=201, data={}))[1]
        )

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()

        auto_verdicts = [v for v in verdicts if v.get("type") == "autonomy_change"]
        assert len(auto_verdicts) == 1
        assert auto_verdicts[0]["metadata"]["custom"]["previous_level"] == "fully_autonomous"
        assert auto_verdicts[0]["metadata"]["custom"]["new_level"] == "limited_autonomous"

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_subsequent_cycles_no_governance(self, mock_prov_cls):
        """Breach continues but governance already decided — no re-decision."""
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=0.92)
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
        verdicts = []
        client.submit_verdict = AsyncMock(
            side_effect=lambda v: (verdicts.append(v.get('data', v)), APIResult(ok=True, status_code=201, data={}))[1]
        )

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        module._slo_status = {"fraud-detect:reversal_rate": "breach"}
        module._breach_decisions = {"fraud-detect:reversal_rate": {"decided": True}}

        await module.process_cycle()

        auto_verdicts = [v for v in verdicts if v.get("type") == "autonomy_change"]
        assert len(auto_verdicts) == 0


class TestRebreachAfterRecovery:
    """Breach → healthy → re-breach should ratchet autonomy further."""

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_rebrach_ratchets_from_previous_level(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
        verdicts = []
        client.submit_verdict = AsyncMock(
            side_effect=lambda v: (verdicts.append(v.get('data', v)), APIResult(ok=True, status_code=201, data={}))[1]
        )

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        # Pre-set: was breaching, autonomy already reduced to supervised
        module._slo_status = {"fraud-detect:reversal_rate": "breach"}
        module._breach_decisions = {"fraud-detect:reversal_rate": {"decided": True}}
        module._autonomy_levels = {"fraud-detect": "limited_autonomous"}

        # Cycle 1: recovery (healthy)
        mock_prov.get_sli_value = AsyncMock(return_value=0.99)
        await module.process_cycle()
        assert "fraud-detect:reversal_rate" not in module._breach_decisions

        # Cycle 2: re-breach
        verdicts.clear()
        mock_prov.get_sli_value = AsyncMock(return_value=0.92)
        await module.process_cycle()

        auto_verdicts = [v for v in verdicts if v.get("type") == "autonomy_change"]
        assert len(auto_verdicts) == 1
        # Ratchet continues from supervised → advisory_only
        assert auto_verdicts[0]["metadata"]["custom"]["previous_level"] == "limited_autonomous"
        assert auto_verdicts[0]["metadata"]["custom"]["new_level"] == "observer"


# ---------------------------------------------------------------------------
# Failure modes
# ---------------------------------------------------------------------------


class TestFailureModes:
    async def test_manifest_fetch_failure_no_crash(self):
        client = AsyncMock()
        client.get_manifests = AsyncMock(
            return_value=APIResult(ok=False, status_code=503, error="unavailable")
        )
        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_prometheus_failure_no_crash(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(side_effect=Exception("connection refused"))
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock()
        client.submit_verdict = AsyncMock()

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()  # should not crash

        # Recorded as a failed query [opensrm-mxb5], not dropped.
        statuses = {
            (call.args[0]["data"]["data"]["status"], call.args[0]["data"]["data"]["reason"],
             call.args[0]["data"]["data"]["current_value"])
            for call in client.submit_assessment.await_args_list
        }
        assert statuses == {("no_data", "query_failed", None)}
        client.submit_verdict.assert_not_called()
        (record,) = [call.args[0]["data"] for call in client.submit_assessment.await_args_list]
        assert (record["kind"], record["service"]) == ("judgment_slo_evaluation", "fraud-detect")
        assert record["data"] == {
            "slo_name": "reversal_rate",
            "slo_type": "reversal_rate",
            "target": 98.5,
            "current_value": None,
            "status": "no_data",
            "reason": "query_failed",
            "window": "2m",
        }

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_a_no_data_record_core_refuses_is_logged(self, mock_prov_cls):
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=None)
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock(
            return_value=APIResult(ok=False, status_code=503, error="unavailable"))
        client.submit_verdict = AsyncMock()

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        with structlog.testing.capture_logs() as logs:
            await module.process_cycle()
        failed = [e for e in logs if e["event"] == "measure_assessment_submit_failed"]
        assert [(e["service"], e["slo"]) for e in failed] == [("fraud-detect", "reversal_rate")]

    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_no_data_is_recorded_not_judged(self, mock_prov_cls):
        """Provider returning None (no Prometheus data) is recorded as a
        no_data evaluation [opensrm-mxb5], never a phantom breach."""
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(return_value=None)
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock()
        client.submit_verdict = AsyncMock()

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()

        statuses = {
            (call.args[0]["data"]["data"]["status"], call.args[0]["data"]["data"]["reason"])
            for call in client.submit_assessment.await_args_list
        }
        assert statuses == {("no_data", "no_reading")}
        client.submit_verdict.assert_not_called()


    @pytest.mark.parametrize(("gap", "reason"), [
        (None, "no_reading"),
        (RuntimeError("prometheus down"), "query_failed"),
    ], ids=["no_reading", "query_failed"])
    @patch("nthlayer_workers.measure.worker.PrometheusProvider")
    async def test_a_no_data_cycle_keeps_an_open_breach_open(self, mock_prov_cls, gap, reason):
        """breach, then no reading (or a failed query), then breach: one
        breach verdict, and the breach stays governed through the gap
        [opensrm-mxb5]."""
        mock_prov = AsyncMock()
        mock_prov.get_sli_value = AsyncMock(side_effect=[0.90, gap, 0.90])
        mock_prov.aclose = AsyncMock()
        mock_prov_cls.return_value = mock_prov

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=_manifest_with_judgment_slos())
        client.submit_assessment = AsyncMock()
        client.submit_verdict = AsyncMock()

        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()
        breach_verdicts = client.submit_verdict.await_count
        assert breach_verdicts >= 1
        await module.process_cycle()
        assert module._slo_status == {"fraud-detect:reversal_rate": "breach"}
        assert "fraud-detect:reversal_rate" in module._breach_decisions
        await module.process_cycle()
        assert client.submit_verdict.await_count == breach_verdicts

        evaluations = [call.args[0]["data"]["data"]
                       for call in client.submit_assessment.await_args_list
                       if call.args[0]["data"].get("kind") == "judgment_slo_evaluation"]
        assert [e["status"] for e in evaluations] == ["breach", "no_data", "breach"]
        assert evaluations[1]["reason"] == reason


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestDetectTransitions:
    def test_healthy_to_breach(self):
        assert _detect_transitions(
            {"svc:slo": "breach"}, {"svc:slo": "healthy"}
        ) == ["svc:slo"]

    def test_breach_to_breach(self):
        assert _detect_transitions(
            {"svc:slo": "breach"}, {"svc:slo": "breach"}
        ) == []

    def test_breach_to_healthy(self):
        assert _detect_transitions(
            {"svc:slo": "healthy"}, {"svc:slo": "breach"}
        ) == []

    def test_unknown_to_breach(self):
        assert _detect_transitions(
            {"svc:slo": "breach"}, {}
        ) == ["svc:slo"]

    def test_healthy_to_healthy(self):
        assert _detect_transitions(
            {"svc:slo": "healthy"}, {"svc:slo": "healthy"}
        ) == []

    def test_unknown_to_healthy_no_transition(self):
        """Cold start with healthy SLO should NOT fire a breach."""
        assert _detect_transitions(
            {"svc:slo": "healthy"}, {}
        ) == []


class TestReduceAutonomy:
    """The cases _reduce_autonomy pinned, on Reaction.apply, which replaced it
    (opensrm-3g06). Its steps of -1 and -2 were "to observer" and "to advisor"."""

    def test_one_step(self):
        assert Reaction(steps=1).apply("fully_autonomous") == "autonomous"

    def test_two_steps(self):
        assert Reaction(steps=2).apply("fully_autonomous") == "limited_autonomous"

    def test_drop_to_observer(self):
        assert Reaction(level="observer").apply("autonomous") == "observer"

    def test_drop_to_advisor(self):
        assert Reaction(level="advisor").apply("autonomous") == "advisor"

    def test_observer_stays_observer(self):
        assert Reaction(steps=1).apply("observer") == "observer"

    def test_never_promotes_from_observer(self):
        """One-way ratchet: observer stays observer when the reaction is "to advisor"."""
        assert Reaction(level="advisor").apply("observer") == "observer"

    def test_never_promotes_from_advisor(self):
        """advisor stays advisor under "to advisor" (not promoted)."""
        assert Reaction(level="advisor").apply("advisor") == "advisor"

    def test_unknown_to_advisor(self):
        assert Reaction(steps=1).apply("unknown_level") == "advisor"


class TestClassifySeverity:
    """Severity classification (opensrm-5fff.1: 0-100 percentage convention)."""

    def test_budget_consumption_low(self):
        # target=98.5, value=98.0 → (98.5-98.0)/(100-98.5)*100 = 33% → low
        assert classify_severity("reversal_rate", 98.5, 98.0) == "low"

    @pytest.mark.parametrize("current, severity", [
        (95.51, "low"), (95.5, "high"), (91.01, "high"), (91.0, "critical"),
    ])
    def test_exactly_200_and_500_percent_take_the_higher_severity(self, current, severity):
        assert classify_severity("reversal_rate", 98.5, current) == severity

    def test_a_budget_of_one_percent_is_a_budget(self):
        assert classify_severity("reversal_rate", 99.0, 98.5) == "low"

    def test_budget_consumption_high(self):
        # target=98.5, value=92.0 → 433% → high
        assert classify_severity("reversal_rate", 98.5, 92.0) == "high"

    def test_budget_consumption_critical(self):
        # target=98.5, value=90.0 → 567% → critical
        assert classify_severity("reversal_rate", 98.5, 90.0) == "critical"

    @pytest.mark.parametrize("t", ["stability", "segments", "calibration"])
    def test_error_magnitudes_are_not_slo_severity_types(self, t):
        # Thresholds have their own fixed severity (high) in the threshold phase;
        # classify_severity only knows the five judgment SLO types.
        assert classify_severity(t, 0.05, 0.5) == "high"  # the unknown-type fallback

    @pytest.mark.parametrize("t", sorted(V2_JUDGMENT_SLO_TYPES))
    def test_every_judgment_slo_type_uses_budget_consumption(self, t):
        # Every judgment SLO type (nthlayer-common's V2_JUDGMENT_SLO_TYPES) is
        # classified by budget consumption: 33% here -> low, where the
        # unknown-type fallback would say high.
        assert classify_severity(t, 98.5, 98.0) == "low"

    def test_the_budget_consumption_types_are_the_judgment_slo_types(self):
        assert sorted(V2_JUDGMENT_SLO_TYPES) == [
            "audit_sampling", "escalation", "high_confidence_failure", "outcomes", "reversal_rate"]

    def test_budget_consumption_target_one_hundred_is_critical(self):
        # target=100 means zero error budget — any miss is critical
        assert classify_severity("reversal_rate", 100.0, 99.0) == "critical"

    def test_unknown_type_defaults_high(self):
        assert classify_severity("custom_type", 99.0, 50.0) == "high"


class TestMissingBreachInputs:
    """A breach whose value or target is missing carries null, not 0, and is
    "high" (the unknown-type default), not bucketed from a made-up 0
    [opensrm-ttdh]. Before: value 0 against target 98.5 was "critical"."""

    def test_classify_severity_with_no_value_is_high(self):
        assert classify_severity("reversal_rate", 98.5, None) == "high"

    def test_classify_severity_with_no_target_is_high(self):
        assert classify_severity("reversal_rate", None, 92.0) == "high"

    @staticmethod
    async def _breach_verdict(manifest, evaluate):
        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=manifest)
        client.submit_assessment = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
        verdicts = []
        client.submit_verdict = AsyncMock(
            side_effect=lambda v: (verdicts.append(v.get("data", v)), APIResult(ok=True, status_code=201, data={}))[1]
        )
        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        with patch.object(MeasureModule, "_evaluate_slo", evaluate), \
                patch("nthlayer_workers.measure.worker.PrometheusProvider", return_value=AsyncMock()):
            await module.process_cycle()
        breaches = [v for v in verdicts if v.get("type") == "quality_breach"]
        assert len(breaches) == 1
        return module, breaches[0]["metadata"]["custom"]

    async def test_a_breach_with_no_value_carries_null(self):
        # _evaluate_slo always records the value with the status; a status
        # recorded without one is the case the 0 default covered.
        async def breach_without_value(self, service, slo, provider, current_status, evaluation_ids):
            current_status[f"{service}:{slo['name']}"] = "breach"

        module, custom = await self._breach_verdict(_manifest_with_judgment_slos(), breach_without_value)
        assert (custom["target"], custom["current_value"]) == (98.5, None)
        assert custom["severity"] == "high"
        assert module._breach_severities["fraud-detect:reversal_rate"] == "high"

    async def test_an_slo_with_no_target_never_reaches_a_breach(self):
        # Since opensrm-8wn9 _judgment_slos admits no judgment SLO without a
        # target, so it is never evaluated and no breach can name it; the
        # null-target branch is left to the ghost-SLO case below.
        manifest = _manifest_with_judgment_slos()
        for slo in manifest.data[0]["slos"]:
            del slo["target"]
        evaluated = []

        async def breach_at(self, service, slo, provider, current_status, evaluation_ids):
            evaluated.append(slo["name"])
            current_status[f"{service}:{slo['name']}"] = "breach"

        client = AsyncMock()
        client.get_manifests = AsyncMock(return_value=manifest)
        client.submit_verdict = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        with patch.object(MeasureModule, "_evaluate_slo", breach_at), \
                patch("nthlayer_workers.measure.worker.PrometheusProvider", return_value=AsyncMock()):
            await module.process_cycle()

        assert evaluated == []
        assert client.submit_verdict.await_count == 0

    async def test_a_breach_on_an_slo_the_manifest_lacks_carries_null(self):
        # The other missing case: _find_slo finds no SLO for the key at all.
        async def breach_on_ghost(self, service, slo, provider, current_status, evaluation_ids):
            current_status[f"{service}:ghost"] = "breach"
            evaluation_ids[f"__val__{service}:ghost"] = 92.0

        _, custom = await self._breach_verdict(_manifest_with_judgment_slos(), breach_on_ghost)
        assert (custom["slo_name"], custom["target"], custom["judgment_type"]) == ("ghost", None, None)
        assert custom["severity"] == "high"

    async def test_a_measured_zero_stays_zero(self):
        # A real 0 is a measurement, not a missing one: the None checks must
        # not be loosened to truthiness.
        async def breach_at_zero(self, service, slo, provider, current_status, evaluation_ids):
            key = f"{service}:{slo['name']}"
            current_status[key] = "breach"
            evaluation_ids[f"__val__{key}"] = 0.0

        _, custom = await self._breach_verdict(_manifest_with_judgment_slos(), breach_at_zero)
        assert (custom["target"], custom["current_value"]) == (98.5, 0.0)
        assert custom["severity"] == "critical"


class TestFraudDetectSeverityRegression:
    """Regression test for the original opensrm-5fff bug.

    Pre-migration: fraud-detect's reversal_rate target was 98.5 (percentage)
    but ``_classify_budget_consumption`` used ratio arithmetic
    (``budget = 1.0 - target``). With target=98.5, budget = -97.5, hit the
    negative-budget guard, and returned 'critical' for every breach
    regardless of severity. Operator visibility of severity gradation
    was lost.

    Post-migration: with canonical 0-100 percentage convention, the same
    target=98.5 produces ``error_budget_pct = 1.5``. Severity gradation
    works:

    | current_value (% no-override rate) | breach magnitude | severity |
    |---|---|---|
    | 98.0 (target - 0.5pp)              | 33% consumption  | low      |
    | 92.0 (target - 6.5pp)              | 433% consumption | high     |
    | 90.0 (target - 8.5pp)              | 567% consumption | critical |

    These specific gradations are the load-bearing assertions: if anyone
    re-introduces the convention divergence, this test fails loudly.
    """

    TARGET = 98.5  # fraud-detect reversal_rate target post-xte

    def test_minor_breach_is_low(self):
        # 0.5pp breach → 33% budget consumption → low
        assert classify_severity("reversal_rate", self.TARGET, 98.0) == "low"

    def test_moderate_breach_is_high(self):
        # 6.5pp breach → 433% budget consumption → high
        assert classify_severity("reversal_rate", self.TARGET, 92.0) == "high"

    def test_severe_breach_is_critical(self):
        # 8.5pp breach → 567% budget consumption → critical
        assert classify_severity("reversal_rate", self.TARGET, 90.0) == "critical"

    def test_gradation_is_distinguishable(self):
        # The pre-migration bug collapsed all three to 'critical'.
        # Post-migration, the three magnitudes produce three distinct severities.
        severities = {
            classify_severity("reversal_rate", self.TARGET, 98.0),
            classify_severity("reversal_rate", self.TARGET, 92.0),
            classify_severity("reversal_rate", self.TARGET, 90.0),
        }
        assert severities == {"low", "high", "critical"}
