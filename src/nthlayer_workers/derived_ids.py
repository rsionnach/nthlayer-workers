"""Record ids derived from what a record is about [opensrm-vsgd].

A module that repeats work whose state was never saved (a restart, or a
standby taking over) then writes the same id, and core refuses the second
record instead of storing a duplicate. Decision: workers-derived-record-ids.md
in the front door (nthlayer/docs/superpowers/decisions/).
"""

from __future__ import annotations

import hashlib
import json


def derived_id(prefix: str, *inputs: str) -> str:
    """``<prefix>-<16 hex>``, the same for the same inputs in the same order."""
    digest = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
    return f"{prefix}-{digest[:16]}"
