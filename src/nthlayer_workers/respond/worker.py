"""RespondModule — worker module driving incident response (P3-E.1).

Reads correlation_snapshot assessments (primary) and quality_breach verdicts
(fallback) from core's change feed. Opens incidents, runs the agent
pipeline via Coordinator, submits verdicts back to core, persists incident
state to component_state for crash recovery.

The worker is the sole owner of in-memory incident state. Agents and the
coordinator have NO back-reference to the worker — `self._incidents` is
mutated only by `_drive_active_incidents` after `coordinator.run(context)`
completes for each incident, and by `_ingest_triggers` before the drive phase.
"""
from __future__ import annotations

import math
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypedDict

import structlog
from nthlayer_common.api_client import APIResult, CoreAPIClient

from nthlayer_workers.change_feed import (
    APPROVAL,
    CORRELATION_SNAPSHOT,
    LATE_SECONDS,
    QUALITY_BREACH,
    ChangeFeed,
    earlier,
    instant,
)
from nthlayer_workers.derived_ids import derived_id
from nthlayer_workers.respond import measure_verdict
from nthlayer_workers.respond.approval import (
    Decision,
    DecisionRead,
    is_remediation,
    read_decision,
)
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.context_store import (
    incident_context_from_dict,
    incident_context_to_dict,
)
from nthlayer_workers.respond.coordinator import HANDOVER_PENDING, Coordinator, mark_failed
from nthlayer_workers.respond.types import (
    TERMINAL_STATES,
    AgentRole,
    IncidentContext,
    IncidentState,
)
from nthlayer_workers.respond.verdict_submission import STEP_VERDICTS, Submission
from nthlayer_workers.respond.worker_helpers import (
    open_from_breach,
    open_from_snapshot,
)

if TYPE_CHECKING:
    from nthlayer_workers.respond.safe_actions.registry import SafeActionRegistry

logger = structlog.get_logger(__name__)


# IncidentContext.metadata key: how the incident's case was settled once the
# incident resolved, so that it is settled once.
CASE_RESOLUTION = "case_resolution"
CASE_RESOLVED = "resolved"
CASE_ALREADY_RESOLVED = "already_resolved"
CASE_NO_CASE = "no_case"
CASE_NO_VERDICT = "no_verdict"
# IncidentContext.metadata key: the case of an incident whose snapshot had no
# breach verdict to anchor on, waiting for respond's first verdict
# {"service", "environment", "briefing"} [opensrm-czlx]. See
# docs/superpowers/decisions/eager-case-creation.md, "Addendum 2026-12-16".
CASE_PENDING = "case_pending"


class _PendingCase(TypedDict):
    """What ``metadata[CASE_PENDING]`` holds: the case's fields known at
    ingest, kept until there is a verdict to anchor it on."""

    service: str
    environment: str
    briefing: str


def _create_retryable(status_code: int | None) -> bool:
    """True if a refused ``POST /cases`` may succeed when tried again: no
    answer, a timeout, rate limiting or a server error. Any other 4xx refuses
    the case itself, every time."""
    return not status_code or status_code in (408, 429) or status_code >= 500
# Core's answers to PUT /cases/{id}/resolve that settle the matter. Any
# other status (another 4xx, a 5xx) or no answer at all is tried again.
_CASE_RESOLUTION_BY_STATUS = {
    200: CASE_RESOLVED,
    409: CASE_ALREADY_RESOLVED,
    404: CASE_NO_CASE,
}


# IncidentContext.metadata keys for the approval path [opensrm-zcup].
# APPROVAL_EXECUTION: the approved action's run, {"state", "approval_id",
# "approved_by", "action", "target", "started_at", "detail", "outcome"}.
# "started" is written to core BEFORE the handler is called; restored with no
# result, it means the run may have happened, and it is never repeated.
APPROVAL_EXECUTION = "approval_execution"
EXECUTION_STARTED = "started"
EXECUTION_SUCCEEDED = "succeeded"
EXECUTION_FAILED = "failed"
EXECUTION_INTERRUPTED = "interrupted"
# The call succeeded but its verify check did not pass (failed, could not
# run, returned no data, or there is none): the action ran, and is not
# counted as done [opensrm-7vt9, actuation decision rule 2].
EXECUTION_UNVERIFIED = "unverified"
# APPROVAL_DECISION: how a waiting incident left AWAITING_APPROVAL without a
# successful run, {"decision", "reason", ...}.
APPROVAL_DECISION = "approval_decision"
# The approval seen while RESPOND_APPROVED_ACTIONS was off, logged once.
APPROVAL_SEEN_DISABLED = "approval_seen_while_disabled"
# The unstamped approval ids last logged, so each set is logged once.
APPROVAL_UNSTAMPED_SEEN = "approval_unstamped_seen"
# The remediation verdict's outcome after a successful run, written through
# POST /verdicts/{id}/outcome: written, pending (try again next cycle),
# target_missing (core no longer holds the verdict), or not_open (below).
OUTCOME_WRITTEN = "written"
OUTCOME_PENDING = "pending"
OUTCOME_TARGET_MISSING = "target_missing"
# Not written: the remediation verdict was overridden while the action ran.
OUTCOME_REJECTED_DURING_RUN = "rejected_during_run"
# Not written: another outcome is already in effect (core's 422
# outcome_not_open), so this one could not replace it [opensrm-7rrt].
OUTCOME_NOT_OPEN = "not_open"

# How many triggers of pruned incidents are kept, the newest [opensrm-9rij].
# Only a snapshot sent later than terminal_retention_seconds after its breach
# needs them, so this bounds the saved state, not what normally happens.
PRUNED_TRIGGERS_KEPT = 1000

# Operator switch for running approved actions, read once at construction.
# Default off: an approved proposal then waits, as it did before.
APPROVED_ACTIONS_ENV = "RESPOND_APPROVED_ACTIONS"


# What an escalation's verdict says happened to the action, by reason.
# Any reason not listed escalated before the handler was called.
_ESCALATION_SUMMARY = {
    "execution_failed": "approved action failed",
    "verification_failed": "approved action ran, not verified",
    "execution_interrupted": "approved action may have run",
    "rejected_during_run": "approved action ran, then was rejected",
}


def _escalation_summary(reason: str, action: str | None, target: str | None) -> str:
    """The escalation verdict's one-line summary."""
    if reason.startswith("remediation_outcome_"):
        what = "remediation settled outside the approval path"
    else:
        what = _ESCALATION_SUMMARY.get(reason, "approved action not run")
    subject = f": {action} on {target}" if action and target else ""
    return f"{what} ({reason}){subject}"


def _env_flag(name: str) -> bool:
    """On only for an explicit 1/true/yes/on."""
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _cooldowns_from_state(raw: Any) -> dict[str, dict[str, float]]:
    """The persisted cooldown map, keeping only well-formed entries."""
    cooldowns: dict[str, dict[str, float]] = {}
    if not isinstance(raw, dict):
        return cooldowns
    for name, targets in raw.items():
        if not isinstance(name, str) or not isinstance(targets, dict):
            continue
        for target, stamp in targets.items():
            if (
                isinstance(target, str)
                and isinstance(stamp, (int, float))
                and not isinstance(stamp, bool)
                and math.isfinite(stamp)
            ):
                cooldowns.setdefault(name, {})[target] = float(stamp)
    return cooldowns


