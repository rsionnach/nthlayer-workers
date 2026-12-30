"""An incident that ends FAILED says so in core [opensrm-g8eaa].

The Bench knows an agent failed only from its degraded verdict: ``judgment.tags``
with ``degraded`` and ``subject.type`` naming the agent (nthlayer-bench
``sre/verdict_fields.py`` ``is_degraded``, ``sre/brief.py``). A step that runs past
``step_timeout_seconds``, or raises, is cut off before its agents write one, so
respond writes it for them.
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from structlog.testing import capture_logs

from nthlayer_workers.measure.verdict_shape import slo_breach_verdict
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.context_store import SQLiteContextStore
from nthlayer_workers.respond.coordinator import HANDOVER_PENDING
from nthlayer_workers.respond.types import AgentRole, IncidentContext, IncidentState
from nthlayer_workers.respond.worker import CASE_PENDING, RespondModule
from nthlayer_workers.respond.worker_helpers import open_from_breach
from tests.respond.test_approval import _refused
from tests.respond.test_takeover import SNAPSHOT, _answers, _incident, _SharedCore, _worker

# Long enough for the agents that answer, on a busy machine too.
STEP_TIMEOUT = 0.5
TRIAGE, INVESTIGATION = AgentRole.TRIAGE, AgentRole.INVESTIGATION
COMMUNICATION, REMEDIATION = AgentRole.COMMUNICATION, AgentRole.REMEDIATION


class _HandoverCore(_SharedCore):
    """A core that can refuse, or drop the connection on, the ``escalate``
    verdicts (the degraded ones) of some incidents, or of all (``*``)."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse_from: set[str] = set()  # incident ids
        self.drop_connection = False
        self.escalations_sent: list[tuple[str, str]] = []

    async def submit_verdict(self, envelope):
        verdict = envelope["data"]
        if verdict["judgment"]["action"] == "escalate":
            incident = verdict["subject"]["ref"]
            self.escalations_sent.append((incident, verdict["subject"]["type"]))
            if {incident, "*"} & self.refuse_from:
                if self.drop_connection:
                    raise httpx.ReadError("connection dropped")
                return _refused(503, "unavailable")
        return await super().submit_verdict(envelope)

    def degraded(self) -> list[dict]:
        """The verdicts the Bench reads as a failed agent's, oldest first."""
        return [v for v in self.verdicts.values()
                if "degraded" in (v["judgment"].get("tags") or [])]


async def _never(*_args, **_kwargs):
    await asyncio.sleep(60)


def _slow(module: RespondModule, *roles: AgentRole) -> RespondModule:
    module.config.step_timeout_seconds = STEP_TIMEOUT
    for role in roles:
        module._agents[role]._call_model_structured = _never
    return module


def _raising(module: RespondModule, role: AgentRole) -> RespondModule:
    async def boom(_context):
        raise RuntimeError("no such column")
    module._agents[role].execute = boom
    return module


@pytest.mark.parametrize(("slow", "step", "handed_over", "answered"), [
    ([TRIAGE], "triage", ["triage"], []),
    ([INVESTIGATION], "investigation+communication", ["investigation"],
     ["triage", "communication"]),
    ([COMMUNICATION], "investigation+communication", ["communication"],
     ["triage", "investigation"]),
    ([INVESTIGATION, COMMUNICATION], "investigation+communication",
     ["investigation", "communication"], ["triage"]),
    ([REMEDIATION], "remediation", ["remediation"],
     ["triage", "investigation", "communication"]),
])
async def test_a_step_that_ran_out_of_time_names_the_agents_that_did_not_finish(
    slow, step, handed_over, answered,
):
    core = _HandoverCore()
    module = _slow(_worker(core, _answers("first")), *slow)
    with capture_logs() as logs:
        await module.process_cycle()

    incident = _incident(module)
    assert incident.state == IncidentState.FAILED
    assert incident.error == f"step_timeout: {step} exceeded {STEP_TIMEOUT}s"
    degraded = core.degraded()
    assert [v["subject"]["type"] for v in degraded] == handed_over
    for verdict in degraded:
        assert verdict["type"] == verdict["subject"]["type"]
        assert verdict["service"] == "fraud-detect"
        assert verdict["judgment"]["action"] == "escalate"
        assert verdict["judgment"]["confidence"] == 0.0
        assert verdict["judgment"]["tags"] == ["degraded", "human-takeover-required"]
        assert verdict["judgment"]["reasoning"] == (
            f"Agent operating in degraded mode: {incident.error}")
    others = [v["subject"]["type"] for v in core.verdicts.values() if v not in degraded]
    assert sorted(others) == sorted(answered)
    # One chain, each a child of the verdict before it, from the triggers.
    assert incident.verdict_chain == list(core.verdicts)
    parents = [v["parent_ids"] for v in core.verdicts.values()]
    assert parents == [["csn-1", "vrd-breach-1"], *([v] for v in incident.verdict_chain[:-1])]
    assert HANDOVER_PENDING not in incident.metadata
    assert [(e["incident_id"], e["role"], e["reason"]) for e in logs
            if e["event"] == "respond_agent_handed_over"] == [
        (incident.id, role, incident.error) for role in handed_over]


