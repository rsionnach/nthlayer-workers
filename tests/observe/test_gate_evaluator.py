"""Tests for the deployment gate evaluator."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest
from nthlayer_common.gate_models import GatePolicy, GateResult
from nthlayer_common.tiers import TIER_CONFIGS, TIER_NAMES, VALID_TIERS

from nthlayer_workers.observe.assessment import create
from nthlayer_workers.observe.gate.evaluator import (
    DEFAULT_MAX_EVIDENCE_AGE_SECONDS,
    EvidenceUnavailable,
    UnknownTierError,
    check_deploy,
)
from nthlayer_workers.observe.store import MemoryAssessmentStore


def _make_store_with_assessments(service: str, assessments: list[dict]) -> MemoryAssessmentStore:
    """Create a store pre-populated with slo_status assessments."""
    store = MemoryAssessmentStore()
    for data in assessments:
        store.put(create("slo_status", service, data))
    return store


class TestCheckDeploy:
    def test_approved_healthy_budget(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "availability", "status": "HEALTHY", "percent_consumed": 20.0},
        ])
        result = check_deploy("svc", "standard", store)
        assert result.result == GateResult.APPROVED
        assert result.budget_remaining_pct == 80.0

    def test_warning_low_budget(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "availability", "status": "WARNING", "percent_consumed": 85.0},
        ])
        result = check_deploy("svc", "standard", store)
        assert result.result == GateResult.WARNING
        assert result.budget_remaining_pct == 15.0

    def test_blocked_critical_tier(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "availability", "status": "CRITICAL", "percent_consumed": 92.0},
        ])
        result = check_deploy("svc", "critical", store)
        assert result.result == GateResult.BLOCKED
        assert result.budget_remaining_pct == 8.0

    def test_multiple_slos_the_most_spent_decides(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "availability", "percent_consumed": 30.0},
            {"slo_name": "latency", "percent_consumed": 70.0},
        ])
        result = check_deploy("svc", "standard", store)
        # latency has 30% left, above the warning threshold (20%).
        assert (result.result, result.budget_remaining_pct) == (GateResult.APPROVED, 30.0)
        assert (result.worst_slo, result.slo_count) == ("latency", 2)

    def test_every_reading_in_the_store_is_looked_at(self):
        """A local store of the legacy check-deploy keeps more than one page of
        core's readings. An SLO last read before all of them is still stale."""
        now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
        store = MemoryAssessmentStore()

        def put(name, age_seconds, reading_id):
            store.put(dataclasses.replace(
                create("slo_status", "svc", {"slo_name": name, "percent_consumed": 10.0}),
                id=reading_id, created_at=now - timedelta(seconds=age_seconds)))
        for i in range(1100):
            put("latency", 60 * i, f"latency-{i}")
        put("availability", 5 * 86_400, "availability-0")
        result = check_deploy("svc", "standard", store, now=now)
        assert (result.result, result.stale_slos, result.reading_ids) == (
            GateResult.WARNING, ["availability"], ["availability-0", "latency-0"])

    def test_custom_policy_warning_threshold(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "percent_consumed": 60.0},
        ])
        policy = GatePolicy(warning=50.0)
        result = check_deploy("svc", "standard", store, policy=policy)
        # 40% remaining, warning at 50% → WARNING
        assert result.result == GateResult.WARNING

    def test_custom_policy_blocking_threshold(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "percent_consumed": 80.0},
        ])
        policy = GatePolicy(warning=30.0, blocking=25.0)
        result = check_deploy("svc", "standard", store, policy=policy)
        # 20% remaining, blocking at 25% → BLOCKED
        assert result.result == GateResult.BLOCKED

    def test_low_tier_advisory_only(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "percent_consumed": 92.0},
        ])
        # Low tier has blocking=None (advisory only)
        result = check_deploy("svc", "low", store)
        # 8% remaining, no blocking threshold → WARNING (not BLOCKED)
        assert result.result == GateResult.WARNING

    def test_exhaustion_with_freeze_policy(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "percent_consumed": 105.0},
        ])
        policy = GatePolicy(on_exhausted=["freeze_deploys"])
        result = check_deploy("svc", "critical", store, policy=policy)
        assert result.result == GateResult.BLOCKED
        assert "frozen" in result.message.lower()

    def test_exhaustion_with_require_approval(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "percent_consumed": 105.0},
        ])
        policy = GatePolicy(on_exhausted=["require_approval"])
        result = check_deploy("svc", "critical", store, policy=policy)
        assert result.result == GateResult.WARNING
        assert "approval" in result.message.lower()

    def test_result_has_recommendations(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "percent_consumed": 92.0},
        ])
        result = check_deploy("svc", "critical", store)
        assert result.result == GateResult.BLOCKED
        assert len(result.recommendations) > 0

    def test_no_reading_with_a_budget_is_a_warning_not_a_healthy_budget(self):
        """Readings exist and none states a budget: that is not 100% left
        [opensrm-9qa6]."""
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "status": "NO_DATA", "error": "no error budget series"},
            {"slo_name": "latency", "status": "ERROR", "error": "timeout"},
            {"slo_name": "lag", "status": "NO_DATA", "error": "not_evaluable: x"},
        ])
        result = check_deploy("svc", "critical", store)
        assert result.result == GateResult.WARNING
        assert result.budget_remaining_pct is None
        assert result.slo_count == 3
        assert result.message == "No budget data for 3 SLOs"

    def test_a_missing_budget_points_at_the_recording_rules(self):
        """One SLO that could have a budget and has none: the rules may not
        be loaded."""
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "status": "NO_DATA", "error": "no error budget series"},
            {"slo_name": "lag", "status": "NO_DATA",
             "error": "not_evaluable: no error budget is written for slo_type 'custom'"},
        ])
        result = check_deploy("svc", "standard", store)
        assert result.result == GateResult.WARNING
        assert result.recommendations == [
            "Check that nthlayer-generate's recording rules are loaded in Prometheus",
        ]

    def test_a_service_with_no_budgetable_slo_is_not_told_to_load_the_rules(self):
        """Every SLO is one no budget is ever written for: loading the rules
        would change nothing, so the gate does not suggest it."""
        store = _make_store_with_assessments("svc", [
            {"slo_name": "reversal_rate", "status": "NO_DATA",
             "error": "not_evaluable: judgment SLOs are evaluated by measure"},
            {"slo_name": "lag", "status": "NO_DATA",
             "error": "not_evaluable: no error budget is written for slo_type 'custom'"},
        ])
        result = check_deploy("svc", "standard", store)
        assert result.result == GateResult.WARNING
        assert result.message == "No budget data for 2 SLOs"
        assert result.recommendations == [
            "None of this service's SLOs has an error budget to read "
            "(judgment SLOs, or kinds no budget is written for)",
        ]

    def test_one_slo_without_a_budget_is_named_in_the_singular(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "status": "NO_DATA"},
        ])
        result = check_deploy("svc", "standard", store)
        assert result.result == GateResult.WARNING
        assert result.message == "No budget data for 1 SLO"

    def test_a_reading_with_a_budget_decides_beside_ones_without(self):
        """The readings without a budget are left out of the average, as
        before; one reading with a budget is enough to decide."""
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "status": "HEALTHY", "percent_consumed": 20.0},
            {"slo_name": "lag", "status": "NO_DATA"},
        ])
        result = check_deploy("svc", "standard", store)
        assert result.result == GateResult.APPROVED
        assert result.budget_remaining_pct == 80.0
        assert result.slo_count == 2

    def test_a_fully_spent_budget_still_blocks_beside_ones_without(self):
        store = _make_store_with_assessments("svc", [
            {"slo_name": "avail", "status": "EXHAUSTED", "percent_consumed": 130.0},
            {"slo_name": "lag", "status": "NO_DATA"},
        ])
        result = check_deploy("svc", "critical", store)
        assert result.result == GateResult.BLOCKED
        assert result.budget_remaining_pct == 0.0


NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def _reading(slo_name: str, age_seconds: float, **data) -> object:
    """A slo_status reading as the collector creates it, taken age_seconds before NOW."""
    a = create("slo_status", "svc", {"slo_name": slo_name, **data})
    return dataclasses.replace(a, created_at=NOW - timedelta(seconds=age_seconds))


def _store(*readings) -> MemoryAssessmentStore:
    store = MemoryAssessmentStore()
    for r in readings:
        store.put(r)
    return store


class TestMissingOrStaleEvidence:
    """No reading, or none fresh, is "could not evaluate" [opensrm-ju45]."""

    def test_no_reading_cannot_be_evaluated(self):
        with pytest.raises(EvidenceUnavailable) as exc:
            check_deploy("svc", "standard", MemoryAssessmentStore(), now=NOW)
        assert exc.value.stale_slos == []

    def test_a_typod_service_cannot_be_evaluated(self):
        store = _store(_reading("availability", 10, percent_consumed=20.0))
        with pytest.raises(EvidenceUnavailable):
            check_deploy("sv", "standard", store, now=NOW)

    def test_only_stale_readings_cannot_be_evaluated(self):
        store = _store(
            _reading("availability", 181, percent_consumed=20.0),
            _reading("latency", 3600, percent_consumed=99.0),
        )
        with pytest.raises(EvidenceUnavailable) as exc:
            check_deploy("svc", "standard", store, now=NOW)
        assert exc.value.stale_slos == ["availability", "latency"]

    def test_the_default_age_is_three_collect_intervals(self):
        assert DEFAULT_MAX_EVIDENCE_AGE_SECONDS == 180.0

    def test_a_reading_exactly_at_the_age_still_counts(self):
        store = _store(_reading("availability", 180, percent_consumed=20.0))
        result = check_deploy("svc", "standard", store, now=NOW)
        assert result.result == GateResult.APPROVED

    def test_the_age_is_configurable(self):
        store = _store(_reading("availability", 600, percent_consumed=20.0))
        with pytest.raises(EvidenceUnavailable):
            check_deploy("svc", "standard", store, now=NOW, max_evidence_age=599)
        result = check_deploy("svc", "standard", store, now=NOW, max_evidence_age=600)
        assert result.result == GateResult.APPROVED

    def test_a_newer_stale_reading_hides_no_older_one(self):
        """Only an SLO's newest reading counts: a fresh healthy one wins over
        an older exhausted one, and an old one never revives a stale SLO."""
        store = _store(
            _reading("availability", 3600, percent_consumed=100.0),
            _reading("availability", 5, percent_consumed=10.0),
        )
        result = check_deploy("svc", "critical", store, now=NOW)
        assert (result.result, result.stale_slos) == (GateResult.APPROVED, [])

    def test_allow_missing_evidence_warns_and_says_so(self):
        result = check_deploy(
            "svc", "standard", MemoryAssessmentStore(), now=NOW,
            allow_missing_evidence=True,
        )
        assert (result.result, result.budget_remaining_pct, result.slo_count) == (
            GateResult.WARNING, None, 0,
        )
        assert "--allow-missing-evidence" in result.message

    def test_allow_missing_evidence_names_the_stale_slos(self):
        store = _store(_reading("availability", 900, percent_consumed=100.0))
        result = check_deploy(
            "svc", "critical", store, now=NOW, allow_missing_evidence=True,
        )
        assert (result.result, result.stale_slos) == (GateResult.WARNING, ["availability"])

    def test_allow_missing_evidence_does_not_soften_fresh_evidence(self):
        store = _store(_reading("availability", 5, percent_consumed=100.0))
        result = check_deploy(
            "svc", "critical", store, now=NOW, allow_missing_evidence=True,
        )
        assert result.result == GateResult.BLOCKED

    def test_a_stale_slo_beside_fresh_ones_turns_approved_into_warning(self):
        store = _store(
            _reading("availability", 5, percent_consumed=10.0),
            _reading("latency", 900, percent_consumed=10.0),
        )
        result = check_deploy("svc", "standard", store, now=NOW)
        assert (result.result, result.stale_slos, result.slo_count) == (
            GateResult.WARNING, ["latency"], 1,
        )

    def test_a_stale_slo_does_not_decide_a_block(self):
        """A removed SLO's last, exhausted reading must not block for the
        whole retention period; it is named instead."""
        store = _store(
            _reading("availability", 5, percent_consumed=10.0),
            _reading("removed", 900, percent_consumed=100.0),
        )
        result = check_deploy("svc", "critical", store, now=NOW)
        assert (result.result, result.worst_slo) == (GateResult.WARNING, "availability")

    def test_a_stale_slo_does_not_soften_a_fresh_block(self):
        store = _store(
            _reading("availability", 5, percent_consumed=100.0),
            _reading("latency", 900, percent_consumed=0.0),
        )
        result = check_deploy("svc", "critical", store, now=NOW)
        assert result.result == GateResult.BLOCKED

    def test_a_naive_reading_time_is_read_as_utc(self):
        reading = _reading("availability", 5, percent_consumed=10.0)
        naive = dataclasses.replace(reading, created_at=reading.created_at.replace(tzinfo=None))
        result = check_deploy("svc", "standard", _store(naive), now=NOW)
        assert result.result == GateResult.APPROVED

    def test_a_reading_from_a_clock_ahead_counts_as_fresh(self):
        store = _store(_reading("availability", -30, percent_consumed=10.0))
        assert check_deploy("svc", "standard", store, now=NOW).result == GateResult.APPROVED


