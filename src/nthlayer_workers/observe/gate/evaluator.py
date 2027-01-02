"""Deployment gate evaluation — decides APPROVED/WARNING/BLOCKED from assessments.

Reads slo_status assessments to determine error budget status,
then applies tier-based thresholds to make gate decisions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from nthlayer_common.gate_models import GatePolicy, GateResult
from nthlayer_common.tiers import TIER_CONFIGS, TIER_NAMES, normalize_tier

from nthlayer_workers.gate_defaults import (
    DEFAULT_MAX_EVIDENCE_AGE_SECONDS,
    GATE_ASSESSMENT_FETCH_LIMIT,
)
from nthlayer_workers.observe.assessment import Assessment
from nthlayer_workers.observe.slo.collector import NOT_EVALUABLE_PREFIX
from nthlayer_workers.observe.store import AssessmentFilter, AssessmentStore

# Default thresholds from tier config
THRESHOLDS: dict[str, dict[str, float | None]] = {
    tier: {
        "warning": config.error_budget_warning_pct,
        "blocking": config.error_budget_blocking_pct,
    }
    for tier, config in TIER_CONFIGS.items()
}


@dataclass
class GateCheckResult:
    """Result of a deployment gate check."""

    service: str
    tier: str
    result: GateResult
    # None when no reading for the service carries a budget: there is
    # nothing to state, and 100.0 would read as healthy [opensrm-9qa6].
    budget_remaining_pct: float | None
    warning_threshold: float
    blocking_threshold: float | None
    message: str
    recommendations: list[str]
    slo_count: int = 0
    # The SLO whose budget decided; None when no reading carried one.
    worst_slo: str | None = None
    # SLOs whose newest reading was too old to count [opensrm-ju45].
    stale_slos: list[str] = field(default_factory=list)
    # The ids of the readings it rests on: the newest of each SLO, the stale
    # ones too, in the order of the SLOs' names [opensrm-4jas].
    reading_ids: list[str] = field(default_factory=list)


#: What an operator checks first when the gate has no fresh reading.
NO_EVIDENCE_HINT = (
    "Check that nthlayer-workers serve is running and collecting this "
    "service's SLOs, and that the service name matches its manifest"
)


class UnknownTierError(ValueError):
    """The tier names no tier the gate has thresholds for [opensrm-bc5a].

    Refused rather than read as ``standard``: a typo would otherwise gate a
    critical service on standard thresholds.
    """


class EvidenceUnavailable(Exception):
    """The gate could not evaluate: no reading for the service, or none fresh.

    "Could not decide" is its own outcome, never folded into APPROVED
    [opensrm-ju45]. ``reason`` is one sentence for the operator;
    ``stale_slos`` names the SLOs whose newest reading was too old.
    """

    def __init__(self, reason: str, stale_slos: list[str] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.stale_slos = stale_slos or []


def resolve_tier(tier: str) -> str:
    """The canonical tier for ``tier`` (``tier-1`` reads as ``critical``).

    Raises UnknownTierError for anything else, the known tiers named.
    """
    unknown = f"Unknown tier {tier!r}; known tiers: {', '.join(TIER_NAMES)}"
    try:
        canonical = normalize_tier(tier)
    except (ValueError, AttributeError) as e:
        raise UnknownTierError(unknown) from e
    if canonical not in THRESHOLDS:
        raise UnknownTierError(unknown)
    return canonical


def check_deploy(
    service: str,
    tier: str,
    store: AssessmentStore,
    policy: GatePolicy | None = None,
    *,
    now: datetime | None = None,
    max_evidence_age: float = DEFAULT_MAX_EVIDENCE_AGE_SECONDS,
    allow_missing_evidence: bool = False,
) -> GateCheckResult:
    """Check if deployment should be allowed based on assessment data.

    Reads the newest slo_status reading of each SLO of the service. A
    reading older than ``max_evidence_age`` seconds is stale. The decision
    is taken on the fresh readings, by the SLO that has spent the most
    budget: one exhausted SLO blocks, whatever the others hold
    [opensrm-bc5a].

    Args:
        service: Service name
        tier: Service tier (critical, high, standard, low, or a tier-N alias)
        store: Assessment store with slo_status assessments
        policy: Optional custom GatePolicy to override tier defaults
        now: The time readings are aged against (default: now, UTC)
        max_evidence_age: Seconds a reading counts as evidence
        allow_missing_evidence: With no fresh reading, return WARNING
            instead of raising EvidenceUnavailable

    Returns:
        GateCheckResult with APPROVED/WARNING/BLOCKED decision. Some SLOs
        stale beside fresh ones make the result at least WARNING, the
        stale ones named.

    Raises:
        UnknownTierError: ``tier`` is not a known tier.
        EvidenceUnavailable: no reading for the service, or none fresh,
            and ``allow_missing_evidence`` is off.
    """
    tier = resolve_tier(tier)
    if now is None:
        now = datetime.now(UTC)
    warning_threshold = _get_warning_threshold(tier, policy)
    blocking_threshold = _get_blocking_threshold(tier, policy)

    # Newest reading per SLO (the store answers newest first). The limit is
    # given: the filter's own, 100, hid the SLOs past the first hundred
    # readings [opensrm-4jas].
    assessments = store.query(
        AssessmentFilter(service=service, kind="slo_status", limit=GATE_ASSESSMENT_FETCH_LIMIT)
    )
    newest_by_slo: dict[str, Assessment] = {}
    for a in assessments:
        newest_by_slo.setdefault(a.data.get("slo_name", "unknown"), a)

    cutoff = now - timedelta(seconds=max_evidence_age)
    fresh_by_slo = {
        name: a.data for name, a in newest_by_slo.items() if _as_utc(a.created_at) >= cutoff
    }
    stale_slos = sorted(name for name in newest_by_slo if name not in fresh_by_slo)
    reading_ids = [newest_by_slo[name].id for name in sorted(newest_by_slo)]

    if not fresh_by_slo:
        reason = (
            f"No fresh SLO reading for {service}: the newest of "
            f"{len(stale_slos)} SLO{'s' if len(stale_slos) != 1 else ''} is older "
            f"than {max_evidence_age:g}s"
            if stale_slos
            else f"No SLO readings for {service}"
        )
        if not allow_missing_evidence:
            raise EvidenceUnavailable(reason, stale_slos)
        return GateCheckResult(
            service=service,
            tier=tier,
            result=GateResult.WARNING,
            budget_remaining_pct=None,
            warning_threshold=warning_threshold,
            blocking_threshold=blocking_threshold,
            message=f"{reason}; allowed by --allow-missing-evidence",
            recommendations=[NO_EVIDENCE_HINT],
            slo_count=0,
            stale_slos=stale_slos,
            reading_ids=reading_ids,
        )

    result = _decide(service, tier, policy, fresh_by_slo, warning_threshold, blocking_threshold)
    result.stale_slos = stale_slos
    result.reading_ids = reading_ids
    if stale_slos:
        stale_note = (
            f"no reading newer than {max_evidence_age:g}s for "
            f"{', '.join(stale_slos)}"
        )
        result.message = f"{result.message}; {stale_note}"
        result.recommendations.append(
            "Check that nthlayer-workers is collecting these SLOs, "
            "or that they were removed from the manifest on purpose"
        )
        if result.result == GateResult.APPROVED:
            result.result = GateResult.WARNING
    return result


def _as_utc(ts: datetime) -> datetime:
    """A reading's time, aware. A naive time is read as UTC, the time
    every NthLayer producer writes."""
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


def _decide(
    service: str,
    tier: str,
    policy: GatePolicy | None,
    fresh_by_slo: dict[str, dict[str, Any]],
    warning_threshold: float,
    blocking_threshold: float | None,
) -> GateCheckResult:
    """The decision from fresh readings: the most-spent budget decides."""
    consumed = {
        name: d["percent_consumed"]
        for name, d in fresh_by_slo.items()
        if d.get("percent_consumed") is not None
    }

    if not consumed:
        # Readings exist, and none of them carries a budget: every SLO is
        # NO_DATA, ERROR or not evaluable. That is not a healthy budget, so
        # it is not APPROVED; nor is it evidence of a spent one, so it does
        # not block [opensrm-9qa6].
        count = len(fresh_by_slo)
        # Loading generate's rules helps only where a budget could exist.
        # The collector marks an SLO that can never have one.
        budgetable = [
            d for d in fresh_by_slo.values()
            if not str(d.get("error") or "").startswith(NOT_EVALUABLE_PREFIX)
        ]
        recommendation = (
            "Check that nthlayer-generate's recording rules are loaded in Prometheus"
            if budgetable
            else "None of this service's SLOs has an error budget to read "
            "(judgment SLOs, or kinds no budget is written for)"
        )
        return GateCheckResult(
            service=service,
            tier=tier,
            result=GateResult.WARNING,
            budget_remaining_pct=None,
            warning_threshold=warning_threshold,
            blocking_threshold=blocking_threshold,
            message=f"No budget data for {count} SLO{'s' if count != 1 else ''}",
            recommendations=[recommendation],
            slo_count=count,
        )

    # The most-spent SLO decides; ties go to the first name, so the
    # message is the same on every run.
    worst_slo = max(sorted(consumed), key=lambda name: consumed[name])
    budget_remaining_pct = max(0.0, 100.0 - consumed[worst_slo])

    result, message, recommendations = _evaluate_thresholds(
        budget_remaining_pct, warning_threshold, blocking_threshold, tier, policy
    )
    if len(fresh_by_slo) > 1:
        message = f"{message} (SLO {worst_slo}, the most spent of {len(fresh_by_slo)})"

    return GateCheckResult(
        service=service,
        tier=tier,
        result=result,
        budget_remaining_pct=budget_remaining_pct,
        warning_threshold=warning_threshold,
        blocking_threshold=blocking_threshold,
        message=message,
        recommendations=recommendations,
        slo_count=len(fresh_by_slo),
        worst_slo=worst_slo,
    )


def _get_warning_threshold(tier: str, policy: GatePolicy | None) -> float:
    """Get warning threshold from policy or tier defaults."""
    if policy and policy.warning is not None:
        return policy.warning
    defaults = THRESHOLDS[tier]
    return defaults.get("warning") or 20.0


def _get_blocking_threshold(tier: str, policy: GatePolicy | None) -> float | None:
    """Get blocking threshold from policy or tier defaults."""
    if policy and policy.blocking is not None:
        return policy.blocking
    defaults = THRESHOLDS[tier]
    return defaults.get("blocking")


def _evaluate_thresholds(
    budget_remaining_pct: float,
    warning_threshold: float,
    blocking_threshold: float | None,
    tier: str,
    policy: GatePolicy | None,
) -> tuple[GateResult, str, list[str]]:
    """Apply threshold logic to determine gate result."""
    recommendations: list[str] = []

    # Check exhaustion
    if budget_remaining_pct <= 0 and policy and policy.on_exhausted:
        if "freeze_deploys" in policy.on_exhausted:
            return (
                GateResult.BLOCKED,
                "Error budget exhausted (0% remaining). Deployment frozen per policy.",
                ["Wait for error budget to recover before deploying"],
            )
        if "require_approval" in policy.on_exhausted:
            return (
                GateResult.WARNING,
                "Error budget exhausted. Manual approval required per policy.",
                ["Get explicit approval before proceeding"],
            )

    # Check blocking threshold
    if blocking_threshold is not None and budget_remaining_pct <= blocking_threshold:
        return (
            GateResult.BLOCKED,
            f"Error budget critical: {budget_remaining_pct:.1f}% remaining (blocking threshold: {blocking_threshold}%)",
            [
                f"Budget below blocking threshold ({blocking_threshold}%)",
                "Investigate ongoing issues before deploying",
                "Consider waiting for budget recovery",
            ],
        )

    # Check warning threshold
    if budget_remaining_pct <= warning_threshold:
        recommendations.append(f"Budget below warning threshold ({warning_threshold}%)")
        recommendations.append("Monitor closely after deployment")
        return (
            GateResult.WARNING,
            f"Error budget low: {budget_remaining_pct:.1f}% remaining (warning threshold: {warning_threshold}%)",
            recommendations,
        )

    # Approved
    return (
        GateResult.APPROVED,
        f"Error budget healthy: {budget_remaining_pct:.1f}% remaining",
        [],
    )
