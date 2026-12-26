"""How late a record may reach core and still be read by a polling module.

A producer stamps ``created_at`` before it posts, and modules run at the same
time, so a record whose POST is being retried lands behind records a poller
has already read. A poller therefore reads ``LATE_SECONDS`` of them again and
skips those it knows [opensrm-xko6].
"""

from __future__ import annotations

# Longer than CoreAPIClient's retries can take (about 127s).
LATE_SECONDS = 180.0
