"""`nthlayer-workers serve` flags reach the modules they configure."""

from __future__ import annotations

import sys
from unittest.mock import patch

import pytest

from nthlayer_workers import cli


class _RecordingRunner:
    """Stands in for ModuleRunner: keeps what is registered, runs nothing."""

    instances: list[_RecordingRunner] = []

    def __init__(self, *args, **kwargs) -> None:
        self.modules: dict[str, object] = {}
        self.intervals: dict[str, float] = {}
        self.kwargs = kwargs
        self.client = kwargs["client"]
        self.state_clients: dict[str, object] = {}
        self.rebuilds: dict[str, object] = {}
        _RecordingRunner.instances.append(self)

    def register(self, module, interval_seconds, client, rebuild) -> None:
        self.modules[module.name] = module
        self.state_clients[module.name] = client
        self.rebuilds[module.name] = rebuild
        self.intervals[module.name] = interval_seconds

    async def run(self) -> None:
        return None


def _serve(*flags: str) -> _RecordingRunner:
    _RecordingRunner.instances.clear()
    with patch.object(sys, "argv", ["nthlayer-workers", "serve", *flags]), \
         patch.object(cli, "ModuleRunner", _RecordingRunner), \
         patch.object(cli, "init_telemetry"):
        cli.main()
    (runner,) = _RecordingRunner.instances
    return runner


def test_the_retrospective_flags_default_to_ten_minutes_and_a_day():
    retro = _serve().modules["learn.retrospective"]

    assert (retro.quiet_minutes, retro.max_age_hours) == (10, 24)


def test_the_retrospective_flags_reach_the_module():
    runner = _serve(
        "--retrospective-quiet-minutes", "2.5", "--retrospective-max-age-hours", "6",
        "--retrospective-interval", "45",
    )

    retro = runner.modules["learn.retrospective"]
    assert (retro.quiet_minutes, retro.max_age_hours) == (2.5, 6.0)
    assert runner.intervals["learn.retrospective"] == 45


@pytest.mark.parametrize("flag", ["--retrospective-quiet-minutes", "--retrospective-max-age-hours"])
def test_a_retrospective_flag_must_be_a_number(flag):
    with pytest.raises(SystemExit) as exc_info:
        _serve(flag, "soon")

    assert exc_info.value.code == 2


def test_the_expiry_cap_is_100_unless_set():
    assert _serve().modules["learn.outcome"].max_expiries_per_cycle == 100


def test_the_expiry_cap_can_be_one():
    assert _serve("--max-expiries-per-cycle", "1").modules[
        "learn.outcome"].max_expiries_per_cycle == 1


@pytest.mark.parametrize("cap", ["0", "-1", "1.5", "all"])
def test_an_expiry_cap_that_expires_nothing_is_refused(cap, capsys):
    with pytest.raises(SystemExit) as exc_info:
        _serve("--max-expiries-per-cycle", cap)

    assert exc_info.value.code == 2
    assert ("argument --max-expiries-per-cycle: must be a whole number, 1 or more, "
            f"got {cap!r}") in capsys.readouterr().err


# ---------------------------------------------------------------------------
# --modules [opensrm-xko6]
# ---------------------------------------------------------------------------

# Every module serve runs, by the component_state key it saves under. Saved
# state is read back by these names, so they are fixed.
_ALL_MODULES = {
    "observe.collect", "observe.drift", "observe.topology",
    "correlate", "correlate.topology", "correlate.contract",
    "learn.outcome", "learn.retrospective", "measure", "respond",
}
assert sorted(_ALL_MODULES)  # parametrized over below: empty would test nothing


def test_every_module_runs_by_default():
    assert set(_serve().modules) == _ALL_MODULES


@pytest.mark.parametrize("name", sorted(_ALL_MODULES))
def test_every_module_can_be_replaced_once_its_lease_is_lost(name):
    runner = _serve("--retrospective-quiet-minutes", "2.5")
    first, again = runner.modules[name], runner.rebuilds[name]()
    assert (type(again), again.name, again is first) == (type(first), name, False)
    assert again.client is runner.state_clients[name]
    if name == "learn.retrospective":
        assert again.quiet_minutes == 2.5  # built from the same flags


@pytest.mark.parametrize("selection,expected", [
    ("respond", {"respond"}),
    ("learn.outcome", {"learn.outcome"}),
    # A component name is all of its modules: the decision's own example.
    ("respond,learn", {"respond", "learn.outcome", "learn.retrospective"}),
    ("observe", {"observe.collect", "observe.drift", "observe.topology"}),
    # "correlate" is the component. Its session module, which saves under that
    # same name, is selected as correlate.session.
    ("correlate", {"correlate", "correlate.topology", "correlate.contract"}),
    ("correlate.session", {"correlate"}),
    (" measure , respond ", {"measure", "respond"}),
    ("learn,learn.outcome,learn", {"learn.outcome", "learn.retrospective"}),
])
def test_modules_selects_by_module_or_component(selection, expected):
    assert set(_serve("--modules", selection).modules) == expected


@pytest.mark.parametrize("selection", ["", ",", "respond,", "respnd", "respond,nope", "Respond",
                                       "correlate.", "learn.*"])
def test_a_selection_serve_does_not_know_is_refused(selection):
    with pytest.raises(SystemExit) as exc_info:
        _serve("--modules", selection)

    assert exc_info.value.code == 2


