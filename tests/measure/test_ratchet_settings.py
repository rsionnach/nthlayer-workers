"""MeasureModule under the autonomy ratchet's operator settings (opensrm-3g06).

Which signals feed the ratchet (MEASURE_SLO_AUTONOMY beside
MEASURE_THRESHOLD_AUTONOMY) and how far each kind of breach moves it
(MEASURE_AUTONOMY_*). With nothing set, behaviour is what it was before.

Manifest entries are a subset of what core's /manifests serves, holding the
keys measure reads: `slos` entries with name / target (0-100) /
judgment_type / window / indicator_query (core also sends slo_type, and
team, tier, namespace, source_format and dependencies per manifest), and
`judgment_thresholds` entries as in tests/measure/thresholds. Severity comes
from budget consumption against target 98.5 (budget 1.5 points): an SLI of
0.98 consumes 33% (low), 0.92 consumes 433% (high), 0.80 consumes 1233%
(critical).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
import structlog
from nthlayer_common.api_client import APIResult

from nthlayer_workers.measure.governance.ratchet import Reaction, Reactions
from nthlayer_workers.measure.worker import MeasureModule

_ALL_VARS = (
    "MEASURE_SLO_AUTONOMY", "MEASURE_THRESHOLD_AUTONOMY",
    "MEASURE_AUTONOMY_LOW", "MEASURE_AUTONOMY_HIGH", "MEASURE_AUTONOMY_CRITICAL",
    "MEASURE_AUTONOMY_MULTIPLE", "MEASURE_AUTONOMY_MULTIPLE_CRITICAL",
)
_LOW, _HIGH, _CRITICAL, _HEALTHY = 0.98, 0.92, 0.80, 0.99
_CAL = {"type": "calibration", "measurement": {"bins": 10, "window": "30d"},
        "bounds": {"maximum_expected_calibration_error": 0.05}}
_ECE_BREACH = {"data": {"result": [{"value": [0, "0.2"]}]}}


class _Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class _World:
    """One service, `svc`, whose SLOs' SLI values the test sets by name."""

    def __init__(self, *, thresholds=False):
        self.sli: dict[str, float] = {}
        self.thresholds = thresholds
        self.verdicts: list[dict] = []
        self.client = AsyncMock()
        self.client.get_manifests = AsyncMock(side_effect=self._manifests)
        self.client.submit_assessment = AsyncMock(
            return_value=APIResult(ok=True, status_code=201, data={}))
        self.client.submit_verdict = AsyncMock(side_effect=self._submit)
        self.provider = AsyncMock()
        self.provider.get_sli_value = AsyncMock(side_effect=lambda query: self.sli[query])
        self.provider.query = AsyncMock(return_value=_ECE_BREACH)
        self.provider.aclose = AsyncMock()
        self.clock = _Clock()

    def _manifests(self):
        return APIResult(ok=True, status_code=200, data=[{
            "name": "svc", "type": "ai-gate",
            "judgment_thresholds": [_CAL] if self.thresholds else [],
            "slos": [
                {"name": name, "target": 98.5, "judgment_type": "reversal_rate",
                 "window": "30d", "indicator_query": name}
                for name in self.sli
            ],
        }])

    def _submit(self, event):
        self.verdicts.append(event["data"])
        return APIResult(ok=True, status_code=201, data={})

    def module(self, **kwargs) -> MeasureModule:
        return MeasureModule(client=self.client, prometheus_url="http://p",
                             clock=self.clock, **kwargs)

    async def cycle(self, module: MeasureModule) -> None:
        with patch("nthlayer_workers.measure.worker.PrometheusProvider",
                   return_value=self.provider):
            await module.process_cycle()

    def of_type(self, verdict_type: str) -> list[dict]:
        return [v for v in self.verdicts if v["type"] == verdict_type]

    def changes(self) -> list[dict]:
        return self.of_type("autonomy_change")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ALL_VARS:
        monkeypatch.delenv(name, raising=False)


def _level(module: MeasureModule) -> str:
    return module._autonomy_levels.get("svc", "fully_autonomous")


# ---------------------------------------------------------------------------
# Reading the settings
# ---------------------------------------------------------------------------


