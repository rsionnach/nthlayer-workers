"""respond tells Slack of an incident and of its proposal under serve [opensrm-c99de].

The messages go out over a real connection to a webhook on this machine, which
answers as Slack's does: 200 with the text ``ok``, never a message's ``ts``
(https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks).
"""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nthlayer_common.verdicts import MemoryStore
from nthlayer_common.verdicts import create as verdict_create
from structlog.testing import capture_logs

from nthlayer_workers.respond.agents import base
from nthlayer_workers.respond.agents.remediation import RemediationAgent
from nthlayer_workers.respond.agents.triage import TriageAgent
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.notifications import (
    build_remediation_blocks,
    build_triage_blocks,
    send_slack_notification,
)
from nthlayer_workers.respond.safe_actions.registry import SafeAction, SafeActionRegistry
from nthlayer_workers.respond.types import (
    AgentRole,
    IncidentState,
    RemediationResult,
    TriageResult,
)
from tests.respond.test_approval import _refused
from tests.respond.test_takeover import _answers, _incident, _SharedCore, _worker
from tests.respond.test_unsent_verdict import _DroppingCore, _failing

SECRET = "/services/T000/B000/XXXXsecret"
NO_SUMMARY = "Agent response produced no summary \u2014 see raw output"
TRIAGE, REMEDIATION = "*\U0001f6a8 INCIDENT OPENED*", "*\U0001f527 REMEDIATION*"


class _Webhook:
    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.status = 200
        self.body = "ok"
        self.hangs = False
        self.url = ""

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            (length,) = [int(line.split(":")[1]) for line in head.splitlines()
                         if line.lower().startswith("content-length:")]
            assert head.startswith(f"POST {SECRET} ")
            self.posts.append(json.loads(await reader.readexactly(length)))
            if self.hangs:
                await asyncio.sleep(30)
            kind = "application/json" if self.body.startswith("{") else "text/html"
            writer.write(f"HTTP/1.1 {self.status} X\r\ncontent-type: {kind}\r\ncontent-length: "
                         f"{len(self.body)}\r\nconnection: close\r\n\r\n{self.body}".encode())
            await writer.drain()
        finally:
            writer.close()

    def titles(self) -> list[str]:
        return [post["blocks"][0]["text"]["text"] for post in self.posts]


@pytest.mark.parametrize("summary, line", [
    ("SEV-2: Reversals rose from 0.05 to 0.12. The model changed.", "SEV-2: Reversals rose from 0.05 to 0.12"),
    ("rollback on checkout.prod (requires approval)", "rollback on checkout.prod (requires approval)"),
    ("p99 < 200ms & <!channel> <https://x|y>", "p99 &lt; 200ms &amp; &lt;!channel&gt; &lt;https://x|y&gt;"),
    ("One line.\nAnother", "One line"), ("Over.", "Over"), ('said "no"', 'said "no"'),
    ("<" * 5000, "&lt;" * 300), ("", None), (None, None), (" . ", None),
])
@pytest.mark.parametrize("builder, emoji, otherwise", [
    (build_triage_blocks, "\U0001f6a8", "Incident opened"),
    (build_remediation_blocks, "\U0001f527", "Remediation proposed")])
def test_what_a_message_says(summary, line, builder, emoji, otherwise):
    verdict = verdict_create(
        subject={"type": "triage", "ref": "INC-A&B-1", "summary": summary},
        judgment={"action": "flag", "confidence": 0.5}, producer={"system": "nthlayer-respond"})
    blocks, text = builder(verdict)
    title = TRIAGE if builder is build_triage_blocks else REMEDIATION
    assert text == f"{emoji} {line or otherwise}"
    assert blocks == [
        {"type": "section", "text": {"type": "mrkdwn", "text": title}},
        {"type": "section", "text": {"type": "mrkdwn", "text": line or otherwise}},
        {"type": "context", "elements": [{
            "type": "mrkdwn",
            "text": f"nthlayer-respond \u00b7 INC-A&amp;B-1 \u00b7 confidence 0.50 \u00b7 {verdict.id}"}]},
    ]


def _flagged(thread=None):
    return verdict_create(
        subject={"type": "triage", "ref": "INC-1", "summary": "s"},
        judgment={"action": "flag", "confidence": 0.5}, producer={"system": "x"},
        metadata={"custom": {"slack_thread_ts": thread} if thread else {}})


def _triage(reasoning="", blast=(), team=None, severity=2):
    return TriageResult(severity=severity, blast_radius=list(blast), affected_slos=[],
                        assigned_team=team, reasoning=reasoning)


