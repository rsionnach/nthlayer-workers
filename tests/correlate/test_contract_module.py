"""correlate.contract: what a service promises its callers, against what
Prometheus measured [opensrm-rgab5].

The measured side is the error budget nthlayer-generate writes for each SLO
(``slo:error_budget_remaining:ratio``), read by observe's collector: the good
ratio over the SLO's own window.
"""
from __future__ import annotations

import copy
import re
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from nthlayer_common.api_client import APIResult
from nthlayer_common.cloudevents import wrap_assessment
from nthlayer_common.providers.prometheus import PrometheusProviderError
from structlog.testing import capture_logs

from nthlayer_workers.correlate.worker import CorrelateContractModule
from nthlayer_workers.runner import WorkerModule

# A manifest as core serves it (nthlayer-core catalogue.py ``manifest_to_dict``),
# from the v2 shapes in opensrm spec/v2/examples: SLOs named for their service,
# each a good/total pair whose own query is a five minute rate.
GOOD = 'sum(rate(http_requests_total{service="payment-api",status!~"5.."}[5m]))'
TOTAL = 'sum(rate(http_requests_total{service="payment-api"}[5m]))'
AVAILABILITY = {
    "name": "payment-availability", "target": 99.95, "slo_type": "availability", "window": "30d",
    "indicator_query": f"({GOOD}) / ({TOTAL})", "good_query": GOOD, "total_query": TOTAL,
}
SERVED = 'sum(rate(http_request_duration_seconds_count{service="payment-api"}[5m]))'
FAST = 'sum(rate(http_request_duration_seconds_bucket{service="payment-api",le="0.5"}[5m]))'
LATENCY = {
    "name": "payment-latency-p99", "target": 99.0, "slo_type": "latency", "window": "30d",
    "indicator_query": f"({FAST}) / ({SERVED})", "good_query": FAST, "total_query": SERVED,
}
# A judgment SLO loads with slo_type "availability" (common models.py).
JUDGMENT = {
    "name": "payment-reversal", "target": 95.0, "slo_type": "availability", "window": "30d",
    "judgment_type": "reversal_rate",
}
OTHER_KINDS = [LATENCY, JUDGMENT, *(AVAILABILITY | {"name": kind, "slo_type": kind}
                                    for kind in ("error_rate", "throughput", "custom"))]
PAYMENT_API = {
    "name": "payment-api", "team": "payments", "tier": "critical", "type": "api",
    "namespace": "default", "source_format": "opensrm_v2",
    "slos": [AVAILABILITY, LATENCY], "judgment_thresholds": [], "dependencies": [],
    "contracts": [{"name": "payments-v1",
                   "promise": {"availability": 0.999, "latency_p99": None}}],
}


def _manifest(*, slos=None, promise=None, **changes) -> dict:
    manifest = copy.deepcopy(PAYMENT_API) | changes
    if slos is not None:
        manifest["slos"] = copy.deepcopy(slos)
    if promise is not None:
        manifest["contracts"][0]["promise"] = {
            "availability": None, "latency_p99": None, **promise}
    return manifest


def _budget(good_ratio: float, objective: float) -> dict:
    """An SLO's budget series as generate's rule computes it
    (nthlayer/docs/metrics-contract.md) and Prometheus returns it."""
    remaining = 1 - ((1 - good_ratio) / (1 - objective / 100))
    return {"metric": {"__name__": "slo:error_budget_remaining:ratio",
                       "objective": str(objective)},
            "value": [1767323045.678, str(remaining)]}


# Each of the other kinds far below any promise.
LOW = {slo["name"]: [_budget(0.5, 99.0)] for slo in OTHER_KINDS}


