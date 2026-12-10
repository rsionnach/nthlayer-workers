"""Respond shows the breach to the agents (opensrm-pf17.1, plan Task 2).

Breach entries are built by correlate's own ``snapshot_breaches`` from the
producers' own builders (observe's slo_status assessment, measure's
quality_breach verdicts), so the shapes here are the ones a snapshot carries.
"""
from __future__ import annotations

import pytest
from nthlayer_common.verdicts import MemoryStore

from nthlayer_workers.correlate.breaches import snapshot_breaches
from nthlayer_workers.correlate.worker import assessment_to_event, verdict_to_event
from nthlayer_workers.measure.verdict_shape import (
    slo_breach_verdict,
    threshold_breach_verdict,
)
from nthlayer_workers.observe.assessment import to_dict
from nthlayer_workers.observe.slo.collector import SLOResult, results_to_assessments
from nthlayer_workers.respond.agents.investigation import InvestigationAgent
from nthlayer_workers.respond.agents.triage import TriageAgent
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.worker_helpers import (
    open_from_snapshot,
    service_context_from_breaches,
)


def _slo_status(service="checkout", *, at="2026-12-10T12:00:00+00:00", **fields):
    result = {"name": "availability", "objective": 99.9, "window": "30d",
              "total_budget_minutes": 43.2, "status": "EXHAUSTED", **fields}
    [assessment] = results_to_assessments([SLOResult(**result)], service)
    wire = to_dict(assessment)
    wire["created_at"] = at
    return assessment_to_event(wire)


def _quality(service="fraud-detect", *, at="2026-12-10T12:00:00+00:00"):
    verdict = slo_breach_verdict(
        verdict_id=f"vrd-{service}", service=service, slo_name="Decision accuracy",
        slo_key="decision-accuracy", severity="high", judgment_type="reversal_rate",
        target=95.0, current_value=88.5, evaluation_id=None,
    )
    verdict["created_at"] = at
    return verdict_to_event(verdict)


def _snapshot(service, breaches):
    data = {
        "domain": {"service": service, "environment": "production"},
        "parent_ids": [],
        "affected_services": sorted({service, *(b["service"] for b in breaches or [])}),
        "peak_severity": 1.0,
        "event_count": len(breaches or []),
        "nl_summary": None,
    }
    if breaches is not None:
        data["breaches"] = breaches
    return {"id": "csn-1", "kind": "correlation_snapshot", "service": service, "data": data}


def _open(service, events, tiers=None):
    snap = _snapshot(service, snapshot_breaches(events))
    return open_from_snapshot(snap, RespondConfig(), tiers=tiers)


@pytest.fixture
def triage():
    return TriageAgent(model="test-model", max_tokens=100, verdict_store=MemoryStore(), config={})


@pytest.fixture
def investigation():
    return InvestigationAgent(model="test-model", max_tokens=100, verdict_store=MemoryStore(), config={})


def test_service_context_from_slo_status_breach():
    breaches = snapshot_breaches([_slo_status(current_sli=82.0)])
    assert service_context_from_breaches(breaches, "checkout", "critical") == {
        "service": "checkout",
        "service_type": "service",
        "is_ai_gate": False,
        "spec": {"tier": "critical"},
        "evaluation": {
            "slo_name": "availability",
            "slo_type": "infrastructure",
            "target": 99.9,
            "current_value": 82.0,
            "status": "EXHAUSTED",
        },
    }


def test_service_context_from_quality_breach():
    ctx = service_context_from_breaches(snapshot_breaches([_quality()]), "fraud-detect", None)
    assert ctx["is_ai_gate"] is True
    assert ctx["service_type"] == "ai-gate"
    assert ctx["evaluation"]["slo_type"] == "judgment"
    assert ctx["evaluation"]["slo_name"] == "Decision accuracy"


def test_service_context_prefers_incident_service():
    breaches = snapshot_breaches([
        _slo_status("db", at="2026-12-10T12:00:00+00:00", current_sli=50.0),
        _slo_status("checkout", at="2026-12-10T12:05:00+00:00", current_sli=82.0),
    ])
    ctx = service_context_from_breaches(breaches, "checkout", None)
    assert ctx["service"] == "checkout"
    assert ctx["evaluation"]["current_value"] == 82.0


