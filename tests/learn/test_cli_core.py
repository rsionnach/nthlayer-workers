"""The ``nthlayer-learn`` commands answering from core [opensrm-8e06].

The retrospectives are written by learn's own module, and the incident's ids
made by respond's own rule, so neither shape is restated here.
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
from datetime import UTC, datetime, timedelta
from functools import partial

import httpx
import pytest
import structlog
import yaml
from nthlayer_common.api_client import APIResult, CoreAPIClient
from nthlayer_common.verdicts.core import create, resolve
from nthlayer_common.verdicts.sqlite_store import SQLiteVerdictStore

from nthlayer_workers.learn import core_reads
from nthlayer_workers.learn.cli import _core_url, main
from nthlayer_workers.learn.worker import LearnRetrospectiveModule
from nthlayer_workers.respond.config import RespondConfig
from nthlayer_workers.respond.worker import _case_id
from nthlayer_workers.respond.worker_helpers import open_from_snapshot
from tests.learn.http_core import HttpCore, http_core

NOW = datetime.now(UTC)


@pytest.fixture
def core():
    with http_core() as served:
        yield served


def at(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def verdict(core: HttpCore, vid: str, minutes_ago: float = 60, *, vtype: str = "triage",
            producer: str | None = "nthlayer-respond", confidence: object = 0.8, **fields) -> dict:
    made = {"id": vid, "type": vtype, "created_at": at(minutes_ago), "service": "fraud-detect",
            "judgment": {"confidence": confidence}, **fields}
    if producer is not None:
        made["producer"] = {"system": producer}
    return core.put_verdict(made)


def outcome(core: HttpCore, target: str, status: str, minutes_ago: float = 1) -> dict:
    """The child core writes for ``POST /verdicts/{id}/outcome`` (server.py _child_of)."""
    return core.put_verdict({
        "id": f"out-{target}", "type": "outcome_resolution", "created_at": at(minutes_ago),
        "service": "fraud-detect", "producer": {"system": "nthlayer-core"},
        "judgment": {"action": "custom", "confidence": 0.0},
        "parent_ids": [target], "relations": [{"kind": "outcome_of", "id": target}],
        "outcome": {"status": status},
    })


def incident(core: HttpCore, *, sid: str = "snap-1", breaches: tuple[str, ...] = ("breach-1", "breach-2"),
             blast: tuple[str, ...] = ("fraud-detect", "payments", "ledger"),
             manifest: bool = True, minutes_ago: float = 120, written: bool = True) -> str:
    """An incident as serve leaves it in core; returns respond's id for it."""
    for number, breach in enumerate(breaches):
        verdict(core, breach, minutes_ago + 5 - number, vtype="quality_breach", producer=None)
    snapshot = {
        "id": sid, "kind": "correlation_snapshot", "created_at": at(minutes_ago),
        "service": "fraud-detect",
        "data": {"parent_ids": list(breaches), "domain": {"service": "fraud-detect"},
                 "affected_services": list(blast), "window": {"duration_seconds": 600}},
    }
    core.assessments.append(snapshot)
    context = open_from_snapshot(snapshot, RespondConfig())
    first = verdict(core, f"triage-{sid}", minutes_ago - 1, parent_ids=[sid, *breaches])
    core.put_case(_case_id(context), breaches[0] if breaches else first["id"], state="resolved")
    if manifest:
        core.manifests = [{"name": "fraud-detect", "dependencies": [{"name": "ledger"}]}]
    if written:
        asyncio.run(LearnRetrospectiveModule(client=core).process_cycle())
        assert f"retro-{sid}" in {a["id"] for a in core.assessments}
    return context.id


def run(capsys, *argv: str) -> tuple[int, str, str]:
    """The command's exit code, stdout and stderr; the message it exits with,
    which Python would print to stderr, stands alone in stderr's place."""
    capsys.readouterr()  # what the setup logged
    try:
        main(list(argv))
        code = 0
    except SystemExit as exit_:
        code = exit_.code if isinstance(exit_.code, int) else 1
        if isinstance(exit_.code, str):
            return code, *capsys.readouterr()[:1], exit_.code
    out, err = capsys.readouterr()
    return code, out, err


# -- list --------------------------------------------------------------------


def listed(capsys, core: HttpCore, *argv: str) -> list[str]:
    code, out, err = run(capsys, "list", "--core-url", core.url, "--format", "json", *argv)
    assert (code, err) == (0, "")
    return [v["id"] for v in json.loads(out)]


@pytest.fixture
def three(core):
    verdict(core, "old", 30)
    verdict(core, "breach", 20, vtype="quality_breach", producer=None)
    verdict(core, "new", 10, producer="gate-bot")
    outcome(core, "old", "confirmed")
    return core