@pytest.mark.parametrize("role, result, summary", [
    (AgentRole.TRIAGE, _triage("Rose to 0.12. Model v2.1 is out.", ["a"], "ml"), "SEV-2: Rose to 0.12"),
    (AgentRole.TRIAGE, _triage("", ["a", "b"], "ml"),
     "SEV-2 \u2014 2 services in blast radius \u2014 assigned to ml"),
    (AgentRole.TRIAGE, _triage(" . "), "SEV-2"),
    (AgentRole.TRIAGE, _triage(severity=None), NO_SUMMARY),
    (AgentRole.REMEDIATION, RemediationResult(
        proposed_action="rollback", target="checkout.prod", requires_human_approval=True),
     "rollback on checkout.prod (requires approval)"),
    (AgentRole.REMEDIATION, RemediationResult(
        proposed_action="rollback", target="checkout", requires_human_approval=False),
     "rollback on checkout"),
    (AgentRole.REMEDIATION, RemediationResult(proposed_action="rollback", target=None),
     "Proposed: rollback"),
    (AgentRole.REMEDIATION, RemediationResult(
        proposed_action=None, target=None, reasoning="Nothing at 0.5 helps. Wait."), "Nothing at 0.5 helps"),
    (AgentRole.REMEDIATION, RemediationResult(
        proposed_action=None, target=None, reasoning="x" * 200), "x" * 90),
])
async def test_what_an_agents_verdict_is_called(role, result, summary):
    agent = _worker(_SharedCore(), _answers("first"))._agents[role]
    assert agent._build_summary(SimpleNamespace(id="INC-1"), result) == summary


@pytest.fixture
async def webhook(monkeypatch):
    hook = _Webhook()
    server = await asyncio.start_server(hook.answer, "127.0.0.1", 0)
    hook.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}{SECRET}"
    monkeypatch.setenv("SLACK_WEBHOOK_URL", hook.url)
    yield hook
    server.close()


async def test_an_incident_and_its_proposal_are_told_once_each(webhook):
    core = _SharedCore()
    module = _worker(core, _answers("first"))
    for _ in range(3):
        await module.process_cycle()
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    held = {v["type"]: v for v in core.verdicts.values()}
    incident = _incident(module).id
    assert [(post["text"], [b.get("text", {}).get("text") for b in post["blocks"]],
             post["blocks"][-1]["elements"][0]["text"]) for post in webhook.posts] == [
        ("\U0001f6a8 SEV-1: first", [TRIAGE, "SEV-1: first", None],
         f"nthlayer-respond · {incident} · confidence 0.90 · {held['triage']['id']}"),
        (f"\U0001f527 {held['remediation']['subject']['summary']}",
         [REMEDIATION, held["remediation"]["subject"]["summary"], None],
         f"nthlayer-respond · {incident} · confidence 0.80 · {held['remediation']['id']}"),
    ]
    assert all("thread_ts" not in post for post in webhook.posts)