class _World:
    """A core that serves *manifests* and a Prometheus that holds *budgets*,
    ``{slo name: its series, or the error the query raises}``."""

    def __init__(self, manifests, budgets) -> None:
        self.budgets = {
            f'slo:error_budget_remaining:ratio{{service="payment-api",slo="{name}"}}': answer
            for name, answer in budgets.items()}
        self.queries: list[str] = []
        self.client = AsyncMock()
        self.client.get_manifests.return_value = (
            manifests if isinstance(manifests, APIResult)
            else APIResult(ok=True, status_code=200, data=manifests))
        self.client.submit_assessment.return_value = APIResult(
            ok=True, status_code=201, data={"id": "x"})
        self.module = CorrelateContractModule(
            client=self.client, prometheus_url="http://prom:9090")

    async def cycle(self) -> list[dict]:
        """Run one cycle; the assessments sent in it."""
        provider = AsyncMock()

        async def query(promql, time=None):
            self.queries.append(promql)
            answer = self.budgets.get(promql, [])
            if isinstance(answer, Exception):
                raise answer
            return {"status": "success", "data": {"resultType": "vector", "result": answer}}
        provider.query = query
        self.client.submit_assessment.reset_mock()
        with patch("nthlayer_workers.observe.slo.collector.PrometheusProvider",
                   return_value=provider) as opened:
            await self.module.process_cycle()
        assert all(call.args == ("http://prom:9090",) for call in opened.call_args_list)
        self.envelopes = [c.args[0] for c in self.client.submit_assessment.await_args_list]
        return [e["data"] for e in self.envelopes]


def _not_judged(logs) -> list[tuple]:
    events = [e for e in logs if e["event"] == "contract_promise_not_judged"]
    assert all(e["service"] == "payment-api" for e in events)
    return [(e["contract"], e["metric"], e["reason"]) for e in events]


def test_it_is_a_worker_module():
    module = CorrelateContractModule(client=AsyncMock(), prometheus_url="http://prom:9090")
    assert isinstance(module, WorkerModule)
    assert module.name == "correlate.contract"


async def test_it_keeps_no_state():
    module = CorrelateContractModule(client=AsyncMock(), prometheus_url="http://prom:9090")
    await module.restore_state(None)
    assert await module.get_state() == {}


async def test_a_broken_promise_is_reported_with_the_slo_and_its_window():
    slo = AVAILABILITY | {"window": "7d"}
    world = _World([_manifest(slos=[slo])],
                   {"payment-availability": [_budget(0.9985, 99.95)]})
    before = datetime.now(UTC)
    with capture_logs() as logs:
        (sent,) = await world.cycle()
    assert logs == []
    assert (sent["kind"], sent["service"]) == ("contract_divergence", "payment-api")
    assert re.fullmatch(r"cdv-payment-api-[0-9a-f]{8}", sent["id"])
    assert before <= datetime.fromisoformat(sent["created_at"]) <= datetime.now(UTC)
    (envelope,) = world.envelopes
    # Its id and time are new on every call, so they are taken as they are.
    assert envelope == wrap_assessment(sent, component="correlate") | {
        k: envelope[k] for k in ("id", "time") if k in envelope}
    assert sent["data"] == {
        "contract_name": "payments-v1",
        "divergences": [{"metric": "availability", "promised": 0.999, "observed": 0.9985,
                         "slo": "payment-availability", "window": "7d"}],
        "total_promises": 1,
        "divergence_count": 1,
    }
    # The budget only: never the SLO's own query, a five minute rate.
    assert world.queries == [
        'slo:error_budget_remaining:ratio{service="payment-api",slo="payment-availability"}']


@pytest.mark.parametrize(("promised", "good"), [
    (0.999, 0.9995), (0.999, 0.999), (0.9999, 0.9999), (0.999, 1.0), (1.0, 1.0), (0, 0.0),
])
async def test_a_kept_promise_is_not_reported(promised, good):
    """At exactly the promise too: worked back from its budget, 0.9999 comes
    out a hair lower."""
    world = _World([_manifest(promise={"availability": promised})],
                   {"payment-availability": [_budget(good, 99.95)]})
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert logs == []


@pytest.mark.parametrize(("promised", "good"), [
    (0.999, 0.99896), (1.0, 0.999999), (1.0, 0.9999999),
])
async def test_a_promise_missed_by_little_is_reported(promised, good):
    world = _World([_manifest(promise={"availability": promised})],
                   {"payment-availability": [_budget(good, 99.95)]})
    (sent,) = await world.cycle()
    (divergence,) = sent["data"]["divergences"]
    assert (divergence["promised"], divergence["observed"]) == (promised, good)


async def test_a_changed_objective_is_warned_about_once_not_every_cycle():
    """The rules in Prometheus are older than the manifest."""
    world = _World([_manifest()], {"payment-availability": [_budget(0.9999, 99.9)]})
    with capture_logs() as logs:
        await world.cycle()
        await world.cycle()
    assert len(world.queries) == 2
    assert [e["event"] for e in logs] == ["slo_objective_differs_from_manifest"]


