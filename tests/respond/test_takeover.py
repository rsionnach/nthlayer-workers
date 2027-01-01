"""A respond worker that repeats another's unsaved work [opensrm-vsgd].

Two modules share one core and nothing else: the second starts without the
first's state, as a standby does when the first stopped before saving. The
fake core answers a repeated id as nthlayer-core does (server.py
``_conflict_response`` and the ``duplicate: True`` replies, opensrm-rmf9):
200 for identical content, 409 ``duplicate`` otherwise.
"""
from __future__ import annotations

import copy
import json
import re
from unittest.mock import AsyncMock

import httpx
import pytest
from nthlayer_common.metrics import errors_total
from nthlayer_common.verdicts import create as verdict_create
from structlog.testing import capture_logs

from nthlayer_workers.correlate.session import CorrelationDomain, SessionWindow
from nthlayer_workers.correlate.worker import CorrelateSessionModule, verdict_to_event
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.context_store import result_from_dict
from nthlayer_workers.respond.safe_actions.registry import SafeAction, SafeActionRegistry
from nthlayer_workers.respond.types import (
    AgentRole,
    CommunicationResult,
    IncidentState,
    InvestigationResult,
)
from nthlayer_workers.respond.verdict_submission import Submission, submit_verdict_to_core
from nthlayer_workers.respond.worker import RespondModule
from nthlayer_workers.respond.worker_helpers import open_from_breach, open_from_snapshot
from tests.core_feed import NoFeed
from tests.respond.test_approval import _Core, _ok, _refused

BREACH = {
    "id": "vrd-breach-1", "created_at": "2026-12-27T12:00:00+00:00",
    "type": "quality_breach", "service": "fraud-detect",
    "subject": {"type": "agent_output", "service": "fraud-detect", "summary": "breach"},
    "metadata": {"custom": {}},
}
SNAPSHOT = {
    "id": "csn-1", "created_at": "2026-12-27T12:01:00+00:00",
    "kind": "correlation_snapshot", "service": "fraud-detect",
    "data": {
        "domain": {"service": "fraud-detect", "environment": "production"},
        "parent_ids": ["vrd-breach-1"], "affected_services": ["fraud-detect"],
        "blast_radius": [], "peak_severity": 0.9, "event_count": 1, "nl_summary": "s",
    },
}


class _SharedCore(NoFeed, _Core):
    def __init__(self) -> None:
        super().__init__()
        self.cases: dict[str, dict] = {}
        self.unreadable: set[str] = set()
        self.sources: set[str] = set()

    async def get_assessments(self, **_kw):
        return _ok([copy.deepcopy(SNAPSHOT)])

    async def get_manifest(self, _name):
        return _refused(404, "not_found")

    async def create_case(self, case):
        if case["id"] in self.cases:
            return _refused(409, "duplicate")
        self.cases[case["id"]] = case
        return _ok({"id": case["id"]}, status_code=201)

    async def get_verdict(self, verdict_id):
        if verdict_id in self.unreadable:
            return _refused(503, "unavailable")
        return await super().get_verdict(verdict_id)

    async def submit_verdict(self, envelope):
        self.sources.add(envelope["source"])
        verdict = envelope["data"]
        held = self.verdicts.get(verdict["id"])
        if held is not None:
            return _ok({"id": held["id"], "duplicate": True}) if held == verdict else (
                _refused(409, "duplicate"))
        return await super().submit_verdict(envelope)


def _answers(tag: str, *, action: str = "rollback", target: str = "fraud-detect") -> dict:
    """What the model says at each step; ``tag`` marks whose answer it is."""
    return {
        AgentRole.TRIAGE: {
            "severity": 1 if tag == "first" else 3, "blast_radius": [tag],
            "affected_slos": [], "assigned_team": tag, "reasoning": tag, "confidence": 0.9},
        AgentRole.INVESTIGATION: {
            "hypotheses": [{"description": f"{tag} {n}", "confidence": 0.8, "evidence": [tag],
                            "change_candidate": None} for n in (1, 2)],
            "root_cause": tag, "root_cause_confidence": 0.8, "reasoning": tag},
        AgentRole.COMMUNICATION: {
            "updates": [{"channel": channel, "content": tag, "update_type": "initial"}
                        for channel in ("status_page", "slack")],
            "reasoning": tag, "confidence": 0.7},
        AgentRole.REMEDIATION: {
            "proposed_action": action, "target": target, "risk_assessment": tag,
            "requires_human_approval": True, "reasoning": tag, "confidence": 0.8},
    }


