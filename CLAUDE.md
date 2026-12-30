# nthlayer-workers

Unified Tier 2 background computation. Houses all worker modules:
observe, measure, correlate, respond, learn. Talks to nthlayer-core
exclusively via HTTP — **never accesses the SQLite store directly**.

## Stack

Python ≥3.11, `uv`-managed.

## Build / test / lint / run commands

→ See `AGENTS.md`.

## Hard rules

These are load-bearing — wrong-side mistakes either break the worker
contract with core, silently lose state across restarts, fork the
verdict chain, or make module composition impossible.

1. **HTTP-only to nthlayer-core.** No worker opens the SQLite store
   directly. All reads/writes go through `CoreAPIClient`. If you need
   state not exposed by the core API, add a core endpoint first.

2. **One module = one responsibility. No internal timers.** Each
   `WorkerModule` impl runs on the cadence its `ModuleRunner`
   registration specifies — do not start an `asyncio` background task
   inside `process_cycle()` that fires "every N seconds." If you need
   a different cadence, register a separate module at that cadence.
   This is why observe / correlate were both split into 3 modules at
   P3-B.2 / P3-D.2. To run sooner than the interval on a change in core, give
   the module a `wait_for_change` method: the runner does the waiting
   [opensrm-iibu]. Each module runs in its own task on one shared event
   loop [opensrm-xko6]: never block it (await I/O, or `asyncio.to_thread`),
   and register a new module with a `CoreAPIClient` of its own. A module runs
   only while its process holds its lease [opensrm-6aww]. Losing the lease
   cancels the cycle and drops the instance, so keep nothing outside the
   instance and `component_state`, and await `confirm_lease` right before any
   step that two processes must not both do.

3. **`component_state` is the only crash-recovery primitive.**
   `restore_state` accepts the prior persisted blob (or None when core
   says nothing was saved: 404 `not_found`). When core cannot be read, the
   module is not restored, run or saved until it can, since its first save
   would overwrite what core holds [opensrm-zlkj]; a `restore_state` that
   raises stops the module, unrun and unsaved, until the worker restarts
   [opensrm-mxb5]. `get_state` returns
   what to persist after a successful cycle. Anything not in the
   persisted blob is lost on restart. The `RespondModule` worker state must round-trip
   `verdict_chain` — missing it breaks lineage continuity post-restart
   (`parent_ids=None` on next-step verdicts). Pinned by
   `TestStatePersistence::test_state_roundtrip_preserves_all_fields`.

4. **Verdict data model lives in `nthlayer_common.verdicts`.**
   `learn/` only adds analytical operations on top. Do not duplicate
   the model here.

5. **Decision records use `nthlayer_common.records.SQLiteDecisionRecordStore`.**
   The content-addressed audit trail is shared across the ecosystem;
   the bridge in `observe/decision_records.py` is the only adapter
   that translates legacy `Assessment` → `records.Assessment`.

6. **Align internal types with canonical shapes; do not write
   adapters.** Adapters are for code you don't own.
   `ServiceSLO(service: str, slo: SLODefinition)` in `observe/slo/`
   carries the one field the common `SLODefinition` legitimately
   omits — it is not an adapter, just an additive carrier.
   `spec_loader.py` uses `nthlayer_common.manifest.load_manifest()`
   (canonical parser); the local `SLODefinition` was deleted in
   P3-B.1.

7. **Severity classification is deterministic. No LLM in v1.5.**
   Severity per judgment SLO type via `measure/worker.py`
   `classify_severity()` — the five judgment SLO types use
   budget-consumption buckets (`<200% / 200-500% / >500%`). Judgment
   *thresholds* (`spec.judgment_threshold`, evaluated by
   `measure/thresholds/`) are not SLOs (decision 3c): every threshold
   breach is `high`, with no bucketing. Threshold breaches reach the
   autonomy ratchet (rule 8) only when `MEASURE_THRESHOLD_AUTONOMY` is on
   (default off), SLO breaches unless `MEASURE_SLO_AUTONOMY` is off
   (default on); `MEASURE_RETENTION_CHECK` (default on) is the measure
   module's other switch, guarding the 30d-window retention check. All
   are read once at startup — see `docs/upgrading-3.0.md` and
   `docs/upgrading-4.0.md` ("4.5"). Do not add an
   LLM call to this path "to improve accuracy" — the governance layer is
   load-bearing and must be auditable.

8. **Autonomy is a one-way ratchet.** Five levels: fully_autonomous →
   autonomous → limited_autonomous → advisor → observer. Default
   reductions: low = 1 level, high = 2 levels, critical → observer; the
   operator sets them with `MEASURE_AUTONOMY_*` (`measure/governance/
   ratchet.py`, opensrm-3g06). No setting may raise autonomy, and a new
   signal that can reduce it ships behind a switch that defaults off.
   `_autonomy_levels` is **NOT cleared on HEALTHY recovery** — re-breach
   continues from the previously reduced level. Pinned by
   `TestRebreachAfterRecovery` and `TestRecoveryAndRebreach`.

9. **SLO target convention is 0-100 percentage.** Same as
   `nthlayer-common` (see its CLAUDE.md). `MeasureModule._evaluate_slo`
   scales the Prometheus SLI (always 0.0-1.0 ratio) to percentage via
   `current_pct = current_value * 100` before comparing to the target.
   `_classify_budget_consumption` uses `error_budget_pct = 100.0 -
   target`. Guard `if error_budget_pct <= 0: return "critical"` — a
   `target=100` means zero budget.