async def test_a_total_outage_breaks_the_promise():
    world = _World([_manifest()], {"payment-availability": [_budget(0.0, 99.95)]})
    (sent,) = await world.cycle()
    assert sent["data"]["divergences"][0]["observed"] == 0.0


@pytest.mark.parametrize("lowest", [0, 1, 2])
async def test_the_lowest_of_several_availability_slos_is_reported(lowest):
    names = ["search", "refund"]
    names.insert(lowest, "checkout")
    windows = {"search": "28d", "checkout": "7d", "refund": "30d"}
    world = _World([_manifest(slos=[AVAILABILITY | {"name": n, "window": windows[n]} for n in names])], {
        "search": [_budget(0.998, 99.95)], "checkout": [_budget(0.99, 99.95)],
        "refund": [_budget(0.9999, 99.95)]})
    (sent,) = await world.cycle()
    assert [(d["slo"], d["observed"], d["window"]) for d in sent["data"]["divergences"]] == [
        ("checkout", 0.99, "7d")]


@pytest.mark.parametrize("queries", [
    {},
    {"bad_query": GOOD.replace("!~", "=~"), "total_query": TOTAL},
], ids=["none", "bad and total"])
async def test_an_slo_served_without_a_query_of_its_own_is_read(queries):
    """opensrm's services/api.yaml is served with no query at all, and an SLO
    given as bad and total has no indicator_query."""
    slo = {k: v for k, v in AVAILABILITY.items() if not k.endswith("_query")} | queries
    world = _World([_manifest(slos=[slo])], {"payment-availability": [_budget(0.99, 99.95)]})
    (sent,) = await world.cycle()
    assert sent["data"]["divergences"][0]["observed"] == 0.99


@pytest.mark.parametrize("other", [
    {"slo_type": "error_rate"}, {"slo_type": "latency"}, {"slo_type": "throughput"},
    {"slo_type": "custom"}, {"slo_type": ""}, {"judgment_type": "reversal_rate"},
], ids=lambda o: next(iter(o.values())) or "no type")
async def test_an_slo_of_another_kind_says_nothing_about_availability(other):
    """opensrm's migration/api-full-v2.yaml has four kinds beside each other."""
    slos = [AVAILABILITY | {"name": "other"} | other, AVAILABILITY]
    world = _World([_manifest(slos=slos)], {
        "other": [_budget(0.5, 99.95)], "payment-availability": [_budget(0.9999, 99.95)]})
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert logs == []
    assert world.queries == [
        'slo:error_budget_remaining:ratio{service="payment-api",slo="payment-availability"}']


async def test_each_service_is_judged_on_its_own_slos():
    other = _manifest(name="search-api", slos=[AVAILABILITY | {"name": "search"}])
    for manifests in ([other, PAYMENT_API], [PAYMENT_API, other]):
        world = _World(manifests, {"payment-availability": [_budget(0.99, 99.95)]})
        with capture_logs() as logs:
            (sent,) = await world.cycle()
        assert sent["service"] == "payment-api"
        assert [(e["event"], e["service"], e["reason"]) for e in logs] == [
            ("contract_promise_not_judged", "search-api", "search: no error budget series")]


@pytest.mark.parametrize(("good", "broken"), [(0.99, ["search"]), (1.0, [])])
async def test_availability_slos_with_the_same_reading_are_judged(good, broken):
    slos = [AVAILABILITY | {"name": name} for name in ("search", "checkout")]
    world = _World([_manifest(slos=slos)], {
        "search": [_budget(good, 99.95)], "checkout": [_budget(good, 99.95)]})
    with capture_logs() as logs:
        sent = await world.cycle()
    assert [d["slo"] for e in sent for d in e["data"]["divergences"]] == broken
    assert logs == []


async def test_one_unreadable_slo_does_not_hide_another_that_breaks_the_promise():
    slos = [AVAILABILITY | {"name": "gone"}, AVAILABILITY]
    world = _World([_manifest(slos=slos)], {"payment-availability": [_budget(0.99, 99.95)]})
    with capture_logs() as logs:
        (sent,) = await world.cycle()
    assert sent["data"]["divergences"][0]["slo"] == "payment-availability"
    # It was judged: broken.
    assert _not_judged(logs) == []


