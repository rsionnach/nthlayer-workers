"""The worker asks core who it is before running anything [opensrm-u9wc].

Core's answers are the bodies its own handlers write: ``GET /whoami``
returns ``{"principal", "roles", "auth"}`` (nthlayer-core ``server.whoami``,
roles sorted, ``auth`` one of token/open/insecure-no-auth, and the
anonymous caller of an open or insecure-no-auth core holding every role:
``auth.ANONYMOUS_PRINCIPAL``); a refused token
gets 401 ``{"error": "unauthorized"}`` with ``WWW-Authenticate`` and a role
refusal 403 ``{"error": "forbidden", "detail": {"required_roles": [...]}}``
(``auth._unauthorized`` / ``auth.forbidden_response``); a core older than
/whoami has no such route (Starlette's plain-text 404). The client is
nthlayer-common's real ``CoreAPIClient`` over an httpx MockTransport.
"""
from __future__ import annotations

import asyncio
import sys
from unittest.mock import patch

import httpx
import pytest
from nthlayer_common.api_client import CoreAPIClient
from structlog.testing import capture_logs

from nthlayer_workers import cli
from nthlayer_workers.runner import CoreAuthRefused, ModuleRunner


def _whoami(principal="workers", roles=("writer",), auth="token"):
    return httpx.Response(200, json={"principal": principal, "roles": sorted(roles), "auth": auth})


UNAUTHORIZED = httpx.Response(
    401, json={"error": "unauthorized"}, headers={"WWW-Authenticate": 'Bearer realm="nthlayer-core"'},
)
# Core admits any role to a GET and refuses a token with no roles at load, so
# it never 403s GET /whoami; this is the body it would send (a GET needs any
# role), for a proxy or a future core. The branch is defensive.
FORBIDDEN = httpx.Response(
    403, json={"error": "forbidden", "detail": {"required_roles": ["operator", "reader", "writer"]}},
)
OLD_CORE = httpx.Response(404, text="Not Found")

# A runner that does not refuse runs forever: bound it, so a missing check
# fails as a timeout instead of hanging the suite.
RUN_TIMEOUT = 5


class _Module:
    """A module that records whether the runner ever reached it."""

    name = "probe"

    def __init__(self) -> None:
        self.restored = False

    async def restore_state(self, state):
        self.restored = True

    async def process_cycle(self) -> None:
        return None

    async def get_state(self):
        return {}


@pytest.fixture
def core(monkeypatch):
    """Build a real CoreAPIClient whose httpx client (headers included, as
    the client builds it) talks to a MockTransport answering ``answer``."""
    real = httpx.AsyncClient
    monkeypatch.delenv("NTHLAYER_CORE_TOKEN", raising=False)

    def build(answer, *, token="tkn", seen=None, state_answer=None) -> CoreAPIClient:
        handler = _handler(answer, seen, state_answer)
        monkeypatch.setattr(
            httpx, "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
        )
        return CoreAPIClient(base_url="http://core", token=token)

    return build


def _handler(answer, seen, state_answer=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.url.path, request.headers.get("authorization")))
        if request.url.path == "/whoami":
            if isinstance(answer, Exception):
                raise answer
            return answer
        if state_answer is not None and request.url.path.startswith(("/component-state/", "/leases/")):
            return state_answer
        return httpx.Response(404, json={"error": "not_found"})

    return handler


def _runner(client) -> tuple[ModuleRunner, _Module]:
    runner = ModuleRunner(client=client, tick_interval=0.01)
    module = _Module()
    runner.register(module, interval_seconds=60)
    return runner, module


@pytest.mark.parametrize("answer,status", [(UNAUTHORIZED, 401), (FORBIDDEN, 403)],
                         ids=["unauthorized", "forbidden"])
async def test_a_refused_token_stops_the_runner_before_anything_runs(answer, status, core):
    seen: list = []
    runner, module = _runner(core(answer, seen=seen))
    with capture_logs() as logs, pytest.raises(CoreAuthRefused):
        await asyncio.wait_for(runner.run(), RUN_TIMEOUT)

    assert seen == [("/whoami", "Bearer tkn")]
    assert module.restored is False
    (event,) = [e for e in logs if e["event"] == "core_auth_refused"]
    assert (event["log_level"], event["status_code"], event["token_sent"]) == ("error", status, True)
    assert event["token_env"] == "NTHLAYER_CORE_TOKEN"


async def test_no_token_sent_is_reported_as_such(core):
    runner, _ = _runner(core(UNAUTHORIZED, token=None))
    with capture_logs() as logs, pytest.raises(CoreAuthRefused, match="set NTHLAYER_CORE_TOKEN"):
        await asyncio.wait_for(runner.run(), RUN_TIMEOUT)
    (event,) = [e for e in logs if e["event"] == "core_auth_refused"]
    assert event["token_sent"] is False


