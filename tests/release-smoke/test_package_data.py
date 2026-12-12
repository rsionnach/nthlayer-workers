"""Smoke test: every data file the code names is in the installed wheel
[opensrm-tpxk].

Runs against the *installed wheel* in a clean container, where the code's
``Path(__file__)``-relative data paths resolve into site-packages. Until
opensrm-tpxk no wheel carried them: a source checkout found the prompts, the
safe-action policy and the score store's schema, and every pip install did
not. Respond degraded at every step, correlate's reasoning cycle raised, and
the measure score store could not create its tables.

The paths come from the code itself: every module-level ``Path`` constant
with a non-Python suffix in any module of the package.
"""
from __future__ import annotations

import importlib
import pathlib
import pkgutil
import sqlite3

import pytest
from nthlayer_common.prompts import load_prompt

PACKAGE_NAME = "nthlayer_workers"


def _data_paths() -> dict[str, pathlib.Path]:
    """``module.CONSTANT`` -> path, for every module-level non-Python data path."""
    package = importlib.import_module(PACKAGE_NAME)
    found: dict[str, pathlib.Path] = {}
    for info in pkgutil.walk_packages(package.__path__, prefix=f"{PACKAGE_NAME}."):
        module = importlib.import_module(info.name)
        for attr, value in vars(module).items():
            if isinstance(value, pathlib.Path) and value.suffix not in {"", ".py"}:
                found[f"{info.name}.{attr}"] = value
    return found


DATA_PATHS = _data_paths()
DATA_NAMES = sorted(DATA_PATHS)
PROMPT_NAMES = sorted(n for n, p in DATA_PATHS.items() if p.parent.name == "prompts")

# The seven prompts, the safe-action policy and the score store's schema,
# checked at collection: a walk that found none would otherwise collect zero
# cases below and pass.
assert len(DATA_NAMES) >= 9, DATA_NAMES
assert len(PROMPT_NAMES) >= 7, PROMPT_NAMES


@pytest.mark.parametrize("name", DATA_NAMES)
def test_each_data_file_is_installed(name: str):
    assert DATA_PATHS[name].is_file(), f"{name} -> {DATA_PATHS[name]} is not installed"


@pytest.mark.parametrize("name", PROMPT_NAMES)
def test_each_prompt_loads(name: str):
    # Each prompt file names itself after its stem (``name: triage`` in
    # triage.yaml); a file that parsed to something else would not.
    path = DATA_PATHS[name]
    assert load_prompt(path).name == path.stem


def test_safe_action_policy_loads():
    from nthlayer_workers.respond.safe_actions.actions import load_safe_action_policy

    assert load_safe_action_policy(), "the safe-action policy defines no actions"


def test_score_store_creates_its_tables(tmp_path: pathlib.Path):
    from nthlayer_workers.measure.store.sqlite import SQLiteScoreStore

    SQLiteScoreStore(tmp_path / "scores.db")
    with sqlite3.connect(tmp_path / "scores.db") as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "evaluations" in tables, sorted(tables)
