"""scripts/common_floor_tag.py picks the nthlayer-common tag CI checks out.

CI tests core against nthlayer-common at ``v<floor>`` [opensrm-nzs2.2;
nthlayer/docs/superpowers/decisions/dependency-pinning-and-release-cadence.md].
A wrong tag would test a version the range does not declare, the opensrm-p3bm
shape this repo's floor guard exists to stop. The expected values here come
from ``packaging``'s own PEP 508 parse, an independent reader, never from the
script. Hostile shapes are PEP 508 forms (extras, markers, spaces, clause
order, the parenthesised form) that a real declaration may take.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "common_floor_tag.py"
PYPROJECT = ROOT / "pyproject.toml"
CI = ROOT / ".github" / "workflows" / "ci.yml"
CANARY = ROOT / ".github" / "workflows" / "common-main-canary.yml"


def _load():
    spec = importlib.util.spec_from_file_location("common_floor_tag", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cft = _load()


def _packaging_floor(requirement: str) -> str:
    floors = [s.version for s in Requirement(requirement).specifier if s.operator == ">="]
    assert len(floors) == 1, requirement
    return f"v{floors[0]}"


def _declared() -> list[str]:
    return tomllib.loads(PYPROJECT.read_text())["project"]["dependencies"]


def test_real_pyproject_matches_packaging():
    common = [d for d in _declared() if Requirement(d).name == "nthlayer-common"]
    assert len(common) == 1
    assert cft.floor_tag(_declared()) == _packaging_floor(common[0])


def test_cli_prints_the_tag_for_the_real_pyproject():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(PYPROJECT)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == cft.floor_tag(_declared())


ACCEPTED = [
    "nthlayer-common>=6.3.0,<7.0.0",
    "nthlayer-common<7.0.0,>=6.3.0",
    "nthlayer-common >= 6.3.0 , < 7.0.0",
    "nthlayer-common[otel]>=6.3.0,<7.0.0",
    "nthlayer-common[otel, llm] >=6.3.0,<7.0.0",
    "nthlayer-common>=6.3.0,<7.0.0; python_version >= '3.11'",
    "nthlayer-common (>=6.3.0,<7.0.0)",
    "nthlayer-common>=6.3.0,!=6.3.1,<7.0.0",
    "NthLayer_Common>=6.3.0,<7.0.0",
    "nthlayer.common>=6.3.0,<7.0.0",
    "nthlayer--common>=6.3.0,<7.0.0",
    "nthlayer-common(>=6.3.0,<7.0.0)",
    "nthlayer-common<7.0.0,>=6.3.0; python_version >= '3.11'",
    "nthlayer-common>=6.3.0,<=7",
    "nthlayer-common>=6.3.0,<6.3.1",
    "nthlayer-common>=6.3.0,<=6.3.0",
]


@pytest.mark.parametrize("requirement", ACCEPTED)
def test_accepted_shapes_match_packaging(requirement):
    deps = ["starlette>=0.40", requirement, "httpx>=0.27"]
    assert cft.floor_tag(deps) == _packaging_floor(requirement) == "v6.3.0"


REFUSED = [
    ["starlette>=0.40"],  # not declared
    ["nthlayer-common>=6.3.0,<7.0.0", "nthlayer-common>=6.4.0,<7.0.0"],  # twice
    ["nthlayer-common<7.0.0"],  # no floor
    ["nthlayer-common"],  # bare
    ["nthlayer-common>6.3.0,<7.0.0"],  # exclusive floor
    ["nthlayer-common==6.3.0"],  # a pin, not a floor
    ["nthlayer-common~=6.3"],  # compatible release
    ["nthlayer-common>=6.3,<7.0.0"],  # not X.Y.Z
    ["nthlayer-common>=6.3.0rc1,<7.0.0"],  # pre-release
    ["nthlayer-common>=6.3.0,>=6.4.0,<7.0.0"],  # two floors
    ["nthlayer-common[otel>=6.3.0"],  # unclosed extras
]


# Valid PEP 508 ranges whose own specifier EXCLUDES their >= floor, so the
# tag would be a version the range does not admit. packaging says so in
# test_excluding_ranges_exclude_their_floor_per_packaging, not the script.
EXCLUDING = [
    "nthlayer-common>=6.3.0,>6.3.5,<7.0.0",
    "nthlayer-common>=6.3.0,==6.4.0",
    "nthlayer-common>=6.3.0,~=6.4",
    "nthlayer-common>=6.3.0,===6.4.0",
    "nthlayer-common>=6.3.0,!=6.3.0,<7.0.0",
    "nthlayer-common>=6.3.0,!=6.3,<7.0.0",
    "nthlayer-common>=6.3.0,<6.3.0",
    "nthlayer-common>=6.3.0,<=6.2.9",
    "nthlayer-common>=6.3.0,<6",
    "nthlayer-common<7.0.0,>=6.3.0,!=6.3.0; python_version >= '3.11'",
    # PEP 440 pads with zeros, so 6.3.0.0 IS 6.3.0: the script refuses a
    # clause of more than three parts rather than compare it.
    "nthlayer-common>=6.3.0,!=6.3.0.0,<7.0.0",
    "nthlayer-common>=6.3.0,<6.3.0.0",
]

# Clauses the script cannot compare with the floor: refused, never guessed.
UNREADABLE = [
    "nthlayer-common>=6.3.0,!=6.3.*,<7.0.0",
    "nthlayer-common>=6.3.0,<7.0.0rc1",
]


@pytest.mark.parametrize("requirement", ACCEPTED)
def test_accepted_ranges_admit_their_floor_per_packaging(requirement):
    floor = _packaging_floor(requirement)[1:]
    assert Requirement(requirement).specifier.contains(floor, prereleases=True)


@pytest.mark.parametrize("requirement", EXCLUDING)
def test_excluding_ranges_exclude_their_floor_per_packaging(requirement):
    floor = _packaging_floor(requirement)[1:]
    assert not Requirement(requirement).specifier.contains(floor, prereleases=True)


@pytest.mark.parametrize("requirement", EXCLUDING)
def test_a_floor_the_range_excludes_is_refused(requirement):
    with pytest.raises(cft.FloorError):
        cft.floor_tag(["starlette>=0.40", requirement])


@pytest.mark.parametrize("requirement", UNREADABLE)
def test_a_clause_that_cannot_be_compared_is_refused(requirement):
    with pytest.raises(cft.FloorError):
        cft.floor_tag(["starlette>=0.40", requirement])


@pytest.mark.parametrize("deps", REFUSED)
def test_refused_shapes(deps):
    with pytest.raises(cft.FloorError):
        cft.floor_tag(deps)


def test_names_that_only_share_a_prefix_are_not_common():
    deps = ["nthlayer-common-extra>=1.0.0", "nthlayer>=2.0.0"]
    with pytest.raises(cft.FloorError):
        cft.floor_tag(deps)


def test_parametrize_lists_are_not_empty():
    assert len(ACCEPTED) >= 16 and len(REFUSED) >= 11
    assert len(EXCLUDING) >= 12 and len(UNREADABLE) >= 2


@pytest.mark.parametrize(
    "body",
    ["[project]\nname = 'x'\n", "not = [toml", "[project]\ndependencies = ['nthlayer-common<7']\n"],
)
def test_cli_exits_2_with_a_reason(tmp_path, body):
    path = tmp_path / "pyproject.toml"
    path.write_text(body)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(path)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "common_floor_tag:" in result.stderr


def test_cli_exits_2_on_a_missing_file(tmp_path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path / "absent.toml")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2


def _workflow(path: Path) -> dict:
    data = yaml.safe_load(path.read_text())
    # YAML 1.1 reads the bare key `on` as True.
    data["on"] = data.pop(True, data.get("on"))
    return data


def _common_checkouts(job: dict) -> list[tuple[int, dict]]:
    return [
        (index, step) for index, step in enumerate(job["steps"])
        if step.get("with", {}).get("repository") == "rsionnach/nthlayer-common"
    ]


@pytest.mark.parametrize("job_name", ["test", "lint"])
def test_ci_checks_out_common_at_the_floor_tag(job_name):
    job = _workflow(CI)["jobs"][job_name]
    checkouts = _common_checkouts(job)
    assert len(checkouts) == 1
    index, checkout = checkouts[0]
    floor_steps = [
        (i, step) for i, step in enumerate(job["steps"]) if step.get("id") == "floor"
    ]
    assert len(floor_steps) == 1
    floor_index, floor = floor_steps[0]
    assert floor_index < index
    assert "scripts/common_floor_tag.py" in floor["run"]
    # An assignment, so a failing script fails the step under bash -e; an
    # `echo "ref=$(...)"` would write an empty ref and check out main.
    assert 'ref="$(python3' in floor["run"]
    assert checkout["with"]["ref"] == "${{ steps.floor.outputs.ref }}"


def test_canary_tests_common_main_and_never_gates_a_pr():
    canary = _workflow(CANARY)
    assert set(canary["on"]) == {"schedule", "workflow_dispatch"}
    (job,) = canary["jobs"].values()
    ((_, checkout),) = _common_checkouts(job)
    assert checkout["with"]["ref"] == "main"
    run = " ".join(step.get("run", "") for step in job["steps"])
    guard = "tests/test_dependency_declarations.py::test_declared_floor_is_the_version_under_test"
    assert f"--deselect {guard}" in run
    assert "--deselect" not in run.replace(f"--deselect {guard}", "")