class TestSettingsAreRead:
    def test_nothing_set(self):
        m = _World().module()
        assert m.slo_autonomy is True
        assert m.threshold_autonomy is False
        assert m.reactions == Reactions()

    @pytest.mark.parametrize("raw", ["off", "OFF", "false", "0", "no", "No", " off "])
    def test_slo_signal_off(self, monkeypatch, raw):
        monkeypatch.setenv("MEASURE_SLO_AUTONOMY", raw)
        with structlog.testing.capture_logs() as logs:
            assert _World().module().slo_autonomy is False
        assert logs == []

    @pytest.mark.parametrize("raw", ["", "  ", "on", "ON", "1", "true", "yes", " yes "])
    def test_slo_signal_stays_on(self, monkeypatch, raw):
        monkeypatch.setenv("MEASURE_SLO_AUTONOMY", raw)
        with structlog.testing.capture_logs() as logs:
            assert _World().module().slo_autonomy is True
        assert logs == []

    @pytest.mark.parametrize("raw", ["disabled", "n", "2", "of f", " Nope "])
    def test_an_unrecognised_value_keeps_the_signal_on_and_warns(self, monkeypatch, raw):
        """Opensrm-3g06 gate: `no` used to read as on, silently. A value that
        is neither an on word nor an off word leaves the ratchet fed (the
        default, and the direction that does not grant autonomy) and says so."""
        monkeypatch.setenv("MEASURE_SLO_AUTONOMY", raw)
        with structlog.testing.capture_logs() as logs:
            assert _World().module().slo_autonomy is True
        assert logs == [{
            "event": "measure_env_invalid", "log_level": "warning",
            "name": "MEASURE_SLO_AUTONOMY", "value": raw, "default": "on",
        }]

    @pytest.mark.parametrize("raw", ["no", "disabled"])
    def test_the_retention_switch_reads_as_it_did(self, monkeypatch, raw):
        """MEASURE_RETENTION_CHECK is not part of this change: only
        off / false / 0 disable it, and it logs nothing."""
        monkeypatch.setenv("MEASURE_RETENTION_CHECK", raw)
        with structlog.testing.capture_logs() as logs:
            assert _World().module().retention_check is True
        assert logs == []

    def test_reactions_come_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_HIGH", "advisor")
        assert _World().module().reactions.high == Reaction(level="advisor")

    def test_the_slo_switch_does_not_move_the_threshold_switch(self, monkeypatch):
        monkeypatch.setenv("MEASURE_SLO_AUTONOMY", "off")
        m = _World().module()
        assert (m.slo_autonomy, m.threshold_autonomy) == (False, False)


# ---------------------------------------------------------------------------
# Reaction mapping
# ---------------------------------------------------------------------------


class TestDefaultReactions:
    @pytest.mark.parametrize("sli,expected", [
        (_LOW, "autonomous"), (_HIGH, "limited_autonomous"), (_CRITICAL, "observer"),
    ])
    async def test_single_breach(self, sli, expected):
        w = _World()
        w.sli = {"a": sli}
        m = w.module()
        await w.cycle(m)
        assert _level(m) == expected
        assert [c["metadata"]["custom"]["new_level"] for c in w.changes()] == [expected]

    @pytest.mark.parametrize("second,expected", [(_LOW, "advisor"), (_CRITICAL, "observer")])
    async def test_several_breaches(self, second, expected):
        w = _World()
        w.sli = {"a": _LOW, "b": second}
        m = w.module()
        await w.cycle(m)
        assert _level(m) == expected
        assert [c["metadata"]["custom"]["breaching_slo_count"] for c in w.changes()] == [2]


