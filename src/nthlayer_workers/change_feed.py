"""New records from core, each once [opensrm-iibu, opensrm-ace3].

Decision: nthlayer ``docs/superpowers/decisions/workers-change-feed-consumers.md``.

``ChangeFeed`` lists, then follows. It notes core's ``last_seq``, lists the
newest records of the types its module names, then follows ``GET /events`` from
that seq, which misses nothing however large a burst. It lists again every
``RESYNC_SECONDS`` and after a restart, for what a seq cannot show: rows that a
restored store wrote under numbers already passed. A record read either way is
known by its id.

One record that core cannot send may fail every feed page, or every list, that
holds it. So neither waits for the other longer than ``PATIENCE_SECONDS``: a feed
that fails that long is listed, then followed from its newest row, and a type
whose list fails that long is followed unlisted. Its list is still tried. With no
feed to follow, one that core has answered with a 500 for ``SHORT_LIST_SECONDS``
is cut to the records since then.

A core that does not serve the feed with its records (before 5.7.0) is listed
at every read.

A module's cycle:

    for record_type, record in await feed.read():
        ...
    feed.settle(unfinished)   # ids to be read again after a restart
    state["feed"] = feed.state()
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Collection, Iterable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import structlog
from nthlayer_common.api_client import APIResult, CoreAPIClient, CoreAPIError

logger = structlog.get_logger()

# A producer stamps ``created_at`` before it posts, so a record can land behind
# later ones by as long as CoreAPIClient retries (about 127s). A list reaches
# this much further back than the newest record read.
LATE_SECONDS = 180.0
RESYNC_SECONDS = 300.0
# How soon to list again when a list failed.
LIST_RETRY_SECONDS = 30.0
# How long the feed may fail before core's lists are tried in its place, and a
# list before the feed is followed without it.
PATIENCE_SECONDS = 30.0
# How far back the ids of a type are kept while its list keeps failing, and how
# long a failing feed's cursor is kept for the sake of such a type.
MAX_LIST_SPAN_SECONDS = 3600.0
# How long a type may go unread, its list a 500 and no feed to follow, before
# only the newest FIRST_LIST_LIMIT of its records this recent are listed.
SHORT_LIST_SECONDS = 900.0

# Rows in one feed page and records in one list: core's LIMIT_CAP.
PAGE_LIMIT = 1000
# A list with nothing to start from takes records of any age, so only a few.
FIRST_LIST_LIMIT = 100
# The most rows one read takes. What is left is there for the next.
MAX_ROWS_PER_READ = 10_000
# The most rows without a record that one log line names.
ROWS_NAMED = 5

# The largest ``after`` core takes.
_PAST_EVERY_ROW = 2**63 - 1
_ANY_AGE = datetime.min.replace(tzinfo=UTC)

# Statuses that say nothing about whether core can serve the feed, besides 0
# (no answer) and 5xx.
_NO_VERDICT_ON_THE_FEED = frozenset({401, 403, 408, 429})


class RecordType(NamedTuple):
    """A feed kind, and the record's own ``type`` (verdict) or ``kind``
    (assessment)."""

    kind: str
    name: str

    def __str__(self) -> str:
        return f"{self.kind}:{self.name}"


QUALITY_BREACH = RecordType("verdict", "quality_breach")
AUTONOMY_CHANGE = RecordType("verdict", "autonomy_change")
APPROVAL = RecordType("verdict", "approval")
SLO_STATUS = RecordType("assessment", "slo_status")
DRIFT_SIGNAL = RecordType("assessment", "drift_signal")
CORRELATION_SNAPSHOT = RecordType("assessment", "correlation_snapshot")


class _Read(NamedTuple):
    """What is kept of a record once it has been read."""

    at: datetime | None  # its created_at
    seq: int | None  # its feed row's, unless only a list has returned it


@dataclass
class _Known:
    """One type's records read so far, as far back as a list may return them."""

    # The next list takes records created after this; None is a first list.
    list_from: datetime | None = None
    read: dict[str, _Read] = field(default_factory=dict)
    # Of its own type: records of another say nothing about how late one of
    # these may come.
    latest: datetime | None = None  # newest created_at read
    listed: bool = False  # by the last list, if since the last settle()
    list_error: str | None = None  # its whole list's, logged once until it changes
    unlisted_since: float | None = None  # time.monotonic(); its whole list is a 500
    shortened: bool = False  # and that was logged