async def test_nothing_is_sent_without_a_webhook(webhook, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL")
    module = _worker(_SharedCore(), _answers("first"))
    await module.process_cycle()
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    assert webhook.posts == []
    assert base.SLACK_TOLD not in _incident(module).metadata


@pytest.mark.parametrize("role, told_before", [
    (AgentRole.TRIAGE, []), (AgentRole.REMEDIATION, [TRIAGE])])
async def test_an_answer_core_takes_late_is_told_then(webhook, role, told_before):
    """Not while core does not hold it: the message names the verdict."""
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    await module.process_cycle()
    assert webhook.titles() == told_before
    core.answers = {}
    await module.process_cycle()
    await module.process_cycle()
    assert webhook.titles() == [TRIAGE, REMEDIATION]


@pytest.mark.parametrize("marker", [None, "x", {}, 3, []])
async def test_a_damaged_marker_costs_the_incident_nothing(webhook, marker):
    core = _DroppingCore()
    core.answers[("triage", "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    _incident(module).metadata[base.SLACK_TOLD] = marker
    state = json.loads(json.dumps(await module.get_state()))
    core.answers = {}
    again = _worker(core, _answers("second"))
    await again.restore_state(state)
    await again.process_cycle()
    incident = _incident(again)
    assert incident.state == IncidentState.AWAITING_APPROVAL
    assert webhook.titles() == [TRIAGE, REMEDIATION]
    assert incident.metadata[base.SLACK_TOLD] == [
        v["id"] for v in core.verdicts.values() if v["type"] in ("triage", "remediation")]


async def test_a_worker_that_takes_over_repeats_no_message(webhook):
    """It starts without the first's state; what it answers, core holds from
    the first, which told Slack."""
    core = _SharedCore()
    await _worker(core, _answers("first")).process_cycle()
    second = _worker(core, _answers("second"))
    await second.process_cycle()
    assert _incident(second).state == IncidentState.AWAITING_APPROVAL
    assert webhook.titles() == [TRIAGE, REMEDIATION]


@pytest.mark.parametrize("role, told", [
    (AgentRole.TRIAGE, ["SEV-3: second", "scale_up"]),
    (AgentRole.REMEDIATION, ["SEV-1: first", "scale_up"])])
async def test_an_answer_another_run_gave_meanwhile_is_not_told(webhook, role, told):
    """This one's answer waited for core; another worker's is the one core holds."""
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    first = _worker(core, _answers("first"))
    await first.process_cycle()
    core.answers = {}
    await _worker(core, _answers("second", action="scale_up")).process_cycle()
    await first.process_cycle()
    assert _incident(first).remediation.proposed_action == "scale_up"
    assert [post["text"][2:].split(" on ")[0] for post in webhook.posts] == told


@pytest.mark.parametrize("why", ["no answer", "no answer, sent again", "core refuses the answer"])
@pytest.mark.parametrize("role, told", [
    (AgentRole.TRIAGE, []), (AgentRole.REMEDIATION, [TRIAGE])])  # without a triage, no proposal
async def test_an_agent_without_an_answer_is_not_told_as_if_it_had_one(webhook, role, told, why):
    core = _DroppingCore()
    module = _worker(core, _answers("first"))
    if why == "core refuses the answer":
        core.answers[(role.value, "flag")] = _refused(422, "invalid")
    else:
        _failing(module, role)
    if why == "no answer, sent again":
        core.answers[(role.value, "escalate")] = _refused(503, "unavailable")
        await module.process_cycle()
        core.answers = {}
    await module.process_cycle()
    assert (role.value, "escalate") in core.held()
    assert (role.value, "flag") not in core.held()
    assert webhook.titles() == told


@pytest.mark.parametrize("sent_again", [False, True])
async def test_a_proposal_is_told_before_its_action_runs(webhook, sent_again):
    """Were it told after, a slow Slack could end the step of an action that
    had succeeded, and fail the incident."""
    told_by_then = []

    async def run(_target, _context, **_kwargs) -> dict:
        told_by_then.extend(webhook.titles())
        return {"success": True, "detail": "done", "verified": True}

    registry = SafeActionRegistry()
    registry.register(SafeAction(
        name="restart_canary", description="d", target_type="service",
        requires_approval=False, cooldown_seconds=0, handler=run))
    answers = _answers("first", action="restart_canary")
    answers[AgentRole.REMEDIATION]["requires_human_approval"] = False
    core = _DroppingCore()
    module = _worker(core, answers)
    module._agents[AgentRole.REMEDIATION]._registry = registry
    if sent_again:
        core.answers[("remediation", "flag")] = _refused(503, "unavailable")
        await module.process_cycle()
        assert told_by_then == []
        core.answers = {}
    await module.process_cycle()
    assert _incident(module).state == IncidentState.RESOLVED
    assert told_by_then == [TRIAGE, REMEDIATION]


async def test_a_message_that_cannot_be_built_does_not_stop_the_incident(webhook, monkeypatch):
    monkeypatch.setitem(base.NOTICES, "triage", lambda _verdict: 1 / 0)
    module = _worker(_SharedCore(), _answers("first"))
    with capture_logs() as logs:
        await module.process_cycle()
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    (failed,) = [e for e in logs if e["event"] == "slack_notification_failed"]
    incident = _incident(module)
    assert failed == {
        "event": "slack_notification_failed", "log_level": "warning", "role": "triage",
        "incident": incident.id, "verdict_id": incident.verdict_chain[0],
        "error": "ZeroDivisionError"}
    assert webhook.titles() == [REMEDIATION]


@pytest.mark.parametrize("trigger_thread", [None, "1.0"])
@pytest.mark.parametrize("agent_type, title", [
    (TriageAgent, TRIAGE), (RemediationAgent, REMEDIATION)])
async def test_the_one_shot_command_threads_what_it_can(
    webhook, sample_context, agent_type, title, trigger_thread,
):
    """``nthlayer-respond respond`` gives its agents a verdict store and no core.
    A webhook that answers with a ``ts``, as Slack's own API does, starts the
    thread."""
    webhook.body = '{"ts": "2.0"}'
    store = MemoryStore()
    trigger = _flagged(thread=trigger_thread)
    store.put(trigger)
    sample_context.trigger_verdict_ids = [trigger.id]
    more = {"safe_action_registry": None} if agent_type is RemediationAgent else {}
    agent = agent_type(model="test/test", max_tokens=100, verdict_store=store, **more)
    agent._call_model_structured = AsyncMock(
        return_value=json.dumps(_answers("first")[agent.role]))
    await agent.execute(sample_context)
    assert [(post["blocks"][0]["text"]["text"], post.get("thread_ts"))
            for post in webhook.posts] == [(title, trigger_thread)]
    (verdict_id,) = sample_context.verdict_chain
    assert store.get(verdict_id).metadata.custom.get("slack_thread_ts") == (
        None if trigger_thread else "2.0")


async def test_without_a_store_a_verdict_is_left_as_core_has_it(webhook):
    webhook.body = '{"ts": "2.0"}'
    verdict = _flagged()
    await send_slack_notification(verdict, build_triage_blocks, trigger_verdict_ids=["vrd-1"])
    assert (len(webhook.posts), verdict.metadata.custom) == (1, {})


@pytest.mark.parametrize("status", [404, 429, 500])
async def test_a_refused_message_does_not_stop_the_incident(webhook, status, caplog):
    webhook.status = status
    module = _worker(_SharedCore(), _answers("first"))
    with caplog.at_level(logging.DEBUG):
        await module.process_cycle()
        await module.process_cycle()
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    assert webhook.titles() == [TRIAGE, REMEDIATION]  # one try each
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
            and "Slack" in r.getMessage()] == [f"Slack notification failed: HTTP {status}"] * 2
    assert SECRET not in caplog.text


def test_a_send_may_take_ten_seconds_of_the_step():
    assert base.SLACK_SEND_SECONDS == 10 < RespondConfig().step_timeout_seconds


async def test_a_slack_that_hangs_holds_the_step_for_a_moment_only(webhook, monkeypatch, caplog):
    webhook.hangs = True
    monkeypatch.setattr(base, "SLACK_SEND_SECONDS", 0.05)
    module = _worker(_SharedCore(), _answers("first"))
    with capture_logs() as logs, caplog.at_level(logging.DEBUG):
        await asyncio.wait_for(module.process_cycle(), 5)
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    held = {v["type"]: v["id"] for v in module.client.verdicts.values()}
    assert [e for e in logs if e["event"] == "slack_notification_timed_out"] == [
        {"event": "slack_notification_timed_out", "log_level": "warning", "role": role,
         "incident": _incident(module).id, "verdict_id": held[role], "seconds": 0.05}
        for role in ("triage", "remediation")]
    assert SECRET not in caplog.text + str(logs)


@pytest.mark.parametrize("trouble, event", [
    ("cannot be built", "slack_notification_failed"),
    ("hangs", "slack_notification_timed_out"),
    ("outlasts the step", "slack_notification_cut_off")])
async def test_no_log_line_prints_the_webhook(webhook, monkeypatch, capsys, trouble, event):
    """As serve prints them: a traceback would have the URL among its locals."""
    module = _worker(_SharedCore(), _answers("first"))
    webhook.hangs = True
    if trouble == "cannot be built":
        monkeypatch.setitem(base.NOTICES, "triage", lambda _verdict: 1 / 0)
    if trouble == "outlasts the step":
        module.config.step_timeout_seconds = 0.3
    else:
        monkeypatch.setattr(base, "SLACK_SEND_SECONDS", 0.05)
    await module.process_cycle()
    printed = "".join(capsys.readouterr())
    assert event in printed
    assert "/services/" not in printed  # a traceback cuts a long value short: not all of SECRET


async def test_a_step_that_ends_during_the_send_does_not_repeat_it(webhook, monkeypatch):
    """The step's own timeout: the incident runs the step again from the kept
    answer, which core takes as the same one."""
    webhook.hangs = True
    module = _worker(_SharedCore(), _answers("first"))
    module.config.step_timeout_seconds = 0.3
    with capture_logs() as logs:
        await module.process_cycle()
    incident = _incident(module)
    assert incident.state == IncidentState.TRIAGING
    assert [e for e in logs if e["event"].startswith("slack_")] == [
        {"event": "slack_notification_cut_off", "log_level": "warning", "role": "triage",
         "incident": incident.id, "verdict_id": incident.verdict_chain[0]}]
    webhook.hangs = False
    state = json.loads(json.dumps(await module.get_state()))
    again = _worker(module.client, _answers("second"))
    await again.restore_state(state)
    await again.process_cycle()
    assert _incident(again).state == IncidentState.AWAITING_APPROVAL
    assert webhook.titles() == [TRIAGE, REMEDIATION]
