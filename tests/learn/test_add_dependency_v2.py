"""An add_dependency recommendation on a v2 manifest [opensrm-tct0].

v2 names a dependency by entity ref under ``service:`` and has no ``type`` key
(opensrm spec/v2/AUTHORING.md 7.5), so what is applied must load again with
nthlayer-common's parser.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
import yaml
from nthlayer_common.manifest import load_manifest

from nthlayer_workers.learn._apply import (
    apply_recommendations,
    dependency_in_manifest_shape,
    reason_not_in_v2,
)
from nthlayer_workers.learn.recommendations import (
    OutcomeKind,
    SpecRecommendation,
    analyze_incident,
    parse_plan_file,
)

# opensrm spec/v2/examples/minimal.yaml, under another name.
V2 = """\
apiVersion: opensrm.nthlayer.io/v2
kind: ServiceManifest
metadata:
  name: payments-api
spec:
  owner:
    group: "group:default/sre-payments"
  service:
    name: payments-api
    type: api
"""


def _plan(*blast: str) -> SpecRecommendation:
    return analyze_incident({"incident_custom": {
        "trigger_service": "payments-api", "blast_radius": list(blast)}}, "INC-1")


def _specs(tmp_path, *entries: str):
    text = V2
    if entries:
        text += "  dependencies:\n" + "".join(f"    - {e}\n" for e in entries)
    path = tmp_path / "payments-api.yaml"
    path.write_text(text)
    load_manifest(path)  # what an operator has loads before anything is applied
    return path


def _dependencies(path) -> list[str]:
    return [d.name for d in load_manifest(path).dependencies]


@pytest.mark.parametrize("existing", [(), ("service: component:default/auth",)], ids=["none", "one"])
def test_an_applied_dependency_loads(tmp_path, existing):
    path = _specs(tmp_path, *existing)
    result = apply_recommendations(_plan("svc-new", "svc-other"), tmp_path)
    assert result.exit_code == 0
    assert _dependencies(path) == ["auth"] * len(existing) + ["svc-new", "svc-other"]
    assert yaml.safe_load(path.read_text())["spec"]["dependencies"][-1] == {
        "service": "component:default/svc-other"}


@pytest.mark.parametrize("declared", [
    "service: component:default/svc-new", "service: component:svc-new",
    "service: component:shop/svc-new", "service: resource:default/svc-new",
    "{service: component:default/svc-new, name: Shown as this}",
    "service: component:default/shop/svc-new",  # not valid, but it loads as svc-new
    'service: "component:default/ svc-new"',  # common strips the name (_resolve_backstage_ref)
])
def test_a_dependency_declared_in_any_form_is_not_added_again(tmp_path, declared):
    path = _specs(tmp_path, "service: component:default/auth", declared)
    before = path.read_text()
    result = apply_recommendations(_plan("svc-new"), tmp_path)
    assert [r.outcome for r in result.skipped] == [OutcomeKind.ALREADY_APPLIED]
    assert path.read_text() == before


def test_applying_twice_adds_it_once(tmp_path):
    path = _specs(tmp_path)
    apply_recommendations(_plan("svc-new"), tmp_path)
    second = apply_recommendations(_plan("svc-new"), tmp_path)
    assert (second.applied, second.exit_code) == ([], 0)
    assert _dependencies(path) == ["svc-new"]


def test_a_plan_saved_by_an_older_release_still_applies(tmp_path):
    """Before this fix a plan held ``name`` and ``type``, which v2 refuses."""
    plan = _plan("svc-new")
    plan.recommendations[0].proposed_value = {"name": "svc-new", "type": "unknown"}
    plan.generated_at = datetime(2026, 12, 1, tzinfo=UTC)
    saved = tmp_path / "plan.yaml"
    saved.write_text(plan.to_yaml())
    specs = tmp_path / "specs"
    specs.mkdir()
    path = _specs(specs)
    assert apply_recommendations(parse_plan_file(saved), specs).exit_code == 0
    assert _dependencies(path) == ["svc-new"]


def test_a_v1_manifest_gets_the_entry_it_got_before(tmp_path):
    path = tmp_path / "payments-api.yaml"
    path.write_text("apiVersion: srm/v1\nkind: ServiceReliabilityManifest\n"
                    "metadata:\n  name: payments-api\nspec: {}\n")
    for _ in range(2):
        assert apply_recommendations(_plan("svc-new"), tmp_path).exit_code == 0
    assert yaml.safe_load(path.read_text())["spec"]["dependencies"] == [
        {"name": "svc-new", "type": "unknown"}]


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("field, current, proposed, names", [
    ("spec.slos.reversal_rate.target", 98.5, 95.25, "spec.judgment_slo"),
    ("spec.deployment.gates.judgment", None, {"enabled": True}, "nthlayer-workers gate"),
])
def test_a_field_v2_does_not_define_is_not_written(tmp_path, field, current, proposed, names, force):
    """OpenSRM v2 has neither block (spec/v2/examples/migration/api-full-v2.yaml):
    a gate written there was reported as applied, and nothing read it."""
    path = _specs(tmp_path)
    before = path.read_text()
    plan = _plan("svc-new")
    plan.recommendations[0] = replace(
        plan.recommendations[0], type="any", field=field, current_value=current, proposed_value=proposed)
    result = apply_recommendations(plan, tmp_path, force=force)
    assert (result.applied, result.modified_files, result.exit_code) == ([], [], 2)
    [skipped] = result.skipped
    assert skipped.outcome == OutcomeKind.TARGET_PATH_MISSING
    assert names in skipped.detail
    assert path.read_text() == before


def test_the_recommendations_after_a_refused_one_are_applied(tmp_path):
    path = _specs(tmp_path)
    plan = _plan("svc-a", "svc-b")
    plan.recommendations[0] = replace(plan.recommendations[0], field="spec.deployment.gates.judgment")
    result = apply_recommendations(plan, tmp_path)
    assert result.exit_code == 1
    assert _dependencies(path) == ["svc-b"]


def test_a_v1_manifest_still_takes_a_deploy_gate(tmp_path):
    path = tmp_path / "payments-api.yaml"
    path.write_text("apiVersion: srm/v1\nkind: ServiceReliabilityManifest\n"
                    "metadata:\n  name: payments-api\nspec: {}\n")
    plan = _plan("svc-new")
    plan.recommendations[0] = replace(
        plan.recommendations[0], field="spec.deployment.gates.judgment", proposed_value={"enabled": True})
    assert apply_recommendations(plan, tmp_path).exit_code == 0
    assert yaml.safe_load(path.read_text())["spec"]["deployment"]["gates"]["judgment"] == {"enabled": True}


V2_REF, V1_ENTRY = {"service": "component:default/svc"}, {"name": "svc", "type": "unknown"}


@pytest.mark.parametrize("api_version, proposed, written", [
    ("opensrm.nthlayer.io/v2", V1_ENTRY, V2_REF),
    ("opensrm.nthlayer.io/v2", {"service": "resource:shop/svc"}, {"service": "resource:shop/svc"}),
    ("srm/v1", V2_REF, V1_ENTRY),
    ("srm/v1", {"name": "svc", "type": "database"}, {"name": "svc", "type": "database"}),
    ("srm/v1", {"service": "no-kind"}, {"service": "no-kind"}),
    ("srm/v1", {"service": "resource:shop/svc"}, {"service": "resource:shop/svc"}),
    ("opensrm.nthlayer.io/v2", {"service": "component:default/svc", "name": "svc"},
     {"service": "component:default/svc", "name": "svc"}),
    (None, V1_ENTRY, V1_ENTRY),
    (None, V2_REF, V2_REF),
    ("opensrm.nthlayer.io/v2", {"expected_availability": 0.9}, {"expected_availability": 0.9}),
])
def test_a_dependency_is_written_in_the_manifests_own_shape(api_version, proposed, written):
    rec = replace(_plan("svc").recommendations[0], proposed_value=proposed)
    assert dependency_in_manifest_shape({"apiVersion": api_version}, rec).proposed_value == written


# What common's v2 parser says of each (parser/v2.py _parse_dependencies).
NOT_V2 = [
    ({"name": "svc", "type": "database"}, "Dependency missing 'service' field"),
    ({"name": "svc"}, "Dependency missing 'service' field"),
    ({"service": "svc"}, "Invalid Backstage entity reference: 'svc'"),
    ({"service": "component:default/svc", "type": "unknown"}, "v2 has no 'type' key"),
    ({"service": "component:default/svc", "expected_availability": "high"}, "expected_availability"),
    ({"name": None, "type": "unknown"}, "Dependency missing 'service' field"),
    ("svc", "it is not a mapping: 'svc'"),
]


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("entry, why", NOT_V2)
def test_an_entry_that_would_stop_the_manifest_loading_is_not_written(tmp_path, entry, why, force):
    """A plan can be edited, by hand or with --interactive's m key."""
    path = _specs(tmp_path)
    plan = _plan("svc")
    plan = replace(plan, recommendations=[replace(plan.recommendations[0], proposed_value=entry)])
    result = apply_recommendations(plan, tmp_path, force=force)
    [skipped] = result.skipped
    assert (result.applied, result.exit_code) == ([], 2)
    assert skipped.outcome is OutcomeKind.TARGET_PATH_MISSING
    assert skipped.detail.startswith("v2 does not load the dependency: ")
    assert why in skipped.detail
    assert path.read_text() == V2


