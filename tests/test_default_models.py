"""The models workers uses when nobody names one [opensrm-s6f4m]."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from nthlayer_common import BUILT_IN_MODEL

import nthlayer_workers
from nthlayer_workers.measure.config import TieringConfig
from nthlayer_workers.measure.pipeline.evaluator import _MODEL_PRICING, _compute_cost

SRC = Path(nthlayer_workers.__file__).parent

# Answer 400 to a forced tool, which is how structured calls are sent.
# https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools, read 2026-12-31.
REFUSES_A_FORCED_TOOL = {
    "claude-fable-5-1", "claude-fable-5-2", "claude-mythos-5-1", "claude-mythos-5-2",
    "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6",
}

_PRINT_DEFAULTS = """
import json, sys, pathlib
from nthlayer_workers.correlate import config as correlate
from nthlayer_workers.measure import config as measure
from nthlayer_workers.respond import config as respond
folder = pathlib.Path(sys.argv[1])
def file(name, text):
    path = folder / name
    path.write_text(text)
    return path
print(json.dumps({
    "correlate": correlate.load_config().model_name,
    "correlate, file without a model": correlate.load_config(str(file("c.yaml", "store: {path: x.db}"))).model_name,
    "measure": measure.MeasureConfig().evaluator.model,
    "measure, file without a model": measure.load_config(file("m.yaml", "evaluator: {max_tokens: 10}")).evaluator.model,
    "respond": respond.RespondConfig().model,
    "respond, file without a model": respond.load_config(str(file("r.yaml", "agents: {max_tokens: 10}"))).model,
    "respond, file with an empty model": respond.load_config(str(file("e.yaml", "agents: {model: }"))).model,
}))
"""


def _defaults_in_a_new_process(env_model: str | None, folder: Path) -> dict[str, str]:
    # Read at import, so each case needs a process of its own.
    env = {k: v for k, v in os.environ.items() if k != "NTHLAYER_MODEL"}
    if env_model is not None:
        env["NTHLAYER_MODEL"] = env_model
    done = subprocess.run(
        [sys.executable, "-c", _PRINT_DEFAULTS, str(folder)],
        env=env, capture_output=True, text=True, check=True,
    )
    return json.loads(done.stdout.splitlines()[-1])


@pytest.mark.parametrize(
    ("env_model", "expected"),
    [(None, BUILT_IN_MODEL), ("", BUILT_IN_MODEL), ("openai/gpt-4o", "openai/gpt-4o")],
    ids=["unset", "empty", "set"],
)
def test_every_module_uses_the_shared_default(env_model, expected, tmp_path):
    defaults = _defaults_in_a_new_process(env_model, tmp_path)
    assert len(defaults) == 7
    assert defaults == dict.fromkeys(defaults, expected)


def test_the_tiers():
    # Literals on purpose: changing one is a decision. Check that the new model
    # is not retired and takes a forced tool.
    assert TieringConfig().models == {
        "standard": "anthropic/claude-haiku-5-5",
        "deep": BUILT_IN_MODEL,
        "critical": "anthropic/claude-opus-5",
    }


@pytest.mark.parametrize("tier", ["standard", "deep", "critical"])
def test_a_tier_model_takes_a_structured_call_and_has_a_price(tier):
    model = TieringConfig().models[tier]
    provider, _, name = model.partition("/")
    assert provider == "anthropic"
    assert name not in REFUSES_A_FORCED_TOOL
    assert _compute_cost(model, 1000, 500) is not None


def test_no_other_model_is_named_in_the_source():
    named = {
        found for path in SRC.rglob("*") if path.suffix in {".py", ".yaml"}
        for found in re.findall(r"claude-[a-z]+-[0-9][0-9a-z-]*", path.read_text())
    }
    assert named == set(_MODEL_PRICING) == {"claude-sonnet-5", "claude-haiku-5-5", "claude-opus-5"}
