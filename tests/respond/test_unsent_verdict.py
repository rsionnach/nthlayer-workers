"""An incident does not go on from a verdict core does not hold [opensrm-nn18m].

Core may be down when an agent has answered: the answer is kept with the
incident and sent again, and the step waits. Core may also refuse the verdict
itself (422 ``verdict_invalid``, nthlayer-core ``post_verdict``): sending it
again cannot help, so a person takes over.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from nthlayer_common.api_client import APIResult
from nthlayer_common.metrics import errors_total
from structlog.testing import capture_logs

from nthlayer_workers.respond.coordinator import HANDOVER_PENDING
from nthlayer_workers.respond.safe_actions.registry import SafeAction, SafeActionRegistry
from nthlayer_workers.respond.types import AgentRole, IncidentState
from nthlayer_workers.respond.verdict_submission import (
    STEP_VERDICTS,
    Submission,
    VerdictRefused,
)
from tests.respond.test_approval import _refused
from tests.respond.test_failed_handover import _slow
from tests.respond.test_takeover import _answers, _incident, _SharedCore, _worker

TRIAGE, INVESTIGATION = AgentRole.TRIAGE, AgentRole.INVESTIGATION
COMMUNICATION, REMEDIATION = AgentRole.COMMUNICATION, AgentRole.REMEDIATION
ROLES = [TRIAGE, INVESTIGATION, COMMUNICATION, REMEDIATION]
# The states a step that waits leaves the incident in: the step's own.
WAITING_IN = {TRIAGE: IncidentState.TRIAGING, INVESTIGATION: IncidentState.INVESTIGATING,
              COMMUNICATION: IncidentState.INVESTIGATING,
              REMEDIATION: IncidentState.REMEDIATING}


# Core takes the connection and never answers. The client gives up only after
# its retries, later than a step may take (nthlayer-common ``_request``).
HANGS = object()


class _DroppingCore(_SharedCore):
    """A core that gives ``answers[(agent, action)]`` to that verdict, for as
    long as it is set: a refusal, or an exception the client raises."""

    def __init__(self) -> None:
        super().__init__()
        self.answers: dict[tuple[str, str], object] = {}
        self.sent: list[tuple[str, str, str]] = []
        self.bodies: list[dict] = []

    async def submit_verdict(self, envelope):
        verdict = envelope["data"]
        key = (verdict["subject"]["type"], verdict["judgment"]["action"])
        self.sent.append((*key, verdict["id"]))
        self.bodies.append(json.loads(json.dumps(verdict)))
        answer = self.answers.get(key)
        if answer is HANGS:
            await asyncio.sleep(0.6)
            return _refused(0, "connection_failed")
        if isinstance(answer, Exception):
            raise answer
        return answer or await super().submit_verdict(envelope)

    def sent_ids(self, role, action) -> list[str]:
        return [vid for r, a, vid in self.sent if (r, a) == (role.value, action)]

    def assert_sent_again_unchanged(self, role, action, times) -> None:
        """Its parents and its time too: what a person reads is what was answered."""
        bodies = [b for b in self.bodies
                  if (b["subject"]["type"], b["judgment"]["action"]) == (role.value, action)]
        assert len(bodies) == times
        assert bodies[0]["parent_ids"]
        assert all(body == bodies[0] for body in bodies)

    def held(self) -> list[tuple[str, str]]:
        return [(v["subject"]["type"], v["judgment"]["action"]) for v in self.verdicts.values()]


def _calls(module, role) -> int:
    return module._agents[role]._call_model_structured.await_count


def _submit_errors() -> float:
    return errors_total.labels(component="respond", error_type="verdict_submit")._value.get()


def _failing(module, *roles):
    """The model of these agents answers with an error: a degraded verdict."""
    for role in roles:
        module._agents[role]._call_model_structured.side_effect = RuntimeError("model down")
    return module


# Core's own answers to POST /verdicts are 401, 403 and 500 (nthlayer-core auth.py,
# server.py). A proxy before it can give the other statuses, the client gives 0, and
# lets the httpx errors other than a failed connect or a timeout through.
_DOWN = [_refused(503, "unavailable"), _refused(0, "connection_failed"), _refused(429, "busy"),
         _refused(500, "http_500"), _refused(401, "unauthorized"), _refused(403, "forbidden"),
         _refused(404, "not_found"), _refused(409, "conflict"), httpx.ReadError("dropped"),
         httpx.RemoteProtocolError("Server disconnected without sending a response."),
         httpx.DecodingError("not gzip")]


@pytest.mark.parametrize("role", ROLES)
async def test_a_step_waits_until_core_takes_its_verdict(role):
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    for _ in range(3):
        await module.process_cycle()
        incident = _incident(module)
        assert incident.state == WAITING_IN[role]
        assert (role.value, "flag") not in core.held()
        assert incident.verdict_chain == list(core.verdicts)
        assert HANDOVER_PENDING not in incident.metadata
    # The answer is kept: the model is not asked again, and the verdict is the same.
    assert _calls(module, role) == 1

    core.answers = {}
    await module.process_cycle()
    core.assert_sent_again_unchanged(role, "flag", times=4)
    incident = _incident(module)
    assert incident.state == IncidentState.AWAITING_APPROVAL
    assert _calls(module, role) == 1
    assert sorted(core.held()) == sorted((r.value, "flag") for r in ROLES)
    assert incident.verdict_chain == list(core.verdicts)
    assert STEP_VERDICTS not in incident.metadata
    # What a person decides on is the newest, and it is in core.
    assert core.verdicts[incident.verdict_chain[-1]]["subject"]["type"] == "remediation"
    assert {v["subject"]["type"]: (v["judgment"]["confidence"], v["judgment"]["reasoning"])
            for v in core.verdicts.values()} == {
        "triage": (0.9, "first"), "investigation": (0.8, "first"),
        "communication": (0.7, "first"), "remediation": (0.8, "first")}
    assert all("respond" in source for source in core.sources)
    # The kept answer is used, not just stored.
    assert incident.triage.assigned_team == "first"
    assert incident.investigation.root_cause == "first"
    assert len(incident.communication.updates_sent) == 2
    assert incident.remediation.proposed_action == "rollback"


@pytest.mark.parametrize(
    "answer", _DOWN, ids=lambda a: str(getattr(a, "status_code", type(a).__name__)))
async def test_any_other_failure_than_a_refusal_is_waited_out(answer):
    core = _DroppingCore()
    core.answers[("triage", "flag")] = answer
    module = _worker(core, _answers("first"))
    counted = _submit_errors()
    with capture_logs() as logs:
        await module.process_cycle()
    assert _submit_errors() == counted + 1
    assert _incident(module).state == IncidentState.TRIAGING
    assert core.held() == []
    (failed,) = [e for e in logs if e["event"] == "respond_verdict_submit_failed"]
    assert failed["verdict_id"] == core.sent[0][2]
    assert failed["status_code"] == getattr(answer, "status_code", 0)
    assert failed["error"] == (
        repr(answer) if isinstance(answer, Exception) else answer.error)
    (waits,) = [e for e in logs if e["event"] == "step_waits_for_core"]
    assert (waits["incident"], waits["reason"], waits["error"], waits["log_level"]) == (
        _incident(module).id, "VerdictNotStored", core.sent[0][2], "warning")
    core.answers = {}
    await module.process_cycle()
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL


async def test_a_kept_verdict_survives_a_restart():
    core = _DroppingCore()
    core.answers[("remediation", "flag")] = _refused(503, "unavailable")
    first = _worker(core, _answers("first"))
    await first.process_cycle()
    state = json.loads(json.dumps(await first.get_state()))
    core.answers = {}
    second = _worker(core, _answers("second", action="scale_up"))
    await second.restore_state(state)
    await second.process_cycle()
    incident = _incident(second)
    assert incident.state == IncidentState.AWAITING_APPROVAL
    assert _calls(second, REMEDIATION) == 0
    core.assert_sent_again_unchanged(REMEDIATION, "flag", times=2)
    assert incident.remediation.proposed_action == "rollback"
    assert core.verdicts[incident.verdict_chain[-1]]["metadata"]["custom"][
        "proposed_action"] == "rollback"


@pytest.mark.parametrize("second", ["answers", "errors", "slow"])
@pytest.mark.parametrize("role", [INVESTIGATION, COMMUNICATION])
async def test_an_agent_that_has_answered_is_not_asked_again(role, second):
    """Whatever its model would do the second time, core holds its answer."""
    other = COMMUNICATION if role is INVESTIGATION else INVESTIGATION
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    assert core.held() == [("triage", "flag"), (other.value, "flag")]
    model = module._agents[other]._call_model_structured
    if second == "errors":
        _failing(module, other)
    if second == "slow":
        _impatient(_slow(module, other))
    for _ in range(2):
        await module.process_cycle()
    core.answers = {}
    await module.process_cycle()
    assert model.await_count == 1
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    assert sorted(core.held()) == sorted((r.value, "flag") for r in ROLES)
    assert len(_incident(module).verdict_chain) == 4
    assert _incident(module).investigation.root_cause == "first"
    assert len(_incident(module).communication.updates_sent) == 2


@pytest.mark.parametrize("role", ROLES)
async def test_a_degraded_verdict_core_did_not_take_is_sent_again(role):
    core = _DroppingCore()
    core.answers[(role.value, "escalate")] = _refused(503, "unavailable")
    module = _failing(_worker(core, _answers("first")), role)
    await module.process_cycle()
    await module.process_cycle()
    assert _incident(module).state == WAITING_IN[role]
    assert (role.value, "escalate") not in core.held()
    core.answers = {}
    await module.process_cycle()
    incident = _incident(module)
    assert core.held().count((role.value, "escalate")) == 1
    assert incident.state in {IncidentState.ESCALATED, IncidentState.RESOLVED}
    assert _calls(module, role) == 1
    core.assert_sent_again_unchanged(role, "escalate", times=3)
    assert STEP_VERDICTS not in incident.metadata


async def test_both_agents_of_a_step_keep_their_verdicts():
    core = _DroppingCore()
    for role in (INVESTIGATION, COMMUNICATION):
        core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    for _ in range(2):
        await module.process_cycle()
    assert set(_incident(module).metadata[STEP_VERDICTS]) == {"investigation", "communication"}
    del core.answers[("investigation", "flag")]
    await module.process_cycle()
    assert core.held() == [("triage", "flag"), ("investigation", "flag")]
    core.answers = {}
    await module.process_cycle()
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    assert len(core.verdicts) == 4
    assert _calls(module, INVESTIGATION) == _calls(module, COMMUNICATION) == 1


async def test_what_follows_an_answer_follows_a_kept_one_too():
    answers = _answers("first")
    answers[REMEDIATION]["autonomy_reduction"] = {
        "recommended": True, "target_agent": "fraud-model", "reason": "drift"}
    core = _DroppingCore()
    core.answers[("remediation", "flag")] = _refused(503, "unavailable")
    module = _worker(core, answers)
    reported = []
    module._agents[REMEDIATION]._autonomy_reduction_not_applied = (
        lambda **said: reported.append((said["agent_name"], said["reason"])))
    await module.process_cycle()
    assert reported == []
    core.answers = {}
    await module.process_cycle()
    assert reported == [("fraud-model", "drift")]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(("status", "error", "detail"), [
    # As core sends them (server.py ``_unwrap_envelope`` and ``post_verdict``).
    (400, "envelope_invalid", "envelope 'data' must be a JSON object"),
    (422, "verdict_invalid", {"fields": ["type"]}),
    # From a proxy with a body limit: text, which the client gives as the error.
    (413, "<html>413 Request Entity Too Large</html>", None),
], ids=["400", "422", "413"])
async def test_a_verdict_core_refuses_becomes_a_degraded_one(role, status, error, detail):
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = APIResult(
        ok=False, status_code=status, error=error, detail=detail)
    module = _worker(core, _answers("first"))
    counted = _submit_errors()
    with capture_logs() as logs:
        await module.process_cycle()
    assert _submit_errors() == counted + 1
    (refused,) = [e for e in logs if e["event"] == "respond_verdict_submit_failed"]
    assert (refused["status_code"], refused["error"], refused["detail"]) == (
        status, error, detail)
    (failed,) = [e for e in logs if e["event"] == "agent_execute_failed"]
    assert failed["role"] == role.value
    assert isinstance(failed["exc_info"], VerdictRefused)
    assert failed["error"] == str(failed["exc_info"])
    incident = _incident(module)
    assert (role.value, "escalate") in core.held()
    assert (role.value, "flag") not in core.held()
    assert STEP_VERDICTS not in incident.metadata
    assert incident.verdict_chain == list(core.verdicts)
    # The refused answer is not acted on.
    assert getattr(incident, role.value) is None
    (degraded,) = [v for v in core.verdicts.values() if v["judgment"]["action"] == "escalate"]
    assert degraded["judgment"]["tags"] == ["degraded", "human-takeover-required"]
    assert degraded["judgment"]["reasoning"] == (
        f"Agent operating in degraded mode: core refused verdict {core.sent_ids(role, 'flag')[0]}")


@pytest.mark.parametrize("role", ROLES)
async def test_a_kept_verdict_core_then_refuses_ends_as_one_refused_at_once(role):
    ends = []
    for waits_first in (False, True):
        core = _DroppingCore()
        module = _worker(core, _answers("first"))
        if waits_first:
            core.answers[(role.value, "flag")] = _refused(503, "unavailable")
            await module.process_cycle()
        core.answers[(role.value, "flag")] = _refused(422, "verdict_invalid")
        await module.process_cycle()
        incident = _incident(module)
        ends.append((incident.state, incident.error, sorted(core.held()), dict(incident.metadata)))
        assert (role.value, "escalate") in core.held()
        assert getattr(incident, role.value) is None
    assert ends[0] == ends[1]
    assert ends[0][0] != IncidentState.FAILED


@pytest.mark.parametrize("role", [INVESTIGATION, COMMUNICATION])
async def test_the_other_agent_of_a_step_ends_before_the_step_waits(role):
    """Left running, it would act on the incident after its cycle."""
    other = COMMUNICATION if role is INVESTIGATION else INVESTIGATION
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    model = module._agents[other]._call_model_structured
    answer = model.return_value

    async def slowly(*args, **kwargs):
        await asyncio.sleep(0.05)
        return answer
    model.side_effect = slowly
    await module.process_cycle()
    assert core.held() == [("triage", "flag"), (other.value, "flag")]


@pytest.mark.parametrize("role", ROLES)
async def test_an_agent_core_takes_nothing_from_is_handed_over_until_it_does(role):
    """Both its verdicts are refused: the incident fails, for that agent alone."""
    core = _DroppingCore()
    for action in ("flag", "escalate"):
        core.answers[(role.value, action)] = _refused(422, "verdict_invalid")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    incident = _incident(module)
    assert incident.state == IncidentState.FAILED
    assert incident.error == (
        f"verdict_refused: core refused verdict {core.sent_ids(role, 'escalate')[0]}")
    assert incident.metadata[HANDOVER_PENDING] == [role.value]
    assert role.value not in incident.metadata[STEP_VERDICTS]
    core.answers = {}
    await module.process_cycle()
    assert core.held()[-1] == (role.value, "escalate")
    assert HANDOVER_PENDING not in incident.metadata


@pytest.mark.parametrize("role", [INVESTIGATION, COMMUNICATION])
async def test_an_answer_kept_when_its_step_runs_out_of_time_is_handed_over(role):
    """The kept answer goes to core, not a degraded one in its place."""
    other = COMMUNICATION if role is INVESTIGATION else INVESTIGATION
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _slow(_worker(core, _answers("first")), other)
    await module.process_cycle()
    incident = _incident(module)
    assert incident.state == IncidentState.FAILED
    assert role.value in incident.metadata[HANDOVER_PENDING]
    core.answers = {}
    await module.process_cycle()
    assert set(core.held()) == {
        ("triage", "flag"), (role.value, "flag"), (other.value, "escalate")}
    # In the step, in the hand-over of that cycle, and in the next one's.
    core.assert_sent_again_unchanged(role, "flag", times=3)
    assert HANDOVER_PENDING not in incident.metadata
    assert STEP_VERDICTS not in incident.metadata


@pytest.mark.parametrize("role", [INVESTIGATION, COMMUNICATION])
async def test_a_kept_verdict_refused_later_fails_its_agent_alone(role):
    """The other agent of the step had answered, and core holds that."""
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    for action in ("flag", "escalate"):
        core.answers[(role.value, action)] = _refused(422, "verdict_invalid")
    with capture_logs() as logs:
        await module.process_cycle()
    incident = _incident(module)
    assert incident.state == IncidentState.FAILED
    assert incident.metadata[HANDOVER_PENDING] == [role.value]
    # The other one has nothing to hand over.
    assert "respond_agent_handed_over" not in [e["event"] for e in logs]


async def test_an_agent_core_refuses_for_good_does_not_hold_back_the_other():
    core = _DroppingCore()
    for action in ("flag", "escalate"):
        core.answers[("investigation", action)] = _refused(422, "verdict_invalid")
    core.answers[("communication", "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    incident = _incident(module)
    assert incident.metadata[HANDOVER_PENDING] == ["investigation", "communication"]
    del core.answers[("communication", "flag")]
    for _ in range(2):
        await module.process_cycle()
        assert core.held() == [("triage", "flag"), ("communication", "flag")]
        assert incident.metadata[HANDOVER_PENDING] == ["investigation"]
    core.answers = {}
    await module.process_cycle()
    assert core.held()[2:] == [("investigation", "escalate")]
    assert HANDOVER_PENDING not in incident.metadata
    assert STEP_VERDICTS not in incident.metadata


async def test_a_step_with_one_verdict_refused_and_one_waiting_hands_over_both():
    core = _DroppingCore()
    for action in ("flag", "escalate"):
        core.answers[("investigation", action)] = _refused(422, "verdict_invalid")
    core.answers[("communication", "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    incident = _incident(module)
    assert incident.state == IncidentState.FAILED
    assert incident.metadata[HANDOVER_PENDING] == ["investigation", "communication"]
    core.answers = {}
    await module.process_cycle()
    assert core.held() == [("triage", "flag"), ("investigation", "escalate"),
                           ("communication", "flag")]


@pytest.mark.parametrize("refused_now", [False, True], ids=["taken", "refused"])
async def test_a_kept_verdict_is_what_the_hand_over_sends_first(refused_now):
    core = _DroppingCore()
    core.answers[("investigation", "flag")] = _refused(503, "unavailable")
    module = _slow(_worker(core, _answers("first")), COMMUNICATION)
    await module.process_cycle()
    assert _incident(module).metadata[HANDOVER_PENDING] == ["investigation", "communication"]
    core.answers = {("investigation", "flag"): _refused(422, "verdict_invalid")} if refused_now else {}
    await module.process_cycle()
    assert core.held()[1:] == [("investigation", "escalate" if refused_now else "flag"),
                               ("communication", "escalate")]
    assert STEP_VERDICTS not in _incident(module).metadata


async def test_a_kept_degraded_verdict_is_handed_over_with_its_own_reason():
    """The model's error, not the timeout of the agent beside it."""
    core = _DroppingCore()
    core.answers[("investigation", "escalate")] = _refused(503, "unavailable")
    module = _slow(_failing(_worker(core, _answers("first")), INVESTIGATION), COMMUNICATION)
    await module.process_cycle()
    assert _incident(module).state == IncidentState.FAILED
    core.answers = {}
    await module.process_cycle()
    reasons = {v["subject"]["type"]: v["judgment"]["reasoning"] for v in core.verdicts.values()}
    assert reasons["investigation"] == "Agent operating in degraded mode: model down"
    assert "step_timeout" in reasons["communication"]