@pytest.mark.parametrize(("role", "answered"), [
    (TRIAGE, 0), (REMEDIATION, 3),
])
async def test_an_agent_that_raised_is_handed_over(role, answered):
    core = _HandoverCore()
    module = _raising(_worker(core, _answers("first")), role)
    await module.process_cycle()

    incident = _incident(module)
    assert incident.state == IncidentState.FAILED
    assert incident.error == "unrecoverable: no such column"
    (verdict,) = core.degraded()
    assert verdict["subject"]["type"] == role.value
    assert "no such column" in verdict["judgment"]["reasoning"]
    assert len(core.verdicts) == answered + 1


async def test_an_agent_that_raised_beside_one_out_of_time_is_handed_over_too():
    core = _HandoverCore()
    module = _raising(_slow(_worker(core, _answers("first")), COMMUNICATION), INVESTIGATION)
    await module.process_cycle()
    assert _incident(module).state == IncidentState.FAILED
    assert [v["subject"]["type"] for v in core.degraded()] == ["investigation", "communication"]


async def test_an_error_that_escapes_the_coordinator_is_handed_over():
    core = _HandoverCore()
    module = _worker(core, _answers("first"))

    async def escape(context):
        context.last_completed_step_index = 0
        raise RuntimeError("escaped")
    module._ensure_coordinator().run = escape
    await module.process_cycle()

    incident = _incident(module)
    assert (incident.state, incident.error) == (
        IncidentState.FAILED, "unrecoverable: coordinator.run escape")
    # Triage had finished; the next step's agents never answered.
    assert [v["subject"]["type"] for v in core.degraded()] == ["investigation", "communication"]


async def test_a_failure_after_the_last_step_names_no_agent():
    core = _HandoverCore()
    module = _worker(core, _answers("first"))

    async def escape(context):
        context.last_completed_step_index = 3
        raise RuntimeError("escaped")
    module._ensure_coordinator().run = escape
    await module.process_cycle()
    incident = _incident(module)
    assert incident.state == IncidentState.FAILED
    assert HANDOVER_PENDING not in incident.metadata
    assert core.verdicts == {}


@pytest.mark.parametrize("index", ["1", 1.0, -9])
async def test_an_incident_restored_with_a_bad_step_index_fails_alone(index):
    """respond saves an integer or null; anything else is a damaged state, and
    must not stop the incidents beside it."""
    core = _HandoverCore()
    module = _worker(core, _answers("first"))
    damaged = _failed("INC-1")
    damaged.state, damaged.metadata, damaged.last_completed_step_index = (
        IncidentState.INVESTIGATING, {}, index)
    damaged.trigger_verdict_ids = ["vrd-breach-0"]
    module._incidents["INC-1"] = damaged
    await module.process_cycle()
    assert damaged.state == IncidentState.FAILED
    assert damaged.error.startswith("unrecoverable: ")
    # Which agents did not finish is not known, so none is named.
    assert core.escalations_sent == []
    assert HANDOVER_PENDING not in damaged.metadata
    (other,) = [i for i in module._incidents.values() if i is not damaged]
    assert other.state == IncidentState.AWAITING_APPROVAL


