# src/nthlayer_respond/agents/base.py
"""AgentBase ABC — ZFC boundary: transport here, judgment in subclasses."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
from abc import ABC, abstractmethod
from typing import Any

import httpx
import structlog
from nthlayer_common.api_client import APIResult
from nthlayer_common.llm_structured import structured_call_with_usage
from nthlayer_common.metrics import errors_total
from nthlayer_common.telemetry import emit_llm_event
from nthlayer_common.verdicts import Verdict, from_dict, to_dict
from nthlayer_common.verdicts import create as verdict_create

from nthlayer_workers.derived_ids import derived_id
from nthlayer_workers.llm_provider import provider_for_model
from nthlayer_workers.respond.context_store import result_from_dict
from nthlayer_workers.respond.notifications import (
    build_remediation_blocks,
    build_triage_blocks,
    first_sentence,
    send_slack_notification,
)
from nthlayer_workers.respond.types import AgentRole, IncidentContext
from nthlayer_workers.respond.verdict_submission import (
    STEP_VERDICTS,
    StepMustWait,
    StoredVerdictUnreadable,
    Submission,
    VerdictNotStored,
    VerdictRefused,
    submit_verdict_to_core,
)

log = structlog.get_logger(__name__)

# The agents that tell Slack of their verdict, by role, and how it reads.
NOTICES = {
    "triage": build_triage_blocks,
    "remediation": build_remediation_blocks,
}
# ``IncidentContext.metadata`` key: the verdicts Slack has been told of.
SLACK_TOLD = "slack_told"
# The send is part of the step, so it must stay short of ``step_timeout_seconds``.
SLACK_SEND_SECONDS = 10.0


class AgentBase(ABC):
    """Abstract base class for all Mayday agents.

    Transport concerns (model calls, verdict emission, HTTP governance
    requests) live here.  Judgment concerns (prompt construction, response
    parsing, result application) are abstract and implemented by subclasses.
    """

    # Subclasses MUST declare these class-level attributes.
    role: AgentRole
    default_timeout: int = 30
    # Pydantic response model for the structured call (P3-E.2). When set,
    # ``execute`` routes through ``_call_model_structured`` (Instructor +
    # validation retry + OTel cost event) rather than the raw text path.
    response_model: type | None = None

    # ------------------------------------------------------------------ #
    # Construction                                                         #
    # ------------------------------------------------------------------ #

    def __init__(
        self,
        model: str,
        max_tokens: int,
        verdict_store: Any | None = None,
        config: dict | None = None,
        timeout: int | None = None,
        decision_store: Any | None = None,
        *,
        client: Any | None = None,         # P3-E.1 worker mode: CoreAPIClient
        deployment_id: str | None = None,  # P3-E.1 worker mode
    ) -> None:
        self._model = model
        self._max_tokens = max_tokens
        self._verdict_store = verdict_store
        self._config = config if config is not None else {}
        self._timeout = timeout if timeout is not None else self.default_timeout
        self._decision_store = decision_store
        self._client = client
        self._deployment_id = deployment_id
        if self._client is None and self._verdict_store is None:
            raise ValueError(
                f"{type(self).__name__}: must configure exactly one of "
                "client (worker mode) or verdict_store (legacy CLI mode)"
            )

    # ------------------------------------------------------------------ #
    # Transport: model                                                     #
    # ------------------------------------------------------------------ #

    async def _call_model(self, system_prompt: str, user_prompt: str) -> str:
        """Call the LLM via the shared nthlayer-common wrapper.

        Uses asyncio.to_thread for the sync httpx call, wrapped in
        asyncio.wait_for for timeout enforcement.
        """
        from nthlayer_common.llm import llm_call

        result = await asyncio.wait_for(
            asyncio.to_thread(
                llm_call,
                system=system_prompt,
                user=user_prompt,
                model=self._model,
                max_tokens=self._max_tokens,
                timeout=self._timeout,
            ),
            timeout=self._timeout,
        )
        return result.text

    async def _call_model_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        response_model: type,
        max_retries: int = 3,
    ) -> str:
        """Call the LLM via Instructor (P3-E.2) and return validated JSON.

        Uses ``structured_call_with_usage`` so we can emit an OTel
        ``nthlayer.llm.call`` event with token counts (cost
        accounting). Instructor's ``max_retries`` retries the LLM on
        validation failure — when the model returns malformed JSON or a
        type-mismatched payload, the wrapper resubmits before raising.

        Returns the validated model serialised to JSON, so subclasses'
        existing ``parse_response`` (which accepts a JSON string and
        produces a dataclass result) can be reused without rewrite.
        """
        provider = provider_for_model(self._model)
        caller = f"respond.{self.role.value}"
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    structured_call_with_usage,
                    system=system_prompt,
                    user=user_prompt,
                    response_model=response_model,
                    model=self._model,
                    max_tokens=self._max_tokens,
                    timeout=self._timeout,
                    max_retries=max_retries,
                ),
                timeout=self._timeout,
            )
        except Exception as exc:
            # Cost-accounting parity with the success path: failed
            # structured calls (network error, exhausted Instructor
            # retries, timeout) still emit an OTel event so the
            # operator-facing telemetry shows the attempt.
            emit_llm_event(
                model=self._model,
                provider=provider,
                caller=caller,
                success=False,
                error=type(exc).__name__,
            )
            raise
        emit_llm_event(
            model=self._model,
            provider=provider,
            caller=caller,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            success=True,
        )
        return result.data.model_dump_json()

    # ------------------------------------------------------------------ #
    # Transport: verdict emission                                          #
    # ------------------------------------------------------------------ #

    async def _emit_verdict(self, *args: Any, **kwargs: Any) -> Verdict:
        """``_submit_verdict``, with its arguments, for a caller that does not
        need to know whether core already held the verdict."""
        verdict, _ = await self._submit_verdict(*args, **kwargs)
        return verdict

    async def _submit_verdict(
        self,
        context: IncidentContext,
        subject_summary: str,
        action: str,
        confidence: float,
        reasoning: str,
        tags: list[str] | None = None,
        dimensions: dict | None = None,
        metadata: dict | None = None,
    ) -> tuple[Verdict, Submission]:
        """Create, wire lineage, persist, and register a verdict.

        P3-E.1: async. Persists via either a CoreAPIClient (worker mode) or
        a local SQLiteVerdictStore (legacy CLI mode). Exactly one is configured
        at construction time. Lineage and parent_ids are wired before persist;
        escalation flag is captured at write-time on the IncidentContext.

        ``metadata`` is forwarded to ``verdict_create`` unchanged. Subclasses
        attach role-specific structured fields (e.g. RemediationAgent populates
        ``metadata.custom.proposed_action`` / ``target`` so downstream
        consumers like bench's brief can read structured remediation data
        without parsing free-form summary strings).
        """
        judgment: dict[str, Any] = {
            "action": action,
            "confidence": confidence,
            "reasoning": reasoning,
        }
        if tags is not None:
            judgment["tags"] = tags
        if dimensions is not None:
            judgment["dimensions"] = dimensions

        v = verdict_create(
            subject={
                "type": self.role.value,
                "ref": context.id,
                "summary": subject_summary,
                "service": context.service,
            },
            judgment=judgment,
            producer={"system": "nthlayer-respond", "model": self._model},
            metadata=metadata,
        )
        # Typed column for filtering (opensrm-saun.1.2). Matches subject.type
        # for respond agents — both are the role label, but verdict_type is
        # the queryable typed column whereas subject.type is a display field.
        v.verdict_type = self.role.value
        # The incident's service, on the top-level field core stores in its
        # service column and filters on [opensrm-dm33].
        v.service = context.service

        # Wire lineage (existing) + parent_ids (P3-E.1: cross-module ancestry)
        v.lineage.context = list(context.trigger_verdict_ids)
        if context.verdict_chain:
            v.lineage.parent = context.verdict_chain[-1]
            v.parent_ids = [context.verdict_chain[-1]]
        else:
            v.lineage.parent = None
            v.parent_ids = list(context.trigger_verdict_ids)

        # P3-E.1: capture-at-write-time escalation flag. Set on the in-memory
        # context regardless of whether the verdict reaches core — the agent's
        # judgment to escalate is local state and must drive the gate even if
        # the persistence layer is degraded. Operators can correlate via the
        # respond_verdict_submit_failed log + errors_total metric.
        if not isinstance(self._config, dict):
            raise RuntimeError(
                f"{type(self).__name__}: agent config must be a dict, got {type(self._config).__name__}"
            )
        threshold = self._config.get("escalation_threshold", 0.0)
        if (
            v.judgment.action == "escalate"
            and v.judgment.confidence < threshold
        ):
            context.metadata["escalation_pending"] = True

        # Persist via configured backend (exactly one is set; checked at __init__).
        if self._client is not None:
            # The last completed step, as communication runs in two steps. The
            # action, as a degraded verdict may follow the same step's normal
            # one [opensrm-vsgd].
            v.id = derived_id("vrd", context.id, self.role.value,
                              str(context.last_completed_step_index), action)
            sent = await self._send(context, v)
        else:
            self._verdict_store.put(v)
            sent = Submission.STORED
            context.verdict_chain.append(v.id)

        return v, sent

    async def _send(self, context: IncidentContext, verdict: Verdict) -> Submission:
        """Submit to core, and add to the chain what core holds: a verdict it
        does not hold must not become the next one's parent. The verdict is kept
        for the step from before it is sent, as the step timeout may end the wait
        for core's answer. One core refuses is dropped."""
        context.metadata.setdefault(STEP_VERDICTS, {})[self.role.value] = to_dict(verdict)
        sent = await submit_verdict_to_core(
            self._client, verdict, deployment_id=self._deployment_id)
        if sent is Submission.REFUSED:
            del context.metadata[STEP_VERDICTS][self.role.value]
        # In the chain already when a step runs again.
        if sent.in_core and verdict.id not in context.verdict_chain:
            context.verdict_chain.append(verdict.id)
        return sent

    def _kept_verdict(self, context: IncidentContext) -> Verdict | None:
        """This agent's verdict in the current step, if it has answered."""
        kept = context.metadata.get(STEP_VERDICTS, {}).get(self.role.value)
        if kept is None:
            return None
        try:
            return from_dict(kept)
        except Exception:  # noqa: BLE001 - restored damaged: the agent answers again
            log.warning("kept_verdict_unreadable", role=self.role.value,
                        incident=context.id, exc_info=True)
            del context.metadata[STEP_VERDICTS][self.role.value]
            return None

    @staticmethod
    def _require_in_core(verdict: Verdict, sent: Submission) -> None:
        """Go on only from a verdict core holds."""
        if sent is Submission.FAILED:
            raise VerdictNotStored(verdict.id)
        if sent is Submission.REFUSED:
            raise VerdictRefused(f"core refused verdict {verdict.id}")

    async def _stored_result(self, verdict_id: str) -> Any:
        """The result in the verdict core kept for this step. Raises
        StoredVerdictUnreadable when core cannot be read: the step waits. Any
        other error, such as a verdict with no result, makes ``execute`` write
        a degraded verdict, so a person takes over."""
        try:
            read = await self._client.get_verdict(verdict_id)
        except httpx.HTTPError as exc:  # as in submit_verdict_to_core
            read = APIResult(ok=False, status_code=0, error=repr(exc))
        if not read.ok:
            errors_total.labels(component="respond", error_type="verdict_read").inc()
            raise StoredVerdictUnreadable(f"{verdict_id}: {read.status_code} {read.error}")
        try:
            stored = read.data["metadata"]["custom"]["result"]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"stored verdict {verdict_id} holds no result") from exc
        return result_from_dict(self.role, stored)

    def _write_decision_verdict(
        self,
        context: IncidentContext,
        verdict: Verdict,
        system_prompt: str,
        user_prompt: str,
        response_text: str,
    ) -> None:
        """Write a content-addressed Verdict record if decision_store is configured.

        The ``verdict`` parameter is an ``nthlayer_learn.models.Verdict`` (dataclass).
        Uses the shared ``write_decision_verdict`` helper for chain management and retry.
        """
        if self._decision_store is None:
            return
        from nthlayer_common.records.verdict_bridge import write_decision_verdict

        write_decision_verdict(
            self._decision_store,
            agent=self.role.value,
            incident_id=context.id,
            timestamp=verdict.timestamp,
            model=self._model,
            reasoning=getattr(verdict.judgment, "reasoning", "") or "",
            action={"action": getattr(verdict.judgment, "action", ""), "subject_type": getattr(verdict.subject, "type", "")},
            prompt_text=system_prompt + "\n" + user_prompt,
            response_text=response_text,
            summaries_technical=f"{self.role.value}: {(getattr(verdict.subject, 'summary', '') or '')[:250]}",
            summaries_plain=(getattr(verdict.subject, "summary", "") or "")[:280],
            summaries_executive=f"{self.role.value} verdict emitted",
        )

    def _build_service_context_prompt(self, context: IncidentContext) -> str:
        """Build a service context section for agent prompts from OpenSRM spec
        and evaluation verdict data. This gives agents the domain context they
        need to reason correctly about AI vs infrastructure failures."""
        meta = getattr(context, "metadata", {}) or {}
        svc_ctx = meta.get("service_context", {})
        if not svc_ctx:
            return ""

        lines = ["\nService context:"]
        service = svc_ctx.get("service", "unknown")
        svc_type = svc_ctx.get("service_type", "unknown")
        is_ai = svc_ctx.get("is_ai_gate", False)
        spec = svc_ctx.get("spec", {})
        ev = svc_ctx.get("evaluation", {})

        type_desc = "AI decision service" if is_ai else "traditional service"
        lines.append(f"- Service: {service}")
        lines.append(f"- Type: {svc_type} ({type_desc})")

        if spec.get("tier"):
            lines.append(f"- Tier: {spec['tier']}")
        if spec.get("team"):
            lines.append(f"- Team: {spec['team']}")

        # SLO breach details from evaluation verdict
        if ev.get("slo_name"):
            slo_name = ev["slo_name"]
            slo_type = ev.get("slo_type", "unknown")
            target = ev.get("target")
            current = ev.get("current_value")
            slo_desc = "measures decision quality, not infrastructure health" if slo_type == "judgment" else "measures infrastructure reliability"
            lines.append(f"- Breached SLO: {slo_name} ({slo_type.upper()} SLO — {slo_desc})")
            # No comparison sign: availability is higher-is-better and a
            # reversal rate lower-is-better, so "<" was wrong for one of them.
            if current is not None:
                suffix = f" (target: {target})" if target is not None else ""
                lines.append(f"- Current value: {current}{suffix}")
            if ev.get("status"):
                lines.append(f"- Status: {ev['status']}")

        # SLO definitions from spec
        slos = spec.get("slos", {})
        if slos:
            lines.append(f"- Declared SLOs: {', '.join(slos.keys())}")

        # Remediation guidance based on service type
        if is_ai:
            lines.append("- This is NOT an infrastructure issue. This is an AI model quality issue.")
            lines.append("- Appropriate remediation: model rollback, canary revert, autonomy reduction")
            lines.append("- Inappropriate remediation: scale_up, restart, increase resources")
        else:
            lines.append("- This is an infrastructure/availability issue.")
            lines.append("- Appropriate remediation: rollback, scale_up, restart, feature flag disable")

        return "\n".join(lines)

    def _prune_topology(self, topology: dict, relevant_services: list[str]) -> dict:
        """Prune topology to relevant services + 1 hop of dependencies.

        Reduces prompt token cost by excluding services not in the blast radius
        or its immediate neighbourhood.
        """
        if not topology or not relevant_services:
            return topology

        services = topology.get("services", [])
        if not services:
            return topology

        relevant = set(relevant_services)

        # Add 1 hop: dependencies and dependents of relevant services
        for svc in services:
            name = svc.get("name", "")
            if name in relevant:
                for dep in svc.get("dependencies", []):
                    dep_name = dep.get("name", dep) if isinstance(dep, dict) else dep
                    relevant.add(dep_name)

        pruned = [s for s in services if s.get("name", "") in relevant]
        return {**topology, "services": pruned}

    def _build_summary(self, context: IncidentContext, result) -> str:
        """Build summary strictly from the agent's actual LLM output.

        Every field must be traceable to the agent's response.
        No template-generated content that impersonates agent reasoning.
        """
        role = self.role.value
        reasoning = getattr(result, "reasoning", None) or ""

        if role == "triage":
            sev = getattr(result, "severity", None)
            blast = getattr(result, "blast_radius", None) or []
            team = getattr(result, "assigned_team", None)
            said = first_sentence(reasoning)
            if said:
                return f"SEV-{sev}: {said}"
            if sev is not None:
                parts = [f"SEV-{sev}"]
                if blast:
                    parts.append(f"{len(blast)} services in blast radius")
                if team:
                    parts.append(f"assigned to {team}")
                return " — ".join(parts)

        elif role == "investigation":
            rc = getattr(result, "root_cause", None)
            rc_conf = getattr(result, "root_cause_confidence", 0)
            if rc:
                return f"Root cause ({rc_conf:.0%} confidence): {rc[:90]}"
            hypotheses = getattr(result, "hypotheses", None) or []
            if hypotheses:
                h = hypotheses[0]
                desc = getattr(h, "description", str(h)) if hasattr(h, "description") else str(h)
                return f"Hypothesis: {desc[:90]}"

        elif role == "communication":
            updates = getattr(result, "updates_sent", None) or []
            if updates:
                u = updates[0]
                content = getattr(u, "content", "") if hasattr(u, "content") else str(u)
                channel = getattr(u, "channel", "") if hasattr(u, "channel") else ""
                return f"{'via ' + channel + ': ' if channel else ''}{content[:90]}"

        elif role == "remediation":
            action = getattr(result, "proposed_action", None)
            target = getattr(result, "target", None)
            if action and target:
                approval = getattr(result, "requires_human_approval", True)
                return f"{action} on {target}" + (" (requires approval)" if approval else "")
            if action:
                return f"Proposed: {action}"

        # If we got here, the agent-specific fields were empty.
        # Use first sentence of reasoning as last resort from actual output.
        if reasoning:
            return first_sentence(reasoning)[:90]

        # Genuinely empty — mark as unparseable
        log.warning("agent_summary_empty", role=role, incident=context.id)
        return "Agent response produced no summary — see raw output"

    async def hand_over(self, context: IncidentContext, reason: str) -> Submission:
        """Write the verdict this agent still owes for a step that was cut off:
        its answer when it has given one, else a degraded one [opensrm-g8eaa]."""
        kept = self._kept_verdict(context)
        if kept is not None:
            sent = await self._send(context, kept)
            if sent is not Submission.REFUSED:
                return sent
        _, sent = await self._degraded_verdict(context, reason)
        return sent

    async def _degraded_verdict(
        self, context: IncidentContext, reason: str
    ) -> tuple[Verdict, Submission]:
        """Emit a degraded escalation verdict when the agent cannot produce a
        normal judgment (e.g. model timeout, API error)."""
        summary = self._build_degraded_summary(context)
        return await self._submit_verdict(
            context,
            subject_summary=summary,
            action="escalate",
            confidence=0.0,
            reasoning=f"Agent operating in degraded mode: {reason}",
            tags=["degraded", "human-takeover-required"],
            metadata=self._build_degraded_metadata(),
        )

    def _build_metadata(self, result: Any) -> dict | None:
        """Hook: subclass returns structured metadata for the normal-path verdict.

        Default returns None (no metadata attached). RemediationAgent overrides
        to attach proposed_action/target so downstream consumers (bench brief,
        post-incident review) can read structured fields without parsing
        free-form summary strings. Subclasses narrow ``result`` to their own
        result type (e.g. ``RemediationResult``).
        """
        return None

    def _build_degraded_metadata(self) -> dict | None:
        """Hook: subclass returns structured metadata for the degraded-path verdict.

        RemediationAgent overrides to attach proposed_action=None / target=None
        so the field is explicitly absent — distinguishable by downstream
        consumers from a non-remediation verdict (where the metadata key
        is simply missing).
        """
        return None

    def _build_degraded_summary(self, context: IncidentContext) -> str:
        """Build an informative degraded summary using available context data."""
        role = self.role.value
        meta = getattr(context, "metadata", {}) or {}
        blast = meta.get("blast_radius") or []
        root_causes = meta.get("root_causes", [])
        severity = meta.get("severity", "?")
        incident_id = getattr(context, "id", "unknown")
        rc_service = root_causes[0].get("service", "unknown") if root_causes else "unknown"
        rc_type = root_causes[0].get("type", "unknown") if root_causes else "unknown"
        # Also try SLO info from the trigger verdicts
        slo_info = ""
        if rc_service != "unknown" and rc_type != "unknown":
            slo_info = f"{rc_service} {rc_type}"

        if role == "triage":
            slo_info = f"{rc_service} {rc_type}" if rc_service != "unknown" else "incident"
            return f"DEGRADED: SEV-{severity} — {slo_info}, {len(blast)} services in blast radius"
        elif role == "investigation":
            return f"DEGRADED: Manual investigation required — root cause from correlation: {rc_service} ({rc_type})"
        elif role == "communication":
            return f"DEGRADED: Draft status update required for {incident_id}"
        elif role == "remediation":
            return "DEGRADED: Manual remediation required — see correlation verdict for recommended actions"
        return f"DEGRADED: {role} — manual assessment required"

    # ------------------------------------------------------------------ #
    # Governance                                                           #
    # ------------------------------------------------------------------ #

    def _autonomy_reduction_not_applied(
        self,
        agent_name: str,
        reason: str,
        context: IncidentContext,
    ) -> None:
        """Record that a reduction of ``agent_name``'s autonomy was called for
        and not carried out.

        Respond has no way to reduce an agent's autonomy: the Arbiter route it
        used to POST to (``/api/v1/governance/reduce``) is retired and
        nthlayer-core serves no replacement [opensrm-5d71]. The call sites
        keep their conditions and report here, so the gap shows in the log
        rather than as three failed requests.
        """
        log.warning(
            "autonomy_reduction_not_applied",
            agent=agent_name,
            reason=reason,
            incident_id=context.id,
            requested_by=self.role.value,
        )

    # ------------------------------------------------------------------ #
    # Utility                                                              #
    # ------------------------------------------------------------------ #

    def _parse_json(self, response: str) -> dict:
        """Extract and parse JSON from a model response.

        Handles:
        - Clean JSON strings
        - Markdown fenced blocks (```json ... ```)
        - Preamble text before the first ``{``
        """
        text = response.strip()

        # Strip markdown fences
        fenced = re.sub(r"^```(?:json)?\s*", "", text)
        fenced = re.sub(r"\s*```$", "", fenced).strip()

        # Find a valid JSON object by matching braces
        brace_index = fenced.find("{")
        if brace_index == -1:
            raise ValueError(f"No JSON object found in response: {response!r}")

        # Try progressively from each '{' to find valid JSON
        for start in range(brace_index, len(fenced)):
            if fenced[start] != "{":
                continue
            depth = 0
            for end in range(start, len(fenced)):
                if fenced[end] == "{":
                    depth += 1
                elif fenced[end] == "}":
                    depth -= 1
                if depth == 0:
                    try:
                        return json.loads(fenced[start:end + 1])
                    except json.JSONDecodeError:
                        break  # try next '{'
                    break

        raise ValueError(f"Failed to parse JSON from response: {response!r}")

    # ------------------------------------------------------------------ #
    # Template method                                                      #
    # ------------------------------------------------------------------ #

    async def execute(self, context: IncidentContext) -> IncidentContext:
        """Run the agent against the given incident context.

        Template method — orchestrates the call sequence; subclasses
        provide judgment via build_prompt / parse_response / _apply_result.

        An agent that has answered in this step sends its answer again, which
        core takes once, and the model is not asked.
        Raises StepMustWait when the step has to run again, and VerdictRefused
        when core takes neither this agent's answer nor its degraded verdict.
        """
        kept = self._kept_verdict(context)
        if kept is not None:
            return await self._resend(context, kept)
        try:
            system, user = self.build_prompt(context)
            if self.response_model is not None:
                response = await self._call_model_structured(
                    system, user, self.response_model
                )
            else:
                response = await self._call_model(system, user)
            body_preview = response if len(response) <= 800 else response[:800].rsplit(" ", 1)[0] + "..."
            log.info("agent_response", role=self.role.value,
                     response_length=len(response), body=body_preview)
            result = self.parse_response(response, context)
            confidence = getattr(result, "root_cause_confidence", None) or getattr(result, "confidence", None) or 0.0
            summary = self._build_summary(context, result)
            custom = (self._build_metadata(result) or {}).get("custom", {})
            verdict, sent = await self._submit_verdict(
                context,
                subject_summary=summary,
                action="flag",
                confidence=confidence,
                reasoning=getattr(result, "reasoning", ""),
                metadata={"custom": {**custom, "result": dataclasses.asdict(result)}},
            )
            self._require_in_core(verdict, sent)
            if sent is Submission.ALREADY_STORED:
                result = await self._stored_result(verdict.id)
            context = self._apply_result(context, result)
            self._write_decision_verdict(context, verdict, system, user, response)
            await self._notify_slack(context, verdict, sent)
            context = await self._post_execute(context, result)
        except StepMustWait:
            raise
        except Exception as exc:  # noqa: BLE001
            await self._degrade(context, exc)
        return context

    async def _degrade(self, context: IncidentContext, exc: Exception) -> None:
        """Leave the step to a person."""
        log.warning("agent_execute_failed", role=self.role.value, error=str(exc), exc_info=exc)
        self._require_in_core(*await self._degraded_verdict(context, str(exc)))

    async def _resend(self, context: IncidentContext, verdict: Verdict) -> IncidentContext:
        """Send again the answer kept for this step, and go on from it as
        ``execute`` does. Only a worker with a client keeps a verdict, and it
        has no local store: the decision record that needs one has no place
        here."""
        try:
            sent = await self._send(context, verdict)
            self._require_in_core(verdict, sent)
            if verdict.judgment.action == "escalate":  # degraded: no answer to go on from
                return context
            if sent is Submission.ALREADY_STORED:
                result = await self._stored_result(verdict.id)
            else:
                result = result_from_dict(self.role, verdict.metadata.custom["result"])
            context = self._apply_result(context, result)
            await self._notify_slack(context, verdict, sent)
            return await self._post_execute(context, result)
        except StepMustWait:
            raise
        except Exception as exc:  # noqa: BLE001
            await self._degrade(context, exc)
        return context

    async def _post_execute(
        self, context: IncidentContext, result: Any
    ) -> IncidentContext:
        """Hook called after a successful execute cycle. No-op by default."""
        return context

    async def _notify_slack(
        self, context: IncidentContext, verdict: Verdict, sent: Submission
    ) -> None:
        """Tell Slack of this agent's verdict, once, when SLACK_WEBHOOK_URL is
        set and the agent is one that tells (``NOTICES``). Nothing that goes
        wrong here stops the incident."""
        if sent is not Submission.STORED:  # another run's verdict, and its to tell
            return
        builder = NOTICES.get(self.role.value)
        if builder is None or not os.environ.get("SLACK_WEBHOOK_URL"):
            return
        told = context.metadata.get(SLACK_TOLD)
        if not isinstance(told, list):  # none yet, or damaged in the saved state
            told = context.metadata[SLACK_TOLD] = []
        if verdict.id in told:
            return
        # Before the send: the step timeout may end it, and the step then runs again.
        told.append(verdict.id)
        try:
            async with asyncio.timeout(SLACK_SEND_SECONDS):
                await send_slack_notification(
                    verdict, builder,
                    verdict_store=self._verdict_store,
                    trigger_verdict_ids=context.trigger_verdict_ids,
                )
        except TimeoutError:
            log.warning("slack_notification_timed_out", role=self.role.value,
                        incident=context.id, verdict_id=verdict.id, seconds=SLACK_SEND_SECONDS)
        except asyncio.CancelledError:  # the step's time ran out, or the worker stops
            log.warning("slack_notification_cut_off", role=self.role.value,
                        incident=context.id, verdict_id=verdict.id)
            raise
        except Exception as exc:  # noqa: BLE001
            # No traceback: structlog prints its locals, and the webhook's URL, a
            # secret, is one of them.
            log.warning("slack_notification_failed", role=self.role.value,
                        incident=context.id, verdict_id=verdict.id, error=type(exc).__name__)

    # ------------------------------------------------------------------ #
    # Abstract judgment interface                                          #
    # ------------------------------------------------------------------ #

    @abstractmethod
    def build_prompt(self, context: IncidentContext) -> tuple[str, str]:
        """Return (system_prompt, user_prompt) for this agent's judgment."""

    @abstractmethod
    def parse_response(self, response: str, context: IncidentContext) -> Any:
        """Parse the model's text response into a typed result object."""

    @abstractmethod
    def _apply_result(
        self, context: IncidentContext, result: Any
    ) -> IncidentContext:
        """Write the parsed result into the shared incident context."""
