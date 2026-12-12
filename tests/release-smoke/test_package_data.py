"""Smoke test: every data file the code names is in the installed wheel
[opensrm-tpxk].

Runs against the *installed wheel* in a clean container, where the code's
``Path(__file__)``-relative data paths resolve into site-packages. Until
opensrm-tpxk the prompts and the safe-action policy sat outside the
package, so a source checkout found them and every pip install did not:
respond degraded at every step, and correlate's reasoning cycle raised.

The paths come from the code itself: every module-level ``Path`` constant
ending ``.yaml`` in any module of the package.
"""
from __future__ import annotations

import importlib
import pathlib
import pkgutil

import pytest
from nthlayer_common.prompts import load_prompt

PACKAGE_NAME = "nthlayer_workers"


def _data_paths() -> dict[str, pathlib.Path]:
    """``module.CONSTANT`` -> path, for every module-level YAML path."""
    package = importlib.import_module(PACKAGE_NAME)
    found: dict[str, pathlib.Path] = {}
    for info in pkgutil.walk_packages(package.__path__, prefix=f"{PACKAGE_NAME}."):
        module = importlib.import_module(info.name)
        for attr, value in vars(module).items():
            if isinstance(value, pathlib.Path) and value.suffix == ".yaml":
                found[f"{info.name}.{attr}"] = value
    return found


DATA_PATHS = _data_paths()
DATA_NAMES = sorted(DATA_PATHS)
PROMPT_PATHS = sorted(n for n, p in DATA_PATHS.items() if p.parent.name == "prompts")

# The seven prompts and the safe-action policy, checked at collection: a walk
# that found none would otherwise collect zero cases below and pass.
assert len(DATA_NAMES) >= 8, DATA_NAMES
assert len(PROMPT_PATHS) >= 7, PROMPT_PATHS


@pytest.mark.parametrize("name", DATA_NAMES)
def test_each_data_file_is_installed(name: str):
    assert DATA_PATHS[name].is_file(), f"{name} -> {DATA_PATHS[name]} is not installed"


@pytest.mark.parametrize("name", PROMPT_PATHS)
def test_each_prompt_loads(name: str):
    # Each prompt file names itself after its stem (``name: triage`` in
    # triage.yaml); a file that parsed to something else would not.
    path = DATA_PATHS[name]
    assert load_prompt(path).name == path.stem


def test_safe_action_policy_loads():
    from nthlayer_workers.respond.safe_actions.actions import load_safe_action_policy

    assert load_safe_action_policy(), "the safe-action policy defines no actions"