async def test_an_agent_whose_answer_core_holds_is_not_called_failed():
    """Core holds investigation's verdict and cannot be read just now, while
    communication hangs: only communication gave no answer."""
    core = _HandoverCore()
    first = _slow(_worker(core, _answers("first")), COMMUNICATION)
    await first.process_cycle()
    held = {v["subject"]["type"]: v["id"] for v in core.verdicts.values()}
    second = _slow(_worker(core, _answers("second")), COMMUNICATION)
    core.unreadable = {held["investigation"]}
    before = len(core.escalations_sent)
    await second.process_cycle()
    assert _incident(second).state == IncidentState.FAILED
    assert [role for _, role in core.escalations_sent[before:]] == ["communication"]


async def test_time_running_out_as_the_last_agent_ends_names_the_whole_step():
    """The step did not complete, so somebody has to take over all the same."""
    core = _HandoverCore()
    module = _slow(_worker(core, _answers("first")))

    async def ended_too_late(_context, role, unfinished):
        unfinished.remove(role)
        await _never()
    module._ensure_coordinator()._run_serial_step = ended_too_late
    await module.process_cycle()
    assert [v["subject"]["type"] for v in core.degraded()] == ["triage"]


@pytest.mark.parametrize("drop", [False, True], ids=["refused", "connection dropped"])
async def test_a_handover_core_did_not_take_is_tried_again_next_cycle(drop):
    core = _HandoverCore()
    core.refuse_from = {"*"}
    core.drop_connection = drop
    module = _slow(_worker(core, _answers("first")), INVESTIGATION, COMMUNICATION)
    with capture_logs() as logs:
        await module.process_cycle()
    incident = _incident(module)
    assert incident.state == IncidentState.FAILED
    assert core.degraded() == []
    # A refusal is logged where it is sent (respond_verdict_submit_failed).
    assert [(e["incident_id"], e["role"]) for e in logs
            if e["event"] == "respond_handover_failed"] == (
        [(incident.id, "investigation")] if drop else [])
    # One call a cycle while core takes nothing.
    assert core.escalations_sent == [(incident.id, "investigation")]
    assert incident.metadata[HANDOVER_PENDING] == ["investigation", "communication"]

    # Through a restart, as the component state is what core keeps.
    state = json.loads(json.dumps(await module.get_state()))
    core.refuse_from = set()
    restarted = _worker(core, _answers("second"))
    await restarted.restore_state(state)
    await restarted.process_cycle()
    assert [v["subject"]["type"] for v in core.degraded()] == ["investigation", "communication"]
    assert HANDOVER_PENDING not in _incident(restarted).metadata
    sent = len(core.escalations_sent)
    await restarted.process_cycle()
    assert len(core.escalations_sent) == sent


@pytest.mark.parametrize("answers_now", [True, False])
async def test_a_takeover_after_an_unsaved_handover(answers_now):
    """The first worker stopped before it saved the failure, so the second runs
    the step again: what it finds stands, and no hand-over is written twice."""
    core = _HandoverCore()
    await _slow(_worker(core, _answers("first")), INVESTIGATION).process_cycle()
    second = _worker(core, _answers("second"))
    if not answers_now:
        _slow(second, INVESTIGATION)
    await second.process_cycle()
    assert [v["subject"]["type"] for v in core.degraded()] == ["investigation"]
    # The Bench takes an agent's newest verdict.
    newest = [v for v in core.verdicts.values() if v["subject"]["type"] == "investigation"][-1]
    assert newest["judgment"]["action"] == ("flag" if answers_now else "escalate")
    assert _incident(second).state == (
        IncidentState.AWAITING_APPROVAL if answers_now else IncidentState.FAILED)
    # Core answered 409, it holds the verdict: that is taken, not tried again.
    assert HANDOVER_PENDING not in _incident(second).metadata
    sent = len(core.escalations_sent)
    await second.process_cycle()
    assert len(core.escalations_sent) == sent