@pytest.mark.parametrize(("slos", "budgets", "reason"), [
    ([], {}, "no availability SLO"),
    (OTHER_KINDS, LOW, "no availability SLO"),
    ([AVAILABILITY], {}, "payment-availability: no error budget series"),
    ([AVAILABILITY], {"payment-availability": PrometheusProviderError("refused")},
     "payment-availability: refused"),
    # Another kind that can be read, and is low, does not stand in for it.
    ([*OTHER_KINDS, AVAILABILITY], LOW, "payment-availability: no error budget series"),
    ([*OTHER_KINDS, AVAILABILITY],
     LOW | {"payment-availability": PrometheusProviderError("refused")},
     "payment-availability: refused"),
    ([AVAILABILITY, AVAILABILITY | {"name": "ok"}], {"ok": [_budget(1.0, 99.95)]},
     "payment-availability: no error budget series"),
    ([AVAILABILITY, AVAILABILITY | {"name": "b"}], {"b": PrometheusProviderError("refused")},
     "payment-availability: no error budget series; b: refused"),
], ids=["no slo", "other kinds", "no data", "prometheus down", "no data beside other kinds",
        "prometheus down beside other kinds", "one of two", "two of two"])
async def test_a_promise_that_cannot_be_judged_is_logged_and_not_reported(slos, budgets, reason):
    world = _World([_manifest(slos=slos)], budgets)
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert _not_judged(logs) == [("payments-v1", "availability", reason)]


async def test_every_contract_that_cannot_be_judged_is_logged():
    manifest = _manifest()
    manifest["contracts"] = [
        {"name": n, "promise": {"availability": 0.999, "latency_p99": latency}}
        for n, latency in (("v1", None), ("v2", "500ms"))]
    world = _World([manifest], {})
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert [(c, m) for c, m, _ in _not_judged(logs)] == [
        ("v1", "availability"), ("v2", "availability"), ("v2", "latency_p99")]


async def test_a_promise_of_zero_is_a_promise_too():
    world = _World([_manifest(promise={"availability": 0})], {})
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert _not_judged(logs) == [
        ("payments-v1", "availability", "payment-availability: no error budget series")]


def _latency_slo(ms: float | None, **changes) -> dict:
    """A latency SLO as core 5.9.0 serves it: ``threshold_ms`` only when its
    manifest gives a bound (catalogue.py ``manifest_to_dict``)."""
    return LATENCY | ({} if ms is None else {"threshold_ms": ms}) | changes


def _latency_world(*slos: tuple, promised="500ms") -> _World:
    """A service that promises *promised*, with a latency SLO named slo-0, slo-1
    and so on for each ``(bound in ms, share of requests within it)``. A share
    may be an exception, or None for no budget. Their target is 99.9, as the 99%
    is the promise's and not the SLO's."""
    return _World(
        [_manifest(slos=[AVAILABILITY, *(_latency_slo(ms, name=f"slo-{i}", window=f"{i + 1}d",
                                                      target=99.9)
                                         for i, (ms, _) in enumerate(slos))],
                   promise={"latency_p99": promised})],
        {f"slo-{i}": share if isinstance(share, Exception) else [_budget(share, 99.9)]
         for i, (_, share) in enumerate(slos) if share is not None})


async def test_a_broken_latency_promise_is_reported_with_the_slo_and_its_bound():
    world = _latency_world((500.0, 0.985))
    with capture_logs() as logs:
        (sent,) = await world.cycle()
    assert logs == []
    assert sent["data"] == {
        "contract_name": "payments-v1",
        "divergences": [{"metric": "latency_p99", "promised": "500ms", "observed": 0.985,
                         "within_ms": 500.0, "slo": "slo-0", "window": "1d"}],
        "total_promises": 1,
        "divergence_count": 1,
    }
    assert world.queries == ['slo:error_budget_remaining:ratio{service="payment-api",slo="slo-0"}']


