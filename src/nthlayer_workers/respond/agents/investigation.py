# src/nthlayer_respond/agents/investigation.py
"""InvestigationAgent — hypothesis generation and root cause declaration."""
from __future__ import annotations

import json
from typing import Any

import structlog
from nthlayer_common.prompts import extract_confidence, load_prompt, render_user_prompt

from nthlayer_workers.data import PROMPTS_DIR
from nthlayer_workers.respond.agents.base import AgentBase
from nthlayer_workers.respond.agents.context_lines import context_lines
from nthlayer_workers.respond.agents.response_models import InvestigationResponse
from nthlayer_workers.respond.types import (
    AgentRole,
    Hypothesis,
    IncidentContext,
    InvestigationResult,
)

_PROMPT_PATH = PROMPTS_DIR / "investigation.yaml"

log = structlog.get_logger(__name__)

# A change's text comes from whoever posted it: each field renders as one
# line, whitespace collapsed, cut to a bound, so it cannot add prompt lines.
SUMMARY_MAX_CHARS = 200
FIELD_MAX_CHARS = 100
CORRELATION_SUMMARY_MAX_CHARS = 1000
MAX_CHANGES_SHOWN = 20


def _one_line(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


def _change_line(cand: dict) -> str | None:
    seconds = cand.get("seconds_before_anchor")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float):
        return None
    when = "before" if seconds >= 0 else "after"
    relation = (
        "same service" if cand.get("same_service")
        else f"dependency of {_one_line(cand.get('dependency_of'), FIELD_MAX_CHARS)}"
    )
    summary = cand.get("summary")
    text = _one_line(summary, SUMMARY_MAX_CHARS) if summary else "(no summary)"
    return (
        f"- id={_one_line(cand.get('id'), FIELD_MAX_CHARS)} "
        f"service={_one_line(cand.get('service'), FIELD_MAX_CHARS)} "
        f"type={_one_line(cand.get('change_type'), FIELD_MAX_CHARS)} "
        f"{round(abs(seconds) / 60)}m {when} breach [{relation}]: {text}"
    )


_INCOMPLETE_NOTE = {
    "partial": "  (lookup partial: a manifest was unavailable, so some dependencies were not checked)",
    "capped": "  (lookup capped: more changes matched than were read)",
}