# What the respond CLI puts in an incident's metadata (respond/cli.py). Of these
# the worker writes the severity for an incident opened from a breach alone, and
# the blast radius for one opened from a snapshot, empty as correlate sends none:
# that reads as the {} rows do.
_FROM_A_BREACH = open_from_breach(slo_breach_verdict(
    verdict_id="vrd-breach-1", service="fraud-detect", slo_name="reversal", slo_key="k",
    severity="critical", judgment_type="reversal_rate", target=95.0, current_value=80.0,
    evaluation_id=None), RespondConfig()).metadata
_KNOWN = {"blast_radius": ["a", "b"], "severity": 1,
          "root_causes": [{"service": "payments", "type": "deploy"}, {"service": "z", "type": "y"}]}


@pytest.mark.parametrize(("role", "metadata", "summary"), [
    (TRIAGE, _KNOWN, "DEGRADED: SEV-1 — payments deploy, 2 services in blast radius"),
    (TRIAGE, {}, "DEGRADED: SEV-? — incident, 0 services in blast radius"),
    (TRIAGE, _FROM_A_BREACH, "DEGRADED: SEV-critical — incident, 0 services in blast radius"),
    (INVESTIGATION, _KNOWN, "DEGRADED: Manual investigation required — "
                            "root cause from correlation: payments (deploy)"),
    (INVESTIGATION, {}, "DEGRADED: Manual investigation required — "
                        "root cause from correlation: unknown (unknown)"),
    (COMMUNICATION, {}, "DEGRADED: Draft status update required for INC-1"),
    (REMEDIATION, {}, "DEGRADED: Manual remediation required — "
                      "see correlation verdict for recommended actions"),
])
async def test_what_a_handover_tells_the_person_taking_over(role, metadata, summary):
    core = _HandoverCore()
    module = _worker(core, _answers("first"))
    module._incidents["INC-1"] = _failed("INC-1", **metadata)
    module._incidents["INC-1"].metadata[HANDOVER_PENDING] = [role.value]
    await module._hand_over_failed_incidents()
    (verdict,) = core.degraded()
    assert verdict["subject"]["summary"] == summary


async def test_triage_is_handed_over_whatever_the_snapshot_holds(monkeypatch):
    """Core checks only a snapshot's id, service, kind and created_at
    (nthlayer-core ``post_assessment``), so its data may hold a null."""
    core = _HandoverCore()
    monkeypatch.setitem(SNAPSHOT["data"], "blast_radius", None)
    module = _slow(_worker(core, _answers("first")), TRIAGE)
    await module.process_cycle()
    assert [v["subject"]["type"] for v in core.degraded()] == ["triage"]


async def test_a_handover_taken_in_part_goes_on_from_the_rest():
    core = _HandoverCore()
    module = _slow(_worker(core, _answers("first")), INVESTIGATION, COMMUNICATION)
    agent = module._agents[COMMUNICATION]
    write = agent.hand_over

    async def refused(_context, _reason):
        return False
    agent.hand_over = refused
    await module.process_cycle()
    assert _incident(module).metadata[HANDOVER_PENDING] == ["communication"]
    agent.hand_over = write
    await module.process_cycle()
    assert [role for _, role in core.escalations_sent] == ["investigation", "communication"]
    assert HANDOVER_PENDING not in _incident(module).metadata


def _failed(incident_id: str, *, updated_at: str | None = None, **metadata) -> IncidentContext:
    now = datetime.now(UTC).isoformat()
    return IncidentContext(
        id=incident_id, state=IncidentState.FAILED, created_at=now, updated_at=updated_at or now,
        trigger_source="nthlayer-correlate", trigger_verdict_ids=["csn-1", "vrd-breach-1"],
        topology={}, service="fraud-detect", error="step_timeout: triage exceeded 90.0s",
        metadata={HANDOVER_PENDING: ["triage"], **metadata},
    )


# As _open_incident_from_snapshot leaves it.
_CASE_WAITS = {CASE_PENDING: {
    "service": "fraud-detect", "environment": "production", "briefing": "s"}}


