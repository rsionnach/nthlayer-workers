"""Learn worker modules — outcome resolution and retrospective generation.

Two modules implementing WorkerModule protocol:
- LearnOutcomeModule: continuous verdict outcome resolution + calibration signals (60s)
- LearnRetrospectiveModule: incident retrospective triggered by correlation_snapshot (30s)
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

import httpx
import structlog
from nthlayer_common.api_client import CoreAPIClient
from nthlayer_common.cloudevents import wrap_assessment
from nthlayer_common.manifest import extract_declared_dependencies

from nthlayer_workers.change_feed import CORRELATION_SNAPSHOT, ChangeFeed
from nthlayer_workers.learn._trigger import resolve_trigger_service

logger = structlog.get_logger()

# Calibration delta: observed_outcome_score mapping
_OUTCOME_SCORES = {
    "confirmed": 1.0,
    "overridden": 0.0,
    "partial": 0.5,
}

_PENDING = "pending"

# Verdict types that record a resolution rather than a judgment. Core builds
# an outcome_resolution verdict with no ``outcome`` key (POST
# /verdicts/{id}/outcome), so it would otherwise read as pending and an expiry
# would resolve the resolution [opensrm-eel4].
RESOLUTION_RECORD_TYPES = frozenset({"outcome_resolution"})


def _raw_outcome_status(verdict: dict) -> Any:
    """``outcome.status`` as stored, or None when the verdict carries none.

    A verdict may have no ``outcome`` key (measure's quality_breach and
    autonomy_change verdicts), a null ``outcome`` or an ``outcome`` without a
    status; none of these may raise.
    """
    outcome = verdict.get("outcome")
    if not isinstance(outcome, dict):
        return None
    return outcome.get("status")


def _reversed_target(verdict: dict) -> str | None:
    """The id an override child reverses, or None when the row is not one.

    Core 4.2.0 records ``POST /verdicts/{id}/override`` as a child of type
    ``outcome_resolution`` whose own outcome is ``overridden`` and which names
    the original by a ``reverses`` relation [opensrm-9pz6, opensrm-g6y4].
    """
    if _raw_outcome_status(verdict) != "overridden":
        return None
    relations = verdict.get("relations")
    if not isinstance(relations, list):
        return None
    for relation in relations:
        if not isinstance(relation, dict) or relation.get("kind") != "reverses":
            continue
        target = relation.get("id")
        if isinstance(target, str) and target:
            return target
    return None


def _is_reversed(verdict: dict) -> bool:
    """Whether core's read says the verdict was overridden (``derived.reversed``).

    Core derives it on every read since 4.2.0: a ``reverses`` child names the
    verdict, or a core before opensrm-9pz6 overrode it in place.
    """
    derived = verdict.get("derived")
    return isinstance(derived, dict) and derived.get("reversed") is True


def _override_signal_id(verdict_id: str) -> str:
    """One override signal per verdict: core answers a second POST with 409."""
    return f"cal-override-{verdict_id}"


def outcome_status(verdict: dict) -> Any:
    """The verdict's outcome status, with a missing one read as pending.

    This is how core reads it (``Store.update_verdict_outcome`` coalesces an
    absent ``outcome.status`` to pending), and core stores a verdict as sent,
    so learn must agree or it never resolves a verdict whose producer wrote no
    outcome [opensrm-eel4].
    """
    status = _raw_outcome_status(verdict)
    return _PENDING if status is None else status


def _names_as_outcome_of(descendant: dict, verdict_id: str) -> bool:
    """Whether ``descendant`` is an outcome child of ``verdict_id`` itself: it
    names the verdict by an ``outcome_of`` relation, as every outcome child
    core 4.2.0 and later writes does (``out-<id>`` and ``override-<id>``
    alike) [opensrm-5lo1, opensrm-i0jq]."""
    relations = descendant.get("relations")
    if not isinstance(relations, list):
        return False
    return any(
        isinstance(r, dict) and r.get("kind") == "outcome_of" and r.get("id") == verdict_id
        for r in relations
    )


def _outcome_in_effect_id(verdict: dict) -> str | None:
    """The id of the outcome child core read this verdict's outcome from, or
    None when it has none (``derived.outcome_in_effect_id``).

    Core derives it on every read since 4.2.0, from the children naming the
    verdict by ``outcome_of`` (or, written before that, by ``parent_ids``
    alone) [opensrm-5lo1, opensrm-i0jq].
    """
    derived = verdict.get("derived")
    if not isinstance(derived, dict):
        return None
    child_id = derived.get("outcome_in_effect_id")
    return child_id if isinstance(child_id, str) and child_id else None


# ---------------------------------------------------------------------------
# LearnOutcomeModule — continuous verdict outcome resolution
# ---------------------------------------------------------------------------

# The most rows core returns for one query (nthlayer-core server.py LIMIT_CAP).
# Asked for more, core answers with this many; it is also the size of a page
# of verdicts [opensrm-6imd] or of cases that learn reads.
_PAGE_LIMIT = 1000
# A page cut part way through an instant ends this far before it. Before 5.1.1
# core compared created_at as text, as its producer wrote it, and a stamp like
# 13:00:00.5+00:00 sorts below 13:00:00.500000+00:00, the bound that instant
# renders to. Core compares instants now [opensrm-urxy], so the margin is not
# needed for that; it stays, as it costs a repeated read at most.
_BEFORE_TAIL = timedelta(microseconds=1)

# Core's answer to a write whose id it already holds.
_HTTP_CONFLICT = 409
_HTTP_BAD_REQUEST = 400
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERROR = 500

_OVERRIDE_RESOLUTION = {"outcome_status": "overridden", "path": "override"}

_EXPIRED_RESOLUTION = {
    "outcome_status": "expired",
    "resolution": "No outcome signal within threshold",
}


class _Lineage(Enum):
    """What a verdict's descendants say about its outcome."""

    UNREADABLE = "unreadable"  # core did not answer
    REFUSED = "refused"  # core will not answer for this verdict
    RESOLVED = "resolved"  # an outcome child was written after the page was read
    SIGNAL = "signal"  # a descendant resolves it; the resolution is not recorded yet
    SILENT = "silent"  # nothing resolves it