@pytest.mark.parametrize(("bound", "share"), [
    (500.0, 0.989999), (500.0, 0.000001), (500.5, 0.985), (2000.0, 0.985),
])
async def test_under_99_percent_within_the_promise_or_longer_breaks_it(bound, share):
    (sent,) = await _latency_world((bound, share)).cycle()
    (divergence,) = sent["data"]["divergences"]
    assert (divergence["observed"], divergence["within_ms"]) == (share, bound)


@pytest.mark.parametrize(("bound", "share"), [
    (500.0, 0.99), (500.0, 1.0), (499.5, 0.99), (100.0, 0.995),
])
async def test_99_percent_within_the_promise_or_less_keeps_it(bound, share):
    with capture_logs() as logs:
        assert await _latency_world((bound, share)).cycle() == []
    assert logs == []


@pytest.mark.parametrize(("promised", "ms"), [
    ("500ms", 500.0), ("2s", 2000.0), ("1m", 60_000.0), ("1h", 3_600_000.0),
])
async def test_the_promise_is_read_in_its_own_unit(promised, ms):
    assert await _latency_world((ms, 0.995), promised=promised).cycle() == []
    (sent,) = await _latency_world((ms, 0.985), promised=promised).cycle()
    assert sent["data"]["divergences"][0]["promised"] == promised
    for other, share in ((ms + 1, 0.995), (ms - 1, 0.985)):
        world = _latency_world((other, share), promised=promised)
        with capture_logs() as logs:
            assert await world.cycle() == []
        assert len(_not_judged(logs)) == 1


async def test_a_latency_promise_of_zero_is_a_promise_too():
    """The schema's Duration allows it. Any latency SLO under 99% breaks it."""
    (sent,) = await _latency_world((1.0, 0.985), promised="0ms").cycle()
    assert sent["data"]["divergences"][0]["promised"] == "0ms"


NO_BUDGET = "no error budget series"
NO_BOUND = ("no latency bound: its manifest has no latency-threshold annotation, "
            "or nthlayer-core is older than 5.9.0")


@pytest.mark.parametrize(("slos", "reason"), [
    ([], "no latency SLO"),
    # Most made a longer bound, or some missed a shorter one: 500ms may be either.
    ([(1000.0, 0.995)], "slo-0: 99.5% within 1000ms"),
    ([(250.0, 0.98)], "slo-0: 98% within 250ms"),
    ([(21_600_001.0, 0.995)], "slo-0: 99.5% within 21600001ms"),
    ([(21_600_001.0, 0.0)],
     "slo-0: no request within 21600001ms, or the histogram has no bucket there"),
    ([(250.0, 0.98), (1000.0, 0.995)], "slo-0: 98% within 250ms; slo-1: 99.5% within 1000ms"),
    # An older core, or a manifest without the annotation.
    ([(None, 0.5)], f"slo-0: {NO_BOUND}"),
    ([(None, 1.0)], f"slo-0: {NO_BOUND}"),
    ([(500.0, None)], f"slo-0: {NO_BUDGET}"),
    ([(None, None)], f"slo-0: {NO_BUDGET}"),
    ([(500.0, PrometheusProviderError("refused"))], "slo-0: refused"),
    # What generate's rule gives for a bound with no histogram bucket, however
    # fast the requests were: `bucket{le="0.3"} or 0 * count`.
    ([(300.0, 0.0)], "slo-0: no request within 300ms, or the histogram has no bucket there"),
    ([(2000.0, 0.0)], "slo-0: no request within 2000ms, or the histogram has no bucket there"),
    ([(500.0, 1.0), (300.0, 0.0)],
     "slo-1: no request within 300ms, or the histogram has no bucket there"),
    # To be kept, all must have been read.
    ([(500.0, 1.0), (500.0, None)], f"slo-1: {NO_BUDGET}"),
    ([(500.0, None), (500.0, 1.0)], f"slo-0: {NO_BUDGET}"),
], ids=["no slo", "longer", "shorter", "hours", "hours, no bucket", "both", "no bound, low", "no bound, high", "no data",
        "no bound or data", "prometheus down", "no bucket", "no bucket, longer",
        "kept and no bucket", "kept and no data", "no data and kept"])
async def test_a_latency_promise_that_cannot_be_judged_is_logged(slos, reason):
    world = _latency_world(*slos)
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert _not_judged(logs) == [("payments-v1", "latency_p99", reason)]


