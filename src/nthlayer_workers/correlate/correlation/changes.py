"""Change candidate indexing. Deterministic transport."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta

import structlog
from nthlayer_common.changes import normalize_service_ref

from nthlayer_workers.correlate.store.protocol import EventStore
from nthlayer_workers.correlate.types import ChangeCandidate, SitRepEvent, TemporalGroup

logger = structlog.get_logger()


def _parse_ts(ts: str) -> datetime:
    """Parse ISO 8601 timestamp. Always returns timezone-aware (UTC default)."""
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def rank_change_candidates(
    changes: Iterable[SitRepEvent],
    *,
    affected_service: str,
    dependency_of: Mapping[str, str],
    anchor: datetime,
    lookback_seconds: float,
    skew_seconds: float,
) -> list[ChangeCandidate]:
    """Rank the changes that could have caused a breach at ``anchor``.

    A change is a candidate when ``anchor - lookback <= occurred <= anchor +
    skew`` and its service (refs normalized, ``component:<ns>/x`` -> ``x``) is
    ``affected_service`` or a key of ``dependency_of``, which maps a
    dependency to the affected service it belongs to.

    ``temporal_proximity_seconds`` is signed seconds before the anchor
    (``anchor - occurred``): negative only inside the skew allowance, since an
    effect cannot precede its cause. Order: before-anchor changes first,
    closest first; same service before dependency at equal distance; then by
    change id, so the order is total. A change id seen more than once (paging
    can repeat a row) is reported once, keeping its same-service entry.

    Comparisons are between aware datetimes, so a change posted with a
    non-UTC offset ranks by its UTC instant. A naive ``anchor`` or change
    timestamp is read as UTC, as ``_parse_ts`` does; a change whose timestamp
    does not parse is skipped with a warning.
    """
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=UTC)
    earliest = anchor - timedelta(seconds=lookback_seconds)
    latest = anchor + timedelta(seconds=skew_seconds)
    affected = normalize_service_ref(affected_service)
    dependencies = {normalize_service_ref(dep) for dep in dependency_of}

    by_id: dict[str, ChangeCandidate] = {}
    for change in changes:
        try:
            occurred = _parse_ts(change.timestamp)
        except (TypeError, ValueError):
            logger.warning(
                "correlate_change_timestamp_unparseable",
                change_id=change.id,
                timestamp=change.timestamp,
            )
            continue
        if not earliest <= occurred <= latest:
            continue
        service = normalize_service_ref(change.service)
        same_service = service == affected
        if not same_service and service not in dependencies:
            continue
        candidate = ChangeCandidate(
            change=change,
            affected_service=affected_service,
            temporal_proximity_seconds=(anchor - occurred).total_seconds(),
            same_service=same_service,
            dependency_related=not same_service,
        )
        keep_preferred(by_id, candidate)

    return sorted(by_id.values(), key=candidate_sort_key)


def keep_preferred(by_id: dict[str, ChangeCandidate], candidate: ChangeCandidate) -> None:
    """Record ``candidate`` under its change id unless a same-service entry holds it.

    One change can read as same-service and as a dependency (a repeated row,
    or a service that is also another's dependency); same-service wins.
    """
    kept = by_id.get(candidate.change.id)
    if kept is None or (candidate.same_service and not kept.same_service):
        by_id[candidate.change.id] = candidate


def candidate_sort_key(candidate: ChangeCandidate) -> tuple[bool, float, bool, str]:
    """Rank order: before-anchor first, closest first, same service, then id."""
    proximity = candidate.temporal_proximity_seconds
    return (proximity < 0, abs(proximity), not candidate.same_service, candidate.change.id)


def find_change_candidates(
    store: EventStore,
    temporal_groups: list[TemporalGroup],
    topology: dict | None = None,
    window_minutes: int = 30,
) -> dict[str, list[ChangeCandidate]]:
    """For each temporal group, find recent changes on the same service or dependencies.

    Returns mapping from service name to list of change candidates, ranked by
    ``rank_change_candidates`` (closest before the group's first event first,
    with no skew allowance).
    """
    result: dict[str, list[ChangeCandidate]] = {}

    for group in temporal_groups:
        service = group.service

        # Use the group's first event as reference time for "recent" lookback.
        # This is essential for replay with historical timestamps — without it,
        # get_recent_changes uses datetime('now') and finds nothing.
        reference_time = group.time_window[0]

        changes = list(
            store.get_recent_changes(service, window_minutes, reference_time=reference_time)
        )
        dependency_of: dict[str, str] = {}
        if topology is not None:
            for dep_service in topology.get(service, {}).get("dependencies", []):
                dependency_of[dep_service] = service
                changes.extend(
                    store.get_recent_changes(
                        dep_service, window_minutes, reference_time=reference_time
                    )
                )

        candidates = rank_change_candidates(
            changes,
            affected_service=service,
            dependency_of=dependency_of,
            anchor=_parse_ts(reference_time),
            lookback_seconds=window_minutes * 60,
            skew_seconds=0,
        )
        if candidates:
            result[service] = candidates

    return result
