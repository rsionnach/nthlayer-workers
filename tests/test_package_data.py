"""The data files the code loads are ones the wheel ships [opensrm-tpxk].

From a source checkout every data path resolves, whether or not the wheel
would carry the file, so the suite alone could not see that the prompts, the
safe-action policy and the score store's schema were missing from every pip
install. These tests tie the two together without building a wheel:

- every module-level ``Path`` constant with a non-Python suffix lies inside
  the package and is matched by a ``[tool.setuptools.package-data]`` glob
  (setuptools expands those globs, so the files they match are what the
  wheel carries);
- every non-Python file in the package is matched by one, so a data file
  cannot be added, under any name or directory, and left out.

``tests/release-smoke/test_package_data.py`` checks the same paths in the
installed wheel, where it is decisive.
"""
from __future__ import annotations

import importlib
import pathlib
import pkgutil
import tomllib

from nthlayer_workers.data import PACKAGE_DIR

PYPROJECT = pathlib.Path(__file__).resolve().parent.parent / "pyproject.toml"


def _shipped() -> set[pathlib.Path]:
    """The package's data files the wheel carries: what the globs match."""
    setuptools = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["setuptools"]
    globs = setuptools["package-data"]["nthlayer_workers"]
    return {path for pattern in globs for path in PACKAGE_DIR.glob(pattern)}


def _data_paths() -> dict[str, pathlib.Path]:
    found: dict[str, pathlib.Path] = {}
    for info in pkgutil.walk_packages([str(PACKAGE_DIR)], prefix="nthlayer_workers."):
        module = importlib.import_module(info.name)
        for attr, value in vars(module).items():
            if isinstance(value, pathlib.Path) and value.suffix not in {"", ".py"}:
                found[f"{info.name}.{attr}"] = value
    return found


def test_every_path_the_code_loads_is_shipped():
    paths = _data_paths()
    assert len(paths) >= 9, sorted(paths)  # seven prompts, the policy, the schema
    shipped = _shipped()
    missing = {name: str(path) for name, path in paths.items() if path not in shipped}
    assert not missing, f"loaded at runtime, not in the wheel: {missing}"


def test_every_data_file_on_disk_is_shipped():
    on_disk = {
        path
        for path in PACKAGE_DIR.rglob("*")
        if path.is_file() and path.suffix not in {".py", ".pyc"}
        and "__pycache__" not in path.parts
    }
    assert len(on_disk) >= 9
    assert on_disk <= _shipped(), sorted(str(p) for p in on_disk - _shipped())
