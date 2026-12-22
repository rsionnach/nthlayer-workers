"""The measure worker evaluates a judgment SLO that declares no query (opensrm-7jzr).

A v2 ``spec.judgment_slo`` entry carries no indicator query: nthlayer-common's
parser leaves ``indicator_query`` None and nthlayer-core serves no such key.
The worker used to return without a word, so a v2 judgment SLO was never
evaluated. It now builds the query from the judgment type, as the CLI does
(``adapters/prometheus.judgment_query``), and says so once when it cannot.

PROVENANCE. Each manifest is a real v2 example from the OpenSRM checkout
(``spec/v2/examples/service-manifest-full.yaml``), or that file with one
``judgment_slo`` item changed, loaded by nthlayer-common's ``load_manifest``.
``_served`` gives its SLO entries exactly as nthlayer-core's
``catalogue.manifest_to_dict`` serves them (nthlayer-core
src/nthlayer_core/catalogue.py: name/target/slo_type/window, then
judgment_type and indicator_query only when set). The manifest-level keys
around them are trimmed (thresholds and contracts empty), as measure's SLO
phase reads only ``name`` and ``slos``. The Prometheus value a built query returns is a 0.0-1.0 RATE
(``judgment_ratio_query``'s contract, nthlayer-common).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import structlog
from nthlayer_common.api_client import APIResult
from nthlayer_common.manifest import judgment_ratio_query, load_manifest

from nthlayer_workers.measure.worker import MeasureModule
from tests.conftest import opensrm_spec_dir

_HCF_REF = '    - $ref: "./judgment-slos/02-high-confidence-failure.yaml"\n'
# The outcomes item of spec/v2/examples/judgment-slos/04-outcomes.yaml, inline
# (that file names another service, so it cannot be $ref'd from this one).
_OUTCOMES_INLINE = """    - judgment_type: outcomes
      outcome_signal:
        source: retrospective-analysis
        window: 1h
      target:
        desired_outcome_rate: 0.9
"""
# The audit_sampling item of spec/v2/examples/judgment-slos/03-audit-sampling.yaml,
# inline for the same reason: a judgment type with no query builder.
_AUDIT_INLINE = """    - judgment_type: audit_sampling
      sampling:
        overall_rate: 0.01
      target:
        audit_completion_rate: 0.95