@pytest.mark.parametrize("drop", [False, True], ids=["refused", "connection dropped"])
async def test_one_refused_incident_does_not_hold_back_the_others(drop):
    core = _HandoverCore()
    core.refuse_from = {"INC-1"}
    core.drop_connection = drop
    module = _worker(core, _answers("first"))
    for incident_id in ("INC-1", "INC-2", "INC-3"):
        module._incidents[incident_id] = _failed(incident_id)
    await module._hand_over_failed_incidents()
    # A core that is down costs one call a cycle, not one per incident.
    assert core.escalations_sent == [("INC-1", "triage")]
    await module._hand_over_failed_incidents()
    assert core.escalations_sent[1:] == [("INC-2", "triage"), ("INC-3", "triage"),
                                         ("INC-1", "triage")]
    assert [i for i, c in module._incidents.items() if HANDOVER_PENDING in c.metadata] == ["INC-1"]


async def test_incidents_with_nothing_to_hand_over_are_passed_over():
    """Most have nothing: they wait for approval, or ended well."""
    core = _HandoverCore()
    module = _worker(core, _answers("first"))
    for incident_id in ("INC-1", "INC-2", "INC-3", "INC-4"):
        module._incidents[incident_id] = _failed(incident_id)
    for incident_id, state in (("INC-1", IncidentState.AWAITING_APPROVAL),
                               ("INC-3", IncidentState.RESOLVED)):
        module._incidents[incident_id].state = state
        del module._incidents[incident_id].metadata[HANDOVER_PENDING]
    await module._hand_over_failed_incidents()
    assert core.escalations_sent == [("INC-2", "triage"), ("INC-4", "triage")]


async def test_a_saved_handover_of_an_unknown_agent_holds_nothing_back():
    """respond saves the names of its four agents; another is a damaged state."""
    core = _HandoverCore()
    module = _worker(core, _answers("first"))
    module._incidents["INC-1"] = _failed("INC-1", **{HANDOVER_PENDING: ["nonsense"]})
    module._incidents["INC-2"] = _failed("INC-2")
    with capture_logs() as logs:
        await module.process_cycle()
        await module.process_cycle()
    assert core.escalations_sent == [("INC-2", "triage")]
    assert ("respond_handover_failed", "INC-1", "nonsense") in [
        (e["event"], e.get("incident_id"), e.get("role")) for e in logs]


async def test_a_refusal_does_not_prolong_the_retention():
    core = _HandoverCore()
    core.refuse_from = {"*"}
    module = _worker(core, _answers("first"))
    module._incidents["INC-1"] = _failed("INC-1", updated_at="2026-01-01T00:00:00+00:00")
    await module.process_cycle()
    assert core.escalations_sent == [("INC-1", "triage")]
    assert module._incidents == {}


async def test_an_incident_past_retention_is_handed_over_before_it_is_dropped():
    """respond was down for longer than it keeps a failed incident."""
    core = _HandoverCore()
    module = _worker(core, _answers("first"))
    module._incidents["INC-1"] = _failed("INC-1", updated_at="2026-01-01T00:00:00+00:00")
    await module.process_cycle()
    assert core.escalations_sent == [("INC-1", "triage")]
    assert [v["subject"]["type"] for v in core.degraded()] == ["triage"]
    assert module._incidents == {}


async def test_a_late_case_opens_on_the_handover_of_a_triage_that_timed_out():
    """No breach verdict to anchor on (an infrastructure SLO) and no triage
    verdict: the case opens on the one written in triage's place."""
    core = _HandoverCore()
    core.refuse_from = {"*"}
    module = _slow(_worker(core, _answers("first")), TRIAGE)
    bare = copy.deepcopy(SNAPSHOT)
    bare["data"]["parent_ids"] = []
    await module._open_incident_from_snapshot(bare)
    await module._drive_active_incidents()
    incident = _incident(module)
    await module._hand_over_failed_incidents()
    await module._create_pending_cases()
    assert CASE_PENDING in incident.metadata
    assert core.cases == {}

    core.refuse_from = set()
    await module._hand_over_failed_incidents()
    await module._create_pending_cases()
    (verdict,) = core.degraded()
    (case,) = core.cases.values()
    assert case["underlying_verdict"] == verdict["id"]
    assert CASE_PENDING not in incident.metadata