10. **Approval ratchet on safe actions.**
    `registry.requires_approval=True` can never be downgraded by the
    model. Hallucinated actions (not in registry) → `proposed_action=None`
    + `requires_human_approval=True` + warning logged. The
    None-registry path preserves the proposal but forces
    `requires_human_approval=True`. Worker mode keeps the agent on that
    path deliberately, so every proposal waits for a person: approved
    actions run in `RespondModule._settle_approvals` over the worker's own
    registry, only with `RESPOND_APPROVED_ACTIONS` on (default off), never
    for a `binding: stub` action, and never twice (an execution-started
    marker reaches core before the handler is called) [opensrm-zcup]. An
    approval counts only with core's `recorded_by` stamp, never a body field;
    on core 5.1.0+ with token auth that stamp names an operator, since core
    admits an approval only from one [opensrm-95ni]. A run
    counts as done only when its call succeeded and its verify check passed;
    otherwise the incident escalates [opensrm-7vt9].

11. **YAML prompt files are data contracts only — no logic.** Schema
    defined once, used in prompt loader and parser
    (`load_prompt(path)` → `render_user_prompt(template, **kwargs)`).
    Confidence default 0.0. Same rule as the rest of the ecosystem
    (see `feedback_yaml_prompts`).

12. **Lint floor frozen.** Ruff `select = ["E4", "E7", "E9", "F",
    "I", "UP", "SIM", "B"]` post-opensrm-po23. `E501` and the full
    `W` family are separate hygiene calls, not part of the floor.
    See `AGENTS.md` for the canonical pin.

13. **An incident never goes on from a verdict core does not hold.**
    `verdict_submission.submit_verdict_to_core(client, verdict, *,
    deployment_id) -> Submission` never raises: a failure is logged and
    counted (`errors_total(component="respond",
    error_type="verdict_submit")`). `FAILED` (core cannot take it now): the
    verdict stays in `metadata["unsent_verdicts"]`, the step waits, and it is
    sent again next cycle, the model not asked again. `REFUSED` (400, 413,
    422): the agent writes its degraded verdict instead, and if core refuses
    that too the incident fails and is handed over. Only what is `in_core`
    enters `verdict_chain`, so no `parent_ids` dangle and its last entry is
    the proposal a person decides on [opensrm-nn18m].

14. **Test discipline.** Tests use real `Store(tmp_path)`, not stubs
    (see `feedback_shared_db_test`). Assertions on structured-data
    primitives (response fields, dataclass shape, enum values), not
    captured strings. Tests pin behaviour at boundaries — opensrm-y7dd
    R5 Pass 3 surfaced that `measure/adapters/prometheus.py` logs via
    stdlib `logging.getLogger`, so %-style args only (kwargs would
    TypeError under structlog), as a load-bearing fact.

15. **A declared dependency range must admit exactly the versions tested.**
    Not the oldest that imports, not a future major. The floor of the
    `nthlayer-common` range in `pyproject.toml` equals the installed
    sibling, and the ceiling is the next major: anything wider publishes
    support for versions nothing here has run. It needs a rule because
    nothing else says so: `tool.uv.sources` points `nthlayer-common` at the
    sibling checkout, and a path source replaces registry resolution
    without consulting the version specifier, so a range that is wrong
    still resolves, in development and in CI alike. Two guards, reading
    deliberately different things: `tests/test_dependency_declarations.py`
    reads `pyproject.toml` and fails locally;
    `tests/release-smoke/test_resolved_dependencies.py` reads the built
    wheel's own metadata against `EXPECTED_MAJORS` and is decisive in the
    release container, where dependencies resolve from PyPI. CI checks
    nthlayer-common out at the floor's tag (`ci.yml`,
    `scripts/common_floor_tag.py`, core's script copied byte for byte), so
    raise the floor when workers needs a newer common, not after every common
    release; the common-main canary (`common-main-canary.yml`, nightly, never
    on a pull request) shows what a raise would meet [opensrm-nzs2.3]. Change
    `EXPECTED_MAJORS` with a major upgrade, and never derive the expected
    major from the declared range, which would make the test agree with a
    wrong one. A commit that only raises the floor (and relocks) is typed
    `chore(deps):`, not `fix:`.
    `chore` is hidden in `release-please-config.json`, so the bump alone cuts
    no release and ships with this repo's next real change; a `fix:` bump
    cuts a release that changes nothing for anyone [opensrm-nkve]. This rule
    is cited by its title, not its number, and
    `tests/test_dependency_declarations.py::test_the_rule_this_file_cites_is_in_claude_md`
    fails if the title goes [opensrm-v929].

## Where to find detail

- Source layout, per-module design decisions, test-suite
  cross-reference: `docs/architecture.md`.
- Build / test / lint / run / CI / release: `AGENTS.md`.
- Container image: `Dockerfile` (packaging only, opensrm-7qwi), checked
  by `tests/test_dockerfile.py` and end to end by `scripts/docker_smoke.sh`;
  operator notes in `README.md` → "Container image".
- Verdict / assessment / record models the workers consume:
  `nthlayer-common/docs/architecture.md`.
- LLM provider routing, env vars, canned-LLM stub:
  `nthlayer-common/docs/llm-interface.md`.
- Core HTTP API the workers depend on:
  `nthlayer-core/docs/architecture.md`.
- README: project-level overview (`README.md`).
- Beads: `cd opensrm && bd ready --json`.
