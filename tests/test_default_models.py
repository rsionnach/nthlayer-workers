"""The models workers uses when nobody names one [opensrm-s6f4m]."""
from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from nthlayer_common import BUILT_IN_MODEL
from nthlayer_common.llm import DEFAULT_MODEL, LLMError
from nthlayer_common.verdicts import SQLiteVerdictStore, create

import nthlayer_workers
from nthlayer_workers.correlate import cli as correlate_cli
from nthlayer_workers.correlate.config import SitRepConfig, load_config
from nthlayer_workers.correlate.snapshot.model import ModelInterface
from nthlayer_workers.measure.cli import _build_evaluator
from nthlayer_workers.measure.config import TieringConfig
from nthlayer_workers.measure.config import load_config as load_measure_config
from nthlayer_workers.measure.pipeline.evaluator import _MODEL_PRICING, _compute_cost
from nthlayer_workers.respond import cli as respond_cli
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.types import AgentRole
from nthlayer_workers.respond.worker import RespondModule

SRC = Path(nthlayer_workers.__file__).parent
SCENARIO = Path(__file__).parent / "correlate/scenarios/synthetic/cascading-failure.yaml"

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
    "correlate, file with an empty model": correlate.load_config(str(file("ce.yaml", "model: {model: }"))).model_name,
    "correlate, file with a '' model": correlate.load_config(str(file("cb.yaml", "model: {model: ''}"))).model_name,
    "measure": measure.MeasureConfig().evaluator.model,
    "measure, file without a model": measure.load_config(file("m.yaml", "evaluator: {max_tokens: 10}")).evaluator.model,
    "measure, file with an empty model": measure.load_config(file("me.yaml", "evaluator: {model: }")).evaluator.model,
    "measure, file with a '' model": measure.load_config(file("mb.yaml", "evaluator: {model: ''}")).evaluator.model,
    "measure, file with one tier": measure.load_config(file("t.yaml", "tiering: {models: {standard: a/b}}")).tiering.models,
    "respond": respond.RespondConfig().model,
    "respond, file without a model": respond.load_config(str(file("r.yaml", "agents: {max_tokens: 10}"))).model,
    "respond, file with a '' model": respond.load_config(str(file("rb.yaml", "agents: {model: ''}"))).model,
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
    # A tier is chosen for its cost and strength, so NTHLAYER_MODEL does not move one.
    tiers = defaults.pop("measure, file with one tier")
    assert tiers == {"standard": "a/b", "deep": BUILT_IN_MODEL, "critical": "anthropic/claude-opus-5"}
    assert len(defaults) == 12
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
        for found in re.findall(r"claude-(?:[a-z]+-)?[0-9][0-9a-z.-]*", path.read_text())
    }
    assert named == set(_MODEL_PRICING) == {"claude-sonnet-5", "claude-haiku-5-5", "claude-opus-5"}


# --- The configured model is the one asked ---


def test_measure_builds_its_evaluator_from_its_file(tmp_path):
    path = tmp_path / "measure.yaml"
    path.write_text("evaluator: {model: p/chosen, max_tokens: 77}")
    evaluator = _build_evaluator(load_measure_config(path))
    assert (evaluator._model, evaluator._max_tokens) == ("p/chosen", 77)


@pytest.mark.parametrize(
    ("config_text", "expected"),
    [("model: {model: p/chosen, max_tokens: 77}", ("p/chosen", 77)), ("{}", (DEFAULT_MODEL, 16_000))],
    ids=["named", "default"],
)
def test_correlate_replay_asks_the_configured_model(config_text, expected, tmp_path):
    config = tmp_path / "correlate.yaml"
    config.write_text(config_text)
    with patch("nthlayer_common.llm.llm_call", side_effect=LLMError("stop here", "p", "m")) as call:
        correlate_cli.replay_command(str(SCENARIO), str(config), no_model=False, store_dir=str(tmp_path))
    assert call.call_count == 1
    assert call.call_args.kwargs.get("timeout") is None  # NTHLAYER_LLM_TIMEOUT decides
    assert (call.call_args.kwargs["model"], call.call_args.kwargs["max_tokens"]) == expected


def test_correlate_serve_asks_the_model_its_file_names(tmp_path):
    config = tmp_path / "correlate.yaml"
    config.write_text(f"model: {{model: p/chosen, max_tokens: 77}}\nstore: {{path: {tmp_path / 'events.db'}}}")
    # Stops serve before it listens; serve_command answers 2 to any failure.
    with patch.object(correlate_cli, "ModelInterface", side_effect=RuntimeError("stop here")) as model:
        assert correlate_cli.serve_command(str(config)) == 2
    model.assert_called_once_with("p/chosen", 77)


