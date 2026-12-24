"""Late case creation for a snapshot with no breach verdict [opensrm-czlx].

An incident opened from an infrastructure SLO breach has a snapshot with no
``parent_ids``: correlate sets them from QUALITY_SCORE events only
(correlate/worker.py). Its case is created once respond has written a verdict
for the incident, anchored on the first one (triage's, or the degraded
escalation triage writes when it fails), never on the snapshot, an assessment.
Decision: nthlayer/docs/superpowers/decisions/eager-case-creation.md,
"Addendum 2026-12-16".
"""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from nthlayer_common.api_client import APIResult
from structlog.testing import capture_logs

from nthlayer_workers.respond.agents.base import AgentBase
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.types import AgentRole, IncidentContext, IncidentState
from nthlayer_workers.respond.worker import CASE_PENDING, CASE_RESOLUTION, RespondModule


def _result(status: int | None, data=None) -> APIResult:
    ok = status is not None and 200 <= status < 300
    return APIResult(
        ok=ok, status_code=status, data=data if ok else None,
        error=None if ok else "refused", detail=None,
    )


def _infra_snapshot(snap_id: str = "asm-snap-infra") -> dict:
    """A correlation_snapshot for an infrastructure SLO breach: correlate
    leaves ``parent_ids`` empty, since only QUALITY_SCORE events set them."""
    return {
        "id": snap_id,
        "created_at": "2026-12-24T12:00:00+00:00",
        "kind": "correlation_snapshot",
        "service": "checkout-api",
        "data": {
            "domain": {"service": "checkout-api", "environment": "staging"},
            "parent_ids": [],
            "affected_services": ["checkout-api"],
            "blast_radius": [],
            "peak_severity": 0.8,
            "event_count": 3,
            "nl_summary": {"summary": "p99 latency over target on checkout-api"},
        },
    }


class _FlagAgent(AgentBase):
    """An agent that runs the real ``execute`` with a canned model answer."""

    role = AgentRole.TRIAGE

    def build_prompt(self, ctx):
        return ("s", "u")

    async def _call_model(self, system_prompt, user_prompt):
        return "{}"

    def parse_response(self, response, ctx):
        return None

    def _apply_result(self, ctx, result):
        return ctx

    async def _post_execute(self, ctx, result):
        return ctx


class _FailingTriage(_FlagAgent):
    """Triage whose model call fails: the real ``execute`` writes the
    degraded escalation verdict in its place."""

    async def _call_model(self, system_prompt, user_prompt):
        raise TimeoutError("model timed out")


def _agent(cls, role, client):
    agent = cls(model="m", max_tokens=10, client=client, config={"escalation_threshold": 0.0})
    agent.role = role
    return agent


@pytest.fixture
def config():
    return RespondConfig(
        cycle_interval_seconds=1.0,
        fallback_threshold_seconds=1.0,
        terminal_retention_seconds=3600.0,
    )


@pytest.fixture
def client():
    c = AsyncMock()
    c.submitted = []

    async def submit(envelope):
        c.submitted.append(envelope)
        return _result(201, {})

    c.submit_verdict = AsyncMock(side_effect=submit)
    c.get_assessments = AsyncMock(return_value=_result(200, [_infra_snapshot()]))
    c.get_verdicts = AsyncMock(return_value=_result(200, []))
    c.get_manifest = AsyncMock(return_value=_result(404))
    c.create_case = AsyncMock(return_value=_result(201, {"id": "x"}))
    c.resolve_case = AsyncMock(return_value=_result(200, {}))
    return c


def _module(client, config, triage_cls=_FlagAgent) -> RespondModule:
    module = RespondModule(client=client, config=config)
    module._agents = {
        AgentRole.TRIAGE: _agent(triage_cls, AgentRole.TRIAGE, client),
        AgentRole.INVESTIGATION: _agent(_FlagAgent, AgentRole.INVESTIGATION, client),
        AgentRole.COMMUNICATION: _agent(_FlagAgent, AgentRole.COMMUNICATION, client),
        AgentRole.REMEDIATION: _agent(_FlagAgent, AgentRole.REMEDIATION, client),
    }
    return module


def _verdict(envelope: dict) -> dict:
    """The verdict in a CloudEvents envelope respond submits."""
    return envelope["data"]


def _only_incident(module: RespondModule) -> IncidentContext:
    (ctx,) = module._incidents.values()
    return ctx