async def test_a_hand_over_core_does_not_take_keeps_the_verdict_for_the_next_cycle():
    core = _DroppingCore()
    core.answers[("investigation", "flag")] = _refused(503, "unavailable")
    module = _slow(_worker(core, _answers("first")), COMMUNICATION)
    with capture_logs() as logs:
        for _ in range(3):
            await module.process_cycle()
            incident = _incident(module)
            assert incident.metadata[HANDOVER_PENDING] == ["investigation", "communication"]
            assert list(incident.metadata[STEP_VERDICTS]) == ["investigation"]
            assert core.held() == [("triage", "flag")]
    # Core's answer is no error of the hand-over itself.
    assert "respond_handover_failed" not in [e["event"] for e in logs]
    core.answers = {}
    await module.process_cycle()
    assert core.held()[1:] == [("investigation", "flag"), ("communication", "escalate")]


@pytest.mark.parametrize("damaged", [{"id": "vrd-x"}, {}, "text", 5], ids=str)
async def test_a_kept_verdict_restored_damaged_is_asked_for_again(damaged):
    core = _DroppingCore()
    core.answers[("triage", "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    core.answers = {}
    _incident(module).metadata[STEP_VERDICTS]["triage"] = damaged
    with capture_logs() as logs:
        await module.process_cycle()
    (event,) = [e for e in logs if e["event"] == "kept_verdict_unreadable"]
    assert (event["log_level"], event["exc_info"]) == ("warning", True)
    assert (event["role"], event["incident"]) == ("triage", _incident(module).id)
    assert _calls(module, TRIAGE) == 2
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    assert STEP_VERDICTS not in _incident(module).metadata


@pytest.mark.parametrize("role", [INVESTIGATION, COMMUNICATION])
async def test_a_damaged_kept_verdict_leaves_the_other_agents_alone(role):
    other = COMMUNICATION if role is INVESTIGATION else INVESTIGATION
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    core.answers = {}
    _incident(module).metadata[STEP_VERDICTS][role.value] = {"id": "vrd-x"}
    await module.process_cycle()
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    assert (_calls(module, role), _calls(module, other)) == (2, 1)


async def test_a_damaged_kept_verdict_does_not_hold_back_the_hand_over():
    core = _DroppingCore()
    core.answers[("investigation", "flag")] = _refused(503, "unavailable")
    module = _slow(_worker(core, _answers("first")), COMMUNICATION)
    await module.process_cycle()
    incident = _incident(module)
    assert incident.metadata[HANDOVER_PENDING] == ["investigation", "communication"]
    incident.metadata[STEP_VERDICTS]["investigation"] = {"id": "vrd-x"}
    core.answers = {}
    await module.process_cycle()
    assert core.held()[1:] == [("investigation", "escalate"), ("communication", "escalate")]
    assert HANDOVER_PENDING not in incident.metadata


async def test_an_answer_that_cannot_be_encoded_is_not_waited_for():
    """No later cycle could send it: httpx refuses a NaN (``json.dumps`` with
    ``allow_nan=False``), so a person takes over."""
    answers = _answers("first")
    answers[TRIAGE]["confidence"] = float("nan")
    core = _DroppingCore()
    core.answers[("triage", "flag")] = ValueError("Out of range float values")
    module = _worker(core, answers)
    await module.process_cycle()
    assert core.held()[0] == ("triage", "escalate")
    assert _incident(module).state != IncidentState.TRIAGING


@pytest.mark.parametrize("fails", ["raises", "refused"])
async def test_an_incident_whose_hand_over_fails_goes_last(fails):
    core = _DroppingCore()
    module = _slow(_worker(core, _answers("first")), TRIAGE)
    first, second = [await module._open_incident_from_breach(_breach(n)) for n in (1, 2)]
    await module._drive_active_incidents()
    module._incidents[first].metadata[HANDOVER_PENDING] = ["triage", "remediation"]
    agent, tried = module._agents[TRIAGE], []
    write = agent.hand_over

    async def not_for_the_first(context, reason):
        tried.append(context.id)
        if context.id != first:
            return await write(context, reason)
        if fails == "raises":
            raise RuntimeError("unexpected")
        return Submission.REFUSED
    agent.hand_over = not_for_the_first
    await module._hand_over_failed_incidents()
    assert tried == [first]
    assert list(module._incidents) == [second, first]
    # An error may be core's, so nothing more is tried; a refusal is that verdict's.
    assert core.held() == ([] if fails == "raises" else [("remediation", "escalate")])
    await module._hand_over_failed_incidents()
    assert tried == [first, second, first]
    assert HANDOVER_PENDING not in module._incidents[second].metadata
    assert "triage" in module._incidents[first].metadata[HANDOVER_PENDING]


async def test_a_kept_verdict_another_worker_stored_is_read_back():
    """This worker lost its lease while it waited; the other one's answer stands."""
    core = _DroppingCore()
    core.answers[("triage", "flag")] = _refused(503, "unavailable")
    waiting = _worker(core, _answers("first"))
    await waiting.process_cycle()
    core.answers = {}
    await _worker(core, _answers("second")).process_cycle()
    with capture_logs() as logs:
        await waiting.process_cycle()
    assert core.sent[0][2] in [
        e["verdict_id"] for e in logs if e["event"] == "respond_verdict_already_stored"]
    assert _incident(waiting).triage.assigned_team == "second"
    assert len([1 for role, _ in core.held() if role == "triage"]) == 1


def _impatient(module):
    module.config.step_timeout_seconds = 0.2
    return module


@pytest.mark.parametrize("action", ["flag", "escalate"])
@pytest.mark.parametrize("role", ROLES)
async def test_a_core_that_never_answers_is_waited_for(role, action):
    """The step runs out of time on core, not on an agent."""
    core = _DroppingCore()
    core.answers[(role.value, action)] = HANGS
    module = _impatient(_worker(core, _answers("first")))
    if action == "escalate":
        _failing(module, role)
    for _ in range(2):
        with capture_logs() as logs:
            await module.process_cycle()
        incident = _incident(module)
        assert (incident.state, incident.error) == (WAITING_IN[role], None)
        assert HANDOVER_PENDING not in incident.metadata
        assert role.value in incident.metadata[STEP_VERDICTS]
        (waits,) = [e for e in logs if e["event"] == "step_waits_for_core"]
        assert (waits["incident"], waits["reason"]) == (incident.id, "TimeoutError")
    core.answers = {}
    await module.process_cycle()
    assert _calls(module, role) == 1
    assert core.held().count((role.value, action)) == 1
    assert STEP_VERDICTS not in _incident(module).metadata
    updates = _incident(module).communication
    assert updates is None or len(updates.updates_sent) in (0, 2)


async def test_a_step_waits_for_core_while_one_kept_verdict_of_two_hangs():
    core = _DroppingCore()
    for role in ("investigation", "communication"):
        core.answers[(role, "flag")] = HANGS
    module = _impatient(_worker(core, _answers("first")))
    await module.process_cycle()
    assert set(_incident(module).metadata[STEP_VERDICTS]) == {"investigation", "communication"}
    del core.answers[("investigation", "flag")]
    await module.process_cycle()
    assert _incident(module).state == IncidentState.INVESTIGATING
    assert core.held() == [("triage", "flag"), ("investigation", "flag")]


async def test_a_core_that_hangs_on_reading_a_stored_verdict_is_waited_for():
    core = _DroppingCore()
    await _worker(core, _answers("second")).process_cycle()
    module = _impatient(_worker(core, _answers("first")))
    read = core.get_verdict

    async def hangs(verdict_id):
        await asyncio.sleep(0.6)
        return _refused(0, "connection_failed")
    core.get_verdict = hangs
    await module.process_cycle()
    assert _incident(module).state == IncidentState.TRIAGING
    core.get_verdict = read
    await module.process_cycle()
    assert _incident(module).triage.assigned_team == "second"
    assert _calls(module, TRIAGE) == 1
    assert ("triage", "escalate") not in core.held()


async def test_a_damaged_kept_verdict_does_not_make_a_slow_agent_wait_for_core():
    core = _DroppingCore()
    core.answers[("triage", "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    core.answers = {}
    _incident(module).metadata[STEP_VERDICTS]["triage"] = "text"
    _slow(module, TRIAGE)
    await module.process_cycle()
    assert _incident(module).state == IncidentState.FAILED


def _breach(n: int) -> dict:
    return {"id": f"vrd-breach-9{n}", "created_at": "2026-12-27T13:00:00+00:00",
            "type": "quality_breach", "service": f"search-{n}",
            "subject": {"type": "agent_output", "service": f"search-{n}", "summary": "b"},
            "metadata": {"custom": {}}}


@pytest.mark.parametrize("reason", ["refused", "hangs"])
async def test_an_incident_that_waits_goes_last_and_ends_the_drive(reason):
    """One wait a cycle, however many incidents there are, and one that core
    never takes does not hold back the others."""
    core = _DroppingCore()
    module = _impatient(_worker(core, _answers("first")))
    ids = [await module._open_incident_from_breach(_breach(n)) for n in range(3)]
    real, tried = core.submit_verdict, []

    async def not_from_the_first(envelope):
        incident = envelope["data"]["subject"]["ref"]
        tried.append(incident)
        if incident == ids[0]:
            if reason == "hangs":
                await asyncio.sleep(0.6)
            return _refused(503, "unavailable")
        return await real(envelope)
    core.submit_verdict = not_from_the_first
    await module._drive_active_incidents()
    assert tried == [ids[0]]
    assert list(module._incidents) == [ids[1], ids[2], ids[0]]
    await module._drive_active_incidents()
    assert [module._incidents[i].state for i in ids] == [
        IncidentState.TRIAGING, IncidentState.AWAITING_APPROVAL, IncidentState.AWAITING_APPROVAL]


@pytest.mark.parametrize("role", ROLES)
async def test_the_drive_ends_at_whichever_step_waits(role):
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    ids = [await module._open_incident_from_breach(_breach(n)) for n in range(3)]
    real, tried = core.submit_verdict, set()

    async def noted(envelope):
        tried.add(envelope["data"]["subject"]["ref"])
        return await real(envelope)
    core.submit_verdict = noted
    await module._drive_active_incidents()
    assert tried == {ids[0]}
    assert list(module._incidents) == [ids[1], ids[2], ids[0]]


async def test_the_drive_ends_at_a_stored_verdict_that_cannot_be_read():
    core = _DroppingCore()
    other, module = (_worker(core, _answers(a)) for a in ("second", "first"))
    for n in range(3):
        await other._open_incident_from_breach(_breach(n))
    for _ in range(3):
        await other._drive_active_incidents()
    ids = [await module._open_incident_from_breach(_breach(n)) for n in range(3)]
    assert ids == list(other._incidents)
    reads = []

    async def unreadable(verdict_id):
        reads.append(verdict_id)
        return _refused(503, "unavailable")
    core.get_verdict = unreadable
    await module._drive_active_incidents()
    assert len(reads) == 1
    assert list(module._incidents) == [ids[1], ids[2], ids[0]]


async def test_an_incident_that_failed_does_not_end_the_drive():
    """It keeps the answer of the agent that gave one, but it does not wait."""
    core = _DroppingCore()
    module = _impatient(_slow(_worker(core, _answers("first")), INVESTIGATION))
    for n in range(3):
        await module._open_incident_from_breach(_breach(n))
    await module._drive_active_incidents()
    assert {i.state for i in module._incidents.values()} == {IncidentState.FAILED}
    assert all(list(i.metadata[STEP_VERDICTS]) == ["communication"]
               for i in module._incidents.values())


@pytest.mark.parametrize("answer", [_refused(503, "unavailable"), HANGS], ids=["503", "hangs"])
async def test_the_last_communication_waits_too_and_adds_its_updates_once(answer):
    answers = _answers("first")
    answers[REMEDIATION].update(
        proposed_action=None, target=None, requires_human_approval=False)
    core = _DroppingCore()
    module = _impatient(_worker(core, answers))
    real = core.submit_verdict

    async def once_remediation_is_in(envelope):
        if ("remediation", "flag") in core.held() and not core.back:
            core.answers[("communication", "flag")] = answer
        return await real(envelope)
    core.back = False
    core.submit_verdict = once_remediation_is_in
    for _ in range(2):
        await module.process_cycle()
        incident = _incident(module)
        assert incident.last_completed_step_index == 2
        assert incident.state not in {IncidentState.RESOLVED, IncidentState.FAILED}
        assert len(incident.communication.updates_sent) == 2
    core.back, core.answers = True, {}
    await module.process_cycle()
    incident = _incident(module)
    assert incident.state == IncidentState.RESOLVED
    assert len(incident.communication.updates_sent) == 4
    assert len(core.verdicts) == len(incident.verdict_chain) == 5
    assert STEP_VERDICTS not in incident.metadata
    assert _calls(module, COMMUNICATION) == 2


@pytest.mark.parametrize("kept_first", [False, True])
async def test_an_action_slower_than_its_step_is_run_once(kept_first):
    """The time is the action's, not core's, so the step fails."""
    ran = []

    async def handler(target, _context, **_kwargs):
        ran.append(target)
        await asyncio.sleep(0.6)
        return {"success": True}
    registry = SafeActionRegistry()
    registry.register(SafeAction(
        name="restart_canary", description="d", target_type="service",
        requires_approval=False, cooldown_seconds=0, handler=handler))
    answers = _answers("first", action="restart_canary")
    answers[REMEDIATION]["requires_human_approval"] = False
    core = _DroppingCore()
    module = _impatient(_worker(core, answers))
    module._agents[REMEDIATION]._registry = registry
    if kept_first:
        core.answers[("remediation", "flag")] = _refused(503, "unavailable")
        await module.process_cycle()
        assert ran == []
        core.answers = {}
    for _ in range(3):
        await module.process_cycle()
    assert len(ran) == 1
    assert _incident(module).state == IncidentState.FAILED


@pytest.mark.parametrize("error", [RuntimeError("unexpected"), KeyError("unexpected")],
                         ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("role", ROLES)
async def test_an_unexpected_error_as_a_kept_verdict_is_sent_leaves_the_step_to_a_person(
    role, error,
):
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    core.answers[(role.value, "flag")] = error
    await module.process_cycle()
    assert (role.value, "escalate") in core.held()
    assert getattr(_incident(module), role.value) is None


@pytest.mark.parametrize("role", ROLES)
async def test_a_degraded_verdict_takes_the_place_of_the_answer_kept_before_it(role):
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    core.answers = {(role.value, "flag"): RuntimeError("unexpected"),
                    (role.value, "escalate"): _refused(503, "unavailable")}
    await module.process_cycle()
    kept = _incident(module).metadata[STEP_VERDICTS][role.value]
    assert kept["judgment"]["action"] == "escalate"
    core.answers = {}
    await module.process_cycle()
    assert (role.value, "escalate") in core.held()
    assert (role.value, "flag") not in core.held()


@pytest.mark.parametrize("damaged", [None, "text", [], 5], ids=str)
async def test_kept_verdicts_saved_as_no_mapping_are_asked_for_again(damaged):
    core = _DroppingCore()
    core.answers[("investigation", "flag")] = _refused(503, "unavailable")
    first = _worker(core, _answers("first"))
    await first.process_cycle()
    state = json.loads(json.dumps(await first.get_state()))
    (saved,) = state["incidents"].values()
    saved["metadata"][STEP_VERDICTS] = damaged
    core.answers = {}
    second = _worker(core, _answers("first"))
    with capture_logs() as logs:
        await second.restore_state(state)
    assert [e["incident_id"] for e in logs if e["event"] == "respond_step_verdicts_unreadable"] == [
        saved["id"]]
    await second.process_cycle()
    assert _incident(second).state == IncidentState.AWAITING_APPROVAL
    assert sorted(core.held()) == sorted((r.value, "flag") for r in ROLES)


async def test_a_damaged_incident_does_not_stop_the_restore_of_those_after_it():
    first = _worker(_DroppingCore(), _answers("first"))
    ids = [await first._open_incident_from_breach(_breach(n)) for n in range(4)]
    state = json.loads(json.dumps(await first.get_state()))
    state["incidents"][ids[0]] = {}
    for damaged in ids[1:3]:
        state["incidents"][damaged]["metadata"][STEP_VERDICTS] = None
    second = _worker(_DroppingCore(), _answers("first"))
    await second.restore_state(state)
    assert list(second._incidents) == ids[1:]
    assert all(STEP_VERDICTS not in i.metadata for i in second._incidents.values())


@pytest.mark.parametrize("result", [None, 5], ids=str)
@pytest.mark.parametrize("role", ROLES)
async def test_a_kept_verdict_with_no_usable_result_leaves_the_step_to_a_person(role, result):
    """Core takes the verdict, but there is no answer in it to go on from."""
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    first = _worker(core, _answers("first"))
    await first.process_cycle()
    state = json.loads(json.dumps(await first.get_state()))
    (saved,) = state["incidents"].values()
    custom = saved["metadata"][STEP_VERDICTS][role.value]["metadata"]["custom"]
    custom["result"] = result
    core.answers = {}
    second = _worker(core, _answers("first"))
    await second.restore_state(state)
    await second.process_cycle()
    assert {(role.value, "flag"), (role.value, "escalate")} <= set(core.held())
    assert getattr(_incident(second), role.value) is None