def test_service_context_falls_back_to_earliest_breach():
    breaches = snapshot_breaches([
        _slo_status("db", at="2026-12-10T12:05:00+00:00", current_sli=60.0),
        _slo_status("cache", at="2026-12-10T12:00:00+00:00", current_sli=50.0),
    ])
    ctx = service_context_from_breaches(breaches, "checkout", None)
    assert ctx["service"] == "cache"


@pytest.mark.parametrize("breaches", [[], None, "not-a-list", 5, [None, "x"]])
def test_no_usable_breach_gives_none(breaches):
    assert service_context_from_breaches(breaches, "checkout", None) is None


def test_snapshot_without_breaches_has_no_service_context():
    snap = _snapshot("checkout", None)
    assert "breaches" not in snap["data"]
    ctx = open_from_snapshot(snap, RespondConfig())
    assert "service_context" not in ctx.metadata


def test_snapshot_passes_the_incident_tier():
    ctx = _open("checkout", [_slo_status(current_sli=82.0)], tiers={"checkout": "critical"})
    assert ctx.metadata["service_context"]["spec"] == {"tier": "critical"}


def test_prompt_shows_slo_value_and_target(triage):
    # Review Focus 2: availability is higher-is-better; "target: < 99.9" says the opposite.
    ctx = _open("checkout", [_slo_status(current_sli=82.0)])
    _, user = triage.build_prompt(ctx)
    assert "availability" in user
    assert "- Current value: 82.0 (target: 99.9)" in user
    assert "- Status: EXHAUSTED" in user
    assert "target: <" not in user


def test_prompt_null_current_has_no_value_line(triage):
    # Review Focus 1: a collection error leaves current_sli out of the payload.
    ctx = _open("checkout", [_slo_status(status="CRITICAL", error="prometheus unreachable")])
    _, user = triage.build_prompt(ctx)
    assert "Breached SLO: availability" in user
    assert "Current value" not in user
    assert "None" not in user


def test_threshold_breach_prompt_has_no_value_line(triage):
    verdict = threshold_breach_verdict(
        verdict_id="vrd-t1", service="fraud-detect", threshold_key="fraud-detect/override-rate",
        threshold_type="override_rate", severity="high", outcome={"status": "breach"},
        breaching_bounds=["max"], summary="override rate above bound", assessment_id="asm-1",
    )
    ctx = _open("fraud-detect", [verdict_to_event(verdict)])
    _, user = triage.build_prompt(ctx)
    assert "Breached SLO: fraud-detect/override-rate" in user
    assert "Current value" not in user
    assert "None" not in user


def test_quality_breach_prompt_has_ai_guidance(triage):
    ctx = _open("fraud-detect", [_quality()])
    _, user = triage.build_prompt(ctx)
    assert "AI model quality issue" in user
    assert "- Current value: 88.5 (target: 95.0)" in user


def test_investigation_prompt_shows_breach(investigation):
    ctx = _open("checkout", [_slo_status(current_sli=82.0)])
    _, user = investigation.build_prompt(ctx)
    assert "Breached SLO: availability" in user
    assert "- Current value: 82.0 (target: 99.9)" in user


def test_breach_without_service_uses_the_incident_service():
    [breach] = snapshot_breaches([_slo_status(current_sli=82.0)])
    del breach["service"]
    ctx = service_context_from_breaches([breach], "checkout", None)
    assert ctx["service"] == "checkout"


def test_prompt_null_target_has_no_target_suffix(triage):
    # measure passes the manifest's target through; a non-number becomes null.
    verdict = slo_breach_verdict(
        verdict_id="vrd-n1", service="fraud-detect", slo_name="Decision accuracy",
        slo_key="decision-accuracy", severity="high", judgment_type="reversal_rate",
        target=None, current_value=88.5, evaluation_id=None,
    )
    ctx = _open("fraud-detect", [verdict_to_event(verdict)])
    _, user = triage.build_prompt(ctx)
    assert "- Current value: 88.5\n" in user
    assert "(target:" not in user
