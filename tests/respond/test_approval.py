"""Respond acts on the Bench's decision for a waiting proposal [opensrm-zcup].

The decision lives in core as children of the remediation verdict. ``_Core``
below reproduces the answers of the routes respond uses, from nthlayer-core
``server.py`` and ``store.py``:

- ``POST /verdicts/{id}/override`` (``_override_child``) writes ONE child
  ``override-<id>`` naming the original by ``reverses`` and ``outcome_of``,
  outcome ``overridden``. Reads of the original then carry
  ``derived.reversed = true`` (``store._with_derived``, C2) and the
  overridden outcome as the outcome in effect (C3).
- ``POST /verdicts/{id}/outcome`` (``post_verdict_outcome``) writes the
  child ``out-<id>`` with an ``outcome_of`` relation and
  ``outcome.status = body["outcome_status"]``: 404 ``not_found`` for an
  unknown original, 409 ``duplicate`` for an existing child id.
- ``GET /verdicts/{id}/descendants`` (``get_verdict_descendants``) is a JSON
  list of the verdicts below it in the lineage index (``parent_ids``), each a
  derived read.
- ``GET /verdicts/{id}`` is the derived read, 404 when absent.
- ``POST /verdicts`` accepts a CloudEvents envelope and stores its ``data``.

The approval child's shape (type ``approval``, ``parent_ids`` naming the
remediation verdict, ``judgment.action`` ``approve``) is the design ruled on
2026-12-14 (planning/opensrm-zcup/design.md); ``approval`` is in common's
``VALID_VERDICT_TYPES``.
"""
from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest
from nthlayer_common.api_client import APIResult
from nthlayer_common.verdicts import VALID_VERDICT_TYPES, to_dict
from nthlayer_common.verdicts import create as verdict_create
from structlog.testing import capture_logs

from nthlayer_workers.respond.approval import Decision, read_decision
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.safe_actions.actions import (
    load_safe_action_policy,
    register_builtin_actions,
)
from nthlayer_workers.respond.safe_actions.registry import SafeAction, SafeActionRegistry
from nthlayer_workers.respond.types import (
    AgentRole,
    IncidentContext,
    IncidentState,
    RemediationResult,
)
from nthlayer_workers.respond.worker import (
    APPROVAL_DECISION,
    APPROVAL_EXECUTION,
    APPROVAL_SEEN_DISABLED,
    APPROVED_ACTIONS_ENV,
    CASE_RESOLUTION,
    EXECUTION_STARTED,
    EXECUTION_UNVERIFIED,
    RespondModule,
)

REM = "vrd-remediation"
ACTION = "restart_canary"
TARGET = "fraud-detect"


def _ok(data=None, status_code: int = 200) -> APIResult:
    return APIResult(ok=True, status_code=status_code, data=data, error=None, detail=None)


def _refused(status_code: int, error: str) -> APIResult:
    return APIResult(ok=False, status_code=status_code, data=None, error=error, detail=None)


