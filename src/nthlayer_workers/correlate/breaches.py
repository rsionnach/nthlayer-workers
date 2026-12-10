"""Breach details for correlation snapshots (opensrm-pf17.1).

A snapshot used to keep only counts and ids, so respond's agents could not
see which SLO broke or by how much. ``snapshot_breaches`` keeps one entry per
breach event in the window:

    {source_id, service, kind, slo, current, target, status, at}

``kind`` is ``"slo_status"`` (observe's assessment, fields from ``data``) or
``"quality_breach"`` (measure's verdict, fields from ``metadata.custom``).
A field the payload lacks, or holds in an unusable form, is ``None``.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from nthlayer_workers.correlate.types import EventType, SitRepEvent


def breach_entry(event: SitRepEvent) -> dict | None:
    """The snapshot entry for ``event``, or ``None`` if it is not a breach."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    if event.type == EventType.METRIC_BREACH and payload.get("kind") == "slo_status":
        data = _mapping(payload.get("data"))
        kind = "slo_status"
        slo = data.get("slo_name")
        current, target, status = data.get("current_sli"), data.get("objective"), data.get("status")
    elif event.type == EventType.QUALITY_SCORE:
        custom = _mapping(_mapping(payload.get("metadata")).get("custom"))
        kind = "quality_breach"
        # An SLO breach names its SLO; a judgment-threshold breach names its
        # threshold and carries no value or target (measure/verdict_shape.py).
        slo = custom.get("slo_name") or custom.get("threshold_key")
        # measure's verdicts carry no status; their severity stands in for it.
        current, target, status = custom.get("current_value"), custom.get("target"), custom.get("severity")
    else:
        return None

    return {
        "source_id": event.id,
        "service": event.service,
        "kind": kind,
        "slo": _text(slo),
        "current": _number(current),
        "target": _number(target),
        "status": _text(status),
        "at": event.timestamp,
    }


def snapshot_breaches(events: list[SitRepEvent]) -> list[dict]:
    """Every breach entry in ``events``, earliest first.

    Ordered by instant, not by string: offsets may differ between producers.
    Naive timestamps read as UTC (as ``_window_anchor`` reads them); entries
    whose time does not parse go last, in arrival order.
    """
    entries = [e for e in (breach_entry(ev) for ev in events) if e is not None]
    return sorted(entries, key=_time_key)


def _time_key(entry: dict) -> tuple[int, datetime]:
    parsed = _parse(entry["at"])
    if parsed is None:
        return (1, datetime.min.replace(tzinfo=UTC))
    return (0, parsed)


def _parse(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | int | None:
    """A real, finite number; anything else (bool, str, NaN) is ``None``."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