class TestWorstSloDecides:
    """One exhausted SLO blocks, whatever the others hold [opensrm-bc5a]."""

    def test_a_spent_slo_blocks_where_the_average_approved(self):
        # Averaged, 95% + 40% consumed left 32.5%: APPROVED on critical.
        store = _store(
            _reading("availability", 5, percent_consumed=95.0),
            _reading("latency", 5, percent_consumed=40.0),
        )
        result = check_deploy("svc", "critical", store, now=NOW)
        assert (result.result, result.worst_slo) == (GateResult.BLOCKED, "availability")
        assert result.budget_remaining_pct == pytest.approx(5.0)

    def test_one_exhausted_slo_blocks_beside_healthy_ones(self):
        store = _store(
            _reading("availability", 5, percent_consumed=100.0),
            _reading("latency", 5, percent_consumed=0.0),
            _reading("freshness", 5, percent_consumed=0.0),
        )
        result = check_deploy("svc", "critical", store, now=NOW)
        assert (result.result, result.budget_remaining_pct, result.worst_slo) == (
            GateResult.BLOCKED, 0.0, "availability",
        )
        assert "availability" in result.message

    def test_a_tie_names_the_same_slo_every_run(self):
        store = _store(
            _reading("zeta", 5, percent_consumed=50.0),
            _reading("alpha", 5, percent_consumed=50.0),
        )
        assert check_deploy("svc", "standard", store, now=NOW).worst_slo == "alpha"

    def test_overspent_budget_floors_at_zero(self):
        store = _store(_reading("availability", 5, percent_consumed=250.0))
        result = check_deploy("svc", "critical", store, now=NOW)
        assert (result.result, result.budget_remaining_pct) == (GateResult.BLOCKED, 0.0)


