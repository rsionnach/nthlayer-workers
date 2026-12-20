# tests/test_prometheus.py
"""Tests for the Prometheus polling adapter with mocked HTTP responses."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from nthlayer_common.manifest import (
    ERROR_BUDGET_REMAINING,
    JUDGMENT_RATIOS,
    judgment_ratio_query,
)
from nthlayer_common.manifest.models import SLODefinition as ManifestSLO

from nthlayer_workers.measure.adapters.prometheus import (
    _JUDGMENT_SLO_QUERIES,
    EvaluationResult,
    SLODefinition,
    _query_for,
    count_consecutive_breaches,
    evaluate_slos,
    evaluation_custom_metadata,
    load_specs,
    query_firing_alerts,
    query_prometheus,
)

# --- Fixtures ---

SAMPLE_SPEC = """\
apiVersion: srm/v1
kind: ServiceReliabilityManifest
metadata:
  name: fraud-detect
  team: payments-ml
  tier: critical
spec:
  type: ai-gate
  slos:
    availability:
      target: 99.9
      window: 30d
    reversal_rate:
      target: 98.5
      window: 7d
    latency:
      target: 100
      unit: ms
      percentile: p99
      window: 30d
"""


@pytest.fixture
def specs_dir(tmp_path):
    spec_file = tmp_path / "fraud-detect.yaml"
    spec_file.write_text(SAMPLE_SPEC)
    return tmp_path


@pytest.fixture
def verdict_store():
    from nthlayer_common.verdicts import MemoryStore
    return MemoryStore()


# --- load_specs tests ---

def test_load_specs_parses_slos(specs_dir):
    slos = load_specs(specs_dir).slos
    assert len(slos) == 3
    names = {s.slo_name for s in slos}
    assert names == {"availability", "reversal_rate", "latency"}


def test_load_specs_classifies_judgment_slos(specs_dir):
    slos = load_specs(specs_dir).slos
    by_name = {s.slo_name: s for s in slos}
    assert by_name["reversal_rate"].slo_type == "judgment"
    assert by_name["availability"].slo_type == "traditional"
    assert by_name["latency"].slo_type == "traditional"


def test_load_specs_keeps_the_canonical_target_convention(specs_dir):
    """The adapter used to divide availability targets by 100, producing 0.999
    from a 99.9 spec — a second, local copy of a convention
    nthlayer-common owns (CLAUDE.md hard rule 1: targets are 0-100).
    Nothing consumed the normalised value: evaluate_slos ignores
    availability's target entirely, comparing an error-budget ratio against
    zero. Deleted with the hand-rolled reader (opensrm-fxln).
    """
    slos = load_specs(specs_dir).slos
    avail = next(s for s in slos if s.slo_name == "availability")
    assert avail.target == pytest.approx(99.9)


def test_load_specs_builds_promql(specs_dir):
    slos = load_specs(specs_dir).slos
    rev = next(s for s in slos if s.slo_name == "reversal_rate")
    assert "nthlayer_reversals_total" in rev.query
    assert "nthlayer_decisions_total" in rev.query
    assert "fraud-detect" in rev.query


def test_load_specs_empty_dir(tmp_path):
    slos = load_specs(tmp_path).slos
    assert slos == []


# --- the judgment PromQL builders (opensrm-y7dd: lookup-dict refactor) ---
# Exercised directly: the _judgment_slo_query wrapper was deleted in
# opensrm-fxln once _query_for read the dict itself, and a second accessor
# that disagreed with the live one about unknown types was worse than none.


def test_judgment_query_builder_reversal_rate():
    # Series names from OpenSRM's Telemetry Addendum A1 §4.5 (the "Name"
    # column for Decisions and Reversals), not from the builder: reversals
    # over decisions, each filtered on N3's `service` label (opensrm-vgub).
    # Zero when decisions exist and no reversal has yet (a counter has no
    # series before its first event); no sample, not NaN, when there are
    # no decisions (opensrm-wo62.3, the expression generate records).
    q = _JUDGMENT_SLO_QUERIES["reversal_rate"]("fraud-detect", "5m")
    reversals = 'sum(increase(nthlayer_reversals_total{service="fraud-detect"}[5m]))'
    decisions = 'sum(increase(nthlayer_decisions_total{service="fraud-detect"}[5m]))'
    assert q == f"({reversals} or (0 * {decisions})) / ({decisions} > 0)"


def test_reversal_rate_query_is_commons_contract():
    # One expression for generate's rules and this query (opensrm-wo62.3).
    q = _JUDGMENT_SLO_QUERIES["reversal_rate"]("fraud-detect", "5m")
    assert q == judgment_ratio_query("reversal_rate", "fraud-detect", "5m")


def test_every_contract_ratio_kind_has_a_query():
    # A kind nthlayer-common adds to JUDGMENT_RATIOS gets recording rules
    # from generate; measure must query it too, not fall through to the
    # generic recording-rule convention (opensrm-wo62.3).
    assert set(JUDGMENT_RATIOS) <= set(_JUDGMENT_SLO_QUERIES)
    for kind in JUDGMENT_RATIOS:
        assert _JUDGMENT_SLO_QUERIES[kind]("svc", "7d") == judgment_ratio_query(kind, "svc", "7d")


@pytest.mark.parametrize("window", ["1h30m", "0d", "P7D", 7, 0, ""])
def test_a_window_the_contract_refuses_is_not_evaluable(window, caplog):
    # srm/v1 and v2 parsers take window unchecked; the contract refuses
    # these (1h30m, P7D, an int and "" break schema.json's Duration; 0d is
    # its own positive-range rule). A falsy window is refused too, not
    # defaulted to 7d. The SLO is then not evaluable, with a warning saying why,
    # instead of a query Prometheus rejects.
    slo = ManifestSLO(
        name="model-quality",
        target=98.5,
        slo_type="judgment",
        window=window,
        judgment_type="reversal_rate",
    )
    with caplog.at_level(logging.WARNING, logger="nthlayer_workers.measure.adapters.prometheus"):
        assert _query_for("fraud-detect", slo) == ("", "not_evaluable")
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.args[:2] == ("fraud-detect", "model-quality")
    # ... and says why: the contract's refusal, naming the window.
    assert isinstance(record.args[2], ValueError)
    assert repr(window) in str(record.args[2])


@pytest.mark.parametrize("service", ["", 123])
def test_a_name_the_contract_refuses_is_not_evaluable(service, caplog):
    # srm/v1 loads metadata.name 123 as an int, unchecked; "" would select
    # every series lacking the label.
    slo = ManifestSLO(
        name="model-quality",
        target=98.5,
        slo_type="judgment",
        window="7d",
        judgment_type="reversal_rate",
    )
    with caplog.at_level(logging.WARNING, logger="nthlayer_workers.measure.adapters.prometheus"):
        assert _query_for(service, slo) == ("", "not_evaluable")
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert isinstance(record.args[2], ValueError)
    assert repr(service) in str(record.args[2])


def test_reversal_rate_reads_no_gen_ai_series():
    # A1 §4.5 N1: a series OpenSRM defines MUST NOT use the gen_ai_ prefix.
    q = _JUDGMENT_SLO_QUERIES["reversal_rate"]("fraud-detect", "7d")
    assert "gen_ai_" not in q


def test_judgment_query_builder_high_confidence_failure():
    q = _JUDGMENT_SLO_QUERIES["high_confidence_failure"]("svc-a", "10m")
    assert "gen_ai_overrides_hcf_total" in q
    assert 'confidence_bucket="high"' in q


def test_unbuilt_judgment_type_falls_back_to_recording_rule():
    # Two of the five V2_JUDGMENT_SLO_TYPES have no builder above. They must
    # reach the recording-rule convention, NOT the empty string the deleted
    # wrapper returned: Prometheus 400s on an empty query, and
    # query_prometheus reads that failure as no-data and skips the SLO —
    # unbreachable, silently (opensrm-fxln).
    slo = ManifestSLO(
        name="drift-watch",
        target=98.0,
        slo_type="judgment",
        window="5m",
        judgment_type="segment_disparity",
    )
    assert _query_for("svc", slo)[0] == 'slo:drift-watch:ratio{service="svc"}'


def test_judgment_type_not_slo_name_selects_the_builder():
    # In v2 metadata.name is author-chosen and independent of
    # spec.judgment_type. An SLO named anything must still get the builder
    # its TYPE names.
    slo = ManifestSLO(
        name="model-quality",
        target=98.5,
        slo_type="judgment",
        window="5m",
        judgment_type="reversal_rate",
    )
    assert "nthlayer_reversals_total" in _query_for("fraud-detect", slo)[0]


# --- query_firing_alerts tests ---

@pytest.mark.asyncio
async def test_query_firing_alerts_returns_firing():
    import httpx

    mock_response = httpx.Response(
        200,
        json={"data": {"alerts": [
            {"state": "firing", "labels": {"service": "fraud-detect", "alertname": "HighErrorRate", "severity": "critical"}, "activeAt": "2026-03-25T10:00:00Z"},
            {"state": "pending", "labels": {"service": "fraud-detect", "alertname": "Other"}},
            {"state": "firing", "labels": {"service": "payment-api", "alertname": "LatencyHigh", "severity": "warning"}, "activeAt": "2026-03-25T10:01:00Z"},
        ]}},
        request=httpx.Request("GET", "http://test/api/v1/alerts"),
    )

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_response

    alerts = await query_firing_alerts(mock_client, "http://test")
    assert len(alerts) == 2  # only firing, not pending


@pytest.mark.asyncio
async def test_query_firing_alerts_filters_by_service():
    import httpx

    mock_response = httpx.Response(
        200,
        json={"data": {"alerts": [
            {"state": "firing", "labels": {"service": "fraud-detect", "alertname": "A"}, "activeAt": "2026-03-25T10:00:00Z"},
            {"state": "firing", "labels": {"service": "payment-api", "alertname": "B"}, "activeAt": "2026-03-25T10:01:00Z"},
        ]}},
        request=httpx.Request("GET", "http://test/api/v1/alerts"),
    )

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_response

    alerts = await query_firing_alerts(mock_client, "http://test", service="fraud-detect")
    assert len(alerts) == 1
    assert alerts[0]["labels"]["service"] == "fraud-detect"


# --- query_prometheus tests ---

@pytest.mark.asyncio
async def test_query_prometheus_returns_value():
    import httpx

    mock_response = httpx.Response(
        200,
        json={"data": {"result": [{"value": [1234567890, "0.08"]}]}},
        request=httpx.Request("GET", "http://test/api/v1/query"),
    )

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_response

    result = await query_prometheus(mock_client, "http://test", "some_query")
    assert result == pytest.approx(0.08)


@pytest.mark.asyncio
async def test_query_prometheus_returns_none_on_empty():
    import httpx

    mock_response = httpx.Response(
        200,
        json={"data": {"result": []}},
        request=httpx.Request("GET", "http://test/api/v1/query"),
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.httpx.AsyncClient"):
        mock_client = AsyncMock()
        mock_client.get.return_value = mock_response

        result = await query_prometheus(mock_client, "http://test", "some_query")
        assert result is None


@pytest.mark.asyncio
async def test_query_prometheus_returns_none_on_nan():
    import httpx

    mock_response = httpx.Response(
        200,
        json={"data": {"result": [{"value": [1234567890, "NaN"]}]}},
        request=httpx.Request("GET", "http://test/api/v1/query"),
    )

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_response

    result = await query_prometheus(mock_client, "http://test", "some_query")
    assert result is None


# --- count_consecutive_breaches tests ---

def test_consecutive_breaches_counts_from_newest():
    from nthlayer_common.verdicts import create

    verdicts = []
    for i in range(5):
        v = create(
            subject={"type": "evaluation", "ref": "fraud-detect", "summary": f"test {i}"},
            judgment={"action": "flag", "confidence": 0.9},
            producer={"system": "nthlayer-measure"},
            metadata={"custom": evaluation_custom_metadata(EvaluationResult(
                service="fraud-detect", slo_name="reversal_rate",
                slo_type="judgment", target=95.0, current_value=0.08,
                breach=False, consecutive=0, raw_breach=True,
            ))},
        )
        verdicts.append(v)

    # Sort newest first (they're already in order, so reverse)
    verdicts.reverse()

    count = count_consecutive_breaches(verdicts, "fraud-detect", "reversal_rate")
    assert count == 5


def test_consecutive_breaches_stops_at_non_breach():
    from nthlayer_common.verdicts import create

    verdicts = []
    # 3 breaches, then 1 non-breach, then 2 breaches (older)
    for raw_breach in [True, True, True, False, True, True]:
        v = create(
            subject={"type": "evaluation", "ref": "fraud-detect", "summary": "test"},
            judgment={"action": "flag", "confidence": 0.9},
            producer={"system": "nthlayer-measure"},
            metadata={"custom": evaluation_custom_metadata(EvaluationResult(
                service="fraud-detect", slo_name="reversal_rate",
                slo_type="judgment", target=95.0,
                current_value=0.08 if raw_breach else 0.02,
                breach=False, consecutive=0, raw_breach=raw_breach,
            ))},
        )
        verdicts.append(v)

    # Already in newest-first order
    count = count_consecutive_breaches(verdicts, "fraud-detect", "reversal_rate")
    assert count == 3


def test_consecutive_breaches_zero_when_no_breach():
    from nthlayer_common.verdicts import create

    v = create(
        subject={"type": "evaluation", "ref": "fraud-detect", "summary": "test"},
        judgment={"action": "approve", "confidence": 0.9},
        producer={"system": "nthlayer-measure"},
        metadata={"custom": {"slo_name": "reversal_rate", "breach": False}},
    )
    count = count_consecutive_breaches([v], "fraud-detect", "reversal_rate")
    assert count == 0


# --- evaluate_slos tests ---

@pytest.mark.asyncio
async def test_evaluate_slos_healthy_no_breach(verdict_store):
    slo = SLODefinition(
        service="fraud-detect", slo_name="reversal_rate", slo_type="judgment",
        target=95.0, window="7d", query="test_query",
        query_kind="judgment_rate",
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.query_prometheus") as mock_query:
        mock_query.return_value = 0.02  # 2% reversed -> 98% SLI, above 95
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert len(results) == 1
    assert results[0].breach is False
    assert results[0].consecutive == 0


@pytest.mark.asyncio
async def test_evaluate_slos_judgment_hysteresis_not_reached(verdict_store):
    """Judgment SLO breaches but hasn't hit consecutive threshold yet."""
    # target in the canonical 0-100 convention: at least 95% not reversed
    # (opensrm-fxln — these fixtures previously used a 0.05 RATIO, which
    # agreed with the dead comparison and is why it looked correct).
    slo = SLODefinition(
        service="fraud-detect", slo_name="reversal_rate", slo_type="judgment",
        target=95.0, window="7d", query="test_query",
        query_kind="judgment_rate",
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.query_prometheus") as mock_query:
        mock_query.return_value = 0.08  # 8% reversed -> 92% SLI, under 95
        results = await evaluate_slos("http://prom", [slo], verdict_store, hysteresis_threshold=3)

    assert len(results) == 1
    assert results[0].breach is False  # Not enough consecutive
    assert results[0].consecutive == 1


# test_evaluate_slos_judgment_hysteresis_reached was deleted in opensrm-fxln.
# It hand-built its prior-window verdicts with `target: 0.05` — a 0-1 ratio
# that cmd_evaluate_once never writes, since it stores the manifest's 0-100
# target. That unreal shape was the only thing that satisfied the counter's
# `current > target`, so the test passed while the real pipeline could not
# reach the threshold at all. Superseded by
# test_judgment_hysteresis_reaches_threshold_over_real_verdicts, which seeds
# through evaluation_custom_metadata.


@pytest.mark.asyncio
async def test_evaluate_slos_traditional_no_hysteresis(verdict_store):
    """Traditional SLOs breach immediately (Prometheus handles hysteresis)."""
    slo = SLODefinition(
        service="fraud-detect", slo_name="availability", slo_type="traditional",
        target=0.999, window="30d", query="test_query",
        query_kind="error_budget",
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.query_prometheus") as mock_query:
        mock_query.return_value = -0.05  # Negative error budget = breach
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert len(results) == 1
    assert results[0].breach is True


@pytest.mark.asyncio
async def test_evaluate_slos_recovery_resets_consecutive(verdict_store):
    """Value returning to healthy resets consecutive count."""
    from nthlayer_common.verdicts import create

    # Pre-populate 2 breach verdicts
    for _ in range(2):
        v = create(
            subject={"type": "evaluation", "ref": "fraud-detect", "summary": "breach"},
            judgment={"action": "flag", "confidence": 0.9},
            producer={"system": "nthlayer-measure"},
            # No raw_breach: a verdict written before opensrm-fxln. The
            # counter stops on these rather than guessing their per-window
            # state, so history reads as 0 and recovery is unambiguous.
            metadata={"custom": {"slo_name": "reversal_rate", "breach": True}},
        )
        verdict_store.put(v)

    slo = SLODefinition(
        service="fraud-detect", slo_name="reversal_rate", slo_type="judgment",
        target=95.0, window="7d", query="test_query",
        query_kind="judgment_rate",
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.query_prometheus") as mock_query:
        mock_query.return_value = 0.03  # 3% reversed -> 97% SLI, recovered
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert len(results) == 1
    assert results[0].breach is False
    assert results[0].consecutive == 0


@pytest.mark.asyncio
async def test_evaluate_slos_skips_missing_data(verdict_store):
    """SLOs with no Prometheus data are skipped."""
    slo = SLODefinition(
        service="fraud-detect", slo_name="reversal_rate", slo_type="judgment",
        target=95.0, window="7d", query="test_query",
        query_kind="judgment_rate",
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.query_prometheus") as mock_query:
        mock_query.return_value = None
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert len(results) == 0


# --- opensrm-fxln: judgment SLO targets use the 0-100 convention ---


@pytest.mark.asyncio
async def test_judgment_slo_breaches_when_reversal_exceeds_target(verdict_store):
    """fraud-detect declares `reversal_rate: target: 98.5` — "at least 98.5% of
    decisions must not be reversed" (nthlayer-common CLAUDE.md hard rule 1,
    opensrm-5fff.1). The query returns a reversal RATIO.

    The adapter compared the raw ratio against the 0-100 target:

        0.05 > 98.5  ->  False, always

    so the SLO could never breach. measure/worker.py:240 already does this
    correctly — `current_pct = current_value * 100`, healthy when
    `current_pct >= target` — so the adapter was the outlier, disagreeing
    with its own sibling and with the spec.

    Here 4% reversed means a 96% non-reversal SLI against a 98.5 target:
    a breach.
    """
    slo = SLODefinition(
        service="fraud-detect", slo_name="reversal_rate", slo_type="judgment",
        target=98.5, window="7d", query="test_query",
        query_kind="judgment_rate",
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.query_prometheus") as mock_query:
        mock_query.return_value = 0.04  # 4% reversed -> 96% SLI, under 98.5
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert results[0].consecutive == 1, "a 96% SLI against a 98.5 target is a breach"


@pytest.mark.asyncio
async def test_judgment_slo_healthy_when_reversal_within_target(verdict_store):
    """The other side: 1% reversed is a 99% SLI, comfortably above 98.5.

    Without this, a fix that simply inverted the comparison would pass the
    breach test above while breaching on everything.
    """
    slo = SLODefinition(
        service="fraud-detect", slo_name="reversal_rate", slo_type="judgment",
        target=98.5, window="7d", query="test_query",
        query_kind="judgment_rate",
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.query_prometheus") as mock_query:
        mock_query.return_value = 0.01  # 1% reversed -> 99% SLI
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert results[0].breach is False
    assert results[0].consecutive == 0


# --- opensrm-fxln: load_specs must understand v2, .yml, and count failures ---


def _v1(name: str) -> str:
    return (
        "apiVersion: srm/v1\nkind: ServiceReliabilityManifest\n"
        f"metadata: {{name: {name}, team: t, tier: critical}}\n"
        "spec:\n  type: api\n  slos:\n    availability:\n"
        "      target: 99.9\n      window: 30d\n"
        '      indicator: {query: \'up{job="x"}\'}\n'
    )


def _v2(name: str) -> str:
    return (
        "apiVersion: opensrm.nthlayer.io/v2\nkind: ServiceManifest\n"
        f"metadata: {{name: {name}, labels: {{tier: critical}}}}\n"
        "spec:\n  owner: {group: 'group:default/t'}\n"
        f"  service: {{name: {name}, type: api}}\n"
        "  slo:\n    - apiVersion: openslo/v1\n      kind: SLO\n"
        "      metadata: {name: availability}\n"
        f"      spec:\n        service: {name}\n"
        "        objectives: [{target: 0.999}]\n"
    )


class TestLoadSpecsUnderstandsBothFormats:
    """opensrm-fxln — the adapter hand-rolled v1 parsing and silently
    ignored v2.

    It read `spec.slos`, which exists only in srm/v1. A v2 manifest carries
    `spec.slo` and `spec.judgment_slo`, so slo_defs came back empty and the
    service contributed ZERO SLOs — no error, no warning, exit 0. The whole
    ecosystem migrated to v2 under opensrm-ih0v, so anything migrated was
    silently unmeasured.
    """

    def test_v2_manifest_yields_slos(self, tmp_path):
        (tmp_path / "svc.yaml").write_text(_v2("checkout"))

        loaded = load_specs(tmp_path)

        assert [s.service for s in loaded.slos] == ["checkout"]

    def test_v1_and_v2_in_one_directory_both_load(self, tmp_path):
        (tmp_path / "old.yaml").write_text(_v1("legacy"))
        (tmp_path / "new.yaml").write_text(_v2("checkout"))

        loaded = load_specs(tmp_path)

        assert {s.service for s in loaded.slos} == {"legacy", "checkout"}

    def test_yml_suffix_is_seen(self, tmp_path):
        """`.glob("*.yaml")` missed `.yml` — the same silent subset reached
        by file extension rather than parse error (opensrm-oh27)."""
        (tmp_path / "svc.yml").write_text(_v1("legacy"))

        assert [s.service for s in load_specs(tmp_path).slos] == ["legacy"]

    def test_broken_manifest_is_counted_not_swallowed(self, tmp_path):
        (tmp_path / "good.yaml").write_text(_v1("legacy"))
        (tmp_path / "bad.yaml").write_text(
            "apiVersion: srm/v1\nkind: ServiceReliabilityManifest\n"
            "metadata: {name: b, team: t, tier: nonexistent-tier}\n"
            "spec: {type: api, slos: {}}\n"
        )

        loaded = load_specs(tmp_path)

        assert [s.service for s in loaded.slos] == ["legacy"]
        assert loaded.parse_failures == 1

    def test_foreign_yaml_is_not_counted(self, tmp_path):
        (tmp_path / "prometheus.yaml").write_text("groups:\n  - name: g\n    rules: []\n")
        (tmp_path / "svc.yaml").write_text(_v1("legacy"))

        loaded = load_specs(tmp_path)

        assert loaded.parse_failures == 0

    def test_manifest_without_a_name_is_not_named_after_its_file(self, tmp_path):
        """`metadata.get("name", spec_file.stem)` attributed a nameless
        manifest's SLOs to a service named after the file — measuring them
        against the wrong service rather than not at all."""
        (tmp_path / "checkout.yaml").write_text(
            "apiVersion: srm/v1\nkind: ServiceReliabilityManifest\n"
            "metadata: {team: t, tier: critical}\n"
            "spec: {type: api, slos: {availability: {target: 99.9}}}\n"
        )

        loaded = load_specs(tmp_path)

        assert [s.service for s in loaded.slos] == []
        assert loaded.parse_failures == 1

    def test_a_percentage_judgment_target_is_a_counted_parse_failure(self, tmp_path):
        """A percentage where v2 types a Ratio is now rejected, and COUNTED.

        nthlayer-common 2.x took ``maximum_reversal_rate: 5.0`` and complemented
        it to -400.0; the load-time validator skips targets <= 0, so nothing
        flagged it and this adapter compared a measured ratio against -400.0 —
        never a breach, for an SLO whose whole purpose is to breach. 3.0.0 raises
        at the inbound boundary instead (nthlayer-common/docs/upgrading-3.0.md
        item 2).

        Asserted through ``parse_failures`` rather than the log text, per this
        repo's structured-data rule: the number is what downstream reads, and it
        is the difference between a manifest that is known-broken and one that is
        indistinguishable from declaring no SLOs. An exception would be wrong
        here too — one bad file must not take the directory down.
        """
        (tmp_path / "svc.yaml").write_text(
            "apiVersion: opensrm.nthlayer.io/v2\nkind: ServiceManifest\n"
            "metadata: {name: svc, labels: {tier: critical}}\n"
            "spec:\n  owner: {group: 'group:default/t'}\n"
            "  service: {name: svc, type: ai-gate}\n"
            "  judgment_slo:\n    - judgment_type: reversal_rate\n"
            "      measurement: {window: 7d, source: lineage}\n"
            "      target: {maximum_reversal_rate: 5.0}\n"
        )

        loaded = load_specs(tmp_path)

        assert loaded.slos == []
        assert loaded.parse_failures == 1

        # The same manifest with a Ratio loads, so the 5.0 is what failed
        # (an embedded kind: JudgmentSLO item would fail too, for another
        # reason, since nthlayer-common 6.0.0: opensrm-wb6v).
        (tmp_path / "svc.yaml").write_text(
            (tmp_path / "svc.yaml").read_text().replace("5.0}", "0.05}")
        )
        assert len(load_specs(tmp_path).slos) == 1


class TestQueryAndBreachLogicAreAMatchedPair:
    """opensrm-fxln R5 correctness — the adapter's breach branches are
    hard-coded to the semantics of its OWN synthesised queries.

    `availability` breaches on `current < 0.0`, which is only meaningful for
    the synthesised error-budget series. Judgment SLOs invert
    (`(1-rate)*100`), which is only right for the synthesised
    overrides/decisions RATIO — measure/worker.py does not invert because it
    feeds get_sli_value(indicator_query), whose value is already an SLI.

    So preferring a manifest's indicator_query over the synthesised one
    silently breaks both: availability compares a plain ratio against zero
    and can never breach, and a judgment SLI gets inverted twice.
    """

    def test_availability_uses_the_synthesised_error_budget_query(self, tmp_path):
        """Even though this manifest declares its own indicator query."""
        (tmp_path / "svc.yaml").write_text(
            "apiVersion: srm/v1\nkind: ServiceReliabilityManifest\n"
            "metadata: {name: svc, team: t, tier: critical}\n"
            "spec:\n  type: api\n  slos:\n    availability:\n"
            "      target: 99.9\n      window: 30d\n"
            "      indicator: {query: 'up{job=\"x\"}'}\n"
        )

        slo = load_specs(tmp_path).slos[0]

        assert slo.query == ERROR_BUDGET_REMAINING.selector(
            service="svc", slo="availability"
        ), (
            "availability's breach check is `current < 0.0`, which only the "
            "synthesised error-budget query can satisfy"
        )

    def test_judgment_slo_is_classified_by_type_not_by_name(self, tmp_path):
        """In v2, metadata.name and spec.judgment_type are independent.

        Dispatching the breach check on the NAME sends a judgment SLO called
        anything else to the classical `current < target` branch — and with a
        0-100 target against a 0-1 ratio that is always a breach, then
        hysteresis turns it into a real one. The exact inverse of the bug
        this bead fixed.

        The target is ``0.05``, a Ratio, where this fixture used to say ``5.0``.
        5.0 was never legal — opensrm v2 types the field as Ratio [0, 1] — but
        nthlayer-common 2.x accepted it and complemented it to -400.0, so the
        fixture was written from what the parser took rather than from what the
        spec requires. 3.0.0 rejects it at the boundary, which turned this test
        red with an IndexError on an empty slos list. The subject here is
        dispatch-on-type, which 0.05 exercises identically;
        test_a_percentage_judgment_target_is_a_counted_parse_failure pins the
        rejection itself.
        """
        # A free-form name is a standalone JudgmentSLO document's
        # metadata.name, listed by $ref (CORE §5.1); nthlayer-common 6.0.0
        # refuses the same document embedded in the list (opensrm-wb6v).
        # Not *.yaml, so load_specs reads it only through the $ref.
        (tmp_path / "reversal-guard.judgment").write_text(
            "apiVersion: opensrm.nthlayer.io/v2\nkind: JudgmentSLO\n"
            "metadata: {name: reversal-guard}\n"
            "spec:\n  service: svc\n"
            "  judgment_type: reversal_rate\n"
            "  measurement: {window: 7d, source: lineage}\n"
            "  target: {maximum_reversal_rate: 0.05}\n"
        )
        (tmp_path / "svc.yaml").write_text(
            "apiVersion: opensrm.nthlayer.io/v2\nkind: ServiceManifest\n"
            "metadata: {name: svc, labels: {tier: critical}}\n"
            "spec:\n  owner: {group: 'group:default/t'}\n"
            "  service: {name: svc, type: ai-gate}\n"
            "  judgment_slo:\n    - $ref: reversal-guard.judgment\n"
        )

        slo = load_specs(tmp_path).slos[0]

        assert slo.slo_name == "reversal-guard"
        assert slo.slo_type == "judgment"
        assert slo.judgment_type == "reversal_rate", (
            "the breach check must dispatch on judgment_type; the NAME is "
            "author-chosen and independent of it in v2"
        )

    def test_a_judgment_type_with_no_builder_gets_the_recording_rule_query(self, tmp_path):
        """The same rule as
        test_unbuilt_judgment_type_falls_back_to_recording_rule, which
        carries the rationale — reached through load_specs rather than by
        calling _query_for directly.
        """
        (tmp_path / "svc.yaml").write_text(
            "apiVersion: opensrm.nthlayer.io/v2\nkind: ServiceManifest\n"
            "metadata: {name: svc, labels: {tier: critical}}\n"
            "spec:\n  owner: {group: 'group:default/t'}\n"
            "  service: {name: svc, type: ai-gate}\n"
            # escalation has no builder; target from the spec example
            # opensrm/spec/v2/examples/judgment-slos/05-escalation.yaml.
            # (This used segments, which is a threshold since decision 3c,
            # so the manifest never loaded and the loop below ran empty.)
            "  judgment_slo:\n    - judgment_type: escalation\n"
            "      target: {maximum_escalation_rate: 0.15,"
            " escalation_human_agreement_rate: 0.8}\n"
        )

        slos = load_specs(tmp_path).slos
        assert len(slos) == 1, "the manifest must load, or the loop asserts nothing"
        for slo in slos:
            assert slo.query, f"{slo.slo_name} got an empty query"
        assert slos[0].query == 'slo:svc-escalation:ratio{service="svc"}'


@pytest.mark.asyncio
async def test_breach_dispatches_on_judgment_type_not_name(verdict_store):
    """A judgment SLO whose author named it something other than its type.

    Dispatching on slo_name sent this to the classical `current < target`
    branch: 0.04 < 98.5 is always true, so it breached every window and
    hysteresis turned that into a real breach after three — the inverse of
    the bug this bead fixed, on the path v2 manifests actually take.
    """
    slo = SLODefinition(
        service="fraud-detect", slo_name="reversal-guard", slo_type="judgment",
        target=98.5, window="7d", query="test_query",
        query_kind="judgment_rate", judgment_type="reversal_rate",
    )

    with patch("nthlayer_workers.measure.adapters.prometheus.query_prometheus") as mock_query:
        mock_query.return_value = 0.01  # 1% reversed -> 99% SLI, healthy
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert results[0].breach is False
    assert results[0].consecutive == 0, "a healthy judgment SLO must not breach"


# --- opensrm-fxln edge-cases pass: the breach rule must travel with the query ---


def _seed_verdicts(store, results, n=1):
    """Seed prior-window verdicts the way cmd_evaluate_once actually writes them.

    Goes through evaluation_custom_metadata, the single definition shared by
    the CLI writer and count_consecutive_breaches. A hand-built dict here is
    exactly the fixture-provenance trap this pass caught: the old hysteresis
    fixture seeded `target: 0.05`, a ratio shape the pipeline never produces,
    so it agreed with a comparison that could not fire.
    """
    from nthlayer_common.verdicts import create

    for _ in range(n):
        for r in results:
            store.put(create(
                subject={"type": "evaluation", "ref": r.service, "summary": "w"},
                judgment={"action": "flag", "confidence": 0.9},
                producer={"system": "nthlayer-measure"},
                metadata={"custom": evaluation_custom_metadata(r)},
            ))


@pytest.mark.asyncio
async def test_judgment_hysteresis_reaches_threshold_over_real_verdicts(verdict_store):
    """The bead's headline defect, end-to-end rather than per-window.

    The per-window raw_breach was fixed, but count_consecutive_breaches
    re-derived breach as `current_value > target` — a raw 0-1 rate against a
    0-100 target, so 0.08 > 95.0 was never true. History always returned 0,
    consecutive capped at 1, and `breach = consecutive >= 3` stayed
    unreachable. The fix could not fire through the pipeline it exists for.
    """
    slo = SLODefinition(
        service="fraud-detect", slo_name="reversal-guard", slo_type="judgment",
        judgment_type="reversal_rate", target=95.0, window="7d",
        query="q", query_kind="judgment_rate",
    )

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.return_value = 0.08  # 8% reversed -> 92% SLI, under 95
        first = await evaluate_slos("http://prom", [slo], verdict_store,
                                    hysteresis_threshold=3)
        _seed_verdicts(verdict_store, first)
        second = await evaluate_slos("http://prom", [slo], verdict_store,
                                     hysteresis_threshold=3)
        _seed_verdicts(verdict_store, second)
        third = await evaluate_slos("http://prom", [slo], verdict_store,
                                    hysteresis_threshold=3)

    assert [r.consecutive for r in (first[0], second[0], third[0])] == [1, 2, 3]
    assert first[0].breach is False
    assert third[0].breach is True


@pytest.mark.asyncio
async def test_recording_rule_fallback_is_not_inverted(verdict_store):
    """A builder-less judgment type gets an SLI query, so it must not invert.

    Two of the five V2_JUDGMENT_SLO_TYPES fall through to `slo:{name}:ratio`,
    which is a GOOD-ratio SLI by convention, not an overrides/decisions rate.
    Inverting it read a healthy 0.99 as 1.0% and breached every window, while
    a genuinely bad 0.01 read as 99% healthy — verdicts exactly backwards for
    most of the taxonomy.
    """
    healthy = SLODefinition(
        service="svc", slo_name="seg", slo_type="judgment",
        judgment_type="segment_disparity", target=95.0, window="7d",
        query="q", query_kind="ratio",
    )

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.return_value = 0.99  # 99% good — comfortably above 95
        results = await evaluate_slos("http://prom", [healthy], verdict_store)

    assert results[0].raw_breach is False, (
        "0.99 is a 99% SLI against a 95 target; inverting it makes it 1.0%"
    )


def test_query_for_reports_the_breach_rule_with_the_query():
    """_query_for's invariant, as a returned value rather than a comment."""
    # slo_type as the parsers set it: judgment SLOs are "availability"-shaped
    # (nthlayer-common SLODefinition docstring), classical ones carry their
    # kind. "judgment" and "traditional" are not values any parser writes.
    rate = ManifestSLO(name="rev", target=98.5, slo_type="availability",
                       window="5m", judgment_type="reversal_rate")
    unbuilt = ManifestSLO(name="seg", target=98.0, slo_type="availability",
                          window="5m", judgment_type="segment_disparity")
    assert _query_for("s", rate)[1] == "judgment_rate"
    assert _query_for("s", unbuilt)[1] == "ratio"


def test_outcomes_builds_the_contract_ratio_as_a_rate():
    """A v2 outcomes judgment SLO declares no query, so measure builds
    common's contract ratio, incorrect over resolved outcomes: a bad-event
    RATE, inverted for the SLI like reversal_rate (opensrm-90xp.2)."""
    slo = ManifestSLO(name="escape-rate", target=95.0, slo_type="availability",
                      window="30d", judgment_type="outcomes")

    query, query_kind = _query_for("r5-gate", slo)

    assert query == judgment_ratio_query("outcomes", "r5-gate", "30d")
    assert query_kind == "judgment_rate"


@pytest.mark.asyncio
@pytest.mark.parametrize(("incorrect_rate", "breach"), [(0.02, False), (0.08, True)])
async def test_outcomes_rate_is_inverted_against_its_target(verdict_store, incorrect_rate, breach):
    """2% incorrect is a 98% SLI against a 95 target; 8% is 92%, a breach."""
    slo = SLODefinition(
        service="r5-gate", slo_name="escape-rate", slo_type="judgment",
        judgment_type="outcomes", target=95.0, window="30d",
        query="q", query_kind="judgment_rate",
    )
    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.return_value = incorrect_rate
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert results[0].raw_breach is breach


# The outcomes SLO of nthlayer/demo/specs/r5-gate.yaml (srm/v1): a judgment
# SLO by its name, with its own indicator query, shape and query copied from
# that file. Only srm/v1 lets a judgment SLO declare a query.
_R5_GATE_QUERY = (
    '1 - ((sum(nthlayer_outcomes_total{service="r5-gate",outcome_value="incorrect"})'
    ' or vector(0)) / clamp_min(sum(nthlayer_decisions_total{service="r5-gate",'
    'decision_type="gate",decision_value="pass"}), 1))'
)
_R5_GATE_V1 = f"""\
apiVersion: srm/v1
kind: ServiceReliabilityManifest
metadata:
  name: r5-gate
  team: nthlayer
  tier: standard
spec:
  type: ai-gate
  slos:
    outcomes:
      target: 95
      window: 30d
      indicator:
        query: >-
          {_R5_GATE_QUERY}
"""


def test_a_declared_judgment_query_wins_over_the_contract(tmp_path):
    """evaluate-once takes a judgment SLO's own query as an SLI, kind
    "ratio", over the outcomes builder, as the measure worker does
    (opensrm-hkb6). The contract's incorrect-over-resolved ratio would
    misread r5-gate, whose clean gates get no correct outcome."""
    (tmp_path / "r5-gate.yaml").write_text(_R5_GATE_V1)

    slos = load_specs(tmp_path).slos

    assert [(s.judgment_type, s.query, s.query_kind) for s in slos] == [
        ("outcomes", _R5_GATE_QUERY, "ratio"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sli", "breach"), [(0.97, False), (0.90, True)])
async def test_a_declared_judgment_query_is_not_inverted(tmp_path, verdict_store, sli, breach):
    """The declared query is an SLI: 0.97 is 97% against 95, not 3%."""
    (tmp_path / "r5-gate.yaml").write_text(_R5_GATE_V1)
    slos = load_specs(tmp_path).slos

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.return_value = sli
        results = await evaluate_slos("http://prom", slos, verdict_store)

    assert mock_query.call_args.args[2] == _R5_GATE_QUERY
    assert results[0].raw_breach is breach


# slo_type as the parsers write it for each request-ratio kind.
@pytest.mark.parametrize("kind", ["availability", "latency", "error_rate"])
def test_every_request_ratio_slo_reads_its_own_error_budget(kind):
    """Ruling Z1 (opensrm-zo0o): every request-ratio SLO is good/total against
    its objective, so generate writes one budget series per SLO and measure
    reads that series, filtered to the SLO by name, whatever its kind."""
    slo = ManifestSLO(name=f"checkout-{kind}", target=99.0, slo_type=kind, window="30d")

    query, query_kind = _query_for("checkout", slo)

    assert query == ERROR_BUDGET_REMAINING.selector(service="checkout", slo=f"checkout-{kind}")
    assert query_kind == "error_budget"


@pytest.mark.asyncio
async def test_hysteresis_survives_a_realistic_number_of_slos(verdict_store):
    """History was fetched with a flat limit=20 across ALL services and SLOs.

    One cycle over 20+ SLOs writes 20+ verdicts, so the next cycle's window
    held at most the newest window per SLO — consecutive capped at 1 and the
    threshold was unreachable again, this time by pagination rather than
    arithmetic. Newly reachable precisely because load_specs went from
    yielding zero SLOs on a v2 manifest to yielding all of them.
    """
    slos = [
        SLODefinition(
            service=svc, slo_name=f"guard-{i}", slo_type="judgment",
            judgment_type="reversal_rate", target=95.0, window="7d",
            query="q", query_kind="judgment_rate",
        )
        for svc in ("svc-a", "svc-b")
        for i in range(12)  # 24 SLOs — more than the old flat limit
    ]

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.return_value = 0.08  # 92% SLI against a 95 target
        for _ in range(2):
            _seed_verdicts(
                verdict_store,
                await evaluate_slos("http://prom", slos, verdict_store,
                                    hysteresis_threshold=3),
            )
        final = await evaluate_slos("http://prom", slos, verdict_store,
                                    hysteresis_threshold=3)

    assert {r.consecutive for r in final} == {3}
    assert all(r.breach for r in final)


@pytest.mark.asyncio
async def test_a_latency_slo_breaches_on_its_budget(tmp_path, verdict_store):
    """load_specs -> evaluate_slos for latency, through the budget.

    Latency used to read a percentile in seconds and compare it with the
    target converted by its unit. Under ruling Z1 the bound lives in
    generate's good query and the objective in the budget, so measure reads
    the signed budget and breaches below zero, as for availability.
    """
    (tmp_path / "svc.yaml").write_text(
        "apiVersion: srm/v1\nkind: ServiceReliabilityManifest\n"
        "metadata: {name: svc, team: t, tier: critical}\n"
        "spec:\n  type: api\n  slos:\n"
        "    latency: {target: 2, unit: s, percentile: p99, window: 30d}\n"
    )
    slo = next(s for s in load_specs(tmp_path).slos if s.slo_name == "latency")
    assert slo.query == ERROR_BUDGET_REMAINING.selector(service="svc", slo="latency")

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.return_value = -0.25  # overspent by a quarter
        overspent = await evaluate_slos("http://prom", [slo], verdict_store)
        mock_query.return_value = 0.4
        healthy = await evaluate_slos("http://prom", [slo], verdict_store)

    assert overspent[0].raw_breach is True
    assert healthy[0].raw_breach is False


# The kinds generate writes no budget for (D5): throughput, and the three its
# classifier maps to no rules at all.
@pytest.mark.parametrize("kind", ["throughput", "freshness", "lag", "custom"])
def test_a_kind_with_no_budget_is_not_evaluable(kind):
    """Ruling D5 (opensrm-zo0o): measure reports these not evaluable (E3's
    no_data_source) rather than querying a series nobody writes."""
    slo = ManifestSLO(name=f"orders-{kind}", target=99.0, slo_type=kind, window="30d")

    assert _query_for("orders", slo) == ("", "not_evaluable")


@pytest.mark.asyncio
async def test_a_not_evaluable_slo_is_never_queried(verdict_store):
    slo = SLODefinition(
        service="svc", slo_name="freshness", slo_type="traditional",
        target=99.0, window="30d", query="", query_kind="not_evaluable",
    )

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    mock_query.assert_not_called()
    assert results == []


@pytest.mark.asyncio
async def test_a_missing_budget_is_reported_not_hidden(verdict_store, caplog):
    """Generate skips a budget whose objective or latency bound it cannot
    trust, and rules older than generate 4.1.0 carry none for latency. Such
    an SLO is never evaluated, so that is logged where an operator sees it,
    unlike a judgment query's ordinary no-data, which stays at debug."""
    classical = SLODefinition(
        service="svc", slo_name="latency", slo_type="traditional",
        target=99.0, window="30d", query="q", query_kind="error_budget",
    )
    judgment = SLODefinition(
        service="svc", slo_name="rev", slo_type="judgment", target=98.5,
        window="7d", query="q", query_kind="judgment_rate",
        judgment_type="reversal_rate",
    )

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query, caplog.at_level(logging.DEBUG):
        mock_query.return_value = None
        results = await evaluate_slos("http://prom", [classical, judgment], verdict_store)

    assert results == []
    levels = {
        r.args[1]: r.levelno for r in caplog.records
        if r.name == "nthlayer_workers.measure.adapters.prometheus" and r.msg.startswith("No ")
    }
    assert levels == {"latency": logging.WARNING, "rev": logging.DEBUG}


# A v2 manifest that still declares calibration under judgment_slo. Error
# magnitudes are thresholds now (decision 3c), so this pins a load failure.
# Inline, so 3c is the only thing it can fail on (nthlayer-common 6.0.0 also
# refuses an embedded kind: JudgmentSLO item: opensrm-wb6v).
_CALIBRATION_MANIFEST = (
    "apiVersion: opensrm.nthlayer.io/v2\nkind: ServiceManifest\n"
    "metadata: {name: svc, labels: {tier: critical}}\n"
    "spec:\n  owner: {group: 'group:default/t'}\n"
    "  service: {name: svc, type: ai-gate}\n"
    "  judgment_slo:\n    - judgment_type: calibration\n"
    "      target: {maximum_brier_score: 0.05}\n"
)


def test_error_magnitudes_have_no_slo_query():
    from nthlayer_workers.measure.adapters.prometheus import (
        _JUDGMENT_QUERY_KINDS,
        _JUDGMENT_SLO_QUERIES,
    )

    for t in ("calibration", "feedback_latency", "segments", "stability", "audit_backlog"):
        assert t not in _JUDGMENT_SLO_QUERIES, t
        assert t not in _JUDGMENT_QUERY_KINDS, t


def test_a_calibration_judgment_slo_is_a_load_failure(tmp_path):
    """Error magnitudes are thresholds now (decision 3c): a v2 manifest that
    still declares calibration under judgment_slo fails to load, so it can
    never reach SLO breach code."""
    (tmp_path / "m.yaml").write_text(_CALIBRATION_MANIFEST)
    loaded = load_specs(tmp_path)
    assert loaded.slos == []
    assert loaded.parse_failures == 1


@pytest.mark.parametrize("value", [0, -1])
def test_evaluate_once_rejects_a_hysteresis_below_one(tmp_path, value, capsys):
    """`consecutive >= 0` is true before any window runs.

    --hysteresis 0 makes every judgment SLO breach on its first evaluation —
    the exact false-positive inverse of the bug this bead fixed — and a
    negative value drives the history window to zero.
    """
    import argparse

    from nthlayer_workers.measure.cli import cmd_evaluate_once

    args = argparse.Namespace(
        specs_dir=str(tmp_path), hysteresis=value,
        verdict_store=str(tmp_path / "v.db"), prometheus_url="http://prom",
        decision_store=None,
    )
    with pytest.raises(SystemExit) as exc:
        cmd_evaluate_once(args)

    assert exc.value.code == 2


# --- opensrm-h0at: measure reads the error-budget series generate writes ---

# The spec's own v2 example, not a fixture written for this test:
# opensrm/spec/v2/examples/migration/api-full-v2.yaml, copied from opensrm
# 0530688 with its comment lines removed (the parsed document is identical).
# It lives here, not read from the sibling checkout, so the suite does not
# depend on the workspace layout.
_API_FULL_V2 = """\
apiVersion: opensrm.nthlayer.io/v2
kind: ServiceManifest
metadata:
  name: payment-api
  namespace: default
  annotations:
    backstage.io/component-ref: "component:default/payment-api"
    backstage.io/techdocs-ref: "dir:."
    opensrm.nthlayer.io/runbook: "https://wiki.example.com/payment-api-runbook"
    opensrm.nthlayer.io/documentation: "https://docs.example.com/payment-api"
    pagerduty.com/service-id: "PXXXXXX"
    slack.com/channel: "#payments-team"
  labels:
    domain: commerce
    cost-center: engineering
    tier: critical
spec:
  owner:
    group: "group:default/payments"
    escalation: "group:default/payments-oncall"
    technical_contact: "user:default/payments-lead"
  service:
    name: payment-api
    type: api
    description: "Handles payment processing for checkout"
  slo:
    - apiVersion: openslo/v1
      kind: SLO
      metadata:
        name: payment-api-availability
      spec:
        service: payment-api
        objectives:
          - displayName: "99.95% availability over 30 days"
            target: 0.9995
    - apiVersion: openslo/v1
      kind: SLO
      metadata:
        name: payment-api-latency
      spec:
        service: payment-api
        objectives:
          - displayName: "99% of requests under 200ms p99 over 30 days"
            target: 0.99
    - apiVersion: openslo/v1
      kind: SLO
      metadata:
        name: payment-api-error-rate
      spec:
        service: payment-api
        objectives:
          - displayName: "Error rate under 0.1% over 7 days"
            target: 0.999
    - apiVersion: openslo/v1
      kind: SLO
      metadata:
        name: payment-api-throughput
      spec:
        service: payment-api
        objectives:
          - displayName: "Sustains 1000 rps over a 1 hour window"
            target: 0.99
  contracts:
    - name: payment-api
      api_ref:
        openapi: "./api/payment-api.yaml"
      promise:
        availability: 0.9995
        latency_p99: 300ms
        throughput: 5000rps
      contract_owner: "group:default/payments"
  dependencies:
    - service: "resource:default/postgresql"
      expected_availability: 0.9995
      fallback:
        type: fail_closed
        description: "v1 critical: true — no payment can be recorded without the store"
    - service: "resource:default/redis"
      fallback:
        type: graceful_degradation
        description: "v1 critical: false — fall through to the store on cache miss"
    - service: "component:default/user-service"
      expected_availability: 0.999
      expected_latency_p99: 100ms
      fallback:
        type: fail_closed
        description: "v1 critical: true — cannot authorise without the payer identity"
    - service: "component:external/stripe-api"
      expected_availability: 0.9999
      fallback:
        type: fail_closed
        description: "v1 critical: true, type: external — no upstream processor, no payment"
  instrumentation:
    required_metrics:
      - name: http_server_request_duration_seconds
        type: histogram
        labels: [service, method, status_code]
      - name: http_server_requests_total
        type: counter
        labels: [service, method, status_code]
      - name: http_server_active_requests
        type: gauge
        labels: [service]
      - name: payment_transactions_total
        type: counter
        labels: [service, status_code]
      - name: payment_transaction_amount_sum
        type: counter
        labels: [service]
    required_logs:
      - format: structured
        required_fields: [timestamp, level, service, trace_id]
"""


def test_v2_classical_slos_read_the_series_generate_writes(tmp_path):
    """v2 names SLOs freely: `payment-api-availability`, not `availability`.

    measure keyed the error-budget branch on the NAME `availability`, so every
    such SLO fell through to `slo:payment-api-availability:ratio`, a series
    nothing writes, and read as no data. generate labels each budget with the
    SLO's name, and since opensrm-zo0o writes one for latency and error_rate
    too, so every classical SLO here reads its own.
    """
    (tmp_path / "payment-api.yaml").write_text(_API_FULL_V2)

    by_name = {s.slo_name: s for s in load_specs(tmp_path).slos}

    for name in ("payment-api-availability", "payment-api-latency", "payment-api-error-rate"):
        assert by_name[name].query == ERROR_BUDGET_REMAINING.selector(
            service="payment-api", slo=name
        ), name
        assert by_name[name].query_kind == "error_budget", name
    # The same spec example's throughput SLO has no budget (ruling D5).
    assert by_name["payment-api-throughput"].query == ""
    assert by_name["payment-api-throughput"].query_kind == "not_evaluable"


def test_evaluate_once_reports_the_slos_it_wrote_no_verdict_for(tmp_path):
    """evaluate-once on the spec's v2 example, end to end: one SLO with a
    budget gets a verdict, the two whose budget is missing are reported as no
    data, and throughput as not evaluable (R5 provenance, zo0o). Checked
    through the verdict store and unevaluated_slos' return, not printed text."""
    import argparse

    from nthlayer_common.verdicts import SQLiteVerdictStore, VerdictFilter

    from nthlayer_workers.measure import cli

    specs = tmp_path / "specs"
    specs.mkdir()
    (specs / "payment-api.yaml").write_text(_API_FULL_V2)
    args = argparse.Namespace(
        specs_dir=str(specs), hysteresis=3, verdict_store=str(tmp_path / "v.db"),
        prometheus_url="http://prom", decision_store=None,
    )
    budget_for = {
        ERROR_BUDGET_REMAINING.selector(service="payment-api", slo="payment-api-availability"): 0.5
    }

    reported = []
    real = cli.unevaluated_slos

    def capture(slos, results):
        reported.append(real(slos, results))
        return reported[-1]

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus",
        side_effect=lambda _c, _u, promql: budget_for.get(promql),
    ), patch.object(cli, "unevaluated_slos", side_effect=capture):
        cli.cmd_evaluate_once(args)

    assert len(reported) == 1
    not_evaluable, no_data = reported[0]
    assert [s.slo_name for s in not_evaluable] == ["payment-api-throughput"]
    assert sorted(s.slo_name for s in no_data) == ["payment-api-error-rate", "payment-api-latency"]
    store = SQLiteVerdictStore(args.verdict_store)
    try:
        written = store.query(VerdictFilter(producer_system="nthlayer-measure", limit=50))
    finally:
        store.close()
    assert [v.metadata.custom["slo_name"] for v in written] == ["payment-api-availability"]


def test_an_unbuilt_judgment_slo_does_not_read_the_error_budget():
    """Judgment SLOs parse with slo_type="availability" too. One with no
    builder must not be sent to the error-budget branch: its breach rule
    (`current < 0.0`) is meaningless for a judgment rate."""
    unbuilt = ManifestSLO(name="seg", target=98.0, slo_type="availability",
                          window="5m", judgment_type="segment_disparity")

    query, kind = _query_for("s", unbuilt)

    assert ERROR_BUDGET_REMAINING.metric not in query
    assert kind == "ratio"


def test_an_unnormalised_type_still_reads_the_budget():
    """parser/v1.py and parser/loader.py pass an explicit `type:` through
    unnormalised (opensrm-hiw2), so "Availability" can arrive. measure once
    matched the type to choose the budget, so its spelling mattered; it now
    sends every classical SLO to its budget, and must keep doing so for this
    shape. Not spec-valid: the v1 schema has no SLO `type` field."""
    explicit = ManifestSLO(name="checkout-avail", target=99.9,
                           slo_type="Availability", window="30d")

    query, kind = _query_for("s", explicit)

    assert query == ERROR_BUDGET_REMAINING.selector(service="s", slo="checkout-avail")
    assert kind == "error_budget"


@pytest.mark.asyncio
async def test_evaluate_once_accounts_for_every_slo_it_gives_no_verdict(tmp_path, verdict_store):
    """A run must account for every SLO: evaluated, not evaluable (D5), or
    budgeted with no series. The third went unlisted, so a latency SLO whose
    budget generate skipped vanished from the run (R5 correctness, zo0o)."""
    from nthlayer_workers.measure.cli import unevaluated_slos

    (tmp_path / "svc.yaml").write_text(
        "apiVersion: srm/v1\nkind: ServiceReliabilityManifest\n"
        "metadata: {name: svc, team: t, tier: critical}\n"
        "spec:\n  type: api\n  slos:\n"
        "    availability: {target: 99.9, window: 30d}\n"
        "    latency: {target: 200, unit: ms, percentile: p99, window: 30d}\n"
        "    throughput: {target: 1000, window: 30d}\n"
    )
    slos = load_specs(tmp_path).slos
    budget_for = {ERROR_BUDGET_REMAINING.selector(service="svc", slo="availability"): 0.5}

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.side_effect = lambda _c, _u, promql: budget_for.get(promql)
        results = await evaluate_slos("http://prom", slos, verdict_store)

    not_evaluable, no_data = unevaluated_slos(slos, results)
    assert [r.slo_name for r in results] == ["availability"]
    assert [s.slo_name for s in not_evaluable] == ["throughput"]
    assert [s.slo_name for s in no_data] == ["latency"]


@pytest.mark.asyncio
async def test_a_judgment_slo_with_no_data_is_reported_not_dropped(specs_dir, verdict_store):
    """A judgment SLO whose series nothing exports must be accounted for, as a
    budgeted one is. It was left out of no_data, so an exporter still writing
    the pre-A1 gen_ai_* counters would have lost its reversal_rate evaluation
    with nothing in the run's report (opensrm-vgub). The log line for it
    stays at debug (test_a_missing_budget_is_reported_not_hidden)."""
    from nthlayer_workers.measure.cli import unevaluated_slos

    slos = load_specs(specs_dir).slos
    reversal = next(s for s in slos if s.judgment_type == "reversal_rate")
    # The exporter this models answers only the old names: nothing matches.
    old_names = {
        'sum(increase(gen_ai_overrides_total{service="fraud-detect"}[7d]))'
        " / "
        'sum(increase(gen_ai_decisions_total{service="fraud-detect"}[7d]))': 0.02,
    }

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.side_effect = lambda _c, _u, promql: old_names.get(promql)
        results = await evaluate_slos("http://prom", [reversal], verdict_store)

    assert results == []
    _, no_data = unevaluated_slos([reversal], results)
    assert [s.slo_name for s in no_data] == ["reversal_rate"]


@pytest.mark.asyncio
async def test_an_unbuilt_judgment_slo_with_no_data_is_reported_too(verdict_store):
    """no_data covers every queried kind, so a judgment type with no builder
    (the recording-rule `ratio` kind) is listed as well when its series is
    absent (R5 edge cases, opensrm-vgub)."""
    from nthlayer_workers.measure.cli import unevaluated_slos

    unbuilt = ManifestSLO(name="seg", target=98.0, slo_type="judgment",
                          window="5m", judgment_type="segment_disparity")
    query, kind = _query_for("svc", unbuilt)
    slo = SLODefinition(
        service="svc", slo_name="seg", slo_type="judgment", target=98.0,
        window="5m", query=query, query_kind=kind, judgment_type="segment_disparity",
    )

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus"
    ) as mock_query:
        mock_query.return_value = None
        results = await evaluate_slos("http://prom", [slo], verdict_store)

    assert kind == "ratio"
    assert results == []
    not_evaluable, no_data = unevaluated_slos([slo], results)
    assert not_evaluable == []
    assert [s.slo_name for s in no_data] == ["seg"]


@pytest.mark.parametrize(
    ("query_kind", "reason"),
    [
        ("error_budget", "no_error_budget_value"),
        ("judgment_rate", "no_query_value"),
        ("ratio", "no_query_value"),
    ],
)
def test_the_no_data_reason_follows_the_query_kind(query_kind, reason):
    """evaluate-once says WHY an SLO has no data, and the two causes are
    different operator problems: a missing error budget is generate's rules,
    a judgment query with no value is the exporter (R5 provenance,
    opensrm-vgub). Checked as the reason code, not the printed words."""
    from nthlayer_workers.measure.cli import no_data_reason

    slo = SLODefinition(
        service="svc", slo_name="s", slo_type="judgment", target=98.0,
        window="5m", query="q", query_kind=query_kind,
    )

    assert no_data_reason(slo) == reason


def test_every_status_and_reason_has_words_to_print():
    """The listing looks the words up by code, so a code with no entry would
    be a KeyError in the middle of a run's report."""
    from nthlayer_workers.measure.cli import (
        _NO_DATA_REASON_BY_KIND,
        _REASON_TEXT,
        _STATUS_TEXT,
    )

    reasons = set(_NO_DATA_REASON_BY_KIND.values()) | {"no_query_value", "no_data_source"}
    assert set(_REASON_TEXT) == reasons
    assert set(_STATUS_TEXT) == {"not_evaluable", "no_data"}


def test_evaluate_once_lists_each_unevaluated_slo_with_its_reason(tmp_path):
    """evaluate-once end to end on the srm/v1 sample: with Prometheus
    answering nothing, the run's account names every SLO, its status and why.
    The listing prints exactly these records, so they are what is checked
    (R5 provenance, opensrm-vgub)."""
    import argparse

    from nthlayer_workers.measure import cli
    from nthlayer_workers.measure.cli import UnevaluatedSLO

    specs = tmp_path / "specs"
    specs.mkdir()
    (specs / "fraud-detect.yaml").write_text(SAMPLE_SPEC)
    args = argparse.Namespace(
        specs_dir=str(specs), hysteresis=3, verdict_store=str(tmp_path / "v.db"),
        prometheus_url="http://prom", decision_store=None,
    )

    reported = []
    real = cli.unevaluated_report

    def capture(slos, results):
        reported.append(real(slos, results))
        return reported[-1]

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus",
        return_value=None,
    ), patch.object(cli, "unevaluated_report", side_effect=capture):
        cli.cmd_evaluate_once(args)

    assert len(reported) == 1
    assert sorted(reported[0], key=lambda u: u.slo_name) == [
        UnevaluatedSLO("fraud-detect", "availability", "no_data", "no_error_budget_value"),
        UnevaluatedSLO("fraud-detect", "latency", "no_data", "no_error_budget_value"),
        UnevaluatedSLO("fraud-detect", "reversal_rate", "no_data", "no_query_value"),
    ]


def test_the_unevaluated_report_lists_not_evaluable_slos_first():
    """A not-evaluable SLO (ruling D5) keeps its own status and reason, and
    comes before the no-data ones, as the listing always had it."""
    from nthlayer_workers.measure.cli import UnevaluatedSLO, unevaluated_report

    def slo(name, kind):
        return SLODefinition(
            service="svc", slo_name=name, slo_type="traditional", target=99.0,
            window="30d", query="", query_kind=kind,
        )

    report = unevaluated_report(
        [slo("budgeted", "error_budget"), slo("throughput", "not_evaluable")], []
    )

    assert report == [
        UnevaluatedSLO("svc", "throughput", "not_evaluable", "no_data_source"),
        UnevaluatedSLO("svc", "budgeted", "no_data", "no_error_budget_value"),
    ]


# --- opensrm-l0ki: evaluate-once reads its trigger config before evaluating ---


def _evaluate_once_args(tmp_path, config_text):
    import argparse

    specs = tmp_path / "specs"
    specs.mkdir()
    (specs / "fraud-detect.yaml").write_text(SAMPLE_SPEC)
    config = tmp_path / "measure.yaml"
    config.write_text(config_text)
    return argparse.Namespace(
        specs_dir=str(specs), hysteresis=1, verdict_store=str(tmp_path / "v.db"),
        prometheus_url="http://prom", decision_store=None, config=config,
    )


def test_evaluate_once_refuses_a_retired_config_key_before_evaluating(tmp_path):
    """Not after a breach: read lazily, the refusal replaced the breach's
    exit 2 with exit 1, once the breach verdicts were already written."""
    from nthlayer_workers.measure import cli

    args = _evaluate_once_args(tmp_path, "detection:\n  max_reversal_rate: 0.2\n")

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus",
        return_value=0.9,
    ) as query, pytest.raises(SystemExit) as exc:
        cli.cmd_evaluate_once(args)

    assert exc.value.code == 1
    assert query.call_count == 0
    assert not (tmp_path / "v.db").exists()


def test_evaluate_once_still_exits_2_on_a_breach_with_a_current_config(tmp_path):
    from nthlayer_common.verdicts import SQLiteVerdictStore, VerdictFilter

    from nthlayer_workers.measure import cli

    args = _evaluate_once_args(tmp_path, "detection:\n  max_evaluation_override_rate: 0.2\n")

    with patch(
        "nthlayer_workers.measure.adapters.prometheus.query_prometheus",
        return_value=0.9,
    ), pytest.raises(SystemExit) as exc:
        cli.cmd_evaluate_once(args)

    assert exc.value.code == 2
    store = SQLiteVerdictStore(args.verdict_store)
    try:
        written = store.query(VerdictFilter(producer_system="nthlayer-measure", limit=50))
    finally:
        store.close()
    assert any(v.metadata.custom.get("breach") for v in written)


def test_a_loaded_manifest_with_a_refused_window_reports_not_evaluable(tmp_path):
    # SAMPLE_SPEC with reversal_rate's window as srm/v1 loads it unchecked
    # (opensrm-wo62.3): the SLO is listed NOT EVALUABLE, never queried, and
    # the other SLOs are unaffected.
    from nthlayer_workers.measure import cli

    assert "      window: 7d\n    latency:" in SAMPLE_SPEC
    (tmp_path / "fraud-detect.yaml").write_text(
        SAMPLE_SPEC.replace("      window: 7d\n    latency:", "      window: 1h30m\n    latency:")
    )
    slos = load_specs(tmp_path).slos
    by_name = {s.slo_name: s for s in slos}
    assert (by_name["reversal_rate"].query, by_name["reversal_rate"].query_kind) == ("", "not_evaluable")
    assert by_name["availability"].query_kind == "error_budget"
    report = cli.unevaluated_report(slos, [])
    assert [(r.slo_name, r.status) for r in report if r.slo_name == "reversal_rate"] == [
        ("reversal_rate", "not_evaluable")
    ]


def test_an_absent_window_defaults_to_7d(tmp_path):
    # srm/v1 passes `window: ~` through as None (config.get keeps an
    # explicit null): only None takes the 7d default; 0 and "" are refused.
    assert "      window: 7d\n    latency:" in SAMPLE_SPEC
    (tmp_path / "fraud-detect.yaml").write_text(
        SAMPLE_SPEC.replace("      window: 7d\n    latency:", "      window: ~\n    latency:")
    )
    rev = next(s for s in load_specs(tmp_path).slos if s.slo_name == "reversal_rate")
    assert (rev.query, rev.query_kind) == (
        judgment_ratio_query("reversal_rate", "fraud-detect", "7d"),
        "judgment_rate",
    )
