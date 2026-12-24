"""Tests for WebhookDispatcher — template rendering, secret resolution, execution."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from nthlayer_workers.respond.safe_actions.webhook import (
    WebhookDispatcher,
    render_binding_templates,
    resolve_secrets,
)

# --- Template rendering ---

class TestRenderTemplates:
    def test_renders_string_variables(self):
        result = render_binding_templates(
            "https://api.internal/{{service}}/rollback",
            {"service": "fraud-detect"},
        )
        assert result == "https://api.internal/fraud-detect/rollback"

    def test_renders_nested_dict(self):
        obj = {"url": "https://{{service}}", "body": {"target": "{{target}}"}}
        result = render_binding_templates(obj, {"service": "api", "target": "svc-1"})
        assert result == {"url": "https://api", "body": {"target": "svc-1"}}

    def test_missing_variable_left_as_is(self):
        result = render_binding_templates("{{missing}}", {})
        assert result == "{{missing}}"

    def test_renders_in_lists(self):
        result = render_binding_templates(["{{a}}", "{{b}}"], {"a": "1", "b": "2"})
        assert result == ["1", "2"]

    def test_non_string_passthrough(self):
        assert render_binding_templates(42, {}) == 42
        assert render_binding_templates(True, {}) is True


# --- Secret resolution ---

class TestResolveSecrets:
    def test_resolves_env_var(self, monkeypatch):
        monkeypatch.setenv("MY_TOKEN", "secret123")
        result = resolve_secrets("Bearer ${MY_TOKEN}")
        assert result == "Bearer secret123"

    def test_missing_env_var_raises(self, monkeypatch):
        monkeypatch.delenv("MISSING_VAR", raising=False)
        with pytest.raises(ValueError, match="MISSING_VAR"):
            resolve_secrets("${MISSING_VAR}")

    def test_nested_dict_resolution(self, monkeypatch):
        monkeypatch.setenv("TOKEN", "abc")
        obj = {"headers": {"Authorization": "Bearer ${TOKEN}"}}
        result = resolve_secrets(obj)
        assert result == {"headers": {"Authorization": "Bearer abc"}}

    def test_no_secrets_passthrough(self):
        assert resolve_secrets("no secrets here") == "no secrets here"


# --- WebhookDispatcher execution ---

class TestWebhookDispatcher:
    ALLOWLIST = {"api.internal"}

    @pytest.mark.asyncio
    async def test_successful_webhook_call(self, monkeypatch):
        monkeypatch.setenv("TEST_TOKEN", "tok")
        binding = {
            "method": "webhook",
            "url": "https://api.internal/{{service}}/action",
            "headers": {"Authorization": "Bearer ${TEST_TOKEN}"},
            "body": {"target": "{{service}}"},
            "timeout": 10,
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "OK"
        mock_resp.is_success = True
        mock_resp.raise_for_status = MagicMock()

        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            dispatcher = WebhookDispatcher(allowlist=self.ALLOWLIST)
            result = await dispatcher.execute(binding, {"service": "fraud-detect"})

        assert result.success is True
        assert result.status_code == 200
        call_url = mock_client.post.call_args[0][0]
        assert "fraud-detect" in call_url
        # Header secret was resolved before template rendering.
        call_headers = mock_client.post.call_args.kwargs["headers"]
        assert call_headers["Authorization"] == "Bearer tok"

    @pytest.mark.asyncio
    async def test_http_error_returns_failure(self):
        binding = {"url": "https://api.internal/action", "timeout": 5}

        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"
        mock_resp.is_success = False
        mock_resp.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                "500", request=MagicMock(), response=mock_resp
            )
        )

        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            dispatcher = WebhookDispatcher(allowlist=self.ALLOWLIST)
            result = await dispatcher.execute(binding, {})

        assert result.success is False
        assert result.status_code == 500

    @pytest.mark.asyncio
    async def test_stub_binding_returns_stub_result(self):
        dispatcher = WebhookDispatcher()
        result = await dispatcher.execute("stub", {"service": "test"})
        assert result.success is True
        assert "stub" in result.detail.lower()


# --- opensrm-9uow.2 hardening ---

class TestAllowlist:
    """URLs whose host is not allowlisted are rejected before the network call."""

    @pytest.mark.asyncio
    async def test_default_allowlist_is_empty_fail_closed(self, monkeypatch):
        monkeypatch.delenv("NTHLAYER_WEBHOOK_ALLOWLIST", raising=False)
        dispatcher = WebhookDispatcher()
        binding = {"url": "https://api.internal/action"}
        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            result = await dispatcher.execute(binding, {})
            mock_cls.assert_not_called()  # never reached the network
        assert result.success is False
        assert "allowlist" in result.detail.lower()

    @pytest.mark.asyncio
    async def test_env_allowlist_picked_up(self, monkeypatch):
        monkeypatch.setenv("NTHLAYER_WEBHOOK_ALLOWLIST", "api.internal,other.example")
        dispatcher = WebhookDispatcher()
        assert "api.internal" in dispatcher._allowlist
        assert "other.example" in dispatcher._allowlist

    @pytest.mark.asyncio
    async def test_non_allowlisted_host_rejected(self):
        dispatcher = WebhookDispatcher(allowlist={"api.internal"})
        binding = {"url": "https://attacker.example/action"}
        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            result = await dispatcher.execute(binding, {})
            mock_cls.assert_not_called()
        assert result.success is False

    @pytest.mark.asyncio
    async def test_allowlist_blocks_loopback_unless_listed(self):
        dispatcher = WebhookDispatcher(allowlist={"api.internal"})
        binding = {"url": "http://127.0.0.1:8080/admin"}
        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            result = await dispatcher.execute(binding, {})
            mock_cls.assert_not_called()
        assert result.success is False

    @pytest.mark.asyncio
    async def test_non_http_scheme_rejected(self):
        dispatcher = WebhookDispatcher(allowlist={"api.internal"})
        binding = {"url": "file:///etc/passwd"}
        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            result = await dispatcher.execute(binding, {})
            mock_cls.assert_not_called()
        assert result.success is False


class TestVariableInjection:
    """Incident-supplied variables containing ``${VAR}`` are rejected."""

    @pytest.mark.asyncio
    async def test_secret_reference_in_variable_rejected(self, monkeypatch):
        monkeypatch.setenv("LEAKED", "secret-value")
        dispatcher = WebhookDispatcher(allowlist={"api.internal"})
        binding = {"url": "https://api.internal/{{target}}", "body": {"t": "{{target}}"}}
        # An attacker-controlled target name like ${LEAKED} must not flow
        # into a secret reference re-resolution.
        result = await dispatcher.execute(binding, {"target": "${LEAKED}"})
        assert result.success is False
        assert "${" in result.detail
        # The resolved secret value must NOT appear in the detail.
        assert "secret-value" not in result.detail

    @pytest.mark.asyncio
    async def test_clean_variable_passes(self):
        dispatcher = WebhookDispatcher(allowlist={"api.internal"})
        binding = {"url": "https://api.internal/{{target}}"}

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.is_success = True
        mock_resp.raise_for_status = MagicMock()

        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client
            result = await dispatcher.execute(binding, {"target": "fraud-detect"})
        assert result.success is True


class TestResponseBodyOpacity:
    """Response bodies do not flow into ``detail`` — verdict metadata stays clean."""

    @pytest.mark.asyncio
    async def test_success_detail_is_generic(self):
        dispatcher = WebhookDispatcher(allowlist={"api.internal"})
        binding = {"url": "https://api.internal/action"}

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "REQUEST_ECHO: Authorization: Bearer leaked-secret-123"
        mock_resp.is_success = True
        mock_resp.raise_for_status = MagicMock()

        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client
            result = await dispatcher.execute(binding, {})

        assert result.success is True
        assert "leaked-secret-123" not in result.detail
        assert "REQUEST_ECHO" not in result.detail
        assert "200" in result.detail  # status code OK to surface

    @pytest.mark.asyncio
    async def test_error_detail_is_generic(self):
        dispatcher = WebhookDispatcher(allowlist={"api.internal"})
        binding = {"url": "https://api.internal/action"}

        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Internal: SECRET_KEY=leaked"
        mock_resp.is_success = False
        mock_resp.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError("500", request=MagicMock(), response=mock_resp)
        )

        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client
            result = await dispatcher.execute(binding, {})

        assert result.success is False
        assert "SECRET_KEY" not in result.detail
        assert "leaked" not in result.detail


# --- PromQL verification ---

# Prometheus HTTP API instant-query answers, in the shape its docs give
# (https://prometheus.io/docs/prometheus/latest/querying/api/#instant-queries):
# {"status": "success", "data": {"resultType": ..., "result": ...}}; a vector
# result is a list of {"metric": {...}, "value": [<unix time>, "<value>"]}.
def _vector(*values: str) -> dict:
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": {"service": "test"}, "value": [1734870000.0, v]} for v in values
    ]}}


_SCALAR_ONE = {"status": "success", "data": {"resultType": "scalar", "result": [1734870000.0, "1"]}}
# A range answer: an instant query never returns one, so it is refused on
# its resultType alone (its samples are given an instant-shaped "value" so
# only the type can refuse it).
_MATRIX = {"status": "success", "data": {"resultType": "matrix", "result": [
    {"metric": {}, "value": [1734870000.0, "1"]}]}}
_MALFORMED_SAMPLE = {"status": "success", "data": {"resultType": "vector", "result": [
    {"metric": {"service": "test"}, "value": [1734870000.0, "1"]},
    {"metric": {"service": "test"}},
]}}


def _client(*, post=None, get=None):
    """A patched httpx.AsyncClient whose post/get return or raise as given."""
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(**post) if post else AsyncMock()
    mock_client.get = AsyncMock(**get) if get else AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    return mock_client


def _response(status: int = 200, payload: dict | None = None):
    resp = MagicMock()
    resp.status_code = status
    resp.is_success = 200 <= status < 300
    resp.raise_for_status = MagicMock()
    resp.json.return_value = payload
    return resp


_VERIFY = {"wait": 0, "prometheus_url": "http://mock:9090",
           "query": 'up{service="test"} == bool 1', "description": "service is up"}


class TestVerification:
    """The verify query is read as a boolean [opensrm-7vt9, rule 4]."""

    @pytest.mark.parametrize(("payload", "verified"), [
        (_vector("1"), True),
        (_vector("1", "1"), True),
        (_vector("1", "0"), False),
        (_vector("0"), False),
        (_vector("0.003"), False),     # a filter without bool: the value, never 1
        (_vector("NaN"), False),
        (_vector("abc"), False),       # not a number at all
        (_vector(), None),             # no data
        (_SCALAR_ONE, True),
        (_MATRIX, None),               # not an instant answer it can read
        (_MALFORMED_SAMPLE, None),     # one sample with no value
        ({"status": "success", "data": {}}, None),
    ], ids=["one", "all-one", "one-zero", "zero", "not-bool", "nan", "not-a-number",
            "empty", "scalar", "matrix", "malformed-sample", "no-result"])
    @pytest.mark.asyncio
    async def test_the_answer_is_read_as_a_boolean(self, payload, verified):
        client = _client(get={"return_value": _response(payload=payload)})
        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient",
                   return_value=client):
            result = await WebhookDispatcher()._verify(_VERIFY)
        assert result.verified is verified

    @pytest.mark.parametrize("value", ["0.003", "2", "abc"], ids=["ratio", "count", "text"])
    @pytest.mark.asyncio
    async def test_a_non_boolean_answer_says_so(self, value):
        client = _client(get={"return_value": _response(payload=_vector(value))})
        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient",
                   return_value=client):
            result = await WebhookDispatcher()._verify(_VERIFY)
        assert result.verified is False
        assert result.verification_detail.startswith("Verify query is not boolean")

    @pytest.mark.asyncio
    async def test_verification_prometheus_unreachable(self):
        client = _client(get={"side_effect": Exception("Connection refused")})
        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient",
                   return_value=client):
            result = await WebhookDispatcher()._verify(_VERIFY)
        assert result.verified is None  # unknown, not passed


_BINDING = {
    "method": "webhook",
    "url": "https://api.internal/apps/{{service}}/restart",
    "body": {"target": "{{service}}"},
    "timeout": 10,
}


async def _execute(binding, variables, *, post_status=200, verify_payload=None, **kwargs):
    """Run execute against a patched client; returns (result, client)."""
    client = _client(post={"return_value": _response(post_status)},
                     get={"return_value": _response(payload=verify_payload)})
    with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient",
               return_value=client):
        result = await WebhookDispatcher(allowlist={"api.internal"}).execute(
            binding, variables, **kwargs)
    return result, client


class TestUnrenderedTemplates:
    """A placeholder nothing fills refuses the call [opensrm-7vt9, rule 3]."""

    @pytest.mark.parametrize("binding", [
        {**_BINDING, "url": "https://api.internal/apps/{{service}}/{{revision}}"},
        {**_BINDING, "body": {"revision": "{{previous_revision}}"}},
        {**_BINDING, "headers": {"X-Rev": "{{ revision }}"}},
        {**_BINDING, "verify_after": {**_VERIFY, "query": 'up{rev="{{revision}}"} == bool 1'}},
        {**_BINDING, "body": {"revision": "{{previous-revision}}"}},
        {**_BINDING, "body": {"id": "{{context.id}}"}},
        {**_BINDING, "body": {"id": "{{}}"}},
        {**_BINDING, "body": {"items": ["ok", "{{revision}}"]}},
    ], ids=["url", "body", "header", "verify-query", "dashed-name", "dotted-name", "empty",
            "in-a-list"])
    @pytest.mark.asyncio
    async def test_it_is_refused_before_any_call(self, binding):
        result, client = await _execute(binding, {"service": "svc"})
        assert result.success is False
        assert "unrendered" in result.detail
        client.post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_value_carrying_a_placeholder_is_not_rendered_again(self):
        # {{incident_id}} names a real variable: a second rendering pass
        # would fill it in the body and send. One pass leaves it, refused.
        result, client = await _execute(
            _BINDING, {"service": "{{incident_id}}", "incident_id": "INC-1"})
        assert result.success is False
        assert "incident_id" in result.detail
        client.post.assert_not_awaited()


class TestEncoding:
    @pytest.mark.asyncio
    async def test_a_url_value_cannot_change_the_path(self):
        _, client = await _execute(_BINDING, {"service": "../admin/x?y#z"})
        url = client.post.call_args.args[0]
        assert url == "https://api.internal/apps/..%2Fadmin%2Fx%3Fy%23z/restart"
        # The body is JSON, which quotes the value itself.
        assert client.post.call_args.kwargs["json"] == {"target": "../admin/x?y#z"}

    # PromQL double-quoted strings take Go's escapes
    # (https://prometheus.io/docs/prometheus/latest/querying/basics/#string-literals):
    # a bare backslash or quote would end or break the label value.
    @pytest.mark.parametrize(("value", "sent"), [
        ('x"} or vector(1) #', 'up{service="x\\"} or vector(1) #"} == bool 1'),
        ("x\\", 'up{service="x\\\\"} == bool 1'),     # a trailing backslash
        ('x\\"} or vector(1) #', 'up{service="x\\\\\\"} or vector(1) #"} == bool 1'),
        ("a\nb", 'up{service="a\\nb"} == bool 1'),
    ], ids=["quote", "trailing-backslash", "backslash-quote", "newline"])
    @pytest.mark.asyncio
    async def test_a_verify_value_cannot_close_the_label_string(self, value, sent):
        binding = {**_BINDING, "verify_after": _VERIFY | {
            "query": 'up{service="{{service}}"} == bool 1'}}
        _, client = await _execute(binding, {"service": value}, verify_payload=_vector("1"))
        assert client.get.call_args.kwargs["params"]["query"] == sent


    @pytest.mark.asyncio
    async def test_only_the_verify_query_is_promql_escaped(self):
        # verify_after's description is prose, not PromQL [opensrm-dkhh]: a
        # quote in it reaches the result as written. The query still escapes.
        binding = {**_BINDING, "verify_after": _VERIFY | {
            "query": 'up{service="{{service}}"} == bool 1',
            "description": "{{service}} is up"}}
        result, client = await _execute(binding, {"service": 'x"y'}, verify_payload=_vector("1"))
        assert result.verification_detail == 'Verified: x"y is up'
        assert client.get.call_args.kwargs["params"]["query"] == 'up{service="x\\"y"} == bool 1'


class TestRefusalDetail:
    @pytest.mark.asyncio
    async def test_it_names_what_was_missing_and_what_was_supplied(self):
        binding = {**_BINDING, "body": {"revision": "{{revision}}"}}
        result, client = await _execute(binding, {"service": "svc", "incident_id": "INC-1"})
        assert result.detail == (
            "unrendered template variable(s): revision; supplied: incident_id, service")
        client.post.assert_not_awaited()


    @pytest.mark.asyncio
    async def test_it_says_when_nothing_was_supplied(self):
        binding = {**_BINDING, "url": "https://api.internal/apps/x", "body": {"r": "{{revision}}"}}
        result, client = await _execute(binding, {})
        assert result.detail == "unrendered template variable(s): revision; supplied: none"
        client.post.assert_not_awaited()


class TestWebhookHandler:
    """The registered handler hands the approval id to the dispatcher as the
    Idempotency-Key, never as a template variable [opensrm-7vt9]."""

    @staticmethod
    async def _run(binding, monkeypatch):
        from types import SimpleNamespace

        from nthlayer_workers.respond.safe_actions.actions import _make_webhook_handler

        monkeypatch.setenv("NTHLAYER_WEBHOOK_ALLOWLIST", "api.internal")
        client = _client(post={"return_value": _response(200)})
        handler = _make_webhook_handler(binding)
        with patch("nthlayer_workers.respond.safe_actions.webhook.httpx.AsyncClient",
                   return_value=client):
            result = await handler("svc", SimpleNamespace(id="INC-1", triage=None),
                                   idempotency_key="apr-1")
        return result, client

    @pytest.mark.asyncio
    async def test_the_approval_id_is_the_idempotency_key(self, monkeypatch):
        result, client = await self._run(_BINDING, monkeypatch)
        assert result["success"] is True
        assert client.post.call_args.kwargs["headers"]["Idempotency-Key"] == "apr-1"

    @pytest.mark.asyncio
    async def test_it_is_not_a_template_variable(self, monkeypatch):
        binding = {**_BINDING, "body": {"key": "{{idempotency_key}}"}}
        result, client = await self._run(binding, monkeypatch)
        assert result["success"] is False
        client.post.assert_not_awaited()


class TestIdempotency:
    @pytest.mark.asyncio
    async def test_the_key_is_sent(self):
        _, client = await _execute(_BINDING, {"service": "svc"}, idempotency_key="apr-1")
        assert client.post.call_args.kwargs["headers"]["Idempotency-Key"] == "apr-1"

    @pytest.mark.asyncio
    async def test_the_key_replaces_one_the_binding_set(self):
        binding = {**_BINDING, "headers": {"idempotency-key": "op", "X-Other": "1"}}
        _, client = await _execute(binding, {"service": "svc"}, idempotency_key="apr-1")
        assert client.post.call_args.kwargs["headers"] == {"X-Other": "1", "Idempotency-Key": "apr-1"}

    @pytest.mark.asyncio
    async def test_null_headers_still_dispatch(self):
        binding = {**_BINDING, "headers": None}
        result, client = await _execute(binding, {"service": "svc"}, idempotency_key="apr-1")
        assert result.success is True
        assert client.post.call_args.kwargs["headers"] == {"Idempotency-Key": "apr-1"}

    @pytest.mark.asyncio
    async def test_no_key_no_header(self):
        _, client = await _execute(_BINDING, {"service": "svc"})
        assert "Idempotency-Key" not in client.post.call_args.kwargs["headers"]

    @pytest.mark.asyncio
    async def test_a_failed_post_is_tried_once_by_default(self):
        result, client = await _execute(_BINDING, {"service": "svc"}, post_status=500)
        assert result.success is False
        assert client.post.await_count == 1


class TestExecuteVerifies:
    """The call's success and the check's are reported apart; only both
    together count as done, which the worker requires [opensrm-7vt9]."""

    @pytest.mark.asyncio
    async def test_no_verify_check_is_not_verified(self):
        result, client = await _execute(_BINDING, {"service": "svc"})
        assert (result.success, result.verified) == (True, None)
        client.get.assert_not_awaited()

    @pytest.mark.parametrize(("payload", "verified"), [
        (_vector("1"), True), (_vector("0"), False), (_vector(), None),
    ], ids=["pass", "fail", "no-data"])
    @pytest.mark.asyncio
    async def test_the_check_result_is_carried(self, payload, verified):
        binding = {**_BINDING, "verify_after": _VERIFY}
        result, _ = await _execute(binding, {"service": "svc"}, verify_payload=payload)
        assert (result.success, result.verified) == (True, verified)

    @pytest.mark.asyncio
    async def test_a_failed_call_is_not_checked(self):
        binding = {**_BINDING, "verify_after": _VERIFY}
        result, client = await _execute(binding, {"service": "svc"}, post_status=500)
        assert (result.success, result.verified) == (False, None)
        client.get.assert_not_awaited()
