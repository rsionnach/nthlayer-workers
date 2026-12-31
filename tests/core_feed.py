"""Core's records and change feed, served to the real CoreAPIClient.

Source: nthlayer-core v5.7.0, ``get_events`` and its long-poll, ``get_verdicts``
and ``get_assessments`` (server.py), ``events_after``, ``query_verdicts``,
``get_assessments`` and ``_last_seq`` (store.py). A write appends one ``created``
row; ``include=record`` adds the record, null once it is gone; ``last_seq`` is the
newest seq ever assigned; lists are newest first, at most LIMIT_CAP. The client
is common's own, so its paging and its checks on a page are the real ones.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
from nthlayer_common.api_client import APIResult, CoreAPIClient

LIMIT_CAP = 1000


def _time_key(at: str) -> str:
    """Core's own (store.py): the UTC text it stores and compares; a time that
    does not parse is kept as it is."""
    try:
        parsed = datetime.fromisoformat(at)
        parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        return at


class Refused(Exception):
    """Raised in place of an answer: core's status for it."""


class FeedCore:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str], dict] = {}
        self.rows: list[dict] = []
        self.last_seq = 0
        self.serves_records = True  # false: a core before 5.7.0
        self.fail: dict[str, int] = {}  # path or type -> status, 0 is no connection
        # Ids of records with a NaN or a lone surrogate, which core takes: a list
        # that holds one is a 500, and its row in the feed has no record.
        self.unsendable: set[str] = set()
        self.requests: list[tuple[str, dict]] = []

    # -- writes --

    def verdict(self, vid: str, created_at: str, vtype: str = "quality_breach", **fields) -> dict:
        return self._store("verdict", {
            "id": vid, "created_at": created_at, "type": vtype, "service": "svc", **fields})

    def assessment(self, aid: str, created_at: str, kind: str = "slo_status", **fields) -> dict:
        return self._store("assessment", {
            "id": aid, "created_at": created_at, "kind": kind, "service": "svc",
            "data": {"status": "WARNING"}, **fields})

    def _store(self, kind: str, record: dict, *, row: bool = True) -> dict:
        self.records[kind, record["id"]] = record
        if row:
            self.last_seq += 1
            self.rows.append({"seq": self.last_seq, "kind": kind, "id": record["id"],
                              "op": "created", "at": datetime.now(UTC).isoformat()})
        return record

    def lose_row(self, rid: str) -> None:
        """As if the feed had never had it."""
        self.rows = [row for row in self.rows if row["id"] != rid]

    def restore_backup(self, seq: int) -> None:
        """The store as it was at ``seq``."""
        gone = [row for row in self.rows if row["seq"] > seq]
        for row in gone:
            self.records.pop((row["kind"], row["id"]), None)
        self.rows = [row for row in self.rows if row["seq"] <= seq]
        self.last_seq = seq

    # -- reads --

    def client(self) -> CoreAPIClient:
        client = CoreAPIClient(base_url="http://core", token="t", max_retries=0)
        client._client = httpx.AsyncClient(
            base_url="http://core", transport=httpx.MockTransport(self._answer))

        async def keep_transport() -> None:
            """A reset would build a client that opens real connections."""

        client._reset_client = keep_transport
        return client

    def count(self, path: str) -> int:
        return sum(1 for p, _ in self.requests if p == path)

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        params = dict(request.url.params)
        path = request.url.path
        self.requests.append((path, params))
        for key in (path, params.get("type"), params.get("kind")):
            if (status := self.fail.get(key)) is not None:
                if status == 0:
                    raise httpx.ConnectError("refused")
                return httpx.Response(status, json={"error": f"http_{status}"})
        if request.method == "POST":
            return self._post(path, json.loads(request.content))
        if path == "/events":
            try:
                return httpx.Response(200, json=await self._events(request.url.params))
            except Refused as refused:
                return httpx.Response(refused.args[0], json={"error": "internal"})
        if path in ("/verdicts", "/assessments"):
            found = (self._list("verdict", "type", params) if path == "/verdicts"
                     else self._list("assessment", "kind", params))
            # A test may put something else than records in _list's place.
            if isinstance(found, list) and any(
                    isinstance(record, dict) and record.get("id") in self.unsendable
                    for record in found):
                return httpx.Response(500, text="Internal Server Error")
            return httpx.Response(200, json=found)
        if path == "/changes":
            return httpx.Response(200, json={"changes": [], "truncated": False, "next_offset": None})
        return httpx.Response(404, json={"error": "not_found"})

    def _post(self, path: str, body: dict) -> httpx.Response:
        if path == "/cases":
            self._store("case", {"state": "pending", **body})
            return httpx.Response(201, json={"id": body["id"]})
        assert path == "/assessments", path
        record = body.get("data", body)
        if (stored := self.records.get(("assessment", record["id"]))) is not None:
            if stored == record:
                return httpx.Response(200, json={"id": record["id"], "duplicate": True})
            # nthlayer-core server.py _conflict_response.
            return httpx.Response(409, json={"error": "duplicate", "detail": {"id": record["id"]}})
        self._store("assessment", record)
        return httpx.Response(201, json={"id": record["id"]})

    async def _events(self, params: httpx.QueryParams) -> dict:
        after, limit = int(params["after"]), min(int(params["limit"]), LIMIT_CAP)
        kinds = params.get_list("kinds")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + int(params["wait"])
        while True:
            page = [row for row in self.rows
                    if row["seq"] > after and (not kinds or row["kind"] in kinds)][:limit]
            if page or after > self.last_seq or loop.time() >= deadline:
                break
            await asyncio.sleep(0.005)
        if self.serves_records and params.get("include") == "record":
            page = [{**row, "record": None if row["id"] in self.unsendable
                     else self.records.get((row["kind"], row["id"]))} for row in page]
        return {"events": page, "next": page[-1]["seq"] if page else after,
                "last_seq": self.last_seq}

    def _list(self, kind: str, type_field: str, params: dict) -> list[dict]:
        found = [r for (k, _), r in self.records.items()
                 if k == kind and r.get(type_field) == params.get(type_field, r.get(type_field))
                 # As core does: only verdicts have the filter.
                 and (kind != "verdict"
                      or _time_key(r["created_at"]) >= _time_key(params.get("created_after", "")))]
        found.sort(key=lambda r: (_time_key(r["created_at"]), r["id"]), reverse=True)
        return found[: min(int(params["limit"]), LIMIT_CAP)]


class NoFeed:
    """For a client double with no change feed: the answer common's client
    gives for a core before 5.7.0, so ChangeFeed lists at every read."""

    async def get_events(self, **_params) -> APIResult:
        return APIResult(ok=False, status_code=200, error="records_not_included")