async def test_ingest_defers_the_case_and_keeps_what_it_needs(client, config):
    module = _module(client, config)
    with capture_logs() as logs:
        await module._ingest_triggers()

    client.create_case.assert_not_awaited()
    ctx = _only_incident(module)
    assert ctx.metadata[CASE_PENDING] == {
        "service": "checkout-api",
        "environment": "staging",
        "briefing": "p99 latency over target on checkout-api",
    }
    assert [e["event"] for e in logs if e["event"].startswith("respond_case")] == [
        "respond_case_create_deferred"
    ]


async def test_a_cycle_creates_the_case_on_respond_first_verdict(client, config):
    module = _module(client, config)
    await module.process_cycle()

    ctx = _only_incident(module)
    first = _verdict(client.submitted[0])["id"]
    assert ctx.verdict_chain[0] == first
    client.create_case.assert_awaited_once()
    case = client.create_case.await_args.args[0]
    assert case == {
        "id": f"case-{ctx.id}",
        "kind": "incident",
        "created_at": ctx.created_at,
        "underlying_verdict": first,
        "service": "checkout-api",
        "blast_radius": "staging",
        "has_active_incident": True,
        "briefing": "p99 latency over target on checkout-api",
    }
    # Never the snapshot, an assessment the lineage walk cannot start from.
    assert case["underlying_verdict"] != "asm-snap-infra"
    # The first verdict is triage's.
    assert _verdict(client.submitted[0])["type"] == "triage"
    assert CASE_PENDING not in ctx.metadata


async def test_a_triage_failure_still_opens_the_case_on_its_degraded_verdict(client, config):
    module = _module(client, config, triage_cls=_FailingTriage)
    await module.process_cycle()

    ctx = _only_incident(module)
    degraded = _verdict(client.submitted[0])
    assert degraded["type"] == "triage"
    assert degraded["judgment"]["action"] == "escalate"
    client.create_case.assert_awaited_once()
    assert client.create_case.await_args.args[0]["underlying_verdict"] == degraded["id"]
    assert CASE_PENDING not in ctx.metadata


@pytest.mark.parametrize("status", [None, 503, 500, 429, 408])
async def test_a_refused_create_is_tried_again_next_cycle(client, config, status):
    module = _module(client, config)
    client.create_case = AsyncMock(return_value=_result(status))
    await module.process_cycle()
    ctx = _only_incident(module)
    assert CASE_PENDING in ctx.metadata
    # Not resolved while the case does not exist: a 404 would settle it as
    # "no case" and leave the case created next cycle open.
    client.resolve_case.assert_not_awaited()

    client.create_case = AsyncMock(return_value=_result(201, {"id": "x"}))
    client.get_assessments = AsyncMock(return_value=_result(200, []))
    await module.process_cycle()
    client.create_case.assert_awaited_once()
    assert client.create_case.await_args.args[0]["underlying_verdict"] == ctx.verdict_chain[0]
    assert CASE_PENDING not in ctx.metadata


async def test_a_case_core_already_holds_settles_it(client, config):
    module = _module(client, config)
    client.create_case = AsyncMock(return_value=_result(409))
    await module.process_cycle()
    assert CASE_PENDING not in _only_incident(module).metadata


async def test_the_sweep_stops_at_the_first_refusal(client, config):
    module = _module(client, config)
    now = datetime.now(UTC).isoformat()
    for n in (1, 2):
        module._incidents[f"INC-{n}"] = IncidentContext(
            id=f"INC-{n}", state=IncidentState.ESCALATED, created_at=now, updated_at=now,
            trigger_source="nthlayer-correlate", trigger_verdict_ids=["asm-x"], topology={},
            verdict_chain=[f"vrd-{n}"],
            metadata={CASE_PENDING: {"service": "s", "environment": "e", "briefing": "b"}},
        )
    client.create_case = AsyncMock(return_value=_result(503))
    await module._create_pending_cases()
    assert client.create_case.await_count == 1
    assert all(CASE_PENDING in c.metadata for c in module._incidents.values())


@pytest.mark.parametrize("state", [IncidentState.FAILED, IncidentState.ESCALATED])
async def test_an_incident_that_ended_with_no_verdict_gives_up_and_says_so(client, config, state):
    module = _module(client, config)
    now = datetime.now(UTC).isoformat()
    module._incidents["INC-1"] = IncidentContext(
        id="INC-1", state=state, created_at=now, updated_at=now,
        trigger_source="nthlayer-correlate", trigger_verdict_ids=["asm-x"], topology={},
        metadata={CASE_PENDING: {"service": "s", "environment": "e", "briefing": "b"}},
    )
    with capture_logs() as logs:
        await module._create_pending_cases()
    client.create_case.assert_not_awaited()
    assert CASE_PENDING not in module._incidents["INC-1"].metadata
    (event,) = [e for e in logs if e["event"] == "respond_case_create_abandoned_no_verdict"]
    assert event["incident_id"] == "INC-1"
    assert event["state"] == state.value


