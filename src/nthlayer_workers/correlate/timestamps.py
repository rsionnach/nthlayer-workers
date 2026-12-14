"""correlate's shared timestamp parser [opensrm-c6sf].

Event and assessment timestamps arrive as ISO 8601 strings from several
producers, with ``Z`` or ``+00:00`` or no offset at all, and sometimes as
``datetime`` objects already. Comparing an aware time with a naive one
raises, so every reader normalises the same way: naive reads as UTC.
Every correlate site that parses a timestamp uses it: session windows and
their restore, the poll cursor, snapshot breach order, temporal grouping,
dedup, change ranking and the replay CLI [opensrm-o7kk], summary sampling
and the engine's first/last seen [opensrm-ma17]. The SQLite event store
still compares raw strings in SQL (opensrm-ffpk).
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def parse_aware(ts: Any) -> datetime | None:
    """``ts`` as an aware datetime, or ``None`` if it is not a timestamp.

    An offset is kept, not converted; only a naive value is given UTC.

    Accepts a ``datetime`` or an ISO 8601 string (``fromisoformat`` reads a
    ``Z`` suffix since Python 3.11, this package's floor); a naive value
    reads as UTC. Anything else, an empty string or text that
    does not parse, is ``None``.
    """
    if isinstance(ts, datetime):
        parsed = ts
    elif isinstance(ts, str) and ts:
        try:
            parsed = datetime.fromisoformat(ts)
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def require_aware(ts: Any, what: str = "timestamp") -> datetime:
    """``parse_aware(ts)``, raising ``ValueError`` naming *what* if it is not
    a timestamp: for readers that cannot place a value they cannot parse."""
    parsed = parse_aware(ts)
    if parsed is None:
        raise ValueError(f"unparseable {what}: {ts!r}")
    return parsed
