"""Reading late records again [opensrm-xko6]."""
from __future__ import annotations

import pytest

from nthlayer_workers.late_events import read_again_from, still_read_again


@pytest.mark.parametrize("cursor, start", [
    ("2026-04-25T12:03:00+00:00", "2026-04-25T12:00:00+00:00"),
    ("2026-04-25T12:03:00Z", "2026-04-25T12:00:00+00:00"),
    ("2026-04-25T14:03:00+02:00", "2026-04-25T12:00:00+00:00"),
    ("2026-04-25T12:03:00", "2026-04-25T12:00:00+00:00"),
    ("not a time", "not a time"),
    (None, None),
])
def test_a_poll_starts_180_seconds_before_the_cursor(cursor, start):
    assert read_again_from(cursor) == start


def test_what_the_next_poll_reads_again_is_kept():
    # Core's created_after is inclusive, so the record at the start is read.
    known = {"before": "2026-04-25T11:59:59+00:00", "at": "2026-04-25T12:00:00+00:00",
             "after": "2026-04-25T14:01:00+02:00", "odd": "not a time"}
    assert set(still_read_again(known, "2026-04-25T12:03:00+00:00")) == {"at", "after"}
    assert still_read_again(known, "not a time") == known