async def test_a_reader_token_stops_the_runner(core):
    roles = ("reader",)
    seen: list = []
    runner, module = _runner(core(_whoami(roles=roles), seen=seen))
    with capture_logs() as logs, pytest.raises(CoreAuthRefused, match="needs writer"):
        await asyncio.wait_for(runner.run(), RUN_TIMEOUT)

    assert [path for path, _ in seen] == ["/whoami"]
    assert module.restored is False
    (event,) = [e for e in logs if e["event"] == "core_auth_refused"]
    assert (event["error"], event["principal"], event["roles"]) == ("no_write_role", "workers", list(roles))


@pytest.mark.parametrize(
    "answer,expected",
    [
        (_whoami(roles=("writer",)), ("workers", ["writer"], "token")),
        (_whoami(principal="ops", roles=("operator",)), ("ops", ["operator"], "token")),
        # An open core admits the anonymous caller with every role.
        (_whoami(principal="anonymous", roles=("operator", "reader", "writer"), auth="open"),
         ("anonymous", ["operator", "reader", "writer"], "open")),
        (_whoami(principal="anonymous", roles=("operator", "reader", "writer"),
                 auth="insecure-no-auth"),
         ("anonymous", ["operator", "reader", "writer"], "insecure-no-auth")),
    ],
    ids=["writer", "operator", "open", "insecure-no-auth"],
)
async def test_an_admitted_worker_logs_who_it_is_and_goes_on(answer, expected, core):
    runner, _ = _runner(core(answer))
    with capture_logs() as logs:
        await runner._check_core_identity()
    (event,) = [e for e in logs if e["event"] == "core_identity"]
    assert (event["principal"], event["roles"], event["auth"]) == expected
    assert not [e for e in logs if e["event"] == "core_auth_refused"]


@pytest.mark.parametrize(
    "answer",
    [OLD_CORE, httpx.ConnectError("refused"), httpx.Response(200, json={"principal": "w"}),
     httpx.Response(500, json={"error": "internal"})],
    ids=["older-core", "unreachable", "malformed", "server-error"],
)
async def test_an_unanswered_check_is_logged_and_the_runner_goes_on(answer, core):
    runner, _ = _runner(core(answer))
    with capture_logs() as logs:
        await runner._check_core_identity()
    assert [e["event"] for e in logs if e["event"].startswith("core_")] == ["core_identity_unchecked"]


@pytest.mark.parametrize("state_answer,status", [(UNAUTHORIZED, 401), (FORBIDDEN, 403)],
                         ids=["unauthorized", "forbidden"])
async def test_a_worker_that_started_before_core_still_stops_on_a_refused_token(
    state_answer, status, core,
):
    # /whoami got no answer (core was not up); the first call after it is refused.
    seen: list = []
    client = core(httpx.ConnectError("refused"), seen=seen, state_answer=state_answer)
    client.initial_backoff = 0.0  # the client's real retries, without the waits
    runner, module = _runner(client)
    with capture_logs() as logs, pytest.raises(CoreAuthRefused, match="check NTHLAYER_CORE_TOKEN"):
        await asyncio.wait_for(runner.run(), RUN_TIMEOUT)

    assert ("/leases/workers:probe", "Bearer tkn") in seen
    assert module.restored is False
    (event,) = [e for e in logs if e["event"] == "core_auth_refused"]
    assert event["status_code"] == status
    assert not [e for e in logs if e["event"] == "state_restore_deferred"]


async def test_a_check_that_raises_does_not_stop_startup():
    class _Broken:
        token = "tkn"

        async def whoami(self):
            raise RuntimeError("boom")

    runner, _ = _runner(_Broken())
    with capture_logs() as logs:
        await runner._check_core_identity()
    (event,) = [e for e in logs if e["event"] == "core_identity_unchecked"]
    assert event["error_class"] == "RuntimeError"


async def test_a_client_that_returns_no_api_result_is_not_taken_for_a_refusal():
    # Tests elsewhere hand the runner an AsyncMock client, whose whoami()
    # answers a MagicMock: every attribute truthy, ``unauthorized`` included.
    from unittest.mock import AsyncMock

    runner, _ = _runner(AsyncMock())
    with capture_logs() as logs:
        await runner._check_core_identity()
    (event,) = [e for e in logs if e["event"] == "core_identity_unchecked"]
    assert event["error"] == "unexpected_result"


def test_serve_exits_with_the_reason_when_core_refuses_the_token():
    class _RefusedRunner:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def register(self, module, interval_seconds, client, rebuild) -> None:
            pass

        async def run(self) -> None:
            raise CoreAuthRefused("core refused this worker's credentials (401 unauthorized)")

    with patch.object(sys, "argv", ["nthlayer-workers", "serve"]), \
         patch.object(cli, "ModuleRunner", _RefusedRunner), \
         patch.object(cli, "init_telemetry"), \
         pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == (
        "nthlayer-workers: core refused this worker's credentials (401 unauthorized)"
    )