class _Core:
    """Core's verdict store and component_state behind the client methods
    respond uses. See the module docstring for where each answer comes from."""

    def __init__(self) -> None:
        self.verdicts: dict[str, dict] = {}
        self.order: list[str] = []
        self.states: list[dict] = []
        self.log: list[str] = []
        self.refuse_state_put = False
        self.refuse_reads = False
        self.refuse_outcome_with: int | None = None
        self.refuse_outcome_error = "refused"
        # Write the outcome but answer 500, once: an answer lost in transit.
        self.lose_outcome_answer_once = False
        # Called once, at the start of the outcome write, before its checks
        # (core's one transaction): a write by someone else landing between
        # respond's read and its write.
        self.before_outcome_write = None

    # -- writes the Bench makes ------------------------------------------
    def add(self, verdict: dict) -> None:
        self.verdicts[verdict["id"]] = verdict
        self.order.append(verdict["id"])

    def override(self, verdict_id: str) -> None:
        self.add({
            "id": f"override-{verdict_id}", "type": "outcome_resolution",
            "created_at": datetime.now(UTC).isoformat(),
            "parent_ids": [verdict_id],
            "producer": {"system": "nthlayer-core"},
            "judgment": {"action": "custom"},
            "relations": [
                {"kind": "reverses", "id": verdict_id, "target_kind": "verdict"},
                {"kind": "outcome_of", "id": verdict_id, "target_kind": "verdict"},
            ],
            "outcome": {"status": "overridden"},
        })

    def settle(self, verdict_id: str, status: str, *, child_id: str) -> None:
        """Another writer's outcome child, as POST /verdicts/{id}/outcome
        writes it (``_outcome_child``)."""
        self.add({
            "id": child_id, "type": "outcome_resolution",
            "created_at": datetime.now(UTC).isoformat(),
            "parent_ids": [verdict_id],
            "producer": {"system": "nthlayer-learn"},
            "judgment": {"action": "custom"},
            "relations": [{"kind": "outcome_of", "id": verdict_id, "target_kind": "verdict"}],
            "outcome": {"status": status},
        })

    def approve(self, verdict_id: str, *, approval_id: str = "vrd-approval-1",
                producer: str = "nthlayer-bench", recorded_by: str | None = "operator-1",
                created_at: str | None = None) -> None:
        """The approval child (design.md option A), built as any writer
        builds a verdict: common's create + to_dict. Core admits it only from
        an operator principal and stores it with ``recorded_by``, that
        principal's name, replacing any the body sent (``server._stamped``,
        opensrm-mleh). ``recorded_by=None`` is a row stored before core
        stamped records."""
        verdict = _wire(
            approval_id, "approval",
            subject={"type": "custom", "ref": verdict_id, "summary": "approved"},
            judgment={"action": "approve", "confidence": 1.0, "reasoning": "operator approved"},
            producer={"system": producer},
            parent_ids=[verdict_id],
        )
        if created_at is not None:
            verdict["created_at"] = created_at
        verdict.pop("recorded_by", None)
        if recorded_by is not None:
            verdict["recorded_by"] = recorded_by
        self.add(verdict)

    # -- reads ---------------------------------------------------------------
    def _derived(self, verdict_id: str) -> dict:
        verdict = copy.deepcopy(self.verdicts[verdict_id])
        children = [self.verdicts[i] for i in self.order
                    if verdict_id in (self.verdicts[i].get("parent_ids") or [])]

        def names(child: dict, kind: str) -> bool:
            return any(r.get("kind") == kind and r.get("id") == verdict_id
                       for r in child.get("relations") or [])

        outcome_children = [c for c in children if names(c, "outcome_of")]
        verdict["derived"] = {
            "reversed": any(names(c, "reverses") for c in children),
            "outcome_in_effect_id": outcome_children[-1]["id"] if outcome_children else None,
        }
        if outcome_children:
            verdict["outcome"] = copy.deepcopy(outcome_children[-1]["outcome"])
        return verdict

    async def get_verdict(self, verdict_id: str) -> APIResult:
        self.log.append(f"get_verdict:{verdict_id}")
        if self.refuse_reads:
            return _refused(0, "connection_failed")
        if verdict_id not in self.verdicts:
            return _refused(404, "not_found")
        return _ok(self._derived(verdict_id))

    async def get_descendants(self, verdict_id: str) -> APIResult:
        if self.refuse_reads:
            return _refused(0, "connection_failed")
        found: list[str] = []
        frontier = [verdict_id]
        while frontier:
            parent = frontier.pop()
            for vid in self.order:
                if parent in (self.verdicts[vid].get("parent_ids") or []) and vid not in found:
                    found.append(vid)
                    frontier.append(vid)
        return _ok([self._derived(v) for v in found])

    # -- writes respond makes ------------------------------------------------
    async def submit_verdict(self, envelope: dict) -> APIResult:
        verdict = envelope["data"] if "specversion" in envelope else envelope
        self.add(copy.deepcopy(verdict))
        self.log.append(f"submit:{verdict['id']}")
        return _ok({"id": verdict["id"]}, status_code=201)

    async def resolve_outcome(self, verdict_id: str, body: dict) -> APIResult:
        self.log.append(f"outcome:{verdict_id}")
        if self.refuse_outcome_with is not None:
            return _refused(self.refuse_outcome_with, self.refuse_outcome_error)
        if self.before_outcome_write is not None:
            hook, self.before_outcome_write = self.before_outcome_write, None
            hook()
        if verdict_id not in self.verdicts:
            return _refused(404, "not_found")
        child_id = body.get("id", f"out-{verdict_id}")
        if child_id in self.verdicts:
            return _refused(409, "duplicate")
        # Core's Store.record_outcome: after the duplicate check, an outcome
        # in effect other than pending is 422 outcome_not_open, no detail
        # (opensrm-c4f3).
        if (self._derived(verdict_id).get("outcome") or {}).get("status", "pending") != "pending":
            return _refused(422, "outcome_not_open")
        lose = self.lose_outcome_answer_once
        self.lose_outcome_answer_once = False
        self.add({
            "id": child_id, "type": "outcome_resolution",
            "created_at": datetime.now(UTC).isoformat(),
            "parent_ids": [verdict_id],
            "producer": {"system": "nthlayer-core"},
            "judgment": {"action": "custom"},
            "relations": [{"kind": "outcome_of", "id": verdict_id, "target_kind": "verdict"}],
            "outcome": {"status": body.get("outcome_status", "confirmed"),
                        "resolution": body.get("resolution")},
        })
        if lose:
            return _refused(500, "internal_error")
        return _ok({"id": child_id}, status_code=201)

    async def put_component_state(self, component: str, state: dict) -> APIResult:
        self.log.append(f"put_state:{component}")
        if self.refuse_state_put:
            return _refused(0, "connection_failed")
        self.states.append(copy.deepcopy(state))
        return _ok({"component": component})

    # -- the rest of the cycle: nothing new to ingest, no cases ------------
    async def get_assessments(self, **_kw) -> APIResult:
        return _ok([])

    async def get_verdicts(self, **_kw) -> APIResult:
        return _ok([])

    async def resolve_case(self, case_id: str, resolution_id: str) -> APIResult:
        return _refused(404, "not_found")


def _wire(verdict_id: str, verdict_type: str, *, parent_ids: list[str], **fields) -> dict:
    """A verdict as a writer sends it and core stores it: common's create,
    then to_dict (wire key ``type``, ``outcome`` {status: pending, ...})."""
    v = verdict_create(**fields)
    v.id = verdict_id
    v.verdict_type = verdict_type
    v.parent_ids = list(parent_ids)
    return to_dict(v)


def _respond_verdict(verdict_id: str, role: str, **metadata) -> dict:
    """A respond agent's verdict as agents/base.py ``_emit_verdict`` builds
    it: type = role, producer nthlayer-respond."""
    return _wire(
        verdict_id, role,
        subject={"type": role, "ref": "INC-1", "summary": f"{role} result", "service": TARGET},
        judgment={"action": "flag", "confidence": 0.8, "reasoning": "r"},
        producer={"system": "nthlayer-respond", "model": "m"},
        metadata=metadata or None,
        parent_ids=["vrd-investigation"],
    )


def _remediation_verdict(action: str | None = ACTION, target: str | None = TARGET) -> dict:
    """The remediation agent's verdict (agents/remediation.py puts the
    proposal in metadata.custom)."""
    return _respond_verdict(REM, "remediation", custom={"proposed_action": action, "target": target})


# A run whose call succeeded and whose verify check passed: the only kind
# that counts as done [opensrm-7vt9].
_VERIFIED_RUN = {"success": True, "detail": "canary restarted",
                 "verified": True, "verification_detail": "Verified: error rate low"}


class _Handler:
    """A handler that records its calls. ``run`` is a plain coroutine
    function: the registry awaits only what inspect.iscoroutinefunction
    recognises, as the shipped handlers are."""

    def __init__(self, result: dict | Exception, core: _Core) -> None:
        self.result = result
        self.core = core
        self.calls: list[str] = []
        self.kwargs: list[dict] = []

        async def run(target, context, **kwargs) -> dict:
            self.calls.append(target)
            self.kwargs.append(kwargs)
            self.core.log.append("handler")
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

        self.run = run


