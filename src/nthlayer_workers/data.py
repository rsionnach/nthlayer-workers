"""Where the package's data files live [opensrm-tpxk].

The prompt data contracts and the safe-action policy are YAML files inside
the package, so a wheel install has them next to the code. They used to sit
in ``src/prompts`` and ``src/registry``, outside the package: a source
checkout found them, and every pip install did not.

``pyproject.toml``'s ``[tool.setuptools.package-data]`` is what puts them in
the wheel; ``tests/test_package_data.py`` keeps the two in step. The measure
score store's ``schema.sql`` is package data too, but stays beside the store
that reads it (``measure/store/sqlite.py``), shipped by its own glob.
"""

from pathlib import Path

PACKAGE_DIR = Path(__file__).parent
PROMPTS_DIR = PACKAGE_DIR / "prompts"
REGISTRY_DIR = PACKAGE_DIR / "registry"