@pytest.mark.parametrize("entry", [
    {"service": "resource:shop/svc"},
    {"service": "component:svc", "expected_availability": 0.99, "fallback": {"type": "cache"}},
])
def test_an_edited_entry_that_loads_is_written_as_it_is(tmp_path, entry):
    path = _specs(tmp_path)
    plan = _plan("svc")
    plan = replace(plan, recommendations=[replace(plan.recommendations[0], proposed_value=entry)])
    assert apply_recommendations(plan, tmp_path).exit_code == 0
    assert _dependencies(path) == ["svc"]
    assert yaml.safe_load(path.read_text())["spec"]["dependencies"] == [entry]


MISSING = "Dependency missing 'service' field"


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("entries, why", [
    ("    - service: component:ledger\n    - {name: svc, type: unknown}\n", MISSING),
    ("    - {name: svc, type: unknown}\n    - service: component:ledger\n", MISSING),
    ("    - service: component:default/svc\n    - {name: svc, type: unknown}\n", MISSING),
    ("    - {service: svc, name: svc}\n", "Invalid Backstage entity reference: 'svc'. Expected "
     "format: 'component:namespace/name' or 'resource:namespace/name'"),
])
def test_an_entry_an_older_learn_left_in_a_v2_manifest_is_reported(tmp_path, entries, why, force):
    """It stops the manifest loading, so "already applied" would hide it."""
    path = tmp_path / "payments-api.yaml"
    broken = V2 + "  dependencies:\n" + entries
    path.write_text(broken)
    result = apply_recommendations(_plan("svc"), tmp_path, force=force)
    [skipped] = result.skipped
    assert (skipped.outcome, result.exit_code) == (OutcomeKind.TARGET_PATH_MISSING, 2)
    assert skipped.detail == f"the manifest already has this dependency, and does not load: {why}"
    assert path.read_text() == broken