class _Write(Enum):
    """How core answered a resolution."""

    RECORDED = "recorded"
    NOT_NEEDED = "not_needed"  # already resolved, or refused for good
    UNAVAILABLE = "unavailable"


class _Step(Enum):
    """How one verdict's examination ended."""

    DONE = "done"
    EXPIRED = "expired"
    HALT = "halt"  # core is unavailable: stop here and come back to this verdict


def _is_refusal(status_code: int) -> bool:
    """Whether core's answer for this verdict will be the same next cycle.

    A 4xx is, except 429: the client retries it as transient and hands it
    back when the retries run out (``api_client._TRANSIENT_CODES``). A
    transport failure reads as status 0.
    """
    if status_code == _HTTP_TOO_MANY_REQUESTS:
        return False
    return _HTTP_BAD_REQUEST <= status_code < _HTTP_SERVER_ERROR


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class LearnOutcomeModule:
    """Continuous background maintenance of verdict outcome state.

    Each verdict is examined at two ages, by two sweeps with a cursor each
    [opensrm-lpbi]:

    - the resolution sweep, when the verdict passes ``minimum_resolution_age``:
      a descendant that resolves it (an execution, an override) is recorded as
      its outcome and a calibration_signal is emitted;
    - the expiry sweep, when it passes ``expiry_threshold``: its lineage is
      read again, a signal that arrived late is recorded as above, and a
      verdict that still has none is expired.

    An operator override is recorded by core as the verdict's outcome, so
    the verdict is never pending again; either sweep that meets the override
    or the overridden verdict emits its calibration_signal, once
    [opensrm-g6y4].

    A sweep reads the window between its cursor and its age cutoff, oldest
    first, and moves the cursor to the end of what it read. Core holds the
    record of what is resolved: a verdict whose own ``outcome_resolution``
    child exists is left alone.

    Calibration signals feed measure module's self-calibration (v2).
    Expired verdicts don't produce signals — absence of data is not
    a quality signal.
    """

    client: CoreAPIClient
    expiry_threshold_days: int = 7
    minimum_resolution_age_hours: int = 1
    # The first expiry sweep meets every pending verdict older than the
    # threshold; each expiry is a write to core.
    max_expiries_per_cycle: int = 100
    clock: Callable[[], datetime] = _utc_now
    _cursor: datetime | None = None
    _expiry_cursor: datetime | None = None

    def __post_init__(self) -> None:
        # A cap of zero would stop the expiry sweep at its first candidate
        # every cycle. Expiry is switched off with expiry_threshold_days.
        if self.max_expiries_per_cycle < 1:
            raise ValueError("max_expiries_per_cycle must be at least 1")

    @property
    def name(self) -> str:
        return "learn.outcome"

    async def restore_state(self, state: dict | None) -> None:
        if state:
            # A cursor that does not read as a time is dropped: the sweep then
            # starts from the beginning, which costs reads and loses nothing.
            self._cursor = _parse_timestamp(state.get("cursor"))
            self._expiry_cursor = _parse_timestamp(state.get("expiry_cursor"))

    async def process_cycle(self) -> None:
        now = self.clock()
        # Verdicts examined so far this cycle. The expiry sweep runs first and
        # on a backlog both windows hold the same verdicts: the resolution
        # sweep skips what it finds here, so each gets one lineage read.
        examined: set[str] = set()
        # Verdicts whose override signal core holds, so the second sweep to
        # meet the same override does not post it again.
        signalled: set[str] = set()

        if self.expiry_threshold_days > 0:
            self._expiry_cursor = await self._sweep(
                self._expiry_cursor,
                now - timedelta(days=self.expiry_threshold_days),
                now=now, expire=True, examined=examined, signalled=signalled,
            )

        # Minimum age floor: downstream signals may not have arrived for a
        # younger verdict, and a look that finds nothing is not repeated
        # until the expiry age.
        self._cursor = await self._sweep(
            self._cursor,
            now - timedelta(hours=self.minimum_resolution_age_hours),
            now=now, expire=False, examined=examined, signalled=signalled,
        )

    async def _sweep(
        self,
        cursor: datetime | None,
        cutoff: datetime,
        *,
        now: datetime,
        expire: bool,
        examined: set[str],
        signalled: set[str],
    ) -> datetime | None:
        """Examine the verdicts created from ``cursor`` to ``cutoff``, oldest first.

        Returns the sweep's new cursor: the end of the window it read, the
        verdict it had to stop at, or ``cursor`` unchanged when it read nothing.
        """
        if cursor is not None and cursor >= cutoff:
            return cursor
        window = await self._oldest_page(cursor, cutoff)
        if window is None:
            return cursor
        page, window_end = window

        lineage_reads = 0  # one request each
        expired = 0
        capped = False
        stopped_at: dict | None = None
        for verdict in page:
            verdict_id = verdict.get("id") if isinstance(verdict, dict) else None
            if not isinstance(verdict_id, str):
                continue  # nothing core could be asked about
            # An operator override is the strongest calibration evidence there
            # is, and core records it as an outcome, so neither the child nor
            # the original it overrides is ever pending [opensrm-g6y4]. The
            # child is met when the override is new; the original's reversed
            # flag catches an override the child's window had already passed.
            # This comes before the resolution-record skip: the child is
            # itself an outcome_resolution.
            target = _reversed_target(verdict)
            if target is not None:
                step = await self._guarded_override_signal(
                    target, verdict=None, signalled=signalled
                )
                if step is _Step.HALT:
                    stopped_at = verdict
                    break
                continue
            if verdict.get("type") in RESOLUTION_RECORD_TYPES:
                continue
            if outcome_status(verdict) != _PENDING:
                if _is_reversed(verdict):
                    step = await self._guarded_override_signal(
                        verdict_id, verdict=verdict, signalled=signalled
                    )
                    if step is _Step.HALT:
                        stopped_at = verdict
                        break
                continue
            if verdict_id in examined:
                continue
            # The verdict's own age decides, not the window that was asked for.
            if expire and not self._is_past_expiry(verdict, now):
                continue
            if expire and expired >= self.max_expiries_per_cycle:
                capped = True
                stopped_at = verdict
                break

            lineage_reads += 1
            try:
                step = await self._examine(verdict, expire=expire)
            except Exception:
                # One verdict that cannot be examined must not hold the rest.
                logger.warning("outcome_resolution_failed", verdict_id=verdict_id)
                step = _Step.DONE
            if step is _Step.HALT:
                stopped_at = verdict
                break
            examined.add(verdict_id)
            if step is _Step.EXPIRED:
                expired += 1

        if lineage_reads and expire:
            logger.info("outcome_expiry_sweep",
                        lineage_reads=lineage_reads, expired=expired, capped=capped)
        elif lineage_reads:
            logger.info("outcome_resolution_sweep", lineage_reads=lineage_reads)
        if stopped_at is None:
            return window_end
        # The bounds core applies are inclusive, so the verdict stopped at is
        # read again next cycle. So are any that share its created_at, and
        # those already resolved are skipped on their resolution record.
        resume_at = _parse_timestamp(stopped_at.get("created_at"))
        if resume_at is None or (cursor is not None and resume_at <= cursor):
            return cursor
        return resume_at

    async def _oldest_page(
        self, cursor: datetime | None, cutoff: datetime
    ) -> tuple[list[dict], datetime] | None:
        """The oldest verdicts from ``cursor`` to ``cutoff``, oldest first, and where they end.

        Core serves them oldest first (``order=asc``: by ``created_at``, then
        ``id``) and at most ``_PAGE_LIMIT`` [opensrm-6imd]. A page that is not
        full is the whole window and ends at ``cutoff``. A full page may have
        stopped part way through the verdicts of its last ``created_at``. They
        are left for the next read: the page ends just before their instant
        (``_BEFORE_TAIL``), and the next read starts there.

        None when core did not answer, did not apply the order (a core older
        than the parameter: ``order_not_applied``), or a full page cannot move
        the cursor: every verdict in it shares one instant, the last has no
        time, or its tail starts within a microsecond of the cursor.
        """
        result = await self.client.get_verdicts(
            created_after=cursor.isoformat() if cursor else None,
            created_before=cutoff.isoformat(),
            limit=_PAGE_LIMIT,
            order="asc",
        )
        if not result.ok:
            logger.warning(
                "outcome_query_failed", status_code=result.status_code, error=result.error
            )
            return None
        page = result.data
        if not isinstance(page, list):
            # Not a page of verdicts: reading it as an empty window would
            # move the cursor past everything in it.
            logger.warning("outcome_query_unreadable", status_code=result.status_code)
            return None
        if len(page) < _PAGE_LIMIT:
            return page, cutoff

        # The verdicts that share the last verdict's created_at are the page's
        # tail. A verdict that spells the same instant another way is not left
        # out of this page, so it is read again with the tail.
        last = page[-1].get("created_at") if isinstance(page[-1], dict) else None
        tail_at = _parse_timestamp(last)
        try:
            page_end = None if tail_at is None else tail_at - _BEFORE_TAIL
        except OverflowError:
            page_end = None  # the tail is at the first representable instant
        head = list(page)
        while head and isinstance(head[-1], dict) and head[-1].get("created_at") == last:
            head.pop()
        # An end at or before the cursor would read this page again forever,
        # or move the cursor back.
        if page_end is None or not head or (cursor is not None and page_end <= cursor):
            logger.error(
                "outcome_page_unadvanceable",
                cursor=cursor.isoformat() if cursor else None,
                created_at=last,
            )
            return None
        return head, page_end

    async def _examine(self, verdict: dict, *, expire: bool) -> _Step:
        """Read one pending verdict's lineage and record what it shows."""
        lineage, resolution = await self._read_lineage(verdict["id"])
        if lineage is _Lineage.UNREADABLE:
            return _Step.HALT
        if lineage in (_Lineage.RESOLVED, _Lineage.REFUSED):
            return _Step.DONE

        if resolution is not None:
            write = await self._record(verdict, resolution)
            if write is _Write.RECORDED:
                await self._emit_calibration_signal(verdict, resolution)
            return _Step.HALT if write is _Write.UNAVAILABLE else _Step.DONE

        if not expire:
            return _Step.DONE
        write = await self._record(verdict, dict(_EXPIRED_RESOLUTION))
        if write is _Write.UNAVAILABLE:
            return _Step.HALT
        return _Step.EXPIRED if write is _Write.RECORDED else _Step.DONE

    async def _read_lineage(self, verdict_id: str) -> tuple[_Lineage, dict | None]:
        """What the verdict's descendants say, and the resolution to record if any.

        The verdict is pending as core read it: core reads each verdict's
        outcome in effect from its outcome children, so a verdict already
        resolved never reaches here. One resolved since the page was read is
        left alone: its new outcome child (``out-<id>``, or an override's
        ``override-<id>``) is among its descendants, naming it by
        ``outcome_of``. Resolving it again would put a later outcome in effect
        over the one just recorded [opensrm-i0jq]. A child written after the
        lineage read is not seen: core answers the POST 409 when that child is
        ``out-<id>``, but an ``override-<id>`` does not stop it.
        Then, in priority order: an overridden descendant (divergence: an
        execution that was overridden is not a confirmation), an execution
        (lineage). Core's lineage is transitive, so both may sit under a
        child.
        """
        descendants = await self.client.get_descendants(verdict_id)
        if not descendants.ok:
            # A 4xx is core's answer for this verdict and will be the same
            # next cycle; waiting on it would hold every verdict behind it.
            refused = _is_refusal(descendants.status_code)
            logger.warning(
                "outcome_lineage_refused" if refused else "outcome_lineage_unreadable",
                verdict_id=verdict_id,
                status_code=descendants.status_code,
            )
            return (_Lineage.REFUSED if refused else _Lineage.UNREADABLE), None
        found = descendants.data
        if not isinstance(found, list):
            # Not a lineage: reading it as "no descendants" would let the
            # expiry sweep record that nothing resolved the verdict.
            logger.warning(
                "outcome_lineage_unreadable",
                verdict_id=verdict_id,
                status_code=descendants.status_code,
            )
            return _Lineage.UNREADABLE, None

        if any(isinstance(d, dict) and _names_as_outcome_of(d, verdict_id) for d in found):
            return _Lineage.RESOLVED, None

        overridden = next((d for d in found if outcome_status(d) == "overridden"), None)
        if overridden is not None:
            return _Lineage.SIGNAL, {
                "outcome_status": "overridden",
                "resolution": f"Overridden by {overridden.get('id')}",
                "path": "divergence",
            }
        execution = next((d for d in found if d.get("type") == "execution"), None)
        if execution is not None:
            return _Lineage.SIGNAL, {
                "outcome_status": "confirmed",
                "resolution": f"Resolved by downstream execution verdict {execution.get('id')}",
                "path": "lineage",
            }
        # Calibration sampling is a v1.5 stub; an external signal arrives as a
        # verdict naming this one in parent_ids, so the lineage read covers it.
        return _Lineage.SILENT, None

    async def _record(self, verdict: dict, resolution: dict) -> _Write:
        """POST the resolution to core and say how it was answered."""
        verdict_id = verdict["id"]
        submit = await self.client.resolve_outcome(verdict_id, resolution)
        if submit.ok:
            return _Write.RECORDED
        if submit.status_code == _HTTP_CONFLICT:
            # Core holds this verdict's resolution record already: another
            # writer got there between the lineage read and this POST.
            return _Write.NOT_NEEDED
        if _is_refusal(submit.status_code):
            # Core will give the same answer next cycle; waiting on it would
            # hold every verdict behind this one.
            logger.warning(
                "outcome_resolution_refused",
                verdict_id=verdict_id,
                status_code=submit.status_code,
            )
            return _Write.NOT_NEEDED
        logger.warning(
            "outcome_resolution_unavailable",
            verdict_id=verdict_id,
            status_code=submit.status_code,
        )
        return _Write.UNAVAILABLE

    def _is_past_expiry(self, verdict: dict, now: datetime) -> bool:
        """Check if a verdict has exceeded the expiry threshold."""
        if self.expiry_threshold_days <= 0:
            return False  # 0 or negative threshold disables expiry
        # Core stores created_at as its producer sent it: one with no offset
        # is read as UTC, and one that is not a time is never past expiry.
        created = _parse_timestamp(verdict.get("created_at"))
        if created is None:
            return False
        return now - created >= timedelta(days=self.expiry_threshold_days)

    async def _guarded_override_signal(
        self, verdict_id: str, *, verdict: dict | None, signalled: set[str]
    ) -> _Step:
        """``_override_signal``, where one override that cannot be read does
        not hold the rest (as ``_examine`` is guarded in ``_sweep``)."""
        try:
            return await self._override_signal(verdict_id, verdict=verdict, signalled=signalled)
        except Exception:
            logger.warning("override_signal_failed", verdict_id=verdict_id, exc_info=True)
            return _Step.DONE

    async def _override_signal(
        self, verdict_id: str, *, verdict: dict | None, signalled: set[str]
    ) -> _Step:
        """Emit the calibration_signal for an overridden verdict, once.

        ``verdict`` is the overridden verdict as core read it, or None when
        the sweep met the override child, in which case it is read here for
        the confidence it expressed. Core unavailable halts the sweep at the
        row, as for a resolution; a refusal is core's answer and is final.
        """
        if verdict_id in signalled:
            return _Step.DONE
        if verdict is None:
            read = await self.client.get_verdict(verdict_id)
            if not read.ok or not isinstance(read.data, dict):
                refused = not read.ok and _is_refusal(read.status_code)
                logger.warning(
                    "override_target_refused" if refused else "override_target_unreadable",
                    verdict_id=verdict_id,
                    status_code=read.status_code,
                )
                return _Step.DONE if refused else _Step.HALT
            verdict = read.data
        assessment = self._calibration_signal(
            verdict, _OVERRIDE_RESOLUTION, assessment_id=_override_signal_id(verdict_id)
        )
        result = await self.client.submit_assessment(
            wrap_assessment(assessment, component="learn")
        )
        # 409: core holds this id, so the signal was sent on an earlier cycle.
        if result.ok or result.status_code == _HTTP_CONFLICT:
            signalled.add(verdict_id)
            return _Step.DONE
        refused = _is_refusal(result.status_code)
        logger.warning(
            "override_signal_refused" if refused else "override_signal_unavailable",
            verdict_id=verdict_id,
            status_code=result.status_code,
        )
        return _Step.DONE if refused else _Step.HALT

    async def _emit_calibration_signal(self, verdict: dict, resolution: dict) -> None:
        """Emit calibration_signal assessment for a resolved verdict."""
        assessment = self._calibration_signal(
            verdict,
            resolution,
            assessment_id=f"cal-{verdict.get('id', 'unknown')}-{uuid.uuid4().hex[:8]}",
        )
        result = await self.client.submit_assessment(wrap_assessment(assessment, component="learn"))
        if not result.ok:
            logger.warning("calibration_signal_submit_failed", verdict_id=verdict.get("id"))

    def _calibration_signal(self, verdict: dict, resolution: dict, *, assessment_id: str) -> dict:
        """The calibration_signal assessment for ``verdict`` resolved as ``resolution``."""
        judgment = verdict.get("judgment")
        confidence = judgment.get("confidence") if isinstance(judgment, dict) else None
        if isinstance(confidence, bool) or not isinstance(confidence, int | float):
            confidence = None
        outcome_status = resolution.get("outcome_status", "")

        # Compute calibration delta
        delta = None
        if confidence is not None and outcome_status in _OUTCOME_SCORES:
            delta = abs(confidence - _OUTCOME_SCORES[outcome_status])

        producer = verdict.get("producer")
        now = datetime.now(UTC)
        assessment = {
            "id": assessment_id,
            "created_at": now.isoformat(),
            "kind": "calibration_signal",
            "service": verdict.get("service", "unknown"),
            "data": {
                "verdict_id": verdict.get("id"),
                "verdict_type": verdict.get("type"),
                "expressed_confidence": confidence,
                "observed_outcome": outcome_status,
                "calibration_delta": round(delta, 4) if delta is not None else None,
                "resolution_path": resolution.get("path", "unknown"),
                "producer_system": producer.get("system") if isinstance(producer, dict) else None,
            },
        }
        return assessment

    async def get_state(self) -> dict:
        state: dict[str, Any] = {}
        if self._cursor:
            state["cursor"] = self._cursor.isoformat()
        if self._expiry_cursor:
            state["expiry_cursor"] = self._expiry_cursor.isoformat()
        return state