def _module(core: _Core, *, execute: bool = True,
            handler_result: dict | Exception | None = None,
            stub: bool = False, cooldown_seconds: int = 300) -> tuple[RespondModule, _Handler]:
    module = RespondModule(
        client=core,  # type: ignore[arg-type]
        config=RespondConfig(cycle_interval_seconds=1.0, terminal_retention_seconds=3600.0),
        execute_approved_actions=execute,
    )
    module._agents = {}  # never driven: the incident waits for approval
    handler = _Handler(handler_result or _VERIFIED_RUN, core)
    registry = SafeActionRegistry(cooldowns=module._cooldowns)
    registry.register(SafeAction(
        name=ACTION, description="d", target_type="service", requires_approval=True,
        cooldown_seconds=cooldown_seconds, handler=handler.run, stub=stub,
    ))
    module._registry = registry
    return module, handler


def _waiting(core: _Core, module: RespondModule, *, action: str = ACTION) -> IncidentContext:
    now = datetime.now(UTC).isoformat()
    context = IncidentContext(
        id="INC-1", state=IncidentState.AWAITING_APPROVAL, created_at=now, updated_at=now,
        trigger_source="nthlayer-correlate", trigger_verdict_ids=["vrd-breach-1"],
        topology={}, verdict_chain=["vrd-triage", REM], service=TARGET,
        remediation=RemediationResult(proposed_action=action, target=TARGET),
    )
    core.add(_remediation_verdict(action))
    module._incidents[context.id] = context
    return context


def _outcome_children(core: _Core) -> list[dict]:
    return [v for v in core.verdicts.values()
            if any(r.get("kind") == "outcome_of" and r.get("id") == REM
                   for r in v.get("relations") or [])]


# ---------------------------------------------------------------- #
# read_decision                                                     #
# ---------------------------------------------------------------- #


def test_approval_is_a_known_verdict_type():
    assert "approval" in VALID_VERDICT_TYPES


async def test_read_nothing_decided_waits():
    core = _Core()
    core.add(_remediation_verdict())
    verdict = (await core.get_verdict(REM)).data
    assert read_decision(REM, verdict, (await core.get_descendants(REM)).data).decision == Decision.WAIT


async def test_read_override_rejects():
    core = _Core()
    core.add(_remediation_verdict())
    core.override(REM)
    verdict = (await core.get_verdict(REM)).data
    assert read_decision(REM, verdict, (await core.get_descendants(REM)).data).decision == Decision.REJECT


async def test_read_reject_wins_over_approve():
    core = _Core()
    core.add(_remediation_verdict())
    core.approve(REM)
    core.override(REM)
    verdict = (await core.get_verdict(REM)).data
    assert read_decision(REM, verdict, (await core.get_descendants(REM)).data).decision == Decision.REJECT


async def test_read_approval_records_its_stamp_and_takes_the_earliest():
    core = _Core()
    core.add(_remediation_verdict())
    core.approve(REM, approval_id="vrd-approval-late", recorded_by="operator-2",
                 created_at="2026-12-14T10:00:01+00:00")
    core.approve(REM, approval_id="vrd-approval-early", recorded_by="operator-1",
                 created_at="2026-12-14T10:00:00+00:00")
    verdict = (await core.get_verdict(REM)).data
    read = read_decision(REM, verdict, (await core.get_descendants(REM)).data)
    assert (read.decision, read.approval_id, read.approved_by, read.unstamped) == (
        Decision.APPROVE, "vrd-approval-early", "operator-1", (),
    )


async def test_read_the_approver_is_core_stamp_not_the_producer():
    # D2 rule 1 [opensrm-95ni]: the producer is the sender's own word.
    core = _Core()
    core.add(_remediation_verdict())
    core.approve(REM, producer="operator-1", recorded_by="bench-svc")
    verdict = (await core.get_verdict(REM)).data
    read = read_decision(REM, verdict, (await core.get_descendants(REM)).data)
    assert (read.decision, read.approved_by) == (Decision.APPROVE, "bench-svc")


@pytest.mark.parametrize("recorded_by", [None, "", 7], ids=["absent", "empty", "not-a-string"])
async def test_read_an_approval_without_core_stamp_does_not_count(recorded_by):
    core = _Core()
    core.add(_remediation_verdict())
    core.approve(REM, recorded_by=None)
    if recorded_by is not None:
        core.verdicts["vrd-approval-1"]["recorded_by"] = recorded_by
    verdict = (await core.get_verdict(REM)).data
    read = read_decision(REM, verdict, (await core.get_descendants(REM)).data)
    assert (read.decision, read.approval_id, read.unstamped) == (
        Decision.WAIT, None, ("vrd-approval-1",),
    )


async def test_read_an_earlier_unstamped_approval_gives_way_to_a_stamped_one():
    core = _Core()
    core.add(_remediation_verdict())
    core.approve(REM, approval_id="vrd-approval-old", recorded_by=None,
                 created_at="2026-12-14T10:00:00+00:00")
    core.approve(REM, approval_id="vrd-approval-new", recorded_by="operator-1",
                 created_at="2026-12-14T10:00:01+00:00")
    verdict = (await core.get_verdict(REM)).data
    read = read_decision(REM, verdict, (await core.get_descendants(REM)).data)
    assert (read.decision, read.approval_id, read.approved_by, read.unstamped) == (
        Decision.APPROVE, "vrd-approval-new", "operator-1", ("vrd-approval-old",),
    )


@pytest.mark.parametrize("change", [
    {"type": "remediation"},
    {"parent_ids": ["vrd-something-else"]},
    {"judgment": {"action": "reject"}},
])
async def test_read_ignores_what_is_not_an_approval_of_this_verdict(change):
    core = _Core()
    core.add(_remediation_verdict())
    core.add({"id": "vrd-other-parent", "parent_ids": [REM], "type": "triage"})
    core.approve("vrd-other-parent", approval_id="vrd-grandchild")
    core.approve(REM, approval_id="vrd-candidate")
    core.verdicts["vrd-candidate"].update(change)
    verdict = (await core.get_verdict(REM)).data
    assert read_decision(REM, verdict, (await core.get_descendants(REM)).data).decision == Decision.WAIT


async def test_read_the_stored_pending_outcome_waits():
    """The remediation verdict as stored carries outcome {status: pending}
    (common's to_dict), and an outcome with no status reads pending too."""
    core = _Core()
    core.add(_remediation_verdict())
    verdict = (await core.get_verdict(REM)).data
    assert verdict["outcome"]["status"] == "pending"
    assert read_decision(REM, verdict, []).decision == Decision.WAIT
    assert read_decision(REM, {**verdict, "outcome": {}}, []).decision == Decision.WAIT