def _worker(core: _SharedCore, answers: dict) -> RespondModule:
    module = RespondModule(
        client=core,  # type: ignore[arg-type]
        config=RespondConfig(cycle_interval_seconds=1.0, terminal_retention_seconds=3600.0),
        deployment_id="site-7",
    )
    module._agents = module._build_agents()
    for role, agent in module._agents.items():
        agent._call_model_structured = AsyncMock(return_value=json.dumps(answers[role]))
    return module


def _incident(module: RespondModule):
    (incident,) = module._incidents.values()
    return incident


async def test_a_takeover_writes_nothing_twice_and_goes_on_from_the_stored_answers():
    core = _SharedCore()
    first = _worker(core, _answers("first"))
    await first.process_cycle()
    stored = copy.deepcopy(core.verdicts)
    # triage, then investigation and communication, then remediation
    assert len(stored) == 4
    assert all(re.fullmatch(r"vrd-[0-9a-f]{16}", i) for i in stored)
    assert all("site-7" in source for source in core.sources)
    (proposal,) = [v for v in stored.values() if v["type"] == "remediation"]
    custom = proposal["metadata"]["custom"]
    assert (custom["proposed_action"], custom["target"]) == ("rollback", "fraud-detect")
    assert len(_incident(first).investigation.hypotheses) == 2
    assert len(_incident(first).communication.updates_sent) == 2

    second = _worker(core, _answers("second", action="scale_up", target="payment-api"))
    await second.process_cycle()

    assert core.verdicts == stored
    assert len(core.cases) == 1
    before, after = _incident(first), _incident(second)
    assert after.id == before.id
    assert after.state == before.state == IncidentState.AWAITING_APPROVAL
    assert after.verdict_chain == before.verdict_chain
    for role in AgentRole:
        assert getattr(after, role.value) == getattr(before, role.value), role
    assert after.remediation.proposed_action == "rollback"


async def test_an_action_the_first_worker_ran_is_not_run_again():
    """An action that needs no approval runs once: the worker that finds the
    proposal stored cannot tell whether it ran, so it waits for a person."""
    ran: list[str] = []

    async def run(target, context, **_kwargs) -> dict:
        ran.append(target)
        return {"success": True, "detail": "done", "verified": True}

    core = _SharedCore()
    modules = []
    for tag in ("first", "second"):
        answers = _answers(tag, action="restart_canary")
        answers[AgentRole.REMEDIATION]["requires_human_approval"] = False
        module = _worker(core, answers)
        registry = SafeActionRegistry()
        registry.register(SafeAction(
            name="restart_canary", description="d", target_type="service",
            requires_approval=False, cooldown_seconds=0, handler=run))
        module._agents[AgentRole.REMEDIATION]._registry = registry
        await module.process_cycle()
        modules.append(module)

    assert ran == ["fraud-detect"]
    assert _incident(modules[0]).remediation.executed is True
    assert _incident(modules[1]).state == IncidentState.AWAITING_APPROVAL
    assert _incident(modules[1]).remediation.executed is False


async def test_a_stored_remediation_with_no_action_waits_for_nobody():
    """There is nothing to approve or reject, so waiting would never end."""
    core = _SharedCore()
    modules = []
    for tag in ("first", "second"):
        answers = _answers(tag)
        answers[AgentRole.REMEDIATION].update(
            proposed_action=None, target=None, requires_human_approval=False)
        modules.append(_worker(core, answers))
        await modules[-1].process_cycle()
    first, second = (_incident(m) for m in modules)
    assert second.remediation == first.remediation
    assert second.state == first.state == IncidentState.RESOLVED