# ---------------------------------------------------------------------------
# LearnRetrospectiveModule — incident retrospective from correlation snapshots
# ---------------------------------------------------------------------------


# The verdict type core gives the child it creates when an outcome is
# resolved (POST /verdicts/{id}/outcome): id ``out-<id>``, parent_ids [<id>].
_OUTCOME_RESOLUTION = "outcome_resolution"
# The ``state`` filters core is asked for, in turn, to find an open case.
# ``open`` (core 5.8.0) is every case not resolved, in one read. An older core
# answers it with an empty list, which cannot be told from a true one, so
# ``pending`` and ``leased`` are always read after it. On such a core one gap
# stays: a case whose lease is released or expires between those two reads is
# in neither [opensrm-si0p1].
_OPEN_CASE_FILTERS = ("open", "pending", "leased")



def retrospective_id(snapshot: dict) -> str:
    """The id of the one retrospective a snapshot gets."""
    return f"retro-{snapshot.get('id')}"


# How a retrospective came to be written.
CLOSED_BY_QUIET = "quiet"
CLOSED_BY_MAX_AGE = "max_age"


@dataclass(frozen=True)
class IncidentChain:
    """The decisions of one incident, oldest first, and which of them have
    an outcome.

    ``resolved_ids`` says only that core read an outcome in effect from a
    child of the decision, never which outcome it carries.
    """

    decisions: tuple[dict, ...]
    resolved_ids: frozenset[str]

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(v["id"] for v in self.decisions)

    @property
    def newest_created_at(self) -> datetime | None:
        """When the last decision joined the chain, by core's timestamp."""
        stamps = [t for v in self.decisions if (t := _parse_timestamp(v.get("created_at")))]
        return max(stamps, default=None)