async def test_read_an_outcome_already_in_effect_is_settled():
    core = _Core()
    core.add(_remediation_verdict())
    await core.resolve_outcome(REM, {"outcome_status": "confirmed"})
    core.approve(REM)
    verdict = (await core.get_verdict(REM)).data
    read = read_decision(REM, verdict, (await core.get_descendants(REM)).data)
    assert (read.decision, read.outcome_status) == (Decision.SETTLED, "confirmed")


# ---------------------------------------------------------------- #
# The worker                                                        #
# ---------------------------------------------------------------- #


async def test_nothing_decided_keeps_waiting():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    await module.process_cycle()
    assert context.state == IncidentState.AWAITING_APPROVAL
    assert handler.calls == []


async def test_reject_escalates_and_writes_nothing():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.override(REM)
    before = set(core.verdicts)
    await module.process_cycle()
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["decision"] == "rejected"
    assert handler.calls == []
    assert set(core.verdicts) == before


async def test_reject_wins_over_an_approval():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    core.override(REM)
    await module.process_cycle()
    assert context.state == IncidentState.ESCALATED
    assert handler.calls == []


async def test_switch_off_an_approval_waits_and_runs_nothing():
    core = _Core()
    module, handler = _module(core, execute=False)
    context = _waiting(core, module)
    core.approve(REM, approval_id="vrd-approval-1")
    with capture_logs() as logs:
        await module.process_cycle()
        await module.process_cycle()
    events = [e for e in logs if e["event"] == "respond_approval_execution_disabled"]
    assert [e["approval_id"] for e in events] == ["vrd-approval-1"]
    assert context.metadata[APPROVAL_SEEN_DISABLED] == "vrd-approval-1"
    assert context.state == IncidentState.AWAITING_APPROVAL
    assert handler.calls == []
    assert _outcome_children(core) == []
    assert APPROVAL_EXECUTION not in context.metadata


async def test_approved_action_runs_once_and_confirms_the_outcome():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM, approval_id="vrd-approval-1", recorded_by="operator-1")

    await module.process_cycle()
    await module.process_cycle()

    assert handler.calls == [TARGET]
    # The approval id goes with the call, as its Idempotency-Key.
    assert handler.kwargs == [{"idempotency_key": "vrd-approval-1"}]
    assert context.state == IncidentState.RESOLVED
    # The marker reached core before the handler was called.
    assert core.log.index("put_state:respond") < core.log.index("handler")
    marker = core.states[0]["incidents"]["INC-1"]["metadata"][APPROVAL_EXECUTION]
    assert (marker["state"], marker["approval_id"]) == (EXECUTION_STARTED, "vrd-approval-1")
    # The remediation verdict's outcome in effect is now confirmed.
    outcome = (await core.get_verdict(REM)).data["outcome"]
    assert outcome["status"] == "confirmed"
    # The run is recorded as a child of the approval, without proposed_action
    # (so the Bench does not offer it for reject).
    run = core.verdicts[context.verdict_chain[-1]]
    assert run["parent_ids"] == ["vrd-approval-1"]
    assert run["judgment"]["action"] == "approve"
    assert "proposed_action" not in run["metadata"]["custom"]
    assert run["metadata"]["custom"]["approved_action"] == ACTION
    assert run["metadata"]["custom"]["target"] == TARGET
    assert run["metadata"]["custom"]["approved_by"] == "operator-1"
    # The cooldown is in the state core will hold.
    assert TARGET in (await module.get_state())["cooldowns"][ACTION]


async def test_unstamped_approvals_run_nothing_and_are_logged_once_per_set():
    # Stored before core stamped records: no operator is known to have made
    # them, so the incident keeps waiting [opensrm-95ni]. The incident is
    # read every cycle; each set of unstamped ids is logged once.
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM, approval_id="vrd-approval-b", recorded_by=None)
    core.approve(REM, approval_id="vrd-approval-a", recorded_by=None)
    with capture_logs() as logs:
        await module.process_cycle()
        await module.process_cycle()
        core.approve(REM, approval_id="vrd-approval-c", recorded_by=None)
        await module.process_cycle()
        await module.process_cycle()
    events = [e for e in logs if e["event"] == "respond_approval_unstamped"]
    assert [(e["verdict_id"], e["count"], e["approval_ids"]) for e in events] == [
        (REM, 2, ["vrd-approval-a", "vrd-approval-b"]),
        (REM, 3, ["vrd-approval-a", "vrd-approval-b", "vrd-approval-c"]),
    ]
    # Not "approve again": the Bench sends approval-<remediation id> every time,
    # and core refuses an id it holds [opensrm-qsiy].
    assert {e["remedy"] for e in events} == {
        "reject the proposal in the Bench and handle the incident by hand, "
        "or POST an approval under a new id as an operator"}
    assert context.state == IncidentState.AWAITING_APPROVAL
    assert handler.calls == []
    assert APPROVAL_EXECUTION not in context.metadata


async def test_an_unstamped_approval_beside_a_stamped_one_is_not_logged():
    # The stamped approval runs; nothing needs approving again.
    core = _Core()
    module, handler = _module(core)
    _waiting(core, module)
    core.approve(REM, approval_id="vrd-approval-old", recorded_by=None,
                 created_at="2026-12-14T10:00:00+00:00")
    core.approve(REM, approval_id="vrd-approval-new", recorded_by="operator-1",
                 created_at="2026-12-14T10:00:01+00:00")
    with capture_logs() as logs:
        await module.process_cycle()
    assert [e for e in logs if e["event"] == "respond_approval_unstamped"] == []
    assert handler.calls == [TARGET]


def _raise_on_first_submit(core: _Core) -> None:
    """The first verdict submission raises, as an httpx.DecodingError escapes
    CoreAPIClient._request (it answers for every transport error)."""
    import httpx

    original = core.submit_verdict
    raised = []

    async def submit(envelope):
        if not raised:
            raised.append(True)
            raise httpx.DecodingError("damaged body")
        return await original(envelope)

    core.submit_verdict = submit  # type: ignore[method-assign]