def _outcome_write_pending(context: IncidentContext) -> bool:
    """A successful run whose outcome has not reached core yet. Kept past
    terminal retention, or the retry would be pruned with it."""
    execution = context.metadata.get(APPROVAL_EXECUTION)
    return (
        isinstance(execution, dict)
        and execution.get("state") == EXECUTION_SUCCEEDED
        and execution.get("outcome") == OUTCOME_PENDING
    )


def _case_id(context: IncidentContext) -> str:
    """The id of the case respond opens for an incident."""
    return f"case-{context.id}"


def _is_terminal_and_aged(context: IncidentContext, retention_seconds: float) -> bool:
    """True if context is in a terminal state AND older than retention window.

    Terminal states (RESOLVED/ESCALATED/FAILED) are kept for retention_seconds
    so operators can inspect closed incidents; older terminal incidents are
    pruned from memory at the end of the next cycle and from get_state().
    """
    if context.state not in TERMINAL_STATES:
        return False
    try:
        # updated_at is ISO 8601 (set by coordinator and ingest paths)
        updated = datetime.fromisoformat(context.updated_at.replace("Z", "+00:00"))
        if updated.tzinfo is None:
            # Naive datetime — treat as UTC for the subtraction. Without this
            # the next line raises TypeError ("can't subtract offset-naive
            # and offset-aware datetimes"), which would block every save.
            updated = updated.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - updated).total_seconds()
    except (ValueError, AttributeError, TypeError) as exc:
        # Malformed timestamp → treat as not-aged so we don't drop accidentally.
        # Debug-level so it's invisible until needed for diagnosis.
        logger.debug(
            "respond_terminal_age_check_skipped_malformed_timestamp",
            updated_at=context.updated_at,
            error=str(exc),
        )
        return False
    return age >= retention_seconds


class _NoopContextStore:
    """Satisfies the coordinator's context_store interface without persisting.

    Worker mode owns persistence at the cycle boundary, not per-step. The
    coordinator's existing save(context) calls become no-ops here. Reads
    are NEVER expected in worker mode — the worker holds the live
    IncidentContext in self._incidents — so load() and list_active() raise
    loudly rather than returning silent-wrong-answer values like None or [].
    Loud failure on misuse beats invisible bugs.
    """
    def save(self, context: IncidentContext) -> None:
        pass

    def load(self, incident_id: str) -> IncidentContext | None:
        raise NotImplementedError(
            "worker mode reads from RespondModule._incidents directly, not context_store"
        )

    def list_active(self) -> list[str]:
        raise NotImplementedError(
            "worker mode reads from RespondModule._incidents directly, not context_store"
        )

    def list_all(self, limit: int = 50) -> list[IncidentContext]:
        raise NotImplementedError(
            "worker mode reads from RespondModule._incidents directly, not context_store"
        )

    def get_metadata(self, key: str) -> str | None:
        raise NotImplementedError("worker mode does not use context_store metadata")

    def set_metadata(self, key: str, value: str) -> None:
        raise NotImplementedError("worker mode does not use context_store metadata")

    def close(self) -> None:
        pass


