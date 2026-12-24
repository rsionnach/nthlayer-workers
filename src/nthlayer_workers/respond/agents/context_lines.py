"""The snapshot's manifest context as prompt lines (opensrm-tko8.5).

Correlate resolves each breached service's runbook, documentation and
breached SLO queries onto the snapshot's ``context`` (``correlate/context.py``,
opensrm-tko8.4); ``open_from_snapshot`` copies it to ``metadata["context"]``.
The triage and investigation agents get it as plain lines after the service
context. A snapshot without ``context`` gives no lines, so the prompt is
unchanged.
"""
from __future__ import annotations

from typing import Any

# Manifest text renders as one line per item, whitespace collapsed and cut to
# a bound, so a pointer cannot add prompt lines of its own.
TITLE_MAX_CHARS = 100
REF_MAX_CHARS = 500
MAX_CONTEXT_SHOWN = 20

CONTEXT_HEADING = "Context from the service manifest:"


def _one_line(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


def _item_line(item: dict) -> str | None:
    ref, title = item.get("ref"), item.get("title")
    if not isinstance(ref, str) or not ref.strip() or not isinstance(title, str):
        return None
    applies = item.get("applies_to")
    service = applies.get("service") if isinstance(applies, dict) else None
    where = f" ({_one_line(service, TITLE_MAX_CHARS)})" if isinstance(service, str) and service else ""
    return f"- {_one_line(title, TITLE_MAX_CHARS)}{where}: {_one_line(ref, REF_MAX_CHARS)}"


def context_lines(metadata: dict) -> list[str]:
    """The context section's lines, in the snapshot's order; empty when the
    snapshot has no usable item."""
    raw = metadata.get("context")
    items = [i for i in raw if isinstance(i, dict)] if isinstance(raw, list) else []
    lines = [line for i in items if (line := _item_line(i))]
    if not lines:
        return []
    out = [CONTEXT_HEADING, *lines[:MAX_CONTEXT_SHOWN]]
    if len(lines) > MAX_CONTEXT_SHOWN:
        out.append(f"  ({len(lines) - MAX_CONTEXT_SHOWN} more not shown)")
    return out