"""
_REVERSAL_WINDOW = "        window: 7d\n        source: lineage"


def _served(manifest) -> dict:
    slos = []
    for slo in manifest.slos:
        entry = {"name": slo.name, "target": slo.target, "slo_type": slo.slo_type,
                 "window": slo.window}
        if slo.judgment_type:
            entry["judgment_type"] = slo.judgment_type
        if slo.indicator_query:
            entry["indicator_query"] = slo.indicator_query
        slos.append(entry)
    return {"name": manifest.name, "team": manifest.team, "tier": manifest.tier,
            "type": manifest.type, "slos": slos, "judgment_thresholds": [],
            "dependencies": [], "contracts": []}


def _examples(tmp_path: Path) -> Path:
    copy = tmp_path / "examples"
    shutil.copytree(opensrm_spec_dir() / "spec" / "v2" / "examples", copy)
    return copy


def _manifest(tmp_path: Path, edit=None) -> dict:
    examples = _examples(tmp_path)
    path = examples / "service-manifest-full.yaml"
    if edit is not None:
        text = path.read_text()
        edited = edit(text)
        assert edited != text, "the edit did not apply to the example"
        path = examples / "edited.yaml"
        path.write_text(edited)
    return _served(load_manifest(path, suppress_deprecation_warning=True))


async def _cycle(manifest: dict, values: dict[str, float],
                 cycles: int = 1) -> tuple[list[dict], list[str], list]:
    queried: list[str] = []

    async def sli(query: str):
        queried.append(query)
        return values.get(query)

    provider = AsyncMock()
    provider.get_sli_value = AsyncMock(side_effect=sli)
    provider.aclose = AsyncMock()
    client = AsyncMock()
    client.get_manifests = AsyncMock(return_value=APIResult(ok=True, status_code=200,
                                                            data=[manifest]))
    submitted: list[dict] = []
    client.submit_assessment = AsyncMock(side_effect=lambda a: (
        submitted.append(a.get("data", a)), APIResult(ok=True, status_code=201, data={}))[1])
    client.submit_verdict = AsyncMock(return_value=APIResult(ok=True, status_code=201, data={}))
    module = MeasureModule(client=client, prometheus_url="http://prom:9090")
    with patch("nthlayer_workers.measure.worker.PrometheusProvider", return_value=provider), \
            structlog.testing.capture_logs() as logs:
        for _ in range(cycles):
            await module.process_cycle()
    evaluations = [a for a in submitted if a.get("kind") == "judgment_slo_evaluation"]
    return evaluations, queried, logs


_REVERSAL_QUERY = judgment_ratio_query("reversal_rate", "payment-service", "7d")


def test_the_example_serves_a_judgment_slo_with_no_query(tmp_path):
    served = _manifest(tmp_path)
    reversal = next(s for s in served["slos"] if s["name"] == "payment-service-reversal_rate")
    assert reversal == {"name": "payment-service-reversal_rate", "target": 95.0,
                        "slo_type": "availability", "window": "7d",
                        "judgment_type": "reversal_rate"}


@pytest.mark.parametrize(("rate", "status", "sli_pct"), [
    (0.02, "healthy", 98.0),   # 2% reversed: SLI 98 >= target 95
    (0.10, "breach", 90.0),    # 10% reversed: SLI 90 < target 95
])
async def test_a_reversal_rate_slo_with_no_query_is_evaluated_from_its_rate(
        tmp_path, rate, status, sli_pct):
    evaluations, queried, _ = await _cycle(_manifest(tmp_path), {_REVERSAL_QUERY: rate})
    assert _REVERSAL_QUERY in queried
    (reversal,) = [e for e in evaluations if e["data"]["slo_name"] == "payment-service-reversal_rate"]
    assert reversal["service"] == "payment-service"
    assert reversal["data"]["status"] == status
    assert reversal["data"]["current_value"] == pytest.approx(sli_pct)
    assert reversal["data"]["target"] == 95.0


_HCF_QUERY_MARK = "gen_ai_overrides_hcf_total"  # the CLI's hcf builder (adapters/prometheus.py)


def _hcf_query(queried: list[str]) -> str:
    (query,) = [q for q in queried if _HCF_QUERY_MARK in q]
    return query


async def test_a_high_confidence_failure_slo_with_no_query_is_evaluated(tmp_path):
    manifest = _manifest(tmp_path)
    _, queried, _ = await _cycle(manifest, {})
    hcf = _hcf_query(queried)
    assert '[30d]' in hcf and 'service="payment-service"' in hcf
    evaluations, _, _ = await _cycle(manifest, {hcf: 0.01})
    (entry,) = [e for e in evaluations if e["data"]["slo_name"] == "payment-service-hcf"]
    assert entry["data"]["current_value"] == pytest.approx(99.0)  # target 98.0
    assert entry["data"]["status"] == "healthy"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")],
                         ids=["nan", "inf", "-inf"])
async def test_a_non_finite_reading_is_no_data_not_a_breach(tmp_path, value):
    """Prometheus answers 0/0 with NaN, which get_sli_value returns as a
    float: an unguarded ratio such as the hcf builder over a quiet window."""
    manifest = _manifest(tmp_path)
    _, queried, _ = await _cycle(manifest, {})
    evaluations, _, _ = await _cycle(manifest, {_hcf_query(queried): value,
                                                _REVERSAL_QUERY: value})
    unread = {"payment-service-hcf", "payment-service-reversal_rate"}
    statuses = {(e["data"]["slo_name"], e["data"]["status"], e["data"]["reason"],
                 e["data"]["current_value"])
                for e in evaluations if e["data"]["slo_name"] in unread}
    # Recorded as no reading [opensrm-mxb5], never judged as a breach.
    assert statuses == {(name, "no_data", "no_reading", None) for name in unread}


async def test_a_declared_query_is_used_as_an_sli_without_inverting(tmp_path):
    manifest = _manifest(tmp_path)
    declared = "sum(my_good) / sum(my_total)"
    for slo in manifest["slos"]:
        if slo["name"] == "payment-service-reversal_rate":
            slo["indicator_query"] = declared
    evaluations, queried, _ = await _cycle(manifest, {declared: 0.97})
    assert declared in queried and _REVERSAL_QUERY not in queried
    (reversal,) = [e for e in evaluations if e["data"]["slo_name"] == "payment-service-reversal_rate"]
    assert reversal["data"]["current_value"] == pytest.approx(97.0)
    assert reversal["data"]["status"] == "healthy"


def _not_evaluable(logs) -> list[tuple]:
    return [(e["slo"], e["judgment_type"], e["reason"]) for e in logs
            if e["event"] == "measure_slo_not_evaluable"]


async def test_a_type_with_no_builder_is_reported_not_skipped_silently(tmp_path):
    manifest = _manifest(tmp_path, lambda t: t.replace(_HCF_REF, _AUDIT_INLINE))
    assert any(s.get("judgment_type") == "audit_sampling" for s in manifest["slos"])
    evaluations, _, logs = await _cycle(manifest, {_REVERSAL_QUERY: 0.02})
    assert _not_evaluable(logs) == [
        ("payment-service-audit_sampling", "audit_sampling", "no_query_builder"),
    ]
    assert [e["data"]["slo_name"] for e in evaluations] == ["payment-service-reversal_rate"]


async def test_an_outcomes_slo_reads_the_contract_ratio_inverted(tmp_path):
    """The spec's v2 outcomes item declares no query, so the worker builds
    common's contract ratio, incorrect over resolved outcomes, and inverts
    it: 4% incorrect is a 96% SLI against the 90 its desired_outcome_rate
    of 0.9 gives (opensrm-90xp.2)."""
    manifest = _manifest(tmp_path, lambda t: t.replace(_HCF_REF, _OUTCOMES_INLINE))
    (outcomes,) = [s for s in manifest["slos"] if s.get("judgment_type") == "outcomes"]
    query = judgment_ratio_query("outcomes", "payment-service", outcomes["window"] or "7d")
    evaluations, queried, logs = await _cycle(manifest, {_REVERSAL_QUERY: 0.02, query: 0.04})
    assert query in queried
    assert _not_evaluable(logs) == []
    (entry,) = [e for e in evaluations if e["data"]["slo_name"] == "payment-service-outcomes"]
    assert entry["data"]["current_value"] == pytest.approx(96.0)
    assert entry["data"]["status"] == "healthy"


async def test_a_window_the_ratio_contract_refuses_is_reported(tmp_path):
    manifest = _manifest(tmp_path, lambda t: t.replace(
        _REVERSAL_WINDOW, _REVERSAL_WINDOW.replace("7d", "1h30m")))
    evaluations, queried, logs = await _cycle(manifest, {})
    assert ("payment-service-reversal_rate", "reversal_rate", "query_refused") in _not_evaluable(logs)
    assert not any("1h30m" in q for q in queried)
    assert all(e["data"]["slo_name"] != "payment-service-reversal_rate" for e in evaluations)


async def test_not_evaluable_is_said_once_per_process(tmp_path):
    manifest = _manifest(tmp_path, lambda t: t.replace(_HCF_REF, _AUDIT_INLINE))
    _, _, logs = await _cycle(manifest, {}, cycles=2)
    assert _not_evaluable(logs) == [
        ("payment-service-audit_sampling", "audit_sampling", "no_query_builder"),
    ]
