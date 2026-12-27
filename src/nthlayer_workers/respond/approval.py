"""The human decision on a remediation proposal, read from core [opensrm-zcup].

When respond's remediation step proposes an action, the incident waits in
AWAITING_APPROVAL. A person decides in the Bench, which records the decision
in core as a child of the remediation verdict:

- **Reject** is an override (``POST /verdicts/{id}/override``, opensrm-5rjv).
  Core writes ``override-<id>`` naming the remediation verdict by
  ``reverses``, and reads of the remediation verdict carry
  ``derived.reversed = true``.
- **Approve** is a verdict of type ``approval`` whose ``parent_ids`` name the
  remediation verdict and whose ``judgment.action`` is ``approve``. Not an
  override: core counts every override as a reversal, so approvals would
  inflate the reversal-rate SLO.

Only an operator approves (D2 rule 1: rule 1 of nthlayer's
``docs/superpowers/decisions/actuation-authority.md``, opensrm-95ni). Core refuses an
``approval`` record from a principal without the ``operator`` role (403,
nthlayer-core 5.1.0, opensrm-mleh) and stamps every verdict it stores with
``recorded_by``, the authenticated principal, replacing any value the body
sent. So an approval counts only when it carries that stamp, and the
approver is the stamp, never a field the sender wrote (``producer``
included). An approval without one was stored before core stamped records,
and is not counted.

``read_decision`` is the pure half: given the remediation verdict and its
descendants as core returns them, what has been decided. Reject wins over
approve: if both exist, the action does not run.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from nthlayer_workers.respond.measure_verdict import payload

REMEDIATION = "remediation"
APPROVAL = "approval"
APPROVE = "approve"
PENDING = "pending"


class Decision(StrEnum):
    """What the remediation verdict's children say."""

    WAIT = "wait"            # nothing decided yet
    REJECT = "reject"        # overridden: do not run the action
    APPROVE = "approve"      # an approval child and still pending
    SETTLED = "settled"      # an outcome other than pending, and not a reject


@dataclass(frozen=True)
class DecisionRead:
    decision: Decision
    # The approval child, when the decision is APPROVE.
    approval_id: str | None = None
    # Who approved: the approval's core-stamped ``recorded_by``.
    approved_by: str | None = None
    # What was approved, read from the remediation verdict itself: what
    # respond holds in memory may be another answer [opensrm-vsgd].
    action: str | None = None
    target: str | None = None
    # The ids of approvals of this verdict without core's stamp, sorted:
    # they do not count.
    unstamped: tuple[str, ...] = ()
    # The outcome status in effect, when the decision is SETTLED.
    outcome_status: str | None = None


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def is_remediation(verdict: dict) -> bool:
    """A remediation verdict, by its wire ``type`` or its subject type."""
    subject = verdict.get("subject")
    subject_type = subject.get("type") if isinstance(subject, dict) else None
    return REMEDIATION in (verdict.get("type"), subject_type)


def _outcome_status(verdict: dict) -> Any:
    """The status of the outcome in effect. No ``outcome`` (or no status in
    it) is pending, as common's ``from_dict`` and core's override check read
    it (nthlayer-core CLAUDE.md rule 3)."""
    outcome = verdict.get("outcome")
    if outcome is None:
        return PENDING
    if not isinstance(outcome, dict):
        return None
    return outcome.get("status", PENDING)


def _is_approval_of(child: Any, remediation_id: str) -> bool:
    if not isinstance(child, dict) or _str(child.get("id")) is None:
        return False
    if child.get("type") != APPROVAL:
        return False
    parents = child.get("parent_ids")
    if not isinstance(parents, list) or remediation_id not in parents:
        return False
    judgment = child.get("judgment")
    return isinstance(judgment, dict) and judgment.get("action") == APPROVE


def _approval_order(child: dict) -> tuple[str, str]:
    created = child.get("created_at")
    return (created if isinstance(created, str) else "", child["id"])


def read_decision(remediation_id: str, verdict: dict, descendants: list) -> DecisionRead:
    """What has been decided about remediation verdict ``remediation_id``.

    ``verdict`` is that verdict as core reads it (``GET /verdicts/{id}``,
    with its derived outcome); ``descendants`` is ``GET
    /verdicts/{id}/descendants``. The earliest approval child core stamped
    with ``recorded_by`` is the one acted on.
    """
    derived = verdict.get("derived")
    if isinstance(derived, dict) and derived.get("reversed") is True:
        return DecisionRead(Decision.REJECT)
    status = _outcome_status(verdict)
    if status != PENDING:
        return DecisionRead(
            Decision.SETTLED, outcome_status=status if isinstance(status, str) else None,
        )
    approvals = [c for c in descendants if _is_approval_of(c, remediation_id)]
    stamped = [c for c in approvals if _str(c.get("recorded_by")) is not None]
    unstamped = tuple(sorted(c["id"] for c in approvals if c not in stamped))
    if not stamped:
        return DecisionRead(Decision.WAIT, unstamped=unstamped)
    approval = min(stamped, key=_approval_order)
    proposal = payload(verdict)
    return DecisionRead(
        Decision.APPROVE, approval_id=approval["id"],
        approved_by=approval["recorded_by"], unstamped=unstamped,
        action=_str(proposal.get("proposed_action")), target=_str(proposal.get("target")),
    )
