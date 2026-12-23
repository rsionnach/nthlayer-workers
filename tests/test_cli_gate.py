"""Tests for the top-level `nthlayer-workers gate` command (opensrm-8jd.2).

The legacy `nthlayer-workers observe check-deploy` writes to a local
SQLite assessment store; the canonical v1.5 path is the top-level
`gate` subcommand which submits a `deploy_gate` assessment to the
core API (see decisions/legacy-cli-maintenance-mode.md).
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from nthlayer_common.api_client import APIResult

from nthlayer_workers.gate_defaults import (
    DEFAULT_MAX_EVIDENCE_AGE_SECONDS,
    GATE_ASSESSMENT_FETCH_LIMIT,
)


@pytest.fixture
def gate_args():
    """Minimal args namespace for _gate_async."""
    return argparse.Namespace(
        service="fraud-detect",
        tier="critical",
        commit_sha="abc1234",
        core_url="http://core:8000",
        max_evidence_age=DEFAULT_MAX_EVIDENCE_AGE_SECONDS,   # the parser's default
        allow_missing_evidence=False,
    )


def _make_manifest_response():
    return APIResult(
        ok=True, status_code=200,
        data={"name": "fraud-detect", "tier": "critical", "type": "ai-gate"},
    )


def _make_slo_assessment_dict(
    slo_name: str, percent_consumed: float, status: str, age_seconds: float = 10.0,
):
    """Shape matches what get_assessments would return for a slo_status
    assessment: the record observe posted, its created_at the producer's
    isoformat(), age_seconds before the gate runs."""
    created_at = datetime.now(UTC) - timedelta(seconds=age_seconds)
    return {
        "id": f"asm-{slo_name}-001",
        "kind": "slo_status",
        "service": "fraud-detect",
        "created_at": created_at.isoformat(),
        "producer": "nthlayer-observe",
        "data": {
            "slo_name": slo_name,
            "objective": 99.9,
            "window": "30d",
            "total_budget_minutes": 1440.0,
            "current_sli": 99.0,
            "burned_minutes": 100.0,
            "percent_consumed": percent_consumed,
            "status": status,
        },
    }


class TestGateCLISubmitsAssessment:
    """The gate command submits a `deploy_gate` assessment via core API."""

    @pytest.mark.asyncio
    async def test_approved_path_submits_deploy_gate_assessment(self, gate_args):
        """Healthy budget → APPROVED → exit 0 → deploy_gate assessment submitted."""
        from nthlayer_workers.cli import _gate_async

        client = AsyncMock()
        client.get_manifest = AsyncMock(return_value=_make_manifest_response())
        client.get_assessments = AsyncMock(return_value=APIResult(
            ok=True, status_code=200,
            data=[_make_slo_assessment_dict("availability", 12.0, "HEALTHY")],
        ))
        submitted = []
        client.submit_assessment = AsyncMock(
            side_effect=lambda envelope: (
                submitted.append(envelope), APIResult(ok=True, status_code=201, data={})
            )[1]
        )

        with patch("nthlayer_common.api_client.CoreAPIClient", return_value=client):
            exit_code = await _gate_async(gate_args)

        assert exit_code == 0
        # Core's page cap (LIMIT_CAP, published as maximum: 1000 in core's
        # docs/api/openapi.json), not the client's default of 100 [opensrm-bx71].
        client.get_assessments.assert_awaited_once_with(
            service="fraud-detect", kind="slo_status", limit=GATE_ASSESSMENT_FETCH_LIMIT,
        )
        assert GATE_ASSESSMENT_FETCH_LIMIT == 1000
        assert client.submit_assessment.await_count == 1
        envelope = submitted[0]
        # Pull the inner assessment data out of the CloudEvents envelope.
        data = envelope.get("data", envelope)
        assert data.get("kind") == "deploy_gate"
        assert data.get("service") == "fraud-detect"
        inner = data.get("data", {})
        assert inner.get("decision") == "approved"
        assert inner.get("commit_sha") == "abc1234"

    @pytest.mark.asyncio
    async def test_blocked_path_still_submits_assessment(self, gate_args):
        """A BLOCKED gate result still records the assessment audit trail."""
        from nthlayer_workers.cli import _gate_async

        client = AsyncMock()
        client.get_manifest = AsyncMock(return_value=_make_manifest_response())
        # Critical tier blocks at >= 50% remaining (default policy);
        # 95% consumed = 5% remaining → BLOCKED.
        client.get_assessments = AsyncMock(return_value=APIResult(
            ok=True, status_code=200,
            data=[_make_slo_assessment_dict("availability", 95.0, "EXHAUSTED")],
        ))
        submitted = []
        client.submit_assessment = AsyncMock(
            side_effect=lambda envelope: (
                submitted.append(envelope), APIResult(ok=True, status_code=201, data={})
            )[1]
        )

        with patch("nthlayer_common.api_client.CoreAPIClient", return_value=client):
            exit_code = await _gate_async(gate_args)

        assert exit_code == 2
        assert client.submit_assessment.await_count == 1
        envelope = submitted[0]
        data = envelope.get("data", envelope)
        assert data.get("kind") == "deploy_gate"
        assert data.get("data", {}).get("decision") == "blocked"

    @pytest.mark.asyncio
    async def test_no_budget_data_is_a_warning_with_no_budget_figure(self, gate_args, capsys):
        """Every reading for the service is NO_DATA (generate's rules are not
        loaded): the gate warns, exits 0 and states no budget [opensrm-9qa6]."""
        import json

        from nthlayer_workers.cli import _gate_async

        no_data = _make_slo_assessment_dict("availability", 0.0, "NO_DATA")
        for key in ("current_sli", "burned_minutes", "percent_consumed"):
            del no_data["data"][key]
        no_data["data"]["error"] = "no error budget series"

        client = AsyncMock()
        client.get_manifest = AsyncMock(return_value=_make_manifest_response())
        client.get_assessments = AsyncMock(return_value=APIResult(
            ok=True, status_code=200, data=[no_data],
        ))
        submitted = []
        client.submit_assessment = AsyncMock(
            side_effect=lambda envelope: (
                submitted.append(envelope), APIResult(ok=True, status_code=201, data={})
            )[1]
        )

        with patch("nthlayer_common.api_client.CoreAPIClient", return_value=client):
            exit_code = await _gate_async(gate_args)

        assert exit_code == 0
        printed = json.loads(capsys.readouterr().out)
        assert printed["decision"] == "WARNING"
        assert printed["budget_remaining_pct"] is None
        inner = submitted[0].get("data", submitted[0]).get("data", {})
        assert inner["decision"] == "warning"
        assert inner["budget_remaining_pct"] is None
        assert inner["slo_count"] == 1

    @pytest.mark.asyncio
    async def test_manifest_fetch_failure_short_circuits(self, gate_args):
        """If the manifest fetch fails, no assessment is submitted (fail closed before evaluation)."""
        from nthlayer_workers.cli import _gate_async

        # Args without explicit tier — _gate_async must fetch the manifest.
        gate_args.tier = None

        client = AsyncMock()
        client.get_manifest = AsyncMock(return_value=APIResult(
            ok=False, status_code=503, error="unavailable",
        ))
        client.get_assessments = AsyncMock()
        client.submit_assessment = AsyncMock()

        with patch("nthlayer_common.api_client.CoreAPIClient", return_value=client):
            exit_code = await _gate_async(gate_args)

        assert exit_code == 1
        client.submit_assessment.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_assessment_carries_parent_slo_ids(self, gate_args):
        """Submitted deploy_gate assessment includes slo_status assessment ids as parent_ids."""
        from nthlayer_workers.cli import _gate_async

        client = AsyncMock()
        client.get_manifest = AsyncMock(return_value=_make_manifest_response())
        slo_dicts = [
            _make_slo_assessment_dict("availability", 30.0, "HEALTHY"),
            _make_slo_assessment_dict("latency", 25.0, "HEALTHY"),
        ]
        client.get_assessments = AsyncMock(return_value=APIResult(
            ok=True, status_code=200, data=slo_dicts,
        ))
        submitted = []
        client.submit_assessment = AsyncMock(
            side_effect=lambda envelope: (
                submitted.append(envelope), APIResult(ok=True, status_code=201, data={})
            )[1]
        )

        with patch("nthlayer_common.api_client.CoreAPIClient", return_value=client):
            await _gate_async(gate_args)

        envelope = submitted[0]
        data = envelope.get("data", envelope)
        parent_ids = data.get("data", {}).get("parent_ids", [])
        # Both slo_status assessments are wired as parents for lineage.
        assert "asm-availability-001" in parent_ids
        assert "asm-latency-001" in parent_ids


def _client(manifest=None, readings=()):
    client = AsyncMock()
    client.get_manifest = AsyncMock(return_value=manifest or _make_manifest_response())
    client.get_assessments = AsyncMock(return_value=APIResult(
        ok=True, status_code=200, data=list(readings),
    ))
    client.submit_assessment = AsyncMock(
        return_value=APIResult(ok=True, status_code=201, data={})
    )
    return client


async def _run(gate_args, client):
    from nthlayer_workers.cli import _gate_async

    with patch("nthlayer_common.api_client.CoreAPIClient", return_value=client):
        return await _gate_async(gate_args)


def _submitted_data(client) -> dict:
    (envelope,), _ = client.submit_assessment.await_args
    return envelope.get("data", envelope).get("data", {})


class TestGateFailsClosed:
    """No fresh evidence is exit 1, could not evaluate [opensrm-ju45]."""

    @pytest.mark.asyncio
    async def test_no_reading_exits_1_and_records_no_gate_decision(self, gate_args, capsys):
        exit_code = await _run(gate_args, _client())

        assert exit_code == 1
        printed = json.loads(capsys.readouterr().out)
        assert (printed["decision"], printed["stale_slos"]) == ("COULD_NOT_EVALUATE", [])
        assert "allow_missing_evidence" not in printed

    @pytest.mark.asyncio
    async def test_no_reading_submits_nothing(self, gate_args):
        client = _client()
        assert await _run(gate_args, client) == 1
        client.submit_assessment.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_stale_reading_exits_1_naming_the_slo(self, gate_args, capsys):
        reading = _make_slo_assessment_dict("availability", 10.0, "HEALTHY", age_seconds=600)
        client = _client(readings=[reading])

        assert await _run(gate_args, client) == 1
        printed = json.loads(capsys.readouterr().out)
        assert (printed["decision"], printed["stale_slos"]) == (
            "COULD_NOT_EVALUATE", ["availability"],
        )
        client.submit_assessment.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_max_evidence_age_reaches_the_evaluator(self, gate_args):
        reading = _make_slo_assessment_dict("availability", 10.0, "HEALTHY", age_seconds=600)
        gate_args.max_evidence_age = 900.0
        assert await _run(gate_args, _client(readings=[reading])) == 0

    @pytest.mark.asyncio
    async def test_allow_missing_evidence_warns_exits_0_and_says_so(self, gate_args, capsys):
        gate_args.allow_missing_evidence = True
        client = _client()

        assert await _run(gate_args, client) == 0
        printed = json.loads(capsys.readouterr().out)
        assert (printed["decision"], printed["allow_missing_evidence"]) == ("WARNING", True)
        inner = _submitted_data(client)
        assert (inner["decision"], inner["allow_missing_evidence"]) == ("warning", True)

    @pytest.mark.asyncio
    async def test_the_most_spent_slo_blocks(self, gate_args, capsys):
        readings = [
            _make_slo_assessment_dict("availability", 95.0, "CRITICAL"),
            _make_slo_assessment_dict("latency", 40.0, "HEALTHY"),
        ]
        assert await _run(gate_args, _client(readings=readings)) == 2
        printed = json.loads(capsys.readouterr().out)
        assert (printed["decision"], printed["worst_slo"]) == ("BLOCKED", "availability")


class TestGateTier:
    """An unknown or missing tier is exit 1, not standard [opensrm-bc5a]."""

    @pytest.mark.asyncio
    async def test_an_unknown_tier_flag_exits_1(self, gate_args):
        gate_args.tier = "gold"
        client = _client(readings=[_make_slo_assessment_dict("availability", 10.0, "HEALTHY")])
        assert await _run(gate_args, client) == 1
        client.submit_assessment.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_manifest_without_a_tier_exits_1(self, gate_args):
        gate_args.tier = None
        manifest = APIResult(ok=True, status_code=200, data={"name": "fraud-detect"})
        client = _client(manifest=manifest)
        assert await _run(gate_args, client) == 1
        client.get_assessments.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_manifest_tier_alias_gets_its_thresholds(self, gate_args, capsys):
        """tier-1 is a tier the manifest model accepts; it used to read as standard."""
        gate_args.tier = None
        manifest = APIResult(ok=True, status_code=200,
                             data={"name": "fraud-detect", "tier": "tier-1"})
        readings = [_make_slo_assessment_dict("availability", 92.0, "CRITICAL")]
        assert await _run(gate_args, _client(manifest=manifest, readings=readings)) == 2
        assert json.loads(capsys.readouterr().out)["tier"] == "critical"


class TestGateFlags:
    """The flags are wired through the real parser."""

    def test_defaults(self):
        from nthlayer_workers.cli import build_parser

        args = build_parser().parse_args(["gate", "--service", "s"])
        assert (args.max_evidence_age, args.allow_missing_evidence) == (180.0, False)

    def test_values_parse(self):
        from nthlayer_workers.cli import build_parser

        args = build_parser().parse_args([
            "gate", "--service", "s", "--max-evidence-age", "300",
            "--allow-missing-evidence",
        ])
        assert (args.max_evidence_age, args.allow_missing_evidence) == (300.0, True)

    def test_thirty_days_is_the_largest_age_accepted(self):
        """The bound is inclusive: 30 days parses, a second more is refused."""
        from nthlayer_workers.cli import build_parser

        bound = 30 * 24 * 3600
        args = build_parser().parse_args(
            ["gate", "--service", "s", "--max-evidence-age", str(bound)]
        )
        assert args.max_evidence_age == float(bound)
        with pytest.raises(SystemExit):
            build_parser().parse_args(
                ["gate", "--service", "s", "--max-evidence-age", str(bound + 1)]
            )

    def test_the_help_names_the_default_the_parser_uses(self):
        import argparse

        from nthlayer_workers.cli import build_parser
        from nthlayer_workers.gate_defaults import DEFAULT_MAX_EVIDENCE_AGE_SECONDS

        gate = next(
            a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction)
        ).choices["gate"]
        action = next(a for a in gate._actions if "--max-evidence-age" in a.option_strings)
        assert action.default == DEFAULT_MAX_EVIDENCE_AGE_SECONDS
        assert f"(default: {DEFAULT_MAX_EVIDENCE_AGE_SECONDS:g}," in action.help

    @pytest.mark.parametrize("value", ["0", "-5", "nan", "inf", "x", str(31 * 24 * 3600)])
    def test_an_unusable_age_is_refused(self, value):
        from nthlayer_workers.cli import build_parser

        with pytest.raises(SystemExit) as exc:
            build_parser().parse_args(["gate", "--service", "s", "--max-evidence-age", value])
        assert exc.value.code == 2
