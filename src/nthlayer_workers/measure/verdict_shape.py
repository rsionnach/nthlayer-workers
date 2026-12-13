"""measure's verdicts in the canonical wire shape (opensrm-bdpr).

Every verdict measure sends to core is a ``nthlayer_common.verdicts.Verdict``
serialised with ``to_dict``: one shape for every producer, per decision 1 of
nthlayer/docs/superpowers/decisions/verdict-wire-shape.md (opensrm-7t3q).
Rulings applied here (Rob, 2026-11-29 and 2026-12-07, on opensrm-bdpr):

- the structured values go in ``metadata.custom``; there is no top-level
  ``data`` mirror;
- the human-readable line goes in ``subject.summary`` (and in
  ``judgment.reasoning`` where the verdict has a reason);
- the assessment a breach was judged on is an ``evidence`` relation, never a
  ``parent_ids`` entry;
- an ``autonomy_change`` names its breaches as ``cause`` relations only.
  ``parent_ids`` is chain lineage (decision 3), and core retains a verdict
  named by a younger ``cause`` relation since opensrm-gz58, so the copy
  bdpr kept in ``parent_ids`` is gone (opensrm-hq2z).

The builders return the dict to wrap and submit; they do not submit.
"""
from __future__ import annotations

from typing import Any

from nthlayer_common.verdicts import Relation, create, to_dict

PRODUCER = {"system": "nthlayer-measure"}

# measure's verdicts judge an evaluation (as measure/cli.py and the tiering
# promotion verdict do). The verdicts are deterministic, hence confidence 1.0.
_SUBJECT_TYPE = "evaluation"
_CONFIDENCE = 1.0


def _verdict(*, verdict_id: str, verdict_type: str, service: str, ref: str,
             summary: str, judgment: dict[str, Any], custom: dict[str, Any],
             relations: list[Relation], parent_ids: list[str] | None = None) -> dict:
    verdict = create(
        subject={"type": _SUBJECT_TYPE, "ref": ref, "summary": summary, "service": service},
        judgment=judgment,
        producer=PRODUCER,
        metadata={"custom": custom},
    )
    verdict.id = verdict_id
    verdict.verdict_type = verdict_type
    verdict.service = service
    verdict.relations = relations
    verdict.parent_ids = list(parent_ids or [])
    return to_dict(verdict)


def _evidence(assessment_id: str | None) -> list[Relation]:
    """The evaluated assessment as an ``evidence`` relation; none when the
    evaluation left no id (never an empty-string target)."""
    if not assessment_id:
        return []
    return [Relation(kind="evidence", id=assessment_id, target_kind="assessment")]


def _display(value: Any) -> Any:
    """A summary's text for a value: "unknown" when it is missing, where
    ``metadata.custom`` keeps the null [opensrm-ttdh]."""
    return "unknown" if value is None else value


def slo_breach_verdict(*, verdict_id: str, service: str, slo_name: str, slo_key: str,
                       severity: str, judgment_type: str | None, target: Any,
                       current_value: Any, evaluation_id: str | None) -> dict:
    """A judgment SLO's HEALTHY -> BREACH transition."""
    summary = (f"{slo_name} breach on {service}: "
               f"{_display(current_value)} vs target {_display(target)}")
    return _verdict(
        verdict_id=verdict_id, verdict_type="quality_breach", service=service, ref=slo_key,
        summary=summary,
        judgment={"action": "flag", "confidence": _CONFIDENCE},
        custom={"slo_name": slo_name, "slo_key": slo_key, "severity": severity,
                "judgment_type": judgment_type, "target": target,
                "current_value": current_value},
        relations=_evidence(evaluation_id),
    )


def threshold_breach_verdict(*, verdict_id: str, service: str, threshold_key: str,
                             threshold_type: str, severity: str, outcome: dict,
                             breaching_bounds: list, summary: str,
                             assessment_id: str) -> dict:
    """A judgment threshold's breach (opensrm-g32d), judged on its
    ``judgment_threshold_evaluation`` assessment."""
    return _verdict(
        verdict_id=verdict_id, verdict_type="quality_breach", service=service,
        ref=threshold_key, summary=summary,
        judgment={"action": "flag", "confidence": _CONFIDENCE},
        custom={"threshold_key": threshold_key, "threshold_type": threshold_type,
                "severity": severity, "outcome": outcome,
                "breaching_bounds": breaching_bounds},
        relations=_evidence(assessment_id),
    )


def autonomy_change_verdict(*, verdict_id: str, service: str, previous_level: str,
                            new_level: str, breaching_slo_count: int,
                            breach_verdict_ids: list[str]) -> dict:
    """A governance reduction of ``service``'s autonomy, caused by the breach
    verdicts raised this cycle."""
    reason = f"Autonomy reduced: {breaching_slo_count} SLO/threshold breach(es)"
    causes = [b for b in breach_verdict_ids if b]
    return _verdict(
        verdict_id=verdict_id, verdict_type="autonomy_change", service=service,
        ref=service, summary=reason,
        judgment={"action": "escalate", "confidence": _CONFIDENCE, "reasoning": reason},
        custom={"previous_level": previous_level, "new_level": new_level,
                "breaching_slo_count": breaching_slo_count},
        relations=[Relation(kind="cause", id=b, target_kind="verdict") for b in causes],
    )