# Status strings are correlate's change_lookup.STATUS_* values; respond reads
# them from snapshot data, so it matches the wire strings, not the constants.
def _recent_changes_lines(metadata: dict) -> list[str]:
    """The "Recent changes" section; empty when the snapshot predates it."""
    lookup = metadata.get("change_lookup")
    if not isinstance(lookup, dict):
        return []
    status = lookup.get("status")
    if status == "failed":
        return ["Recent changes: change history unavailable"]
    raw = metadata.get("change_candidates")
    candidates = [c for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []
    lines = [line for c in candidates[:MAX_CHANGES_SHOWN] if (line := _change_line(c))]
    note = _INCOMPLETE_NOTE.get(status)
    if not lines:
        lookback = lookup.get("lookback_seconds")
        minutes = round(lookback / 60) if isinstance(lookback, int | float) else "?"
        head = f"Recent changes: none in the last {minutes} minutes"
        return [head, note] if note else [head]
    out = ["Recent changes:", *lines]
    if len(candidates) > MAX_CHANGES_SHOWN:
        out.append(f"  ({len(candidates) - MAX_CHANGES_SHOWN} more not shown)")
    if note:
        out.append(note)
    return out


def _known_change_ids(metadata: dict) -> dict[str, str | None]:
    """Map each id the agent may name back to the change's real id.

    The prompt shows ids through ``_one_line`` (whitespace collapsed, cut to
    ``FIELD_MAX_CHARS``), so the shown form is accepted as well as the raw
    one. A shown form two ids share maps to None: it names neither.
    """
    raw = metadata.get("change_candidates")
    if not isinstance(raw, list):
        return {}
    ids = {c["id"] for c in raw if isinstance(c, dict) and isinstance(c.get("id"), str)}
    shown_as: dict[str, set[str]] = {}
    for change_id in ids:
        shown_as.setdefault(_one_line(change_id, FIELD_MAX_CHARS), set()).add(change_id)
    known: dict[str, str | None] = {
        shown: next(iter(raws)) if len(raws) == 1 else None
        for shown, raws in shown_as.items()
    }
    for change_id in ids:
        # A raw id that is also an ambiguous shown form stays None.
        known.setdefault(change_id, change_id)
    return known


class InvestigationAgent(AgentBase):
    """Form hypotheses about root cause and rank by confidence.

    Judgment SLO: 70% post-incident agreement on declared root causes.
    Root cause is only declared when confidence exceeds root_cause_threshold.
    """

    role = AgentRole.INVESTIGATION
    default_timeout = 60
    response_model = InvestigationResponse

    # ------------------------------------------------------------------ #
    # Judgment interface                                                   #
    # ------------------------------------------------------------------ #

    def build_prompt(self, context: IncidentContext) -> tuple[str, str]:
        threshold = self._config.get("root_cause_threshold", 0.7)

        spec = load_prompt(_PROMPT_PATH)
        system = render_user_prompt(spec.system, root_cause_threshold=str(threshold))

        parts: list[str] = []

        # Triage context
        if context.triage is not None:
            t = context.triage
            parts.append("Triage results:")
            parts.append(f"  severity={t.severity}")
            parts.append(f"  blast_radius={t.blast_radius}")
            parts.append(f"  affected_slos={t.affected_slos}")

        # nthlayer-correlate correlation verdicts
        if context.trigger_verdict_ids:
            parts.append("\nnthlayer-correlate correlation verdicts:")
            for vid in context.trigger_verdict_ids:
                try:
                    v = self._verdict_store.get(vid)
                    if v is not None:
                        parts.append(
                            f"  - ref={v.subject.ref!r}  "
                            f"summary={v.subject.summary!r}  "
                            f"confidence={v.judgment.confidence}  "
                            f"reasoning={v.judgment.reasoning!r}"
                        )
                except Exception:  # noqa: BLE001
                    pass

        # Service context from OpenSRM spec + evaluation verdict
        svc_ctx = self._build_service_context_prompt(context)
        if svc_ctx:
            parts.append(svc_ctx)
        manifest_context = context_lines(context.metadata)
        if manifest_context:
            parts.append("\n" + "\n".join(manifest_context))

        # Correlate's summary and the deploy and config changes before the
        # breach (opensrm-l6qh.3).
        summary = context.metadata.get("correlation_summary")
        if summary:
            parts.append(
                f"\nCorrelation summary: {_one_line(summary, CORRELATION_SUMMARY_MAX_CHARS)}"
            )
        changes = _recent_changes_lines(context.metadata)
        if changes:
            parts.append("\n" + "\n".join(changes))

        # Topology
        # Prune topology to blast radius + 1 hop
        relevant = context.triage.blast_radius if context.triage else []
        pruned = self._prune_topology(context.topology, relevant) if relevant else context.topology
        parts.append(f"\nTopology: {json.dumps(pruned)}")

        user = render_user_prompt(spec.user_template, context="\n".join(parts))
        return system, user

    def parse_response(
        self, response: str, context: IncidentContext
    ) -> InvestigationResult:
        data = self._parse_json(response)
        threshold = self._config.get("root_cause_threshold", 0.7)

        # A change_candidate must name a change the agent was shown; anything
        # else is hallucinated and becomes null (as remediation treats
        # unregistered actions, workers CLAUDE.md rule 10).
        known_changes = _known_change_ids(context.metadata)

        # Build hypotheses list — accept both "description" and "hypothesis" field names
        hypotheses: list[Hypothesis] = []
        for h in data.get("hypotheses") or []:
            named = h.get("change_candidate")
            change_candidate = known_changes.get(named) if isinstance(named, str) else None
            if named is not None and change_candidate is None:
                log.warning(
                    "investigation_change_candidate_unknown",
                    incident_id=context.id,
                    change_candidate=str(named)[:FIELD_MAX_CHARS],
                )
            desc = h.get("description") or h.get("hypothesis") or h.get("summary", "")
            raw_evidence = h.get("evidence") or []
            if not raw_evidence and h.get("reasoning"):
                raw_evidence = [h["reasoning"]]
            hypotheses.append(
                Hypothesis(
                    description=desc,
                    confidence=float(h.get("confidence", 0.0)),
                    evidence=list(raw_evidence),
                    change_candidate=change_candidate,
                )
            )

        root_cause: str | None = data.get("root_cause")
        root_cause_confidence: float = float(data.get("root_cause_confidence") or data.get("confidence") or 0.0)
        reasoning: str = data.get("reasoning", "") or data.get("analysis", "")

        # Mechanical threshold check: clear root_cause if confidence is below threshold
        if root_cause is not None and root_cause_confidence < threshold:
            root_cause = None

        confidence = extract_confidence(data)

        return InvestigationResult(
            hypotheses=hypotheses,
            root_cause=root_cause,
            root_cause_confidence=root_cause_confidence,
            reasoning=reasoning,
            confidence=confidence,
        )

    def _apply_result(
        self, context: IncidentContext, result: InvestigationResult
    ) -> IncidentContext:
        context.investigation = result
        return context