async def fetch_incident_chain(client: CoreAPIClient, snapshot: dict) -> IncidentChain | None:
    """The verdict chain of the incident a correlation snapshot opened, by
    lineage; None when core could not be read (try again next cycle).

    The chain is the snapshot's trigger verdicts (``data.parent_ids``) plus
    every descendant of the snapshot id. That reaches respond's verdicts
    because respond's first verdict lists the snapshot id in its
    ``parent_ids`` and each later one chains to the one before, and because
    core answers ``GET /verdicts/{id}/descendants`` for any ancestor id, an
    assessment's included: its lineage table has no foreign key. It is
    exactly this incident: a query by service and time also returns other
    incidents on the service, and misses everything respond does, since
    respond acts after the snapshot's window has closed [opensrm-91pa].

    Outcome resolutions (the ``out-<id>`` child core creates when an outcome
    is resolved) are not decisions and are left out of the chain; a decision
    that has one is in ``resolved_ids``: core's read of the decision names an
    outcome in effect (``derived.outcome_in_effect_id``) [opensrm-i0jq].

    THIS IS THE ONE PLACE THAT KNOWS HOW AN INCIDENT'S VERDICTS ARE FOUND.
    Core pins the behaviour it leans on in
    ``test_descendants_of_an_assessment_id_returns_the_chain_that_names_it``
    (opensrm-brms); the three-tier harness is to assert the result end to
    end (opensrm-mtxr). When opensrm-7t3q's typed relations land, this
    function, ``tests/learn/test_incident_chain.py`` and those two change
    together.
    """
    snapshot_id = snapshot.get("id")
    data = snapshot.get("data") or {}
    trigger_ids = [p for p in (data.get("parent_ids") or []) if isinstance(p, str) and p]

    decisions: dict[str, dict] = {}

    def take(verdicts: Any) -> None:
        for verdict in verdicts if isinstance(verdicts, list) else []:
            if not isinstance(verdict, dict) or not verdict.get("id"):
                continue
            if verdict.get("type") != _OUTCOME_RESOLUTION:
                decisions[verdict["id"]] = verdict

    if snapshot_id:
        descendants = await client.get_descendants(snapshot_id)
        if not descendants.ok:
            return None
        take(descendants.data)

    for trigger_id in trigger_ids:
        trigger = await client.get_verdict(trigger_id)
        if trigger.ok and isinstance(trigger.data, dict):
            decisions[trigger_id] = trigger.data
        elif trigger.status_code != 404:
            return None
        else:
            # Pruned by retention, or never stored: the chain goes on
            # without it.
            continue

    resolved = {vid for vid, v in decisions.items() if _outcome_in_effect_id(v) is not None}
    ordered = sorted(decisions.values(), key=lambda v: str(v.get("created_at") or ""))
    return IncidentChain(decisions=tuple(ordered), resolved_ids=frozenset(resolved))