@pytest.mark.parametrize("role", [
    AgentRole.TRIAGE, AgentRole.INVESTIGATION, AgentRole.COMMUNICATION, AgentRole.REMEDIATION,
])
async def test_an_incident_waits_while_the_stored_verdict_cannot_be_read(role):
    core = _SharedCore()
    first = _worker(core, _answers("first"))
    await first.process_cycle()
    stored = copy.deepcopy(core.verdicts)
    (held,) = [i for i, v in stored.items() if v["type"] == role.value]
    core.unreadable = {held}

    second = _worker(core, _answers("second"))
    await second.process_cycle()
    await second.process_cycle()
    waiting = _incident(second)
    assert waiting.state not in (IncidentState.AWAITING_APPROVAL, IncidentState.FAILED,
                                 IncidentState.ESCALATED, IncidentState.RESOLVED)
    assert getattr(waiting, role.value) is None  # not the answer core does not hold
    assert core.verdicts == stored  # no degraded verdict either

    core.unreadable = set()
    await second.process_cycle()
    assert _incident(second).state == IncidentState.AWAITING_APPROVAL
    for each in AgentRole:
        assert getattr(_incident(second), each.value) == (
            getattr(_incident(first), each.value)), each
    chain = _incident(second).verdict_chain
    assert sorted(chain) == sorted(stored)
    assert len(chain) == len(set(chain))
    assert chain[-1] == _incident(first).verdict_chain[-1]


def _read_errors() -> float:
    return errors_total.labels(component="respond", error_type="verdict_read")._value.get()


@pytest.mark.parametrize("answer", [
    _refused(503, "unavailable"), _refused(0, "connection_failed"), _refused(404, "not_found"),
    # The client lets these through (nthlayer-common ``_request``).
    httpx.ReadError("dropped"), httpx.RemoteProtocolError("Server disconnected"),
    httpx.DecodingError("damaged body")],  # not a TransportError, as those are
    ids=["503", "no-answer", "404", "ReadError", "RemoteProtocolError", "DecodingError"])
@pytest.mark.parametrize("role", [
    AgentRole.TRIAGE, AgentRole.INVESTIGATION, AgentRole.COMMUNICATION, AgentRole.REMEDIATION,
])
async def test_a_stored_verdict_that_cannot_be_read_is_counted_and_waited_for(role, answer):
    core = _SharedCore()
    await _worker(core, _answers("first")).process_cycle()
    stored = copy.deepcopy(core.verdicts)
    (held,) = [i for i, v in stored.items() if v["type"] == role.value]
    read = core.get_verdict

    async def fails(verdict_id):
        if verdict_id != held:
            return await read(verdict_id)
        if isinstance(answer, Exception):
            raise answer
        return answer

    core.get_verdict = fails
    module = _worker(core, _answers("second"))
    before = _read_errors()
    for n in (1, 2):  # the first time by its own answer, then by the kept one
        with capture_logs() as logs:
            await module.process_cycle()
        assert _read_errors() == before + n
        (waits,) = [e for e in logs if e["event"] == "step_waits_for_core"]
        why = (f"0 {answer!r}" if isinstance(answer, Exception)
               else f"{answer.status_code} {answer.error}")
        assert (waits["reason"], waits["error"]) == ("StoredVerdictUnreadable", f"{held}: {why}")
    assert core.verdicts == stored  # no degraded verdict

    core.get_verdict = read
    await module.process_cycle()
    assert _read_errors() == before + 2
    assert getattr(_incident(module), role.value) is not None
    assert core.verdicts == stored


async def test_waiting_does_not_repeat_updates_the_step_began_with():
    """A worker stopped inside the parallel step can save its communication
    updates with the step not completed, so the step starts with them."""
    core = _SharedCore()
    first = _worker(core, _answers("first"))
    await first.process_cycle()
    (held,) = [i for i, v in core.verdicts.items() if v["type"] == "investigation"]
    core.unreadable = {held}

    second = _worker(core, _answers("second"))
    second._incidents = dict(first._incidents)
    incident = _incident(second)
    incident.state, incident.last_completed_step_index = IncidentState.INVESTIGATING, 0
    began_with = copy.deepcopy(incident.communication)
    for _ in range(3):
        await second.process_cycle()
        assert incident.communication == began_with