@pytest.mark.parametrize("slos", [
    [(500.0, 1.0), (1000.0, 0.995)], [(1000.0, 0.995), (500.0, 1.0)],
    [(250.0, 0.98), (500.0, 1.0)], [(None, 0.5), (500.0, 1.0)],
], ids=["longer last", "longer first", "shorter", "no bound"])
async def test_an_slo_that_says_nothing_does_not_hide_one_that_keeps_it(slos):
    with capture_logs() as logs:
        assert await _latency_world(*slos).cycle() == []
    assert logs == []


@pytest.mark.parametrize("other", [
    (500.0, 1.0), (100.0, 0.5), (1000.0, 0.995), (None, 0.1), (500.0, None), (600.0, 0.0),
], ids=["kept", "shorter and low", "longer", "no bound", "no data", "no bucket"])
@pytest.mark.parametrize("broken_first", [True, False])
async def test_one_latency_slo_that_breaks_it_is_enough(other, broken_first):
    slos = [(500.0, 0.97), other] if broken_first else [other, (500.0, 0.97)]
    with capture_logs() as logs:
        (sent,) = await _latency_world(*slos).cycle()
    assert [(d["observed"], d["slo"]) for d in sent["data"]["divergences"]] == [
        (0.97, "slo-0" if broken_first else "slo-1")]
    assert logs == []


@pytest.mark.parametrize("lowest", [0, 1, 2])
async def test_the_lowest_of_several_broken_latency_slos_is_reported(lowest):
    slos = [(500.0, 0.98), (600.0, 0.985)]
    slos.insert(lowest, (700.0, 0.9))
    (sent,) = await _latency_world(*slos).cycle()
    assert [(d["observed"], d["within_ms"], d["slo"], d["window"])
            for d in sent["data"]["divergences"]] == [
        (0.9, 700.0, f"slo-{lowest}", f"{lowest + 1}d")]


@pytest.mark.parametrize("share", [0.97, 1.0])
async def test_latency_slos_with_the_same_reading_are_judged(share):
    sent = await _latency_world((500.0, share), (500.0, share)).cycle()
    assert [d["slo"] for e in sent for d in e["data"]["divergences"]] == (
        ["slo-0"] if share < 0.99 else [])


@pytest.mark.parametrize("promised", ["fast", "0.5s", "500", 500, True, "9" * 400 + "s", 0, ""],
                         ids=["word", "fraction", "no unit", "number", "bool", "too long",
                              "zero", "empty"])
async def test_a_latency_promise_that_is_not_a_duration_is_skipped_alone(promised):
    """The schema's Duration is a whole number and a unit; common does not check
    a promise against it."""
    manifest = _manifest(slos=[AVAILABILITY, _latency_slo(500.0)],
                         promise={"availability": 0.999, "latency_p99": promised})
    manifest["contracts"].append(
        {"name": "payments-v2", "promise": {"availability": None, "latency_p99": "500ms"}})
    world = _World([manifest], {"payment-availability": [_budget(0.99, 99.95)],
                                "payment-latency-p99": [_budget(0.95, 99.0)]})
    with capture_logs() as logs:
        sent = await world.cycle()
    # The contract's other promise, and the next contract, are still judged.
    assert [(a["data"]["contract_name"], d["metric"]) for a in sent
            for d in a["data"]["divergences"]] == [
        ("payments-v1", "availability"), ("payments-v2", "latency_p99")]
    # Counted as a promise, as the first was not all kept.
    assert [a["data"]["total_promises"] for a in sent] == [2, 1]
    (event,) = logs
    assert event == {"event": "contract_latency_not_duration", "log_level": "warning",
                     "service": "payment-api", "contract": "payments-v1", "value": promised}


@pytest.mark.parametrize("other", [
    {"slo_type": "availability"}, {"slo_type": "error_rate"}, {"slo_type": "throughput"},
    {"slo_type": "custom"}, {"judgment_type": "reversal_rate"},
], ids=lambda o: next(iter(o.values())))
async def test_an_slo_of_another_kind_says_nothing_about_latency(other):
    world = _World([_manifest(slos=[_latency_slo(500.0, name="other", **other)],
                              promise={"latency_p99": "500ms"})],
                   {"other": [_budget(0.5, 99.0)]})
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert _not_judged(logs) == [("payments-v1", "latency_p99", "no latency SLO")]


