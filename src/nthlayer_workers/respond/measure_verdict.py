"""Reading a measure verdict in either wire shape (opensrm-bdpr).

Since workers 5.0.0 measure sends ``verdicts.Verdict.to_dict``: its
structured values in ``metadata.custom``, its human-readable line in
``subject.summary``. Core keeps the verdicts older workers sent, in the flat
shape with a top-level ``data`` (and ``data.summary`` on a threshold breach),
so respond reads both until opensrm-dcyy removes the fallback.

The shape decides where to read, never key by key: a verdict whose
``metadata.custom`` is a dict is in the ``to_dict`` shape and is read only
from there, so a half-migrated verdict cannot pass by mixing the two places.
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
    data = verdict.get("data") if isinstance(verdict, dict) else None
    return data if isinstance(data, dict) else {}


def summary(verdict: Any) -> str | None:
    """The verdict's human-readable line, or None when it has none."""
    if is_to_dict_shape(verdict):
        subject = verdict.get("subject")
        line = subject.get("summary") if isinstance(subject, dict) else None
    else:
        line = payload(verdict).get("summary")
    return line if isinstance(line, str) and line else None
