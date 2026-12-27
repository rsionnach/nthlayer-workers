"""Helpers for opening IncidentContext from triggers.

``open_from_snapshot`` and ``open_from_breach`` build IncidentContext objects
from polled core API payloads. ``filter_after`` and ``breach_ids_with_snapshots``
support the cursor / dedup logic in ``RespondModule._ingest_*``. Topology tier
fields are populated by the worker via ``client.get_manifest()`` and passed
into the open helpers as the ``tiers`` mapping.
"""
from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime

from nthlayer_workers.derived_ids import derived_id
from nthlayer_workers.respond import measure_verdict
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.types import (
    IncidentContext,
    IncidentState,
)


def _make_incident_id(service: str, trigger_id: str) -> str:
    """``INC-<SERVICE>-<hex>``, the same whenever ``trigger_id`` opens it:
    from a snapshot, from the fallback, or again after a takeover. Correlate
    reads a breach's service as ``open_from_breach`` does, so both paths name
    the same one."""
    return derived_id(f"INC-{service.upper().replace('/', '-')}", trigger_id)


def open_from_snapshot(
    snap: dict,
    config: RespondConfig,
    *,
    tiers: dict[str, str] | None = None,
    covered: Collection[str] = (),
) -> IncidentContext:
    """Build IncidentContext from a correlation_snapshot assessment.

    ``covered`` are triggers that already have an incident. The id comes from
    the first breach not among them, so that a snapshot the fallback opened
    only in part does not take that incident's id.

    Primary trigger path — rich context from correlate's snapshot output.
    The optional ``tiers`` mapping (service -> tier) is supplied by the
    worker after fetching manifests from core; without it the triage agent
    would see a hardcoded ``"standard"`` tier for every service, which would
    distort severity derivation for critical services.
    """
    data = snap.get("data") or {}
    domain = data.get("domain") or {}
    # The incident's service: the correlator's grouping anchor, else the first
    # affected service, else the placeholder. The worker creates the case with
    # this same value (context.service), so a case and its verdicts agree.
    service = (
        domain.get("service")
        or next(iter(data.get("affected_services") or []), None)
        or "unknown"
    )

    # parent_ids are the underlying breach verdict ids; trigger_ids prepends
    # the snapshot id but downstream case-creation anchors on the breach so
    # the bench's verdict-only ancestry walk resolves.
    # See docs/superpowers/decisions/verdict-assessment-taxonomy-boundary.md
    # See docs/superpowers/decisions/eager-case-creation.md
    parent_ids = list(data.get("parent_ids") or [])
    trigger_ids = [snap["id"], *parent_ids]
    now = datetime.now(UTC).isoformat()

    metadata: dict = {
        "blast_radius": data.get("blast_radius", []),
        "correlation_summary": data.get("nl_summary"),
        "peak_severity": data.get("peak_severity"),
        "event_count": data.get("event_count"),
        "affected_services": data.get("affected_services", []),
        # Capture-at-write-time: store threshold so escalation gate doesn't need
        # config back-reference to make decisions
        "escalation_threshold": config.escalation_threshold,
    }
    # Deploy and config changes before the breach, ranked by correlate
    # (opensrm-l6qh.3). Absent from snapshots older than that.
    for key in ("change_candidates", "change_lookup"):
        if key in data:
            metadata[key] = data[key]
    # The manifest's runbook, documentation and breached SLO queries, resolved
    # by correlate (opensrm-tko8.4). Absent from snapshots older than that.
    if "context" in data:
        metadata["context"] = data["context"]

    tiers = tiers or {}
    # The breached SLO, for the agents' prompts (opensrm-pf17.1). Snapshots
    # older than that carry no breaches and leave service_context unset.
    service_context = service_context_from_breaches(
        data.get("breaches"), service, tiers.get(service)
    )
    if service_context is not None:
        metadata["service_context"] = service_context

    affected = data.get("affected_services") or [service]
    return IncidentContext(
        id=_make_incident_id(
            service, next((b for b in parent_ids if b not in covered), snap["id"])),
        state=IncidentState.TRIGGERED,
        created_at=now,
        updated_at=now,
        trigger_source="nthlayer-correlate",
        trigger_verdict_ids=trigger_ids,
        topology={"services": [{"name": s, "tier": tiers.get(s, "standard")} for s in affected]},
        metadata=metadata,
        service=service,
    )