@pytest.mark.parametrize("cooldown_seconds", [0, 300])
async def test_a_raise_after_a_successful_run_never_reruns_it(cooldown_seconds):
    core = _Core()
    module, handler = _module(core, cooldown_seconds=cooldown_seconds)
    context = _waiting(core, module)
    core.approve(REM)
    _raise_on_first_submit(core)
    await module.process_cycle()
    await module.process_cycle()
    assert handler.calls == [TARGET]
    assert context.state == IncidentState.RESOLVED
    assert [c["outcome"]["status"] for c in _outcome_children(core)] == ["confirmed"]


@pytest.mark.parametrize(("result", "detail"), [
    ({"success": True, "detail": "ok", "verified": False,
      "verification_detail": "Verification failed: x"}, "ok; Verification failed: x"),
    ({"success": True, "detail": "ok", "verified": None,
      "verification_detail": "No data for query: x"}, "ok; No data for query: x"),
    ({"success": True, "detail": "ok"}, "ok; no verify check result"),  # no check
    ({"success": True, "detail": None}, "no verify check result"),
], ids=["check-failed", "no-data", "no-check", "no-detail"])
async def test_a_run_that_is_not_verified_escalates(result, detail):
    """Success means verified [opensrm-7vt9, rule 2]: the call returned and
    the incident still goes back to an operator, with no confirmed outcome."""
    core = _Core()
    module, handler = _module(core, handler_result=result, cooldown_seconds=0)
    context = _waiting(core, module)
    core.approve(REM, approval_id="vrd-approval-1")
    await module.process_cycle()
    await module.process_cycle()

    assert handler.calls == [TARGET]                      # it ran, once
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_EXECUTION]["state"] == EXECUTION_UNVERIFIED
    # The check's own reason, carried through the registry, says why.
    assert context.metadata[APPROVAL_EXECUTION]["detail"] == detail
    assert context.metadata[APPROVAL_DECISION]["reason"] == "verification_failed"
    assert context.metadata[APPROVAL_DECISION]["detail"] == detail
    assert _outcome_children(core) == []
    assert context.remediation.executed is not True
    escalation = core.verdicts[context.verdict_chain[-1]]
    assert escalation["judgment"]["action"] == "escalate"
    assert escalation["subject"]["summary"].startswith("approved action ran, not verified")


async def test_a_raise_after_a_failed_run_never_reruns_it():
    core = _Core()
    module, handler = _module(core, handler_result={"success": False}, cooldown_seconds=0)
    context = _waiting(core, module)
    core.approve(REM)
    _raise_on_first_submit(core)
    await module.process_cycle()
    await module.process_cycle()
    assert handler.calls == [TARGET]
    assert context.state == IncidentState.ESCALATED
    assert _outcome_children(core) == []


@pytest.mark.parametrize(("state", "expected"), [
    ("succeeded", IncidentState.RESOLVED),
    ("failed", IncidentState.ESCALATED),
    ("interrupted", IncidentState.ESCALATED),
])
async def test_a_restored_run_record_is_never_rerun(state, expected):
    """Whatever a run's record says, restored with the incident still
    waiting, the handler is not called again."""
    core = _Core()
    module, handler = _module(core, cooldown_seconds=0)
    context = _waiting(core, module)
    core.approve(REM)
    context.metadata[APPROVAL_EXECUTION] = {
        "state": state, "approval_id": "vrd-approval-1", "approved_by": "nthlayer-bench",
        "remediation_id": REM, "action": ACTION, "target": TARGET,
        "started_at": "2026-12-14T10:00:00+00:00", "detail": "d", "outcome": "pending",
    }
    await module.process_cycle()
    assert handler.calls == []
    assert context.state == expected


async def test_override_landing_before_the_run_wins():
    """Re-checked immediately before executing: an override written between
    the first read and the handler call stops the run."""
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    original_put = core.put_component_state

    async def put_then_override(component, state):
        result = await original_put(component, state)
        core.override(REM)
        return result

    core.put_component_state = put_then_override  # type: ignore[method-assign]
    await module.process_cycle()
    assert handler.calls == []
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["decision"] == "rejected"
    assert APPROVAL_EXECUTION not in context.metadata


async def test_a_reject_during_the_run_is_not_overwritten():
    """The Bench rejects while the handler runs: the confirmed outcome is
    not written over the override, and the incident escalates."""
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    original = handler.run

    async def run_then_reject(target, ctx, **kw):
        result = await original(target, ctx, **kw)
        core.override(REM)
        return result

    module._registry.get(ACTION).handler = run_then_reject
    await module.process_cycle()
    assert handler.calls == [TARGET]
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == "rejected_during_run"
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "rejected_during_run"
    verdict = (await core.get_verdict(REM)).data
    assert (verdict["outcome"]["status"], verdict["derived"]["reversed"]) == ("overridden", True)
    assert [c["id"] for c in _outcome_children(core)] == [f"override-{REM}"]
    await module.process_cycle()
    assert handler.calls == [TARGET]


async def test_a_reject_between_the_read_and_the_outcome_write_escalates():
    # The override lands after respond read the verdict as pending, so core
    # refuses the outcome 422 outcome_not_open [opensrm-7rrt].
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    core.before_outcome_write = lambda: core.override(REM)
    await module.process_cycle()
    assert handler.calls == [TARGET]
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == "rejected_during_run"
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "rejected_during_run"
    assert [c["id"] for c in _outcome_children(core)] == [f"override-{REM}"]


async def test_a_failed_read_after_outcome_not_open_tries_again_next_cycle():
    # The override landed and the confirming re-read fails: not final, so
    # the next cycle's read escalates the reject.
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)

    def override_then_fail_reads() -> None:
        core.override(REM)
        core.refuse_reads = True

    core.before_outcome_write = override_then_fail_reads
    with capture_logs() as logs:
        await module.process_cycle()
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "pending"
    assert [e for e in logs if e["event"] == "respond_approval_outcome_read_failed"]
    core.refuse_reads = False
    await module.process_cycle()
    assert handler.calls == [TARGET]
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "rejected_during_run"


