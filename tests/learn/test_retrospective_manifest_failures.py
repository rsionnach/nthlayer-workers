"""Manifest parse failures are logged and counted (opensrm-oh27).

``_load_manifests_from_specs`` used to swallow ``ManifestLoadError`` with a
bare ``continue`` — no log, no counter, no re-raise. Because the retrospective
computes financial impact per service, that did not produce a questionable
number; it produced a *confident* number computed over a subset, with the
dropped service indistinguishable from one that genuinely had no impact.

The loop's very next branch already logs when it skips a duplicate, so the
convention was established and only the parse-failure branch ignored it.
These tests pin the count at every surface it has to survive:
``_load_manifests_from_specs`` (the warning log carrying file path and error,
plus ``LoadedManifests.parse_failures``), ``build_retrospective``
(``metadata.custom["manifest_parse_failures"]``), and the ``nthlayer-learn
retrospective`` CLI, which is where a person actually reads the number the
skip was quietly shrinking.
"""
from __future__ import annotations

import argparse
import textwrap
import warnings
from pathlib import Path

import pytest
import structlog
from nthlayer_common.manifest import SuffixCollision
from nthlayer_common.verdicts.core import create
from nthlayer_common.verdicts.models import Verdict
from nthlayer_common.verdicts.sqlite_store import SQLiteVerdictStore
from nthlayer_common.verdicts.store import MemoryStore

from nthlayer_workers.learn.cli import _cmd_retrospective
from nthlayer_workers.learn.retrospective import (
    _load_manifests_from_specs,
    build_retrospective,
)

GOOD_MANIFEST = textwrap.dedent("""
    apiVersion: opensrm.nthlayer.io/v2
    kind: ServiceManifest
    metadata: {name: svc-good, labels: {tier: critical}}
    spec:
      owner: {group: group:default/team-a}
      service: {name: svc-good, type: api}
""").strip()

# Unparseable: spec.owner.group is not a valid Backstage entity reference,
# so load_manifest raises ManifestLoadError rather than a YAML error.
BROKEN_MANIFEST = textwrap.dedent("""
    apiVersion: opensrm.nthlayer.io/v2
    kind: ServiceManifest
    metadata: {name: svc-broken, labels: {tier: critical}}
    spec:
      owner: {group: not-an-entity-ref}
      service: {name: svc-broken, type: api}
""").strip()


def _write_specs(specs_dir: Path, *, broken: int = 0) -> Path:
    """Write one parseable manifest plus ``broken`` unparseable ones."""
    specs_dir.mkdir(parents=True, exist_ok=True)
    (specs_dir / "svc-good.yaml").write_text(GOOD_MANIFEST)
    for i in range(broken):
        (specs_dir / f"svc-broken-{i}.yaml").write_text(
            BROKEN_MANIFEST.replace("svc-broken", f"svc-broken-{i}")
        )
    return specs_dir


def _incident() -> Verdict:
    """An incident verdict with no lineage — the minimum ``build_retrospective``
    accepts. ``subject.type='custom'`` because nthlayer-common's
    VALID_SUBJECT_TYPES has no 'incident' bucket and build_retrospective does
    not inspect the incident's own subject.type.
    """
    return create(
        subject={
            "type": "custom",
            "ref": "INC-1",
            "service": "svc-good",
            "summary": "test incident",
        },
        judgment={"action": "flag", "confidence": 0.9, "reasoning": "test"},
        producer={"system": "test"},
        metadata={"custom": {"incident_id": "INC-1"}},
    )


@pytest.fixture
def incident_db(tmp_path: Path) -> tuple[Path, str]:
    """``(db_path, incident_verdict_id)`` for a real on-disk store holding one
    incident. The CLI path opens the DB by path, so a MemoryStore will not do
    (CLAUDE.md rule 14).
    """
    db = tmp_path / "verdicts.db"
    store = SQLiteVerdictStore(str(db))
    incident = _incident()
    store.put(incident)
    store.close()
    return db, incident.id


