"""The autonomy ratchet's reactions and their operator settings (opensrm-3g06).

The ladder and the default reactions are CLAUDE.md "Autonomy is a one-way
ratchet": low = 1 level, high = 2 levels, critical -> observer; several open
breaches floor at advisor, or at observer when one is critical.
"""

from __future__ import annotations

from dataclasses import fields

import pytest
import structlog

from nthlayer_workers.measure.governance.ratchet import (
    AUTONOMY_LADDER,
    Reaction,
    Reactions,
)

_REACTION_VARS = {
    "low": "MEASURE_AUTONOMY_LOW",
    "high": "MEASURE_AUTONOMY_HIGH",
    "critical": "MEASURE_AUTONOMY_CRITICAL",
    "multiple": "MEASURE_AUTONOMY_MULTIPLE",
    "multiple_critical": "MEASURE_AUTONOMY_MULTIPLE_CRITICAL",
}


_FIELDS = ["critical", "high", "low", "multiple", "multiple_critical"]


def test_every_reaction_has_a_variable():
    assert sorted(_REACTION_VARS) == _FIELDS == sorted(f.name for f in fields(Reactions))


@pytest.fixture(autouse=True)
def _no_ratchet_env(monkeypatch):
    for name in _REACTION_VARS.values():
        monkeypatch.delenv(name, raising=False)


def test_the_ladder_runs_from_most_to_least_autonomy():
    assert AUTONOMY_LADDER == (
        "fully_autonomous", "autonomous", "limited_autonomous", "advisor", "observer")


class TestParse:
    @pytest.mark.parametrize("raw,steps", [("0", 0), ("1", 1), ("2", 2), ("3", 3), ("4", 4)])
    def test_a_number_is_levels_to_drop(self, raw, steps):
        assert Reaction.parse(raw) == Reaction(steps=steps)

    @pytest.mark.parametrize(
        "raw", ["autonomous", "limited_autonomous", "advisor", "observer"])
    def test_a_level_name_is_the_level_to_drop_to(self, raw):
        assert Reaction.parse(raw) == Reaction(level=raw)

    @pytest.mark.parametrize("raw,expected", [
        (" 2 ", Reaction(steps=2)),
        ("Observer", Reaction(level="observer")),
        ("  ADVISOR\n", Reaction(level="advisor")),
    ])
    def test_case_and_surrounding_space_are_ignored(self, raw, expected):
        assert Reaction.parse(raw) == expected

    @pytest.mark.parametrize("raw", [
        "", "   ", "5", "-1", "+1", "1.5", "1e0", "two", "²", "٢",
        # Dropping "to" the top level reduces nothing: 0 says that.
        "fully_autonomous",
        "observer advisor", "obs",
    ])
    def test_anything_else_is_refused(self, raw):
        assert Reaction.parse(raw) is None


class TestApply:
    @pytest.mark.parametrize("current,reaction,expected", [
        ("fully_autonomous", Reaction(steps=1), "autonomous"),
        ("fully_autonomous", Reaction(steps=2), "limited_autonomous"),
        ("fully_autonomous", Reaction(steps=4), "observer"),
        ("advisor", Reaction(steps=1), "observer"),
        # Past the bottom of the ladder: observer.
        ("limited_autonomous", Reaction(steps=4), "observer"),
        ("observer", Reaction(steps=1), "observer"),
        ("autonomous", Reaction(level="observer"), "observer"),
        ("autonomous", Reaction(level="advisor"), "advisor"),
        ("fully_autonomous", Reaction(level="autonomous"), "autonomous"),
        ("fully_autonomous", Reaction(level="limited_autonomous"), "limited_autonomous"),
    ])
    def test_reduces(self, current, reaction, expected):
        assert reaction.apply(current) == expected

    @pytest.mark.parametrize("current,reaction", [
        ("observer", Reaction(level="advisor")),
        ("advisor", Reaction(level="advisor")),
        ("advisor", Reaction(level="autonomous")),
        ("limited_autonomous", Reaction(level="autonomous")),
    ])
    def test_never_raises_autonomy(self, current, reaction):
        assert reaction.apply(current) == current

    @pytest.mark.parametrize("reaction", [
        Reaction(steps=1), Reaction(steps=4), Reaction(level="autonomous"),
        Reaction(level="observer"),
    ])
    def test_an_unknown_level_falls_to_advisor(self, reaction):
        assert reaction.apply("unknown_level") == "advisor"

    @pytest.mark.parametrize("current", [
        "fully_autonomous", "autonomous", "limited_autonomous", "advisor", "observer",
        "unknown_level",
    ])
    def test_no_reaction_leaves_the_level_alone(self, current):
        assert Reaction().apply(current) == current

    @pytest.mark.parametrize("reaction,reduces", [
        (Reaction(), False), (Reaction(steps=0), False),
        (Reaction(steps=1), True), (Reaction(level="autonomous"), True),
    ])
    def test_reduces_flag(self, reaction, reduces):
        assert reaction.reduces is reduces

    @pytest.mark.parametrize("kwargs", [
        {"steps": -1}, {"steps": 5}, {"steps": 1, "level": "advisor"},
        {"level": "fully_autonomous"}, {"level": "bogus"}, {"steps": True},
    ])
    def test_an_impossible_reaction_cannot_be_built(self, kwargs):
        with pytest.raises(ValueError):
            Reaction(**kwargs)


