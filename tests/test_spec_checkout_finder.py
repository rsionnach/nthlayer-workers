"""tests/conftest.py's finder for the OpenSRM spec checkout.

Ported with the finder from nthlayer-common's tests (opensrm-47tt) under
opensrm-bdpr, whose provenance pass found the finder untested here.

The rules are Rob's, 2026-11-28: OPENSRM_SPEC_DIR when set (absolute, and
the checkout must be there), else the ``opensrm_spec_dir`` ini option read
relative to pytest's rootdir; a missing checkout is a failure, never a skip.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest
from tests.conftest import SpecCheckoutNotFound, opensrm_spec_dir


def _checkout(parent: Path, name: str = "opensrm") -> Path:
    """A directory shaped like the spec repository: it holds ``spec/``."""
    checkout = parent / name
    (checkout / "spec").mkdir(parents=True)
    return checkout


def _configured(monkeypatch, rootpath: Path, setting: str) -> None:
    """Stand in for pytest's configuration: a rootdir and the ini option."""
    settings = {conftest.INI_OPTION: setting}
    monkeypatch.setattr(
        conftest, "_config", SimpleNamespace(rootpath=rootpath, getini=settings.__getitem__)
    )


class TestEnvironmentVariable:
    def test_an_absolute_path_to_a_checkout_is_used(self, monkeypatch, tmp_path):
        checkout = _checkout(tmp_path, "elsewhere")
        monkeypatch.setenv("OPENSRM_SPEC_DIR", str(checkout))

        assert opensrm_spec_dir() == checkout

    def test_it_wins_over_the_ini_option(self, monkeypatch, tmp_path):
        from_ini = _checkout(tmp_path / "workspace")
        from_env = _checkout(tmp_path / "other")
        root = tmp_path / "workspace" / "repo"
        root.mkdir()
        _configured(monkeypatch, root, "../opensrm")
        monkeypatch.setenv("OPENSRM_SPEC_DIR", str(from_env))

        assert opensrm_spec_dir() == from_env
        assert opensrm_spec_dir() != from_ini

    @pytest.mark.parametrize("value", ["../opensrm", "opensrm", ".", ""])
    def test_a_path_that_is_not_absolute_is_refused(self, monkeypatch, tmp_path, value):
        """Even when it would resolve to a real checkout: the working
        directory of a test run is not something to depend on."""
        _checkout(tmp_path)
        root = tmp_path / "repo"
        root.mkdir()
        monkeypatch.chdir(root)
        _configured(monkeypatch, root, "../opensrm")
        monkeypatch.setenv("OPENSRM_SPEC_DIR", value)

        with pytest.raises(SpecCheckoutNotFound):
            opensrm_spec_dir()

    def test_a_directory_that_does_not_exist_is_refused(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OPENSRM_SPEC_DIR", str(tmp_path / "gone"))

        with pytest.raises(SpecCheckoutNotFound):
            opensrm_spec_dir()

    def test_a_directory_with_no_spec_in_it_is_refused(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OPENSRM_SPEC_DIR", str(tmp_path))

        with pytest.raises(SpecCheckoutNotFound):
            opensrm_spec_dir()

    def test_a_set_but_wrong_variable_does_not_fall_back_to_the_ini_option(
        self, monkeypatch, tmp_path
    ):
        _checkout(tmp_path)
        root = tmp_path / "repo"
        root.mkdir()
        _configured(monkeypatch, root, "../opensrm")
        monkeypatch.setenv("OPENSRM_SPEC_DIR", str(tmp_path / "gone"))

        with pytest.raises(SpecCheckoutNotFound):
            opensrm_spec_dir()


class TestIniOption:
    def test_it_is_read_relative_to_the_rootdir(self, monkeypatch, tmp_path):
        checkout = _checkout(tmp_path)
        root = tmp_path / "repo"
        root.mkdir()
        monkeypatch.chdir(tmp_path)  # not the rootdir: the cwd must not matter
        _configured(monkeypatch, root, "../opensrm")
        monkeypatch.delenv("OPENSRM_SPEC_DIR", raising=False)

        assert opensrm_spec_dir() == checkout

    def test_another_setting_is_followed(self, monkeypatch, tmp_path):
        checkout = _checkout(tmp_path / "repo" / "vendor", "spec-repo")
        _configured(monkeypatch, tmp_path / "repo", "vendor/spec-repo")
        monkeypatch.delenv("OPENSRM_SPEC_DIR", raising=False)

        assert opensrm_spec_dir() == checkout

    def test_a_missing_checkout_is_an_error_not_a_skip(self, monkeypatch, tmp_path):
        root = tmp_path / "repo"
        root.mkdir()
        _configured(monkeypatch, root, "../opensrm")
        monkeypatch.delenv("OPENSRM_SPEC_DIR", raising=False)

        with pytest.raises(SpecCheckoutNotFound):
            opensrm_spec_dir()

    def test_this_repository_is_configured_for_the_sibling_checkout(self, request, monkeypatch):
        """pyproject.toml's setting, as pytest read it for this very run."""
        monkeypatch.delenv("OPENSRM_SPEC_DIR", raising=False)

        assert request.config.getini("opensrm_spec_dir") == "../opensrm"


def test_outside_a_pytest_run_it_says_so(monkeypatch):
    monkeypatch.setattr(conftest, "_config", None)

    with pytest.raises(SpecCheckoutNotFound):
        opensrm_spec_dir()


def test_the_error_is_not_a_skip():
    """pytest turns a Skipped raised at import into a module skip; this one
    must surface as an error."""
    assert not issubclass(SpecCheckoutNotFound, pytest.skip.Exception)
    assert issubclass(SpecCheckoutNotFound, Exception)
