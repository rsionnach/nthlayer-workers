"""Workers' CI checks core's verbatim floor-tag tests do not cover.

tests/test_common_floor_tag.py is core's file, copied byte for byte (the front
door's canary watcher compares it), so what it misses is pinned here instead
[opensrm-nzs2.3]. Decisions: nthlayer docs/superpowers/decisions/
dependency-pinning-and-release-cadence.md and canary-alerting-and-floor-script.md.

- The canary runs the whole suite, narrowed by the floor-equality guard's
  deselect and nothing else: core's test refuses a second `--deselect` but
  not `-k`, `--ignore`, a narrower path or `|| true`, any of which would cut
  the canary's only signal while it stays green.
- No canary job or step sets continue-on-error, which would hide a red run.
- Ruff runs in the required test job: the main ruleset requires only the
  `test (3.x)` checks, so the lint job alone would not block a merge.
"""

from __future__ import annotations

import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
CANARY = ROOT / ".github" / "workflows" / "common-main-canary.yml"
FLOOR_GUARD = (
    "tests/test_dependency_declarations.py::test_declared_floor_is_the_version_under_test"
)


def _jobs(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


def _pytest_runs(job: dict) -> list[list[str]]:
    return [
        shlex.split(step["run"]) for step in job["steps"]
        if "pytest" in step.get("run", "")
    ]


def test_the_canary_runs_the_whole_suite_but_the_floor_guard():
    (job,) = _jobs(CANARY).values()
    assert _pytest_runs(job) == [
        ["uv", "run", "pytest", "tests/", "--tb=short", "--deselect", FLOOR_GUARD]
    ]


def test_no_canary_failure_is_swallowed():
    (job,) = _jobs(CANARY).values()
    assert "continue-on-error" not in job
    assert [s for s in job["steps"] if "continue-on-error" in s] == []


def test_ruff_runs_in_the_required_test_job_before_pytest():
    runs = [step.get("run", "").strip() for step in _jobs(CI)["test"]["steps"]]
    ruff = runs.index("uv run ruff check src/ tests/")
    assert ruff < runs.index("uv run pytest -q")