class TestDefaults:
    def test_defaults_are_todays_rules(self):
        assert Reactions() == Reactions(
            low=Reaction(steps=1),
            high=Reaction(steps=2),
            critical=Reaction(level="observer"),
            multiple=Reaction(level="advisor"),
            multiple_critical=Reaction(level="observer"),
        )

    def test_an_empty_environment_gives_the_defaults(self):
        assert Reactions.from_env() == Reactions()


class TestFromEnv:
    @pytest.mark.parametrize("field", _FIELDS)
    def test_each_variable_sets_its_own_reaction_and_no_other(self, monkeypatch, field):
        # 3 is no default, so the changed field is told apart from all others.
        monkeypatch.setenv(_REACTION_VARS[field], "3")
        got = Reactions.from_env()
        for name in _REACTION_VARS:
            expected = Reaction(steps=3) if name == field else getattr(Reactions(), name)
            assert getattr(got, name) == expected

    @pytest.mark.parametrize("field", _FIELDS)
    def test_a_level_name_is_accepted_for_every_reaction(self, monkeypatch, field):
        monkeypatch.setenv(_REACTION_VARS[field], "limited_autonomous")
        assert getattr(Reactions.from_env(), field) == Reaction(level="limited_autonomous")

    @pytest.mark.parametrize("field", _FIELDS)
    @pytest.mark.parametrize("raw", ["", "9", "bogus", "fully_autonomous"])
    def test_an_invalid_value_keeps_the_default(self, monkeypatch, field, raw):
        monkeypatch.setenv(_REACTION_VARS[field], raw)
        assert Reactions.from_env() == Reactions()

    def test_an_invalid_value_does_not_cost_the_valid_ones(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_CRITICAL", "advisor")
        monkeypatch.setenv("MEASURE_AUTONOMY_HIGH", "bogus")
        monkeypatch.setenv("MEASURE_AUTONOMY_LOW", "3")
        monkeypatch.setenv("MEASURE_AUTONOMY_MULTIPLE", "9")
        monkeypatch.setenv("MEASURE_AUTONOMY_MULTIPLE_CRITICAL", "4")
        assert Reactions.from_env() == Reactions(
            low=Reaction(steps=3), critical=Reaction(level="advisor"),
            multiple_critical=Reaction(steps=4),
        )

    @pytest.mark.parametrize("field,default", [
        ("low", "1"), ("high", "2"), ("critical", "observer"),
        ("multiple", "advisor"), ("multiple_critical", "observer"),
    ])
    def test_an_invalid_value_is_warned_about_once(self, monkeypatch, field, default):
        monkeypatch.setenv(_REACTION_VARS[field], "Bogus ")
        with structlog.testing.capture_logs() as logs:
            Reactions.from_env()
        assert logs == [{
            "event": "measure_env_invalid", "log_level": "warning",
            "name": _REACTION_VARS[field], "value": "Bogus ", "default": default,
        }]

    @pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
    def test_a_blank_value_is_unset_and_not_warned_about(self, monkeypatch, raw):
        monkeypatch.setenv("MEASURE_AUTONOMY_HIGH", raw)
        with structlog.testing.capture_logs() as logs:
            assert Reactions.from_env() == Reactions()
        assert logs == []

    def test_a_valid_value_is_not_warned_about(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_HIGH", "advisor")
        with structlog.testing.capture_logs() as logs:
            Reactions.from_env()
        assert logs == []

    def test_zero_switches_one_reaction_off(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_LOW", "0")
        got = Reactions.from_env()
        assert got.low == Reaction() and not got.low.reduces
        assert got.high == Reaction(steps=2)


class TestForBreaches:
    # No reaction here is the one-level drop an unknown severity gets.
    _R = Reactions(
        low=Reaction(steps=2), high=Reaction(steps=3), critical=Reaction(level="advisor"),
        multiple=Reaction(level="limited_autonomous"),
        multiple_critical=Reaction(steps=4),
    )

    @pytest.mark.parametrize("severities,field", [
        (["low"], "low"),
        (["high"], "high"),
        (["critical"], "critical"),
        (["low", "low"], "multiple"),
        (["low", "high"], "multiple"),
        (["high", "high", "high"], "multiple"),
        (["low", "critical"], "multiple_critical"),
        (["critical", "high"], "multiple_critical"),
        (["critical", "critical"], "multiple_critical"),
    ])
    def test_picks_the_reaction(self, severities, field):
        assert self._R.for_breaches(severities) == getattr(self._R, field)

    def test_no_breach_no_reaction(self):
        assert self._R.for_breaches([]) == Reaction()

    def test_an_unknown_single_severity_drops_one_level(self):
        # worker.py's rule before 3g06 ("fallback"): one level, whatever the
        # operator set for the known severities.
        assert self._R.for_breaches(["unheard_of"]) == Reaction(steps=1)