class ChangeFeed:
    """The new records of ``types``, in the order core stored them.

    ``read`` does one of four things, by the fields that are set:

    - **Follow** (``_after``): read the feed's rows after the cursor, and list
      when ``_list_due_at`` comes. To *list* when core refuses the cursor, to
      *list in its place* when the feed fails.
    - **List in its place** (``_after`` and ``_failing_since``): try the feed,
      and list once every ``PATIENCE_SECONDS``. To *follow* when it answers, to
      *list* when the cursor is given up.
    - **List** (neither): every read lists. To *follow* once the feed has given
      its ``last_seq`` and every type was listed, to *wait* if one was not.
    - **Wait for a list** (``_start``): every read lists. To *follow* once every
      type was listed, or after ``PATIENCE_SECONDS`` from where the wait began.
    """

    def __init__(self, client: CoreAPIClient, types: Iterable[RecordType], *,
                 module: str) -> None:
        """``module`` is the name of the module that reads, for the log."""
        self._client = client
        self._module = module
        # Listed in this order: name a type before those derived from it. When
        # both are stored between the two lists, the derived record comes first
        # and its source later, never a source that seems to have led to nothing.
        self._known = {record_type: _Known() for record_type in types}
        # The last feed row read. None: list, then follow from last_seq.
        self._after: int | None = None
        # What a restart reads on from: before any unfinished record.
        self._saved_after: int | None = None
        self._unfinished: frozenset[str] = frozenset()
        self._unsettled: set[str] = set()  # read since the last settle()
        # Read from a list, and their rows not come to yet.
        self._rows_to_come: set[str] = set()
        self._list_due_at = 0.0  # time.monotonic()
        self._up_to_date = False
        self._feed_error: str | None = None  # logged once until it changes
        # Times of time.monotonic(): since when the rows after the cursor cannot
        # be read, and the last time core was listed.
        self._failing_since: float | None = None
        self._listed_at = 0.0
        # With no cursor and a list that fails: the feed's end when that began,
        # and the time.
        self._start: tuple[int, float] | None = None

    @property
    def up_to_date(self) -> bool:
        """Whether the last read reached the end of what core holds. False when
        core did not answer, or rows are left for the next read. A type whose
        list failed does not make it false, or one that always fails would keep
        respond's breaches waiting for good."""
        return self._up_to_date

    @property
    def _log(self) -> Any:
        return logger.bind(module=self._module)

    # -- State ---------------------------------------------------------------

    def state(self) -> dict[str, Any]:
        """What ``restore`` takes, as of the last ``settle``."""
        again = self._unfinished | self._unsettled
        return {
            "after": self._saved_after,
            "types": {
                str(record_type): {
                    "list_from": _text(known.list_from),
                    "read": {rid: [_text(read.at), read.seq] for rid, read in known.read.items()
                             if rid not in again},
                }
                for record_type, known in self._known.items()
            },
        }

    def restore(self, state: Any) -> None:
        """Take up a saved ``state``. What does not read as one is left out: the
        next read lists every type in any case."""
        if not isinstance(state, dict):
            return
        self._after = self._saved_after = _seq(state.get("after"))
        types = state.get("types")
        for record_type, known in self._known.items():
            saved = types.get(str(record_type)) if isinstance(types, dict) else None
            if not isinstance(saved, dict):
                continue
            known.list_from = instant(saved.get("list_from"))
            read = saved.get("read")
            for rid, entry in read.items() if isinstance(read, dict) else ():
                if isinstance(entry, list) and len(entry) == 2:
                    known.read[rid] = _Read(instant(entry[0]), _seq(entry[1]))
                    if known.read[rid].seq is None:
                        self._rows_to_come.add(rid)

    def start_from(self, record_type: RecordType, created_after: Any, read: Any = None) -> None:
        """Take up a timestamp cursor saved before 9.1, with the ids (to their
        ``created_at``) that were read after it."""
        known = self._known[record_type]
        known.list_from = instant(created_after)
        for rid, created_at in read.items() if isinstance(read, dict) else ():
            if (at := instant(created_at)) is not None:
                known.read[rid] = _Read(at, None)

    def settle(self, unfinished: Collection[str] = ()) -> None:
        """Note that what was read is dealt with, but for the ids in
        ``unfinished``, which a restart from ``state()`` returns again. Forgets
        the ids that no later read can return."""
        self._unfinished = frozenset(unfinished)
        self._unsettled.clear()
        reads = {rid: read for known in self._known.values() for rid, read in known.read.items()
                 if rid in self._unfinished}
        self._saved_after = self._after
        if self._after is None and self._start is None:
            self._rows_to_come.clear()
        if self._after is not None:
            seqs = [read.seq for read in reads.values() if read.seq is not None]
            self._saved_after = min([self._after, *(seq - 1 for seq in seqs)])
        for known in self._known.values():
            self._advance(known, reads)

    def _advance(self, known: _Known, unfinished: dict[str, _Read]) -> None:
        if known.latest is not None:
            latest = min(known.latest, datetime.now(UTC))
            # Not listed: the records since its last list are still to check.
            reach = LATE_SECONDS if known.listed else MAX_LIST_SPAN_SECONDS
            limits = [earlier(latest, seconds=reach)]
            # Just before: a list leaves out one created at list_from itself.
            limits += [earlier(read.at, microseconds=1) for rid, read in unfinished.items()
                       if rid in known.read and read.at is not None]
            if known.list_from is None or min(limits) > known.list_from:
                known.list_from = min(limits)
        known.listed = False
        known.read = {
            rid: read for rid, read in known.read.items()
            if known.list_from is None
            or (read.at is not None and read.at > known.list_from)
            or (read.seq is not None and self._saved_after is not None
                and read.seq > self._saved_after)
            or rid in unfinished or rid in self._rows_to_come
        }

    # -- Reading -------------------------------------------------------------

    async def read(self) -> list[tuple[RecordType, dict]]:
        """The records not returned before. Never raises; see ``up_to_date``."""
        self._up_to_date = False
        new: list[tuple[RecordType, dict]] = []
        if self._after is not None:
            await self._follow(new)
        if self._after is None:
            await self._list_then_follow(new)
        elif self._failing_since is not None:
            if time.monotonic() - max(self._failing_since, self._listed_at) >= PATIENCE_SECONDS:
                await self._list_for_the_feed(new, self._failing_since)
        elif self._up_to_date and time.monotonic() >= self._list_due_at:
            before = len(new)
            await self._list(new)
            if len(new) > before:
                self._log.info("feed_resync_found_records", count=len(new) - before)
        return new

    async def wait(self, types: Collection[RecordType]) -> None:
        """Return once the feed has a row of one of ``types`` that ``read`` has
        not come to. Raises when the feed cannot be followed. A type that
        ``read`` does not return must be of a kind (verdict, assessment) that
        it reads: its rows are passed only by following that kind."""
        if self._after is None:
            raise RuntimeError("the change feed is not being followed")
        rows = self._client.iter_events(
            after=self._after, kinds=sorted({t.kind for t in types}), follow=True,
            limit=PAGE_LIMIT, records=True)
        async with aclosing(rows):
            async for row in rows:
                if _type_of(row["kind"], row["record"]) in types:
                    return

    async def _follow(self, new: list) -> None:
        """Add the rows after the cursor, or forget the cursor when core says
        that it cannot be followed."""
        start = self._after
        result = await self._try_rows(new)
        if result is not None and _refuses_the_feed(result):
            # A database error in core reads as one too (opensrm-ja4ai).
            result = await self._try_rows(new)
        if result is None:
            self._failing_since = None
            return
        if result.error == "cursor_ahead":
            self._log.warning("feed_cursor_ahead", **result.detail,
                              remedy="core's store was replaced: listing, then following its feed")
            self._after = None
        elif _refuses_the_feed(result):
            # As when it never could: what a list returns meanwhile must not
            # come again from here.
            self._log_feed_error("feed_not_served", result)
            self._after = None
        else:
            self._log_feed_error("feed_read_failed", result)
            if self._failing_since is None or self._after != start:
                self._failing_since = time.monotonic()

    async def _list_for_the_feed(self, new: list, failing_since: float) -> None:
        """List in the failing feed's place. With every type listed, the next
        read follows from the feed's newest row. A type that is not has only the
        cursor, so that is kept a while; and when core lists nothing it is down."""
        await self._list(new)
        self._up_to_date = self._any_listed()
        if self._all_listed() or (
                self._up_to_date and time.monotonic() - failing_since >= MAX_LIST_SPAN_SECONDS):
            self._log.warning("feed_cursor_given_up", after=self._after,
                              remedy="core lists its records but does not send the rows after this one: "
                                     "listing, then following from its newest row")
            self._after = None

    async def _try_rows(self, new: list) -> APIResult | None:
        """``_read_rows``, or core's failure."""
        try:
            await self._read_rows(new)
        except CoreAPIError as exc:
            return exc.result
        except Exception as exc:  # noqa: BLE001 - e.g. httpx.ReadError
            return _no_answer(exc)
        return None

    async def _read_rows(self, new: list) -> None:
        count = 0
        without_record: list[dict] = []
        rows = self._client.iter_events(
            after=self._after, kinds=self._kinds(), limit=PAGE_LIMIT, records=True)
        try:
            async with aclosing(rows):
                async for row in rows:
                    self._after = row["seq"]
                    if row["record"] is None:
                        without_record.append({key: row.get(key) for key in ("seq", "kind", "id")})
                    self._take(_type_of(row["kind"], row["record"]), row["record"], row["seq"], new)
                    count += 1
                    if count >= MAX_ROWS_PER_READ:
                        self._log.info("feed_backlog", rows_read=count, after=self._after)
                        return
        finally:
            if without_record:  # pruned since, or core could not send it
                self._log.warning("feed_rows_without_record", count=len(without_record),
                                  first=without_record[:ROWS_NAMED])
        self._rows_to_come.clear()
        if self._feed_error is not None:
            self._log.info("feed_read_recovered", after=self._after, was=self._feed_error)
            self._feed_error = None
        self._up_to_date = True

    async def _list_then_follow(self, new: list) -> None:
        # Before the lists: a record stored in between is in both, not neither.
        # With a row, since only then does a core before 5.7.0 show itself.
        result = await self._one_row(after=0)
        last_seq = _last_seq(result)
        if not result.ok and not _refuses_the_feed(result):
            # That row may be one core cannot send. Past the last there is none,
            # so nothing to tell a last_seq of 0 from an error: not taken.
            result = await self._one_row(after=_PAST_EVERY_ROW)
            last_seq = _last_seq(result) or None
        if last_seq is None:
            answered = result.ok or _refuses_the_feed(result)
            self._log_feed_error("feed_not_served" if answered else "feed_read_failed", result)
        await self._list(new, may_shorten=last_seq is None)
        self._up_to_date = self._any_listed()
        now = time.monotonic()
        if last_seq is None:
            if self._start and now - self._start[1] >= MAX_LIST_SPAN_SECONDS:
                self._start = None
            return
        if not self._all_listed():
            # Its list may answer soon, and has what is behind the feed's end.
            self._start = self._start or (last_seq, now)
            last_seq, since = self._start
            if now - since < PATIENCE_SECONDS:
                return
        self._after, self._start, self._failing_since = last_seq, None, None
        self._log.info("feed_followed", after=last_seq)

    async def _one_row(self, after: int) -> APIResult:
        return await _ask(lambda: self._client.get_events(after=after, limit=1, records=True))

    def _any_listed(self) -> bool:
        return any(known.listed for known in self._known.values())

    def _all_listed(self) -> bool:
        return all(known.listed for known in self._known.values())

    async def _list(self, new: list, *, may_shorten: bool = False) -> None:
        """Add the listed records not read yet. ``may_shorten`` when nothing but
        a list leads to them: see ``SHORT_LIST_SECONDS``."""
        found: list[tuple[RecordType, dict]] = []
        for record_type, known in self._known.items():
            limit = FIRST_LIST_LIMIT if known.list_from is None else PAGE_LIMIT
            records, result = await self._newest(record_type, limit, known.list_from)
            self._log_list_error(record_type, known, None if records is not None else result)
            if result.status_code != 500:
                # Listed, or core is out of reach and may have all of them.
                known.unlisted_since, known.shortened = None, False
            elif known.unlisted_since is None:
                known.unlisted_since = time.monotonic()
            elif may_shorten and time.monotonic() - known.unlisted_since >= SHORT_LIST_SECONDS:
                limit = FIRST_LIST_LIMIT
                records = await self._newest_since(record_type, known, limit)
            known.listed = records is not None
            if records is None:
                continue
            times = [instant(r.get("created_at")) for r in records]
            for record, at in zip(records, times, strict=True):
                if known.list_from is None or (at is not None and at > known.list_from):
                    self._take(record_type, record, None, found)
            if known.list_from is None:
                # What a full page left out stays out.
                oldest = min((at for at in times if at is not None), default=None)
                known.list_from = (_ANY_AGE if len(records) < limit
                                   else oldest and earlier(oldest, microseconds=1))
            elif len(records) == limit and all(at is not None and at > known.list_from for at in times):
                self._log.warning("feed_list_truncated", type=str(record_type), limit=limit,
                                  list_from=known.list_from.isoformat(), following=self._after is not None)
        self._listed_at = time.monotonic()
        self._list_due_at = self._listed_at + (
            RESYNC_SECONDS if self._all_listed() else LIST_RETRY_SECONDS)
        # Oldest first within a type; the types stay in their order.
        order = list(self._known)
        found.sort(key=lambda f: (order.index(f[0]), instant(f[1].get("created_at"))
                                  or datetime.max.replace(tzinfo=UTC)))
        new += found

    async def _newest_since(self, record_type: RecordType, known: _Known,
                            limit: int) -> list[dict] | None:
        """The newest records of a type whose whole list fails, from the last
        SHORT_LIST_SECONDS only, so without an older one core cannot send."""
        start = earlier(datetime.now(UTC), seconds=SHORT_LIST_SECONDS)
        records, _ = await self._newest(record_type, limit, max(known.list_from or start, start))
        if records is None:
            return None  # logged already, as the whole list's failure
        known.list_from = known.list_from or start  # the older ones are not new
        if not known.shortened:
            known.shortened = True
            self._log.warning("feed_list_shortened", type=str(record_type), limit=limit,
                              list_from=known.list_from.isoformat(), start=start.isoformat(),
                              remedy="core cannot list this type whole: older records may be missed")
        return records

    async def _newest(self, record_type: RecordType, limit: int,
                      list_from: datetime | None) -> tuple[list[dict] | None, APIResult]:
        """The newest records of a type, or None; and core's answer. Those from
        before ``list_from`` may be among them."""
        if record_type.kind == "verdict":
            # So that an old one core cannot send does not fail every list.
            start = list_from and list_from.isoformat()
            result = await _ask(lambda: self._client.get_verdicts(
                verdict_type=record_type.name, limit=limit, created_after=start))
        else:
            result = await _ask(lambda: self._client.get_assessments(
                kind=record_type.name, limit=limit))
        if not result.ok:
            return None, result
        if not isinstance(result.data, list):
            # A proxy's page, say: None from the client when it is not JSON.
            return None, APIResult(ok=False, status_code=result.status_code, error="not_a_list")
        return [record for record in result.data if isinstance(record, dict)], result

    def _take(self, record_type: RecordType | None, record: Any, seq: int | None,
              new: list) -> None:
        """Add a record to ``new`` unless it was read before."""
        known = self._known.get(record_type)
        rid = record.get("id") if known is not None else None
        if not isinstance(rid, str) or not rid:
            return
        before = known.read.get(rid)
        if before is not None:
            if before.seq is None:
                known.read[rid] = before._replace(seq=seq)
            return
        at = instant(record.get("created_at"))
        known.read[rid] = _Read(at, seq)
        self._unsettled.add(rid)
        if seq is None:
            self._rows_to_come.add(rid)
        if at is not None:
            known.latest = at if known.latest is None else max(known.latest, at)
        new.append((record_type, record))

    def _kinds(self) -> list[str]:
        return sorted({record_type.kind for record_type in self._known})

    def _log_feed_error(self, event: str, result: APIResult) -> None:
        error = f"{result.status_code} {result.error}"
        if error != self._feed_error:
            self._feed_error = error
            self._log.warning(event, status_code=result.status_code, error=result.error,
                              detail=result.detail)

    def _log_list_error(self, record_type: RecordType, known: _Known,
                        failed: APIResult | None) -> None:
        """Note how the whole list of a type went; ``failed`` is None when core
        gave it."""
        error = None if failed is None else f"{failed.status_code} {failed.error}"
        if error == known.list_error:
            return
        if failed is None:
            self._log.info("feed_list_recovered", type=str(record_type), was=known.list_error)
        else:
            self._log.warning("feed_list_failed", type=str(record_type),
                              status_code=failed.status_code, error=failed.error,
                              detail=failed.detail)
        known.list_error = error