async def test_another_outcome_in_effect_ends_the_outcome_write():
    # Another writer settled the remediation verdict after respond's read:
    # core refuses 422 outcome_not_open, which is final, not a retry
    # [opensrm-7rrt].
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    core.before_outcome_write = lambda: core.settle(REM, "refuted", child_id="out-learn")
    with capture_logs() as logs:
        await module.process_cycle()
        await module.process_cycle()
    assert handler.calls == [TARGET]
    assert context.state == IncidentState.RESOLVED
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "not_open"
    assert core.log.count(f"outcome:{REM}") == 1
    (event,) = [e for e in logs if e["event"] == "respond_approval_outcome_not_open"]
    assert event["verdict_id"] == REM
    assert [e for e in logs if e["event"] == "respond_approval_outcome_write_failed"] == []
    assert (await core.get_verdict(REM)).data["outcome"]["status"] == "refuted"


async def test_another_422_from_the_outcome_route_is_retried():
    # Core's other 422 on this route is invalid_json (server._parse_json_body):
    # not a decision about the outcome, so the write stays pending.
    core = _Core()
    module, _handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    core.refuse_outcome_with = 422
    core.refuse_outcome_error = "invalid_json"
    with capture_logs() as logs:
        await module.process_cycle()
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "pending"
    (event,) = [e for e in logs if e["event"] == "respond_approval_outcome_write_failed"]
    assert (event["status_code"], event["error"]) == (422, "invalid_json")


async def test_a_pending_outcome_write_survives_terminal_retention():
    core = _Core()
    module, handler = _module(core)
    module.config.terminal_retention_seconds = 0.0
    context = _waiting(core, module)
    core.approve(REM)
    core.refuse_outcome_with = 500
    await module.process_cycle()
    assert context.state == IncidentState.RESOLVED
    assert "INC-1" in (await module.get_state())["incidents"]
    assert "INC-1" in module._incidents
    core.refuse_outcome_with = None
    await module.process_cycle()
    assert "INC-1" not in (await module.get_state())["incidents"]
    assert "INC-1" not in module._incidents  # opensrm-jpw1


def _incident(incident_id: str, state: IncidentState, updated_at: str) -> IncidentContext:
    return IncidentContext(
        id=incident_id, state=state, created_at=updated_at, updated_at=updated_at,
        trigger_source="nthlayer-correlate", trigger_verdict_ids=[f"vrd-breach-{incident_id}"],
        topology={}, verdict_chain=[], service=TARGET,
    )


async def test_a_cycle_drops_terminal_incidents_past_retention_from_memory():
    """opensrm-jpw1: get_state() left aged terminal incidents out of what it
    persisted but kept them in memory, so a long-running worker grew without
    bound. A cycle now drops them, so memory matches what a restart restores.
    Terminal states and the 3600 s retention: respond/worker.py TERMINAL_STATES
    and _module's RespondConfig."""
    core = _Core()
    module, _ = _module(core)
    aged = (datetime.now(UTC) - timedelta(seconds=7200)).isoformat()
    fresh = datetime.now(UTC).isoformat()
    for incident_id, state, at in [
        ("INC-RESOLVED-OLD", IncidentState.RESOLVED, aged),
        ("INC-ESCALATED-OLD", IncidentState.ESCALATED, aged),
        ("INC-FAILED-OLD", IncidentState.FAILED, aged),
        ("INC-RESOLVED-NEW", IncidentState.RESOLVED, fresh),
        ("INC-WAITING-OLD", IncidentState.AWAITING_APPROVAL, aged),
    ]:
        module._incidents[incident_id] = _incident(incident_id, state, at)

    await module.process_cycle()

    assert set(module._incidents) == {"INC-RESOLVED-NEW", "INC-WAITING-OLD"}
    assert set((await module.get_state())["incidents"]) == set(module._incidents)


async def test_pruning_a_resolved_incident_whose_case_is_open_says_so():
    """A RESOLVED incident past retention with no case resolution leaves its
    core case open; pruning logs that, since nothing retries it after."""
    core = _Core()
    module, _ = _module(core)
    aged = (datetime.now(UTC) - timedelta(seconds=7200)).isoformat()
    done = _incident("INC-CASE-DONE", IncidentState.RESOLVED, aged)
    done.metadata[CASE_RESOLUTION] = "resolved"
    for context in (_incident("INC-CASE-OPEN", IncidentState.RESOLVED, aged), done,
                    _incident("INC-ESCALATED", IncidentState.ESCALATED, aged)):
        module._incidents[context.id] = context

    with capture_logs() as logs:
        module._prune_terminal_incidents()

    assert module._incidents == {}
    assert [(e["event"], e["incident_id"]) for e in logs
            if e["event"] == "respond_case_resolve_abandoned"] == [
        ("respond_case_resolve_abandoned", "INC-CASE-OPEN")]


async def test_marker_write_raising_runs_nothing():
    """put_component_state raising (not just refusing): nothing runs, and
    the marker left behind escalates on the next cycle, the safe reading."""
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)

    async def raising(component, state):
        raise RuntimeError("read error")

    core.put_component_state = raising  # type: ignore[method-assign]
    await module.process_cycle()
    await module.process_cycle()
    assert handler.calls == []
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == "execution_interrupted"


async def test_marker_not_written_runs_nothing_and_waits():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    core.refuse_state_put = True
    await module.process_cycle()
    assert handler.calls == []
    assert context.state == IncidentState.AWAITING_APPROVAL
    assert APPROVAL_EXECUTION not in context.metadata


async def test_an_action_runs_only_once_the_lease_is_confirmed():
    """Asked after the marker reached core and the approval was read again,
    right before the handler: workers-module-leases.md, item 7."""
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    seen: list[tuple] = []
    answers = [False, True]

    async def confirm() -> bool:
        started = core.states[-1]["incidents"]["INC-1"]["metadata"][APPROVAL_EXECUTION]["state"]
        seen.append((started, core.log[-1], list(handler.calls)))
        return answers.pop(0)

    module.confirm_lease = confirm
    with capture_logs() as logs:
        await module.process_cycle()
    assert [e["incident_id"] for e in logs
            if e["event"] == "respond_approved_action_waits_for_lease"] == ["INC-1"]
    assert handler.calls == []
    assert context.state == IncidentState.AWAITING_APPROVAL
    assert APPROVAL_EXECUTION not in context.metadata

    await module.process_cycle()
    assert handler.calls == [TARGET]
    assert context.state == IncidentState.RESOLVED
    assert seen == [(EXECUTION_STARTED, f"get_verdict:{REM}", [])] * 2


