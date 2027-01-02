"""Tests for NL summary generation — SnapshotSummary, sample selection, generation."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from nthlayer_common.llm import DEFAULT_MODEL, LLMError
from nthlayer_common.llm_structured import StructuredCallResult, StructuredCallUsage
from nthlayer_common.metrics import errors_total
from nthlayer_common.telemetry import capture_events
from pydantic import ValidationError
from structlog.testing import capture_logs

from nthlayer_workers.correlate import summary
from nthlayer_workers.correlate.summary import (
    SUMMARIES_AT_ONCE,
    SnapshotSummary,
    _select_sample_events,
    generate_summary,
)
from nthlayer_workers.correlate.types import EventType, SitRepEvent
from nthlayer_workers.llm_provider import provider_for_model


def _event(
    service: str = "fraud-detect",
    severity: float = 0.5,
    timestamp: str = "2026-04-24T12:00:00+00:00",
    event_id: str = "evt-1",
    source: str = "assessment:slo_status",
    event_type: EventType = EventType.ALERT,
) -> SitRepEvent:
    return SitRepEvent(
        id=event_id,
        timestamp=timestamp,
        source=source,
        type=event_type,
        service=service,
        environment="production",
        severity=severity,
        payload={},
    )


class TestSnapshotSummaryModel:
    def test_valid_summary(self):
        s = SnapshotSummary(summary="Service X saw 3 SLO breaches over 2 minutes.")
        assert len(s.summary) <= 500
        assert s.notable_omissions == []

    def test_max_length_enforced(self):
        with pytest.raises(ValidationError):
            SnapshotSummary(summary="x" * 501)

    def test_default_omissions(self):
        s = SnapshotSummary(summary="Brief.")
        assert s.notable_omissions == []

    def test_with_omissions(self):
        s = SnapshotSummary(
            summary="Brief.",
            notable_omissions=["no trace data", "only 1 service observed"],
        )
        assert len(s.notable_omissions) == 2

    def test_confidence_default_zero(self):
        s = SnapshotSummary(summary="Brief.")
        assert s.confidence == 0.0

    def test_confidence_in_range_accepted(self):
        SnapshotSummary(summary="x", confidence=0.0)
        SnapshotSummary(summary="x", confidence=0.5)
        SnapshotSummary(summary="x", confidence=1.0)

    def test_confidence_above_one_rejected(self):
        with pytest.raises(ValidationError):
            SnapshotSummary(summary="x", confidence=1.5)

    def test_confidence_negative_rejected(self):
        with pytest.raises(ValidationError):
            SnapshotSummary(summary="x", confidence=-0.1)


class TestSelectSampleEvents:
    def test_basic_selection(self):
        events = [
            _event(event_id="e1", timestamp="2026-04-24T12:00:00+00:00", severity=0.3),
            _event(event_id="e2", timestamp="2026-04-24T12:01:00+00:00", severity=0.9),
            _event(event_id="e3", timestamp="2026-04-24T12:02:00+00:00", severity=0.5),
        ]
        samples = _select_sample_events(events)
        # Should include first (e1), most severe (e2), most recent for fraud-detect (e3)
        assert len(samples) >= 2
        services = {s["service"] for s in samples}
        assert "fraud-detect" in services

    def test_deduplicates(self):
        """Same event is first and most severe — appears once."""
        events = [
            _event(event_id="e1", timestamp="2026-04-24T12:00:00+00:00", severity=0.9),
            _event(event_id="e2", timestamp="2026-04-24T12:01:00+00:00", severity=0.5),
        ]
        samples = _select_sample_events(events)
        # e1 is both first and most severe — should appear once
        assert len(samples) == 2  # e1 + e2 (most recent for service)

    def test_caps_at_max(self):
        events = [
            _event(event_id=f"e{i}", service=f"svc-{i}", timestamp=f"2026-04-24T12:{i:02d}:00+00:00")
            for i in range(20)
        ]
        samples = _select_sample_events(events, max_samples=5)
        assert len(samples) <= 5

    def test_empty_events(self):
        assert _select_sample_events([]) == []

    def test_multiple_services(self):
        events = [
            _event(event_id="e1", service="svc-a", timestamp="2026-04-24T12:00:00+00:00"),
            _event(event_id="e2", service="svc-b", timestamp="2026-04-24T12:01:00+00:00"),
            _event(event_id="e3", service="svc-a", timestamp="2026-04-24T12:02:00+00:00"),
        ]
        samples = _select_sample_events(events)
        services = {s["service"] for s in samples}
        assert "svc-a" in services
        assert "svc-b" in services


def _answer(summary: SnapshotSummary, tokens: tuple[int, int] = (0, 0)) -> StructuredCallResult:
    """What the model call returns: the summary and the tokens it cost."""
    return StructuredCallResult(
        data=summary, usage=StructuredCallUsage(input_tokens=tokens[0], output_tokens=tokens[1]))


class TestGenerateSummary:
    @patch("nthlayer_workers.correlate.summary.structured_call_with_usage")
    async def test_success(self, mock_call):
        mock_call.return_value = _answer(SnapshotSummary(
            summary="fraud-detect experienced 3 SLO breaches over 2 minutes.",
            notable_omissions=["no trace data available"],
            confidence=0.7,
        ))

        snapshot_data = {
            "domain": {"service": "fraud-detect", "environment": "production"},
            "window": {"duration_seconds": 120, "close_reason": "gap"},
            "event_count": 3,
            "event_types": {"alert": 2, "quality_score": 1},
            "peak_severity": 0.9,
            "affected_services": ["fraud-detect"],
        }
        events = [_event()]

        result = await generate_summary(snapshot_data, events)
        assert result is not None
        assert "fraud-detect" in result["summary"]
        assert "no trace data" in result["notable_omissions"][0]
        assert result["confidence"] == 0.7
        assert 0.0 <= result["confidence"] <= 1.0

    @patch("nthlayer_workers.correlate.summary.structured_call_with_usage")
    async def test_timeout_returns_none(self, mock_call):
        """LLM hangs → returns None within timeout, no crash."""
        import time

        # Blocks the executor thread; asyncio.wait_for cancels the coroutine
        mock_call.side_effect = lambda *a, **k: time.sleep(10)

        snapshot_data = {
            "domain": {"service": "svc", "environment": "production"},
            "window": {"duration_seconds": 60, "close_reason": "gap"},
            "event_count": 1,
            "event_types": {},
            "peak_severity": 0.5,
            "affected_services": ["svc"],
        }

        # Use a shorter timeout for the test
        from nthlayer_workers.correlate import summary
        original_timeout = summary.SUMMARY_TIMEOUT
        summary.SUMMARY_TIMEOUT = 0.1
        try:
            result = await generate_summary(snapshot_data, [_event()])
            assert result is None
        finally:
            summary.SUMMARY_TIMEOUT = original_timeout

    @patch("nthlayer_workers.correlate.summary.structured_call_with_usage")
    async def test_llm_unavailable_returns_none(self, mock_call):
        from nthlayer_common.llm import LLMError
        mock_call.side_effect = LLMError("no API key", provider="anthropic", model="claude")

        result = await generate_summary(
            {"domain": {"service": "svc"}, "window": {}, "event_count": 0,
             "event_types": {}, "peak_severity": 0, "affected_services": []},
            [],
        )
        assert result is None

    @patch("nthlayer_workers.correlate.summary.structured_call_with_usage")
    async def test_validation_error_returns_none(self, mock_call):
        mock_call.side_effect = Exception("ValidationError: summary too long")

        result = await generate_summary(
            {"domain": {"service": "svc"}, "window": {}, "event_count": 0,
             "event_types": {}, "peak_severity": 0, "affected_services": []},
            [],
        )
        assert result is None


def test_failure_telemetry_derives_the_provider_from_the_model():
    """A bare Claude model is reported as anthropic, not "unknown" (opensrm-ju8r J4)."""
    from unittest.mock import patch

    from nthlayer_workers.correlate.summary import _record_failure

    with patch("nthlayer_common.telemetry.emit_llm_event") as emit:
        _record_failure(RuntimeError("boom"), "checkout", model="claude-sonnet-5")

    emit.assert_called_once()
    assert emit.call_args.kwargs["provider"] == "anthropic"


def test_failure_telemetry_without_a_model_reports_the_default_model():
    """correlate's worker passes no model; the call used common's DEFAULT_MODEL."""
    from unittest.mock import patch

    from nthlayer_common.llm import DEFAULT_MODEL

    from nthlayer_workers.correlate.summary import _record_failure
    from nthlayer_workers.llm_provider import provider_for_model

    with patch("nthlayer_common.telemetry.emit_llm_event") as emit:
        _record_failure(RuntimeError("boom"), "checkout")

    kwargs = emit.call_args.kwargs
    assert kwargs["model"] == DEFAULT_MODEL
    assert kwargs["provider"] == provider_for_model(DEFAULT_MODEL)
    assert kwargs["provider"] != "unknown"


async def test_a_burst_of_summaries_does_not_queue_for_the_default_threads(monkeypatch):
    """Python's default pool has cpu + 4 threads, and a summary's time limit
    runs while it waits for one [opensrm-xko6]."""
    # A host with many CPUs would hide the queue.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
    # An earlier round's calls, past their time limit and still running.
    # On a pool of the same size that no other test has used.
    threads = ThreadPoolExecutor(summary._threads._max_workers)
    monkeypatch.setattr(summary, "_threads", threads)
    overrun = threading.Event()
    for _ in range(SUMMARIES_AT_ONCE):
        threads.submit(overrun.wait, 10)
    together = threading.Barrier(SUMMARIES_AT_ONCE, timeout=5)

    def call(**_):
        together.wait()  # returns only when they all run at the same time
        return _answer(SnapshotSummary(summary="s"))

    monkeypatch.setattr("nthlayer_workers.correlate.summary.structured_call_with_usage", call)
    try:
        results = await asyncio.gather(*(
            generate_summary({"domain": {}}, [_event()]) for _ in range(SUMMARIES_AT_ONCE)))
    finally:
        overrun.set()
    assert all(r is not None for r in results)


async def test_the_model_call_sees_the_caller_s_context(monkeypatch):
    # As asyncio.to_thread gave it: log fields and traces are bound there.
    bound = contextvars.ContextVar("bound", default="unset")
    bound.set("cycle-7")
    monkeypatch.setattr("nthlayer_workers.correlate.summary.structured_call_with_usage",
                        lambda **_: _answer(SnapshotSummary(summary=bound.get())))
    result = await generate_summary({"domain": {}}, [_event()])
    assert result["summary"] == "cycle-7"


# serve passes no model, so the default is the case that runs.
_MODELS = pytest.mark.parametrize(("model", "reported", "provider"), [
    ("claude-sonnet-5", "claude-sonnet-5", "anthropic"),
    ("openai/gpt-4o", "openai/gpt-4o", "openai"),
    (None, DEFAULT_MODEL, provider_for_model(DEFAULT_MODEL)),
], ids=["bare", "prefixed", "the default"])


@_MODELS
async def test_a_summary_reports_the_tokens_it_cost(monkeypatch, model, reported, provider):
    """One event a call, as respond's agents send [opensrm-8o6.8]."""
    monkeypatch.setattr("nthlayer_workers.correlate.summary.structured_call_with_usage",
                        lambda **_: _answer(SnapshotSummary(summary="s"), tokens=(812, 64)))
    with patch("nthlayer_common.telemetry.emit_llm_event") as emit:
        assert await generate_summary({"domain": {}}, [_event()], model=model) is not None
    assert [c.kwargs for c in emit.call_args_list] == [{
        "model": reported, "provider": provider, "caller": "correlate.generate_summary",
        "input_tokens": 812, "output_tokens": 64, "success": True}]


