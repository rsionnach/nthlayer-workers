"""Reading records that reach core late.

A producer stamps ``created_at`` before it posts, and modules run at the same
time, so a record whose POST is being retried lands behind records a poller
has already read. A poller therefore reads ``LATE_SECONDS`` of them again and
skips those it knows by id [opensrm-xko6].

The two pollers keep the cursor differently. respond stores the latest record
it read, and subtracts LATE_SECONDS on each read (the functions below).
correlate stores a cursor already held back, since a window still open may
hold it further back than that, and reads from it as it is.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

# Longer than CoreAPIClient's retries can take (about 127s).
LATE_SECONDS = 180.0


def _instant(ts: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def read_again_from(cursor: str | None) -> str | None:
    """LATE_SECONDS before the cursor; the cursor itself when it is no time."""
    at = _instant(cursor)
    if at is None:
        return cursor
    return (at.astimezone(UTC) - timedelta(seconds=LATE_SECONDS)).isoformat()


def still_read_again(known: dict[str, str], cursor: str | None) -> dict[str, str]:
    """Of the records read (id to ``created_at``), those the next poll may
    read again."""
    start = _instant(read_again_from(cursor))
    if start is None:
        return known
    return {rid: ts for rid, ts in known.items() if (at := _instant(ts)) and at >= start}
