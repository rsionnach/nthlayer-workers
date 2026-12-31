"""The ``nthlayer-learn`` commands answering from core [opensrm-8e06].

The retrospectives are written by learn's own module, and the incident's ids
made by respond's own rule, so neither shape is restated here.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from nthlayer_common.verdicts.core import create, resolve
from nthlayer_common.verdicts.sqlite_store import SQLiteVerdictStore

from nthlayer_workers.learn import core_reads
from nthlayer_workers.learn.cli import main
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
    """The child core writes for ``POST /verdicts/{id}/outcome``."""
    return core.put_verdict({
        "id": f"out-{target}", "type": "outcome_resolution", "created_at": at(minutes_ago),
        "service": "fraud-detect", "producer": {"system": "nthlayer-respond"},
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
])
def test_list_filters(capsys, three, argv, expected):
    assert listed(capsys, three, *argv) == expected


def test_list_prints_one_line_a_verdict(capsys, three):
    code, out, _ = run(capsys, "list", "--core-url", three.url)
    assert code == 0
    rows = [line.split("  ") for line in out.splitlines()]
    assert [r[0] for r in rows] == ["new", "breach", "old"]
    assert rows[2][1] == at(30)[:16].replace("T", " ")
    assert [c.strip() for c in rows[2][2:]] == [
        "confirmed", "", "conf=0.80", "nthlayer-respond", "triage", "fraud-detect"]
    assert "-" in [c.strip() for c in rows[1]]  # a breach names no producer


@pytest.mark.parametrize("stored", [None, "high", True, {}])
def test_list_shows_a_verdict_with_no_number_for_a_confidence(capsys, core, stored):
    verdict(core, "v", confidence=stored)
    assert "conf=-  " in run(capsys, "list", "--core-url", core.url)[1]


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


def test_more_verdicts_in_one_instant_than_a_page_is_an_error(capsys, core, monkeypatch):
    monkeypatch.setattr(core_reads, "PAGE_LIMIT", 3)
    for i in range(4):
        verdict(core, f"v{i}", 60)
    code, out, err = run(capsys, "accuracy", "--producer", "nthlayer-respond", "--core-url", core.url)
    assert (code, out) == (1, "")
    assert "share the time" in err


# -- accuracy ----------------------------------------------------------------


def test_accuracy_agrees_with_the_store_on_the_same_verdicts(capsys, core, tmp_path):
    """The SQLite store's figures are the reference: the same verdicts, resolved
    the same way, in both."""
    db = tmp_path / "verdicts.db"
    store = SQLiteVerdictStore(db)
    outcomes = ["confirmed", "confirmed", "overridden", "partial", None, None, None, "confirmed"]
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
    assert "Total verdicts:    8" in from_core and "Resolved:          5" in from_core


def test_accuracy_reads_only_the_window(capsys, core):
    verdict(core, "in", 30)
    verdict(core, "out", 90)
    _, out, _ = run(capsys, "accuracy", "--producer", "nthlayer-respond",
                    "--window", "1h", "--core-url", core.url)
    assert "Total verdicts:    1\n" in out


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
    incident(core)
    _, out, _ = shown(capsys, core, "snap-1")
    assert out.splitlines() == [
        "Retrospective: retro-snap-1",
        "  Service:      fraud-detect",
        "  Snapshot:     snap-1",
        "  Closed by:    quiet",
        "  Duration:     10.0 minutes",
        "  Decisions:    2 affected",
        "  Verdicts:     3 in chain",
        "  Blast radius: fraud-detect, payments, ledger",
        "  Recommendations:",
        "    - [slo_gate] Block model deploys when judgment SLO is breached",
    ]


def test_the_newest_snapshot_with_a_retrospective_answers_for_a_shared_breach(capsys, core):
    incident(core, sid="snap-1", breaches=("breach-1",), minutes_ago=120)
    incident(core, sid="snap-2", breaches=("breach-1",), minutes_ago=110)
    incident(core, sid="snap-3", breaches=("breach-1",), minutes_ago=100, written=False)
    assert "retro-snap-2\n" in shown(capsys, core, "breach-1")[1]


@pytest.mark.parametrize("ref", ["incident", "snap-1", "breach-1"])
def test_an_incident_still_open_says_so(capsys, core, ref):
    incident_id = incident(core, written=False)
    code, out, err = shown(capsys, core, incident_id if ref == "incident" else ref)
    assert (code, out) == (1, "")
    assert "no retrospective yet" in err


@pytest.mark.parametrize("seed", ["case", "verdict"])
def test_an_incident_no_snapshot_names_says_so(capsys, core, seed):
    if seed == "case":
        core.put_case("case-X", "pruned-breach")
    else:
        verdict(core, "X", vtype="quality_breach")
    code, _, err = shown(capsys, core, "X")
    assert code == 1
    assert "correlation snapshots names X" in err


def test_an_id_core_does_not_know_says_so(capsys, core):
    incident(core)
    code, _, err = shown(capsys, core, "INC-NOPE")
    assert code == 1
    assert "core holds no incident, case, snapshot or verdict INC-NOPE" in err


@pytest.mark.parametrize("ref", ["", ".", "..", "a/b", "a?b", "a b"])
def test_what_cannot_be_an_id_is_refused_without_asking_core(capsys, core, ref):
    code, _, err = shown(capsys, core, ref)
    assert code == 1
    assert "is not an id" in err
    assert core.requests == []


@pytest.mark.parametrize("flag", ["--specs-dir", "--decision-store"])
def test_options_for_building_one_do_not_apply_to_core(capsys, core, flag):
    code, _, err = run(capsys, "retrospective", "--incident-verdict", "snap-1",
                       "--core-url", core.url, flag, "x")
    assert code == 1
    assert "do not apply" in err


# -- recommendations ---------------------------------------------------------


def test_the_plan_for_an_incident_is_printed(capsys, core):
    incident_id = incident(core)
    code, out, err = run(capsys, "recommendations", "--incident", incident_id, "--core-url", core.url)
    assert (code, err) == (0, "")
    plan = yaml.safe_load(out)
    assert plan["metadata"]["incident"] == incident_id
    # ledger is declared, and fraud-detect is the service itself.
    assert [(r["service"], r["type"], r["proposed_value"])
            for r in plan["recommendations"]] == [
        ("fraud-detect", "add_dependency", {"service": "component:default/payments"})]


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


@pytest.mark.parametrize("blast", [("fraud-detect",), ()])  # with (), the engine logs a line
def test_an_incident_that_gives_none_says_so(capsys, core, blast):
    incident(core, blast=blast)
    code, out, err = run(capsys, "recommendations", "--incident", "snap-1", "--core-url", core.url)
    assert code == 0
    assert yaml.safe_load(out)["recommendations"] == []
    assert err.splitlines()[-1] == "note: snap-1 gives no recommendations"


def test_an_incident_is_read_from_the_local_core_by_default(monkeypatch):
    asked = []
    monkeypatch.setattr("nthlayer_workers.learn.cli._find_retrospective",
                        lambda url, ref: asked.append((url, ref)) or {"data": {}})
    main(["recommendations", "--incident", "INC-1"])
    assert asked == [("http://localhost:8000", "INC-1")]


def test_a_core_url_with_a_plan_file_is_refused(capsys, tmp_path):
    code, _, err = run(capsys, "recommendations", "--from", str(tmp_path / "p"), "--core-url", "http://x")
    assert code == 1
    assert "--core-url requires --incident" in err


# -- core cannot answer ------------------------------------------------------


@pytest.mark.parametrize("path, argv", [
    ("/verdicts", ("list",)),
    ("/verdicts", ("accuracy", "--producer", "p")),
    ("/assessments/snap-1", ("retrospective", "--incident-verdict", "snap-1")),
    ("/assessments/retro-snap-1", ("recommendations", "--incident", "snap-1")),
    ("/cases/breach-1", ("retrospective", "--incident-verdict", "breach-1")),
    ("/cases/case-breach-1", ("retrospective", "--incident-verdict", "breach-1")),
    ("/verdicts/breach-1", ("retrospective", "--incident-verdict", "breach-1")),
    ("/assessments", ("retrospective", "--incident-verdict", "breach-1")),
    ("/assessments/retro-snap-1", ("retrospective", "--incident-verdict", "breach-1")),
])
@pytest.mark.parametrize("answer", [(401, {"error": "unauthorized"}), (200, "not a record")],
                         ids=["refused", "unreadable"])
def test_a_core_that_does_not_answer_is_an_error(capsys, core, path, argv, answer):
    incident(core)
    core.answers[path] = answer
    code, out, err = run(capsys, *argv, "--core-url", core.url)
    assert (code, out) == (1, "")
    assert "from core: " in err
    if answer[0] == 401:
        assert "unauthorized (status 401)" in err


def test_a_core_without_the_assessment_route_is_named(capsys, core):
    incident(core)
    core.answers["/assessments/snap-1"] = (404, {"detail": "Not Found"})
    code, _, err = shown(capsys, core, "snap-1")
    assert code == 1
    assert "needs 5.7.0" in err


# -- the SQLite file ---------------------------------------------------------


@pytest.mark.parametrize("argv", [("list",), ("accuracy", "--producer", "p")])
@pytest.mark.parametrize("db", ["mine.db", None])
def test_reading_a_file_says_that_serve_does_not_write_it(capsys, tmp_path, monkeypatch, argv, db):
    monkeypatch.chdir(tmp_path)
    code, _, err = run(capsys, *argv, *(("--db", db) if db else ()))
    assert code == 0
    assert err.startswith(f"note: reading {db or 'verdicts.db'}, a file serve does not write")
    assert (tmp_path / (db or "verdicts.db")).exists()


def test_a_file_and_a_core_cannot_both_be_read(capsys):
    assert run(capsys, "list", "--db", "x", "--core-url", "http://x")[0] == 2
