"""respond tells Slack of an incident and of its proposal under serve [opensrm-c99de].

The messages go out over a real connection to a webhook on this machine, which
answers as Slack's does: 200 with the text ``ok``, never a message's ``ts``
(https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks).
"""
from __future__ import annotations

import asyncio
import json
import logging

import pytest
from nthlayer_common.verdicts import create as verdict_create
from structlog.testing import capture_logs

from nthlayer_workers.respond.agents import base
from nthlayer_workers.respond.notifications import build_remediation_blocks, build_triage_blocks
from nthlayer_workers.respond.types import AgentRole, IncidentState
from tests.respond.test_approval import _refused
from tests.respond.test_takeover import _answers, _incident, _SharedCore, _worker
from tests.respond.test_unsent_verdict import _DroppingCore, _failing

SECRET = "/services/T000/B000/XXXXsecret"
TRIAGE, REMEDIATION = "*\U0001f6a8 INCIDENT OPENED*", "*\U0001f527 REMEDIATION*"


class _Webhook:
    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.status = 200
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
            writer.write(f"HTTP/1.1 {self.status} X\r\ncontent-type: text/html\r\n"
                         "content-length: 2\r\nconnection: close\r\n\r\nok".encode())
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
        subject={"type": "triage", "ref": "INC-1", "summary": summary},
        judgment={"action": "flag", "confidence": 0.5}, producer={"system": "nthlayer-respond"})
    blocks, text = builder(verdict)
    assert blocks[1] == {"type": "section", "text": {"type": "mrkdwn", "text": line or otherwise}}
    assert text == f"{emoji} {line or otherwise}"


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
    assert [(post["text"], [b.get("text", {}).get("text") for b in post["blocks"]],
             post["blocks"][-1]["elements"][0]["text"]) for post in webhook.posts] == [
        ("\U0001f6a8 SEV-1: first", [TRIAGE, "SEV-1: first", None],
         f"nthlayer-respond · confidence 0.90 · {held['triage']['id']}"),
        (f"\U0001f527 {held['remediation']['subject']['summary']}",
         [REMEDIATION, held["remediation"]["subject"]["summary"], None],
         f"nthlayer-respond · confidence 0.80 · {held['remediation']['id']}"),
    ]
    assert all("thread_ts" not in post for post in webhook.posts)


async def test_nothing_is_sent_without_a_webhook(webhook, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL")
    module = _worker(_SharedCore(), _answers("first"))
    await module.process_cycle()
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    assert webhook.posts == []


@pytest.mark.parametrize("role, told", [
    (AgentRole.TRIAGE, [TRIAGE, REMEDIATION]), (AgentRole.REMEDIATION, [TRIAGE, REMEDIATION])])
async def test_an_answer_core_takes_late_is_told_then(webhook, role, told):
    """Not while core does not hold it: the message names the verdict."""
    core = _DroppingCore()
    core.answers[(role.value, "flag")] = _refused(503, "unavailable")
    module = _worker(core, _answers("first"))
    await module.process_cycle()
    await module.process_cycle()
    assert webhook.titles() == told[:told.index(
        TRIAGE if role is AgentRole.TRIAGE else REMEDIATION)]
    core.answers = {}
    await module.process_cycle()
    await module.process_cycle()
    assert webhook.titles() == told


async def test_a_worker_that_takes_over_repeats_no_message(webhook):
    """It starts without the first's state; what it answers, core holds from
    the first, which told Slack."""
    core = _SharedCore()
    await _worker(core, _answers("first")).process_cycle()
    second = _worker(core, _answers("second"))
    await second.process_cycle()
    assert _incident(second).state == IncidentState.AWAITING_APPROVAL
    assert webhook.titles() == [TRIAGE, REMEDIATION]


async def test_an_agent_that_did_not_answer_is_not_told_as_a_proposal(webhook):
    module = _failing(_worker(_SharedCore(), _answers("first")), AgentRole.TRIAGE,
                      AgentRole.REMEDIATION)
    await module.process_cycle()
    assert webhook.posts == []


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


async def test_a_slack_that_hangs_holds_the_step_for_a_moment_only(webhook, monkeypatch, caplog):
    webhook.hangs = True
    monkeypatch.setattr(base, "SLACK_SEND_SECONDS", 0.05)
    module = _worker(_SharedCore(), _answers("first"))
    with capture_logs() as logs, caplog.at_level(logging.DEBUG):
        await asyncio.wait_for(module.process_cycle(), 5)
    assert _incident(module).state == IncidentState.AWAITING_APPROVAL
    assert [(e["role"], e["verdict_id"], e["log_level"]) for e in logs
            if e["event"] == "slack_notification_timed_out"] == [
        (role, vid, "warning") for role, vid in (
            (v["type"], v["id"]) for v in module.client.verdicts.values())
        if role in ("triage", "remediation")]
    assert SECRET not in caplog.text + str(logs)


async def test_a_step_that_ends_during_the_send_does_not_repeat_it(webhook, monkeypatch):
    """The step's own timeout: the incident runs the step again from the kept
    answer, which core takes as the same one."""
    webhook.hangs = True
    module = _worker(_SharedCore(), _answers("first"))
    module.config.step_timeout_seconds = 0.3
    await module.process_cycle()
    assert _incident(module).state == IncidentState.TRIAGING
    webhook.hangs = False
    state = json.loads(json.dumps(await module.get_state()))
    again = _worker(module.client, _answers("second"))
    await again.restore_state(state)
    await again.process_cycle()
    assert _incident(again).state == IncidentState.AWAITING_APPROVAL
    assert webhook.titles() == [TRIAGE, REMEDIATION]
