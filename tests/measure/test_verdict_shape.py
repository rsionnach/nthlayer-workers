"""measure's verdicts in the to_dict shape (opensrm-bdpr).

Fixture provenance: the expected placement of every value is the bead's
(opensrm-bdpr description and Rob's rulings of 2026-11-29 / 2026-12-07,
recorded in nthlayer/docs/superpowers/decisions/verdict-wire-shape.md):
structured values in ``metadata.custom`` with exactly the keys listed
there, the human line in ``subject.summary``, the evaluated assessment as an
``evidence`` relation, an autonomy_change's breaches as ``cause`` relations
and (until opensrm-hq2z) in ``parent_ids``. Canonical means nthlayer-common's
own ``from_dict`` reads it back, so every built verdict is round-tripped.
"""
from __future__ import annotations

import json

import pytest
from nthlayer_common.verdicts import from_dict

from nthlayer_workers.measure.verdict_shape import (
    autonomy_change_verdict,
    slo_breach_verdict,
    threshold_breach_verdict,
)

# The bead's key lists, per verdict.
SLO_BREACH_KEYS = {"slo_name", "slo_key", "judgment_type", "target", "current_value", "severity"}
THRESHOLD_BREACH_KEYS = {"threshold_key", "threshold_type", "outcome", "breaching_bounds",
                         "severity"}
AUTONOMY_CHANGE_KEYS = {"previous_level", "new_level", "breaching_slo_count"}


def _slo(**overrides):
    kwargs = dict(verdict_id="vrd-breach-svc-rr-1", service="svc", slo_name="rr",
                  slo_key="svc:rr", severity="high", judgment_type="reversal_rate",
                  target=98.5, current_value=92.0, evaluation_id="asm-eval-1")
    kwargs.update(overrides)
    return slo_breach_verdict(**kwargs)


def _threshold(**overrides):
    kwargs = dict(verdict_id="vrd-tbreach-svc-calibration-1", service="svc",
                  threshold_key="svc:calibration~abc", threshold_type="calibration",
                  severity="high", outcome={"status": "breach", "type": "calibration"},
                  breaching_bounds=[{"bound": "maximum_expected_calibration_error",
                                     "measured": 0.12, "limit": 0.05}],
                  summary="calibration threshold breach on svc: ece 0.12 > 0.05",
                  assessment_id="jte-svc-calibration-1")
    kwargs.update(overrides)
    return threshold_breach_verdict(**kwargs)


def _autonomy(**overrides):
    kwargs = dict(verdict_id="vrd-auto-svc-1", service="svc", previous_level="fully_autonomous",
                  new_level="limited_autonomous", breaching_slo_count=2,
                  breach_verdict_ids=["vrd-breach-a", "vrd-tbreach-b"])
    kwargs.update(overrides)
    return autonomy_change_verdict(**kwargs)


BUILDERS = [("quality_breach", _slo, SLO_BREACH_KEYS),
            ("quality_breach", _threshold, THRESHOLD_BREACH_KEYS),
            ("autonomy_change", _autonomy, AUTONOMY_CHANGE_KEYS)]


@pytest.mark.parametrize(("verdict_type", "build", "keys"), BUILDERS)
def test_each_verdict_is_canonical(verdict_type, build, keys):
    assert len(BUILDERS) == 3
    row = json.loads(json.dumps(build()))  # as core stores and returns it
    verdict = from_dict(row)
    assert verdict.verdict_type == verdict_type
    assert (row["type"], row["service"]) == (verdict_type, "svc")
    assert row["producer"]["system"] == "nthlayer-measure"
    assert row["outcome"]["status"] == "pending"
    assert "data" not in row
    assert set(row["metadata"]["custom"]) == keys
    assert isinstance(row["subject"]["summary"], str) and row["subject"]["summary"]


def test_slo_breach_values_and_evidence():
    row = _slo()
    assert row["id"] == "vrd-breach-svc-rr-1"
    assert row["metadata"]["custom"] == {
        "slo_name": "rr", "slo_key": "svc:rr", "severity": "high",
        "judgment_type": "reversal_rate", "target": 98.5, "current_value": 92.0}
    assert row["subject"]["summary"] == "rr breach on svc: 92.0 vs target 98.5"
    assert row["relations"] == [
        {"kind": "evidence", "id": "asm-eval-1", "target_kind": "assessment"}]
    assert row["parent_ids"] == []


def test_slo_breach_with_no_value_or_target_carries_null_not_zero():
    """A missing value or target stays null, as correlate's snapshots and
    respond's prompt read it (absent), and the summary says so [opensrm-ttdh]."""
    row = _slo(target=None, current_value=None)
    custom = row["metadata"]["custom"]
    assert (custom["target"], custom["current_value"]) == (None, None)
    assert row["subject"]["summary"] == "rr breach on svc: unknown vs target unknown"
    assert from_dict(json.loads(json.dumps(row))).metadata.custom == custom


@pytest.mark.parametrize("missing", [None, ""])
def test_slo_breach_without_an_evaluation_id_names_no_evidence(missing):
    """Before 5.0 a missing evaluation id became an empty-string parent."""
    row = _slo(evaluation_id=missing)
    assert (row["relations"], row["parent_ids"]) == ([], [])


def test_threshold_breach_summary_is_the_subject_not_a_value():
    row = _threshold()
    assert row["subject"]["summary"] == "calibration threshold breach on svc: ece 0.12 > 0.05"
    assert "summary" not in row["metadata"]["custom"]
    assert row["relations"] == [
        {"kind": "evidence", "id": "jte-svc-calibration-1", "target_kind": "assessment"}]
    assert row["parent_ids"] == []


def test_autonomy_change_names_its_breaches_as_cause_only():
    row = _autonomy()
    reason = "Autonomy reduced: 2 SLO/threshold breach(es)"
    assert (row["subject"]["summary"], row["judgment"]["reasoning"]) == (reason, reason)
    assert row["relations"] == [
        {"kind": "cause", "id": "vrd-breach-a", "target_kind": "verdict"},
        {"kind": "cause", "id": "vrd-tbreach-b", "target_kind": "verdict"}]
    # parent_ids is chain lineage only (verdict-wire-shape.md decision 3,
    # opensrm-hq2z): the breaches are causes, not chain predecessors.
    assert row["parent_ids"] == []
    assert "reason" not in row["metadata"]["custom"]


def test_autonomy_change_drops_empty_breach_ids():
    row = _autonomy(breach_verdict_ids=["", "vrd-breach-a"])
    assert [r["id"] for r in row["relations"]] == ["vrd-breach-a"]
    assert row["parent_ids"] == []