class TestParseFailureLogged:
    """The skip leaves a trace: file path and error, at warning level."""

    def test_parse_failure_logs_spec_file_and_error(self, tmp_path: Path):
        _write_specs(tmp_path, broken=1)

        with structlog.testing.capture_logs() as logs:
            _load_manifests_from_specs(str(tmp_path))

        failures = [e for e in logs if e["event"] == "manifest_parse_failed"]
        assert len(failures) == 1
        assert failures[0]["log_level"] == "warning"
        assert failures[0]["spec_file"].endswith("svc-broken-0.yaml")
        assert failures[0]["error"]

    def test_clean_specs_dir_logs_no_parse_failure(self, tmp_path: Path):
        _write_specs(tmp_path)

        with structlog.testing.capture_logs() as logs:
            _load_manifests_from_specs(str(tmp_path))

        assert [e for e in logs if e["event"] == "manifest_parse_failed"] == []


class TestParseFailureCount:
    """The count reaches the caller on the result object."""

    def test_count_reflects_unparseable_files(self, tmp_path: Path):
        _write_specs(tmp_path, broken=2)

        loaded = _load_manifests_from_specs(str(tmp_path))

        assert loaded.parse_failures == 2
        assert set(loaded.manifests) == {"svc-good"}

    def test_count_is_zero_for_clean_specs_dir(self, tmp_path: Path):
        _write_specs(tmp_path)

        loaded = _load_manifests_from_specs(str(tmp_path))

        assert loaded.parse_failures == 0
        assert set(loaded.manifests) == {"svc-good"}

    def test_count_is_zero_when_specs_dir_absent(self):
        loaded = _load_manifests_from_specs(None)

        assert loaded.parse_failures == 0
        assert loaded.manifests == {}


class TestRetrospectiveSurfacesParseFailures:
    """``build_retrospective`` carries the count so consumers of the
    financial figure can tell "computed over everything" from "computed
    over a subset". The key is always present — an absent key would be
    indistinguishable from a clean run.
    """

    def test_parse_failure_count_present_in_retro_custom(self, tmp_path: Path):
        _write_specs(tmp_path, broken=1)
        store = MemoryStore()
        incident = _incident()
        store.put(incident)

        retro = build_retrospective(incident.id, store, specs_dir=str(tmp_path))

        assert retro.metadata.custom["manifest_parse_failures"] == 1

    def test_parse_failure_count_zero_when_no_specs_dir(self):
        store = MemoryStore()
        incident = _incident()
        store.put(incident)

        retro = build_retrospective(incident.id, store)

        assert retro.metadata.custom["manifest_parse_failures"] == 0


class TestCliSurfacesParseFailures:
    """The count reaching ``retro.metadata.custom`` is only half the fix while
    the human-facing surface still prints the financial figure with no caveat.
    ``nthlayer-learn retrospective`` is the caller a person actually reads.
    """

    @staticmethod
    def _run_cli(db_path: Path, incident_id: str, specs_dir: str | None) -> None:
        _cmd_retrospective(
            argparse.Namespace(
                db=str(db_path),
                core_url=None,
                incident_verdict=incident_id,
                specs_dir=specs_dir,
                decision_store=None,
            )
        )

    def test_cli_reports_parse_failures(self, tmp_path: Path, incident_db, capsys):
        specs = _write_specs(tmp_path / "specs", broken=1)
        db, incident_id = incident_db

        self._run_cli(db, incident_id, str(specs))

        assert "Manifest parse failures: 1" in capsys.readouterr().out

    def test_cli_silent_when_no_parse_failures(self, tmp_path: Path, incident_db, capsys):
        specs = _write_specs(tmp_path / "specs")
        db, incident_id = incident_db

        self._run_cli(db, incident_id, str(specs))

        out = capsys.readouterr().out
        assert "Manifest parse failures" not in out
        assert "\n  Blast radius: " in out


