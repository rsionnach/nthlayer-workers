"""Drift gate for the container image's Dockerfile [opensrm-7qwi].

The image runs the same ``nthlayer-workers serve`` a pip install does. These
tests read the Dockerfile and check it against what the package itself
declares, so a renamed console script or subcommand fails here instead of in
a container that will not start:

- ENTRYPOINT names a console script ``pyproject.toml`` declares and a
  subcommand ``cli.build_parser`` has;
- there is no CMD: where core and Prometheus are is the runner's to say;
- no stage bakes a credential or the LLM stub switch into the image;
- ``.dockerignore`` denies everything first; every file the build COPYs from
  the context is one it lets back in, and a checkout's stale egg-info is not;
- the final stage runs as a non-root user.

Building and running the image is ``scripts/docker_smoke.sh`` (needs
docker, so not part of this suite).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import shlex
import tomllib

from nthlayer_workers.cli import build_parser

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "Dockerfile"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# Name suffixes of the credentials workers read from the environment
# (ANTHROPIC_API_KEY, OPENAI_API_KEY, NTHLAYER_METRICS_PASSWORD,
# NTHLAYER_CONSUL_TOKEN, NTHLAYER_BACKSTAGE_TOKEN, ...).
_SECRET_SUFFIXES = ("_KEY", "_TOKEN", "_PASSWORD", "_SECRET")


def _stages() -> list[list[tuple[str, str]]]:
    """Each build stage's (INSTRUCTION, arguments) pairs, with backslash
    continuations joined and comments dropped."""
    joined: list[str] = []
    pending = ""
    for raw in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        joined.append(pending + line)
        pending = ""
    stages: list[list[tuple[str, str]]] = []
    for line in joined:
        instruction, _, args = line.partition(" ")
        instruction = instruction.upper()
        if instruction == "FROM":
            stages.append([])
        elif not stages:
            continue  # a global ARG before the first FROM belongs to no stage
        stages[-1].append((instruction, args.strip()))
    assert stages, "Dockerfile has no FROM"
    return stages


def _final_stage_args(instruction: str) -> list[str]:
    return [args for name, args in _stages()[-1] if name == instruction]


def _subparser(name: str) -> argparse.ArgumentParser:
    actions = [
        a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction)
    ]
    assert len(actions) == 1
    assert name in actions[0].choices, f"nthlayer-workers has no {name!r} subcommand"
    return actions[0].choices[name]


def test_entrypoint_is_the_declared_console_script_and_serve():
    (entrypoint,) = _final_stage_args("ENTRYPOINT")
    script, subcommand = json.loads(entrypoint)
    scripts = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts.get(script) == "nthlayer_workers.cli:main"
    assert subcommand == "serve"
    _subparser(subcommand)


def test_image_leaves_serve_flags_to_the_runner():
    # serve's --core-url and --prometheus-url default to localhost, which in a
    # container is the container itself; a CMD would bake one deployment's
    # addresses into every image.
    assert "--core-url" in _subparser("serve")._option_string_actions
    assert _final_stage_args("CMD") == []


def test_no_stage_bakes_in_a_credential_or_the_llm_stub():
    for stage in _stages():
        for name, args in stage:
            if name == "ENV":
                keys = [pair.partition("=")[0] for pair in shlex.split(args)]
            elif name == "ARG":
                keys = [args.partition("=")[0]]
            else:
                continue
            for key in keys:
                assert not key.upper().endswith(_SECRET_SUFFIXES), f"{name} {key}"
                assert key != "NTHLAYER_LLM_STUB", "the stub is a runtime choice"


def test_every_copied_context_path_is_let_in_by_dockerignore():
    allowed = {
        line[1:].rstrip("/")
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.startswith("!")
    }
    copied: set[str] = set()
    for stage in _stages():
        for name, args in stage:
            if name == "COPY" and not args.startswith("--from"):
                *sources, _dest = shlex.split(args)
                copied.update(source.rstrip("/") for source in sources)
    assert copied, "the build copies nothing from the context"
    assert copied <= allowed, f"ignored by .dockerignore: {sorted(copied - allowed)}"


def test_dockerignore_denies_everything_before_its_allow_list():
    # Docker applies .dockerignore rules in order, the last match winning, so
    # the `!` entries are an allow-list only on top of a leading `*`. Without
    # it every file in the checkout (a .env included) would be in the context.
    rules = [
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert rules[0] == "*", rules[:3]


def test_dockerignore_keeps_out_a_checkouts_egg_info():
    # The build context is a working tree. Its src/*.egg-info/SOURCES.txt is
    # a manifest setuptools reuses when it has no VCS to ask, so a stale one
    # would ship whatever it lists.
    lines = {line.strip() for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()}
    assert "**/*.egg-info" in lines


def test_final_stage_runs_as_a_non_root_user():
    (user,) = _final_stage_args("USER")
    assert user.split(":")[0] not in {"root", "0"}
