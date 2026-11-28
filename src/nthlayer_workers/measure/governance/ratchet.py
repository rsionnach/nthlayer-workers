"""The autonomy ratchet: the ladder, and how far each kind of breach moves a
service down it (opensrm-3g06).

The reactions are operator settings, read once at startup by
``Reactions.from_env``. Each takes a number of levels to drop (``0`` to
``4``; ``0`` means that kind of breach does not reduce autonomy) or the name
of a level to drop to. The defaults are the rules measure had before the
settings existed.

The ratchet is one-way. No reaction, however it is set, raises autonomy.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, fields

import structlog

logger = structlog.get_logger()

# Most to least autonomy. "observer" is the bottom: the agent can only watch.
AUTONOMY_LADDER = (
    "fully_autonomous", "autonomous", "limited_autonomous", "advisor", "observer"
)
_MAX_STEPS = len(AUTONOMY_LADDER) - 1
# Levels a reaction may name. Not the top one: dropping "to" it reduces
# nothing, which is what 0 is for.
_TARGET_LEVELS = AUTONOMY_LADDER[1:]
# A level this release does not know (renamed in a later version, or a
# deployment's own name) is treated as low trust, not as full autonomy.
_UNKNOWN_LEVEL_FALLBACK = "advisor"


@dataclass(frozen=True)
class Reaction:
    """What one kind of breach does to a service's autonomy level: drop
    ``steps`` levels, or drop to ``level``. Neither set: no reduction."""

    steps: int = 0
    level: str | None = None

    def __post_init__(self) -> None:
        if type(self.steps) is not int or not 0 <= self.steps <= _MAX_STEPS:
            raise ValueError(f"steps must be an integer from 0 to {_MAX_STEPS}: {self.steps!r}")
        if self.level is not None and self.level not in _TARGET_LEVELS:
            raise ValueError(f"level must be one of {_TARGET_LEVELS}: {self.level!r}")
        if self.steps and self.level is not None:
            raise ValueError("a reaction drops by steps or to a level, not both")

    @classmethod
    def parse(cls, raw: str) -> Reaction | None:
        """A setting's text as a reaction, or None when it is neither a
        number of levels (0 to 4) nor a level name below the top one."""
        text = raw.strip().lower()
        if text in _TARGET_LEVELS:
            return cls(level=text)
        # ASCII digits only: int() also reads other scripts' digits.
        if text.isascii() and text.isdigit() and int(text) <= _MAX_STEPS:
            return cls(steps=int(text))
        return None

    @property
    def reduces(self) -> bool:
        """False for the reaction that leaves autonomy alone."""
        return bool(self.steps) or self.level is not None

    def apply(self, current_level: str) -> str:
        """The level after this reaction. Never a level above the current one."""
        if not self.reduces:
            return current_level
        if current_level not in AUTONOMY_LADDER:
            return _UNKNOWN_LEVEL_FALLBACK
        current = AUTONOMY_LADDER.index(current_level)
        if self.level is not None:
            target = AUTONOMY_LADDER.index(self.level)
        else:
            target = min(current + self.steps, _MAX_STEPS)
        # One-way: a level named above the current one changes nothing.
        return AUTONOMY_LADDER[max(current, target)]


@dataclass(frozen=True)
class Reactions:
    """The reaction to each kind of breach. A service with one open breach
    reacts by that breach's severity; with several open at once, by
    ``multiple``, or ``multiple_critical`` when any of them is critical."""

    low: Reaction = Reaction(steps=1)
    high: Reaction = Reaction(steps=2)
    critical: Reaction = Reaction(level="observer")
    multiple: Reaction = Reaction(level="advisor")
    multiple_critical: Reaction = Reaction(level="observer")

    @classmethod
    def from_env(cls) -> Reactions:
        """Reactions from ``MEASURE_AUTONOMY_<NAME>`` (LOW, HIGH, CRITICAL,
        MULTIPLE, MULTIPLE_CRITICAL). Unset or blank: the default. Set to
        anything ``Reaction.parse`` refuses: the default, with a warning."""
        chosen: dict[str, Reaction] = {}
        for spec in fields(cls):
            name = f"MEASURE_AUTONOMY_{spec.name.upper()}"
            raw = os.environ.get(name, "")
            if not raw.strip():
                continue
            reaction = Reaction.parse(raw)
            if reaction is None:
                logger.warning("measure_env_invalid", name=name, value=raw,
                               default=_describe(spec.default))
                continue
            chosen[spec.name] = reaction
        return cls(**chosen)

    def for_breaches(self, severities: Sequence[str]) -> Reaction:
        """The reaction for a service whose open breaches have these severities."""
        if not severities:
            return Reaction()
        if len(severities) > 1:
            if "critical" in severities:
                return self.multiple_critical
            return self.multiple
        by_severity = {"low": self.low, "high": self.high, "critical": self.critical}
        # classify_severity returns only those three; anything else drops one
        # level, as it did before the reactions were settings.
        return by_severity.get(severities[0], Reaction(steps=1))


def _describe(reaction: Reaction) -> str:
    """A reaction as its setting would be written."""
    return reaction.level if reaction.level is not None else str(reaction.steps)