class TestCountCountsOnlyManifests:
    """R5 pass 3. ``load_manifest`` raises ``ManifestLoadError`` for *any*
    YAML it cannot parse as a manifest, including files that never claimed to
    be one — a ``kustomization.yaml``, a Prometheus rules file. Counting those
    would fire the CLI's "computed over a subset" caveat on every run over a
    mixed directory, and a caveat that always fires stops being read.

    So the count is of files that *declare themselves* manifests (v1/v2
    apiVersion+kind, or the legacy ``service:`` shape) and failed anyway,
    plus YAML too malformed to make that determination.
    """

    def test_foreign_yaml_is_not_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        (specs / "kustomization.yaml").write_text(
            "resources:\n  - deployment.yaml\n"
        )

        loaded_specs = _load_manifests_from_specs(str(specs))

        assert loaded_specs.parse_failures == 0
        assert set(loaded_specs.manifests) == {"svc-good"}

    def test_foreign_yaml_does_not_log_a_parse_failure(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        (specs / "kustomization.yaml").write_text(
            "resources:\n  - deployment.yaml\n"
        )

        with structlog.testing.capture_logs() as logs:
            _load_manifests_from_specs(str(specs))

        assert [e for e in logs if e["event"] == "manifest_parse_failed"] == []

    def test_declared_manifest_that_fails_is_still_counted(self, tmp_path: Path):
        """The bead's case: a file that says `kind: ServiceManifest` and then
        does not parse is exactly what the count exists for.
        """
        specs = _write_specs(tmp_path / "specs", broken=1)

        assert _load_manifests_from_specs(str(specs)).parse_failures == 1

    def test_unparseable_yaml_is_counted(self, tmp_path: Path):
        """Too malformed to tell whether it claimed to be a manifest. Counting
        it is the conservative read — a YAML syntax error inside a specs dir is
        a deployment error either way.
        """
        specs = _write_specs(tmp_path / "specs")
        (specs / "torn.yaml").write_text(": : : [unclosed\n")

        assert _load_manifests_from_specs(str(specs)).parse_failures == 1


class TestSpecsDirShapes:
    """R5 pass 3: directory-level edge cases."""

    def test_yml_extension_manifests_are_loaded(self, tmp_path: Path):
        """A `.yml` manifest used to be invisible to the glob — dropped from
        the financial figure with `parse_failures == 0`, which is the same
        silent-subset failure this bead fixes, reached by file extension
        instead of by parse error. `observe/slo/spec_loader.py` has always
        accepted both suffixes.
        """
        specs = _write_specs(tmp_path / "specs")
        (specs / "svc-yml.yml").write_text(
            GOOD_MANIFEST.replace("svc-good", "svc-yml")
        )

        loaded_specs = _load_manifests_from_specs(str(specs))

        assert set(loaded_specs.manifests) == {"svc-good", "svc-yml"}
        assert loaded_specs.parse_failures == 0

    def test_empty_specs_dir(self, tmp_path: Path):
        empty = tmp_path / "empty"
        empty.mkdir()

        loaded_specs = _load_manifests_from_specs(str(empty))

        assert loaded_specs.manifests == {}
        assert loaded_specs.parse_failures == 0

    def test_broken_overlay_counts_while_base_still_loads(self, tmp_path: Path):
        """Per-file semantics, pinned: a service whose base manifest parsed is
        still present even though one of its files failed. The count is a
        coverage-doubt signal, not a miss-count.
        """
        specs = _write_specs(tmp_path / "specs")
        (specs / "svc-good-overlay.yaml").write_text(BROKEN_MANIFEST)

        loaded_specs = _load_manifests_from_specs(str(specs))

        assert loaded_specs.parse_failures == 1
        assert "svc-good" in loaded_specs.manifests

    def test_every_manifest_broken_yields_no_financial_figure(
        self, tmp_path: Path, incident_db, capsys
    ):
        """The worst case, end to end: nothing parsed, so there is no financial
        line at all — and the caveat is the only thing telling the reader why.
        """
        specs = tmp_path / "specs"
        specs.mkdir()
        (specs / "svc-broken.yaml").write_text(BROKEN_MANIFEST)
        db, incident_id = incident_db

        TestCliSurfacesParseFailures._run_cli(db, incident_id, str(specs))

        out = capsys.readouterr().out
        assert "Financial impact" not in out
        assert "Manifest parse failures: 1" in out


class TestEmptyAndAmbiguousFiles:
    """R5 pass 3 iteration 2. Gating the count on "does this file declare
    itself a manifest" must not re-open the hole it was narrowing. A file that
    parses to *nothing* is a broken manifest, not foreign YAML — an interrupted
    write or a clobbered spec is exactly the case the count exists for.
    """

    def test_empty_file_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        (specs / "truncated.yaml").write_text("")

        assert _load_manifests_from_specs(str(specs)).parse_failures == 1

    def test_comment_only_file_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        (specs / "stub.yaml").write_text("# TODO: write this spec\n")

        assert _load_manifests_from_specs(str(specs)).parse_failures == 1

    def test_vanished_file_is_not_treated_as_foreign(self, tmp_path: Path):
        """Unit test on the gate alone, deliberately. The gate's second read
        can fail where ``load_manifest``'s first read succeeded — the file
        moved between them — and treating that as foreign YAML would drop it
        uncounted. End to end a file that never existed raises
        ``FileNotFoundError`` out of ``load_manifest`` instead, which this
        does not cover and does not claim to.
        """
        from nthlayer_common.manifest import foreign_yaml_reason

        assert foreign_yaml_reason(tmp_path / "vanished.yaml") is None

    def test_non_utf8_file_is_counted(self, tmp_path: Path):
        """`load_manifest` opens with the default encoding and only wraps
        YAMLError, so non-UTF-8 bytes escape as UnicodeDecodeError. Left
        uncaught it aborts the whole retrospective — a hard stop where the
        design says log and continue.
        """
        specs = _write_specs(tmp_path / "specs")
        (specs / "blob.yaml").write_bytes(b"\xff\xfe\x00binary garbage")

        loaded_specs = _load_manifests_from_specs(str(specs))

        assert loaded_specs.parse_failures == 1
        assert set(loaded_specs.manifests) == {"svc-good"}

    def test_empty_mapping_is_counted(self, tmp_path: Path):
        """`{}` reads as nothing just as a zero-byte file does."""
        specs = _write_specs(tmp_path / "specs")
        (specs / "stub.yaml").write_text("{}\n")

        assert _load_manifests_from_specs(str(specs)).parse_failures == 1


class TestSameStemInBothSuffixes:
    """The same-stem case moved UPSTREAM in nthlayer-common 3.0.0 (opensrm-xvwt).

    Before 3.0.0 the scan yielded both ``svc-good.yaml`` and ``svc-good.yml``,
    so the pair reached this module and the service-name duplicate branch
    skipped the second. 3.0.0 sets the ``.yml`` aside at the scan instead, so
    this module never loads it and ``manifest_duplicate_skipped`` does NOT fire
    for a same-stem pair.

    The OUTCOME this class has always pinned is unchanged: one service loaded,
    nothing counted as a parse failure. What has moved, twice, is the layer
    carrying the operator's trace. Under opensrm-xvwt it was the
    ``ManifestCollisionWarning`` that ``iter_manifest_files`` raised, which
    Python shows once per process for a call site and which never reached
    structlog. Since opensrm-j9wq this module calls ``scan_manifest_files``
    and reports the collision itself, from returned data, on every scan. The
    assertion follows the trace rather than being deleted: deleting it would
    leave the silent-drop invariant unasserted at every layer.
    """

    def test_yaml_wins_and_nothing_is_counted_as_a_failure(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        (specs / "svc-good.yml").write_text(GOOD_MANIFEST)

        with structlog.testing.capture_logs() as logs:
            loaded_specs = _load_manifests_from_specs(str(specs))

        assert loaded_specs.parse_failures == 0
        assert set(loaded_specs.manifests) == {"svc-good"}

        # WHICH file lost, as the structured record this module now returns:
        # kept and dropped are separate fields, so inverted precedence cannot
        # pass by naming both files somewhere.
        assert loaded_specs.suffix_collisions == (
            SuffixCollision(
                stem="svc-good",
                kept=specs / "svc-good.yaml",
                dropped=specs / "svc-good.yml",
            ),
        )

        # The drop reaches the structured log an operator reads.
        collisions = [e for e in logs if e["event"] == "manifest_suffix_collision"]
        assert [(e["log_level"], e["kept"], e["dropped"]) for e in collisions] == [
            ("warning", str(specs / "svc-good.yaml"), str(specs / "svc-good.yml"))
        ]

        # ...and this module's own duplicate branch is not what did it.
        assert [e for e in logs if e["event"] == "manifest_duplicate_skipped"] == []

    def test_the_collision_is_reported_on_every_scan(self, tmp_path: Path):
        """The reason for opensrm-j9wq. A worker scans the same directory from
        the same line every cycle; the Python warning was shown for the first
        scan only. Measured then, 5 cycles: 1 warning. Returned data has no
        such memory."""
        specs = _write_specs(tmp_path / "specs")
        (specs / "svc-good.yml").write_text(GOOD_MANIFEST)

        with structlog.testing.capture_logs() as logs:
            scans = [_load_manifests_from_specs(str(specs)) for _ in range(3)]

        assert [len(s.suffix_collisions) for s in scans] == [1, 1, 1]
        assert len([e for e in logs if e["event"] == "manifest_suffix_collision"]) == 3

    def test_nothing_depends_on_the_python_warning(self, tmp_path: Path):
        """Acceptance: no consumer relies on ManifestCollisionWarning. With
        every warning turned into an error the scan still completes and still
        reports the collision, so the warning is not the channel."""
        specs = _write_specs(tmp_path / "specs")
        (specs / "svc-good.yml").write_text(GOOD_MANIFEST)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            loaded_specs = _load_manifests_from_specs(str(specs))

        assert len(loaded_specs.suffix_collisions) == 1

    def test_a_different_service_in_the_set_aside_file_is_not_loaded(self, tmp_path: Path):
        """Grouping is by file name, not by service. The file set aside can
        declare a service the kept one does not, and that service is then
        missing from the view: the case the collision record exists for."""
        specs = _write_specs(tmp_path / "specs")
        (specs / "svc-good.yml").write_text(GOOD_MANIFEST.replace("svc-good", "svc-other"))

        loaded_specs = _load_manifests_from_specs(str(specs))

        assert set(loaded_specs.manifests) == {"svc-good"}
        assert [c.dropped.name for c in loaded_specs.suffix_collisions] == ["svc-good.yml"]

    def test_a_broken_kept_file_beside_a_valid_set_aside_one(self, tmp_path: Path):
        """The scan chooses by suffix without reading the files. When the kept
        ``.yaml`` fails to parse and the ``.yml`` set aside would have loaded,
        the service is in neither, and the result says so twice."""
        specs = tmp_path / "specs"
        specs.mkdir()
        (specs / "svc.yaml").write_text(BROKEN_MANIFEST)
        (specs / "svc.yml").write_text(GOOD_MANIFEST)

        loaded_specs = _load_manifests_from_specs(str(specs))

        assert loaded_specs.parse_failures == 1
        assert [(c.kept.name, c.dropped.name) for c in loaded_specs.suffix_collisions] == [
            ("svc.yaml", "svc.yml")
        ]
        assert loaded_specs.manifests == {}

    def test_a_clean_directory_has_no_collisions(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")

        with structlog.testing.capture_logs() as logs:
            loaded_specs = _load_manifests_from_specs(str(specs))

        assert loaded_specs.suffix_collisions == ()
        assert [e for e in logs if e["event"] == "manifest_suffix_collision"] == []

    def test_no_specs_dir_has_no_collisions(self):
        assert _load_manifests_from_specs(None).suffix_collisions == ()


class TestRetrospectiveSurfacesSuffixCollisions:
    """The count travels on the retrospective verdict, as the parse-failure
    count does, and ``nthlayer-learn retrospective`` prints it."""

    def test_collision_count_present_in_retro_custom(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        (specs / "svc-good.yml").write_text(GOOD_MANIFEST)
        store = MemoryStore()
        incident = _incident()
        store.put(incident)

        retro = build_retrospective(incident.id, store, specs_dir=str(specs))

        assert retro.metadata.custom["manifest_suffix_collisions"] == 1

    def test_collision_count_zero_when_clean_or_absent(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        store = MemoryStore()
        incident = _incident()
        store.put(incident)

        clean = build_retrospective(incident.id, store, specs_dir=str(specs))
        absent = build_retrospective(incident.id, store)

        # Always present: an absent key would read the same as "none".
        assert clean.metadata.custom["manifest_suffix_collisions"] == 0
        assert absent.metadata.custom["manifest_suffix_collisions"] == 0

    def test_cli_reports_collisions(self, tmp_path: Path, incident_db, capsys):
        specs = _write_specs(tmp_path / "specs")
        (specs / "svc-good.yml").write_text(GOOD_MANIFEST)
        db, incident_id = incident_db

        TestCliSurfacesParseFailures._run_cli(db, incident_id, str(specs))

        assert "Manifest files not read: 1" in capsys.readouterr().out

    def test_cli_silent_when_no_collisions(self, tmp_path: Path, incident_db, capsys):
        specs = _write_specs(tmp_path / "specs")
        db, incident_id = incident_db

        TestCliSurfacesParseFailures._run_cli(db, incident_id, str(specs))

        assert "Manifest files not read" not in capsys.readouterr().out


class TestDuplicateServiceAcrossDifferentStems:
    """The service-name duplicate branch, still live after 3.0.0.

    ``_load_manifests_from_specs`` keys on ``manifest.name``, not on the file
    stem, so two DIFFERENT stems declaring the same service still collide here.
    After 3.0.0 this is the ONLY way to reach that branch, and it had exactly one
    test — the same-stem one above — which 3.0.0 took away. The branch went
    live-but-uncovered, so this class exists rather than the assertion simply
    being dropped.

    The winner is deterministic because the order is DOCUMENTED API, not an
    accident worth re-deriving: ``scan_manifest_files`` returns ``sorted(files)``
    (nthlayer-common manifest/scan.py) and ``iter_manifest_files`` is specified
    as sorted, one per stem. ``zz-same-service.yaml`` is named to sort after
    ``svc-good.yaml`` under that guarantee, so the survivor is the one
    _write_specs wrote.

    Note on WHICH sort, because an earlier version of this docstring conflated
    two different things. Grouping is by STEM; ordering is by the whole PATH, so
    ``sorted()`` compares ``svc-good.yaml`` against the full name of its rival,
    not its stem. Measured, since the obvious fixture name inverts under one and
    not the other:

        full-path sort : ['svc-good-copy.yaml', 'svc-good.yaml']   <- copy wins
        stem-only sort : ['svc-good.yaml', 'svc-good-copy.yaml']   <- opposite

    So ``svc-good-copy.yaml`` would have made the survivor the fixture's copy and
    this test assert the wrong file was skipped — but only because paths compare
    whole ('-' is 0x2D, '.' is 0x2E). ``zz-same-service.yaml`` sorts identically
    either way, which is why it is the safe choice.
    """

    def test_second_file_declaring_the_same_service_is_skipped_and_logged(
        self, tmp_path: Path
    ):
        specs = _write_specs(tmp_path / "specs")
        # tier differs so the SURVIVOR is observable. With both files
        # byte-identical, deleting the branch's `continue` (first-wins ->
        # last-wins) left this test green: the log fires either way and the
        # winner could not be told apart [provenance IMPORTANT 2].
        (specs / "zz-same-service.yaml").write_text(
            GOOD_MANIFEST.replace("tier: critical", "tier: high")
        )

        with structlog.testing.capture_logs() as logs:
            loaded_specs = _load_manifests_from_specs(str(specs))

        assert loaded_specs.parse_failures == 0
        assert set(loaded_specs.manifests) == {"svc-good"}

        # FIRST file sorted wins, i.e. the one _write_specs wrote.
        assert loaded_specs.manifests["svc-good"].tier == "critical", (
            "the surviving manifest must be svc-good.yaml's, not the later "
            "file's — otherwise the skip branch is not what decided"
        )

        duplicates = [e for e in logs if e["event"] == "manifest_duplicate_skipped"]
        assert len(duplicates) == 1
        assert duplicates[0]["service"] == "svc-good"
        assert duplicates[0]["spec_file"].endswith("zz-same-service.yaml")


class TestNearMissManifests:
    """R5 pass 3 iteration 3. The canonical format predicates demand an exact
    apiVersion+kind pair, so a manifest that gets one half right matches
    neither, has no legacy ``service:`` key, and would be dropped as foreign
    YAML. Version drift and a typo'd kind are the ordinary ways a real
    manifest breaks — dropping those uncounted is the bead's failure mode
    reached by a different route.
    """

    @staticmethod
    def _count(specs_dir: Path, name: str, body: str) -> int:
        (specs_dir / f"{name}.yaml").write_text(textwrap.dedent(body).strip())
        return _load_manifests_from_specs(str(specs_dir)).parse_failures

    def test_typo_in_kind_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "typo", """
            apiVersion: opensrm.nthlayer.io/v2
            kind: ServiceManifests
            metadata: {name: svc-typo}
        """) == 1

    def test_missing_kind_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "nokind", """
            apiVersion: opensrm.nthlayer.io/v2
            metadata: {name: svc-nokind}
        """) == 1

    def test_drifted_api_group_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "drift", """
            apiVersion: opensrm.io/v2
            kind: ServiceManifest
            metadata: {name: svc-drift}
        """) == 1

    def test_drifted_v1_kind_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "v1drift", """
            apiVersion: srm/v1
            kind: ServiceReliabilityManifests
            metadata: {name: svc-v1drift}
        """) == 1

    def test_foreign_kubernetes_resource_is_still_not_counted(self, tmp_path: Path):
        """The gate must stay narrow: a k8s resource declares apiVersion and
        kind too, and is not a broken manifest.
        """
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "deployment", """
            apiVersion: apps/v1
            kind: Deployment
            metadata: {name: svc-good}
        """) == 0