@pytest.mark.parametrize("slo", [AVAILABILITY, LATENCY], ids=["availability", "latency"])
async def test_an_slo_with_no_type_is_named_in_the_log(slo):
    """Its name has the kind in it, but a name is not a declaration: it is not
    read, and the log says why the promise was not judged."""
    metric = "latency_p99" if slo is LATENCY else "availability"
    world = _World([_manifest(slos=[slo | {"slo_type": "", "threshold_ms": 500.0}],
                              promise={metric: "500ms" if slo is LATENCY else 0.999})], {})
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert _not_judged(logs) == [
        ("payments-v1", metric, f"{slo['name']}: not_evaluable: no slo_type")]
    assert world.queries == []


@pytest.mark.parametrize(("availability", "total"), [(0, 2), (0.999, 2), (None, 1)])
async def test_an_availability_promise_beside_a_broken_one_is_counted(availability, total):
    """A promise of 0 is kept by anything, and is a promise all the same."""
    world = _World([_manifest(slos=[AVAILABILITY, _latency_slo(500.0)],
                              promise={"availability": availability, "latency_p99": "500ms"})],
                   {"payment-availability": [_budget(0.9999, 99.95)],
                    "payment-latency-p99": [_budget(0.95, 99.0)]})
    (sent,) = await world.cycle()
    assert (sent["data"]["total_promises"], sent["data"]["divergence_count"]) == (total, 1)


async def test_both_promises_of_a_contract_can_be_broken():
    world = _World([_manifest(slos=[AVAILABILITY, _latency_slo(500.0)],
                              promise={"availability": 0.999, "latency_p99": "500ms"})],
                   {"payment-availability": [_budget(0.99, 99.95)],
                    "payment-latency-p99": [_budget(0.95, 99.0)]})
    (sent,) = await world.cycle()
    assert [(d["metric"], d["observed"]) for d in sent["data"]["divergences"]] == [
        ("availability", 0.99), ("latency_p99", 0.95)]
    assert (sent["data"]["total_promises"], sent["data"]["divergence_count"]) == (2, 2)


async def test_every_latency_promise_of_a_service_is_checked_on_one_reading():
    manifest = _manifest(slos=[_latency_slo(500.0)])
    manifest["contracts"] = [
        {"name": n, "promise": {"availability": None, "latency_p99": p}}
        for n, p in (("strict", "400ms"), ("loose", "1s"), ("same", "500ms"))]
    world = _World([manifest], {"payment-latency-p99": [_budget(0.95, 99.0)]})
    with capture_logs() as logs:
        sent = await world.cycle()
    assert [a["data"]["contract_name"] for a in sent] == ["strict", "same"]
    assert [c for c, _, _ in _not_judged(logs)] == ["loose"]
    assert len(world.queries) == 1


async def test_each_service_is_judged_on_its_own_latency_slos():
    def service(name):
        return _manifest(name=name, slos=[_latency_slo(500.0, name=f"{name}-latency")],
                         promise={"latency_p99": "500ms"})
    for names in (["payment-api", "search-api"], ["search-api", "payment-api"]):
        world = _World([service(n) for n in names],
                       {"payment-api-latency": [_budget(0.95, 99.0)]})
        assert [a["service"] for a in await world.cycle()] == ["payment-api"]


async def test_a_latency_promise_beside_a_kept_one_is_still_logged():
    world = _World([_manifest(promise={"availability": 0.999, "latency_p99": "500ms"})],
                   {"payment-availability": [_budget(0.9999, 99.95)]})
    with capture_logs() as logs:
        assert await world.cycle() == []
    assert [(c, m) for c, m, _ in _not_judged(logs)] == [("payments-v1", "latency_p99")]


async def test_a_latency_promise_beside_a_broken_one_is_still_counted():
    world = _World([_manifest(promise={"availability": 0.999, "latency_p99": "500ms"})],
                   {"payment-availability": [_budget(0.99, 99.95)]})
    with capture_logs() as logs:
        (sent,) = await world.cycle()
    assert (sent["data"]["total_promises"], sent["data"]["divergence_count"]) == (2, 1)
    assert [(c, m) for c, m, _ in _not_judged(logs)] == [("payments-v1", "latency_p99")]


