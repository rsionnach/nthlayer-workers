"""Temporal grouping — windowed aggregation by service. Deterministic transport."""
from __future__ import annotations

from nthlayer_workers.correlate.timestamps import require_aware
from nthlayer_workers.correlate.types import SitRepEvent, TemporalGroup


def group_temporal(
    events: list[SitRepEvent], window_minutes: int = 5
) -> list[TemporalGroup]:
    """Group events by service within time windows.

    Events on the same service within window_minutes of the earliest
    event in the group are grouped together.
    """
    if not events:
        return []

    # Sort by instant, not text: Z, +00:00 and other offsets sort wrongly as
    # strings [opensrm-o7kk]. An unparseable timestamp raises here, at the
    # sort; it used to raise later, at the window split.
    sorted_events = sorted(events, key=lambda e: require_aware(e.timestamp, "event timestamp"))

    # Group by service
    by_service: dict[str, list[SitRepEvent]] = {}
    for event in sorted_events:
        by_service.setdefault(event.service, []).append(event)

    groups: list[TemporalGroup] = []
    window_seconds = window_minutes * 60

    for service, svc_events in by_service.items():
        # Split into windows
        current_window: list[SitRepEvent] = [svc_events[0]]
        window_start = require_aware(svc_events[0].timestamp, "event timestamp")

        for event in svc_events[1:]:
            event_ts = require_aware(event.timestamp, "event timestamp")
            if (event_ts - window_start).total_seconds() <= window_seconds:
                current_window.append(event)
            else:
                # Emit current window, start new one
                groups.append(_make_group(service, current_window))
                current_window = [event]
                window_start = event_ts

        # Emit last window
        if current_window:
            groups.append(_make_group(service, current_window))

    return groups


def _make_group(service: str, events: list[SitRepEvent]) -> TemporalGroup:
    """Create a TemporalGroup from a list of events."""
    first_ts = events[0].timestamp
    last_ts = events[-1].timestamp
    try:
        start = require_aware(first_ts, "event timestamp")
        end = require_aware(last_ts, "event timestamp")
        duration = (end - start).total_seconds()
    except (ValueError, TypeError):
        duration = 0.0

    return TemporalGroup(
        service=service,
        time_window=(first_ts, last_ts),
        events=events,
        count=len(events),
        peak_severity=max(e.severity for e in events),
        duration_seconds=duration,
    )