async def test_a_fault_of_ours_in_that_read_is_handed_to_a_person():
    """Waiting does not mend what is not core's or the connection's."""
    core = _SharedCore()
    await _worker(core, _answers("first")).process_cycle()
    stored = set(core.verdicts)

    async def broken(verdict_id):
        raise RuntimeError("a bug")

    core.get_verdict = broken
    before = _read_errors()
    module = _worker(core, _answers("second"))
    await module.process_cycle()
    assert _read_errors() == before
    assert set(core.verdicts) > stored  # the degraded verdicts
    assert _incident(module).state == IncidentState.ESCALATED


async def test_a_stored_verdict_without_a_result_is_handed_to_a_person():
    core = _SharedCore()
    await _worker(core, _answers("first")).process_cycle()
    (triage,) = [v for v in core.verdicts.values() if v["type"] == "triage"]
    del triage["metadata"]["custom"]["result"]

    second = _worker(core, _answers("second"))
    await second.process_cycle()

    assert _incident(second).triage is None
    (degraded,) = [v for v in core.verdicts.values()
                   if v["type"] == "triage" and v["judgment"]["action"] == "escalate"]
    assert degraded["id"] != triage["id"]
    assert _incident(second).state == IncidentState.ESCALATED


async def test_the_two_communication_steps_have_different_ids():
    core = _SharedCore()
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    incident = _incident(module)
    agent = module._agents[AgentRole.COMMUNICATION]
    before = [i for i, v in core.verdicts.items() if v["type"] == "communication"]
    incident.last_completed_step_index = 2
    await agent.execute(incident)
    after = [i for i, v in core.verdicts.items() if v["type"] == "communication"]
    assert len(before) == 1 and len(after) == 2


async def test_two_incidents_do_not_share_verdict_ids():
    core = _SharedCore()
    module = _worker(core, _answers("first"))
    for breach_id in ("vrd-breach-1", "vrd-breach-2"):
        await module._open_incident_from_breach({**BREACH, "id": breach_id})
    one, two = module._incidents.values()
    await module._drive_active_incidents()
    assert len(one.verdict_chain) == len(two.verdict_chain) == 4
    assert not set(one.verdict_chain) & set(two.verdict_chain)


async def _record_approval_result(core, *, incident="INC-1", approval="vrd-approval-1",
                                  action="escalate", chain=()):
    module = _worker(core, _answers("first"))
    context = open_from_breach(BREACH, RespondConfig())
    context.id = incident
    context.verdict_chain = list(chain)
    await module._emit_approval_verdict(
        context, judgment_action=action, confidence=0.0, summary="s", reasoning="r",
        approval_id=approval, approved_by="operator-1", action="rollback", target=None)
    if context.verdict_chain == list(chain):
        return None
    *before, verdict_id = context.verdict_chain
    assert before == list(chain)
    return verdict_id


async def test_what_an_approval_led_to_is_recorded_once():
    core = _SharedCore()
    first = await _record_approval_result(core)
    assert re.fullmatch(r"vrd-[0-9a-f]{16}", first)
    assert await _record_approval_result(core) == first
    assert list(core.verdicts) == [first]
    assert all("site-7" in source for source in core.sources)
    others = [await _record_approval_result(core, incident="INC-2"),
              await _record_approval_result(core, approval="vrd-approval-2"),
              await _record_approval_result(core, action="approve")]
    assert len({first, *others}) == 4


@pytest.mark.parametrize("status", [422, 503])
async def test_an_approval_result_core_does_not_hold_is_not_in_the_chain(status):
    core = _SharedCore()

    async def not_taken(_envelope):
        return _refused(status, "x")
    core.submit_verdict = not_taken
    assert await _record_approval_result(core, chain=["vrd-triage", "vrd-rem-1"]) is None


async def test_without_an_approval_the_remediation_verdict_sets_the_id():
    core = _SharedCore()
    first = await _record_approval_result(core, approval=None, chain=["vrd-triage", "vrd-rem-1"])
    assert await _record_approval_result(core, approval=None, chain=["vrd-triage", "vrd-rem-1"]) == first
    assert list(core.verdicts) == [first]
    assert core.verdicts[first]["parent_ids"] == ["vrd-rem-1"]
    assert await _record_approval_result(core, approval=None, chain=["vrd-triage", "vrd-rem-2"]) != first


