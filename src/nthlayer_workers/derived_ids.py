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


def verdict_service(verdict: dict) -> str:
    """The service a verdict names, read one way by correlate and by
    respond's fallback, as the incident's id holds it. Core stores a null
    ``service``, and a ``subject`` of any shape."""
    subject = verdict.get("subject")
    named = subject.get("service") if isinstance(subject, dict) else None
    return verdict.get("service") or named or "unknown"
