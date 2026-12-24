"""Webhook dispatcher for safe action execution bindings.

Resolves ``${ENV_VAR}`` secrets in the operator-supplied binding config,
then renders ``{{variable}}`` placeholders with incident-supplied
variables, then dispatches an HTTP call to an allowlisted host
(opensrm-9uow.2), then verifies the result via PromQL.

Per the actuation decision (``nthlayer/docs/superpowers/decisions/
actuation-authority.md``, rules 2-5, opensrm-7vt9): a binding with any
``{{variable}}`` left unrendered is refused before the call; a value
rendered into the URL is percent-encoded and one rendered into the verify
query is escaped as a PromQL string; every call sends ``Idempotency-Key``
when the caller gives one; and the verify query is read as a boolean.
``ExecutionResult.success`` says only that the call succeeded: whether the
action WORKED is ``verified``, which the caller must require.

Order is load-bearing: secrets are resolved BEFORE template rendering
so that an incident-supplied variable value of ``${ANYTHING}`` is left
as a literal in the rendered output rather than re-resolved as a
secret reference.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

import httpx

logger = logging.getLogger(__name__)

# Pattern matching a residual ``${VAR}`` reference. Used both to detect
# pre-render injection attempts and to scrub secrets from response text.
_SECRET_REF_PATTERN = re.compile(r"\$\{(\w+)\}")

# Env var listing comma-separated allowed webhook hosts (host or host:port).
# When unset, all webhook calls fail closed unless an allowlist is passed
# explicitly to ``WebhookDispatcher``.
_ALLOWLIST_ENV = "NTHLAYER_WEBHOOK_ALLOWLIST"

# A ``{{variable}}`` placeholder, with or without inner spaces.
_TEMPLATE_PATTERN = re.compile(r"\{\{\s*(\w+)\s*\}\}")
# Anything that looks like a placeholder, whatever its name: what the
# refusal scans for, so a mistyped one (``{{previous-revision}}``,
# ``{{context.id}}``) is refused, not sent literally.
_ANY_PLACEHOLDER = re.compile(r"\{\{([^{}]*)\}\}")


@dataclass
class ExecutionResult:
    """Result of a safe action execution.

    ``success`` is the call's own result. ``verified`` is the verify
    check's: True only when it ran and passed; False when it ran and
    failed; None when there is no check, it could not run, or it returned
    no data. An action worked only when both are True.
    """

    success: bool
    status_code: int | None = None
    detail: str = ""
    verified: bool | None = None
    verification_detail: str | None = None


def escape_promql_string(value: str) -> str:
    """Escape a value for use inside a double-quoted PromQL string
    (a label matcher's value), so it cannot close the string."""
    return (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    )


def url_component(value: str) -> str:
    """Percent-encode a value for one URL component (a path segment or a
    query value): ``/``, ``?``, ``#`` and ``..`` cannot change the path."""
    return quote(value, safe="")


def render_binding_templates(
    obj: Any, variables: dict[str, str], encode: Callable[[str], str] | None = None,
) -> Any:
    """Recursively render {{variable}} placeholders in strings.

    One pass, so a value that itself contains ``{{...}}`` is not rendered
    again. A placeholder with no variable is left as it is, for
    :func:`unrendered_variables` to find. ``encode`` is applied to each
    value as it is put in (URL encoding, PromQL escaping).
    """
    if isinstance(obj, str):
        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in variables:
                return match.group(0)
            value = str(variables[key])
            return encode(value) if encode else value
        return _TEMPLATE_PATTERN.sub(_replace, obj)
    if isinstance(obj, dict):
        return {k: render_binding_templates(v, variables, encode) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render_binding_templates(item, variables, encode) for item in obj]
    return obj


# The encoding each binding part takes, by its key path: a top-level key, or a
# key and one key inside it (two levels, no deeper). Only the verify query is
# PromQL: verify_after's description and prometheus_url are not, and are
# rendered as they are [opensrm-dkhh]. A part not listed takes none (the body
# is JSON, which quotes values itself).
_ENCODERS: dict[tuple[str] | tuple[str, str], Callable[[str], str]] = {
    ("url",): url_component,
    ("verify_after", "query"): escape_promql_string,
}


def _has_nested_encoder(key: str) -> bool:
    """True when _ENCODERS names a key inside the part ``key``."""
    return any(len(path) == 2 and path[0] == key for path in _ENCODERS)


def _render_part(key: str, value: Any, variables: dict[str, str]) -> Any:
    """Render one top-level binding part with the encodings _ENCODERS gives."""
    if isinstance(value, dict) and _has_nested_encoder(key):
        return {
            sub: render_binding_templates(sub_value, variables, _ENCODERS.get((key, sub)))
            for sub, sub_value in value.items()
        }
    return render_binding_templates(value, variables, _ENCODERS.get((key,)))


def unrendered_variables(obj: Any) -> set[str]:
    """Names of every ``{{...}}`` placeholder left in the structure, any
    name (not only one rendering could have filled)."""
    if isinstance(obj, str):
        return {name.strip() for name in _ANY_PLACEHOLDER.findall(obj)}
    if isinstance(obj, dict):
        return set().union(*(unrendered_variables(v) for v in obj.values()))
    if isinstance(obj, list):
        return set().union(*(unrendered_variables(item) for item in obj))
    return set()


def _sample_values(data: Any) -> list[str] | None:
    """The sample values of a Prometheus instant-query answer, or None when
    it is not a vector or scalar answer."""
    if not isinstance(data, dict):
        return None
    payload = data.get("data")
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    kind = payload.get("resultType")
    if kind == "scalar" and isinstance(result, list) and len(result) == 2:
        return [result[1]]
    if kind == "vector" and isinstance(result, list):
        values = []
        for sample in result:
            value = sample.get("value") if isinstance(sample, dict) else None
            if not isinstance(value, list) or len(value) != 2:
                return None
            values.append(value[1])
        return values
    return None


def resolve_secrets(obj: Any) -> Any:
    """Recursively resolve ${ENV_VAR} placeholders from os.environ.

    Raises ValueError if a referenced env var is not set.
    """
    if isinstance(obj, str):
        def _replace(match):
            var_name = match.group(1)
            value = os.environ.get(var_name)
            if value is None:
                raise ValueError(
                    f"Secret ${{{var_name}}} not set. "
                    f"Set the {var_name} environment variable."
                )
            return value
        return re.sub(r'\$\{(\w+)\}', _replace, obj)
    if isinstance(obj, dict):
        return {k: resolve_secrets(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [resolve_secrets(item) for item in obj]
    return obj


def _parse_allowlist(raw: str | None) -> set[str]:
    """Parse a comma-separated allowlist string into a set of host[:port]."""
    if not raw:
        return set()
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _host_is_allowlisted(url: str, allowlist: set[str]) -> bool:
    """Return True iff the URL's host[:port] is in ``allowlist``."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname:
        return False
    candidate = parsed.hostname.lower()
    if parsed.port is not None:
        candidate_with_port = f"{candidate}:{parsed.port}"
        return candidate in allowlist or candidate_with_port in allowlist
    return candidate in allowlist


def _has_unresolved_secret_ref(value: Any) -> bool:
    """Return True if any string in the structure contains ``${VAR}``."""
    if isinstance(value, str):
        return bool(_SECRET_REF_PATTERN.search(value))
    if isinstance(value, dict):
        return any(_has_unresolved_secret_ref(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_unresolved_secret_ref(item) for item in value)
    return False


class WebhookDispatcher:
    """Execute safe action bindings via HTTP webhooks (opensrm-9uow.2).

    Hardening:

    - URLs are checked against an allowlist of host[:port] entries; any
      URL whose host is not allowlisted is rejected before the network
      call. Default allowlist is empty (fail-closed); operators
      configure via ``NTHLAYER_WEBHOOK_ALLOWLIST`` env var or by
      passing ``allowlist=`` to the constructor.
    - Variables (incident-supplied) are validated to contain no
      ``${VAR}`` references before substitution. Secrets are resolved
      from the binding config (operator-supplied) BEFORE template
      rendering so an incident value cannot inject a secret reference.
    - Response bodies never appear in the result; the ``detail`` field
      carries only a generic success/failure message and HTTP status
      code, to keep webhook server output (which may echo request data
      including resolved secrets) out of downstream verdict metadata.
    """

    def __init__(self, allowlist: set[str] | None = None) -> None:
        if allowlist is None:
            allowlist = _parse_allowlist(os.environ.get(_ALLOWLIST_ENV))
        self._allowlist = allowlist

    async def execute(
        self, binding: dict | str, variables: dict[str, str],
        *, idempotency_key: str | None = None,
    ) -> ExecutionResult:
        """Render templates, resolve secrets, dispatch, then verify.

        See class docstring for the secret-vs-template ordering and the
        allowlist contract. ``idempotency_key`` is sent as the
        ``Idempotency-Key`` header (the approval id, so a retried or
        repeated call names the one approval it carries out).
        """
        if binding == "stub" or not binding:
            target = variables.get("service", variables.get("target", "unknown"))
            return ExecutionResult(
                success=True,
                detail=f"Stub execution for {target} (no binding configured).",
            )

        # Reject incident-supplied variables that look like secret references.
        # Variables flow into URLs and bodies via render_binding_templates,
        # and a value like ``${SOME_KEY}`` would then be visually
        # indistinguishable from a legitimate operator-supplied secret
        # reference if the order were reversed.
        for key, value in variables.items():
            if isinstance(value, str) and _SECRET_REF_PATTERN.search(value):
                return ExecutionResult(
                    success=False,
                    detail=f"variable {key!r} contains a forbidden ${{...}} reference",
                )

        # Resolve secrets in the operator-controlled binding FIRST.
        try:
            resolved = resolve_secrets(binding)
        except ValueError as exc:
            return ExecutionResult(success=False, detail=str(exc))

        # Render incident-supplied variables, each part with the encoding
        # its context needs. Any residual ``${...}`` in the output is left
        # as a literal — never re-resolved.
        rendered = {
            key: _render_part(key, value, variables) for key, value in resolved.items()
        }

        # A placeholder nothing filled (a missing variable, or a misspelt
        # one) would be sent literally: refuse the call instead.
        missing = unrendered_variables(rendered)
        if missing:
            return ExecutionResult(
                success=False,
                detail=(
                    f"unrendered template variable(s): {', '.join(sorted(missing))}; "
                    f"supplied: {', '.join(sorted(variables)) or 'none'}"
                ),
            )

        url = rendered.get("url", "")
        if not _host_is_allowlisted(url, self._allowlist):
            return ExecutionResult(
                success=False,
                detail=(
                    "webhook host not allowlisted (configure "
                    f"{_ALLOWLIST_ENV} env var)"
                ),
            )

        headers = dict(rendered.get("headers") or {})
        if idempotency_key:
            # Ours replaces any the binding set, whatever its case: two
            # would reach the receiver as one combined value.
            headers = {k: v for k, v in headers.items() if k.lower() != "idempotency-key"}
            headers["Idempotency-Key"] = idempotency_key
        body = rendered.get("body")
        timeout = int(rendered.get("timeout", 30))
        retry_config = rendered.get("retry", {})
        verify_config = rendered.get("verify_after")

        result = await self._call_webhook(url, headers, body, timeout, retry_config)

        if not result.success:
            return result
        if not verify_config:
            result.verification_detail = "no verify_after check configured"
            return result
        verification = await self._verify(verify_config)
        result.verified = verification.verified
        result.verification_detail = verification.verification_detail
        return result

    async def _call_webhook(
        self, url, headers, body, timeout, retry_config
    ) -> ExecutionResult:
        """Make HTTP POST with retry logic.

        ``retry.attempts`` defaults to 1: POST is not idempotent, so it is
        tried again only when the binding asks for it (and the endpoint
        honours ``Idempotency-Key``).

        Response bodies are NOT propagated into ``detail`` — a
        misconfigured echo-server-style webhook could otherwise reflect
        request data (including resolved secrets) back into downstream
        verdict metadata. ``detail`` carries only HTTP status code and
        attempt information.
        """
        attempts = retry_config.get("attempts", 1)
        backoff = retry_config.get("backoff", [1])
        last_error = ""
        last_status = None

        async with httpx.AsyncClient() as client:
            for attempt in range(attempts):
                try:
                    resp = await client.post(
                        url, headers=headers, json=body, timeout=timeout
                    )
                    last_status = resp.status_code
                    if resp.is_success:
                        return ExecutionResult(
                            success=True,
                            status_code=resp.status_code,
                            detail=f"webhook returned {resp.status_code}",
                        )
                    resp.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    last_error = f"HTTP {exc.response.status_code}"
                    last_status = exc.response.status_code
                except httpx.TimeoutException:
                    last_error = f"Timeout after {timeout}s"
                except Exception:
                    # Exception strings from httpx may include the URL or
                    # other request context. Use a generic message.
                    last_error = "webhook call failed"

                if attempt < attempts - 1:
                    delay = backoff[min(attempt, len(backoff) - 1)]
                    await asyncio.sleep(delay)

        return ExecutionResult(
            success=False, status_code=last_status, detail=last_error
        )

    async def _verify(self, verify_config) -> ExecutionResult:
        """Wait, query Prometheus, read the answer as a boolean.

        The query must answer 1 for pass and 0 for fail: a comparison with
        PromQL ``bool`` (``... < bool 0.01``), or a scalar. Every sample
        must be 1 to pass; any 0 fails; a value that is neither is not a
        boolean answer and fails too (a filter comparison without ``bool``
        returns the compared value, so it could never pass). No samples is
        no data. ``verify_config`` is already rendered.
        """
        wait = int(verify_config.get("wait", 30))
        query = verify_config.get("query", "")
        description = verify_config.get("description", "")
        prometheus_url = verify_config.get("prometheus_url") or os.environ.get(
            "PROMETHEUS_URL", "http://localhost:9090"
        )

        logger.info("Waiting %ds before verification: %s", wait, description)
        await asyncio.sleep(wait)

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{prometheus_url}/api/v1/query",
                    params={"query": query},
                    timeout=10.0,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning("Verification query failed: %s", exc)
            return ExecutionResult(
                success=True,
                verified=None,
                verification_detail=f"Verification unavailable: {exc}",
            )

        values = _sample_values(data)
        if values is None:
            return ExecutionResult(
                success=True, verified=None,
                verification_detail=f"Unreadable answer to the verify query: {description}",
            )
        if not values:
            return ExecutionResult(
                success=True, verified=None,
                verification_detail=f"No data for query: {description}",
            )
        try:
            numbers = [float(v) for v in values]
        except (TypeError, ValueError):
            numbers = None  # a sample that is not a number is not boolean
        if numbers is None or any(n not in (0.0, 1.0) for n in numbers):
            return ExecutionResult(
                success=True, verified=False,
                verification_detail=(
                    f"Verify query is not boolean (use a bool comparison): {description}"
                ),
            )
        verified = all(n == 1.0 for n in numbers)
        return ExecutionResult(
            success=True,
            verified=verified,
            verification_detail=(
                f"Verified: {description}" if verified
                else f"Verification failed: {description}"
            ),
        )
