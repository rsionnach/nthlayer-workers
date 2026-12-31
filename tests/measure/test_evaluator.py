"""Tests for ModelEvaluator — prompt construction + structured evaluation."""

from unittest.mock import patch

import pytest
from pydantic import ValidationError

from nthlayer_workers.measure.pipeline.evaluator import (
    DimensionScore,
    EvaluationResult,
    ModelEvaluator,
    _compute_cost,
    _to_quality_score,
)
from nthlayer_workers.measure.types import AgentOutput


@pytest.fixture
def evaluator():
    return ModelEvaluator(model="test-model", max_tokens=2048, timeout=30.0)


@pytest.fixture
def sample_output():
    return AgentOutput(
        agent_name="agent-a",
        task_id="task-1",
        output_content="def hello(): return 'world'",
        output_type="code",
    )


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class TestPydanticModels:
    def test_evaluation_result_valid(self):
        result = EvaluationResult(
            dimensions={"correctness": DimensionScore(score=0.9, reasoning="Good")},
            confidence=0.85,
        )
        assert result.dimensions["correctness"].score == 0.9
        assert result.confidence == 0.85

    def test_dimension_score_default_reasoning(self):
        ds = DimensionScore(score=0.5)
        assert ds.reasoning == ""

    def test_out_of_range_rejected(self):
        with pytest.raises(ValidationError):
            DimensionScore(score=1.5)

    def test_negative_score_rejected(self):
        with pytest.raises(ValidationError):
            DimensionScore(score=-0.1)


# ---------------------------------------------------------------------------
# Prompt construction (unchanged)
# ---------------------------------------------------------------------------


class TestBuildPrompt:
    def test_contains_dimensions(self, evaluator, sample_output):
        prompt = evaluator.build_prompt(sample_output, ["correctness", "style"])
        assert "correctness" in prompt
        assert "style" in prompt
        assert "agent-a" in prompt
        assert "task-1" in prompt
        assert "def hello()" in prompt

    def test_contains_response_format(self, evaluator, sample_output):
        prompt = evaluator.build_prompt(sample_output, ["correctness"])
        assert '"dimensions"' in prompt
        assert '"confidence"' in prompt
        assert "JSON" in prompt


# ---------------------------------------------------------------------------
# Cost computation
# ---------------------------------------------------------------------------


class TestComputeCost:
    # Dollars per million tokens: https://platform.claude.com/docs/en/about-claude/pricing,
    # read 2026-12-31.
    @pytest.mark.parametrize(
        ("model", "input_price", "output_price"),
        [("claude-sonnet-5", 2.0, 10.0), ("claude-haiku-5-5", 0.10, 0.50), ("claude-opus-5", 5.0, 25.0)],
    )
    @pytest.mark.parametrize("prefix", ["", "anthropic/"])
    def test_known_model(self, model, input_price, output_price, prefix):
        assert _compute_cost(prefix + model, 1_000, 0) == pytest.approx(input_price / 1000)
        assert _compute_cost(prefix + model, 0, 1_000) == pytest.approx(output_price / 1000)

    @pytest.mark.parametrize("model", ["openrouter/anthropic/claude-sonnet-5", "openai/claude-sonnet-5"])
    def test_another_provider_has_its_own_price(self, model):
        assert _compute_cost(model, 1000, 500) is None

    def test_a_long_haiku_prompt_has_no_known_cost(self):
        assert _compute_cost("claude-haiku-5-5", 100_000, 0) == pytest.approx(0.01)
        # Only the prompt counts towards the limit, not the answer.
        assert _compute_cost("claude-haiku-5-5", 100_000, 1_000) == pytest.approx(0.0105)
        assert _compute_cost("claude-haiku-5-5", 100_001, 0) is None
        assert _compute_cost("anthropic/claude-haiku-5-5", 100_001, 0) is None
        assert _compute_cost("claude-sonnet-5", 100_001, 0) is not None

    def test_unknown_model(self):
        assert _compute_cost("unknown-model", 1000, 500) is None


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------