async def test_an_incident_waiting_for_its_handover_does_not_hold_back_later_cases():
    core = _HandoverCore()
    core.refuse_from = {"INC-1", "INC-2"}
    module = _worker(core, _answers("first"))
    for incident_id in ("INC-1", "INC-2", "INC-3"):
        module._incidents[incident_id] = _failed(incident_id, **_CASE_WAITS)
        module._incidents[incident_id].trigger_verdict_ids = [f"csn-{incident_id}"]
    ready = module._incidents["INC-3"]
    await module._hand_over(ready)
    await module._hand_over_failed_incidents()
    await module._create_pending_cases()
    assert [c["underlying_verdict"] for c in core.cases.values()] == ready.verdict_chain
    assert [i for i, c in module._incidents.items() if CASE_PENDING in c.metadata] == [
        "INC-2", "INC-1"]


async def test_a_late_case_opens_in_the_cycle_its_triage_timed_out(monkeypatch):
    core = _HandoverCore()
    module = _slow(_worker(core, _answers("first")), TRIAGE)
    monkeypatch.setitem(SNAPSHOT["data"], "parent_ids", [])
    await module.process_cycle()
    (case,) = core.cases.values()
    assert case["underlying_verdict"] == core.degraded()[0]["id"]


async def test_an_incident_is_kept_from_when_it_failed():
    """Retention runs from the failure, not the opening, so a hand-over core
    refused is tried again however long the incident had waited before."""
    core = _HandoverCore()
    core.refuse_from = {"*"}
    module = _slow(_worker(core, _answers("first")), TRIAGE)
    await module._open_incident_from_snapshot(SNAPSHOT)
    incident = _incident(module)
    incident.updated_at = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    await module._drive_active_incidents()
    module._prune_terminal_incidents()
    assert list(module._incidents) == [incident.id]


async def test_a_handover_given_up_at_retention_is_logged():
    module = _worker(_HandoverCore(), _answers("first"))
    module._incidents["INC-1"] = _failed("INC-1", updated_at="2026-01-01T00:00:00+00:00",
                                         **_CASE_WAITS)
    settled = _failed("INC-2", updated_at="2026-01-01T00:00:00+00:00")
    del settled.metadata[HANDOVER_PENDING]
    module._incidents["INC-2"] = settled
    with capture_logs() as logs:
        module._prune_terminal_incidents()
    assert module._incidents == {}
    assert [(e["event"], e["incident_id"], e["case_id"], e.get("roles")) for e in logs] == [
        ("respond_handover_abandoned", "INC-1", "case-INC-1", ["triage"]),
        ("respond_case_create_abandoned", "INC-1", "case-INC-1", None)]


def test_the_agents_are_built_when_first_needed():
    module = RespondModule(client=_HandoverCore(), config=RespondConfig())
    agents = module._ensure_agents()
    assert set(agents) == set(AgentRole)
    assert module._ensure_agents() is agents
    assert module._ensure_coordinator()._agents is agents


@pytest.mark.parametrize("fail", ["timeout", "error"])
async def test_a_failure_is_saved_with_what_is_still_to_hand_over(tmp_path, fail):
    """The coordinator keeps its own store outside the worker: what it saves is
    the incident as it failed."""
    store = SQLiteContextStore(str(tmp_path / "incidents.db"))
    module = _worker(_HandoverCore(), _answers("first"))
    fault = {"timeout": _slow, "error": _raising}[fail]
    fault(module, TRIAGE)
    module._ensure_coordinator()._context_store = store
    incident = _failed("INC-1")
    incident.state, incident.error, incident.metadata = IncidentState.TRIGGERED, None, {}
    store.save(incident)
    await module._ensure_coordinator().run(incident)
    saved = store.load("INC-1")
    store.close()
    assert saved.state == IncidentState.FAILED
    assert saved.error == incident.error
    assert saved.error.split(":")[0] == {"timeout": "step_timeout", "error": "unrecoverable"}[fail]
    assert saved.metadata[HANDOVER_PENDING] == ["triage"]