class TestTier:
    """An unknown tier is refused, not read as standard [opensrm-bc5a]."""

    @pytest.mark.parametrize("tier", ["gold", "", "tier-4", "tier1"])
    def test_an_unknown_tier_is_refused(self, tier):
        store = _store(_reading("availability", 5, percent_consumed=10.0))
        known = ", ".join(TIER_NAMES)
        with pytest.raises(UnknownTierError) as exc:
            check_deploy("svc", tier, store, now=NOW)
        assert str(exc.value) == f"Unknown tier {tier!r}; known tiers: {known}"

    def test_tier_case_is_folded_as_common_folds_it(self):
        store = _store(_reading("availability", 5, percent_consumed=10.0))
        assert check_deploy("svc", "Critical", store, now=NOW).tier == "critical"

    def test_the_tier_is_refused_before_evidence_is_read(self):
        with pytest.raises(UnknownTierError):
            check_deploy("svc", "gold", MemoryAssessmentStore(), now=NOW)

    def test_the_tiers_below_are_every_tier_a_manifest_may_declare(self):
        """The parametrize list below is literal so its cases cannot shrink;
        this pins it to common's VALID_TIERS, which the manifest model checks."""
        assert sorted(VALID_TIERS) == [
            "critical", "high", "low", "standard", "tier-1", "tier-2", "tier-3",
        ]

    @pytest.mark.parametrize("tier", [
        "critical", "high", "low", "standard", "tier-1", "tier-2", "tier-3",
    ])
    def test_every_tier_a_manifest_may_declare_is_accepted(self, tier):
        """The manifest model accepts VALID_TIERS, legacy tier-N aliases
        included; tier-1 used to fall back to standard thresholds."""
        store = _store(_reading("availability", 5, percent_consumed=10.0))
        assert check_deploy("svc", tier, store, now=NOW).tier in TIER_CONFIGS

    def test_tier_1_gets_critical_thresholds(self):
        store = _store(_reading("availability", 5, percent_consumed=92.0))
        result = check_deploy("svc", "tier-1", store, now=NOW)
        assert (result.tier, result.result) == ("critical", GateResult.BLOCKED)


