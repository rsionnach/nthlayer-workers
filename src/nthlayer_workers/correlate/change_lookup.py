"""Look up the deploy and config changes before a breach (opensrm-l6qh.3).

Called by ``CorrelateSessionModule._build_snapshot`` for each closed window:
reads each affected service's manifest for its direct dependencies, pages
``GET /changes`` for those services in ``[anchor - lookback, anchor + skew]``,
and ranks the result with ``rank_change_candidates``. Fail-open, like
``generate_summary``: it never raises, and a failure yields an empty list with
``status="failed"`` so the snapshot is still emitted.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import structlog
from nthlayer_common.api_client import CoreAPIClient
from nthlayer_common.changes import (
    ChangeEvent,
    change_to_dict,
    normalize_service_ref,
    parse_change,
)

from nthlayer_workers.correlate.correlation.changes import (
    candidate_sort_key,
    keep_preferred,
    rank_change_candidates,
)
from nthlayer_workers.correlate.types import ChangeCandidate, EventType, SitRepEvent

logger = structlog.get_logger()

STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_CAPPED = "capped"

DEFAULT_PAGE_CAP = 10


@dataclass
class ChangeLookupResult:
    """Ranked candidates plus how complete the lookup was.

    ``status``: ``failed`` (a ``/changes`` page failed; no candidates),
    ``capped`` (stopped at the page cap with more rows waiting), ``partial``
    (a manifest was missing or unreadable, so that service's dependencies
    were not searched), else ``ok``.

    ``manifests``: each affected service's manifest as read for its
    dependencies (normalized name to the dict core served, or ``None`` when it
    could not be read), so the snapshot's context reuses the read
    [opensrm-tko8.4]. Not a snapshot field.
    """

    candidates: list[dict[str, Any]]
    status: str
    lookback_seconds: int
    skew_seconds: int
    manifests: dict[str, dict | None] = field(default_factory=dict)

    def as_snapshot_fields(self) -> dict[str, Any]:
        return {
            "change_candidates": self.candidates,
            "change_lookup": {
                "status": self.status,
                "lookback_seconds": self.lookback_seconds,
                "skew_seconds": self.skew_seconds,
            },
        }


def change_to_sitrep(change: ChangeEvent) -> SitRepEvent:
    """Map a change onto correlate's ``SitRepEvent(type=CHANGE)``."""
    record = change_to_dict(change)
    return SitRepEvent(
        id=change.id,
        timestamp=record["occurred_at"],
        source="core",
        type=EventType.CHANGE,
        service=change.service,
        environment=change.environment,
        severity=0.0,
        payload=record,
    )


def _candidate_dict(candidate: ChangeCandidate) -> dict[str, Any]:
    payload = candidate.change.payload
    return {
        "id": candidate.change.id,
        # Normalized, so a ref-form post reads like every other service name.
        "service": normalize_service_ref(candidate.change.service),
        "change_type": payload.get("change_type"),
        "occurred_at": candidate.change.timestamp,
        "summary": payload.get("summary"),
        "seconds_before_anchor": candidate.temporal_proximity_seconds,
        "same_service": candidate.same_service,
        "dependency_of": None if candidate.same_service else candidate.affected_service,
    }


def _record_problem(status: str, **context: Any) -> None:
    error_type = "change_lookup" if status == STATUS_FAILED else "change_lookup_capped"
    logger.warning("correlate_change_lookup_" + status, **context)
    try:
        from nthlayer_common.metrics import errors_total

        errors_total.labels(component="correlate", error_type=error_type).inc()
    except Exception:  # noqa: BLE001 - metrics infra may not be configured
        pass


class _ManifestRead(NamedTuple):
    """One affected service's manifest read: its direct dependencies (each
    mapped to the service), whether they could be used, and the manifest as
    core served it, ``None`` when it could not be read. ``deps_ok`` is false
    for a manifest read whose ``dependencies`` is unusable."""

    deps: dict[str, str]
    deps_ok: bool
    manifest: dict | None


async def _dependencies_of(client: CoreAPIClient, service: str) -> _ManifestRead:
    """Read ``service``'s manifest for its direct dependencies."""
    try:
        result = await client.get_manifest(service)
    except Exception:  # noqa: BLE001 - CoreAPIClient should not raise; degrade
        logger.info("correlate_change_manifest_exception", service=service, exc_info=True)
        return _ManifestRead({}, False, None)
    if not (result.ok and isinstance(result.data, dict)):
        logger.info(
            "correlate_change_manifest_unavailable",
            service=service,
            status_code=getattr(result, "status_code", None),
        )
        return _ManifestRead({}, False, None)
    deps: dict[str, str] = {}
    entries = result.data.get("dependencies") or []
    if not isinstance(entries, list):
        # The manifest was read; only its dependencies are unusable.
        return _ManifestRead({}, False, result.data)
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str) and name:
            deps[normalize_service_ref(name)] = service
    return _ManifestRead(deps, True, result.data)


