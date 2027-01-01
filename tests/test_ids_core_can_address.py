"""Every id made from a service's or an SLO's name is one core can address
[opensrm-a62mf].

Core reads a record by the id in a URL path: ``/verdicts/{id}``,
``/verdicts/{id}/descendants``, ``/cases/{id}`` and so on (nthlayer-core
server.py), and nthlayer-common's client puts most ids there unquoted. Core
stored ``vrd-breach-team/pay-...`` with a 201 and answered 404 to every read of
it. ``spec.service.name`` is any string in the v2 schema (opensrm
spec/v2/schema.json), and so is an SLO's name.
"""
from __future__ import annotations

import copy
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from nthlayer_common.api_client import APIResult

from nthlayer_workers.derived_ids import id_part
from nthlayer_workers.measure.worker import MeasureModule
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.worker_helpers import open_from_breach, open_from_snapshot
from tests.correlate.test_contract_module import _budget, _manifest, _World
from tests.measure.test_measure_worker import _manifest_with_judgment_slos
from tests.measure.thresholds.test_phase import _CAL
from tests.test_derived_ids import _breach, _snapshot

NAMES = ["team/pay", "/pay", "pay/", "a//b", "../pay", "pay?x=1", "pay#1", "100%", "a%2Fb",
         "team pay", "pay\n", "pay\x00", "team\\pay", "pay\ud800", "équipe/paie"]


def _addressable(record_id: str) -> bool:
    """Whether the id, put in a path as it is, is the one segment core reads."""
    try:
        url = httpx.URL(f"http://core/verdicts/{record_id}/descendants")
    except httpx.InvalidURL:  # a character no URL holds: the client sends nothing
        return False
    return url.path.split("/") == ["", "verdicts", record_id, "descendants"] and not url.query


@pytest.mark.parametrize("name", ["team/pay", "pay?x=1", "pay#1", "a%2Fb", "pay\n"])
def test_a_raw_name_can_break_the_path(name):
    """The premise: without ``id_part`` core has no address for these."""
    assert not _addressable(f"vrd-{name}-1")


@pytest.mark.parametrize("name", NAMES)
def test_id_part_gives_a_part_the_path_carries(name):
    assert _addressable(f"vrd-{id_part(name)}-1")
    assert len(id_part(name)) == len(name)


@pytest.mark.parametrize("name, part", [
    ("payment-api", "payment-api"), ("Payment_API.v2", "Payment_API.v2"), ("équipe9", "équipe9"), ("支付", "支付"), ("a→b", "a-b"),
    ("team/pay", "team-pay"), ("team pay", "team-pay"), ("a?b#c%d", "a-b-c-d"), ("a:b", "a-b"),
    ("a\\b", "a-b"), ("a\nb\x00", "a-b-"), ("a\ud800", "a-"), ("../a", "..-a"), (99, "99"), ("", ""),
])
def test_id_part(name, part):
    assert id_part(name) == part


def test_every_ascii_character():
    kept = "-.0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz"
    every = "".join(map(chr, range(128)))
    assert id_part(every) == "".join(c if c in kept else "-" for c in every)


def _strings(value) -> set[str]:
    if isinstance(value, dict):
        return {s for v in value.values() for s in _strings(v)}
    if isinstance(value, list):
        return {s for v in value for s in _strings(v)}
    return {value} if isinstance(value, str) else set()


def _assert_sent_as_it_is(name: str, records: list[dict]) -> None:
    """The name is in the records, and its id part only inside their ids."""
    ids = {s for s in _strings(records) if s.startswith(("vrd-", "jse-", "jte-", "cdv-", "csn-"))}
    others = _strings(records) - ids
    assert name in others
    if id_part(name) != name:
        assert [s for s in others if id_part(name) in s] == []


async def _measured(service: str, slo: str) -> tuple[list[dict], list[dict], dict]:
    """The verdicts and assessments of a measure cycle in which the service's
    SLO and its threshold both breach, and the state it saves."""
    manifests = copy.deepcopy(_manifest_with_judgment_slos())
    (manifest,) = manifests.data
    manifest["name"], manifest["slos"][0]["name"] = service, slo
    manifest["judgment_thresholds"] = [_CAL]
    client = AsyncMock()
    client.get_manifests.return_value = manifests
    taken = APIResult(ok=True, status_code=201, data={})
    client.submit_assessment.return_value = client.submit_verdict.return_value = taken
    prometheus = AsyncMock()
    prometheus.get_sli_value.return_value = 0.92  # below the 98.5 target
    prometheus.query.return_value = {
        "status": "success", "data": {"result": [{"metric": {}, "value": [0, "0.2"]}]}}
    with patch("nthlayer_workers.measure.worker.PrometheusProvider", return_value=prometheus):
        module = MeasureModule(client=client, prometheus_url="http://prom:9090")
        await module.process_cycle()
    return ([call.args[0]["data"] for call in client.submit_verdict.await_args_list],
            [call.args[0]["data"] for call in client.submit_assessment.await_args_list],
            await module.get_state())


