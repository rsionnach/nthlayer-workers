"""``FakeCore``'s records over HTTP, for the commands, which make their own client.

Source: nthlayer-core v5.7.2 server.py and store.py. ``GET /verdicts`` filters by
type and an inclusive created_after and created_before, newest first by
created_at then id, at most LIMIT_CAP; ``GET /assessments`` filters by kind,
newest first; one verdict, case or assessment is a 404 ``not_found`` when core
holds none by that id. Verdicts carry their outcome in effect (``core_read``).
"""
from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit

from tests.core_feed import LIMIT_CAP, _time_key
from tests.learn.core_fake import FakeCore, core_read


class HttpCore(FakeCore):
    def __init__(self) -> None:
        super().__init__()
        self.url = ""
        self.requests: list[tuple[str, dict]] = []
        self.answers: dict[str, tuple[int, object]] = {}  # path -> status, body (bytes: plain text)

    def answer(self, path: str, params: dict) -> tuple[int, object]:
        self.requests.append((path, params))
        if path in self.answers:
            return self.answers[path]
        limit = min(int(params.get("limit", 100)), LIMIT_CAP)
        _, kind, *rest = path.split("/")
        if kind == "verdicts" and not rest:
            after, before = params.get("created_after"), params.get("created_before")
            found = [
                v for v in self.verdicts.values()
                if v["type"] == params.get("type", v["type"])
                and (after is None or _time_key(v["created_at"]) >= _time_key(after))
                and (before is None or _time_key(v["created_at"]) <= _time_key(before))
            ]
            found.sort(key=lambda v: (_time_key(v["created_at"]), v["id"]), reverse=True)
            children = [v for v in self.verdicts.values() if v.get("relations")]
            return 200, [core_read(v, children) for v in found[:limit]]
        if kind == "assessments" and not rest:
            found = [a for a in self.assessments if a["kind"] == params.get("kind", a["kind"])]
            found.sort(key=lambda a: (_time_key(a["created_at"]), a["id"]), reverse=True)
            return 200, found[:limit]
        held = {
            "verdicts": self.verdicts, "cases": self.cases,
            "assessments": {a["id"]: a for a in self.assessments},
        }[kind].get(unquote("/".join(rest)))
        if held is None:
            return 404, {"error": "not_found", "detail": {}}
        return 200, core_read(held, self.verdicts.values()) if kind == "verdicts" else held


@contextmanager
def http_core() -> Iterator[HttpCore]:
    core = HttpCore()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            status, body = core.answer(url.path, dict(parse_qsl(url.query)))
            plain = isinstance(body, bytes)
            payload = body if plain else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain" if plain else "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args) -> None:
            """Quiet."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    core.url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield core
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
