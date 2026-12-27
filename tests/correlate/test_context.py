"""Deterministic context on correlation snapshots (opensrm-tko8.4).

Fixture shapes come from what produces them, not from ``context.py``:

- the manifest is nthlayer-core's ``GET /manifests/{service}`` body,
  ``catalogue.manifest_to_dict``: ``ownership`` holds only the pointers set
  (opensrm-tko8.3), and an SLO dict carries ``indicator_query`` only when the
  parser set one;
- breaches are built by correlate's own ``breach_entry`` from observe's real
  ``results_to_assessments`` output, so ``service`` and ``slo`` are what the
  snapshot actually holds.

Design: nthlayer/docs/superpowers/specs/2026-12-16-deterministic-context-design.md.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from nthlayer_common.api_client import APIResult
from nthlayer_common.metrics import errors_total
from structlog.testing import capture_logs

from nthlayer_workers.correlate.breaches import snapshot_breaches
from nthlayer_workers.correlate.context import resolve_context, snapshot_context
from nthlayer_workers.correlate.types import EventType, SitRepEvent
from nthlayer_workers.correlate.worker import CorrelateSessionModule, assessment_to_event

RUNBOOK = "https://runbooks.example.com/checkout"
DOCS = "https://docs.example.com/checkout"
AVAILABILITY_QUERY = 'sum(rate(http_requests_total{service="checkout",code!~"5.."}[5m]))'
LATENCY_QUERY = 'sum(rate(http_request_duration_seconds_bucket{le="0.5"}[5m]))'


def _manifest(*, name="checkout", ownership=None, slos=None) -> dict:
    """A ``manifest_to_dict`` body: name, team, tier, type, namespace,
    source_format, an ``ownership`` key only when a pointer is set, and slos."""
    body = {
        "name": name, "team": "orders", "tier": "critical", "type": "api",
        "namespace": "default", "source_format": "opensrm",
        "slos": slos if slos is not None else [
            {"name": "availability", "target": 99.9, "slo_type": "availability",
             "window": "30d", "indicator_query": AVAILABILITY_QUERY},
            {"name": "latency", "target": 99.0, "slo_type": "latency",
             "window": "30d", "indicator_query": LATENCY_QUERY},
        ],
        "judgment_thresholds": [],
        "dependencies": [],
    }
    if ownership:
        body["ownership"] = ownership
    return body


def _breaches(*slos: str, service: str = "checkout") -> list[dict]:
    """Snapshot breach entries for ``slos`` breached on ``service``, built
    from observe's real assessments through correlate's own reader."""
    from nthlayer_workers.observe.assessment import to_dict
    from nthlayer_workers.observe.slo.collector import SLOResult, results_to_assessments

    assessments = [to_dict(a) for a in results_to_assessments([
        SLOResult(name=slo, objective=99.0, window="30d", total_budget_minutes=432.0,
                  current_sli=90.0, status="CRITICAL")
        for slo in slos
    ], service)]
    return snapshot_breaches([assessment_to_event(a) for a in assessments])


def _metric(error_type: str = "context_manifest") -> float:
    return errors_total.labels(component="correlate", error_type=error_type)._value.get()


# ------------------------------------------------------------------ rules


def test_rule_1_runbook_is_one_service_wide_item():
    items = resolve_context(_manifest(ownership={"runbook": RUNBOOK}, slos=[]),
                            _breaches("availability"))
    assert items == [{
        "kind": "runbook", "title": "Runbook", "ref": RUNBOOK,
        "source": "manifest:ownership.runbook",
        "applies_to": {"service": "checkout", "slo": None},
    }]


def test_rule_2_documentation_is_one_service_wide_item():
    items = resolve_context(_manifest(ownership={"documentation": DOCS}, slos=[]),
                            _breaches("availability"))
    assert items == [{
        "kind": "documentation", "title": "Documentation", "ref": DOCS,
        "source": "manifest:ownership.documentation",
        "applies_to": {"service": "checkout", "slo": None},
    }]


def test_rule_3_the_breached_slo_query_applies_to_that_slo_only():
    items = resolve_context(_manifest(), _breaches("latency"))
    assert items == [{
        "kind": "slo_query", "title": "SLO query: latency", "ref": LATENCY_QUERY,
        "source": "manifest:slos.indicator_query",
        "applies_to": {"service": "checkout", "slo": "latency"},
    }]


def test_all_rules_together_service_wide_first():
    items = resolve_context(
        _manifest(ownership={"runbook": RUNBOOK, "documentation": DOCS}),
        _breaches("availability"),
    )
    assert [(i["kind"], i["applies_to"]["slo"]) for i in items] == [
        ("runbook", None), ("documentation", None), ("slo_query", "availability"),
    ]


# ------------------------------------------------------------------ absent fields


def test_a_manifest_with_no_ownership_key_gives_no_pointer_items():
    # Core omits ``ownership`` when neither pointer is set (opensrm-tko8.3).
    items = resolve_context(_manifest(), _breaches("availability"))
    assert [i["kind"] for i in items] == ["slo_query"]


def test_an_slo_without_an_indicator_query_gives_no_item():
    # bad + total leaves indicator_query unset in manifest_to_dict.
    slos = [{"name": "availability", "target": 99.9, "slo_type": "availability",
             "window": "30d", "bad_query": "errors", "total_query": "requests"}]
    assert resolve_context(_manifest(slos=slos), _breaches("availability")) == []


def test_an_slo_name_declared_twice_uses_the_first_query():
    # Nothing in common's parsers refuses a repeated SLO name, so the rule
    # is fixed here: the first declaration wins, run after run.
    slos = [
        {"name": "availability", "target": 99.9, "slo_type": "availability",
         "window": "30d", "indicator_query": AVAILABILITY_QUERY},
        {"name": "availability", "target": 99.0, "slo_type": "availability",
         "window": "7d", "indicator_query": LATENCY_QUERY},
    ]
    items = resolve_context(_manifest(slos=slos), _breaches("availability"))
    assert [i["ref"] for i in items] == [AVAILABILITY_QUERY]


def test_a_breached_slo_the_manifest_does_not_declare_gives_no_item():
    assert resolve_context(_manifest(), _breaches("freshness")) == []


def test_a_breach_with_no_slo_name_gives_only_service_wide_items():
    breach = dict(_breaches("availability")[0], slo=None)
    items = resolve_context(_manifest(ownership={"runbook": RUNBOOK}), [breach])
    assert [i["kind"] for i in items] == ["runbook"]


# ------------------------------------------------------------------ scope


def test_two_breaches_on_one_service_give_each_service_wide_item_once():
    items = resolve_context(
        _manifest(ownership={"runbook": RUNBOOK, "documentation": DOCS}),
        _breaches("availability", "latency"),
    )
    assert [(i["kind"], i["applies_to"]["slo"]) for i in items] == [
        ("runbook", None), ("documentation", None),
        ("slo_query", "availability"), ("slo_query", "latency"),
    ]


def test_one_slo_breached_twice_gives_its_query_once():
    breaches = _breaches("availability") + _breaches("availability")
    items = resolve_context(_manifest(), breaches)
    assert [i["applies_to"]["slo"] for i in items] == ["availability"]


def test_only_breaches_on_the_manifest_service_count():
    # A breach on another service gets nothing from checkout's manifest.
    items = resolve_context(_manifest(ownership={"runbook": RUNBOOK}),
                            _breaches("availability", service="payments"))
    assert items == []


def test_a_ref_form_verdict_service_matches_the_bare_manifest_name():
    breach = dict(_breaches("availability")[0], service="component:default/checkout")
    items = resolve_context(_manifest(ownership={"runbook": RUNBOOK}), [breach])
    assert [i["applies_to"]["service"] for i in items] == ["checkout", "checkout"]


@pytest.mark.parametrize("manifest", [
    _manifest(ownership={"runbook": RUNBOOK, "documentation": DOCS}),
])
def test_every_item_carries_source_and_applies_to(manifest):
    items = resolve_context(manifest, _breaches("availability", "latency"))
    assert len(items) == 4
    for item in items:
        assert set(item) == {"kind", "title", "ref", "source", "applies_to"}
        assert item["source"].startswith("manifest:")
        assert set(item["applies_to"]) == {"service", "slo"}


@pytest.mark.parametrize("manifest", [
    None,
    "not a manifest",
    {"name": None},
    {"name": "checkout", "ownership": "x", "slos": "y"},
    {"name": "checkout", "ownership": {"runbook": 7}, "slos": [None, {"name": 1}]},
])
def test_a_malformed_manifest_gives_no_items_and_never_raises(manifest):
    assert resolve_context(manifest, _breaches("availability")) == []


# ------------------------------------------------------------------ unreadable manifest


def test_an_unreadable_manifest_gives_no_items_and_a_counted_logged_miss():
    before = _metric()
    with capture_logs() as logs:
        items = snapshot_context({"checkout": None}, _breaches("availability"))
    assert items == []
    assert _metric() == before + 1
    (event,) = [e for e in logs if e["event"] == "correlate_context_manifest_unavailable"]
    assert event["service"] == "checkout"


def test_services_the_lookup_never_read_log_once_and_count_no_miss():
    # The lookup failed before its reads and counted that itself.
    before = _metric()
    breaches = _breaches("availability") + _breaches("availability", service="payments")
    with capture_logs() as logs:
        assert snapshot_context({}, breaches) == []
    assert _metric() == before
    (event,) = [e for e in logs if e["event"] == "correlate_context_manifests_not_read"]
    assert event["services"] == ["checkout", "payments"]
    assert not [e for e in logs if e["event"] == "correlate_context_manifest_unavailable"]


def test_snapshot_context_keeps_breached_services_apart():
    manifests = {
        "checkout": _manifest(ownership={"runbook": RUNBOOK}, slos=[]),
        "payments": None,
    }
    before = _metric()
    breaches = _breaches("availability") + _breaches("availability", service="payments")
    items = snapshot_context(manifests, breaches)
    assert [(i["kind"], i["applies_to"]["service"]) for i in items] == [("runbook", "checkout")]
    assert _metric() == before + 1


def test_no_breaches_no_context_and_no_miss():
    before = _metric()
    assert snapshot_context({"checkout": None}, []) == []
    assert _metric() == before


# ------------------------------------------------------------------ on the snapshot


def _slo_status_client(manifest_result: APIResult, t0: datetime) -> AsyncMock:
    """A client whose one CRITICAL slo_status assessment (observe's real
    shape) force-closes a window on checkout."""
    from nthlayer_workers.observe.assessment import to_dict
    from nthlayer_workers.observe.slo.collector import SLOResult, results_to_assessments

    [assessment] = [to_dict(a) for a in results_to_assessments([
        SLOResult(name="availability", objective=99.9, window="30d",
                  total_budget_minutes=43.2, current_sli=82.0, status="EXHAUSTED"),
    ], "checkout")]
    assessment["created_at"] = t0.isoformat()
    breach = {"id": "vrd-001", "created_at": t0.isoformat(), "type": "quality_breach",
              "service": "checkout"}
    client = AsyncMock()

    async def verdicts(*, verdict_type=None, **_):
        return APIResult(ok=True, status_code=200,
                         data=[breach] if verdict_type == "quality_breach" else [])

    async def assessments(*, kind=None, **_):
        return APIResult(ok=True, status_code=200,
                         data=[assessment] if kind == "slo_status" else [])

    client.get_verdicts = AsyncMock(side_effect=verdicts)
    client.get_assessments = AsyncMock(side_effect=assessments)
    client.submit_assessment = AsyncMock(
        return_value=APIResult(ok=True, status_code=201, data={"id": "csn-001"}))
    client.get_manifest = AsyncMock(return_value=manifest_result)
    client.get_changes = AsyncMock(return_value=APIResult(
        ok=True, status_code=200, data={"changes": [], "truncated": False, "next_offset": None}))
    return client


def _snapshot_data(client) -> dict:
    envelope = client.submit_assessment.call_args[0][0]
    return envelope["data"]["data"]


async def test_the_snapshot_carries_context_from_the_lookup_manifest_read():
    manifest = _manifest(ownership={"runbook": RUNBOOK, "documentation": DOCS})
    client = _slo_status_client(APIResult(ok=True, status_code=200, data=manifest),
                                datetime.now(UTC) - timedelta(minutes=5))
    await CorrelateSessionModule(client=client).process_cycle()

    data = _snapshot_data(client)
    assert [(i["kind"], i["applies_to"]["slo"]) for i in data["context"]] == [
        ("runbook", None), ("documentation", None), ("slo_query", "availability"),
    ]
    assert data["context"][2]["ref"] == AVAILABILITY_QUERY
    # Changes stay where they were, never copied into context.
    assert "change_candidates" in data
    assert all(i["kind"] != "change" for i in data["context"])
    # The change lookup's read is reused: one manifest fetch for one service.
    assert client.get_manifest.await_count == 1


async def test_an_unreadable_manifest_still_emits_the_snapshot_with_empty_context():
    client = _slo_status_client(APIResult(ok=False, status_code=404, error="not_found"),
                                datetime.now(UTC) - timedelta(minutes=5))
    before = _metric()
    await CorrelateSessionModule(client=client).process_cycle()

    client.submit_assessment.assert_awaited_once()
    assert _snapshot_data(client)["context"] == []
    assert _metric() == before + 1


async def test_a_failure_in_context_never_fails_the_snapshot(monkeypatch):
    from nthlayer_workers.correlate import context as context_module

    def boom(*_a, **_k):
        raise RuntimeError("bug")

    monkeypatch.setattr(context_module, "breached_services", boom)
    manifest = _manifest(ownership={"runbook": RUNBOOK})
    client = _slo_status_client(APIResult(ok=True, status_code=200, data=manifest),
                                datetime.now(UTC) - timedelta(minutes=5))
    before, manifest_before = _metric("context_failed"), _metric()
    with capture_logs() as logs:
        await CorrelateSessionModule(client=client).process_cycle()

    client.submit_assessment.assert_awaited_once()
    assert _snapshot_data(client)["context"] == []
    # Counted and logged, so a bug in context shows instead of passing quietly,
    # and apart from a manifest miss.
    assert _metric("context_failed") == before + 1
    assert _metric() == manifest_before
    (event,) = [e for e in logs if e["event"] == "correlate_context_failed"]
    assert event["error_class"] == "RuntimeError"


def test_sitrep_event_type_reused_is_metric_breach():
    # Guards the fixture: observe's slo_status reads as a METRIC_BREACH, the
    # event type breach_entry turns into a snapshot breach.
    event = SitRepEvent(id="x", timestamp="2026-12-24T00:00:00+00:00", source="observe",
                        type=EventType.METRIC_BREACH, service="checkout", environment="production",
                        severity=0.9, payload={"kind": "slo_status", "data": {"slo_name": "a"}})
    assert snapshot_breaches([event])[0]["slo"] == "a"


async def test_a_manifest_whose_dependencies_are_unusable_still_gives_context():
    # The change lookup reads such a manifest as partial (no dependencies to
    # search), but the manifest itself was read, so its pointers still count.
    manifest = dict(_manifest(ownership={"runbook": RUNBOOK}, slos=[]), dependencies="bad")
    client = _slo_status_client(APIResult(ok=True, status_code=200, data=manifest),
                                datetime.now(UTC) - timedelta(minutes=5))
    await CorrelateSessionModule(client=client).process_cycle()

    data = _snapshot_data(client)
    assert data["change_lookup"]["status"] == "partial"
    assert [i["kind"] for i in data["context"]] == ["runbook"]


async def test_a_lookup_that_fails_after_its_reads_still_gives_context():
    manifest = _manifest(ownership={"runbook": RUNBOOK}, slos=[])
    client = _slo_status_client(APIResult(ok=True, status_code=200, data=manifest),
                                datetime.now(UTC) - timedelta(minutes=5))
    client.get_changes = AsyncMock(side_effect=RuntimeError("core down"))
    await CorrelateSessionModule(client=client).process_cycle()

    data = _snapshot_data(client)
    assert data["change_lookup"]["status"] == "failed"
    assert [i["kind"] for i in data["context"]] == ["runbook"]