class _PageError(Exception):
    """A ``/changes`` page that cannot be used."""


async def _fetch_changes(
    client: CoreAPIClient,
    *,
    services: list[str],
    environment: str,
    occurred_after: str,
    occurred_before: str,
    page_cap: int,
) -> tuple[list[SitRepEvent], bool]:
    """Page ``GET /changes``. Returns (changes, complete); raises on a bad page."""
    events: list[SitRepEvent] = []
    offset = 0
    for _ in range(page_cap):
        result = await client.get_changes(
            services=services,
            occurred_after=occurred_after,
            occurred_before=occurred_before,
            environment=environment,
            offset=offset,
        )
        if not result.ok:
            raise _PageError(f"status {result.status_code}: {result.error}")
        data = result.data
        rows = data.get("changes") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _PageError("response is not a changes page")
        for row in rows:
            try:
                change = parse_change(row) if isinstance(row, dict) else None
            except ValueError as exc:
                logger.warning(
                    "correlate_change_row_invalid",
                    change_id=row.get("id"),
                    error=str(exc),
                )
                continue
            if change is not None:
                events.append(change_to_sitrep(change))
        if not data.get("truncated"):
            return events, True
        next_offset = data.get("next_offset")
        if (
            not isinstance(next_offset, int)
            or isinstance(next_offset, bool)
            or next_offset <= offset
        ):
            raise _PageError(f"truncated page with next_offset {next_offset!r}")
        offset = next_offset
    return events, False


def _whole_seconds(value: float) -> int:
    """``int(value)``, or 0 for a value int() refuses (nan, inf): never raises."""
    try:
        return int(value)
    except (OverflowError, TypeError, ValueError):
        return 0


async def lookup_change_candidates(
    client: CoreAPIClient,
    *,
    services: list[str],
    environment: str,
    anchor: datetime,
    lookback_seconds: float,
    skew_seconds: float,
    page_cap: int = DEFAULT_PAGE_CAP,
) -> ChangeLookupResult:
    """Rank the changes before ``anchor`` on ``services`` and their dependencies.

    Each of ``services`` is an affected service: a change on one of them is
    ``same_service``; a change on a direct dependency (from the service's
    manifest) names that service in ``dependency_of``. Never raises.
    """
    # Whole seconds for the snapshot record; the query uses the floats.
    reported_lookback = _whole_seconds(lookback_seconds)
    reported_skew = _whole_seconds(skew_seconds)

    # Shared with every result() below and filled once the reads finish, so
    # a lookup that fails before then returns no manifests at all, and one
    # that fails after returns them all.
    manifests: dict[str, dict | None] = {}

    def result(candidates: list[dict[str, Any]], status: str) -> ChangeLookupResult:
        return ChangeLookupResult(
            candidates, status, reported_lookback, reported_skew, manifests,
        )

    try:
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=UTC)
        affected: list[str] = []
        for svc in services:
            name = normalize_service_ref(svc) if svc else ""
            if name and name not in affected:
                affected.append(name)
        if not affected:
            return result([], STATUS_OK)

        # _dependencies_of never raises, so the reads run together.
        reads = await asyncio.gather(*(_dependencies_of(client, svc) for svc in affected))
        deps_by_service = {svc: r.deps for svc, r in zip(affected, reads, strict=True)}
        manifests.update({svc: r.manifest for svc, r in zip(affected, reads, strict=True)})
        partial = not all(r.deps_ok for r in reads)

        queried = list(affected)
        for deps in deps_by_service.values():
            queried.extend(d for d in deps if d not in queried)

        events, complete = await _fetch_changes(
            client,
            services=queried,
            environment=environment,
            occurred_after=(anchor - timedelta(seconds=lookback_seconds)).isoformat(),
            occurred_before=(anchor + timedelta(seconds=skew_seconds)).isoformat(),
            page_cap=page_cap,
        )

        # Rank against each affected service, then merge: a change on any
        # affected service is same-service, which wins over a dependency
        # reading of the same id.
        by_id: dict[str, ChangeCandidate] = {}
        for svc in affected:
            for cand in rank_change_candidates(
                events,
                affected_service=svc,
                dependency_of=deps_by_service[svc],
                anchor=anchor,
                lookback_seconds=lookback_seconds,
                skew_seconds=skew_seconds,
            ):
                keep_preferred(by_id, cand)
        ranked = sorted(by_id.values(), key=candidate_sort_key)
        candidates = [_candidate_dict(c) for c in ranked]
    except Exception as exc:  # noqa: BLE001 - fail-open: never block the snapshot
        # The exception type tells a code bug from core being unreachable.
        _record_problem(
            STATUS_FAILED, services=services, error=str(exc),
            error_class=type(exc).__name__,
        )
        return result([], STATUS_FAILED)

    if not complete:
        _record_problem(STATUS_CAPPED, services=services, page_cap=page_cap)
        return result(candidates, STATUS_CAPPED)
    return result(candidates, STATUS_PARTIAL if partial else STATUS_OK)