async def _ask(call: Callable[[], Awaitable[APIResult]]) -> APIResult:
    """The result of ``call``, made again when it raises: core closes the
    connection of a request that failed in it, and the client then lets the next
    request on that connection raise (httpx.ReadError)."""
    try:
        return await call()
    except Exception:  # noqa: BLE001
        try:
            return await call()
        except Exception as exc:  # noqa: BLE001
            return _no_answer(exc)


def _no_answer(exc: Exception) -> APIResult:
    return APIResult(ok=False, status_code=0, error=repr(exc))


def _refuses_the_feed(result: APIResult) -> bool:
    """Whether a failed feed read says that core cannot serve it."""
    status = result.status_code
    return 0 < status < 500 and status not in _NO_VERDICT_ON_THE_FEED


def _last_seq(result: APIResult) -> int | None:
    """The feed's newest seq from its first row's page, or None. Below that
    row, it is a database error in core (opensrm-ja4ai)."""
    if not result.ok or not isinstance(result.data, dict):
        return None
    last_seq = _seq(result.data.get("last_seq"))
    first = next(iter(result.data.get("events") or []), None)
    seq = _seq(first.get("seq")) if isinstance(first, dict) else 0
    return None if last_seq is None or seq is None or seq > last_seq else last_seq


def _type_of(kind: str, record: Any) -> RecordType | None:
    if not isinstance(record, dict):
        return None
    return RecordType(kind, record.get("type" if kind == "verdict" else "kind"))


def _seq(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def earlier(at: datetime, **span: float) -> datetime:
    """``at`` less a ``timedelta(**span)``, or the first time there is. Core
    takes any text as a ``created_at``, Go's zero time (year 1) included."""
    return _ANY_AGE + max(at - _ANY_AGE - timedelta(**span), timedelta(0))


def instant(value: Any) -> datetime | None:
    """An ISO 8601 text as an aware time (UTC if it names no zone), or None.
    Unlike correlate's ``parse_aware`` it returns every time in UTC, so that its
    text can be sent to core, and takes no ``datetime``."""
    try:
        at = datetime.fromisoformat(value)
        return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def _text(at: datetime | None) -> str | None:
    return None if at is None else at.isoformat()
