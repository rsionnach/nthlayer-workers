"""derived_id, and correlate's snapshot id built on it [opensrm-vsgd]."""
from __future__ import annotations

import re
from unittest.mock import AsyncMock

import pytest
from nthlayer_common.api_client import APIResult

from nthlayer_workers.correlate.session import CorrelationDomain, SessionWindow
from nthlayer_workers.correlate.worker import (
    CorrelateSessionModule,
    assessment_to_event,
    verdict_to_event,
)
from nthlayer_workers.derived_ids import derived_id, verdict_service


def test_same_inputs_same_id():
    first = derived_id("vrd", "INC-1", "triage")
    assert first == derived_id("vrd", "INC-1", "triage")
    assert re.fullmatch(r"vrd-[0-9a-f]{16}", first)


@pytest.mark.parametrize("other", [
    ("INC-2", "triage"), ("INC-1", "remediation"), ("triage", "INC-1"),
    ("INC-1triage",), ("INC-1", "tri", "age"), ("INC-1", "triage", ""),
])
def test_other_inputs_other_id(other):
    assert derived_id("vrd", *other) != derived_id("vrd", "INC-1", "triage")


@pytest.mark.parametrize(("verdict", "service"), [
    ({"service": "checkout", "subject": {"service": "search"}}, "checkout"),
    ({"service": None, "subject": {"service": "search"}}, "search"),
    ({"service": None, "subject": {"service": None}}, "unknown"),
    ({"service": None, "subject": "search"}, "unknown"),
    ({}, "unknown"),
])
def test_the_service_a_verdict_names(verdict, service):
    assert verdict_service(verdict) == service


def _breach(breach_id: str, created_at: str, *, verdict_type: str = "quality_breach"):
    return verdict_to_event({"id": breach_id, "created_at": created_at,
                             "type": verdict_type, "service": "checkout"})


# 12:10+01:00 is 11:10Z: the earliest instant, though the latest as text and
# the last by id. A time that does not parse goes last.
_A = ("vrd-z", "2026-12-27T12:10:00+01:00")
_B = ("vrd-m", "2026-12-27T11:30:00+00:00")
_C = ("vrd-a", "not-a-time")


async def _snapshot(*events, service="checkout", environment="production") -> dict:
    client = AsyncMock()
    client.get_changes = AsyncMock(
        return_value=APIResult(ok=True, status_code=200, data=[], error=None, detail=None))
    client.get_manifest = AsyncMock(
        return_value=APIResult(ok=False, status_code=404, data=None, error="x", detail=None))
    window = SessionWindow(domain=CorrelationDomain(service, environment))
    window.events = list(events)
    return await CorrelateSessionModule(client=client)._build_snapshot(window)


async def test_snapshot_id_is_the_same_for_the_same_first_breach():
    snapshot = await _snapshot(_breach(*_A), _breach(*_B))
    assert re.fullmatch(r"csn-checkout-production-[0-9a-f]{16}", snapshot["id"])
    reordered = await _snapshot(_breach(*_C), _breach(*_B), _breach(*_A))
    assert reordered["id"] == snapshot["id"]
    assert reordered["data"]["parent_ids"] == ["vrd-z", "vrd-m", "vrd-a"]


async def test_an_earlier_event_that_is_not_a_breach_does_not_set_the_id():
    earlier = _breach("vrd-other", "2026-12-27T10:00:00+00:00", verdict_type="judgment")
    with_other = await _snapshot(earlier, _breach(*_A), _breach(*_B))
    assert with_other["id"] == (await _snapshot(_breach(*_A)))["id"]
    assert with_other["data"]["parent_ids"] == ["vrd-z", "vrd-m"]


async def test_breaches_at_one_instant_give_one_id_in_either_order():
    one, two = _breach("vrd-a", _B[1]), _breach("vrd-b", _B[1])
    snapshot, reordered = await _snapshot(one, two), await _snapshot(two, one)
    assert reordered["id"] == snapshot["id"]
    assert reordered["data"]["parent_ids"] == snapshot["data"]["parent_ids"] == ["vrd-a", "vrd-b"]


def _slo_status(assessment_id: str, minute: int, status: str):
    return assessment_to_event({
        "id": assessment_id, "created_at": f"2026-12-27T10:{minute:02}:00+00:00",
        "kind": "slo_status", "service": "checkout",
        "data": {"slo_name": "availability", "status": status}})


async def test_a_window_read_again_with_a_new_breach_gets_its_own_id():
    """Core would refuse it under the stored snapshot's id, and nothing else
    opens an incident for an infrastructure breach."""
    warning, breach = _slo_status("asm-1", 0, "WARNING"), _slo_status("asm-2", 1, "EXHAUSTED")
    stored = await _snapshot(warning)
    again = await _snapshot(warning, breach)
    assert again["id"] != stored["id"]
    # The same breach still going on a minute later is not a new one.
    later = await _snapshot(warning, _slo_status("asm-3", 2, "EXHAUSTED"), breach)
    assert later["id"] == again["id"]


async def test_a_quality_breach_sets_the_id_before_an_earlier_infrastructure_one():
    infrastructure = _slo_status("asm-1", 0, "CRITICAL")
    both = await _snapshot(infrastructure, _breach(*_A))
    assert both["id"] == (await _snapshot(_breach(*_A)))["id"]
    assert both["id"] != (await _snapshot(infrastructure))["id"]


async def test_without_a_breach_the_earliest_event_sets_the_id():
    early = _breach("vrd-y", "2026-12-27T10:00:00+00:00", verdict_type="judgment")
    late = _breach("vrd-x", "2026-12-27T11:00:00+00:00", verdict_type="judgment")
    both = await _snapshot(late, early)
    assert both["id"] == (await _snapshot(early))["id"]
    assert both["id"] != (await _snapshot(late))["id"]


async def test_snapshot_id_differs_by_first_verdict_service_and_environment():
    ids = {
        (await _snapshot(_breach(*_A)))["id"],
        (await _snapshot(_breach(*_B)))["id"],
        (await _snapshot(_breach(*_A), service="search"))["id"],
        (await _snapshot(_breach(*_A), environment="staging"))["id"],
    }
    assert len(ids) == 4