def incident_service(snapshot: dict) -> str:
    """The service respond files the snapshot's incident, and so its case,
    under: the correlator's grouping anchor, else the first affected
    service, else the placeholder. The same rule as respond's
    ``open_from_snapshot``; ``tests/learn/test_incident_chain.py`` holds the
    two together."""
    data = snapshot.get("data") or {}
    domain = data.get("domain") or {}
    return (
        domain.get("service")
        or next(iter(data.get("affected_services") or []), None)
        or "unknown"
    )


async def has_open_case(
    client: CoreAPIClient, anchor_ids: frozenset[str], service: str
) -> bool | None:
    """Whether core holds an unresolved case for *service* whose underlying
    verdict is one of *anchor_ids*; None when that cannot be told.

    It cannot be told when a read fails or answers with no list, or when a
    page of the service's open cases comes back full, since the anchoring
    case may be beyond it.
    Reading one service's cases keeps that page from filling with the rest
    of the fleet's.
    """
    for state in _OPEN_CASE_FILTERS:
        result = await client.get_cases(state=state, service=service, limit=_PAGE_LIMIT)
        if not result.ok:
            return None
        if not isinstance(result.data, list):
            # The client logs a failed request; to it this one succeeded.
            logger.warning(
                "open_cases_unreadable",
                service=service,
                state=state,
                status_code=result.status_code,
            )
            return None
        for case in result.data:
            if isinstance(case, dict) and case.get("underlying_verdict") in anchor_ids:
                return True
        if len(result.data) >= _PAGE_LIMIT:
            return None
    return False