class TestHeaderlessManifests:
    """R5 pass 3 iteration 5. The gate recovers intent only while evidence of
    intent survives, and a stripped ``apiVersion``/``kind`` pair is not the end
    of that evidence — a bad merge, a truncated write, or a mis-indent that
    reparents the header still leaves an unmistakable manifest body behind.

    Where the body is gone too, the file is indistinguishable in principle
    from any other headerless YAML mapping, and no content heuristic separates
    them. That is the gate's stated limit, not a gap to close later.
    """

    @staticmethod
    def _count(specs_dir: Path, name: str, body: str) -> int:
        (specs_dir / f"{name}.yaml").write_text(textwrap.dedent(body).strip())
        return _load_manifests_from_specs(str(specs_dir)).parse_failures

    def test_stripped_header_with_intact_body_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "checkout", """
            metadata: {name: checkout}
            spec:
              owner: {group: group:default/team-a}
              service: {name: checkout, type: api}
        """) == 1

    def test_null_header_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "nulled", """
            apiVersion:
            kind:
            metadata: {name: nulled}
            spec:
              service: {name: nulled, type: api}
        """) == 1

    def test_empty_string_header_is_counted(self, tmp_path: Path):
        """A failed environment substitution leaves the keys present and blank."""
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "blank", '''
            apiVersion: ""
            kind: ""
            metadata: {name: blank}
            spec:
              slos:
                - name: availability
                  target: 99.9
        ''') == 1

    def test_spec_only_truncation_is_counted(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "torn", """
            spec:
              outcomes: {estimated_daily_decisions: 1000}
        """) == 1

    def test_backstage_catalog_info_is_not_counted(self, tmp_path: Path):
        """`spec` is a mapping and `spec.owner` exists, but `spec.service` is
        absent — Backstage entities plausibly share a specs directory.
        """
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "catalog-info", """
            apiVersion: backstage.io/v1alpha1
            kind: Component
            metadata: {name: svc-good}
            spec: {type: service, lifecycle: production, owner: team-a}
        """) == 0

    def test_openslo_is_not_counted(self, tmp_path: Path):
        """OpenSLO also has ``spec.service`` — but as a string, not a mapping."""
        specs = _write_specs(tmp_path / "specs")
        assert self._count(specs, "openslo", """
            apiVersion: openslo/v1
            kind: SLO
            metadata: {name: svc-good-availability}
            spec:
              service: svc-good
              budgetingMethod: Occurrences
        """) == 0