class TestToQualityScore:
    def test_converts_correctly(self, sample_output):
        result = EvaluationResult(
            dimensions={
                "correctness": DimensionScore(score=0.9, reasoning="Good"),
                "style": DimensionScore(score=0.7),
            },
            confidence=0.85,
        )
        score = _to_quality_score(result, sample_output, "test-model")
        assert score.agent_name == "agent-a"
        assert score.task_id == "task-1"
        assert score.dimensions["correctness"] == pytest.approx(0.9)
        assert score.dimensions["style"] == pytest.approx(0.7)
        assert score.reasoning["correctness"] == "Good"
        assert "style" not in score.reasoning  # empty reasoning filtered
        assert score.confidence == pytest.approx(0.85)
        assert score.evaluator_model == "test-model"


# ---------------------------------------------------------------------------
# Evaluator integration
# ---------------------------------------------------------------------------


class TestEvaluate:
    @patch("nthlayer_workers.measure.pipeline.evaluator.load_prompt")
    @patch("nthlayer_workers.measure.pipeline.evaluator.structured_call_with_usage")
    async def test_evaluate_returns_quality_score(self, mock_call, mock_prompt, evaluator, sample_output):
        from unittest.mock import MagicMock

        from nthlayer_common.llm_structured import StructuredCallResult, StructuredCallUsage

        mock_spec = MagicMock()
        mock_spec.system = "evaluate this"
        mock_spec.user_template = "{agent_name} {task_id} {output_type} {output_content} {dimensions_block}"
        mock_prompt.return_value = mock_spec

        mock_call.return_value = StructuredCallResult(
            data=EvaluationResult(
                dimensions={"correctness": DimensionScore(score=0.9, reasoning="Good")},
                confidence=0.85,
            ),
            usage=StructuredCallUsage(input_tokens=100, output_tokens=50),
        )

        score = await evaluator.evaluate(sample_output, ["correctness"])
        assert score.agent_name == "agent-a"
        assert score.dimensions["correctness"] == pytest.approx(0.9)
        assert score.confidence == pytest.approx(0.85)

    @patch("nthlayer_workers.measure.pipeline.evaluator.load_prompt")
    @patch("nthlayer_workers.measure.pipeline.evaluator.structured_call_with_usage")
    async def test_evaluate_preserves_cost(self, mock_call, mock_prompt, sample_output):
        from unittest.mock import MagicMock

        from nthlayer_common.llm_structured import StructuredCallResult, StructuredCallUsage

        mock_spec = MagicMock()
        mock_spec.system = "eval"
        mock_spec.user_template = "{agent_name} {task_id} {output_type} {output_content} {dimensions_block}"
        mock_prompt.return_value = mock_spec

        evaluator = ModelEvaluator(model="anthropic/claude-sonnet-5")
        mock_call.return_value = StructuredCallResult(
            data=EvaluationResult(
                dimensions={"x": DimensionScore(score=0.5)},
                confidence=0.6,
            ),
            usage=StructuredCallUsage(input_tokens=1000, output_tokens=500),
        )

        score = await evaluator.evaluate(sample_output, ["x"])
        assert score.cost_usd == pytest.approx(0.007)
        sent = mock_call.call_args.kwargs
        assert (sent["model"], sent["max_tokens"], sent["timeout"]) == ("anthropic/claude-sonnet-5", 4096, 30)

    @patch("nthlayer_workers.measure.pipeline.evaluator.load_prompt")
    @patch("nthlayer_workers.measure.pipeline.evaluator.structured_call_with_usage")
    async def test_evaluate_with_model_override(self, mock_call, mock_prompt, evaluator, sample_output):
        from unittest.mock import MagicMock

        from nthlayer_common.llm_structured import StructuredCallResult, StructuredCallUsage

        mock_spec = MagicMock()
        mock_spec.system = "eval"
        mock_spec.user_template = "{agent_name} {task_id} {output_type} {output_content} {dimensions_block}"
        mock_prompt.return_value = mock_spec

        mock_call.return_value = StructuredCallResult(
            data=EvaluationResult(
                dimensions={"x": DimensionScore(score=0.5)},
                confidence=0.6,
            ),
            usage=StructuredCallUsage(input_tokens=100, output_tokens=50),
        )

        score = await evaluator.evaluate(sample_output, ["x"], model="anthropic/claude-haiku-5-5")
        assert score.evaluator_model == "anthropic/claude-haiku-5-5"
        assert mock_call.call_args.kwargs["model"] == "anthropic/claude-haiku-5-5"
        assert score.cost_usd == pytest.approx(0.000035)  # Haiku's price, not the evaluator's
