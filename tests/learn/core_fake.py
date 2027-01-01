"""An in-memory stand-in for the parts of core's HTTP API that learn's
retrospective reads.

Its lineage rule is a COPY of core's, not a check of it. Core's
``Store._populate_lineage`` records, for each id in a verdict's
``parent_ids``, the parent and every ancestor the parent already has, with no
check that the id is a verdict; ``descendants_of`` then returns the verdicts
recorded under an ancestor id, nearest first. This class does the same. If
core changes, this copy does not notice: core pins the behaviour itself in
``test_descendants_of_an_assessment_id_returns_the_chain_that_names_it``
(opensrm-brms), and the three-tier harness is to assert the real seam
(opensrm-mtxr). When opensrm-7t3q's typed relations land, this file,
``fetch_incident_chain`` and those two change together.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable

from nthlayer_common.api_client import APIResult

from tests.core_feed import NoFeed

# -- core's read: store.py _with_derived (nthlayer-core 4.2.0 to 4.4.4) ------
#
# A COPY of core's rule, read from its source and CLAUDE.md hard rule 2, not
# from learn [opensrm-5lo1, opensrm-i0jq]. Every verdict read
# (``get_verdict``, ``query_verdicts``, ``descendants_of``) returns the
# verdict's outcome in effect and ``derived = {reversed, outcome_in_effect_id}``:
#
# - an outcome child names the verdict by an ``outcome_of`` relation, or is a
#   legacy ``outcome_resolution`` row naming it in ``parent_ids`` with no
#   ``outcome_of`` relation at all;
# - the child in effect has the latest ``created_at``, a tie going to the row
#   stored last (core's rowid; here, insertion order); its ``outcome`` replaces
#   the verdict's, or, for a legacy child with none, one built from its
#   top-level ``outcome_status`` and ``resolution``;
# - ``reversed``: a ``reverses`` relation names the verdict, or its stored
#   status is ``overridden`` and it names nothing by ``outcome_of`` or
#   ``reverses`` (overridden in place by a core before opensrm-9pz6).


def relation_targets(verdict: dict, kinds: set[str]) -> set[str]:
    relations = verdict.get("relations")
    if not isinstance(relations, list):
        return set()
    return {r["id"] for r in relations if isinstance(r, dict) and r.get("kind") in kinds}


def _is_outcome_child_per_core(child: dict, verdict_id: str) -> bool:
    # Core's rule, legacy parent_ids children included. Not learn's
    # _names_as_outcome_of, which asks only about children written now.
    if verdict_id in relation_targets(child, {"outcome_of"}):
        return True
    return (child.get("type") == "outcome_resolution"
            and verdict_id in (child.get("parent_ids") or [])
            and not relation_targets(child, {"outcome_of"}))


def core_read(stored: dict, rows: Iterable[dict]) -> dict:
    """``stored`` as core returns it, ``rows`` being every verdict core holds
    in the order it stored them."""
    rows = list(rows)
    verdict = copy.deepcopy(stored)
    vid = verdict["id"]
    reversed_ = any(vid in relation_targets(v, {"reverses"}) for v in rows)
    stored_outcome = stored.get("outcome")
    if (isinstance(stored_outcome, dict) and stored_outcome.get("status") == "overridden"
            and not relation_targets(stored, {"outcome_of", "reverses"})):
        reversed_ = True
    children = [(i, v) for i, v in enumerate(rows) if _is_outcome_child_per_core(v, vid)]
    in_effect = None
    if children:
        _, in_effect = max(children, key=lambda c: (c[1].get("created_at") or "", c[0]))
        outcome = in_effect.get("outcome")
        verdict["outcome"] = (
            copy.deepcopy(outcome) if isinstance(outcome, dict)
            else {"status": in_effect.get("outcome_status"),
                  "resolution": in_effect.get("resolution")}
        )
    verdict["derived"] = {
        "reversed": reversed_,
        "outcome_in_effect_id": in_effect["id"] if in_effect else None,
    }
    return verdict


def ok(data=None, status_code: int = 200) -> APIResult:
    return APIResult(ok=True, status_code=status_code, data=data if data is not None else {})


def failed(status_code: int = 503) -> APIResult:
    return APIResult(ok=False, status_code=status_code, error="unavailable")


class FakeCore(NoFeed):
    """Verdicts with lineage, assessments and cases, behind the client's
    method names. ``fail`` names methods that answer 503 until removed."""

    # False stands for a core before 4.2.0, which returned rows as stored.
    derives = True
    # False stands for a core before 5.8.0, which has no ``state=open`` and
    # answers it, like any state no case has, with an empty list.
    knows_open = True

    def __init__(self) -> None:
        self.verdicts: dict[str, dict] = {}
        # descendant id -> {ancestor id: hop distance}
        self._ancestors: dict[str, dict[str, int]] = {}
        self.assessments: list[dict] = []
        self.cases: dict[str, dict] = {}
        self.submitted: list[dict] = []
        self.refused: list[dict] = []
        self.fail: set[str] = set()
        # Ids whose descendants read fails, and every descendants read asked.
        self.fail_descendants_of: set[str] = set()
        self.descendant_reads: list[str] = []
        self.manifests: list[dict] = []

    # -- writes ---------------------------------------------------------

    def put_verdict(self, verdict: dict) -> dict:
        vid = verdict["id"]
        self.verdicts[vid] = verdict
        mine = self._ancestors.setdefault(vid, {})
        for parent in verdict.get("parent_ids") or []:
            mine[parent] = min(mine.get(parent, 1), 1)
            for ancestor, hops in self._ancestors.get(parent, {}).items():
                mine[ancestor] = min(mine.get(ancestor, hops + 1), hops + 1)
        return verdict

    def put_case(self, case_id: str, underlying_verdict: str, state: str = "pending",
                 service: str = "fraud-detect") -> None:
        """A case as respond creates it (``_create_case_for_incident``) and
        core stores it: ``state`` is core's, pending until leased or resolved."""
        self.cases[case_id] = {
            "id": case_id, "kind": "incident", "underlying_verdict": underlying_verdict,
            "service": service, "state": state,
        }

    # -- the client surface learn uses ------------------------------------

    async def get_assessments(self, kind=None, **_kwargs):
        if "get_assessments" in self.fail:
            return failed()
        # Newest first, one page: core's ORDER BY created_at DESC LIMIT.
        found = [a for a in self.assessments if kind is None or a.get("kind") == kind]
        found.sort(key=lambda a: a.get("created_at", ""), reverse=True)
        return ok(found[: _kwargs.get("limit", 100)])

    async def get_verdict(self, verdict_id):
        if "get_verdict" in self.fail:
            return failed()
        if verdict_id not in self.verdicts:
            return APIResult(ok=False, status_code=404, error="not_found")
        return ok(self._read(self.verdicts[verdict_id]))

    async def get_descendants(self, verdict_id):
        self.descendant_reads.append(verdict_id)
        if "get_descendants" in self.fail or verdict_id in self.fail_descendants_of:
            return failed()
        found = [
            (ancestors[verdict_id], vid)
            for vid, ancestors in self._ancestors.items()
            if verdict_id in ancestors
        ]
        return ok([self._read(self.verdicts[vid]) for _hops, vid in sorted(found)])

    def _read(self, stored: dict) -> dict:
        return core_read(stored, self.verdicts.values()) if self.derives else stored

    async def get_cases(self, *, state=None, priority=None, service=None, limit=100):
        if "get_cases" in self.fail:
            return failed()
        cases = [
            c for c in self.cases.values()
            if (state is None or c["state"] == state
                or (state == "open" and self.knows_open and c["state"] != "resolved"))
            and (service is None or c["service"] == service)
        ]
        return ok(cases[:min(limit, 1000)])  # core's LIMIT_CAP

    async def get_manifests(self):
        return ok(list(self.manifests))

    async def submit_assessment(self, envelope):
        if "submit_assessment" in self.fail:
            return failed()
        assessment = envelope.get("data", envelope)
        # Core's assessments table is keyed on id: a second one is a 409.
        if any(a.get("id") == assessment.get("id") for a in self.assessments):
            self.refused.append(assessment)
            return APIResult(ok=False, status_code=409, error="duplicate")
        self.submitted.append(assessment)
        # Core stores what is submitted: a later read finds it.
        self.assessments.append(assessment)
        return ok(status_code=201)

    @property
    def retrospectives(self) -> list[dict]:
        return [a for a in self.submitted if a.get("kind") == "retrospective"]
