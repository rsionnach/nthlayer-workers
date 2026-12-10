"""breach_entry: one snapshot entry per breach event (opensrm-pf17.1).

Fixtures come from the producers' own builders (observe's
``results_to_assessments`` + ``to_dict``, measure's ``verdict_shape``) run
through correlate's own event conversion, so they carry exactly the shapes
correlate reads from core.
"""
from __future__ import annotations

from nthlayer_workers.correlate.breaches import breach_entry, snapshot_breaches
from nthlayer_workers.correlate.types import EventType, SitRepEvent
from nthlayer_workers.correlate.worker import assessment_to_event, verdict_to_event
from nthlayer_workers.measure.verdict_shape import (
    slo_breach_verdict,
    threshold_breach_verdict,
)
from nthlayer_workers.observe.assessment import to_dict
from nthlayer_workers.observe.slo.collector import SLOResult, results_to_assessments


def _slo_status_event(**result_fields) -> SitRepEvent:
    fields = {"name": "availability", "objective": 99.9, "window": "30d",
              "total_budget_minutes": 43.2, **result_fields}
    [assessment] = results_to_assessments([SLOResult(**fields)], "checkout")
    return assessment_to_event(to_dict(assessment))


def _slo_breach_event() -> SitRepEvent:
    verdict = slo_breach_verdict(
        verdict_id="vrd-q1", service="fraud-detect", slo_name="Decision accuracy",
        slo_key="decision-accuracy", severity="high", judgment_type="reversal_rate",
        target=95.0, current_value=88.5, evaluation_id="asm-eval-1",
    )
    return verdict_to_event(verdict)


def test_slo_status_breach_entry():
    event = _slo_status_event(status="EXHAUSTED", current_sli=82.0)
    assert event.type == EventType.METRIC_BREACH

    assert breach_entry(event) == {
        "source_id": event.id,
        "service": "checkout",
        "kind": "slo_status",
        "slo": "availability",
        "current": 82.0,
        "target": 99.9,
        "status": "EXHAUSTED",
        "at": event.timestamp,
    }


def test_quality_breach_entry():
    event = _slo_breach_event()
    assert event.type == EventType.QUALITY_SCORE

    assert breach_entry(event) == {
        "source_id": "vrd-q1",
        "service": "fraud-detect",
        "kind": "quality_breach",
        "slo": "Decision accuracy",
        "current": 88.5,
        "target": 95.0,
        "status": "high",
        "at": event.timestamp,
    }


def test_threshold_breach_uses_threshold_key():
    verdict = threshold_breach_verdict(
        verdict_id="vrd-t1", service="fraud-detect", threshold_key="fraud-detect/override-rate",
        threshold_type="override_rate", severity="high", outcome={"status": "breach"},
        breaching_bounds=["max"], summary="override rate above bound",
        assessment_id="asm-thr-1",
    )
    entry = breach_entry(verdict_to_event(verdict))

    assert entry["kind"] == "quality_breach"
    assert entry["slo"] == "fraud-detect/override-rate"
    assert entry["current"] is None
    assert entry["target"] is None
    assert entry["status"] == "high"


def test_slo_status_without_current_sli_gives_null():
    # Review Focus 1: the collector sets ``error`` and leaves current_sli out.
    event = _slo_status_event(status="CRITICAL", error="prometheus unreachable")
    assert "current_sli" not in event.payload["data"]

    entry = breach_entry(event)
    assert entry["current"] is None
    assert entry["target"] == 99.9
    assert entry["status"] == "CRITICAL"


def test_non_breach_event_returns_none():
    healthy = _slo_status_event(status="HEALTHY", current_sli=99.95)
    change = SitRepEvent(
        id="chg-1", timestamp="2026-12-10T12:00:00+00:00", source="change:deploy",
        type=EventType.CHANGE, service="checkout", environment="production",
        severity=0.0, payload={"id": "chg-1", "change_type": "deploy"},
    )
    assert breach_entry(healthy) is None
    assert breach_entry(change) is None


def test_breach_status_on_another_assessment_kind_returns_none():
    # assessment_to_event marks any EXHAUSTED/CRITICAL status a METRIC_BREACH,
    # whatever the kind; only slo_status carries the SLO fields read here.
    event = assessment_to_event({
        "id": "asm-p1", "created_at": "2026-12-10T12:00:00+00:00",
        "kind": "portfolio_status", "service": "__portfolio__",
        "data": {"status": "CRITICAL"},
    })
    assert event.type == EventType.METRIC_BREACH
    assert breach_entry(event) is None


def test_non_number_values_give_null():
    event = _slo_breach_event()
    custom = event.payload["metadata"]["custom"]
    custom["current_value"] = True
    custom["target"] = float("nan")
    entry = breach_entry(event)
    assert entry["current"] is None
    assert entry["target"] is None


def test_non_string_slo_and_status_give_null():
    event = _slo_breach_event()
    custom = event.payload["metadata"]["custom"]
    custom["slo_name"] = 7
    custom["severity"] = ""
    entry = breach_entry(event)
    assert entry["slo"] is None
    assert entry["status"] is None


def _at(event: SitRepEvent, timestamp: str) -> SitRepEvent:
    event.timestamp = timestamp
    return event


def test_naive_timestamp_reads_as_utc_when_ordering():
    # 11:30 naive is 11:30 UTC: after 12:00+01:00 (11:00 UTC), before 11:45Z.
    naive = _at(_slo_status_event(status="EXHAUSTED", current_sli=1.0), "2026-12-10T11:30:00")
    offset = _at(_slo_status_event(status="EXHAUSTED", current_sli=2.0), "2026-12-10T12:00:00+01:00")
    zulu = _at(_slo_status_event(status="EXHAUSTED", current_sli=3.0), "2026-12-10T11:45:00Z")
    assert [b["current"] for b in snapshot_breaches([zulu, naive, offset])] == [2.0, 1.0, 3.0]


def test_unparseable_timestamps_go_last_in_arrival_order():
    bad1 = _at(_slo_status_event(status="EXHAUSTED", current_sli=1.0), "not-a-time")
    good = _at(_slo_status_event(status="EXHAUSTED", current_sli=2.0), "2026-12-10T12:00:00+00:00")
    bad2 = _at(_slo_status_event(status="EXHAUSTED", current_sli=3.0), "")
    assert [b["current"] for b in snapshot_breaches([bad1, good, bad2])] == [2.0, 1.0, 3.0]