def test_a_service_with_a_slash_is_not_written(tmp_path):
    """schema.json EntityRef allows one '/', and common loads this one as pay."""
    path = _specs(tmp_path)
    [skipped] = apply_recommendations(_plan("shop/pay"), tmp_path).skipped
    assert skipped.outcome is OutcomeKind.TARGET_PATH_MISSING
    assert skipped.detail == ("an entity ref holds one '/': 'component:default/shop/pay' "
                              "would load under another name")
    assert path.read_text() == V2


def test_an_empty_dependencies_key_is_left_as_it_is(tmp_path):
    path = tmp_path / "payments-api.yaml"
    path.write_text(V2 + "  dependencies:\n")
    result = apply_recommendations(_plan("svc"), tmp_path)
    assert [r.outcome for r in result.skipped] == [OutcomeKind.DRIFT_DETECTED]
    assert path.read_text() == V2 + "  dependencies:\n"


@pytest.mark.parametrize("broken", [
    "{name: other, type: unknown}", "{service: 5}", "{service: null}", "{}", "text", "null"])
def test_another_broken_entry_does_not_stop_a_dependency(tmp_path, broken):
    path = tmp_path / "payments-api.yaml"
    path.write_text(V2 + f"  dependencies:\n    - {broken}\n")
    assert apply_recommendations(_plan("svc"), tmp_path).exit_code == 0


def test_a_v1_manifest_takes_an_entry_v2_would_not():
    rec = replace(_plan("svc").recommendations[0], proposed_value={"name": "svc", "type": "database"})
    assert reason_not_in_v2({"apiVersion": "srm/v1"}, rec) is None


def test_only_a_dependency_must_load_as_one():
    rec = replace(_plan("svc").recommendations[0], type="tighten_slo",
                  field="metadata.labels.tier", proposed_value="high")
    assert reason_not_in_v2({"apiVersion": "opensrm.nthlayer.io/v2"}, rec) is None


def test_only_a_dependency_is_reshaped():
    rec = replace(_plan("svc").recommendations[0], type="add_deploy_gate", proposed_value=V1_ENTRY)
    assert dependency_in_manifest_shape({"apiVersion": "opensrm.nthlayer.io/v2"}, rec) is rec


@pytest.mark.parametrize("doc", [None, [], "text"])
def test_a_file_that_is_no_mapping_is_left_to_the_apply_step(doc):
    rec = _plan("svc").recommendations[0]
    assert reason_not_in_v2(doc, rec) is None
    assert dependency_in_manifest_shape(doc, rec) is rec


def test_a_recommendation_with_no_field_is_not_refused():
    rec = replace(_plan("svc").recommendations[0], field=None)
    assert reason_not_in_v2({"apiVersion": "opensrm.nthlayer.io/v2"}, rec) is None
