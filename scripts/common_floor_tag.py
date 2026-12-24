"""Print the nthlayer-common tag CI checks out: ``v<floor>`` [opensrm-nzs2.2].

CI tests core against the nthlayer-common its floor declares, not against
common's floating ``main``, so a common release changes nothing here until this
repo raises its floor. Decision:
nthlayer/docs/superpowers/decisions/dependency-pinning-and-release-cadence.md.

Usage: ``python3 scripts/common_floor_tag.py [pyproject.toml]`` prints
``v6.3.0`` and exits 0. It exits 2, with the reason on stderr, when:

- nthlayer-common is not declared exactly once;
- there is not exactly one ``>=`` floor, or the floor is not a plain X.Y.Z;
- another clause excludes the floor: an upper bound at or below it, or a
  ``!=`` naming it;
- another clause cannot be read beside a floor: ``>``, ``==``, ``===``,
  ``~=``, a wildcard, a pre-release, or more than three version parts.

Standard library only: CI runs it on the runner's own python3, before uv has
installed anything.
"""
from __future__ import annotations

import sys
import tomllib
from pathlib import Path

PACKAGE = "nthlayer-common"
DEFAULT_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"

# Characters that end a PEP 508 name: extras, a specifier, a marker, or a URL.
_NAME_ENDS = frozenset("[<>=!~;@ (")


class FloorError(ValueError):
    """The declaration does not name one floor that CI can check out."""


def _canonical(name: str) -> str:
    """PEP 503: lower case, every run of ``-``, ``_`` and ``.`` one ``-``."""
    parts = name.lower().replace("_", "-").replace(".", "-").split("-")
    return "-".join(part for part in parts if part)


def _split_name(requirement: str) -> tuple[str, str]:
    """Return (name, rest) of one PEP 508 requirement string."""
    for index, char in enumerate(requirement):
        if char in _NAME_ENDS:
            return requirement[:index].strip(), requirement[index:]
    return requirement.strip(), ""


def _specifiers(rest: str) -> list[str]:
    """The comma-separated version clauses, extras and marker dropped."""
    rest = rest.split(";", 1)[0].strip()
    if rest.startswith("["):
        close = rest.find("]")
        if close < 0:
            raise FloorError(f"unclosed extras in {rest!r}")
        rest = rest[close + 1:].strip()
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1]
    return [clause.strip() for clause in rest.split(",") if clause.strip()]


def _check_release(text: str) -> str:
    """Return ``text`` unchanged if it is a plain X.Y.Z release, else refuse."""
    parts = text.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise FloorError(f"floor {text!r} is not a plain X.Y.Z release")
    return text


def _numeric(text: str, clause: str) -> tuple[int, ...]:
    """A plain dotted release as a tuple padded to three parts, else refuse."""
    parts = text.strip().split(".")
    if not 1 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        raise FloorError(f"cannot compare {clause!r} with the floor")
    return tuple(int(part) for part in parts) + (0,) * (3 - len(parts))


def _excludes(clause: str, floor: tuple[int, ...]) -> bool:
    """Whether a non-floor clause excludes the floor; refuse what it cannot read."""
    if clause.startswith("<="):
        return _numeric(clause[2:], clause) < floor
    if clause.startswith("<"):
        return _numeric(clause[1:], clause) <= floor
    if clause.startswith("!="):
        return _numeric(clause[2:], clause) == floor
    # `>`, `==`, `===` and `~=` beside the floor narrow the range in ways a
    # plain floor does not describe; anything else is unreadable here.
    raise FloorError(f"{clause!r} is not a >= floor or an upper bound")


def _is_floor(clause: str) -> bool:
    return clause.startswith(">=") and not clause.startswith(">==")


def floor_tag(dependencies: list[str]) -> str:
    """The ``v<floor>`` tag of nthlayer-common in ``dependencies``.

    Exactly one ``>=X.Y.Z`` clause, and no other clause may exclude it: the
    tag CI checks out must be a version the declared range admits.
    """
    matches = [
        rest for name, rest in map(_split_name, dependencies)
        if _canonical(name) == PACKAGE
    ]
    if len(matches) != 1:
        raise FloorError(f"{PACKAGE} is declared {len(matches)} times, not once")
    clauses = _specifiers(matches[0])
    floors = [
        _check_release(clause[2:].strip()) for clause in clauses
        if _is_floor(clause)
    ]
    if len(floors) != 1:
        raise FloorError(f"{PACKAGE} has {len(floors)} >= floors, not one")
    floor = _numeric(floors[0], floors[0])
    for clause in clauses:
        if _is_floor(clause):
            continue
        if _excludes(clause, floor):
            raise FloorError(f"{clause!r} excludes the floor {floors[0]}")
    return f"v{floors[0]}"


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else DEFAULT_PYPROJECT
    try:
        with path.open("rb") as handle:
            dependencies = tomllib.load(handle)["project"]["dependencies"]
        print(floor_tag(dependencies))
    except (OSError, KeyError, tomllib.TOMLDecodeError, FloorError) as error:
        print(f"common_floor_tag: {path}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
