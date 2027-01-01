"""What the ``nthlayer-learn`` commands read from core [opensrm-8e06].

``serve`` writes everything it learns to core. These functions answer the
commands' questions from there, over HTTP.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from nthlayer_common.api_client import INVALID_ASSESSMENT_ID, APIResult, CoreAPIClient
from nthlayer_common.verdicts.models import AccuracyReport

from nthlayer_workers.learn.worker import (
    RESOLUTION_RECORD_TYPES,
    outcome_status,
    retrospective_id,
)

# The most core serves in one list (its LIMIT_CAP).
PAGE_LIMIT = 1000


class CoreReadError(Exception):
    """The question cannot be answered from core. The message says why."""


def _data(result: APIResult, what: str, shape: type) -> Any:
    """The body of an answer that must be a ``shape``."""
    if not result.ok:
        status = f" (status {result.status_code})" if result.status_code else ""  # 0: no answer
        # Without an answer, the client's own account of what went wrong.
        why = result.detail.get("message") if isinstance(result.detail, dict) and not status else None
        raise CoreReadError(
            f"could not read {what} from core: {result.error}{status}" + (f": {why}" if why else ""))
    if not isinstance(result.data, shape):
        raise CoreReadError(f"could not read {what} from core: unexpected answer")
    return result.data


def _record(result: APIResult, what: str) -> dict | None:
    """One record, or None when core holds none by that id."""
    if result.status_code == 404:
        return None
    return _data(result, what, dict)


def producer_system(verdict: dict) -> str | None:
    """The system that made the verdict. Not every verdict names one."""
    producer = verdict.get("producer")
    return producer.get("system") if isinstance(producer, dict) else None


def confidence(verdict: dict) -> float | None:
    """The confidence the verdict expressed, or None when it gave no number."""
    judgment = verdict.get("judgment")
    value = judgment.get("confidence") if isinstance(judgment, dict) else None
    return None if isinstance(value, bool) or not isinstance(value, int | float) else value


async def read_verdicts(
    client: CoreAPIClient,
    *,
    verdict_type: str | None = None,
    producer: str | None = None,
    status: str | None = None,
    created_after: datetime | None = None,
) -> AsyncIterator[dict]:
    """Core's verdicts, newest first, page after page.

    The records core writes when an outcome is resolved are left out, since
    they judge nothing themselves, unless ``verdict_type`` asks for them.
    """
    before: str | None = None
    previous: set[str] = set()
    while True:
        page = _data(await client.get_verdicts(
            verdict_type=verdict_type,
            created_after=created_after.isoformat() if created_after else None,
            created_before=before,
            limit=PAGE_LIMIT,
        ), "verdicts", list)
        # ``created_before`` is inclusive, so a page starts with the verdicts
        # of the instant the one before it ended in.
        new = [v for v in page if v["id"] not in previous]
        for verdict in new:
            if verdict_type is None and verdict.get("type") in RESOLUTION_RECORD_TYPES:
                continue
            if producer is not None and producer_system(verdict) != producer:
                continue
            if status is not None and outcome_status(verdict) != status:
                continue
            yield verdict
        if len(page) < PAGE_LIMIT:
            return
        before = page[-1]["created_at"]
        if not new:
            raise CoreReadError(
                f"{PAGE_LIMIT} or more verdicts share the time {before}: "
                "core cannot serve any others there, or older ones"
            )
        previous = {v["id"] for v in page}


async def accuracy_report(
    client: CoreAPIClient, producer: str, created_after: datetime | None = None
) -> AccuracyReport:
    """How ``producer``'s verdicts turned out: the figures the SQLite store's
    ``accuracy`` gives, over what core holds."""
    total = 0
    counts = {"confirmed": 0, "overridden": 0, "partial": 0, "pending": 0}
    confidences: dict[str, list[float]] = {"confirmed": [], "overridden": []}
    async for verdict in read_verdicts(client, producer=producer, created_after=created_after):
        total += 1
        status = str(outcome_status(verdict))  # core stores any JSON there, a list too
        if status in counts:
            counts[status] += 1
        if status in confidences and (value := confidence(verdict)) is not None:
            confidences[status].append(value)

    resolved = counts["confirmed"] + counts["overridden"] + counts["partial"]

    def share(part: float, whole: int) -> float:
        return part / whole if whole else 0.0

    def mean(values: list[float]) -> float:
        return share(sum(values), len(values))

    return AccuracyReport(
        producer=producer,
        total=total,
        total_resolved=resolved,
        confirmation_rate=share(counts["confirmed"], resolved),
        override_rate=share(counts["overridden"], resolved),
        partial_rate=share(counts["partial"], resolved),
        pending_rate=share(counts["pending"], total),
        mean_confidence_on_confirmed=mean(confidences["confirmed"]),
        mean_confidence_on_overridden=mean(confidences["overridden"]),
    )


async def find_retrospective(client: CoreAPIClient, ref: str) -> dict:
    """The retrospective learn wrote for the incident ``ref`` names.

    ``ref`` is the id of the incident or its case, of the correlation snapshot
    that opened it, of a breach verdict in that snapshot, or of the
    retrospective itself. Learn files a retrospective under its snapshot, so
    the others are followed to that. Raises CoreReadError when there is none.
    """
    named = await _assessment(client, ref)
    if named is not None and named.get("kind") == "retrospective":
        return named
    found = await _assessment(client, retrospective_id({"id": ref}))
    if found is not None:
        return found
    not_yet = CoreReadError(
        f"{ref} has no retrospective yet: learn writes it once the incident has gone quiet")
    if named is not None and named.get("kind") == "correlation_snapshot":
        raise not_yet

    case_anchor = await _case_anchor(client, ref)
    anchor = ref if case_anchor is None else case_anchor
    verdict = _record(await client.get_verdict(anchor), "the incident's verdict")
    matches = await _snapshots_naming(
        client, ids=_parent_ids(verdict), breach=anchor)
    for snapshot in matches:
        found = await _assessment(client, retrospective_id(snapshot))
        if found is not None:
            return found
    if matches:
        raise not_yet
    if case_anchor is not None or verdict is not None:
        raise CoreReadError(
            f"none of core's newest {PAGE_LIMIT} correlation snapshots names {ref}, "
            "so its retrospective cannot be found"
        )
    raise CoreReadError(f"core holds no incident, case, snapshot or verdict {ref}")


def _parent_ids(holder: Any) -> list:
    """The ``parent_ids`` of a verdict, which may be null, or of a snapshot's
    data. Core stores that as it came, whatever it is, and one odd snapshot must
    not stop the others being read."""
    found = holder.get("parent_ids") if isinstance(holder, dict) else None
    return found if isinstance(found, list) else []


async def _case_anchor(client: CoreAPIClient, ref: str) -> str | None:
    """The verdict the case of ``ref`` is about, or None when core holds no
    such case. Respond files an incident's case as ``case-<incident id>``, on
    the first breach, or on its own first verdict when the snapshot had none."""
    for case_id in (ref, f"case-{ref}"):
        case = _record(await client.get_case(case_id), "the case")
        if case is not None:
            return case["underlying_verdict"]
    return None


async def _snapshots_naming(client: CoreAPIClient, *, ids: list[str], breach: str) -> list[dict]:
    """The correlation snapshots, newest first, that are one of ``ids`` or were
    raised by ``breach``. A breach is named by its snapshot; respond's first
    verdict names the snapshot in its own ``parent_ids``, hence ``ids``."""
    snapshots = _data(
        await client.get_assessments(kind="correlation_snapshot", limit=PAGE_LIMIT),
        "correlation snapshots", list)
    return [
        s for s in snapshots
        if s["id"] in ids or breach in _parent_ids(s.get("data"))
    ]


async def _assessment(client: CoreAPIClient, assessment_id: str) -> dict | None:
    result = await client.get_assessment(assessment_id)
    if result.error == INVALID_ASSESSMENT_ID:
        raise CoreReadError(
            f"{assessment_id} cannot be read: core has no address for an id with a '/', "
            "which this one has from its service's name"
        )
    if result.status_code == 404 and result.error != "not_found":
        raise CoreReadError("this core cannot serve one assessment: it needs 5.7.0 or later")
    return _record(result, "the retrospective")


def plan_input(retrospective: dict) -> dict:
    """The part of a stored retrospective ``analyze_incident`` reads, where it
    looks for it. Learn stores no SLO evaluations, classified root causes or
    financial impact, so only ``add_dependency`` can come of it."""
    data = retrospective.get("data") or {}
    return {"incident_custom": {
        key: data[key]
        for key in ("trigger_service", "blast_radius", "declared_dependencies_by_service")
        if key in data
    }}