def test_a_refused_selection_names_every_module_and_component(capsys):
    with pytest.raises(SystemExit):
        _serve("--modules", "respnd")

    refused, names = capsys.readouterr().err.strip().split("; modules: ")
    assert refused.endswith("no module or component 'respnd'")
    modules, components = names.split("; components: ")
    assert modules.split(", ") == list(cli.SERVE_MODULES)
    assert components.split(", ") == ["observe", "correlate", "learn"]
    for name in (*modules.split(", "), *components.split(", ")):
        assert _serve("--modules", name).modules


def test_help_names_every_module_and_component(capsys):
    with pytest.raises(SystemExit):
        _serve("--help")

    said = " ".join(capsys.readouterr().out.split())
    assert f"modules: {', '.join(cli.SERVE_MODULES)}; components: observe, correlate, learn" in said


def test_the_leases_have_a_client_of_their_own_that_does_not_retry():
    runner = _serve("--core-url", "http://core:9")
    lease_client = runner.kwargs["lease_client"]

    assert (lease_client.base_url, lease_client.max_retries) == ("http://core:9", 0)
    others = [runner.client, *runner.state_clients.values()]
    assert all(client is not lease_client and client.max_retries > 0 for client in others)


@pytest.mark.parametrize("name", ["correlate", "respond", "learn.retrospective"])
def test_a_module_that_follows_the_feed_gives_it_its_own_name(name):
    assert _serve().modules[name]._feed._module == name


def test_a_module_not_selected_is_not_built():
    # Building one reads its environment and can refuse it, which must not
    # stop a process that does not run that module.
    from nthlayer_workers.measure import worker as measure_worker

    with patch.object(measure_worker, "MeasureModule", side_effect=AssertionError("built")):
        assert set(_serve("--modules", "respond").modules) == {"respond"}


def test_a_selected_module_keeps_its_interval():
    runner = _serve("--modules", "correlate.session,respond",
                    "--correlate-interval", "7", "--respond-interval", "11")

    assert runner.intervals == {"correlate": 7, "respond": 11}


def test_each_name_help_lists_selects_that_module_alone():
    for name in ("observe.collect", "observe.drift", "observe.topology", "correlate.session",
                 "correlate.topology", "correlate.contract", "learn.outcome", "learn.retrospective",
                 "measure", "respond"):
        key = "correlate" if name == "correlate.session" else name
        assert list(_serve("--modules", name).modules) == [key]


def test_every_flag_reaches_its_own_module():
    intervals = {
        "observe.collect": ("--collect-interval", 101),
        "observe.drift": ("--drift-interval", 102),
        "observe.topology": ("--topology-interval", 103),
        "correlate": ("--correlate-interval", 104),
        "correlate.topology": ("--topology-drift-interval", 105),
        "correlate.contract": ("--contract-interval", 106),
        "learn.outcome": ("--outcome-interval", 107),
        "learn.retrospective": ("--retrospective-interval", 108),
        "measure": ("--measure-interval", 109),
        "respond": ("--respond-interval", 110),
    }
    runner = _serve(
        *(str(part) for flag in intervals.values() for part in flag),
        "--core-url", "http://core:1", "--prometheus-url", "http://prom:2",
        "--tempo-endpoint", "http://tempo:3", "--instance-id", "split-a",
        "--change-lookback-seconds", "201", "--change-skew-seconds", "202",
        "--expiry-threshold-days", "203", "--min-resolution-age-hours", "204",
        "--max-expiries-per-cycle", "205",
    )
    modules = runner.modules
    assert runner.intervals == {name: seconds for name, (_, seconds) in intervals.items()}
    assert runner.kwargs["core_url"] == "http://core:1"
    assert runner.kwargs["instance_id"] == "split-a"
    assert {c.base_url for c in (runner.client, *runner.state_clients.values())} == {"http://core:1"}
    assert {name: m.prometheus_url for name, m in modules.items() if hasattr(m, "prometheus_url")} == {
        name: "http://prom:2" for name in
        ("observe.collect", "observe.drift", "observe.topology", "correlate.contract", "measure")}
    assert modules["correlate.topology"].trace_backend.endpoint == "http://tempo:3"
    session, outcome = modules["correlate"], modules["learn.outcome"]
    assert (session.change_lookback_seconds, session.change_skew_seconds) == (201, 202)
    assert (outcome.expiry_threshold_days, outcome.minimum_resolution_age_hours) == (203, 204)
    assert outcome.max_expiries_per_cycle == 205
    assert modules["respond"].config.cycle_interval_seconds == 110


def test_the_tempo_endpoint_gives_topology_its_traces():
    from nthlayer_workers.correlate.traces.tempo import TempoTraceBackend

    assert _serve().modules["correlate.topology"].trace_backend is None
    runner = _serve("--tempo-endpoint", "http://tempo:3200")
    assert isinstance(runner.modules["correlate.topology"].trace_backend, TempoTraceBackend)


def test_each_module_has_its_own_core_client():
    """CoreAPIClient closes its connections when a call cannot connect, which
    fails every other call in flight on the same client. Modules now run at
    the same time, so they do not share one."""
    runner = _serve()

    clients = {name: module.client for name, module in runner.modules.items()}
    assert len({id(c) for c in clients.values()}) == len(clients) == len(_ALL_MODULES)
    # The runner saves and restores each one's state through the same client,
    # and keeps its own for the heartbeat.
    assert all(runner.state_clients[name] is client for name, client in clients.items())
    assert all(client is not runner.client for client in clients.values())