class TestConfiguredReactions:
    @pytest.mark.parametrize("var,sli,value,expected", [
        ("MEASURE_AUTONOMY_LOW", _LOW, "3", "advisor"),
        ("MEASURE_AUTONOMY_LOW", _LOW, "observer", "observer"),
        ("MEASURE_AUTONOMY_HIGH", _HIGH, "1", "autonomous"),
        ("MEASURE_AUTONOMY_HIGH", _HIGH, "advisor", "advisor"),
        ("MEASURE_AUTONOMY_CRITICAL", _CRITICAL, "1", "autonomous"),
        ("MEASURE_AUTONOMY_CRITICAL", _CRITICAL, "limited_autonomous", "limited_autonomous"),
    ])
    async def test_single_breach(self, monkeypatch, var, sli, value, expected):
        monkeypatch.setenv(var, value)
        w = _World()
        w.sli = {"a": sli}
        m = w.module()
        await w.cycle(m)
        assert _level(m) == expected
        change, = w.changes()
        assert (change["metadata"]["custom"]["previous_level"], change["metadata"]["custom"]["new_level"]) == (
            "fully_autonomous", expected)

    @pytest.mark.parametrize("var,second,value,expected", [
        ("MEASURE_AUTONOMY_MULTIPLE", _HIGH, "1", "autonomous"),
        ("MEASURE_AUTONOMY_MULTIPLE", _HIGH, "observer", "observer"),
        ("MEASURE_AUTONOMY_MULTIPLE_CRITICAL", _CRITICAL, "1", "autonomous"),
        ("MEASURE_AUTONOMY_MULTIPLE_CRITICAL", _CRITICAL, "advisor", "advisor"),
    ])
    async def test_several_breaches(self, monkeypatch, var, second, value, expected):
        monkeypatch.setenv(var, value)
        w = _World()
        w.sli = {"a": _LOW, "b": second}
        m = w.module()
        await w.cycle(m)
        assert _level(m) == expected

    def test_a_breach_with_no_recorded_severity_is_high(self):
        """worker.py's rule before 3g06: `_breach_severities.get(key, "high")`."""
        m = _World().module(reactions=Reactions(
            low=Reaction(steps=1), high=Reaction(steps=3), critical=Reaction(steps=4)))
        assert m._breach_severities == {}
        assert m._compute_governance(["svc:a"]) == Reaction(steps=3)

    async def test_a_setting_for_one_severity_leaves_the_others(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_LOW", "observer")
        w = _World()
        w.sli = {"a": _HIGH}
        m = w.module()
        await w.cycle(m)
        assert _level(m) == "limited_autonomous"

    async def test_reactions_can_be_passed_in(self):
        w = _World()
        w.sli = {"a": _HIGH}
        m = w.module(reactions=Reactions(high=Reaction(steps=3)))
        await w.cycle(m)
        assert _level(m) == "advisor"

    async def test_a_threshold_breach_takes_the_high_reaction(self, monkeypatch):
        monkeypatch.setenv("MEASURE_THRESHOLD_AUTONOMY", "on")
        monkeypatch.setenv("MEASURE_AUTONOMY_HIGH", "1")
        w = _World(thresholds=True)
        m = w.module()
        await w.cycle(m)
        assert _level(m) == "autonomous"


class TestReactionOfZero:
    """0 for a kind of breach: decided, and autonomy left alone."""

    async def test_no_change_and_no_verdict(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_HIGH", "0")
        w = _World()
        w.sli = {"a": _HIGH}
        m = w.module()
        await w.cycle(m)
        assert len(w.of_type("quality_breach")) == 1
        assert w.changes() == []
        assert m._autonomy_levels == {}
        decision = m._breach_decisions["svc:a"]
        assert decision["decided"] is True
        assert decision["autonomy_action"] == "no_change"

    async def test_a_reducing_reaction_records_reduced(self):
        w = _World()
        w.sli = {"a": _HIGH}
        m = w.module()
        await w.cycle(m)
        assert m._breach_decisions["svc:a"]["autonomy_action"] == "reduced"

    async def test_the_open_breach_is_not_decided_again(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_HIGH", "0")
        w = _World()
        w.sli = {"a": _HIGH}
        m = w.module()
        await w.cycle(m)
        first = dict(m._breach_decisions["svc:a"])
        await w.cycle(m)
        assert m._breach_decisions["svc:a"] == first
        assert w.changes() == []

    async def test_it_still_counts_as_an_open_breach(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_LOW", "0")
        w = _World()
        w.sli = {"a": _LOW}
        m = w.module()
        await w.cycle(m)
        w.sli["b"] = _LOW
        await w.cycle(m)
        change, = w.changes()
        assert change["metadata"]["custom"]["breaching_slo_count"] == 2
        assert _level(m) == "advisor"

    async def test_an_unknown_level_is_left_alone(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_HIGH", "0")
        w = _World()
        w.sli = {"a": _HIGH}
        m = w.module()
        m._autonomy_levels = {"svc": "custom_level"}
        await w.cycle(m)
        assert m._autonomy_levels == {"svc": "custom_level"}


# ---------------------------------------------------------------------------
# One-way, and re-arm on recovery (unchanged by the settings)
# ---------------------------------------------------------------------------


class TestRecoveryAndRebreach:
    async def test_recovery_does_not_restore_and_a_new_breach_reduces_again(self):
        w = _World()
        w.sli = {"a": _LOW}
        m = w.module()
        await w.cycle(m)
        assert _level(m) == "autonomous"
        w.sli["a"] = _HEALTHY
        await w.cycle(m)
        assert _level(m) == "autonomous"            # one-way
        assert "svc:a" not in m._breach_decisions   # re-armed
        w.sli["a"] = _LOW
        await w.cycle(m)
        assert _level(m) == "limited_autonomous"
        assert [(c["metadata"]["custom"]["previous_level"], c["metadata"]["custom"]["new_level"]) for c in w.changes()] == [
            ("fully_autonomous", "autonomous"), ("autonomous", "limited_autonomous")]
        assert len(w.of_type("quality_breach")) == 2

    async def test_the_same_with_a_configured_reaction(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_LOW", "2")
        w = _World()
        w.sli = {"a": _LOW}
        m = w.module()
        for sli in (_LOW, _HEALTHY, _LOW):
            w.sli["a"] = sli
            await w.cycle(m)
        assert [c["metadata"]["custom"]["new_level"] for c in w.changes()] == ["limited_autonomous", "observer"]

    async def test_a_level_reaction_above_the_current_level_never_raises_it(self, monkeypatch):
        monkeypatch.setenv("MEASURE_AUTONOMY_LOW", "autonomous")
        w = _World()
        w.sli = {"a": _LOW}
        m = w.module()
        m._autonomy_levels = {"svc": "advisor"}
        await w.cycle(m)
        assert _level(m) == "advisor"


# ---------------------------------------------------------------------------
# Signal toggles
# ---------------------------------------------------------------------------


class TestSloSignalOff:
    async def test_a_breach_is_reported_and_autonomy_is_left_alone(self, monkeypatch):
        monkeypatch.setenv("MEASURE_SLO_AUTONOMY", "off")
        w = _World()
        w.sli = {"a": _CRITICAL}
        m = w.module()
        await w.cycle(m)
        await w.cycle(m)
        breach, = w.of_type("quality_breach")
        assert breach["metadata"]["custom"]["severity"] == "critical"
        assert w.changes() == []
        assert m._autonomy_levels == {}
        assert m._breach_decisions == {}
        assert m._slo_status == {"svc:a": "breach"}

    async def test_both_signals_off_never_reduces(self, monkeypatch):
        monkeypatch.setenv("MEASURE_SLO_AUTONOMY", "off")
        w = _World(thresholds=True)
        w.sli = {"a": _HIGH, "b": _CRITICAL}
        m = w.module()
        await w.cycle(m)
        assert len(w.of_type("quality_breach")) == 3   # two SLOs and the threshold
        assert w.changes() == []
        assert m._autonomy_levels == {}

    async def test_a_threshold_breach_is_judged_alone(self, monkeypatch):
        """Open SLO breaches do not make it a several-breaches case."""
        monkeypatch.setenv("MEASURE_SLO_AUTONOMY", "off")
        monkeypatch.setenv("MEASURE_THRESHOLD_AUTONOMY", "on")
        w = _World(thresholds=True)
        w.sli = {"a": _CRITICAL}
        m = w.module()
        await w.cycle(m)
        change, = w.changes()
        assert change["metadata"]["custom"]["breaching_slo_count"] == 1
        assert _level(m) == "limited_autonomous"       # one high breach: 2 levels
        # Its lineage is the threshold's breach verdict only.
        threshold_breach, = (
            v for v in w.of_type("quality_breach") if "threshold_key" in v["metadata"]["custom"])
        # Named twice until core reads relations (opensrm-hq2z): as chain
        # lineage, and as the cause relation.
        assert change["parent_ids"] == [threshold_breach["id"]]
        assert change["relations"] == [
            {"kind": "cause", "id": threshold_breach["id"], "target_kind": "verdict"}]
        assert "svc:a" not in m._breach_decisions

    async def test_recovery_forgets_the_breach(self, monkeypatch):
        monkeypatch.setenv("MEASURE_SLO_AUTONOMY", "off")
        w = _World()
        w.sli = {"a": _HIGH}
        m = w.module()
        await w.cycle(m)
        assert m._slo_ungoverned == {"svc:a"}
        assert m._breach_severities == {"svc:a": "high"}
        w.sli["a"] = _HEALTHY
        await w.cycle(m)
        assert m._slo_ungoverned == set()
        assert m._breach_severities == {}


class TestSloSignalTurnedOn:
    """A restart with the signal back on, over state saved while it was off."""

    async def _restarted(self, w: _World, m: MeasureModule, **kwargs) -> MeasureModule:
        again = w.module(**kwargs)
        await again.restore_state(await m.get_state())
        return again

    async def test_a_breach_opened_while_off_does_not_count(self):
        w = _World()
        w.sli = {"a": _CRITICAL}
        off = w.module(slo_autonomy=False)
        await w.cycle(off)
        on = await self._restarted(w, off)
        assert on.slo_autonomy is True
        await w.cycle(on)
        assert w.changes() == []                       # not ratcheted on enabling
        w.sli["b"] = _LOW
        await w.cycle(on)
        change, = w.changes()
        assert change["metadata"]["custom"]["breaching_slo_count"] == 1   # judged alone: low
        assert _level(on) == "autonomous"
        assert "svc:a" not in on._breach_decisions

    async def test_it_counts_again_from_its_next_breach(self):
        w = _World()
        w.sli = {"a": _HIGH}
        off = w.module(slo_autonomy=False)
        await w.cycle(off)
        on = await self._restarted(w, off)
        w.sli["a"] = _HEALTHY
        await w.cycle(on)
        w.sli["a"] = _HIGH
        await w.cycle(on)
        assert _level(on) == "limited_autonomous"
        assert len(w.changes()) == 1

    async def test_a_breach_governed_before_it_went_off_counts_again(self):
        w = _World()
        w.sli = {"a": _LOW}
        first = w.module()
        await w.cycle(first)                           # governed: autonomous
        off = await self._restarted(w, first, slo_autonomy=False)
        w.sli["b"] = _LOW
        await w.cycle(off)                             # b opens while off
        assert len(w.changes()) == 1
        assert off._slo_ungoverned == {"svc:b"}
        on = await self._restarted(w, off)
        w.sli["c"] = _LOW
        await w.cycle(on)
        last = w.changes()[-1]
        assert last["metadata"]["custom"]["breaching_slo_count"] == 2     # a and c, not b
        assert _level(on) == "advisor"

    async def test_while_off_a_governed_slo_breach_stops_counting(self):
        w = _World(thresholds=False)
        w.sli = {"a": _LOW}
        first = w.module()
        await w.cycle(first)
        off = await self._restarted(w, first, slo_autonomy=False, threshold_autonomy=True)
        w.thresholds = True
        w.clock.t += 900                               # the next threshold run is due
        await w.cycle(off)
        _, last = w.changes()
        assert last["metadata"]["custom"]["breaching_slo_count"] == 1     # the threshold alone
        assert _level(off) == "advisor"                     # autonomous, then one high: 2 levels
        assert off._breach_decisions["svc:a"]["decided"] is True   # kept for when it is on again


class TestUngovernedState:
    async def test_round_trip(self):
        w = _World()
        w.sli = {"a": _HIGH, "b": _HIGH}
        m = w.module(slo_autonomy=False)
        await w.cycle(m)
        state = await m.get_state()
        assert state["slo_ungoverned"] == ["svc:a", "svc:b"]
        again = w.module()
        await again.restore_state(state)
        assert again._slo_ungoverned == {"svc:a", "svc:b"}

    async def test_state_from_before_the_setting_has_none(self):
        m = _World().module()
        await m.restore_state({"slo_status": {"svc:a": "breach"}})
        assert m._slo_ungoverned == set()
        assert (await m.get_state())["slo_ungoverned"] == []

    @pytest.mark.parametrize("raw,expected", [
        (None, set()), ("svc:a", set()), ({"svc:a": 1}, set()), (7, set()),
        (["svc:a", 7, None], {"svc:a"}),
        ([["svc:a"], {"svc:a": 1}, "svc:a"], {"svc:a"}),   # unhashable entries
        # Only SLOs restored as in breach: a healthy or unknown key is dropped.
        (["svc:a", "svc:healthy", "svc:gone"], {"svc:a"}),
    ])
    async def test_a_corrupt_value_is_coerced(self, raw, expected):
        m = _World().module()
        await m.restore_state({
            "slo_status": {"svc:a": "breach", "svc:healthy": "healthy"},
            "slo_ungoverned": raw,
        })
        assert m._slo_ungoverned == expected

    @pytest.mark.parametrize("slo_status", [["svc:a"], "svc:a", 7, None])
    async def test_a_corrupt_slo_status_leaves_nothing_ungoverned(self, slo_status):
        m = _World().module()
        await m.restore_state({"slo_status": slo_status, "slo_ungoverned": ["svc:a"]})
        assert m._slo_ungoverned == set()

    async def test_the_saved_list_is_sorted(self):
        w = _World()
        names = ["h", "c", "f", "a", "g", "b", "e", "d", "j", "i"]
        w.sli = {name: _HIGH for name in names}
        m = w.module(slo_autonomy=False)
        await w.cycle(m)
        assert (await m.get_state())["slo_ungoverned"] == [
            f"svc:{name}" for name in sorted(names)]

    async def test_with_the_signal_on_nothing_is_ungoverned(self):
        w = _World()
        w.sli = {"a": _HIGH}
        m = w.module()
        await w.cycle(m)
        assert m._slo_ungoverned == set()
        assert (await m.get_state())["slo_ungoverned"] == []