async def test_an_active_incident_with_no_verdict_yet_keeps_waiting(client, config):
    module = _module(client, config)
    now = datetime.now(UTC).isoformat()
    module._incidents["INC-1"] = IncidentContext(
        id="INC-1", state=IncidentState.TRIAGING, created_at=now, updated_at=now,
        trigger_source="nthlayer-correlate", trigger_verdict_ids=["asm-x"], topology={},
        metadata={CASE_PENDING: {"service": "s", "environment": "e", "briefing": "b"}},
    )
    await module._create_pending_cases()
    client.create_case.assert_not_awaited()
    assert CASE_PENDING in module._incidents["INC-1"].metadata


async def test_a_pending_case_survives_a_restart(client, config):
    module = _module(client, config)
    await module._ingest_triggers()
    state = await module.get_state()

    restored = _module(client, config)
    client.get_assessments = AsyncMock(return_value=_result(200, []))
    await restored.restore_state(state)
    assert CASE_PENDING in _only_incident(restored).metadata
    await restored.process_cycle()
    client.create_case.assert_awaited_once()
    assert CASE_PENDING not in _only_incident(restored).metadata


async def test_a_resolved_incident_resolves_its_late_case_once_created(client, config):
    module = _module(client, config)
    await module.process_cycle()
    ctx = _only_incident(module)
    assert ctx.state == IncidentState.RESOLVED
    client.resolve_case.assert_awaited_once()
    assert client.resolve_case.await_args.args == (f"case-{ctx.id}", ctx.verdict_chain[-1])
    assert ctx.metadata[CASE_RESOLUTION] == "resolved"


def _pending_incident(incident_id: str, *, state=IncidentState.ESCALATED, chain=None,
                      updated_at: str | None = None) -> IncidentContext:
    now = datetime.now(UTC).isoformat()
    return IncidentContext(
        id=incident_id, state=state, created_at=now, updated_at=updated_at or now,
        trigger_source="nthlayer-correlate", trigger_verdict_ids=["asm-x"], topology={},
        verdict_chain=list(chain or []),
        metadata={CASE_PENDING: {"service": "s", "environment": "e", "briefing": "b"}},
    )


@pytest.mark.parametrize("status", [400, 404, 422])
async def test_a_case_core_refuses_outright_is_given_up_and_holds_nothing_back(
    client, config, status,
):
    """A 4xx other than 408/409/429 refuses the case itself: retrying cannot
    help, and stopping the sweep there would hide every later incident."""
    module = _module(client, config)
    module._incidents["INC-1"] = _pending_incident("INC-1", chain=["vrd-1"])
    module._incidents["INC-2"] = _pending_incident("INC-2", chain=["vrd-2"])
    client.create_case = AsyncMock(side_effect=[_result(status), _result(201, {"id": "x"})])
    with capture_logs() as logs:
        await module._create_pending_cases()
    assert [c.args[0]["underlying_verdict"] for c in client.create_case.await_args_list] == [
        "vrd-1", "vrd-2",
    ]
    assert all(CASE_PENDING not in c.metadata for c in module._incidents.values())
    (event,) = [e for e in logs if e["event"] == "respond_case_create_refused"]
    assert (event["incident_id"], event["status_code"]) == ("INC-1", status)


async def test_a_late_409_is_not_logged_as_a_failure(client, config):
    module = _module(client, config)
    module._incidents["INC-1"] = _pending_incident("INC-1", chain=["vrd-1"])
    client.create_case = AsyncMock(return_value=_result(409))
    with capture_logs() as logs:
        await module._create_pending_cases()
    events = [e["event"] for e in logs]
    assert "respond_case_create_failed" not in events
    assert "respond_case_created_late" in events


async def test_pruning_an_incident_whose_case_was_never_created_says_so(client, config):
    module = _module(client, config)
    module._incidents["INC-1"] = _pending_incident(
        "INC-1", chain=["vrd-1"], updated_at="2026-01-01T00:00:00+00:00",
    )
    with capture_logs() as logs:
        module._prune_terminal_incidents()
    assert module._incidents == {}
    (event,) = [e for e in logs if e["event"] == "respond_case_create_abandoned"]
    assert (event["incident_id"], event["case_id"]) == ("INC-1", "case-INC-1")