class TestCheckDeployCLI:
    def test_check_deploy_help(self, capsys):
        from nthlayer_workers.observe.cli import main

        with pytest.raises(SystemExit) as exc_info:
            main(["check-deploy", "--help"])
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "--service" in captured.out
        assert "--tier" in captured.out
        assert "--store" in captured.out

    def test_check_deploy_with_no_budget_data_warns_and_states_no_budget(self, tmp_path, capsys):
        """Through the legacy CLI and a real SQLite store: exit 1 (WARNING),
        a null budget in the output and in the stored deploy_gate reading,
        and a decision record that says the budget is unknown [opensrm-9qa6]."""
        import json

        from nthlayer_workers.observe.cli import main
        from nthlayer_workers.observe.decision_records import generate_summaries
        from nthlayer_workers.observe.sqlite_store import SQLiteAssessmentStore
        from nthlayer_workers.observe.store import AssessmentFilter

        db = tmp_path / "assessments.db"
        with SQLiteAssessmentStore(str(db)) as store:
            store.put(create("slo_status", "svc", {
                "slo_name": "availability", "status": "NO_DATA",
                "error": "no error budget series",
            }))

        exit_code = main(["check-deploy", "--service", "svc", "--tier", "critical", "--store", str(db)])

        assert exit_code == 1
        printed = json.loads(capsys.readouterr().out)
        assert (printed["decision"], printed["budget_remaining_pct"]) == ("WARNING", None)
        with SQLiteAssessmentStore(str(db)) as store:
            (gate,) = store.query(AssessmentFilter(service="svc", kind="deploy_gate"))
        assert gate.data["decision"] == "warning"
        assert gate.data["budget_remaining_pct"] is None
        assert generate_summaries(gate).technical == (
            "svc deploy gate: WARNING. Budget remaining: unknown. No budget data for 1 SLO"
        )

    def test_check_deploy_with_no_reading_cannot_evaluate_and_stores_no_gate(
        self, tmp_path, capsys,
    ):
        """The legacy CLI fails closed too: exit 1, COULD_NOT_EVALUATE, and
        no deploy_gate assessment in the store [opensrm-ju45]."""
        import json

        from nthlayer_workers.observe.cli import main
        from nthlayer_workers.observe.sqlite_store import SQLiteAssessmentStore
        from nthlayer_workers.observe.store import AssessmentFilter

        db = tmp_path / "assessments.db"
        with SQLiteAssessmentStore(str(db)):
            pass

        exit_code = main(["check-deploy", "--service", "svc", "--store", str(db)])

        assert exit_code == 1
        assert json.loads(capsys.readouterr().out)["decision"] == "COULD_NOT_EVALUATE"
        with SQLiteAssessmentStore(str(db)) as store:
            assert store.query(AssessmentFilter(kind="deploy_gate")) == []