async def test_restart_after_a_started_run_escalates_without_rerunning():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    context.metadata[APPROVAL_EXECUTION] = {
        "state": EXECUTION_STARTED, "approval_id": "vrd-approval-1",
        "approved_by": "nthlayer-bench", "remediation_id": REM,
        "action": ACTION, "target": TARGET, "started_at": "2026-12-14T10:00:00+00:00",
    }
    saved = await module.get_state()

    restarted, handler2 = _module(core)
    await restarted.restore_state(saved)
    await restarted.process_cycle()

    restored = restarted._incidents["INC-1"]
    assert restored.state == IncidentState.ESCALATED
    assert restored.metadata[APPROVAL_DECISION]["reason"] == "execution_interrupted"
    assert handler.calls == [] and handler2.calls == []
    assert _outcome_children(core) == []


async def test_stub_binding_is_not_an_execution():
    core = _Core()
    module, handler = _module(core, stub=True)
    context = _waiting(core, module)
    core.approve(REM)
    await module.process_cycle()
    assert handler.calls == []
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == "stub_binding"
    assert _outcome_children(core) == []


@pytest.mark.parametrize(("result", "detail"), [
    ({"success": False, "detail": "argocd said no"}, "argocd said no"),
    # What the check said of a call that failed changes nothing.
    ({"success": False, "detail": "no", "verified": True, "verification_detail": "ok"}, "no"),
    ({"success": False, "detail": "no", "verified": False, "verification_detail": "x"}, "no"),
    ({"success": "yes", "detail": "truthy is not success"}, "truthy is not success"),
    ({"detail": "no success key"}, "no success key"),
    ({"success": False, "detail": None}, ""),
    ({"success": False}, ""),
    (RuntimeError("webhook host not allowlisted"), "RuntimeError: webhook host not allowlisted"),
])
async def test_failed_run_escalates_and_leaves_the_outcome_pending(result, detail):
    core = _Core()
    module, handler = _module(core, handler_result=result)
    context = _waiting(core, module)
    core.approve(REM)
    await module.process_cycle()
    assert handler.calls == [TARGET]
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == "execution_failed"
    assert context.metadata[APPROVAL_DECISION]["detail"] == detail
    execution = context.metadata[APPROVAL_EXECUTION]
    assert (execution["state"], execution["detail"]) == ("failed", detail)
    assert _outcome_children(core) == []


async def test_unknown_action_escalates():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module, action="not_in_registry")
    core.approve(REM)
    await module.process_cycle()
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == "unknown_action"
    assert handler.calls == []
    custom = core.verdicts[context.verdict_chain[-1]]["metadata"]["custom"]
    assert (custom["approved_action"], custom["target"]) == ("not_in_registry", TARGET)


async def test_an_escalation_without_a_remediation_names_no_action():
    core = _Core()
    module, _ = _module(core)
    context = _waiting(core, module)
    context.remediation = None
    core.settle(REM, "confirmed", child_id="out-1")
    await module.process_cycle()
    assert context.state == IncidentState.ESCALATED
    custom = core.verdicts[context.verdict_chain[-1]]["metadata"]["custom"]
    assert (custom["approved_action"], custom["target"]) == (None, None)


@pytest.mark.parametrize(("approved", "reason"), [
    ({"action": "rollback"}, "proposal_differs"),
    ({"target": "payment-api"}, "proposal_differs"),
    ({"action": None}, "no_proposed_action"),
    ({"target": None}, "no_proposed_action"),
])
async def test_nothing_runs_unless_the_approved_proposal_is_the_one_held(approved, reason):
    """The operator approved what core holds. When this incident holds
    another action or target, neither runs [opensrm-vsgd]."""
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.verdicts[REM] = _remediation_verdict(**approved)
    core.approve(REM)
    await module.process_cycle()
    assert handler.calls == []
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == reason
    # The record names what the operator approved, not what respond held.
    named = {"action": ACTION, "target": TARGET, **approved}
    record = core.verdicts[context.verdict_chain[-1]]
    assert record["metadata"]["custom"] == {
        "approved_action": named["action"], "target": named["target"],
        "approved_by": "operator-1", "approval_id": "vrd-approval-1"}
    subject = f": {named['action']} on {named['target']}" if reason == "proposal_differs" else ""
    assert record["subject"]["summary"] == f"approved action not run ({reason}){subject}"
    assert context.metadata[APPROVAL_DECISION]["detail"] == (
        f"held: {ACTION} on {TARGET}" if reason == "proposal_differs" else None)


async def test_cooldown_restored_from_core_blocks_the_run():
    core = _Core()
    module, handler = _module(core)
    await module.restore_state({"cooldowns": {ACTION: {TARGET: datetime.now(UTC).timestamp()}}})
    context = _waiting(core, module)
    core.approve(REM)
    await module.process_cycle()
    assert handler.calls == []
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == "cooldown"


async def test_outcome_write_failure_is_retried_next_cycle():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    core.refuse_outcome_with = 500
    await module.process_cycle()
    assert context.state == IncidentState.RESOLVED
    assert _outcome_children(core) == []
    core.refuse_outcome_with = None
    await module.process_cycle()
    assert [c["outcome"]["status"] for c in _outcome_children(core)] == ["confirmed"]
    assert handler.calls == [TARGET]


async def test_a_lost_outcome_answer_reads_409_as_written():
    core = _Core()
    module, handler = _module(core)
    module.config.terminal_retention_seconds = 0.0
    context = _waiting(core, module)
    core.approve(REM)
    core.lose_outcome_answer_once = True
    await module.process_cycle()
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "pending"
    await module.process_cycle()  # core answers 409 duplicate: written
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "written"
    assert [c["outcome"]["status"] for c in _outcome_children(core)] == ["confirmed"]
    assert "INC-1" not in (await module.get_state())["incidents"]


