"""Signal deduplication. Deterministic transport."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from nthlayer_workers.correlate.timestamps import parse_aware
from nthlayer_workers.correlate.types import SitRepEvent


def _dedup_key(event: SitRepEvent) -> str:
    """Build dedup key from event fields."""
    parts = [event.source, event.service, event.type.value, event.environment]
    # Add alert_name or metric from payload if present
    alert_name = event.payload.get("alert_name") or event.payload.get("metric")
    if alert_name:
        parts.append(str(alert_name))
    return "|".join(parts)


def deduplicate(events: list[SitRepEvent]) -> list[SitRepEvent]:
    """Collapse events with the same dedup key.

    Returns deduplicated list. The first occurrence of each key is kept,
    with _dedup_count and _dedup_duration_seconds added to its payload.
    """
    seen: dict[str, SitRepEvent] = {}
    counts: dict[str, int] = {}
    # Earliest and latest instant per key, compared parsed, not as text:
    # Z, +00:00 and other offsets sort wrongly as strings [opensrm-o7kk].
    # A timestamp that does not parse moves neither.
    first_at: dict[str, datetime] = {}
    last_at: dict[str, datetime] = {}

    for event in events:
        key = _dedup_key(event)
        if key not in seen:
            seen[key] = event
            counts[key] = 1
        else:
            counts[key] += 1
        at = parse_aware(event.timestamp)
        if at is not None:
            if key not in first_at or at < first_at[key]:
                first_at[key] = at
            if key not in last_at or at > last_at[key]:
                last_at[key] = at

    result = []
    for key, event in seen.items():
        if counts[key] > 1:
            # Add dedup metadata to payload (don't mutate original)
            duration = (
                (last_at[key] - first_at[key]).total_seconds() if key in first_at else 0.0
            )

            new_payload = dict(event.payload)
            new_payload["_dedup_count"] = counts[key]
            new_payload["_dedup_duration_seconds"] = duration
            event = replace(event, payload=new_payload)
        result.append(event)

    return result