@dataclass
class RespondModule:
    """Respond worker module — drives incidents from triggers read from core.

    Reads correlation_snapshot assessments (primary) and quality_breach verdicts
    (fallback) from core, opens incident contexts, runs the agent pipeline,
    submits verdicts back to core, persists incident state to component_state.

    One instance runs at a time: the runner holds the module's lease in core
    [opensrm-6aww]. This class takes no lease on incidents, so do not drive two
    of them against one core outside the runner: each would repeat the other's
    work (under the same ids [opensrm-vsgd]) and overwrite its saved state.
    """
    client: CoreAPIClient
    config: RespondConfig
    deployment_id: str | None = None
    # Whether this process still has the module to itself; the runner sets it
    # (WorkerModule). None outside a runner.
    confirm_lease: Callable[[], Awaitable[bool]] | None = None

    # In-memory mirrors of component_state, restored on restore_state()
    _feed: ChangeFeed = field(init=False)
    # Breaches read that no snapshot has named yet, by id: each opens an
    # incident of its own once it is old enough (_ingest_orphan_breaches).
    _breaches_waiting: dict[str, dict] = field(default_factory=dict)
    _incidents: dict[str, IncidentContext] = field(default_factory=dict)
    # The triggers of incidents no longer kept, oldest first, so that these
    # breaches open nothing again and lend no id to another incident.
    _pruned_triggers: list[str] = field(default_factory=list)

    # Lazy: agents and coordinator constructed on first drive cycle. Tests
    # may pre-set these via _agents/_coordinator to inject mocks.
    _agents: dict | None = None
    _coordinator: Coordinator | None = None

    # Run approved actions (RESPOND_APPROVED_ACTIONS, default off).
    execute_approved_actions: bool = field(
        default_factory=lambda: _env_flag(APPROVED_ACTIONS_ENV)
    )
    # Safe-action cooldowns, {action: {target: epoch seconds}}, persisted in
    # component_state. The registry is built lazily over this same dict.
    _cooldowns: dict[str, dict[str, float]] = field(default_factory=dict)
    _registry: SafeActionRegistry | None = None

    def __post_init__(self) -> None:
        self._feed = ChangeFeed(self.client, (QUALITY_BREACH, CORRELATION_SNAPSHOT),
                                module=self.name)

    @property
    def name(self) -> str:
        # Single-module form for v1.5. If the spec's planned split into
        # RespondTriggerModule (fast trigger detection) and RespondPipelineModule
        # (slow pipeline drive) is implemented, rename to "respond.pipeline" to
        # match the observe.{collect,drift,topology} / correlate.{session,topology,
        # contract} naming convention used elsewhere in workers.
        return "respond"

    async def restore_state(self, state: dict | None) -> None:
        """Reload the feed's position and active incidents from component_state."""
        if state is None:
            return
        if "feed" in state:
            self._feed.restore(state["feed"])
        else:
            self._start_from_cursors(state.get("cursors") or {})
        self._breaches_waiting = {
            breach_id: breach
            for breach_id, breach in (state.get("breaches_waiting") or {}).items()
            if isinstance(breach, dict)
        }
        pruned = state.get("pruned_triggers")
        self._pruned_triggers = (
            [t for t in pruned if isinstance(t, str)] if isinstance(pruned, list) else [])
        # In place: a registry built before restore holds this dict.
        self._cooldowns.clear()
        self._cooldowns.update(_cooldowns_from_state(state.get("cooldowns")))
        for incident_id, raw in (state.get("incidents") or {}).items():
            try:
                context = incident_context_from_dict(raw)
            except (KeyError, ValueError, TypeError):
                logger.warning(
                    "respond_state_restore_skipped_corrupt_incident",
                    incident_id=incident_id,
                )
                continue
            if not isinstance(context.metadata.get(STEP_VERDICTS, {}), dict):
                logger.warning("respond_step_verdicts_unreadable", incident_id=incident_id)
                del context.metadata[STEP_VERDICTS]  # the step's agents answer again
            self._incidents[incident_id] = context

    def _start_from_cursors(self, cursors: dict) -> None:
        """Take up the timestamp cursors saved before 9.1."""
        self._feed.start_from(CORRELATION_SNAPSHOT, cursors.get("snapshot_after"))
        breach_after = cursors.get("breach_after")
        # From 8.1 that is the latest breach read, and the ids of those up to
        # LATE_SECONDS before it are kept, since one may land among them late.
        known = cursors.get("breaches_read")
        if known and (latest := instant(breach_after)) is not None:
            breach_after = earlier(latest, seconds=LATE_SECONDS).isoformat()
        self._feed.start_from(QUALITY_BREACH, breach_after, known)

    async def wait_for_change(self) -> None:
        """Return when core has a new snapshot or approval to act on
        (WorkerModule). The feed is not read for approvals, but it passes their
        rows, as verdicts."""
        await self._feed.wait({CORRELATION_SNAPSHOT, APPROVAL})

    async def process_cycle(self) -> None:
        """One cycle: detect new triggers → drive active incidents → hand over
        those that failed → create the cases that waited for a first verdict →
        settle approvals → resolve the cases of incidents that have resolved.

        State is persisted by the runner via get_state() after this returns.
        """
        await self._ingest_triggers()
        await self._drive_active_incidents()
        await self._hand_over_failed_incidents()
        await self._create_pending_cases()
        await self._settle_approvals()
        await self._resolve_cases_of_resolved_incidents()
        self._prune_terminal_incidents()

    # ------------------------------------------------------------------ #
    # Pipeline drive                                                        #
    # ------------------------------------------------------------------ #

    def _ensure_coordinator(self) -> Coordinator:
        """Lazily construct agents + coordinator on first drive cycle."""
        if self._coordinator is not None:
            return self._coordinator

        self._coordinator = Coordinator(
            agents=self._ensure_agents(),
            context_store=_NoopContextStore(),
            verdict_store=None,  # worker mode: agents submit via CoreAPIClient
            config=self.config,
            safe_action_registry=None,  # P3-E.3
            escalation_runner=None,     # P3-E.5
        )
        return self._coordinator

    def _ensure_agents(self) -> dict:
        if self._agents is None:
            self._agents = self._build_agents()
        return self._agents

    def _build_agents(self) -> dict:
        """Construct the agent stack with worker-mode (client-based) plumbing."""
        # Local imports to avoid pulling agent modules at import time of
        # respond.worker (keeps test collection fast and avoids prompt-file
        # FileNotFoundError on environments where prompts aren't bundled).
        from nthlayer_workers.respond.agents.communication import CommunicationAgent
        from nthlayer_workers.respond.agents.investigation import InvestigationAgent
        from nthlayer_workers.respond.agents.remediation import RemediationAgent
        from nthlayer_workers.respond.agents.triage import TriageAgent

        agent_config = {
            "root_cause_threshold": self.config.root_cause_threshold,
            "escalation_threshold": self.config.escalation_threshold,
        }
        kwargs = {
            "client": self.client,
            "deployment_id": self.deployment_id,
        }
        return {
            AgentRole.TRIAGE: TriageAgent(
                self.config.model, self.config.max_tokens, None, agent_config,
                timeout=self.config.triage_timeout, **kwargs,
            ),
            AgentRole.INVESTIGATION: InvestigationAgent(
                self.config.model, self.config.max_tokens, None, agent_config,
                timeout=self.config.investigation_timeout, **kwargs,
            ),
            AgentRole.COMMUNICATION: CommunicationAgent(
                self.config.model, self.config.max_tokens, None, agent_config,
                timeout=self.config.communication_timeout, **kwargs,
            ),
            AgentRole.REMEDIATION: RemediationAgent(
                self.config.model, self.config.max_tokens, None, agent_config,
                timeout=self.config.remediation_timeout,
                # Deliberately None, even with RESPOND_APPROVED_ACTIONS on:
                # with no registry the agent forces requires_human_approval
                # and never runs an action itself, so in worker mode every
                # proposal waits for a person, requires_approval: false ones
                # included. Approved actions run in _settle_approvals, over
                # the worker's own registry [opensrm-zcup].
                safe_action_registry=None,
                **kwargs,
            ),
        }

    async def _drive_active_incidents(self) -> None:
        """Run each non-terminal, non-AWAITING_APPROVAL incident through the
        coordinator pipeline.

        AWAITING_APPROVAL incidents are skipped — coordinator's _run_pipeline
        also early-returns on that state, but skipping here avoids the call
        entirely. Resumption (poll for approval verdict) is P3-E.3.

        Incidents in TERMINAL_STATES are skipped: they need only the hand-over
        of a FAILED one (_hand_over_failed_incidents) and terminal retention
        pruning, at the end of process_cycle and in get_state().

        The drive stops at an incident that waits for core, since the next one
        would wait as long, and that incident goes last, so that one core never
        takes does not hold back the others.
        """
        # Snapshot the incident IDs to avoid mutation-during-iteration if
        # _ingest_triggers were ever extended to run concurrently with this.
        # Today the cycle is sequential, but the snapshot makes the invariant
        # explicit.
        incident_ids = list(self._incidents.keys())
        if not incident_ids:
            return

        coordinator = self._ensure_coordinator()
        for incident_id in incident_ids:
            context = self._incidents[incident_id]
            if context.state in TERMINAL_STATES:
                continue
            if context.state == IncidentState.AWAITING_APPROVAL:
                continue
            try:
                updated = await coordinator.run(context)
                self._incidents[incident_id] = updated
                if STEP_VERDICTS in updated.metadata and updated.state not in TERMINAL_STATES:
                    self._incidents[incident_id] = self._incidents.pop(incident_id)
                    return
            except Exception:  # noqa: BLE001
                logger.exception(
                    "respond_incident_drive_failed",
                    incident_id=incident_id,
                )
                # coordinator.run already catches inner exceptions and sets
                # FAILED. This catch is for unexpected escapes (e.g. errors
                # during coordinator construction). Mark FAILED so the
                # incident doesn't get retried indefinitely.
                mark_failed(context, "unrecoverable: coordinator.run escape")
                self._incidents[incident_id] = context

    async def _hand_over_failed_incidents(self) -> None:
        """Say in core which agents of each FAILED incident did not finish
        [opensrm-g8eaa].

        An agent that fails writes a degraded verdict, by which the Bench names
        it and asks a person to take over. One cut off by the step timeout, or
        by an error, may have none in core, and the Bench would wait for it for
        ever. So the verdict it owes is written here (``AgentBase.hand_over``),
        from what the coordinator left in ``metadata[HANDOVER_PENDING]``.

        What core does not take is tried again next cycle, for as long as the
        incident is kept: a core that is slow or down may be what failed the
        step. The sweep stops there, since the next call would wait as long,
        and that incident goes last, so that a verdict core refuses every time
        does not hold back the other incidents.
        """
        for incident_id, context in list(self._incidents.items()):
            if HANDOVER_PENDING not in context.metadata:
                continue
            if not await self._hand_over(context):
                self._incidents[incident_id] = self._incidents.pop(incident_id)
                return

    async def _hand_over(self, context: IncidentContext) -> bool:
        """Write the verdict each agent still pending owes. False when one is
        left: it stops at the first core could not take, and goes on past one
        that core refuses, which says nothing of the next."""
        pending = context.metadata[HANDOVER_PENDING]
        for role in list(pending):
            try:
                agent = self._ensure_agents()[AgentRole(role)]
                sent = await agent.hand_over(context, str(context.error))
            except Exception:  # noqa: BLE001 - the client can raise a transport error
                logger.exception("respond_handover_failed", incident_id=context.id, role=role)
                return False
            if sent is Submission.FAILED:
                return False
            if sent is Submission.REFUSED:
                continue
            pending.remove(role)
            logger.warning(
                "respond_agent_handed_over",
                incident_id=context.id, role=role, reason=context.error,
            )
        if pending:
            return False
        del context.metadata[HANDOVER_PENDING]
        context.metadata.pop(STEP_VERDICTS, None)
        return True

    # ------------------------------------------------------------------ #
    # Trigger ingestion                                                     #
    # ------------------------------------------------------------------ #

    async def _ingest_triggers(self) -> None:
        """Detect new triggers and open incidents.

        Primary path: correlation_snapshot assessments (situation-shaped).
        Fallback path: quality_breach verdicts older than
        ``fallback_threshold_seconds`` that no snapshot has named.
        """
        read = await self._feed.read()
        # Breaches first: a snapshot is stored after the breaches it names, so
        # each is read no later than its snapshot, which takes it off the list.
        for record_type, record in read:
            if record_type == QUALITY_BREACH:
                self._breaches_waiting[record["id"]] = record
        for record_type, record in read:
            if record_type == CORRELATION_SNAPSHOT:
                await self._ingest_snapshot(record)
        # With rows unread, a breach's snapshot may be among them.
        if self._feed.up_to_date:
            await self._ingest_orphan_breaches()
        self._feed.settle()

    async def _ingest_snapshot(self, snap: dict) -> None:
        """Primary trigger path: open an incident from a snapshot, unless its
        breaches all have one."""
        snap_id = snap["id"]
        triggered = self._incidents_triggered_from()
        try:
            breach_ids = set((snap.get("data") or {}).get("parent_ids") or [])
            for breach_id in breach_ids:
                self._breaches_waiting.pop(breach_id, None)
            if snap_id in triggered:
                return
            if breach_ids and breach_ids <= triggered:
                # The fallback opened these while correlate was still trying
                # to send the snapshot, or correlate sent it twice [opensrm-xko6].
                logger.info("respond_snapshot_already_covered", snap_id=snap_id)
                return
            await self._open_incident_from_snapshot(snap)
        except Exception:  # noqa: BLE001 - a malformed one must not cost the others
            logger.exception("respond_snapshot_open_failed", snap_id=snap_id)

    async def _ingest_orphan_breaches(self) -> None:
        """Fallback trigger path: open an incident from each waiting breach
        that is older than the threshold, oldest first.

        Logs the threshold value separately so the metadata.fallback_reason
        string stays stable if the threshold becomes operationally configurable.
        """
        cutoff = datetime.now(UTC) - timedelta(
            seconds=self.config.fallback_threshold_seconds
        )
        # One whose time does not parse has no age to wait for.
        stamps = {
            breach_id: instant(breach.get("created_at")) or cutoff
            for breach_id, breach in self._breaches_waiting.items()
        }
        due = sorted((at, breach_id) for breach_id, at in stamps.items() if at <= cutoff)
        for _, breach_id in due:
            breach = self._breaches_waiting.pop(breach_id)
            if breach_id in self._incidents_triggered_from():
                continue
            try:
                opened_id = await self._open_incident_from_breach(breach)
                logger.info(
                    "respond_fallback_trigger_used",
                    incident_id=opened_id,
                    breach_id=breach_id,
                    fallback_threshold_seconds=self.config.fallback_threshold_seconds,
                )
            except Exception:  # noqa: BLE001 - a bad record must not cost the others
                logger.exception("respond_breach_open_failed", breach_id=breach_id)

    def _incidents_triggered_from(self) -> set[str]:
        """Union of trigger_verdict_ids across the incidents kept, and those
        pruned (the newest PRUNED_TRIGGERS_KEPT).

        A trigger we've already opened an incident for must not produce
        another incident.
        """
        seen = set(self._pruned_triggers)
        for ctx in self._incidents.values():
            seen.update(ctx.trigger_verdict_ids)
        return seen

    # ------------------------------------------------------------------ #
    # Incident opening                                                      #
    # ------------------------------------------------------------------ #

    async def _open_incident_from_snapshot(self, snap: dict) -> str:
        """Open an incident from a correlation_snapshot assessment.

        Resolves real service tiers from manifests via the core API so the
        triage agent's severity derivation is grounded in declared tier rather
        than a hardcoded placeholder.
        """
        data = snap.get("data") or {}
        affected = data.get("affected_services") or [
            data.get("domain", {}).get("service") or "unknown"
        ]
        tiers = await self._resolve_tiers(affected)
        ctx = open_from_snapshot(
            snap, self.config, tiers=tiers, covered=self._incidents_triggered_from())
        self._incidents[ctx.id] = ctx

        service = ctx.service
        environment = data.get("domain", {}).get("environment") or "production"
        briefing = (
            data.get("nl_summary", {}).get("summary")
            if isinstance(data.get("nl_summary"), dict)
            else None
        ) or f"Correlation snapshot: {data.get('event_count', 0)} event(s) on {service}"
        # Eager case creation: anchor on the breach verdict id so bench's
        # lineage walk resolves. A snapshot with no parent_ids (an
        # infrastructure SLO breach: correlate sets them from QUALITY_SCORE
        # events only) has none, so its case waits for respond's first
        # verdict (_create_pending_cases), never the snapshot (an
        # assessment, not a verdict).
        # See docs/superpowers/decisions/eager-case-creation.md
        breach_ids = data.get("parent_ids") or []
        if not breach_ids:
            ctx.metadata[CASE_PENDING] = _PendingCase(
                service=service,
                environment=environment,
                briefing=briefing,
            )
            logger.info(
                "respond_case_create_deferred",
                incident_id=ctx.id,
                snapshot_id=snap.get("id"),
            )
            return ctx.id
        await self._create_case_for_incident(
            ctx,
            underlying_verdict=breach_ids[0],
            service=service,
            environment=environment,
            briefing=briefing,
        )
        return ctx.id

    async def _open_incident_from_breach(self, breach: dict) -> str:
        """Open an incident from a quality_breach verdict (fallback path)."""
        service = (
            breach.get("service")
            or (breach.get("subject") or {}).get("service")
            or "unknown"
        )
        tiers = await self._resolve_tiers([service])
        ctx = open_from_breach(breach, self.config, tiers=tiers)
        self._incidents[ctx.id] = ctx

        if not measure_verdict.is_to_dict_shape(breach):
            # A stored 4.x breach keeps its values in a top-level ``data``,
            # which respond no longer reads (the 4.x ``data`` read went under
            # opensrm-dcyy): its case opens with no severity and the generic
            # briefing below. Logged so the missing values are visible.
            logger.warning(
                "respond_breach_not_to_dict_shape",
                incident_id=ctx.id,
                breach_id=breach.get("id"),
            )

        # Fallback path: anchor directly on the breach verdict (no snapshot
        # exists when correlate is degraded).
        # See docs/superpowers/decisions/eager-case-creation.md
        breach_data = measure_verdict.payload(breach)
        # The briefing is the breach's own one-line summary, composed from its
        # values when it has none; richer content lands once the triage
        # verdict completes and the bench brief logic walks descendants.
        line = measure_verdict.summary(breach)
        if line is not None:
            briefing = line
        elif "threshold_key" in breach_data:
            # A judgment-threshold breach (opensrm-g32d) has no SLO, target or
            # current value.
            briefing = (
                f"{breach_data.get('threshold_type', 'unknown')} threshold breach on {service}"
            )
        else:
            briefing = (
                f"{breach_data.get('slo_name', 'unknown')} breach on {service}: "
                f"{breach_data.get('current_value', '?')} vs target "
                f"{breach_data.get('target', '?')}"
            )
        await self._create_case_for_incident(
            ctx,
            underlying_verdict=breach["id"],
            service=service,
            environment="production",
            briefing=briefing,
        )
        return ctx.id

    async def _create_case_for_incident(
        self,
        ctx: IncidentContext,
        *,
        underlying_verdict: str,
        service: str,
        environment: str,
        briefing: str,
    ) -> APIResult:
        """POST an incident's case to core.

        Design choice — eager (not lazy): cases are created as soon as
        respond knows about an incident, not after triage produces a
        verdict. The one exception is an incident with no breach verdict to
        anchor on: its case waits for respond's first verdict
        (``metadata[CASE_PENDING]``, ``_create_pending_cases``). Operators want incidents in the bench queue immediately
        so they can see what the system is working on; richer briefing
        content arrives later when the brief logic walks descendants of
        ``case.underlying_verdict``.

        Failure is non-fatal: if core rejects or is unreachable the cycle
        continues and the incident proceeds through the agent pipeline.
        Operators may not see this incident in the bench queue, but the
        verdict chain is still correct. A 409 is not a failure: core already
        holds the case (case ids derive from incident ids).
        """
        case = {
            "id": _case_id(ctx),
            "kind": "incident",
            "created_at": ctx.created_at,
            "underlying_verdict": underlying_verdict,
            "service": service,
            "blast_radius": environment,  # str, used by core's _derive_priority
            "has_active_incident": True,
            "briefing": briefing,
        }
        result = await self.client.create_case(case)
        if not result.ok and result.status_code != 409:
            logger.warning(
                "respond_case_create_failed",
                incident_id=ctx.id,
                status_code=result.status_code,
                error=result.error,
            )
        return result

    async def _create_pending_cases(self) -> None:
        """Create the case of each incident whose case waits for an anchor.

        Late creation, for a snapshot with no breach verdict
        (``metadata[CASE_PENDING]``, opensrm-czlx): the anchor is the first
        verdict respond wrote for the incident, ``verdict_chain[0]``. That is
        triage's, or, when triage failed, the degraded escalation it writes in
        its place, so a triage failure still opens the case.

        Runs after the drive, so the case opens in the cycle triage ran in. A
        created case, or one core already holds (409), settles it. A refusal
        that may pass when tried again (no answer, 408, 429, 5xx) is retried
        next cycle while the incident is kept, and the sweep stops at the
        first, as the case resolution sweep does; any other 4xx refuses the
        case itself, so it is logged and given up, and never holds the
        incidents behind it.

        A failed incident whose hand-over is pending waits for that verdict. One
        that ended with no verdict at all has nothing to anchor on: logged, and
        given up. That happens when core refused every write.
        """
        for context in list(self._incidents.values()):
            pending: _PendingCase | None = context.metadata.get(CASE_PENDING)
            if not pending:
                continue
            if not context.verdict_chain:
                if context.state in TERMINAL_STATES and HANDOVER_PENDING not in context.metadata:
                    logger.warning(
                        "respond_case_create_abandoned_no_verdict",
                        incident_id=context.id,
                        state=context.state.value,
                    )
                    del context.metadata[CASE_PENDING]
                continue
            anchor = context.verdict_chain[0]
            result = await self._create_case_for_incident(
                context,
                underlying_verdict=anchor,
                service=pending["service"],
                environment=pending["environment"],
                briefing=pending["briefing"],
            )
            if not (result.ok or result.status_code == 409):
                if _create_retryable(result.status_code):
                    return
                logger.warning(
                    "respond_case_create_refused",
                    incident_id=context.id,
                    status_code=result.status_code,
                    error=result.error,
                )
                del context.metadata[CASE_PENDING]
                continue
            del context.metadata[CASE_PENDING]
            logger.info(
                "respond_case_created_late",
                incident_id=context.id,
                underlying_verdict=anchor,
                status_code=result.status_code,
            )

    # ------------------------------------------------------------------ #
    # Approval [opensrm-zcup]                                               #
    # ------------------------------------------------------------------ #

    async def _settle_approvals(self) -> None:
        """Act on the human decision for each incident awaiting approval.

        The decision is read from core each cycle (see ``approval.py``): an
        override of the remediation verdict rejects, an ``approval`` child
        approves, and reject wins. A failed read waits for the next cycle.

        - Reject: the incident escalates. The Bench has already recorded the
          override and resolved the case, so nothing is written here.
        - Approve, with RESPOND_APPROVED_ACTIONS off: the incident keeps
          waiting, as before this path existed.
        - Approve, with it on: the action runs (``_run_approved``).
        - The remediation verdict settled some other way (an outcome other
          than pending): escalate, a person decides.

        Also retries, for incidents already resolved by a run, the outcome
        write that could not reach core.
        """
        for context in list(self._incidents.values()):
            try:
                if context.state == IncidentState.RESOLVED:
                    await self._write_run_outcome(context)
                elif context.state == IncidentState.AWAITING_APPROVAL:
                    await self._settle_approval(context)
            except Exception:  # noqa: BLE001
                # Unexpected: the client does not raise and the handler call
                # is guarded. Leave the incident as it is for the next cycle.
                logger.exception("respond_approval_settle_failed", incident_id=context.id)

    async def _settle_approval(self, context: IncidentContext) -> None:
        execution = context.metadata.get(APPROVAL_EXECUTION)
        if isinstance(execution, dict):
            # A run was started for this incident: whatever its record says,
            # the handler is never called again. Normally the incident left
            # AWAITING_APPROVAL in the same step; it is still here only when
            # something raised in between, or after a restart.
            state = execution.get("state")
            if state == EXECUTION_STARTED:
                # Restored with a run started and no result: the handler may
                # have run. A person decides.
                execution["state"] = EXECUTION_INTERRUPTED
                await self._escalate_approval(
                    context, "execution_interrupted",
                    approval_id=execution.get("approval_id"),
                    approved_by=execution.get("approved_by"),
                )
            elif state == EXECUTION_SUCCEEDED:
                self._leave_approval(context, IncidentState.RESOLVED)
                await self._write_run_outcome(context)
            else:
                self._leave_approval(context, IncidentState.ESCALATED)
            return
        if not context.verdict_chain:
            return
        remediation_id = context.verdict_chain[-1]
        read = await self._read_decision(context, remediation_id)
        if read is not None:
            await self._act_on_decision(context, remediation_id, read)

    async def _read_decision(
        self, context: IncidentContext, remediation_id: str
    ) -> DecisionRead | None:
        """The decision recorded in core, or None when it cannot be read."""
        verdict = await self.client.get_verdict(remediation_id)
        if not verdict.ok or not isinstance(verdict.data, dict):
            logger.warning(
                "respond_approval_read_failed", incident_id=context.id,
                verdict_id=remediation_id, status_code=verdict.status_code,
                error=verdict.error,
            )
            return None
        if not is_remediation(verdict.data):
            # The chain's newest verdict is not the proposal (its submission
            # failed), so there is nothing a person could have decided on.
            logger.debug(
                "respond_approval_no_remediation_verdict", incident_id=context.id,
                verdict_id=remediation_id,
            )
            return None
        descendants = await self.client.get_descendants(remediation_id)
        if not descendants.ok or not isinstance(descendants.data, list):
            logger.warning(
                "respond_approval_read_failed", incident_id=context.id,
                verdict_id=remediation_id, status_code=descendants.status_code,
                error=descendants.error,
            )
            return None
        read = read_decision(remediation_id, verdict.data, descendants.data)
        unstamped = list(read.unstamped)
        if (read.decision == Decision.WAIT and unstamped
                and context.metadata.get(APPROVAL_UNSTAMPED_SEEN) != unstamped):
            # Written before core stamped records, so no operator is known
            # to have made it [opensrm-95ni]. Logged only while it is all
            # the incident waits on (a stamped approval needs no re-approval),
            # and once per set of ids, as the incident is read every cycle.
            context.metadata[APPROVAL_UNSTAMPED_SEEN] = unstamped
            logger.warning(
                "respond_approval_unstamped", incident_id=context.id,
                verdict_id=remediation_id, count=len(unstamped), approval_ids=unstamped,
                # The Bench always sends one id, which core already holds, so
                # approving there again cannot work [opensrm-qsiy].
                remedy="reject the proposal in the Bench and handle the incident by hand, "
                       "or POST an approval under a new id as an operator",
            )
        return read

    async def _act_on_decision(
        self, context: IncidentContext, remediation_id: str, read: DecisionRead
    ) -> None:
        if read.decision == Decision.WAIT:
            return
        if read.decision == Decision.REJECT:
            context.metadata[APPROVAL_DECISION] = {
                "decision": "rejected", "remediation_id": remediation_id,
            }
            self._leave_approval(context, IncidentState.ESCALATED)
            logger.info(
                "respond_approval_rejected", incident_id=context.id,
                remediation_id=remediation_id,
            )
            return
        if read.decision == Decision.SETTLED:
            await self._escalate_approval(
                context, f"remediation_outcome_{read.outcome_status or 'unreadable'}",
            )
            return
        if not self.execute_approved_actions:
            if context.metadata.get(APPROVAL_SEEN_DISABLED) != read.approval_id:
                context.metadata[APPROVAL_SEEN_DISABLED] = read.approval_id
                logger.info(
                    "respond_approval_execution_disabled", incident_id=context.id,
                    approval_id=read.approval_id, approved_by=read.approved_by,
                    switch=APPROVED_ACTIONS_ENV,
                )
            return
        await self._run_approved(context, remediation_id, read)

    async def _run_approved(
        self, context: IncidentContext, remediation_id: str, read: DecisionRead
    ) -> None:
        """Run the approved action, once.

        What runs is the action and target in the verdict that was approved.
        Refused before anything runs, escalating: no action or target, one
        that is not what this incident holds [opensrm-vsgd], an
        action the registry does not hold, a stub binding (a stub's success
        is not an execution), or a cooldown still running.

        Otherwise, in order: write an execution-started marker to core, read
        the decision again (an override since the first read wins), confirm the
        module's lease, call the handler. If the marker cannot be written or
        the lease not confirmed, nothing runs and the incident waits. A run
        whose handler returns success true resolves the incident and confirms
        the remediation verdict's outcome; any other result escalates and
        leaves that outcome pending.
        """
        approval = {"approval_id": read.approval_id, "approved_by": read.approved_by}
        remediation = context.remediation
        action, target = read.action, read.target
        if remediation is None or not action or not target:
            await self._escalate_approval(
                context, "no_proposed_action", approved=(action, target), **approval)
            return
        if (action, target) != (remediation.proposed_action, remediation.target):
            await self._escalate_approval(
                context, "proposal_differs", approved=(action, target),
                detail=f"held: {remediation.proposed_action} on {remediation.target}", **approval)
            return
        registry = self._ensure_registry()
        try:
            safe_action = registry.get(action)
        except KeyError:
            await self._escalate_approval(context, "unknown_action", **approval)
            return
        if safe_action.stub:
            await self._escalate_approval(context, "stub_binding", **approval)
            return
        if not registry.check_cooldown(action, target):
            await self._escalate_approval(context, "cooldown", **approval)
            return

        execution = {
            "state": EXECUTION_STARTED,
            **approval,
            "remediation_id": remediation_id,
            "action": action,
            "target": target,
            "started_at": datetime.now(UTC).isoformat(),
        }
        context.metadata[APPROVAL_EXECUTION] = execution
        saved = await self.client.put_component_state(self.name, await self.get_state())
        if not saved.ok:
            del context.metadata[APPROVAL_EXECUTION]
            logger.warning(
                "respond_approval_marker_write_failed", incident_id=context.id,
                status_code=saved.status_code, error=saved.error,
            )
            return

        again = await self._read_decision(context, remediation_id)
        if again is None or again.decision != Decision.APPROVE:
            # Nothing ran. Core still holds the marker until the next save; a
            # restart before then escalates, which is the safe reading.
            del context.metadata[APPROVAL_EXECUTION]
            if again is not None:
                await self._act_on_decision(context, remediation_id, again)
            return

        if self.confirm_lease is not None and not await self.confirm_lease():
            # Nothing ran. If another process has the module now, it restored
            # after the marker was written, so it escalates; if core only did
            # not answer, this one tries again next cycle [opensrm-6aww].
            del context.metadata[APPROVAL_EXECUTION]
            logger.warning("respond_approved_action_waits_for_lease", incident_id=context.id)
            return

        try:
            result = await registry.execute(
                action, target, context, idempotency_key=read.approval_id,
            )
        except Exception as exc:  # noqa: BLE001
            result = {"success": False, "detail": f"{type(exc).__name__}: {exc}"}
        detail = str(result.get("detail", ""))
        if result.get("success") is not True:
            execution.update(state=EXECUTION_FAILED, detail=detail)
            await self._escalate_approval(context, "execution_failed", detail=detail, **approval)
            return
        # Success means verified [opensrm-7vt9]: a call that returned 200 and
        # changed nothing is the case the verify check exists for. Anything
        # but a passed check leaves the incident open with an operator.
        if result.get("verified") is not True:
            why = str(result.get("verification_detail") or "no verify check result")
            detail = f"{detail}; {why}" if detail else why
            execution.update(state=EXECUTION_UNVERIFIED, detail=detail)
            await self._escalate_approval(
                context, "verification_failed", detail=detail, **approval,
            )
            return

        execution.update(state=EXECUTION_SUCCEEDED, detail=detail, outcome=OUTCOME_PENDING)
        remediation.executed = True
        remediation.execution_result = detail
        # State first: if the verdict submission raises, the incident has
        # already left AWAITING_APPROVAL and the action cannot run again.
        self._leave_approval(context, IncidentState.RESOLVED)
        # Defensive: an APPROVE read always carries core's stamp.
        who = read.approved_by or "unknown approver"
        await self._emit_approval_verdict(
            context, judgment_action="approve", confidence=1.0,
            summary=f"executed: {action} on {target}",
            reasoning=f"{who} approved {action} on {target} ({read.approval_id}): {detail}",
            action=action, target=target, **approval,
        )
        logger.info(
            "respond_approval_executed", incident_id=context.id, action=action,
            target=target, approval_id=read.approval_id, approved_by=read.approved_by,
        )
        await self._write_run_outcome(context)

    async def _write_run_outcome(self, context: IncidentContext) -> None:
        """Confirm the remediation verdict's outcome after a successful run.

        First reads the verdict again: a person may have rejected it while
        the action ran (a webhook with retries and ``verify_after`` takes
        minutes). Core accepts an outcome over an override, and the newer
        one would be in effect, so a reject is never overwritten: the
        incident escalates instead, with the outcome left as the override.
        An override landing between this read and the write is caught by
        core, which writes an outcome only while the one in effect is pending
        (422 ``outcome_not_open``, opensrm-c4f3): the verdict is read once
        more and the reject escalates, or, for another outcome in effect, the
        write ends as ``not_open`` [opensrm-7rrt].

        ``POST /verdicts/{id}/outcome`` writes core's ``out-<id>`` child; a
        409 means that child exists already (an earlier attempt whose answer
        was lost). Any other failure is tried again next cycle.
        """
        if not _outcome_write_pending(context):
            return
        execution = context.metadata[APPROVAL_EXECUTION]
        remediation_id = execution["remediation_id"]
        current = await self.client.get_verdict(remediation_id)
        if current.status_code == 404:
            execution["outcome"] = OUTCOME_TARGET_MISSING
            logger.warning(
                "respond_approval_outcome_target_missing", incident_id=context.id,
                verdict_id=remediation_id,
            )
            return
        if not current.ok or not isinstance(current.data, dict):
            logger.warning(
                "respond_approval_outcome_read_failed", incident_id=context.id,
                verdict_id=remediation_id, status_code=current.status_code,
                error=current.error,
            )
            return
        if await self._escalate_if_rejected_during_run(context, execution, current.data):
            return
        result = await self.client.resolve_outcome(remediation_id, {
            "outcome_status": "confirmed",
            "resolution": f"executed {execution['action']} on {execution['target']}",
            "reasoning": (
                f"approved by {execution.get('approved_by') or 'unknown approver'}"
                f" in {execution.get('approval_id')}: {execution.get('detail', '')}"
            ),
        })
        if result.ok or result.status_code == 409:
            execution["outcome"] = OUTCOME_WRITTEN
        elif result.status_code == 422 and result.error == "outcome_not_open":
            # The outcome in effect stopped being pending after the read
            # above: an override (the reject won) or another outcome. Both are
            # final, since writing again would be refused every cycle; only a
            # failed re-read leaves the write pending.
            again = await self.client.get_verdict(remediation_id)
            if not again.ok or not isinstance(again.data, dict):
                # Left pending: next cycle's first read says which it was.
                logger.warning(
                    "respond_approval_outcome_read_failed", incident_id=context.id,
                    verdict_id=remediation_id, status_code=again.status_code,
                    error=again.error,
                )
                return
            if await self._escalate_if_rejected_during_run(context, execution, again.data):
                return
            execution["outcome"] = OUTCOME_NOT_OPEN
            logger.warning(
                "respond_approval_outcome_not_open", incident_id=context.id,
                verdict_id=remediation_id,
            )
        elif result.status_code == 404:
            execution["outcome"] = OUTCOME_TARGET_MISSING
            logger.warning(
                "respond_approval_outcome_target_missing", incident_id=context.id,
                verdict_id=remediation_id,
            )
        else:
            logger.warning(
                "respond_approval_outcome_write_failed", incident_id=context.id,
                verdict_id=remediation_id, status_code=result.status_code,
                error=result.error,
            )

    async def _escalate_if_rejected_during_run(
        self, context: IncidentContext, execution: dict, verdict: dict,
    ) -> bool:
        """Escalate ``rejected_during_run`` when ``verdict`` (the remediation
        verdict as core reads it) was overridden while the action ran.

        Returns True when it escalated, False when the verdict is not
        reversed."""
        derived = verdict.get("derived")
        if not (isinstance(derived, dict) and derived.get("reversed") is True):
            return False
        execution["outcome"] = OUTCOME_REJECTED_DURING_RUN
        await self._escalate_approval(
            context, "rejected_during_run", detail=execution.get("detail"),
            approval_id=execution.get("approval_id"),
            approved_by=execution.get("approved_by"),
        )
        return True

    async def _escalate_approval(
        self,
        context: IncidentContext,
        reason: str,
        *,
        approval_id: str | None = None,
        approved_by: str | None = None,
        detail: str | None = None,
        approved: tuple[str | None, str | None] | None = None,
    ) -> None:
        """Move the incident to ESCALATED, recording why in a verdict.

        ``approved`` is the action and target to record, when they are not
        the ones the incident holds.

        From AWAITING_APPROVAL, or from RESOLVED when a reject is found to
        have landed while the action ran (``rejected_during_run``). The
        verdict's summary says whether the action ran.
        """
        context.metadata[APPROVAL_DECISION] = {
            "decision": "escalated", "reason": reason,
            "approval_id": approval_id, "detail": detail,
        }
        # State first, as in _run_approved: a raise below leaves the
        # incident escalated, not waiting to be acted on again.
        self._leave_approval(context, IncidentState.ESCALATED)
        remediation = context.remediation
        held = (remediation.proposed_action, remediation.target) if remediation else (None, None)
        action, target = approved or held
        await self._emit_approval_verdict(
            context, judgment_action="escalate", confidence=0.0,
            summary=_escalation_summary(reason, action, target),
            reasoning=f"{reason}: {detail}" if detail else reason,
            approval_id=approval_id, approved_by=approved_by, action=action, target=target,
        )
        logger.warning(
            "respond_approval_escalated", incident_id=context.id, reason=reason,
            approval_id=approval_id,
        )

    async def _emit_approval_verdict(
        self,
        context: IncidentContext,
        *,
        judgment_action: str,
        confidence: float,
        summary: str,
        reasoning: str,
        approval_id: str | None,
        approved_by: str | None,
        action: str | None,
        target: str | None,
    ) -> None:
        """Submit a remediation verdict recording what the approval led to.

        Child of the approval verdict when there is one, else of the chain's
        newest verdict. Its metadata names the action as ``approved_action``,
        not ``proposed_action``, so the Bench does not offer to reject it as
        a fresh proposal.
        """
        from nthlayer_common.verdicts import create as verdict_create

        from nthlayer_workers.respond.verdict_submission import submit_verdict_to_core

        v = verdict_create(
            subject={
                "type": "remediation",
                "ref": context.id,
                "summary": summary,
                "service": context.service,
            },
            judgment={"action": judgment_action, "confidence": confidence, "reasoning": reasoning},
            producer={"system": "nthlayer-respond", "instance": "approval"},
            metadata={"custom": {
                "approved_action": action,
                "target": target,
                "approved_by": approved_by,
                "approval_id": approval_id,
            }},
        )
        v.verdict_type = "remediation"
        v.service = context.service
        parent = approval_id or (context.verdict_chain[-1] if context.verdict_chain else None)
        v.lineage.context = list(context.trigger_verdict_ids)
        v.lineage.parent = parent
        v.parent_ids = [parent] if parent else list(context.trigger_verdict_ids)
        v.id = derived_id("vrd", context.id, "approval", parent or "", judgment_action)
        sent = await submit_verdict_to_core(self.client, v, deployment_id=self.deployment_id)
        if sent.in_core:
            context.verdict_chain.append(v.id)

    @staticmethod
    def _leave_approval(context: IncidentContext, state: IncidentState) -> None:
        context.state = state
        context.updated_at = datetime.now(UTC).isoformat()

    def _ensure_registry(self) -> SafeActionRegistry:
        """The worker's safe-action registry, its cooldowns in ``_cooldowns``."""
        if self._registry is None:
            from nthlayer_workers.respond.safe_actions.actions import register_builtin_actions
            from nthlayer_workers.respond.safe_actions.registry import SafeActionRegistry

            registry = SafeActionRegistry(cooldowns=self._cooldowns)
            register_builtin_actions(registry)
            self._registry = registry
        return self._registry

    async def _resolve_cases_of_resolved_incidents(self) -> None:
        """Resolve, in core, the case of each incident that reached RESOLVED.

        Respond opens a case for an incident as soon as it knows of it. Left
        open after respond has finished, the case says only that respond
        touched the incident, and anything that waits on open cases (learn's
        retrospective, the bench queue) waits on every incident there has
        ever been [opensrm-j9io]. The incident's last verdict is the
        resolution.

        Only RESOLVED. ESCALATED, FAILED and AWAITING_APPROVAL leave the case
        open: those need a person.

        Each incident is settled once, and how is kept on the context
        (``metadata[CASE_RESOLUTION]``): resolved here, already resolved by
        someone else (409), or no case to resolve (404: its creation failed).
        An incident whose case is still pending (``metadata[CASE_PENDING]``)
        waits for it. Any other answer is a failure, tried again next cycle
        for as long as the incident is kept; the sweep stops at the first one, so a core that
        is down costs one call and one warning a cycle, not one per incident.
        """
        for context in list(self._incidents.values()):
            if context.state != IncidentState.RESOLVED:
                continue
            if context.metadata.get(CASE_RESOLUTION):
                continue
            if context.metadata.get(CASE_PENDING):
                # Its case is not created yet: resolving now would read 404
                # as "no case" and settle it, and the case created next cycle
                # would stay open [opensrm-czlx].
                continue
            if not context.verdict_chain:
                # Nothing to name as the resolution. Not expected: an
                # incident resolves by completing its pipeline.
                logger.warning("respond_case_resolve_skipped_no_verdict", incident_id=context.id)
                context.metadata[CASE_RESOLUTION] = CASE_NO_VERDICT
                continue
            resolution_id = context.verdict_chain[-1]
            result = await self.client.resolve_case(_case_id(context), resolution_id)
            outcome = _CASE_RESOLUTION_BY_STATUS.get(result.status_code)
            if outcome is None:
                logger.warning(
                    "respond_case_resolve_failed",
                    incident_id=context.id,
                    status_code=result.status_code,
                    error=result.error,
                )
                # Stop here for this cycle. Whatever refused this one (core
                # down or hung, a credential) will refuse the rest, and each
                # call can take the client's whole retry budget.
                return
            context.metadata[CASE_RESOLUTION] = outcome
            logger.info(
                "respond_case_resolution",
                incident_id=context.id,
                outcome=outcome,
                resolution_id=resolution_id,
            )

    async def _resolve_tiers(self, services: list[str]) -> dict[str, str]:
        """Fetch tiers for the given services from core's manifest catalogue.

        Returns a service -> tier mapping. Services with no manifest, manifest
        fetch failures, or transport-level exceptions all fall back to
        ``"standard"`` so triage still receives a reasonable default — a
        manifest-fetch failure must not prevent an incident from being opened
        (drop-the-trigger would be a worse outcome than degrade-to-standard).
        Failures are logged so operators can spot manifest registration gaps.
        """
        tiers: dict[str, str] = {}
        for svc in services:
            if not svc or svc in tiers:
                continue
            try:
                result = await self.client.get_manifest(svc)
            except Exception:  # noqa: BLE001
                # CoreAPIClient is designed to never raise, but we defensively
                # degrade rather than propagate — a network blip during tier
                # lookup must not drop the incident.
                logger.warning(
                    "respond_manifest_lookup_exception_fallback_to_standard",
                    service=svc,
                    exc_info=True,
                )
                tiers[svc] = "standard"
                continue
            if result.ok and isinstance(result.data, dict):
                tiers[svc] = result.data.get("tier", "standard") or "standard"
            else:
                logger.info(
                    "respond_manifest_lookup_fallback_to_standard",
                    service=svc,
                    status_code=getattr(result, "status_code", None),
                )
                tiers[svc] = "standard"
        return tiers

    def _retained(self, context: IncidentContext) -> bool:
        """True while an incident is persisted and kept in memory: it is
        active, terminal within retention, or has an outcome write pending."""
        retention = self.config.terminal_retention_seconds
        return not _is_terminal_and_aged(context, retention) or _outcome_write_pending(context)

    def _due_for_pruning(self) -> dict[str, IncidentContext]:
        return {i: ctx for i, ctx in self._incidents.items() if not self._retained(ctx)}

    def _triggers_once_pruned(self, due: dict[str, IncidentContext]) -> list[str]:
        """``_pruned_triggers`` with those of the incidents in ``due``: the newest
        PRUNED_TRIGGERS_KEPT, oldest first, a repeated one at its latest place.
        ``due`` comes from the caller, as an incident may come due between two
        looks and be dropped with its triggers forgotten."""
        added = [t for ctx in due.values() for t in ctx.trigger_verdict_ids]
        newest_first = dict.fromkeys(reversed([*self._pruned_triggers, *added]))
        return list(newest_first)[:PRUNED_TRIGGERS_KEPT][::-1]

    def _prune_terminal_incidents(self) -> None:
        """Drop terminal incidents past retention from memory, as get_state
        drops them from what is persisted, so a long-running worker holds
        what a restarted one would [opensrm-jpw1]."""
        due = self._due_for_pruning()
        self._pruned_triggers = self._triggers_once_pruned(due)
        for incident_id, context in due.items():
            del self._incidents[incident_id]
            if HANDOVER_PENDING in context.metadata:
                # Core never took it: the Bench still waits for these agents.
                logger.warning(
                    "respond_handover_abandoned", incident_id=incident_id,
                    case_id=_case_id(context), roles=context.metadata[HANDOVER_PENDING],
                )
            if (
                context.state == IncidentState.RESOLVED
                and not context.metadata.get(CASE_RESOLUTION)
            ):
                # Its case stays open in core: nothing retries it from here.
                logger.warning(
                    "respond_case_resolve_abandoned", incident_id=incident_id,
                    case_id=_case_id(context),
                )
            if context.metadata.get(CASE_PENDING):
                # Its late case was never created [opensrm-czlx].
                logger.warning(
                    "respond_case_create_abandoned", incident_id=incident_id,
                    case_id=_case_id(context),
                )

    async def get_state(self) -> dict:
        """Return the feed's position, the breaches waiting for a snapshot, the
        incidents (with terminal-state pruning) and the triggers of those pruned.

        Pruning rule: incidents in TERMINAL_STATES whose updated_at is older
        than config.terminal_retention_seconds are dropped. Active incidents
        are never pruned regardless of age.

        ``pruned_triggers`` is left out while there are none, which leaves the
        state as 9.1.0 saved it: the front door compares it whole
        (nthlayer ``test/test_component_state_seam.py``).
        """
        due = self._due_for_pruning()
        pruned_triggers = self._triggers_once_pruned(due)
        return {
            "feed": self._feed.state(),
            "breaches_waiting": dict(self._breaches_waiting),
            **({"pruned_triggers": pruned_triggers} if pruned_triggers else {}),
            "cooldowns": {name: dict(targets) for name, targets in self._cooldowns.items()},
            "incidents": {
                inc_id: incident_context_to_dict(ctx)
                for inc_id, ctx in self._incidents.items()
                if inc_id not in due
            },
        }