def test_correlate_leaves_the_same_room_everywhere():
    direct_call = inspect.signature(correlate_cli.correlate_command).parameters["reasoning_max_tokens"].default
    assert ModelInterface()._max_tokens == SitRepConfig().model_max_tokens == direct_call == 16_000


def _run_correlate(argv, monkeypatch):
    monkeypatch.setattr(sys, "argv", [
        "nthlayer-correlate", "correlate", "--trigger-verdict", "v", "--prometheus-url", "u",
        "--specs-dir", "s", "--verdict-store", "db", *argv,
    ])
    with patch.object(correlate_cli, "correlate_command", return_value=0) as command, pytest.raises(SystemExit) as done:
        correlate_cli.main()
    return done.value.code, command


@pytest.mark.parametrize(
    ("argv", "expected"),
    # None is llm_call's "use the default".
    [(["--model", "p/chosen", "--max-tokens", "77"], ("p/chosen", 77)), ([], (None, 16_000))],
    ids=["given", "not given"],
)
def test_correlate_passes_its_model_flags_on(argv, expected, monkeypatch):
    _, command = _run_correlate(argv, monkeypatch)
    sent = command.call_args.kwargs
    assert (sent["reasoning_model"], sent["reasoning_max_tokens"]) == expected


@pytest.mark.parametrize("value", ["0", "-1", "many"])
def test_correlate_refuses_a_token_cap_no_model_takes(value, monkeypatch):
    code, command = _run_correlate(["--max-tokens", value], monkeypatch)
    assert code == 2
    command.assert_not_called()


@pytest.mark.parametrize("value", ["0", "-1", "many", "'77'", "1.5", "true", "''"])
def test_correlate_s_file_refuses_a_token_cap_no_model_takes(value, tmp_path):
    config = tmp_path / "correlate.yaml"
    config.write_text(f"model: {{max_tokens: {value}}}")
    with pytest.raises(ValueError):
        load_config(str(config))


@pytest.mark.parametrize(("value", "expected"), [("", 16_000), ("1", 1)], ids=["empty", "one"])
def test_correlate_s_file_sets_the_token_cap(value, expected, tmp_path):
    config = tmp_path / "correlate.yaml"
    config.write_text(f"model: {{max_tokens: {value}}}")
    assert load_config(str(config)).model_max_tokens == expected


def test_correlate_takes_a_cap_of_one(monkeypatch):
    code, command = _run_correlate(["--max-tokens", "1"], monkeypatch)
    assert (code, command.call_args.kwargs["reasoning_max_tokens"]) == (0, 1)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [(["--model", "p/flag"], "p/flag"), ([], "p/file")],
    ids=["flag", "file"],
)
def test_respond_asks_the_flag_before_the_file(argv, expected, tmp_path):
    store = tmp_path / "verdicts.db"
    trigger = create(
        subject={"type": "correlation", "ref": "checkout", "summary": "breach"},
        judgment={"action": "flag", "confidence": 0.9},
        producer={"system": "nthlayer-correlate"},
    )
    SQLiteVerdictStore(str(store)).put(trigger)
    (tmp_path / "respond.yaml").write_text("agents: {model: p/file}")
    args = respond_cli.build_parser().parse_args([
        "respond", "--trigger-verdict", trigger.id, "--verdict-store", str(store),
        "--specs-dir", str(tmp_path / "none"), "--config", str(tmp_path / "respond.yaml"), *argv,
    ])

    class Stop(Exception):
        pass

    with patch.object(respond_cli, "_make_coordinator", side_effect=Stop) as make, pytest.raises(Stop):
        respond_cli.cmd_respond(args)
    assert make.call_args.args[0].model == expected


def test_every_respond_agent_asks_the_configured_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # the CLI keeps its cooldown database in the working directory
    config = RespondConfig(
        model="p/chosen", max_tokens=77,
        verdict_store_path=str(tmp_path / "v.db"), context_store_path=str(tmp_path / "c.db"),
    )
    coordinator, store = respond_cli._make_coordinator(config)
    store.close()
    worker = RespondModule(client=AsyncMock(), config=config)
    for agents in (coordinator._agents, worker._build_agents()):
        assert set(agents) == set(AgentRole)
        assert {(a._model, a._max_tokens) for a in agents.values()} == {("p/chosen", 77)}


@pytest.mark.parametrize(
    ("parser", "command_name"),
    [(correlate_cli._build_parser(), "correlate"), (respond_cli.build_parser(), "respond")],
    ids=["correlate", "respond"],
)
def test_the_help_names_the_current_default(parser, command_name):
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices
    model = next(a for a in commands[command_name]._actions if a.dest == "model")
    assert f"'{BUILT_IN_MODEL}'" in model.help