@pytest.mark.parametrize("whose", ["service", "slo"])
@pytest.mark.parametrize("name", NAMES)
async def test_measures_ids(name, whose):
    service, slo = (name, "reversal_rate") if whose == "service" else ("pay", name)
    verdicts, assessments, state = await _measured(service, slo)
    records = verdicts + assessments
    part, slo_part = id_part(service), id_part(slo)
    assert sorted(record["id"].rpartition("-")[0] for record in records) == sorted([
        f"vrd-breach-{part}-{slo_part}", f"vrd-tbreach-{part}-calibration", f"vrd-auto-{part}",
        f"jse-{part}-{slo_part}", f"jte-{part}-calibration"])
    assert all(_addressable(record["id"]) for record in records)
    # The names themselves are sent as they are, and a relation names the
    # record it is about by that record's own id.
    for record in records:
        _assert_sent_as_it_is(service, [record])
    assert {record["service"] for record in records} == {service}
    (evaluation,) = [a for a in assessments if a["id"].startswith("jse-")]
    assert evaluation["data"]["slo_name"] == slo
    _assert_sent_as_it_is(slo, [evaluation])
    (breach,) = [v for v in verdicts if v["id"].startswith("vrd-breach-")]
    assert breach["metadata"]["custom"]["slo_name"] == slo
    assert breach["metadata"]["custom"]["current_value"] is not None  # found by both names
    assert list(state["autonomy_levels"]) == [service]
    (threshold,) = state["threshold_state"].values()
    assert threshold["service"] == service and threshold["base"].startswith(f"{service}:")
    related = {relation["id"] for v in verdicts for relation in v["relations"]}
    assert related and related <= {record["id"] for record in records}


class _AnyQuery(dict):
    """Budgets that answer every query with one series: ``_World`` keys its own
    by a query that names payment-api."""

    def __init__(self, series: dict) -> None:
        self.series = series

    def get(self, *_):
        return [self.series]


async def _diverged(service: str) -> dict:
    """The verdict of a contract cycle in which the service breaks its promise."""
    with patch("tests.correlate.test_contract_module.PAYMENT_API", _manifest(name=service)):
        world = _World([_manifest()], {})
    world.budgets = _AnyQuery(_budget(0.5, 99.95))
    (sent,) = await world.cycle()
    return sent


@pytest.mark.parametrize("name", NAMES)
async def test_correlates_contract_id(name):
    sent = await _diverged(name)
    assert sent["id"].rpartition("-")[0] == f"cdv-{id_part(name)}"
    assert _addressable(sent["id"])
    assert sent["service"] == name
    _assert_sent_as_it_is(name, [sent])


@pytest.mark.parametrize("whose", ["service", "environment"])
@pytest.mark.parametrize("name", NAMES)
async def test_the_snapshots_and_the_incidents_ids(name, whose):
    service, environment = (name, "production") if whose == "service" else ("pay", name)
    breach = _breach("vrd-1", "2026-12-27T11:30:00+00:00")
    snapshot = await _snapshot(breach, service=service, environment=environment)
    assert snapshot["id"].rpartition("-")[0] == f"csn-{id_part(service)}-{id_part(environment)}"
    assert _addressable(snapshot["id"])
    assert (snapshot["service"], snapshot["data"]["domain"]["environment"]) == (service, environment)
    _assert_sent_as_it_is(name, [snapshot])

    incident = open_from_snapshot(snapshot, RespondConfig())
    assert incident.id.rpartition("-")[0] == f"INC-{id_part(service.upper())}"
    assert _addressable(f"case-{incident.id}")
    # The fallback opens the same incident from the breach alone.
    fallback = open_from_breach(
        {"id": "vrd-1", "service": service, "type": "quality_breach"}, RespondConfig())
    assert fallback.id == incident.id


@pytest.mark.parametrize("other", ["team-pay", "team/pay"])
@pytest.mark.parametrize("whose", ["service", "slo"])
async def test_measures_ids_are_never_used_twice(whose, other):
    """By another name with the same id part, or by the same one's next breach."""
    ids = []
    for name in ("team/pay", other):
        pair = (name, "reversal_rate") if whose == "service" else ("pay", name)
        verdicts, assessments, _ = await _measured(*pair)
        ids += [record["id"] for record in verdicts + assessments]
    assert len(set(ids)) == len(ids) == 10


@pytest.mark.parametrize("other", ["team-pay", "team/pay"])
async def test_correlates_contract_ids_are_never_used_twice(other):
    assert (await _diverged("team/pay"))["id"] != (await _diverged(other))["id"]


async def test_two_names_that_differ_only_in_a_replaced_character_get_two_snapshots():
    """Each window's first breach is its own, and the id comes from it."""
    one = await _snapshot(_breach("vrd-1", "2026-12-27T11:30:00+00:00"), service="team/pay")
    two = await _snapshot(_breach("vrd-2", "2026-12-27T11:30:00+00:00"), service="team-pay")
    assert one["id"] != two["id"]
    assert one["id"].rpartition("-")[0] == two["id"].rpartition("-")[0]
    incidents = {open_from_snapshot(snapshot, RespondConfig()).id for snapshot in (one, two)}
    assert len(incidents) == 2
