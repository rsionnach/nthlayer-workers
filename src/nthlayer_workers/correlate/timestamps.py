"""correlate's shared timestamp parser [opensrm-c6sf].

Event and assessment timestamps arrive as ISO 8601 strings from several
producers, with ``Z`` or ``+00:00`` or no offset at all, and sometimes as
``datetime`` objects already. Comparing an aware time with a naive one
raises, so every reader normalises the same way: naive reads as UTC.
Session windows, the poll cursor and snapshot breach order use it; the
parses left in ``correlation/``, ``cli.py`` and window restore move onto
it under opensrm-o7kk.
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