@pytest.mark.parametrize("where", ["read", "write"])
async def test_a_verdict_core_no_longer_holds_ends_the_retry(where):
    core = _Core()
    module, handler = _module(core)
    module.config.terminal_retention_seconds = 0.0
    context = _waiting(core, module)
    core.approve(REM)
    core.refuse_outcome_with = 500
    await module.process_cycle()
    if where == "read":
        core.refuse_outcome_with = None
        del core.verdicts[REM]  # pruned: GET answers 404
    else:
        core.refuse_outcome_with = 404
    await module.process_cycle()
    assert context.metadata[APPROVAL_EXECUTION]["outcome"] == "target_missing"
    assert "INC-1" not in (await module.get_state())["incidents"]


async def test_the_newest_chain_verdict_not_a_remediation_keeps_waiting():
    """The remediation verdict's submission failed, so the chain ends at the
    investigation: an approval under it is not a decision on a proposal."""
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.add(_respond_verdict("vrd-investigation-1", "investigation"))
    context.verdict_chain.append("vrd-investigation-1")
    core.approve("vrd-investigation-1")
    await module.process_cycle()
    assert context.state == IncidentState.AWAITING_APPROVAL
    assert handler.calls == []


async def test_the_worker_registry_keeps_cooldowns_in_component_state():
    """Built by _ensure_registry (not injected): its cooldowns are the dict
    get_state persists."""
    core = _Core()
    module = RespondModule(
        client=core,  # type: ignore[arg-type]
        config=RespondConfig(cycle_interval_seconds=1.0),
        execute_approved_actions=True,
    )
    module._agents = {}
    registry = module._ensure_registry()
    assert registry.get("rollback").stub is True  # the shipped policy loaded
    handler = _Handler(_VERIFIED_RUN, core)
    registry.register(SafeAction(
        name=ACTION, description="d", target_type="service", requires_approval=True,
        cooldown_seconds=300, handler=handler.run,
    ))
    _waiting(core, module)
    core.approve(REM)
    await module.process_cycle()
    assert handler.calls == [TARGET]
    assert TARGET in (await module.get_state())["cooldowns"][ACTION]


async def test_unreadable_decision_keeps_waiting():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    core.approve(REM)
    core.refuse_reads = True
    await module.process_cycle()
    assert context.state == IncidentState.AWAITING_APPROVAL
    assert handler.calls == []


async def test_an_outcome_settled_elsewhere_escalates():
    core = _Core()
    module, handler = _module(core)
    context = _waiting(core, module)
    await core.resolve_outcome(REM, {"outcome_status": "expired"})
    await module.process_cycle()
    assert context.state == IncidentState.ESCALATED
    assert context.metadata[APPROVAL_DECISION]["reason"] == "remediation_outcome_expired"
    assert handler.calls == []


# ---------------------------------------------------------------- #
# Wiring                                                            #
# ---------------------------------------------------------------- #


@pytest.mark.parametrize(("value", "expected"), [
    (None, False), ("", False), ("off", False), ("0", False),
    ("on", True), ("1", True), ("true", True), ("YES", True),
])
def test_switch_defaults_off(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv(APPROVED_ACTIONS_ENV, raising=False)
    else:
        monkeypatch.setenv(APPROVED_ACTIONS_ENV, value)
    module = RespondModule(client=_Core(), config=RespondConfig())  # type: ignore[arg-type]
    assert module.execute_approved_actions is expected


def test_switch_on_does_not_give_the_remediation_agent_a_registry(monkeypatch):
    """With no registry the agent forces requires_human_approval and never
    executes itself, so every proposal waits, requires_approval: false ones
    included."""
    monkeypatch.setenv(APPROVED_ACTIONS_ENV, "on")
    module = RespondModule(client=_Core(), config=RespondConfig())  # type: ignore[arg-type]
    assert module.execute_approved_actions is True
    assert module._build_agents()[AgentRole.REMEDIATION]._registry is None


async def test_restore_keeps_only_well_formed_cooldowns():
    module = RespondModule(client=_Core(), config=RespondConfig())  # type: ignore[arg-type]
    await module.restore_state({"cooldowns": {
        "rollback": {"svc-a": 100.0, "svc-b": "soon", "svc-c": True, "svc-d": float("nan")},
        "scale_up": "not a mapping",
        "pause": {"p": 5},
    }})
    assert module._cooldowns == {"rollback": {"svc-a": 100.0}, "pause": {"p": 5.0}}


def test_builtin_registration_marks_stub_bindings_from_the_policy(tmp_path, monkeypatch):
    from nthlayer_workers.respond.safe_actions import actions

    policy_file = tmp_path / "safe-actions.yaml"
    policy_file.write_text(
        "actions:\n"
        "  rollback:\n"
        "    description: d\n"
        "    binding:\n"
        "      method: webhook\n"
        "      url: https://api.internal/{{service}}/rollback\n"
        "  scale_up:\n"
        "    description: d\n"
        "    binding: stub\n"
    )
    monkeypatch.setattr(actions, "_REGISTRY_PATH", policy_file)
    registry = SafeActionRegistry(cooldowns={})
    register_builtin_actions(registry)
    assert {name: registry.get(name).stub for name in ("rollback", "scale_up")} == {
        "rollback": False, "scale_up": True,
    }


def test_the_shipped_policy_has_no_webhook_binding():
    """rollback's packaged webhook posted {{previous_revision}} literally,
    since nothing supplies it, and its verify query could never pass: it is
    removed until it can be supplied [opensrm-7vt9, rule 3]."""
    policy = load_safe_action_policy()
    assert "rollback" in policy
    assert {name: spec.get("binding") for name, spec in policy.items()} == {
        name: "stub" for name in policy
    }


async def test_in_memory_cooldowns_live_in_the_given_mapping():
    cooldowns: dict = {}
    registry = SafeActionRegistry(cooldowns=cooldowns)

    async def ok(target, context, **kw):
        return {"success": True}

    registry.register(SafeAction("a", "d", "service", True, 60, ok))
    assert registry.check_cooldown("a", "t") is True
    await registry.execute("a", "t", None)  # type: ignore[arg-type]
    assert set(cooldowns["a"]) == {"t"}
    assert registry.check_cooldown("a", "t") is False


def test_registry_refuses_both_cooldown_stores(tmp_path):
    with pytest.raises(ValueError):
        SafeActionRegistry(str(tmp_path / "c.db"), cooldowns={})