@pytest.mark.parametrize(("reply", "expected"), [
    (_ok({"id": "v"}, status_code=201), Submission.STORED),
    (_ok({"id": "v", "duplicate": True}), Submission.STORED),
    (_refused(409, "duplicate"), Submission.ALREADY_STORED),
    (_refused(409, "conflict"), Submission.FAILED),
    (_refused(503, "unavailable"), Submission.FAILED),
])
async def test_what_each_answer_from_core_means(reply, expected):
    client = AsyncMock()
    client.submit_verdict = AsyncMock(return_value=reply)
    verdict = verdict_create(
        subject={"type": "triage", "ref": "INC-1", "summary": "s"},
        judgment={"action": "flag", "confidence": 0.5, "reasoning": "r"},
        producer={"system": "nthlayer-respond"})
    assert await submit_verdict_to_core(client, verdict) is expected


@pytest.mark.parametrize(("role", "expected"), [
    (AgentRole.INVESTIGATION, InvestigationResult([], None, 0.0, "", None)),
    (AgentRole.COMMUNICATION, CommunicationResult([], "", None)),
])
def test_a_stored_result_with_fields_missing_reads_as_empty(role, expected):
    assert result_from_dict(role, {}) == expected


def test_the_first_breach_without_an_incident_sets_the_id():
    config = RespondConfig()
    both = {**SNAPSHOT, "data": {**SNAPSHOT["data"],
                                 "parent_ids": ["vrd-breach-1", "vrd-breach-2"]}}
    one = open_from_breach(BREACH, config).id
    two = open_from_breach({**BREACH, "id": "vrd-breach-2"}, config).id
    assert open_from_snapshot(both, config).id == one
    assert open_from_snapshot(both, config, covered={"vrd-breach-1"}).id == two


def test_an_incident_has_one_id_from_either_trigger():
    config = RespondConfig()
    from_snapshot = open_from_snapshot(SNAPSHOT, config)
    assert open_from_breach(BREACH, config).id == from_snapshot.id
    other = {**SNAPSHOT, "data": {**SNAPSHOT["data"], "parent_ids": ["vrd-breach-2"]}}
    assert open_from_snapshot(other, config).id != from_snapshot.id


@pytest.mark.parametrize("breach", [
    BREACH, {**BREACH, "service": None}, {**BREACH, "service": None, "subject": None},
    {**BREACH, "service": None, "subject": "fraud-detect"},
])
async def test_the_fallback_and_correlates_snapshot_name_one_service(breach):
    event = verdict_to_event(breach)
    client = AsyncMock()
    client.get_changes = AsyncMock(return_value=_ok([]))
    client.get_manifest = AsyncMock(return_value=_refused(404, "not_found"))
    window = SessionWindow(domain=CorrelationDomain(event.service, event.environment))
    window.events = [event]
    snapshot = await CorrelateSessionModule(client=client)._build_snapshot(window)
    config = RespondConfig()
    assert open_from_snapshot(snapshot, config).id == open_from_breach(breach, config).id


def test_a_snapshot_without_breaches_gives_its_own_id():
    config = RespondConfig()
    bare = {**SNAPSHOT, "data": {**SNAPSHOT["data"], "parent_ids": []}}
    assert open_from_snapshot(bare, config).id == open_from_snapshot(bare, config).id
    assert open_from_snapshot({**bare, "id": "csn-2"}, config).id != (
        open_from_snapshot(bare, config).id)


async def test_a_snapshot_of_a_breach_already_open_and_a_new_one_opens_another():
    """Without ``covered`` the second incident would replace the first."""
    core = _SharedCore()
    module = _worker(core, _answers("first"))
    opened = await module._open_incident_from_breach(BREACH)
    both = {**SNAPSHOT, "data": {**SNAPSHOT["data"],
                                 "parent_ids": ["vrd-breach-1", "vrd-breach-2"]}}
    second = await module._open_incident_from_snapshot(both)
    assert second != opened
    assert set(module._incidents) == {opened, second}
    assert len(core.cases) == 2