async def test_what_the_model_is_asked(monkeypatch):
    asked = []

    def call(*args, **kwargs):
        asked.append((args, kwargs))
        return _answer(SnapshotSummary(summary="s"))

    monkeypatch.setattr("nthlayer_workers.correlate.summary.structured_call_with_usage", call)
    data = {"domain": {"service": "checkout"}}
    await generate_summary(data, [_event()], model="openai/gpt-4o")
    await generate_summary(data, [_event()])
    same = {"system": summary.SYSTEM_PROMPT, "user": summary._build_user_prompt(data, [_event()]),
            "response_model": SnapshotSummary, "timeout": summary.SUMMARY_TIMEOUT, "max_retries": 1}
    assert asked == [((), {**same, "model": "openai/gpt-4o"}), ((), {**same, "model": None})]


async def test_the_real_call_takes_these_arguments_and_reports_no_tokens_as_zero(monkeypatch):
    """nthlayer-common's own function, answering from its stub, and its own
    event: every other test here replaces them."""
    monkeypatch.setenv("NTHLAYER_LLM_STUB", "canned")
    with capture_events() as cap:
        result = await generate_summary({"domain": {}}, [_event()])
    assert set(result) == {"summary", "notable_omissions", "confidence"} and result["summary"]
    [event] = cap.named("nthlayer.llm.call")
    assert event.attributes["gen_ai.request.model"] == DEFAULT_MODEL
    assert event.attributes["nthlayer.llm.caller"] == "correlate.generate_summary"
    assert event.attributes["gen_ai.usage.input_tokens"] == 0
    assert event.attributes["gen_ai.usage.output_tokens"] == 0