@pytest.mark.parametrize("promised", [99.9, 1.001, "0.999", True, False, -0.1])
async def test_a_promise_that_is_not_a_ratio_is_skipped_alone(promised):
    """Only an srm/v1 manifest can bring one: common refuses it in v2."""
    manifest = _manifest(promise={"availability": promised, "latency_p99": "500ms"})
    manifest["contracts"].append(
        {"name": "payments-v2", "promise": {"availability": 0.999, "latency_p99": None}})
    world = _World([manifest], {"payment-availability": [_budget(0.99, 99.95)]})
    with capture_logs() as logs:
        (sent,) = await world.cycle()
    assert sent["data"]["contract_name"] == "payments-v2"
    (event,) = [e for e in logs if e["event"] == "contract_availability_not_ratio"]
    assert (event["service"], event["contract"], event["value"]) == (
        "payment-api", "payments-v1", promised)
    # Its other promise is still looked at.
    assert [(c, m) for c, m, _ in _not_judged(logs)] == [("payments-v1", "latency_p99")]


async def test_every_contract_of_a_service_is_checked_on_one_reading():
    manifest = _manifest()
    manifest["contracts"] = [
        {"name": n, "promise": {"availability": a, "latency_p99": None}}
        for n, a in (("strict", 0.999), ("loose", 0.9), ("middle", 0.995))]
    world = _World([manifest], {"payment-availability": [_budget(0.99, 99.95)]})
    assert [a["data"]["contract_name"] for a in await world.cycle()] == ["strict", "middle"]
    assert len(world.queries) == 1


async def test_services_that_promise_nothing_are_passed_over():
    world = _World([_manifest(contracts=[]), _manifest(promise={}),
                    {k: v for k, v in PAYMENT_API.items() if k != "contracts"}, PAYMENT_API],
                   {"payment-availability": [_budget(0.99, 99.95)]})
    with capture_logs() as logs:
        assert len(await world.cycle()) == 1
    assert logs == []
    assert len(world.queries) == 1


@pytest.mark.parametrize("bad", [{"slos": 5}, {"contracts": 5}, {"contracts": ["x"]}])
async def test_a_service_that_cannot_be_checked_does_not_stop_the_next(bad):
    world = _World([PAYMENT_API | {"name": "bad"} | bad, PAYMENT_API],
                   {"payment-availability": [_budget(0.99, 99.95)]})
    with capture_logs() as logs:
        (sent,) = await world.cycle()
    assert sent["service"] == "payment-api"
    assert [(e["service"], e["exc_info"]) for e in logs
            if e["event"] == "contract_check_failed"] == [("bad", True)]


async def test_an_slo_with_a_window_that_is_no_text_is_read_like_the_others():
    """``duration: 30``, unquoted, loads in common and core serves the number."""
    slos = [AVAILABILITY | {"name": "odd", "window": 30}, AVAILABILITY]
    world = _World([_manifest(slos=slos)], {
        "odd": [_budget(0.9999, 99.95)], "payment-availability": [_budget(0.99, 99.95)]})
    (sent,) = await world.cycle()
    assert sent["data"]["divergences"][0]["slo"] == "payment-availability"


async def test_a_manifest_without_a_name_is_passed_over():
    nameless = {k: v for k, v in PAYMENT_API.items() if k != "name"}
    world = _World([nameless, PAYMENT_API], {"payment-availability": [_budget(0.99, 99.95)]})
    with capture_logs() as logs:
        (sent,) = await world.cycle()
    assert sent["service"] == "payment-api"
    assert logs == []


async def test_a_core_that_does_not_answer_ends_the_cycle():
    world = _World(APIResult(ok=False, status_code=503, error="unavailable"), {})
    assert await world.cycle() == []


async def test_a_report_core_refuses_is_logged_and_the_next_is_sent():
    manifest = _manifest()
    manifest["contracts"].append(dict(manifest["contracts"][0], name="payments-v2"))
    world = _World([manifest], {"payment-availability": [_budget(0.99, 99.95)]})
    world.client.submit_assessment.return_value = APIResult(
        ok=False, status_code=503, error="unavailable")
    with capture_logs() as logs:
        assert len(await world.cycle()) == 2
    assert [(e["service"], e["error"]) for e in logs
            if e["event"] == "contract_divergence_submit_failed"] == [
        ("payment-api", "unavailable")] * 2