def service_context_from_breaches(
    breaches: object, service: str, tier: str | None
) -> dict | None:
    """``metadata["service_context"]`` from a snapshot's ``breaches``.

    Uses the earliest breach on the incident's own service, else the earliest
    breach (correlate writes ``breaches`` earliest first). One breach only,
    as the plan specifies: the prompt names the first SLO that broke. Returns the shape
    ``AgentBase._build_service_context_prompt`` reads, or ``None`` when
    there is no usable breach.
    """
    if not isinstance(breaches, list):
        return None
    usable = [b for b in breaches if isinstance(b, dict)]
    if not usable:
        return None
    breach = next((b for b in usable if b.get("service") == service), usable[0])
    is_ai_gate = breach.get("kind") == "quality_breach"
    return {
        "service": breach.get("service") or service,
        "service_type": "ai-gate" if is_ai_gate else "service",
        "is_ai_gate": is_ai_gate,
        "spec": {"tier": tier},
        "evaluation": {
            "slo_name": breach.get("slo"),
            "slo_type": "judgment" if is_ai_gate else "infrastructure",
            "target": breach.get("target"),
            "current_value": breach.get("current"),
            "status": breach.get("status"),
        },
    }


def open_from_breach(
    breach: dict,
    config: RespondConfig,
    *,
    tiers: dict[str, str] | None = None,
) -> IncidentContext:
    """Build IncidentContext from a quality_breach verdict (fallback path).

    Fallback trigger path — thinner context. The triage agent will produce
    a thinner initial briefing because there's no correlation snapshot to
    reference. Appropriate, since the fallback only fires when correlate is
    degraded.
    """
    service = breach.get("service") or (breach.get("subject") or {}).get("service") or "unknown"
    now = datetime.now(UTC).isoformat()

    metadata: dict = {
        # Static reason — threshold is logged separately by _ingest_orphan_breaches
        # so the metadata string stays stable if the threshold is configurable
        "fallback_reason": "no_correlation_snapshot",
        "severity": breach.get("severity") or measure_verdict.payload(breach).get("severity"),
        "escalation_threshold": config.escalation_threshold,
    }

    tiers = tiers or {}
    return IncidentContext(
        id=_make_incident_id(service, breach["id"]),
        state=IncidentState.TRIGGERED,
        created_at=now,
        updated_at=now,
        trigger_source="nthlayer-measure-fallback",
        trigger_verdict_ids=[breach["id"]],
        topology={"services": [{"name": service, "tier": tiers.get(service, "standard")}]},
        metadata=metadata,
        service=service,
    )


def filter_after(records: list, cursor: str | None) -> list:
    """Return records with created_at strictly greater than cursor."""
    if cursor is None:
        return list(records)
    return [r for r in records if (r.get("created_at") or "") > cursor]


def breach_ids_with_snapshots(snapshots: list[dict]) -> set[str]:
    """Set of breach IDs that already have an associated correlation snapshot.

    Used by the fallback path to dedup orphan breaches without an O(N) HTTP
    fan-out. v1.5 limitation: pagination of the snapshot list means breaches
    referenced only by snapshots beyond page 1 are not deduped — fallback
    will over-trigger an incident in that case (safer than dropping signals).
    """
    seen: set[str] = set()
    for snap in snapshots or []:
        data = snap.get("data") or {}
        for pid in (data.get("parent_ids") or []):
            if isinstance(pid, str):
                seen.add(pid)
    return seen