@pytest.mark.parametrize("argv, expected", [
    ((), ["new", "breach", "old"]),
    (("--producer", "nthlayer-respond"), ["old"]),
    (("--status", "confirmed"), ["old"]),
    (("--status", "pending"), ["new", "breach"]),
    (("--type", "quality_breach"), ["breach"]),
    (("--type", "outcome_resolution"), ["out-old"]),
    (("--limit", "2"), ["new", "breach"]),
    (("--limit", "0"), ["new", "breach", "old"]),
    (("--limit", "1", "--producer", "nthlayer-respond"), ["old"]),
    (("--producer", "nobody"), []),
    # An empty filter is none, as in the SQLite store (sqlite_store.py query).
    (("--producer", "", "--status", "", "--type", ""), ["new", "breach", "old"]),
])
def test_list_filters(capsys, three, argv, expected):
    assert listed(capsys, three, *argv) == expected


def test_json_is_the_verdicts_as_core_serves_them(capsys, three):
    """The outcome in effect included, which core derives from a verdict's children."""
    code, out, _ = run(capsys, "list", "--core-url", three.url, "--format", "json")
    assert code == 0
    served = [three.answer(f"/verdicts/{vid}", {})[1] for vid in ("new", "breach", "old")]
    assert served[2]["outcome"]["status"] == "confirmed"
    assert json.loads(out) == served


def test_list_prints_one_line_a_verdict(capsys, three):
    code, out, _ = run(capsys, "list", "--core-url", three.url)
    assert code == 0
    rows = [line.split("  ") for line in out.splitlines()]
    assert [r[0] for r in rows] == ["new", "breach", "old"]
    assert rows[2][1] == at(30)[:16].replace("T", " ")
    assert [c.strip() for c in rows[2][2:]] == [
        "confirmed", "", "conf=0.80", "nthlayer-respond", "triage", "fraud-detect"]
    assert "-" in [c.strip() for c in rows[1]]  # a breach names no producer


@pytest.mark.parametrize("judgment", [
    {"confidence": None}, {"confidence": "high"}, {"confidence": True}, {}, None, "yes"])
def test_list_shows_a_verdict_with_no_number_for_a_confidence(capsys, core, judgment):
    verdict(core, "v", judgment=judgment)
    assert "conf=-  " in run(capsys, "list", "--core-url", core.url)[1]


def test_list_shows_a_verdict_that_names_no_service(capsys, core):
    verdict(core, "v", service=None)
    assert run(capsys, "list", "--core-url", core.url)[1].endswith("  triage  -\n")


@pytest.mark.parametrize("fields, shown_as", [
    ({"producer": "bot"}, "pending       conf=0.80  -  triage"),
    ({"producer": {}}, "pending       conf=0.80  -  triage"),
    ({"judgment": {"confidence": 1}}, "pending       conf=1.00  nthlayer-respond  triage"),
    ({"judgment": {"confidence": 0}}, "pending       conf=0.00  nthlayer-respond  triage"),
    ({"outcome": {"status": ["x"]}}, "['x']         conf=0.80  nthlayer-respond  triage"),
])
def test_list_shows_the_odd_records_core_accepts(capsys, core, fields, shown_as):
    """Core 5.7 checks a verdict's id, type and created_at, and stores the rest."""
    core.put_verdict({"id": "v", "type": "triage", "created_at": at(60), "service": "s",
                      "producer": {"system": "nthlayer-respond"}, "judgment": {"confidence": 0.8},
                      **fields})
    assert run(capsys, "list", "--core-url", core.url)[1].split("  ", 2)[2] == f"{shown_as}  s\n"


@pytest.mark.parametrize("fields", [
    {"outcome": {"status": ["x"]}}, {"outcome": {"status": ["confirmed"]}},
    {"outcome": {"status": {}}}, {"outcome": {"status": 5}}])
def test_accuracy_counts_an_odd_outcome_as_neither_resolved_nor_pending(capsys, core, fields):
    verdict(core, "ok")
    outcome(core, "ok", "confirmed")
    core.put_verdict({"id": "odd", "type": "triage", "created_at": at(60),
                      "producer": {"system": "nthlayer-respond"}, **fields})
    out = run(capsys, "accuracy", "--producer", "nthlayer-respond", "--core-url", core.url)[1]
    assert "Total verdicts:    2\n" in out
    assert "Resolved:          1\n" in out
    assert "Pending rate:      0.0%\n" in out
    assert "(confirmed):  0.800\n" in out


