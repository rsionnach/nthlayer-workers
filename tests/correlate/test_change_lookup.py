"""Tests for correlate's change lookup (opensrm-l6qh.3, plan Task 6).

Fixtures follow the shapes core serves, not this module's reading of them:
``GET /changes`` -> ``{"changes": [...], "truncated", "next_offset"}``
(nthlayer-core ``get_changes``), ``GET /manifests/{service}`` ->
``manifest_to_dict`` with ``dependencies: [{"name", "type", "critical"}]``
whose names are refs like ``component:default/db`` (spec, "Name
normalization"), and change records in nthlayer-common's ``change_to_dict``
shape.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from nthlayer_common.api_client import APIResult
from nthlayer_common.changes import parse_change
from nthlayer_common.metrics import errors_total

from nthlayer_workers.correlate.change_lookup import (
    ChangeLookupResult,
    change_to_sitrep,
    lookup_change_candidates,
)
from nthlayer_workers.correlate.types import EventType

ANCHOR = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

CANDIDATE_KEYS = {
    "id", "service", "change_type", "occurred_at", "summary",
    "seconds_before_anchor", "same_service", "dependency_of",
}


def _change(id, service="checkout", minutes_before=3.0, **extra):
    record = {
        "id": id,
        "service": service,
        "change_type": "deploy",
        "occurred_at": (ANCHOR - timedelta(minutes=minutes_before)).isoformat(),
        "environment": "production",
        "summary": f"deploy {id}",
    }
    record.update(extra)
    return record


def _page(changes, truncated=False, next_offset=None):
    return APIResult(
        ok=True, status_code=200,
        data={"changes": changes, "truncated": truncated, "next_offset": next_offset},
    )


def _manifest(*deps):
    return APIResult(
        ok=True, status_code=200,
        data={"name": "x", "tier": "critical",
              "dependencies": [{"name": d, "type": "database", "critical": True} for d in deps]},
    )


NOT_FOUND = APIResult(ok=False, status_code=404, error="not_found")


def _client(*, manifests=None, pages=None):
    client = AsyncMock()
    manifests = manifests or {}
    client.get_manifest = AsyncMock(side_effect=lambda svc: manifests.get(svc, NOT_FOUND))
    client.get_changes = AsyncMock(side_effect=list(pages or [_page([])]))
    return client


async def _lookup(client, services=("checkout",), **kw):
    kw.setdefault("environment", "production")
    kw.setdefault("anchor", ANCHOR)
    kw.setdefault("lookback_seconds", 1800.0)
    kw.setdefault("skew_seconds", 60.0)
    return await lookup_change_candidates(client, services=list(services), **kw)


def _metric(error_type):
    return errors_total.labels(component="correlate", error_type=error_type)._value.get()


class TestChangeToSitrep:
    def test_maps_change_onto_change_event_type(self):
        change = parse_change(_change("c1"))
        event = change_to_sitrep(change)
        assert event.type == EventType.CHANGE
        assert event.source == "core"
        assert event.id == "c1"
        assert event.service == "checkout"
        assert event.environment == "production"
        assert event.payload["summary"] == "deploy c1"
        assert datetime.fromisoformat(event.timestamp) == change.occurred_at


class TestLookup:
    async def test_lookup_ok_includes_dependency_change(self):
        client = _client(
            manifests={"checkout": _manifest("component:default/db")},
            pages=[_page([_change("c-db", service="db", minutes_before=3)])],
        )
        result = await _lookup(client)
        assert result.status == "ok"
        assert [c["id"] for c in result.candidates] == ["c-db"]
        cand = result.candidates[0]
        assert set(cand) == CANDIDATE_KEYS
        assert cand["dependency_of"] == "checkout"
        assert cand["same_service"] is False
        assert cand["seconds_before_anchor"] == 180.0
        queried = client.get_changes.call_args.kwargs["services"]
        assert sorted(queried) == ["checkout", "db"]

    async def test_same_service_candidate_fields(self):
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[_page([_change("c1", minutes_before=2)])],
        )
        result = await _lookup(client)
        cand = result.candidates[0]
        assert cand == {
            "id": "c1",
            "service": "checkout",
            "change_type": "deploy",
            "occurred_at": (ANCHOR - timedelta(minutes=2)).isoformat(),
            "summary": "deploy c1",
            "seconds_before_anchor": 120.0,
            "same_service": True,
            "dependency_of": None,
        }

    async def test_lookup_pages_until_not_truncated(self):
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[
                _page([_change(f"noise-{i}", minutes_before=20) for i in range(3)],
                      truncated=True, next_offset=3),
                _page([_change(f"noise-{i}", minutes_before=20) for i in range(3, 6)],
                      truncated=True, next_offset=6),
                _page([_change("cause", minutes_before=1)]),
            ],
        )
        result = await _lookup(client)
        assert result.status == "ok"
        assert result.candidates[0]["id"] == "cause"
        assert client.get_changes.await_count == 3
        offsets = [c.kwargs["offset"] for c in client.get_changes.call_args_list]
        assert offsets == [0, 3, 6]

    async def test_duplicate_across_pages_reported_once(self):
        row = _change("dup", minutes_before=4)
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[_page([row], truncated=True, next_offset=1), _page([row])],
        )
        result = await _lookup(client)
        assert [c["id"] for c in result.candidates] == ["dup"]

    async def test_lookup_capped_sets_status_and_metric(self):
        before = _metric("change_lookup_capped")
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[
                _page([_change("a", minutes_before=5)], truncated=True, next_offset=1),
                _page([_change("b", minutes_before=6)], truncated=True, next_offset=2),
                _page([_change("never", minutes_before=1)]),
            ],
        )
        result = await _lookup(client, page_cap=2)
        assert result.status == "capped"
        assert client.get_changes.await_count == 2
        assert [c["id"] for c in result.candidates] == ["a", "b"]
        assert _metric("change_lookup_capped") == before + 1

    async def test_lookup_changes_500_failed_empty_and_metric(self):
        before = _metric("change_lookup")
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[APIResult(ok=False, status_code=500, error="internal_error")],
        )
        result = await _lookup(client)
        assert result.status == "failed"
        assert result.candidates == []
        assert _metric("change_lookup") == before + 1

    async def test_failure_on_later_page_discards_earlier_pages(self):
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[
                _page([_change("a")], truncated=True, next_offset=1),
                APIResult(ok=False, status_code=503, error="unavailable"),
            ],
        )
        result = await _lookup(client)
        assert (result.status, result.candidates) == ("failed", [])

    async def test_client_exception_is_failed_not_raised(self):
        before = _metric("change_lookup")
        client = _client(manifests={"checkout": _manifest()})
        client.get_changes = AsyncMock(side_effect=RuntimeError("boom"))
        result = await _lookup(client)
        assert (result.status, result.candidates) == ("failed", [])
        assert _metric("change_lookup") == before + 1

    async def test_malformed_page_is_failed(self):
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[APIResult(ok=True, status_code=200, data=["not", "a", "page"])],
        )
        assert (await _lookup(client)).status == "failed"

    async def test_next_offset_not_advancing_is_failed(self):
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[_page([_change("a")], truncated=True, next_offset=0)],
        )
        assert (await _lookup(client)).status == "failed"
        assert client.get_changes.await_count == 1

    async def test_invalid_change_row_skipped_others_kept(self):
        bad = {"id": "bad", "service": "checkout"}  # no change_type / occurred_at
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[_page([bad, _change("good")])],
        )
        result = await _lookup(client)
        assert result.status == "ok"
        assert [c["id"] for c in result.candidates] == ["good"]

    async def test_lookup_manifest_404_partial_same_service_found(self):
        client = _client(pages=[_page([_change("c1")])])
        result = await _lookup(client)
        assert result.status == "partial"
        assert [c["id"] for c in result.candidates] == ["c1"]
        assert client.get_changes.call_args.kwargs["services"] == ["checkout"]

    async def test_manifest_exception_is_partial(self):
        client = _client(pages=[_page([_change("c1")])])
        client.get_manifest = AsyncMock(side_effect=RuntimeError("boom"))
        result = await _lookup(client)
        assert result.status == "partial"
        assert [c["id"] for c in result.candidates] == ["c1"]

    async def test_lookup_mixed_manifests_partial_keeps_other_dependencies(self):
        client = _client(
            manifests={"checkout": _manifest("component:default/db")},
            pages=[_page([_change("c-db", service="db", minutes_before=2)])],
        )
        result = await _lookup(client, services=["checkout", "cart"])
        assert result.status == "partial"
        assert [c["id"] for c in result.candidates] == ["c-db"]
        assert result.candidates[0]["dependency_of"] == "checkout"
        assert sorted(client.get_changes.call_args.kwargs["services"]) == ["cart", "checkout", "db"]

    async def test_change_on_second_affected_service_is_same_service(self):
        client = _client(
            manifests={"checkout": _manifest(), "cart": _manifest()},
            pages=[_page([_change("c-cart", service="cart")])],
        )
        result = await _lookup(client, services=["checkout", "cart"])
        assert result.candidates[0]["same_service"] is True
        assert result.candidates[0]["dependency_of"] is None

    async def test_failed_outranks_partial(self):
        client = _client(pages=[APIResult(ok=False, status_code=500, error="x")])
        assert (await _lookup(client)).status == "failed"

    async def test_capped_outranks_partial(self):
        client = _client(pages=[_page([_change("a")], truncated=True, next_offset=1)])
        assert (await _lookup(client, page_cap=1)).status == "capped"

    async def test_get_changes_called_with_window_environment_and_range(self):
        client = _client(manifests={"checkout": _manifest()})
        await _lookup(client, environment="staging", lookback_seconds=1800.0, skew_seconds=60.0)
        kwargs = client.get_changes.call_args.kwargs
        assert datetime.fromisoformat(kwargs["occurred_after"]) == ANCHOR - timedelta(seconds=1800)
        assert datetime.fromisoformat(kwargs["occurred_before"]) == ANCHOR + timedelta(seconds=60)
        assert kwargs["environment"] == "staging"

    async def test_change_outside_range_returned_by_core_still_excluded(self):
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[_page([_change("late", minutes_before=-5), _change("ok", minutes_before=1)])],
        )
        result = await _lookup(client)
        assert [c["id"] for c in result.candidates] == ["ok"]

    async def test_as_snapshot_fields_shape(self):
        result = ChangeLookupResult(candidates=[], status="ok", lookback_seconds=1800, skew_seconds=60)
        assert result.as_snapshot_fields() == {
            "change_candidates": [],
            "change_lookup": {"status": "ok", "lookback_seconds": 1800, "skew_seconds": 60},
        }


class TestNonFiniteSettings:
    async def test_infinite_lookback_does_not_raise(self):
        client = _client(manifests={"checkout": _manifest()})
        result = await _lookup(client, lookback_seconds=float("inf"))
        assert result.status == "failed"
        assert result.lookback_seconds == 0

    async def test_nan_skew_does_not_raise(self):
        client = _client(manifests={"checkout": _manifest()})
        result = await _lookup(client, skew_seconds=float("nan"))
        assert result.skew_seconds == 0


class TestCandidateIdentity:
    async def test_same_service_beats_dependency_reading_across_services(self):
        # cart is both an affected service and a manifest dependency of
        # checkout; a change on cart is a same-service change.
        client = _client(
            manifests={"checkout": _manifest("component:default/cart"), "cart": _manifest()},
            pages=[_page([_change("c-cart", service="cart")])],
        )
        result = await _lookup(client, services=["checkout", "cart"])
        [cand] = result.candidates
        assert (cand["same_service"], cand["dependency_of"]) == (True, None)

    async def test_ref_form_service_reported_bare(self):
        # Core stores and returns a change's service as posted (core 4.4.0).
        client = _client(
            manifests={"checkout": _manifest()},
            pages=[_page([_change("c1", service="component:default/checkout")])],
        )
        result = await _lookup(client)
        assert result.candidates[0]["service"] == "checkout"
        assert result.candidates[0]["same_service"] is True