class TestDropsAreRecorded:
    """A dropped file must leave a trace. The original bug was not that the
    loop skipped something — it is that it skipped without saying so, and a
    drop with no record is that same shape one level up.
    """

    def test_ignored_file_logs_reason_at_debug(self, tmp_path: Path):
        specs = _write_specs(tmp_path / "specs")
        (specs / "kustomization.yaml").write_text("resources:\n  - deployment.yaml\n")

        with structlog.testing.capture_logs() as logs:
            _load_manifests_from_specs(str(specs))

        ignored = [e for e in logs if e["event"] == "manifest_file_ignored"]
        assert len(ignored) == 1
        assert ignored[0]["log_level"] == "debug"
        assert ignored[0]["spec_file"].endswith("kustomization.yaml")
        assert ignored[0]["reason"]


class TestGateIsNotDuplicated:
    """opensrm-3470 promoted the gate to nthlayer-common. This module must
    USE it, not keep a copy.

    Two copies of a heuristic gate is the drift surface the promotion exists
    to close: they are logic-identical today, and the way that stops being
    true is a fix landing in one of them. Asserting identity rather than
    equal behaviour is deliberate — behaviour tests would keep passing right
    up until they diverged.
    """

    def test_retrospective_uses_the_shared_gate(self):
        from nthlayer_common.manifest import foreign_yaml_reason as shared

        from nthlayer_workers.learn import retrospective

        assert retrospective.foreign_yaml_reason is shared, (
            "retrospective must import the shared gate, not define its own"
        )
        assert not hasattr(retrospective, "_foreign_yaml_reason"), (
            "the local copy of the gate should be deleted, not kept alongside"
        )

    def test_retrospective_uses_the_shared_file_lister(self):
        from nthlayer_common.manifest import scan_manifest_files as shared

        from nthlayer_workers.learn import retrospective

        assert retrospective.scan_manifest_files is shared
        assert not hasattr(retrospective, "_spec_files")
        # The lossy view is gone from this module, not kept beside the full
        # one: it reports collisions through a warning (opensrm-j9wq).
        assert not hasattr(retrospective, "iter_manifest_files")