@pytest.mark.parametrize("judgment", ["x", None, [], {}])
def test_accuracy_counts_a_verdict_with_no_judgment(capsys, core, judgment):
    for vid, value in (("ok", {"confidence": 0.8}), ("odd", judgment)):
        verdict(core, vid, judgment=value)
        outcome(core, vid, "confirmed")
    out = run(capsys, "accuracy", "--producer", "nthlayer-respond", "--core-url", core.url)[1]
    assert "Resolved:          2\n" in out
    assert "(confirmed):  0.800\n" in out


def test_core_is_asked_for_its_largest_page(capsys, core):
    """LIMIT_CAP in nthlayer-core's server.py. Core lowers a larger limit to it
    without saying so, and a full page would then read as the last one."""
    listed(capsys, core)
    assert core.requests == [("/verdicts", {"limit": "1000"})]


def test_an_empty_core_lists_nothing(capsys, core):
    assert run(capsys, "list", "--core-url", core.url) == (0, "No verdicts found.\n", "")


# -- paging ------------------------------------------------------------------


@pytest.mark.parametrize("held", [2, 3, 4, 5, 6, 7])
@pytest.mark.parametrize("same_instant", [1, 2])
def test_every_page_is_read_once(capsys, core, monkeypatch, held, same_instant):
    monkeypatch.setattr(core_reads, "PAGE_LIMIT", 3)
    for i in range(held):
        verdict(core, f"v{i}", 60 - i // same_instant)
    assert listed(capsys, core, "--limit", "0") == [f"v{i}" for i in reversed(range(held))]


@pytest.mark.parametrize("argv, expected", [
    (("--type", "triage"), ["t1", "t2", "t3", "t4", "t5"]),
    (("--producer", "bot"), ["q1", "t2", "q3", "t4", "q5"]),
    (("--status", "confirmed"), ["t1", "q5"]),
    ((), ["t1", "q1", "t2", "q2", "t3", "q3", "t4", "q4", "t5", "q5"]),
])
def test_later_pages_are_filtered_as_the_first_is(capsys, core, monkeypatch, argv, expected):
    monkeypatch.setattr(core_reads, "PAGE_LIMIT", 3)
    for i in range(1, 6):
        for offset, name in enumerate("tq"):
            verdict(core, f"{name}{i}", 20 * i + 10 * offset,
                    vtype="triage" if name == "t" else "quality_breach",
                    producer="bot" if (i % 2 == 0) == (name == "t") else "other")
    outcome(core, "t1", "confirmed", 45)
    outcome(core, "q5", "confirmed", 45)
    assert listed(capsys, core, "--limit", "0", *argv) == expected


def test_later_pages_keep_to_the_window(capsys, core, monkeypatch):
    monkeypatch.setattr(core_reads, "PAGE_LIMIT", 3)
    for i in range(1, 11):
        verdict(core, f"v{i}", 10 * i)
    argv = ("accuracy", "--producer", "nthlayer-respond", "--core-url", core.url)
    assert "Total verdicts:    7\n" in run(capsys, *argv, "--window", "75m")[1]
    assert "Total verdicts:    10\n" in run(capsys, *argv)[1]


@pytest.mark.parametrize("limit, requests", [(2, 1), (3, 1)])
def test_no_more_is_read_than_the_limit_asks_for(capsys, core, monkeypatch, limit, requests):
    """Core keeps verdicts for a year; and a full instant among the older ones,
    which cannot be read past, is no reason to fail."""
    monkeypatch.setattr(core_reads, "PAGE_LIMIT", 3)
    for i in range(3):
        verdict(core, f"new{i}", 10 + i)
    for i in range(4):
        verdict(core, f"old{i}", 60)
    assert listed(capsys, core, "--limit", str(limit)) == ["new0", "new1", "new2"][:limit]
    assert len(core.requests) == requests


def test_a_page_of_outcomes_does_not_end_the_reading(capsys, core, monkeypatch):
    monkeypatch.setattr(core_reads, "PAGE_LIMIT", 3)
    for i in range(4):
        verdict(core, f"v{i}", 60 - i)
        outcome(core, f"v{i}", "confirmed", 10 - i)
    assert listed(capsys, core) == ["v3", "v2", "v1", "v0"]


@pytest.mark.parametrize("newer, held", [(0, 3), (0, 4), (2, 3)])
def test_a_page_of_verdicts_in_one_instant_is_an_error(capsys, core, monkeypatch, newer, held):
    """Three could be all of them, but core's answer would be the same for more."""
    monkeypatch.setattr(core_reads, "PAGE_LIMIT", 3)
    for i in range(newer):
        verdict(core, f"n{i}", 30 - i)
    for i in range(held):
        verdict(core, f"v{i}", 60)
    code, out, err = run(capsys, "accuracy", "--producer", "nthlayer-respond", "--core-url", core.url)
    assert (code, out) == (1, "")
    assert err == (f"error: 3 or more verdicts share the time {at(60)}: "
                   f"core cannot serve any others there, or older ones (core: {core.url})")


# -- accuracy ----------------------------------------------------------------


def test_accuracy_agrees_with_the_store_on_the_same_verdicts(capsys, core, tmp_path):
    """The SQLite store's figures are the reference: the same verdicts, resolved
    the same way, in both."""
    db = tmp_path / "verdicts.db"
    store = SQLiteVerdictStore(db)
    outcomes = ["confirmed", "confirmed", "overridden", "partial", None, "expired", None, "confirmed"]
    for number, status in enumerate(outcomes):
        confidence = round(0.3 + number / 20, 2)
        kept = create(
            subject={"type": "triage", "ref": f"r{number}", "summary": "s"},
            judgment={"action": "approve", "confidence": confidence},
            producer={"system": "gate-bot"},
        )
        verdict(core, kept.id, 60 - number, producer="gate-bot", confidence=confidence)
        if status:
            resolve(kept, status, override={"by": "a", "reasoning": "r"} if status == "overridden" else None)
            outcome(core, kept.id, status)
        store.put(kept)
    store.close()
    verdict(core, "other", 5, producer="someone-else")

    _, from_db, _ = run(capsys, "accuracy", "--producer", "gate-bot", "--db", str(db))
    code, from_core, err = run(capsys, "accuracy", "--producer", "gate-bot", "--core-url", core.url)
    assert (code, err) == (0, "")
    assert from_core == from_db
    assert from_core.splitlines() == [
        "Accuracy Report: gate-bot",
        "  Total verdicts:    8",
        "  Resolved:          5",
        "  Confirmation rate: 60.0%",
        "  Override rate:     20.0%",
        "  Partial rate:      20.0%",
        "  Pending rate:      25.0%",
        "  Mean confidence (confirmed):  0.433",
        "  Mean confidence (overridden): 0.400",
    ]


def test_accuracy_reads_only_the_window(capsys, core):
    verdict(core, "in", 30)
    verdict(core, "out", 90)
    _, out, _ = run(capsys, "accuracy", "--producer", "nthlayer-respond",
                    "--window", "1h", "--core-url", core.url)
    assert "Total verdicts:    1\n" in out


def test_accuracy_of_a_file_reads_only_the_window(capsys, tmp_path):
    store = SQLiteVerdictStore(tmp_path / "v.db")
    for minutes_ago in (30, 90):
        kept = create(subject={"type": "triage", "ref": "r", "summary": "s"},
                      judgment={"action": "approve", "confidence": 0.5}, producer={"system": "p"})
        kept.timestamp = NOW - timedelta(minutes=minutes_ago)
        store.put(kept)
    store.close()
    argv = ("accuracy", "--producer", "p", "--db", str(tmp_path / "v.db"))
    assert "Total verdicts:    2\n" in run(capsys, *argv)[1]
    assert "Total verdicts:    1\n" in run(capsys, *argv, "--window", "1h")[1]


def test_the_outcomes_core_records_are_not_counted_as_verdicts(capsys, core):
    verdict(core, "v")
    outcome(core, "v", "confirmed")
    out = run(capsys, "accuracy", "--producer", "nthlayer-core", "--core-url", core.url)[1]
    assert "Total verdicts:    0\n" in out
    assert listed(capsys, core, "--producer", "nthlayer-core") == []


def test_accuracy_leaves_out_a_confidence_that_is_no_number(capsys, core):
    for vid, confidence in (("a", 0.6), ("b", None)):
        verdict(core, vid, confidence=confidence)
        outcome(core, vid, "confirmed")
    _, out, _ = run(capsys, "accuracy", "--producer", "nthlayer-respond", "--core-url", core.url)
    assert "Resolved:          2\n" in out
    assert "(confirmed):  0.600\n" in out


# -- the retrospective of an incident ----------------------------------------


def shown(capsys, core: HttpCore, ref: str) -> tuple[int, str, str]:
    return run(capsys, "retrospective", "--incident-verdict", ref, "--core-url", core.url)


@pytest.mark.parametrize("ref", ["incident", "case", "snap-1", "retro-snap-1", "breach-1",
                                 "breach-2", "triage-snap-1"])
def test_an_incident_is_found_by_any_of_its_ids(capsys, core, ref):
    incident_id = incident(core)
    incident(core, sid="snap-2", breaches=("breach-3",), minutes_ago=100)
    ref = {"incident": incident_id, "case": f"case-{incident_id}"}.get(ref, ref)
    code, out, err = shown(capsys, core, ref)
    assert (code, err) == (0, "")
    assert out.splitlines()[0] == "Retrospective: retro-snap-1"


def test_an_incident_with_no_breach_is_found_by_responds_first_verdict(capsys, core):
    incident_id = incident(core, breaches=())
    assert "retro-snap-1" in shown(capsys, core, incident_id)[1]


def test_the_figures_shown_are_the_ones_learn_wrote(capsys, core):
    incident(core, blast=("fraud-detect", "payments", "ledger", "search"))
    _, out, _ = shown(capsys, core, "snap-1")
    assert out.splitlines() == [
        "Retrospective: retro-snap-1",
        "  Service:      fraud-detect",
        "  Snapshot:     snap-1",
        "  Closed by:    quiet",
        "  Duration:     10.0 minutes",
        "  Decisions:    2 affected",
        "  Verdicts:     3 in chain",
        "  Blast radius: fraud-detect, payments, ledger, search",
        "  Recommendations:",
        "    - [slo_gate] Block model deploys when judgment SLO is breached",
        "    - [dependency_review] Blast radius of 4 services suggests tight coupling",
    ]


@pytest.mark.parametrize("fields", [{}, {"data": None}, {"data": {}}])
def test_a_retrospective_with_no_figures_is_shown(capsys, core, fields):
    """Core requires no ``data`` of an assessment."""
    core.assessments.append({"id": "retro-s", "kind": "retrospective", "created_at": at(1),
                             "service": "svc", **fields})
    code, out, _ = shown(capsys, core, "s")
    assert code == 0
    assert out.splitlines()[4:] == [
        "  Duration:     0.0 minutes", "  Decisions:    0 affected",
        "  Verdicts:     0 in chain", "  Blast radius: unknown"]
    assert run(capsys, "recommendations", "--incident", "s", "--core-url", core.url)[0] == 0


def test_a_snapshot_older_than_the_newest_page_still_finds_its_retrospective(capsys, core):
    incident(core)
    core.answers["/assessments"] = (200, [])
    assert "retro-snap-1" in shown(capsys, core, "snap-1")[1]


def test_a_snapshot_older_than_the_newest_page_with_no_retrospective_says_so(capsys, core):
    incident(core)
    core.assessments[:] = [a for a in core.assessments if a["id"] != "retro-snap-1"]
    core.answers["/assessments"] = (200, [])
    assert shown(capsys, core, "snap-1") == (
        1, "", "error: snap-1 has no retrospective yet: learn writes it once the incident "
        f"has gone quiet (core: {core.url})")


@pytest.mark.parametrize("fields", [
    {}, {"data": None}, {"data": {}}, {"data": "text"}, {"data": ["breach-1"]}, {"data": 5},
    {"data": {"parent_ids": None}}, {"data": {"parent_ids": 5}}, {"data": {"parent_ids": "breach-1"}}])
def test_a_snapshot_that_names_no_breach_is_passed_over(capsys, core, fields):
    """Core stores a snapshot's data as it came, whatever it is."""
    incident(core)
    core.assessments.append({"id": "bare", "kind": "correlation_snapshot", "created_at": at(1),
                             "service": "svc", **fields})
    assert "retro-snap-1" in shown(capsys, core, "breach-1")[1]
    assert ("/assessments", {"kind": "correlation_snapshot", "limit": "1000"}) in core.requests


@pytest.mark.parametrize("data", [
    "breach-1", ["breach-1"], {"parent_ids": "breach-1"}, {"parent_ids": "breach-10"},
    {"parent_ids": {"breach-1": 1}}, {"parent_ids": [["breach-1"]]}])
def test_a_snapshot_of_the_wrong_shape_does_not_name_a_breach(capsys, core, data):
    verdict(core, "breach-1", vtype="quality_breach")
    core.assessments.append({"id": "odd", "kind": "correlation_snapshot", "created_at": at(1),
                             "service": "svc", "data": data})
    assert "correlation snapshots names breach-1" in shown(capsys, core, "breach-1")[2]


def test_a_snapshot_a_verdict_names_is_preferred_to_one_that_shares_its_breach(capsys, core):
    incident(core, sid="snap-1", breaches=("breach-1",), minutes_ago=120)
    incident(core, sid="snap-2", breaches=("breach-1",), minutes_ago=110)
    assert "retro-snap-1\n" in shown(capsys, core, "triage-snap-1")[1]
    assert "retro-snap-2\n" in shown(capsys, core, "triage-snap-2")[1]


def test_the_newest_snapshot_with_a_retrospective_answers_for_a_shared_breach(capsys, core):
    incident(core, sid="snap-1", breaches=("breach-1",), minutes_ago=120)
    incident(core, sid="snap-2", breaches=("breach-1",), minutes_ago=110)
    incident(core, sid="snap-3", breaches=("breach-1",), minutes_ago=100, written=False)
    assert "retro-snap-2\n" in shown(capsys, core, "breach-1")[1]


@pytest.mark.parametrize("ref", ["incident", "snap-1", "breach-1"])
def test_an_incident_still_open_says_so(capsys, core, ref):
    incident_id = incident(core, written=False)
    ref = incident_id if ref == "incident" else ref
    assert shown(capsys, core, ref) == (
        1, "", f"error: {ref} has no retrospective yet: learn writes it once the incident "
        f"has gone quiet (core: {core.url})")


@pytest.mark.parametrize("seed", ["case", {}, {"parent_ids": None}])
def test_an_incident_no_snapshot_names_says_so(capsys, core, seed):
    """Core takes null for a verdict's parent_ids, and nothing else but a list."""
    incident(core)
    if seed == "case":
        core.put_case("case-X", "pruned-breach")
    else:
        verdict(core, "X", vtype="quality_breach", **seed)
    assert shown(capsys, core, "X") == (
        1, "", "error: none of core's newest 1000 correlation snapshots names X, "
        f"so its retrospective cannot be found (core: {core.url})")


def test_an_assessment_of_another_kind_is_no_incident(capsys, core):
    core.assessments.append({"id": "asm-1", "kind": "slo_state", "created_at": at(1), "service": "s"})
    assert shown(capsys, core, "asm-1")[2] == (
        f"error: core holds no incident, case, snapshot or verdict asm-1 (core: {core.url})")


def test_an_id_core_does_not_know_says_so(capsys, core):
    incident(core)
    assert shown(capsys, core, "INC-NOPE") == (
        1, "", f"error: core holds no incident, case, snapshot or verdict INC-NOPE (core: {core.url})")


@pytest.mark.parametrize("ref", ["", ".", "..", "a/b", "a?b", "a b"])
def test_what_cannot_be_an_id_is_refused_without_asking_core(capsys, core, ref):
    code, _, err = shown(capsys, core, ref)
    assert code == 1
    assert err.startswith(f"error: {ref!r} is not an id: ")
    assert core.requests == []


def test_a_retrospective_needs_an_incident(capsys):
    assert run(capsys, "retrospective")[0] == 2


@pytest.mark.parametrize("flag", ["--specs-dir", "--decision-store"])
def test_options_for_building_one_do_not_apply_to_core(capsys, core, flag):
    code, _, err = run(capsys, "retrospective", "--incident-verdict", "snap-1",
                       "--core-url", core.url, flag, "x")
    assert code == 1
    assert "do not apply" in err


# -- recommendations ---------------------------------------------------------


def test_the_plan_for_an_incident_is_printed(capsys, core):
    incident(core)
    code, out, err = run(capsys, "recommendations", "--incident", "snap-1", "--core-url", core.url)
    assert (code, err) == (0, "")
    plan = yaml.safe_load(out)
    assert plan["metadata"]["incident"] == "snap-1"
    # ledger is declared, and fraud-detect is the service itself.
    assert [(r["service"], r["type"], r["proposed_value"])
            for r in plan["recommendations"]] == [
        ("fraud-detect", "add_dependency", {"service": "component:default/payments"})]


def test_an_incident_has_one_plan_whichever_id_is_asked_for(capsys, core):
    """--include picks by recommendation id, and --pr's branch has the incident's."""
    incident_id = incident(core)
    refs = ["snap-1", "retro-snap-1", "breach-1", incident_id, f"case-{incident_id}"]
    plans = [yaml.safe_load(run(capsys, "recommendations", "--incident", ref,
                                "--core-url", core.url)[1]) for ref in refs]
    for plan in plans:
        plan["metadata"].pop("generated_at", None)
    assert plans == [plans[0]] * len(refs)


def test_an_incident_whose_service_has_a_slash_says_why_it_cannot_be_read(capsys, core):
    """Before opensrm-a62mf correlate put the service in the snapshot's id as it
    was, and core still holds those. Common's client sends no request for one."""
    incident_id = incident(core, sid="csn-team/pay-1", written=False)
    assert shown(capsys, core, incident_id) == (
        1, "", "error: retro-csn-team/pay-1 cannot be read: core has no address for an id with "
        f"a '/', which this one has from its service's name (core: {core.url})")


def test_a_plan_written_to_a_file_is_not_printed_too(capsys, core, tmp_path):
    incident(core)
    out_file = tmp_path / "plan.yaml"
    assert run(capsys, "recommendations", "--incident", "snap-1", "--core-url", core.url,
               "--output", str(out_file)) == (0, "", "")
    printed = run(capsys, "recommendations", "--from", str(out_file))[1]
    assert yaml.safe_load(printed) == yaml.safe_load(out_file.read_text())


def test_an_incidents_plan_applies_to_the_manifest(capsys, core, tmp_path):
    incident(core)
    manifest = tmp_path / "fraud-detect.yaml"
    manifest.write_text("apiVersion: opensrm.nthlayer.io/v2\nmetadata:\n  name: fraud-detect\nspec: {}\n")
    code, out, _ = run(capsys, "recommendations", "--incident", "snap-1", "--core-url", core.url,
                       "--apply-to", str(tmp_path))
    assert (code, out) == (0, "")
    assert yaml.safe_load(manifest.read_text())["spec"]["dependencies"] == [
        {"service": "component:default/payments"}]


def test_dependencies_the_retrospective_could_not_read_are_noted(capsys, core):
    incident(core, manifest=False)
    code, out, err = run(capsys, "recommendations", "--incident", "snap-1", "--core-url", core.url)
    assert code == 0
    assert len(yaml.safe_load(out)["recommendations"]) == 2
    assert "does not say which dependencies fraud-detect declares" in err


@pytest.mark.parametrize("ref", ["snap-1", "breach-1"])
@pytest.mark.parametrize("blast", [("fraud-detect",), ()])  # with (), the engine logs a line
def test_an_incident_that_gives_none_says_so(capsys, core, blast, ref):
    structlog.reset_defaults()  # as in a new process
    incident(core, blast=blast)
    code, out, err = run(capsys, "recommendations", "--incident", ref, "--core-url", core.url)
    assert code == 0
    assert yaml.safe_load(out)["recommendations"] == []
    assert err.splitlines()[-1] == f"note: {ref} gives no recommendations"


def test_an_incident_is_read_from_the_local_core_by_default(monkeypatch):
    asked = []
    monkeypatch.setattr("nthlayer_workers.learn.cli._find_retrospective",
                        lambda url, ref: asked.append((url, ref)) or {"id": "retro-s", "data": {}})
    main(["recommendations", "--incident", "INC-1"])
    assert asked == [("http://localhost:8000", "INC-1")]


def test_a_core_url_with_a_plan_file_is_refused(capsys, tmp_path):
    code, _, err = run(capsys, "recommendations", "--from", str(tmp_path / "p"), "--core-url", "http://x")
    assert code == 1
    assert "--core-url requires --incident" in err


# -- core cannot answer ------------------------------------------------------


@pytest.mark.parametrize("path, argv, what", [
    ("/verdicts", ("list",), "verdicts"),
    ("/verdicts", ("accuracy", "--producer", "p"), "verdicts"),
    ("/assessments/snap-1", ("retrospective", "--incident-verdict", "snap-1"), "the retrospective"),
    ("/assessments/retro-snap-1", ("recommendations", "--incident", "snap-1"), "the retrospective"),
    ("/cases/breach-1", ("retrospective", "--incident-verdict", "breach-1"), "the case"),
    ("/cases/case-breach-1", ("retrospective", "--incident-verdict", "breach-1"), "the case"),
    ("/verdicts/breach-1", ("retrospective", "--incident-verdict", "breach-1"),
     "the incident's verdict"),
    ("/assessments", ("retrospective", "--incident-verdict", "breach-1"), "correlation snapshots"),
    ("/assessments/retro-snap-1", ("retrospective", "--incident-verdict", "breach-1"),
     "the retrospective"),
])
@pytest.mark.parametrize("answer, why", [
    ((401, {"error": "unauthorized"}), "unauthorized (status 401)"),
    ((422, {"error": "invalid", "detail": {"message": "m"}}), "invalid (status 422)"),
    ((200, "not a record"), "unexpected answer"),
], ids=["refused", "invalid", "unreadable"])
def test_a_core_that_does_not_answer_is_an_error(capsys, core, path, argv, what, answer, why):
    incident(core)
    core.answers[path] = answer
    code, out, err = run(capsys, *argv, "--core-url", core.url)
    assert (code, out, err) == (1, "", f"error: could not read {what} from core: {why} (core: {core.url})")


def test_no_answer_and_no_account_of_it_is_an_error():
    with pytest.raises(core_reads.CoreReadError, match="^could not read it from core: timeout$"):
        core_reads._data(APIResult(ok=False, status_code=0, error="timeout"), "it", list)


def test_a_core_that_is_not_there_is_an_error(capsys, monkeypatch):
    monkeypatch.setattr("nthlayer_common.api_client.CoreAPIClient", partial(CoreAPIClient, max_retries=0))
    url = "http://127.0.0.1:9"
    assert run(capsys, "list", "--core-url", url)[2] == (
        "error: could not read verdicts from core: connection_failed: All 1 attempts failed: "
        f"ConnectError: All connection attempts failed (core: {url})")


@pytest.mark.parametrize("argv", [
    ("list",), ("accuracy", "--producer", "p"), ("retrospective", "--incident-verdict", "v"),
    ("recommendations", "--incident", "v")])
@pytest.mark.parametrize("url", [
    "", " ", "localhost:8000", "core", "ftp://core", "http://", "http://[::1",
    "http://core:99999", "http://core:0", "http://core:port"])
def test_an_address_that_is_no_url_is_refused(capsys, monkeypatch, tmp_path, argv, url):
    """An empty one too, as from an unset variable: no command falls back to
    the file, or to the local core."""
    monkeypatch.chdir(tmp_path)
    code, out, err = run(capsys, *argv, "--core-url", url)
    assert (code, out) == (2, "")
    assert err.endswith(
        f"error: argument --core-url: {url!r} is not an address like http://localhost:8000\n")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("url", ["https://core", "http://10.0.0.1:8000/nthlayer/", "http://[::1]:8000"])
def test_an_address_is_used_as_given(url):
    assert _core_url(url) == url


def test_an_address_only_the_client_refuses_is_an_error(capsys):
    url = "http://core/\x7f"
    code, out, err = run(capsys, "list", "--core-url", url)
    assert (code, out) == (1, "")
    assert err.startswith(f"error: could not read core at {url}: ")


@pytest.mark.parametrize("error", [
    httpx.DecodingError, httpx.TooManyRedirects])
def test_an_error_the_client_lets_through_is_an_error(capsys, monkeypatch, error):
    """It answers for every other one (nthlayer-common 6.7.2 ``_request``)."""
    async def broken(*_args, **_kwargs):
        raise error("it broke")

    monkeypatch.setattr(CoreAPIClient, "_request", broken)
    assert run(capsys, "list", "--core-url", "http://core") == (
        1, "", "error: could not read core at http://core: it broke")


def test_an_address_that_does_not_speak_http_is_an_error(capsys):
    with socket.create_server(("127.0.0.1", 0)) as server:
        def greet() -> None:
            while True:
                try:
                    peer, _ = server.accept()
                except OSError:
                    return
                with peer:
                    peer.recv(65536)
                    peer.sendall(b"SSH-2.0-OpenSSH_9.9\r\n")
        thread = threading.Thread(target=greet, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.getsockname()[1]}"
        code, out, err = run(capsys, "list", "--core-url", url)
        server.shutdown(socket.SHUT_RDWR)
        thread.join()
    assert (code, out) == (1, "")
    assert err.startswith("error: could not read verdicts from core: connection_failed: ")
    assert "RemoteProtocolError" in err and err.endswith(f" (core: {url})")


def test_a_token_core_could_never_accept_is_an_error(capsys, monkeypatch):
    monkeypatch.setenv("NTHLAYER_CORE_TOKEN", "a\nb")
    code, _, err = run(capsys, "list", "--core-url", "http://127.0.0.1:9")
    assert code == 1
    assert err.startswith("error: NTHLAYER_CORE_TOKEN ")
    assert "a\nb" not in err


def test_a_core_without_the_assessment_route_is_named(capsys, core):
    incident(core)
    core.answers["/assessments/snap-1"] = (404, b"Not Found")  # Starlette's, for no such route
    code, _, err = shown(capsys, core, "snap-1")
    assert code == 1
    assert "needs 5.7.0" in err


# -- the SQLite file ---------------------------------------------------------


@pytest.mark.parametrize("argv, exits", [
    (("list",), 0), (("accuracy", "--producer", "p"), 0),
    (("retrospective", "--incident-verdict", "not-held"), 1)])
@pytest.mark.parametrize("db", ["mine.db", None])
def test_reading_a_file_says_that_serve_does_not_write_it(
        capsys, tmp_path, monkeypatch, argv, exits, db):
    monkeypatch.chdir(tmp_path)
    code, _, err = run(capsys, *argv, *(("--db", db) if db else ()))
    assert code == exits
    assert err.startswith(f"note: reading {db or 'verdicts.db'}, a file serve does not write")
    assert (tmp_path / (db or "verdicts.db")).exists()


def test_a_file_and_a_core_cannot_both_be_read(capsys):
    assert run(capsys, "list", "--db", "x", "--core-url", "http://x")[0] == 2