def _failures() -> float:
    """Every summary failure counted so far, whatever its reason."""
    return sum(s.value for m in errors_total.collect() for s in m.samples
               if s.name.endswith("_total") and s.labels["component"] == "correlate"
               and s.labels["error_type"].startswith("summary_"))


@_MODELS
@pytest.mark.parametrize(("ending", "error"), [
    ("fails", "[anthropic/claude-sonnet-5] no API key"),   # all the real function raises
    ("raises", "boom"), ("times out", ""), ("is cancelled", "cancelled")])
async def test_a_call_with_no_summary_reports_itself_once(
        monkeypatch, ending, error, model, reported, provider):
    """However the call ends, one event [opensrm-8o6.8]. A lost lease or a
    shutdown cancels the cycle while the call goes on in its thread and may be
    billed: that is reported, but it is not a failure of the summary."""
    loop, started, finish = asyncio.get_running_loop(), asyncio.Event(), threading.Event()

    def call(**_):
        if ending == "fails":
            raise LLMError("no API key", provider="anthropic", model="claude-sonnet-5")
        if ending == "raises":
            raise RuntimeError("boom")
        loop.call_soon_threadsafe(started.set)
        finish.wait(10)
        return _answer(SnapshotSummary(summary="s"))

    monkeypatch.setattr("nthlayer_workers.correlate.summary.structured_call_with_usage", call)
    if ending == "times out":
        monkeypatch.setattr(summary, "SUMMARY_TIMEOUT", -0.9)  # waits SUMMARY_TIMEOUT + 1
    before = _failures()
    with patch("nthlayer_common.telemetry.emit_llm_event") as emit, capture_logs() as logs:
        task = asyncio.create_task(generate_summary({"domain": {}}, [_event()], model=model))
        try:
            if ending == "is cancelled":
                await asyncio.wait_for(started.wait(), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert await asyncio.wait_for(task, 5) is None
        finally:
            finish.set()
    assert [c.kwargs for c in emit.call_args_list] == [{
        "model": reported, "provider": provider,
        "caller": "correlate.generate_summary", "success": False, "error": error}]
    failed = 0 if ending == "is cancelled" else 1
    assert [e["event"] for e in logs] == ["correlate_summary_failed"] * failed
    assert _failures() - before == failed


async def test_a_summary_is_kept_when_its_event_cannot_be_sent(monkeypatch):
    monkeypatch.setattr("nthlayer_workers.correlate.summary.structured_call_with_usage",
                        lambda **_: _answer(SnapshotSummary(summary="s", confidence=0.5)))
    with patch("nthlayer_common.telemetry.emit_llm_event", side_effect=RuntimeError("no exporter")):
        result = await generate_summary({"domain": {}}, [_event()])
    assert result == {"summary": "s", "notable_omissions": [], "confidence": 0.5}
