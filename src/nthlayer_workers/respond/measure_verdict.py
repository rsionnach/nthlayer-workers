"""Reading a measure verdict (opensrm-bdpr, opensrm-dcyy).

Since workers 5.0.0 measure sends ``verdicts.Verdict.to_dict``: its
structured values in ``metadata.custom``, its human-readable line in
``subject.summary``. That is the only shape read here. A verdict in the flat
4.x shape (values in a top-level ``data``) reads as carrying no values and no
line; respond's fallback to ``data`` was removed under opensrm-dcyy.

A verdict not in the ``to_dict`` shape reads as empty, so a stray ``data`` key
is never read, whatever else the verdict carries.
"""
from __future__ import annotations

from typing import Any


def is_to_dict_shape(verdict: Any) -> bool:
    metadata = verdict.get("metadata") if isinstance(verdict, dict) else None
    return isinstance(metadata, dict) and isinstance(metadata.get("custom"), dict)


def payload(verdict: Any) -> dict:
    """The verdict's structured values; empty when it carries none."""
    if is_to_dict_shape(verdict):
        return verdict["metadata"]["custom"]
    return {}


def summary(verdict: Any) -> str | None:
    """The verdict's human-readable line, or None when it has none."""
    if not is_to_dict_shape(verdict):
        return None
    subject = verdict.get("subject")
    line = subject.get("summary") if isinstance(subject, dict) else None
    return line if isinstance(line, str) and line else None
