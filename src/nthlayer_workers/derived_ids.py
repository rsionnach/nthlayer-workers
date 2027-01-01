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


def id_part(name: object) -> str:
    """A service's or an SLO's name as part of a record id. Core reads a record
    by the id in a URL path, which a "/", "?" or "#" breaks: it stores the
    record, and no read finds it [opensrm-a62mf]. Anything but a letter, a
    digit, "-", "_" or "." becomes "-", so two names may give one part: what
    follows it in the id has to tell the records apart."""
    return "".join(c if c.isalnum() or c in "-_." else "-" for c in str(name))


def verdict_service(verdict: dict) -> str:
    """The service a verdict names. An incident's id holds the service, so
    correlate and respond's fallback must agree on it to reach the same id.
    Core stores a null ``service``, and a ``subject`` of any shape."""
    subject = verdict.get("subject")
    named = subject.get("service") if isinstance(subject, dict) else None
    return verdict.get("service") or named or "unknown"
