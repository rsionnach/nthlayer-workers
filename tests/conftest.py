"""Shared test configuration: where the tests find the OpenSRM spec checkout.

Some tests read the spec repository's own files (its shipped examples) so
that they test this worker against the spec as it is, not a copy that could
drift with it. This module is the one place that says where that checkout
is, with the same rules as nthlayer-common's tests/conftest.py
(opensrm-47tt):

- ``OPENSRM_SPEC_DIR``, when set: an absolute path to the checkout. Used
  where the spec is not beside the repository, such as a worktree made
  somewhere else.
- otherwise the ``opensrm_spec_dir`` ini option (``pyproject.toml``), read
  relative to pytest's rootdir. The default is ``../opensrm``: the sibling
  checkout of the ecosystem workspace, and where CI puts it.

A checkout that is not there is an error, never a skip (opensrm-ih0v).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

ENV_VAR = "OPENSRM_SPEC_DIR"
INI_OPTION = "opensrm_spec_dir"

_config: pytest.Config | None = None


class SpecCheckoutNotFound(RuntimeError):
    """The OpenSRM spec checkout is not where the configuration says."""


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addini(
        INI_OPTION,
        help=(
            "The OpenSRM spec repository checkout, relative to the rootdir. "
            f"{ENV_VAR}, an absolute path, overrides it."
        ),
        default="../opensrm",
    )


def pytest_configure(config: pytest.Config) -> None:
    global _config
    _config = config


def opensrm_spec_dir() -> Path:
    """The OpenSRM spec repository checkout (the directory holding ``spec/``).

    Raises SpecCheckoutNotFound when it is not there, so the test that asked
    fails and says why.
    """
    if _config is None:
        raise SpecCheckoutNotFound(
            "opensrm_spec_dir() needs pytest's configuration; it is only "
            "usable in a pytest run"
        )
    from_env = os.environ.get(ENV_VAR)
    if from_env is not None:
        checkout = Path(from_env)
        said_by = f"the environment variable {ENV_VAR}={from_env!r}"
        if not checkout.is_absolute():
            raise SpecCheckoutNotFound(f"{said_by} must be an absolute path")
    else:
        setting = _config.getini(INI_OPTION)
        checkout = (_config.rootpath / setting).resolve()
        said_by = f"the ini option {INI_OPTION}={setting!r} (relative to {_config.rootpath})"
    if not (checkout / "spec").is_dir():
        raise SpecCheckoutNotFound(
            f"No OpenSRM spec checkout at {checkout}, where {said_by} points: "
            f"there is no spec/ directory there. Check out rsionnach/opensrm "
            f"beside this repository, or set {ENV_VAR} to its absolute path."
        )
    return checkout