def retrospective_closure(
    *,
    now: datetime,
    snapshot_created_at: datetime | None,
    chain: IncidentChain,
    open_case: bool | None,
    quiet: timedelta,
    max_age: timedelta,
) -> str | None:
    """How a pending snapshot's retrospective closes now, or None to wait.

    ``max_age``: the snapshot is older than the maximum age. It is written
    whatever the state of the incident, so it may describe an open one.

    ``quiet``: no unresolved case in core anchors on the chain, and nothing
    has joined the chain for the quiet period. The clock runs from core's
    timestamps (the newest decision, or the snapshot itself when it is newer
    or the chain is empty), never from when learn first saw the snapshot, so
    a restart does not reset it. An open case, or one that cannot be ruled
    out (``open_case`` None), waits.

    A snapshot whose ``created_at`` cannot be read has no age to measure and
    closes at once as ``max_age``, so that it is not held forever.
    """
    if snapshot_created_at is None or now - snapshot_created_at >= max_age:
        return CLOSED_BY_MAX_AGE
    if open_case is not False:
        return None
    newest = chain.newest_created_at
    last_activity = snapshot_created_at if newest is None else max(newest, snapshot_created_at)
    return CLOSED_BY_QUIET if now - last_activity >= quiet else None


def _parse_timestamp(value: Any) -> datetime | None:
    """An ISO 8601 timestamp as an aware datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass
class LearnRetrospectiveModule:
    """Write one retrospective per correlation snapshot, once its incident
    has run its course.

    A new snapshot is held as pending. Each cycle its verdict chain is read
    again (``fetch_incident_chain``), and the retrospective is written when
    ``retrospective_closure`` says so: the chain has gone quiet with no open
    case anchored on it, or the snapshot has reached the maximum age. Written
    at once, as it used to be, the retrospective preceded everything respond
    did [opensrm-91pa].

    The pending snapshots and the change feed's position are in ``get_state``.
    No snapshot gets a second retrospective, because a snapshot's retrospective
    always has the same id and core refuses a duplicate.

    It runs on its interval only, not when the feed has a row: a retrospective
    waits for its incident to go quiet, so a new row never makes one due
    [opensrm-iibu].

    A snapshot whose chain cannot be read, or that raises, stays pending, and is
    given up (``retrospective_abandoned``) once it is twice the maximum age old.

    Known limit: if respond does not act within the quiet period (it is
    down, slow, or still busy with earlier incidents), there is no case yet to hold the incident open, and the
    retrospective closes as ``quiet`` with the triggers alone.

    Retrospectives are narrative: "What happened during this incident?"
    They describe decisions and events, not whether decisions were correct.
    Most verdicts in a fresh chain won't have outcomes resolved yet —
    that's fine. Outcome resolution is the learn module's separate
    calibration output (LearnOutcomeModule).
    """

    client: CoreAPIClient
    quiet_minutes: float = 10
    max_age_hours: float = 24
    _feed: ChangeFeed = field(init=False)
    # Snapshots with no retrospective yet, by id, as core returned them.
    _pending: dict[str, dict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._feed = ChangeFeed(self.client, (CORRELATION_SNAPSHOT,), module=self.name)

    @property
    def name(self) -> str:
        return "learn.retrospective"

    async def restore_state(self, state: dict | None) -> None:
        if state:
            if "feed" in state:
                self._feed.restore(state["feed"])
            else:  # saved before 9.1
                self._feed.start_from(CORRELATION_SNAPSHOT, state.get("cursor"))
            pending = state.get("pending")
            if isinstance(pending, dict):
                self._pending = {
                    sid: snap for sid, snap in pending.items()
                    if isinstance(sid, str) and isinstance(snap, dict)
                }

    async def process_cycle(self) -> None:
        await self._take_new_snapshots()

        now = datetime.now(UTC)
        for snapshot_id, snapshot in list(self._pending.items()):
            try:
                chain = await fetch_incident_chain(self.client, snapshot)
                if chain is not None:
                    if await self._write_up(now, snapshot, chain):
                        del self._pending[snapshot_id]
                    continue
                # Never written from half a chain.
                self._hold_or_give_up(now, snapshot_id, snapshot)
            except httpx.HTTPError as exc:
                # The connection to core, not the snapshot: no reason to give up.
                logger.warning("retrospective_failed", snapshot_id=snapshot_id, exc_info=exc)
            except Exception as exc:  # noqa: BLE001
                # Core stores a snapshot's data as it came, so one that cannot
                # be worked must not stop those after it [opensrm-gvuvo].
                self._hold_or_give_up(now, snapshot_id, snapshot, error=exc)

    def _hold_or_give_up(
        self, now: datetime, snapshot_id: str, snapshot: dict, error: Exception | None = None
    ) -> None:
        """Leave a snapshot that could not be written up for the next cycle, but
        not forever: at twice the maximum age it is given up."""
        created = _parse_timestamp(snapshot.get("created_at"))
        if created is None or now - created >= 2 * timedelta(hours=self.max_age_hours):
            logger.error("retrospective_abandoned", snapshot_id=snapshot_id, exc_info=error)
            del self._pending[snapshot_id]
        elif error is not None:
            logger.warning("retrospective_failed", snapshot_id=snapshot_id, exc_info=error)
        else:
            logger.warning("retrospective_chain_unreadable", snapshot_id=snapshot_id)

    async def _write_up(self, now: datetime, snapshot: dict, chain: IncidentChain) -> bool:
        """Write the snapshot's retrospective if its incident has run its
        course. False leaves it pending: not yet, or core did not take it."""
        closed_by = retrospective_closure(
            now=now,
            snapshot_created_at=_parse_timestamp(snapshot.get("created_at")),
            chain=chain,
            # Respond anchors an incident's case on a trigger verdict
            # (the first breach id), which is in the chain.
            open_case=await has_open_case(
                self.client, chain.ids, incident_service(snapshot)
            ),
            quiet=timedelta(minutes=self.quiet_minutes),
            max_age=timedelta(hours=self.max_age_hours),
        )
        return closed_by is not None and await self._generate_retrospective(
            snapshot, chain, closed_by)

    async def _take_new_snapshots(self) -> None:
        """Move new snapshots, not yet written up, into ``_pending``.

        A first run also takes up core's newest snapshots. The finished ones
        are skipped when core's newest page of retrospectives names them. That
        page can miss one, since retrospectives are not written in snapshot
        order, and it does not need to be complete: a snapshot taken up
        needlessly is refused by core when it is submitted, because its
        retrospective has the same id (``retrospective_id``). The read only
        saves the work in between.
        """
        candidates = [snapshot for _, snapshot in await self._feed.read()]
        if candidates:
            # A failed read skips nothing: core still refuses a second
            # retrospective for a snapshot that has one.
            written = await self._written_snapshot_ids() or set()
            self._pending.update(
                (snapshot["id"], snapshot) for snapshot in candidates
                if snapshot["id"] not in written)
        self._feed.settle()

    async def _written_snapshot_ids(self) -> set[str] | None:
        """The snapshots core's newest page of retrospectives covers; None
        when it cannot be read."""
        try:
            result = await self.client.get_assessments(kind="retrospective")
            if not result.ok:
                return None
            retrospectives = result.data if isinstance(result.data, list) else []
            return {
                snapshot_id
                for retro in retrospectives
                if isinstance(retro, dict)
                and (snapshot_id := (retro.get("data") or {}).get("correlation_snapshot_id"))
            }
        except Exception:  # noqa: BLE001 - e.g. httpx.DecodingError; raised, it would cost the new snapshots
            logger.warning("retrospective_read_failed", exc_info=True)
            return None

    async def _generate_retrospective(
        self, snapshot: dict, incident: IncidentChain, closed_by: str
    ) -> bool:
        """Generate and submit a retrospective assessment. Returns True on success."""
        snapshot_data = snapshot.get("data", {})
        domain = snapshot_data.get("domain", {})
        # The service the retrospective is filed under: the snapshot's own,
        # as before. ``incident_service`` is a different question (which
        # service respond filed the case under) and has respond's rule; the
        # two agree whenever the snapshot names its domain's service, which
        # correlate's always do.
        service = snapshot.get("service", domain.get("service", "unknown"))

        # opensrm-dpws: resolve trigger_service via correlation-first /
        # snapshot-service-fallback precedence. The snapshot's
        # data.domain.service IS the correlator's grouping anchor; the
        # top-level service field is the same value emitted at submit
        # time but kept independent for resilience.
        trigger_service = resolve_trigger_service(
            [domain.get("service")],
            snapshot.get("service"),
        )

        chain = list(incident.decisions)

        # Build timeline
        timeline = _build_chain_timeline(chain)

        # A decision counts as resolved when core holds an outcome child for
        # it. Its own ``outcome`` field is not read here: core never updates
        # it. (A timeline entry's ``outcome`` is still that field as the
        # producer wrote it, so it can lag the coverage figures.)
        resolved_count = len(incident.resolved_ids)
        pending_count = len(chain) - resolved_count

        # Extract root cause from correlation data
        root_cause = snapshot_data.get("correlation_groups", [{}])[0] if snapshot_data.get("correlation_groups") else None

        # opensrm-dpws: declared_dependencies_by_service — populate only
        # when the trigger's own manifest is in the API result.
        # _add_dependency_recommendations reads declared_map.get(trigger)
        # so non-trigger gaps are harmless; trigger gap → over-broad recs.
        declared_dependencies_by_service: dict[str, list[str]] | None = None
        if trigger_service:
            manifests_result = await self.client.get_manifests()
            if not manifests_result.ok:
                logger.warning(
                    "learn_manifest_fetch_failed",
                    error=manifests_result.error,
                )
            elif not manifests_result.data:
                logger.info("learn_manifest_catalogue_empty")
            else:
                manifest_names = {
                    m.get("name") for m in manifests_result.data if m.get("name")
                }
                if trigger_service not in manifest_names:
                    logger.warning(
                        "learn_trigger_manifest_absent",
                        service=trigger_service,
                    )
                else:
                    # Trigger-narrow per design § 3.4: downstream
                    # _add_dependency_recommendations reads
                    # declared_map.get(trigger) and never iterates other
                    # entries, so emit a 1-key dict rather than the full
                    # catalogue (smaller wire payload, intentional shape).
                    trigger_matches = [
                        m for m in manifests_result.data
                        if m.get("name") == trigger_service
                    ]
                    if len(trigger_matches) > 1:
                        # First-wins (matches the existing
                        # _load_manifests_from_specs dedup behaviour on the
                        # CLI side, which logs manifest_duplicate_skipped).
                        logger.warning(
                            "learn_manifest_duplicate_skipped",
                            service=trigger_service,
                            count=len(trigger_matches),
                        )
                    declared_dependencies_by_service = extract_declared_dependencies(
                        from_dicts=[trigger_matches[0]],
                    )

        # Build recommendations
        recommendations = _generate_recommendations(chain, snapshot_data)

        now = datetime.now(UTC)
        duration = snapshot_data.get("window", {}).get("duration_seconds", 0)

        data: dict[str, Any] = {
            "correlation_snapshot_id": snapshot.get("id"),
            # "quiet" or "max_age". A max_age retrospective may describe an
            # incident that is still open.
            "closed_by": closed_by,
            "duration_minutes": duration / 60 if duration else 0,
            "decisions_affected": sum(1 for v in chain if v.get("type") == "quality_breach"),
            "verdict_count": len(chain),
            "root_cause": root_cause,
            "blast_radius": snapshot_data.get("affected_services", []),
            "timeline": timeline[:20],
            "recommendations": recommendations,
            "outcome_coverage": {
                "resolved": resolved_count,
                "pending": pending_count,
                "total": len(chain),
            },
        }
        if trigger_service is not None:
            data["trigger_service"] = trigger_service
        if declared_dependencies_by_service is not None:
            data["declared_dependencies_by_service"] = declared_dependencies_by_service

        assessment = {
            # One id per snapshot, so core refuses a second retrospective
            # for it (409): "exactly one" holds whatever this process
            # remembers or can still read back.
            "id": retrospective_id(snapshot),
            "created_at": now.isoformat(),
            "kind": "retrospective",
            "service": service,
            "data": data,
        }

        result = await self.client.submit_assessment(wrap_assessment(assessment, component="learn"))
        if result.status_code == _HTTP_CONFLICT:
            # Core already holds this snapshot's retrospective, written
            # before a restart. Done, and nothing was written twice.
            logger.info("retrospective_already_written", snapshot_id=snapshot.get("id"))
            return True
        if not result.ok:
            logger.warning("retrospective_submit_failed", service=service, error=result.error)
            return False
        logger.info(
            "retrospective_emitted", service=service, verdict_count=len(chain), closed_by=closed_by
        )
        return True

    async def get_state(self) -> dict:
        state: dict[str, Any] = {"feed": self._feed.state()}
        if self._pending:
            state["pending"] = dict(self._pending)
        return state


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _build_chain_timeline(chain: list[dict]) -> list[dict]:
    """Build a chronological timeline from a verdict chain."""
    entries = []
    for v in sorted(chain, key=lambda x: x.get("created_at", "")):
        entries.append({
            "timestamp": v.get("created_at"),
            "type": v.get("type", "unknown"),
            "service": v.get("service", "unknown"),
            "id": v.get("id"),
            "outcome": _raw_outcome_status(v),
        })
    return entries


def _is_threshold_breach(verdict: dict) -> bool:
    """Whether a quality_breach is a judgment threshold's: measure names the
    threshold in it (``verdict_shape.threshold_breach_verdict``)."""
    metadata = verdict.get("metadata")
    custom = metadata.get("custom") if isinstance(metadata, dict) else None
    return isinstance(custom, dict) and "threshold_key" in custom


def _generate_recommendations(chain: list[dict], snapshot_data: dict) -> list[dict]:
    """Generate recommendations from a verdict chain and snapshot data."""
    recommendations: list[dict] = []

    # A gate for each kind of breach found. A judgment threshold is not an SLO.
    breaches = [v for v in chain if v.get("type") == "quality_breach"]
    if any(not _is_threshold_breach(b) for b in breaches):
        recommendations.append({
            "type": "slo_gate",
            "detail": "Block model deploys when judgment SLO is breached",
        })
    if any(_is_threshold_breach(b) for b in breaches):
        recommendations.append({
            "type": "threshold_gate",
            "detail": "Block model deploys when a judgment threshold is breached",
        })

    # Dependency review if blast radius is large
    blast = snapshot_data.get("affected_services", [])
    if len(blast) > 3:
        recommendations.append({
            "type": "dependency_review",
            "detail": f"Blast radius of {len(blast)} services suggests tight coupling",
        })

    # Change control if multiple verdicts in short time
    if len(chain) > 5:
        recommendations.append({
            "type": "change_control",
            "detail": "High verdict volume suggests insufficient change control",
        })

    return recommendations
