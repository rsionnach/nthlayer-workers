# nthlayer-workers architecture

Source layout and test-suite cross-reference for the Tier 2 worker
modules: observe, measure, correlate, respond, learn. The hard rules
in `CLAUDE.md` are canonical for runtime invariants — this file is the
"what lives where" reference.

## Top-level entry point

```
src/nthlayer_workers/
  __init__.py       # Package marker: "Tier 2 background computation modules"
  cli.py            # nthlayer-workers serve  + gate subcommand
  cli_output.py     # warn_parse_failures(), warn_suffix_collisions(),
                    #   log_to_stderr(): operator-facing stderr shared by the
                    #   observe, measure and learn CLIs [opensrm-fxln,
                    #   opensrm-j9wq, opensrm-8e06]
  data.py           # PACKAGE_DIR / PROMPTS_DIR / REGISTRY_DIR: where the
                    #   package-data files live [opensrm-tpxk]
  change_feed.py    # ChangeFeed: new records from core, each once (see below)
  leases.py         # ModuleLease: one process runs a module at a time (see below)
  runner.py         # ModuleRunner orchestrator (see below)
```

### `runner.py` — ModuleRunner

`WorkerModule` Protocol (`name`, `restore_state`, `process_cycle`,
`get_state`), `RegisteredModule` dataclass, `ModuleRunner(core_url,
instance_id, tick_interval=1.0, heartbeat_interval=10.0, injectable client,
drain_timeout=10.0, final_save_timeout=10.0, lease_times, lease_client)`. `request_shutdown()` stops it as SIGTERM
does; a second call stops it at once, skipping the final save.

`run()`:

0. `_check_core_identity` [opensrm-u9wc] — `GET /whoami` before anything
   runs. The client sends `NTHLAYER_CORE_TOKEN` as a bearer token
   (nthlayer-common's `CoreAPIClient`). A 401 or 403, or a token core admits
   with neither `writer` nor `operator`, logs `core_auth_refused` at error and
   raises `CoreAuthRefused`, so no module is restored or run; `serve` exits 1
   with the reason on stderr. An admitted worker logs `core_identity`
   (principal, roles, auth mode). An unreachable core, a core older than
   /whoami (404) or an unexpected answer logs `core_identity_unchecked` and
   the runner goes on, its modules waiting as below. A lease request or a
   restore that gets a 401 or 403 stops the runner the same way, so a worker
   that started before core still exits once core refuses its token.
1. The lease, then the state, per module. `ModuleLease.take` asks core for the
   lease `workers:<module>` (below); without it the module waits, unrestored.
   Then `_restore_module` calls the module's `restore_state` with
   prior persisted state, or None when core answers 404 `not_found`
   (nothing saved yet). Any other failure (core unreachable, a 5xx, a 404
   that is not core's) leaves the module unrestored and logs
   `state_restore_deferred`: it is not run, and not saved per cycle or at
   shutdown, since a save would overwrite the state core still holds. Its
   task retries the restore every `restore_retry_seconds` (default 30, or
   the module's interval if shorter) and runs the module as soon as it is
   restored [opensrm-zlkj]. A `restore_state` that raises (`state_restore_failed`)
   stops the module for the life of the process: it may hold part of the
   state, and a later restore need not clear that, so it is neither run,
   saved nor restored again, and the heartbeat reports
   `restore_failed: true` [opensrm-mxb5]. The operator fixes the saved
   state, or PUTs `{}` to `/component-state/{name}` for a fresh start, then
   restarts the worker. Its lease is released, so a standby may try.
2. One task per module (`_module_loop`), each on its registered cadence, so
   a slow cycle delays no other module and a module never overlaps itself
   [opensrm-xko6]. A module's first cycle is due at once, then each `interval_seconds`,
   whatever the host's uptime [opensrm-8in7]. They share one event loop, so a
   blocking call in a cycle still holds them all. A module with a
   `wait_for_change` method also runs when that returns, at least one
   `tick_interval` after its last cycle [opensrm-iibu]; the runner awaits it
   between cycles only, and if it raises, the module runs at its interval.
   `_run_tasks` supervises: a
   cycle's own errors stay in its task, and anything else a task raises (a
   refused token, a stray `CancelledError`) cancels the
   rest and ends `run()` with that error.
3. Heartbeat, a task of its own: one per tick in which a cycle ended, a
   `restore_state` raised or a lease changed hands, and one after `heartbeat_interval` without any
   while some module can still run. A module that waits for core to send its
   state still can, so such a process is not silent. Core calls a component degraded after 30s
   of silence, which a process running only slow modules would otherwise
   reach. One core did not take is logged (`heartbeat_failed`) and sent again
   after `heartbeat_interval`. Its state carries `modules` (every registered name) and
   `module_status`: per module, `restored`, `restore_failed`, `last_success` and `last_failure` (UTC ISO 8601, or null)
   and `consecutive_failures` (cycles that raised and restores that failed
   in a row; a completed cycle resets it) [opensrm-mxb5], and
   `running_since`, when the cycle in progress began (null between cycles),
   `lease_held` (by this process) and `lease_holder`. A
   hung cycle does not stop the heartbeat, so an old `running_since` is what
   shows it.
4. SIGTERM / SIGINT shutdown → `persist_all_state` + final heartbeat,
   bounded even while core is unreachable [opensrm-c07l]: work still in
   flight `drain_timeout` seconds after the signal is cancelled, and the
   final save gets `final_save_timeout` more. A second signal stops at once
   with no final save. The final save skips (logging
   `shutdown_persist_skipped`) a module never restored or whose cycle was cut
   off or whose lease was lost, so core keeps its last saved state. The leases
   are renewed until the save is done, then released. A blocking call already running
   in a thread is not bounded. `scripts/docker_smoke.sh` checks that
   `docker stop -t 30` ends serve with exit 0 while core is down.

State restored via `result.ok` check on `get_component_state`; the module
gets the body as core sent it (with core 4.0.13, the saved object plus
`component`). `state_restored` logs `keys`, the saved keys with a non-null
value other than `component`, and `had_state` is whether there are any, so
a row core kept nothing of (core 4.0.12 and earlier) reads as no state
[opensrm-youu]. State persisted via `CoreAPIClient.put_component_state`
after each cycle and at shutdown; a result that is not ok is logged
(`state_persist_failed` / `shutdown_persist_failed`, warning, with
`status_code`, `error`, `detail`) and the runner carries on.
Cycle failures are swallowed (runner continues).

### `leases.py` — ModuleLease [opensrm-6aww]

Decision: nthlayer `docs/superpowers/decisions/workers-module-leases.md`. Core's
named leases (`/leases/{name}`, core 5.3.0) let any number of processes register
a module and one run it.

- The holder is `<instance-id>/<random>`, new for each `run()`.
- `LeaseTimes`: 30s in core, renewed every 10s by a task of its own (`keep`),
  asked for again every 5s after a failure or by a standby. `held` ends 25s
  after the last good renewal was *sent*, before core lets another in. A renewal
  that still fails is tried once more 1s before that [opensrm-ekl8].
- Lost (`lease_lost`, `reason` `taken`, `lapsed`, `not_renewed`): the cycle is
  cancelled, nothing is saved, and `register`'s `rebuild` makes the next
  instance, restored once the lease is back. A renewal core answers with
  `granted` is a loss (`lapsed`): another may have held it in between.
- A standby logs `lease_held_elsewhere` once per holder. A core with no lease
  route logs `lease_unsupported` and nothing runs.
- `serve` gives the runner a `lease_client` with `max_retries=0`: a lease is
  asked for again every 5s in any case, and the client's own retries logged about
  three lines a second while core was down. A core that does not answer within
  those 5s is `error="timeout"` [opensrm-ekl8].
- `confirm` renews at once and is true only for `renewed`. The runner sets it as
  the module's `confirm_lease`, which respond awaits before an approved action.

### `change_feed.py` — ChangeFeed [opensrm-iibu, opensrm-ace3]

Decision: nthlayer `docs/superpowers/decisions/workers-change-feed-consumers.md`.
How correlate.session, respond and learn.retrospective read new records.
learn.outcome does not: its sweeps go by age, and page through everything.

- It notes core's `last_seq`, lists the newest records of its types, then
  follows `GET /events` (core 5.7.0) from that seq. So no burst is too large,
  and a record stored after a later-stamped one is not missed.
- It lists again every `RESYNC_SECONDS` (300) and after a restart. The list
  reaches `LATE_SECONDS` (180) behind the newest record read of each type, one
  page of 1000 per type (`feed_list_truncated` when that is not enough), and finds rows a
  restored store wrote under numbers already passed. Ids keep a record from
  being returned twice.
- A cursor ahead of the feed means core's store was replaced. The reader lists
  and follows again (`feed_cursor_ahead`). Whatever answer would drop the
  cursor is confirmed by a second read, since a database error in core can read
  as one (opensrm-ja4ai).
- One record core cannot send may fail every feed page, or every list, that
  holds it, so neither waits for the other longer than `PATIENCE_SECONDS` (30).
  A feed that fails that long is listed, then followed from its newest row
  (`feed_cursor_given_up`). If a type is not listed either, only the cursor
  leads to its records, so it is kept for `MAX_LIST_SPAN_SECONDS` (3600), and
  for as long as core lists nothing at all. A type whose list fails that long is
  followed unlisted, from the feed's end when the wait began. With no feed to
  follow (an older core), a type whose list core has answered with a 500 for
  `SHORT_LIST_SECONDS` (900) is cut to the newest 100 from that long back (`feed_list_shortened`).
- A core before 5.7.0 is listed at every read (`feed_not_served`, once), and
  so is one whose feed keeps failing: the newest 1000 of each type, 100 on a
  first run.
- Every `feed_*` event has `module`, the name `ChangeFeed(..., module=)` was
  given. A failing feed or list is logged once until its error changes, and again
  as `feed_read_recovered` or `feed_list_recovered` [opensrm-ok7qm]. Not after a
  lost lease, which drops the instance and what it had noted.
- `settle(unfinished)` ends a cycle. `state()` is what a restart reads on from;
  it leaves out the ids in `unfinished` and any read since the last `settle`.
- `start_from` takes up a timestamp cursor saved before 9.1.
- `wait(types)` long-polls the feed. Only respond uses it.

### `cli.py` — serve / gate

`nthlayer-workers serve` flags: `--core-url`, `--instance-id`,
`--prometheus-url`, plus per-module intervals (collect, drift,
topology, correlate, topology-drift, contract, measure, respond,
outcome, retrospective), `--modules` (below), `--expiry-threshold-days=7`,
`--max-expiries-per-cycle=100`,
`--min-resolution-age-hours=1`, `--retrospective-quiet-minutes=10`,
`--retrospective-max-age-hours=24`, `--tempo-endpoint`.

`gate --service X [--tier critical] [--commit-sha Y] [--core-url]
[--max-evidence-age 180] [--allow-missing-evidence]`:
CLI-only deploy gate, no HTTP API in v1.5. Exit codes:
0 = APPROVED/WARNING, 1 = could not evaluate, 2 = BLOCKED.

Gate flow: resolve tier from manifest (normalized; unknown or missing →
exit 1) → fetch slo_status → `MemoryAssessmentStore` → `check_deploy()` →
submit `deploy_gate` assessment with the newest reading of each SLO as
`parent_ids` (and `readings_since` when core's page was full, opensrm-4jas).
`check_deploy` fails closed (6.0, opensrm-ju45/bc5a): no reading newer than
`max_evidence_age` raises `EvidenceUnavailable` (exit 1, nothing submitted)
unless `--allow-missing-evidence`; the most-spent fresh SLO decides; a stale
SLO beside fresh ones makes the result at least WARNING. See
`docs/upgrading-6.0.md`.

Serve registers the modules in `SERVE_MODULES` that `--modules` selects, all
by default (the intervals are tunable per the flags above):

| `--modules` name | Class | Interval |
|---|---|---|
| `observe.collect` | `ObserveCollectModule` | 60s |
| `observe.drift` | `ObserveDriftModule` | 1800s |
| `observe.topology` | `ObserveTopologyModule` | 86400s |
| `correlate.session` | `CorrelateSessionModule` | 10s |
| `correlate.topology` | `CorrelateTopologyModule` | 3600s |
| `correlate.contract` | `CorrelateContractModule` | 3600s |
| `learn.outcome` | `LearnOutcomeModule` | 60s |
| `learn.retrospective` | `LearnRetrospectiveModule` | 30s |
| `measure` | `MeasureModule` | 60s |
| `respond` | `RespondModule` | 30s |

`--modules` [opensrm-xko6] takes these names, comma-separated, or a component
(`observe`, `correlate`, `learn`) for all of its modules; an unknown name exits
2, and a module not selected is not built. The name is the module's own
(`component_state` key, logs, heartbeat) but for the session module, which
keeps the name `correlate`: to `--modules` that is the component. Each module
gets its own `CoreAPIClient`, for its cycles and for its state
(`register(..., client=)`), because that client closes its connections when a
call cannot connect, which fails every other call in flight on it. The runner's
own client sends the startup check and the heartbeat.

## `observe/` — deterministic runtime infrastructure

SLO assessment, drift, discovery, gate, portfolio, verification.

### Key modules

- `assessment.py` — `Assessment(id, created_at, kind, service,
  producer, data)`. `VALID_ASSESSMENT_TYPES = ASSESSMENT_KINDS` (from
  `nthlayer_common.cloudevents`) `| frozenset({"verification"})`.
  `verification` is observe-internal (CLI-only, never submitted to
  core). P3-D.1 moved `correlation_snapshot` / `topology_drift` /
  `contract_divergence` into common ASSESSMENT_KINDS. P3-B.2 renames:
  `gate → deploy_gate`, `dependency → dependency_graph`.
  `create(kind, service, data, *, producer) -> id
  "asm-{date}-{uuid8}-{seq:05d}"`. `to_dict/from_dict` (created_at
  ↔ ISO string).
- `cli.py` — `python -m nthlayer_workers.observe` (11 commands: collect,
  drift, verify, discover, dependencies, blast-radius, portfolio, scorecard,
  check-deploy, explain, verify-records). No console script: none of them
  talks to core, and `REPLACED_BY` names the `serve` module or `gate` that
  took over five of them. Those stay callable and say so on stderr
  [opensrm-dhd5]. `_add_decision_store_args(parser)` adds
  `--decision-store` + `--no-legacy-store` flags to subcommands.
  `_write_decision_record(args, legacy, *, incident_id=None)`
  dual-writes content-addressed record when `--decision-store` set;
  chain fork logged at error, other errors at warning (fail-open).
  collect + drift both call `_write_decision_record` after storing.
- `sqlite_store.py` — `SQLiteAssessmentStore`. Thread-local
  connections, WAL mode, 5s busy_timeout. Schema:
  `assessments(id, created_at, kind, service, producer, data TEXT)`
  + indexes on `created_at` / `service` / `kind` / `(service, kind)`.
  `_migrate_if_needed` drops table + stale indexes
  (`idx_assessments_timestamp` / `idx_assessments_type` /
  `idx_assessments_svc_type`) if pre-P3-B.1 schema (`assessment_type`
  col present or `kind` col absent). `put` raises ValueError on
  duplicate. `query`: dynamic WHERE + ORDER BY created_at DESC,
  `limit=0` returns all. Can share same db file as
  `SQLiteVerdictStore`.
- `store.py` — `AssessmentStore` ABC (put / get / query /
  get_latest); `MemoryAssessmentStore` (thread-safe, tests);
  `AssessmentFilter(service, kind, producer, from_time, to_time,
  limit=100)`. P3-B.1 rename complete: field is `kind` (not
  `assessment_type`).
- `worker.py` — P3-B.2 splits into three WorkerModule impls
  (`ObserveCollectModule` + `ObserveDriftModule` +
  `ObserveTopologyModule`):
  - `ObserveCollectModule.process_cycle()`: GET /manifests →
    `_extract_service_slos` → group by service →
    `SLOMetricCollector.collect` → `results_to_assessments`
    (`kind="slo_status"`) → POST /assessments (collection_errors
    counted, don't abort) → `build_portfolio_from_results()` → POST
    `portfolio_status` (`service="__portfolio__"`,
    `parent_ids=slo_assessment_ids`).
  - `ObserveDriftModule.process_cycle()`: iterates
    `_drift_targets(manifests)`, keeps only the SLOs
    `DriftAnalyzer.budgeted_slos(service)` finds a budget series for
    (`group by (slo)` over the error budget, asked once per service; a
    failed lookup skips the service with one warning), then
    `DriftAnalyzer.analyze()` per `(service, tier, slo_name, window)` and
    submits `drift_signal` assessments. Which SLOs have a budget is
    generate's decision, read back from the series rather than re-derived
    from the manifest [opensrm-zo0o].
  - `ObserveTopologyModule`: `DependencyDiscovery` +
    `PrometheusDepProvider`. `discovery.build_graph(service_names)`
    once → per-service `calculate_blast_radius` → submits
    `dependency_graph` assessments
    `{total_services_affected, critical_services_affected, risk_level,
    direct_downstream_count, recommendation}`. Scale note: single
    graph per cycle fine for v1.5; bulk API needed at 100+ services.
  - All three share `CoreAPIClient` + `prometheus_url`.
    `_fetch_manifests()` shared helper (None on error, [] on empty).
    `_extract_service_slos()` parses manifest dicts from GET
    /manifests (worker path, parallel to `spec_loader.load_specs()`
    which reads YAML on disk for CLI).
- `gate_adapter.py` — `CoreAPIAssessmentStore`: read-only
  AssessmentStore backed by `CoreAPIClient`. `put()` raises
  `NotImplementedError("read-only")`, `get()` raises
  `NotImplementedError("not needed by gate")`, `query()` uses
  `asyncio.run(client.get_assessments())`, returns `[]` on API
  failure. CLI-only (safe for no running event loop). `cli.py gate`
  command uses `MemoryAssessmentStore` directly — `gate_adapter` is a
  utility for other callers.
- `decision_records.py` — Bridge: legacy observe `Assessment` →
  content-addressed decision records.
  `build_decision_record(legacy, *, previous_hash, incident_id?) ->
  records.Assessment` (SHA-256 hash from canonical JSON).
  `build_stream(legacy)`: `"sli:{service}:{slo_name}"` for
  `slo_status` / `drift_signal`, else `"{kind}:{service}"`.
  `map_severity(type, data) -> records.Severity` via lookup dicts
  (`_SLO_STATUS_SEVERITY`, `_DRIFT_SEVERITY`, `_GATE_SEVERITY`).
  `generate_summaries(legacy) -> Summaries` (technical / plain /
  executive, truncated 280 / 280 / 140 chars) for 6 kinds; an SLO with
  no reading says its budget is unknown, except a `not_evaluable: <reason>`
  one (a judgment SLO is measure's), which reads as expected, not unknown
  (opensrm-to10). `_TYPE_MAP`:
  slo_status → THRESHOLD_BREACH, drift_signal → DRIFT,
  deploy_gate / dependency_graph / portfolio_status / verification →
  CHANGE_EVENT.
- `explanation.py` — `ExplanationEngine`: builds human-readable
  `BudgetExplanation` objects from `slo_status` assessments enriched
  with drift context (opensrm-pku).
  `explain_service(service, store, slo_filter?) ->
  list[BudgetExplanation]` — deduplicates keeping latest per SLO name
  (desc order), calls `_latest_drift_by_slo` then passes drift per
  SLO to `_explain_slo`.
  `_latest_drift_by_slo(service, store) -> {slo_name: drift_data}` —
  queries `kind="drift_signal"` bounded to service, `limit=0`,
  deduped to latest per SLO.
  `_explain_slo(service, assessment, drift: dict | None = None) ->
  BudgetExplanation`. Cold-start: `drift=None` silently skipped.
  `_STATUS_SEVERITY`: EXHAUSTED / CRITICAL → "critical",
  WARNING / ERROR → "warning", HEALTHY / NO_DATA / UNKNOWN → "info".
  `_DRIFT_PATTERN_CAUSE` lookup dict maps `DriftPattern` enum values
  → cause-string templates (6 patterns: gradual_decline /
  gradual_improvement / step_change_down / step_change_up / seasonal /
  volatile; stable omitted → no cause).
  `slope_pct = slope_per_week * 100` filled into
  `{slope_pct:.2f}%/week` templates.
  `days_until_exhaustion` appended as separate cause when
  `isinstance(int)` and `>= 0` ("Projected exhaustion in N days at
  current trend"). Headline: `"{slo_name}: {pct:.0f}% consumed —
  {desc} ({status})"`. Body: window + budget totals. SLI and
  objective in 0–100 range (collector.py multiplies by 100). Causes:
  >80% consumption or SLI < objective (gap in pp) + drift causes.
  With no budget reading (NO_DATA / ERROR: the collector omits
  `current_sli`, `percent_consumed` and `burned_minutes`) the headline is
  `"{slo_name}: no error budget reading ({status})"`, the body says
  "consumption unknown" and "Current SLI: no reading" with the
  collector's error as "Reason: …", and neither breach cause is raised;
  a real reading of 0 keeps its value (opensrm-e8sd).
  A no-reading SLO gets one next step by its reason (opensrm-iwax,
  opensrm-to10): no series → check generate's rules are loaded; not finite
  → check the service gets requests; more than one series → remove the
  duplicate rule set; an `unexpected error: ` (a response observe could not
  parse, or a fault in observe) → check observe's log; any other ERROR →
  check Prometheus; not_evaluable → none.
  Actions: EXHAUSTED → gate block warning, CRITICAL / EXHAUSTED →
  investigate + freeze, WARNING → monitor. Deterministic, no LLM.
  Imports `BudgetExplanation` from `nthlayer_common.explanation`.
- `portfolio/aggregator.py` — `build_portfolio(store)` for CLI (reads
  `slo_status` assessments from `AssessmentStore`).
  `build_portfolio_from_results(results_by_service)` for
  `ObserveCollectModule` in-memory pass (no store round-trip). Both
  delegate to `_summarise_services()` — single shared impl.
  `PortfolioSummary(services, total_services, healthy_count,
  warning_count, critical_count, exhausted_count)`. UNKNOWN /
  NO_DATA / ERROR silently excluded from counts (not tracked).
  `_worst_status` uses `_STATUS_SEVERITY` dict: EXHAUSTED=4,
  CRITICAL=3, WARNING=2, ERROR=1, NO_DATA=0, HEALTHY=-1, UNKNOWN=-2.
- `slo/collector.py` — `SLOMetricCollector(prometheus_url)`:
  async `collect(list[ServiceSLO]) -> list[SLOResult]`. It reads each
  classical SLO from the error budget generate writes,
  `slo:error_budget_remaining:ratio{service, slo}`, as measure does,
  and from nothing else: the manifest's own queries are never sent
  (opensrm-9qa6). `not_evaluable_reason` says which SLOs have no budget
  to read: one with no type, a judgment SLO (measure owns those), and
  any kind outside measure's `BUDGETED_KINDS` (`_classical_kind`),
  whatever queries it carries. Each gets a `NO_DATA` result with
  `error` `not_evaluable: <reason>` and is not queried. A budgeted SLO
  whose series is missing, or not a finite number (no requests in the
  window), is `NO_DATA` too (`NO_BUDGET_SERIES`, `BUDGET_NOT_FINITE`);
  two series for one SLO (`DUPLICATE_BUDGET_SERIES`), a result that is
  not a list of series (`NOT_A_SERIES_LIST`), or an `objective` label that
  is missing or leaves no budget, is `ERROR`; so is any exception other
  than a `PrometheusProviderError`, recorded as `unexpected error: <e>`. These are readings, not silence,
  because the gate and the portfolio take the newest `slo_status` per
  SLO whatever its age.
  `BudgetReading` turns the sample into the result: with `remaining`
  the series value and `objective` the series' own label,
  `percent_consumed = (1 - remaining) * 100`, `burned_minutes` is that
  share of the window's budget at that objective, and `current_sli`
  is generate's formula solved for the good ratio. The result's
  `objective` is the label, not the manifest's target; when they
  differ the collector warns once per service and SLO
  (`slo_objective_differs_from_manifest`). An SLO with no type is
  warned about once per service and SLO too
  (`slo_without_type_not_evaluated`); the worker passes a missing
  `slo_type` through as blank, with no availability default.
  `PrometheusProvider` closed in finally. Auth from
  `PROMETHEUS_USERNAME` / `NTHLAYER_METRICS_USER` +
  `PROMETHEUS_PASSWORD` / `NTHLAYER_METRICS_PASSWORD`.
  `_determine_status`: lookup dict `STATUS_THRESHOLDS`
  `{100→EXHAUSTED, 80→CRITICAL, 50→WARNING, default HEALTHY}`.
  `_parse_window_minutes`: lookup dict `{d, h, w, m}`, default
  30d + structlog warning.
  `calculate_aggregate_budget(results) -> BudgetSummary`.
  `results_to_assessments(results, service) -> list[Assessment]`
  (`kind="slo_status"`).

## `measure/` — LLM-powered AI decision quality evaluation

`worker.py` — `MeasureModule` WorkerModule impl [P3-C.1].
`process_cycle()`:

1. Fetch manifests from core. A failed request, or a successful one with
   an empty list, ends the cycle there and changes nothing: threshold state
   and governance of a service are kept while it is absent from a response
   (absence is not evidence of deletion, and a breach retired on a briefly
   empty catalogue would fire again and step the one-way ratchet twice), and
   an empty response does not spend a due threshold run [opensrm-jarh].
   Cleaning up a deleted service waits for an explicit signal from core
   (opensrm-wogg). A successful response whose body is not a list at all
   (an error object or text from something that is not core) is treated the
   same way, with one `measure_manifests_not_a_list` warning per body type.
2. `_judgment_slos` reads the response for the SLO phase. An entry of the
   wrong shape (a manifest that is not a dict or has no string `name`, a
   `slos` that is not a list, an SLO that is not a dict, a judgment SLO
   whose `target` is not a finite number [opensrm-8wn9]) is skipped with one
   `measure_manifest_skipped` warning per distinct problem, as the threshold
   phase skips its own; it used to raise out of the cycle, so nothing ran
   for any service. Core serves a list of dicts, so this guards against a
   response that is not core's [opensrm-jarh].
   Per judgment SLO (skips SLOs without `judgment_type` field): query
   Prometheus → submit `judgment_slo_evaluation` assessment
   (`id="jse-{service}-{slo_name}-{uuid8}"`) → detect
   HEALTHY → BREACH transitions → emit `quality_breach` verdict
   (`id="vrd-breach-{service}-{slo_name}-{uuid8}"`, includes
   `severity` field `"low"|"high"|"critical"`).
   - **No reading** [opensrm-mxb5]: a query that raises, or returns no
     sample, NaN or an infinity, is submitted as a `judgment_slo_evaluation`
     with `status: "no_data"`, `current_value: null` and `reason`
     (`query_failed` | `no_reading`), not dropped. It changes no status in
     memory: the SLO keeps its last status (an open breach stays open and
     governed), and nothing reaches the ratchet.
   - **Which query** [opensrm-7jzr]: the SLO's declared `indicator_query`,
     already an SLI. Without one (every v2 `spec.judgment_slo` entry is
     served that way), the query the CLI builds from the judgment type
     (`adapters/prometheus.judgment_query`), whose `judgment_rate` value the
     worker inverts to the SLI. A type with no builder (outcomes, escalation,
     audit_sampling), or a window the ratio contract refuses, logs
     `measure_slo_not_evaluable` once per SLO and reason and is not
     evaluated; unlike the CLI, the worker does not fall back to the
     `slo:<name>:ratio` convention, which generate never writes for a
     judgment SLO. A NaN or infinite reading is no data.
3. Per service with a new breach: `_compute_governance()` once → emit
   `autonomy_change` verdict (`id="vrd-auto-{service}-{uuid8}"`) if
   reduced.

Since 5.0.0 (opensrm-bdpr) every verdict measure sends is
`nthlayer_common.verdicts.Verdict.to_dict`, built in
`measure/verdict_shape.py`: values in `metadata.custom`, the human line in
`subject.summary`, the evaluated assessment as an `evidence` relation
(`parent_ids` empty), and an `autonomy_change`'s breaches as `cause`
relations only (`parent_ids` empty since opensrm-hq2z; core retains a
breach named by a younger `cause` relation since opensrm-gz58).
Keys per verdict: `docs/upgrading-5.0.md`.

State shape: `{slo_status: {slo_key: "breach"|"healthy"},
breach_decisions: {slo_key: {decided, decided_at, autonomy_action}},
autonomy_levels: {service: level}, breach_severities: {slo_key:
"low"|"high"|"critical"}, slo_ungoverned: [slo_key]}` (no cursor), plus
the threshold phase's keys.

Five autonomy levels [P3-C.2]: fully_autonomous → autonomous →
limited_autonomous → advisor → observer. Severity-based reduction
rules (deterministic, no LLM in v1.5), by default: low → drop 1 level,
high → drop 2 levels, critical → drop to observer. Multi-breach: any
critical → observer; else → advisor.

**The ratchet is an operator setting** [opensrm-3g06]. Read once at
startup, for the whole deployment; the table is in
`docs/upgrading-4.0.md` ("4.5").

- `governance/ratchet.py` holds the ladder (`AUTONOMY_LADDER`), `Reaction`
  (drop N levels, or drop to a level; `apply()` never returns a level above
  the current one, and an unknown level falls to advisor) and `Reactions`
  (one reaction each for low, high, critical, several breaches, several
  with a critical; `from_env()` reads `MEASURE_AUTONOMY_*`, and an invalid
  value keeps the default with a `measure_env_invalid` warning). They
  replaced `_reduce_autonomy` and its `(action, steps)` encoding.
  `MeasureModule.reactions` is the configured set.
- A reaction of `0` decides the breach (`autonomy_action: "no_change"`) and
  sends no `autonomy_change`; the breach still counts as open beside a
  later one.
- `MeasureModule.slo_autonomy` (`MEASURE_SLO_AUTONOMY`, default on) is the
  SLO signal, beside `threshold_autonomy`. It is read by
  `_env_signal_default_on`: an off word turns it off, and a value that is
  neither an on nor an off word keeps it on with a `measure_env_invalid`
  warning (`MEASURE_RETENTION_CHECK` keeps the older, silent
  `_env_flag_default_on`). `_feeds_ratchet()` decides what
  Phase 3 counts: threshold keys whenever they were injected, SLO keys only
  with the signal on.
- `_slo_ungoverned` holds the SLO breaches that opened while the signal was
  off. They stay out of governance until they are no longer in breach, also
  after the signal is turned on, so enabling it never applies the ratchet
  to a breach already open (the rule threshold breaches follow through
  `_breach_decisions`). It is persisted (`slo_ungoverned`); on restore only
  keys whose restored status is breach are kept.
- Not settings: the severity boundaries and a breach count before reacting
  (opensrm-376a), per-service values, and any restore. The spec's
  `breach_actions.reduce_autonomy` is not read (opensrm-cur7).

Severity per judgment SLO type via `classify_severity()` (module-level
in `measure/worker.py`):

- Budget-consumption types (reversal_rate / high_confidence_failure /
  escalation / outcomes / audit_sampling): <200% = low /
  200% to <500% = high / >=500% = critical.
- Stability: any breach = high.
- Segments: variance-based (`_classify_variance`).
- Calibration: delta-based (`_classify_calibration`).
- Unknown type defaults to "high".
- A missing target or value is "high" too, and the quality_breach verdict
  carries it as null, never 0, so downstream readers see it as absent
  [opensrm-ttdh].

`_BUDGET_CONSUMPTION_TYPES = frozenset` of 5 types. P3-C.3 implemented
as `ModelEvaluator` in `pipeline/evaluator.py` (Instructor-backed
quality scoring of agent outputs — separate from SLO governance).
`_compute_governance()` remains deterministic (no LLM in v1.5).

Cold start treats all SLOs as "unknown" (one false positive per
pre-existing breach acceptable). Governance called once per service
with a new breach via `_compute_governance()` → returns the `Reaction`.
`_breach_decisions` and `_breach_severities` cleared on HEALTHY
recovery. `_autonomy_levels` is a **one-way ratchet** — NOT cleared on
recovery. Transient Prometheus failure carries forward previous status
for missing SLO keys (prevents false transitions).

SLI >= target = healthy (inverted: reversal_rate SLI is
`1 - reversal_rate`). All three output types already in
ASSESSMENT_KINDS / `_VERDICT_TYPES` (no taxonomy changes).

**SLO target convention** (opensrm-5fff.1): `_evaluate_slo` scales
Prometheus SLI (always 0.0-1.0 ratio) to percentage via
`current_pct = current_value * 100` before comparing to target (which
is 0-100 percentage canonical). `_classify_budget_consumption` uses
`error_budget_pct = 100.0 - target` (e.g. target=98.5 → budget=1.5pp;
current=92.0 → consumption=433% → "high"). Guard
`if error_budget_pct <= 0: return "critical"` (target=100 means zero
budget).

`cli.py` — `nthlayer-measure` CLI. Live subcommands: `evaluate` /
`evaluate-once` / `status` / `calibrate` / `overrides {list, create}` /
`tiering {show, restore}`. `evaluate-once --hysteresis` has a minimum of
1 and exits 2 below it: `consecutive >= 0` is true before any window is
evaluated, so 0 breached every judgment SLO on its first cycle. It also
surfaces `LoadedSpecs.parse_failures` on stderr via
`nthlayer_workers.cli_output.warn_parse_failures` and
`LoadedSpecs.suffix_collisions` via `warn_suffix_collisions` (see
"Directory scans" below), and writes each
verdict's `metadata.custom` through
`prometheus.evaluation_custom_metadata` — the same definition
`count_consecutive_breaches` reads back [opensrm-fxln].
`calibrate --agent` reports calibration figures from the score store and
judges no SLO [opensrm-l0ki]: its `evaluation_override_rate` is overridden
evaluations over all evaluations, which is not A1's reversal rate, so it
is no longer compared to the manifest's reversal-rate ceiling and reads
no manifest. `status` and the degradation detector
(`detection.max_evaluation_override_rate`) use the same figure under the
same name. Nothing declares a quality threshold, so the report's
false-accept rate, precision and recall are null. The legacy
`serve` / `api-serve` /
`governance {show, restore}` subcommands (and the `_build_pipeline`
helper they shared) were retired under opensrm-t5yr —
`nthlayer-measure serve` superseded by `nthlayer-workers serve`
(P3-C.1), `api-serve` superseded by core's HTTP API, governance
superseded by the deterministic severity-based path in
`measure/worker.py` (P3-C.2). Bare `nthlayer-measure` with no
subcommand now prints help and exits 0.

`config.py` — `MeasureConfig` dataclass tree + `load_config(path) ->
MeasureConfig`. `VALID_TOP_KEYS` frozenset of 8 recognised top-level
YAML keys (evaluator / store / detection / dimensions / agents /
verdict / trigger / tiering). `load_config` raises ValueError on
unknown top-level key (lists offenders + valid set, sort uses
`key=str` so mixed-type keys don't crash) and on non-mapping root.
`governance:` (retired under opensrm-t5yr) is treated as any other
unknown key — no deprecation grace [opensrm-m655].

`adapters/prometheus.py` — `load_specs(specs_dir) -> LoadedSpecs`, whose
`.slos` / `.parse_failures` replace the bare `list[SLODefinition]` it used
to return; every caller must unwrap it [opensrm-fxln]. `_query_for(service,
slo) -> (query,
query_kind)`, the single query builder. The kind rides on
`SLODefinition.query_kind` (no default — a wrong one is silent) and is
what `evaluate_slos` dispatches its breach rule on: `judgment_rate`
inverts a 0-1 rate to an SLI, `ratio` scales a good-ratio SLI without
inverting, `error_budget` tests a signed budget against zero, and
`not_evaluable` is skipped. Dispatching
on the SLO's name or `slo_type` instead is what broke: the name is
author-chosen in v2, and most of the judgment taxonomy has no rate
builder, so neither answers what units the value is in [opensrm-fxln].
**Every request-ratio classical SLO is `error_budget`** (ruling Z1,
opensrm-zo0o): availability, latency and error_rate (`BUDGETED_KINDS`) read
`slo:error_budget_remaining:ratio{service, slo}` from nthlayer-common's
`ERROR_BUDGET_REMAINING`, which generate writes per SLO. The other classical
kinds are `not_evaluable` with an empty query (ruling D5, E3's
`no_data_source`): `evaluate_slos` never queries them and `evaluate-once`
lists them. `_classical_kind` is a copy of generate's `_slo_kind` so both
agree on which SLOs have a budget (opensrm-ltlw moves it to common). The
latency-seconds and classical ratio branches are gone; a budgeted SLO whose
series is missing (generate's guard skipped it, or pre-4.1.0 rules) is
logged as a warning, listed by `evaluate-once` as NO DATA, and not
evaluated. Module-level `_JUDGMENT_SLO_QUERIES`
lookup dict of lambdas keyed by **`spec.judgment_type`**, not by SLO
name: in v2 `metadata.name` is author-chosen and independent of the type.
`reversal_rate` is `nthlayer_common.manifest.judgment_ratio_query`, the
judgment ratio contract generate's recording rules also build from
[opensrm-wo62.3]: A1 §4.5's `nthlayer_reversals_total` over
`nthlayer_decisions_total`, zero when there are decisions and no reversal
yet, no sample (not NaN) for a window with no decisions, and no fallback to
the `gen_ai_*` names it read before [opensrm-vgub]. A window or name the
contract refuses (the parsers accept them unchecked) makes the SLO
`not_evaluable`, with a warning;
`high_confidence_failure` still reads the `gen_ai_*` counters until the
outcome join exists (opensrm-r860, then opensrm-9v3o). A queried SLO of any
kind that returns nothing is in `unevaluated_slos`' `no_data` and listed by
`evaluate-once` as NO DATA; a judgment SLO's is logged at debug only.
Only 3 of the 5 judgment SLO types (`reversal_rate`, `outcomes`,
`high_confidence_failure`) have a builder; `outcomes` is the contract's
incorrect over correct-or-incorrect `nthlayer_outcomes_total`
(opensrm-90xp.2). The other 2 fall through to the `slo:{name}:ratio`
recording-rule convention. `ratio` is also the kind of a judgment SLO's
own `indicator_query`, which `evaluate-once` takes as an SLI over any
builder, as the measure worker does (only srm/v1 declares one,
opensrm-hkb6). The builder-less types must NOT yield `""` — Prometheus 400s on an empty query
and `query_prometheus` reads that as no-data, silently skipping the SLO
(opensrm-fxln; the `_judgment_slo_query` wrapper that returned `""` was
deleted there). Hysteresis reads each window's `raw_breach`
back out of the verdict blob built by `evaluation_custom_metadata` —
one definition shared by the CLI writer and
`count_consecutive_breaches`, which previously re-derived breach as
`current_value > target`, a 0-1 rate against a 0-100 target, so it never
counted a judgment window and the threshold was unreachable. Verdicts
written before opensrm-fxln carry no `raw_breach` and stop the count:
one restarted hysteresis window per SLO at upgrade. The history window
is sized `(hysteresis_threshold + 1) * len(slos) * 2` rather than a flat
20 — one cycle writes one verdict per SLO, so a constant limit held less
than a full cycle once a run covered 20 SLOs and capped `consecutive` at
1 again. It is deliberately unscoped by `VerdictFilter.subject_service`:
measure writes the service into `subject.ref` and leaves
`subject.service` None, so that filter matches nothing, and populating
it now would silently shorten history for every SLO already running.
The module logs through `logging.getLogger`, NOT
structlog — %-style args only; kwargs would TypeError (load-bearing
fact per opensrm-y7dd R5 Pass 3).

`governance/` — `GovernanceEngine(Protocol)` only. Legacy
LLM-driven `ErrorBudgetGovernance` retired under opensrm-t5yr; the
live autonomy decisions live in `worker.py` (deterministic
severity-based, P3-C.2).

`notifications.py` — `build_breach_blocks(verdict) -> (blocks,
fallback_text)`: Slack Block Kit for SLO breach notifications.
`target` and `current` stored in 0-100 percentage convention
(opensrm-5fff.1) — displayed directly as `f"{value:.1f}%"` without
`*100` conversion.

`pipeline/evaluator.py` — P3-C.3 Instructor-backed LLM evaluator.
`Evaluator` Protocol: async `evaluate(output, dimensions, model?) ->
QualityScore`. `ModelEvaluator(model, max_tokens=4096, timeout=30.0)`:
`build_prompt()` from `nthlayer_workers/prompts/evaluator.yaml` via `load_prompt` /
`render_user_prompt`. `evaluate()` calls `structured_call_with_usage`
via `asyncio.to_thread` + `asyncio.wait_for(timeout+5s)`,
`max_retries=3`. `DimensionScore(score [0-1], reasoning="")` +
`EvaluationResult(dimensions, confidence=0.0)` Pydantic models for
Instructor. `_compute_cost`: `_MODEL_PRICING` lookup dict, with or
without the `anthropic/` prefix, None when the price is not known (an
unlisted model, or a Haiku 5.5 prompt over 100,000 tokens). The
default model is `nthlayer_common.llm.DEFAULT_MODEL`; the tier models are
in `measure/config.py` [opensrm-s6f4m].
`_to_quality_score`: empty reasoning
strings excluded from `QualityScore.reasoning` dict. Prompt path:
`PROMPTS_DIR / "evaluator.yaml"` (`nthlayer_workers/data.py`).

## `correlate/` — session window-based event correlation

`types.py` — `EventType(ALERT / METRIC_BREACH / CHANGE /
QUALITY_SCORE / VERDICT / CUSTOM)`. `SitRepEvent(id, timestamp,
source, type, service, environment, severity 0.0-1.0, payload,
dependencies, dependents, ttl=86400)`. `TemporalGroup`,
`ChangeCandidate`, `TopologyCorrelation`, `CorrelationGroup`,
`AgentState`.

`timestamps.py`: `parse_aware(ts)`, correlate's shared timestamp parser,
used by every correlate site that parses a timestamp (session windows and
their restore, snapshot breach order, temporal grouping,
dedup, change ranking, the replay CLI, summary sampling, the engine's
first/last seen). A `datetime` or ISO 8601 string; an
offset is kept, naive reads as UTC; anything else `None` [opensrm-c6sf].
`require_aware(ts, what)` is the same but raises `ValueError` naming
`what`, for readers that cannot place a timestamp they cannot parse.
Readers that order timestamps (temporal sort, dedup first/last, the CLI's
window [opensrm-o7kk]; summary sampling, the engine's first/last seen
[opensrm-ma17]) order by instant, not text. So does the SQLite event store
(`store/sqlite.py`): each row carries `ts_utc`, its timestamp as fixed-width
UTC text (empty when it cannot be placed), and every window, order and stat
uses that column; a database written before it gains and backfills the
column when opened [opensrm-ffpk].

`session.py`:

- `CorrelationDomain(service, environment)` — frozen dataclass,
  hashable dict key.
- `SessionWindow(domain, events, opened_at, last_event_at,
  has_trigger)` — closes on gap (default 60s), max_duration (default
  900s), or trigger (`quality_breach`). `close_reason()` priority:
  trigger > max_duration > gap. `add_event()` updates
  `last_event_at` from event timestamp. **Stale-backlog protection:**
  `opened_at` capped at `min(event_ts, now)`.
- `SessionWindowManager` — `ingest()`, `close_ready(now)`,
  `restore_window()`, `to_state()` for crash recovery (events
  re-fetched, only metadata persisted).

`worker.py` — P3-D.2 splits into three WorkerModule impls:

- `CorrelateSessionModule` (renamed from `CorrelateModule`, no
  functional change): `process_cycle()` reads new `quality_breach` and
  `autonomy_change` verdicts and `slo_status` and `drift_signal`
  assessments from its `ChangeFeed` → `verdict_to_event` /
  `assessment_to_event` → `SessionWindowManager.ingest` →
  `close_ready` → `_emit_snapshots` → `_send_unsent`. An open window is saved
  without its events, so they are settled as unfinished and read again after a
  restart. It runs on its interval and is not woken by the feed: a breach closes
  its window as soon as it is read, so waking would split one incident into
  several. A snapshot core did not take is kept in `unsent` and sent
  again, unchanged, before any new one (core answers a repeat as taken). It
  is dropped when core will never take it (400, 409, 422) or has
  answered with another refusal for 300 seconds; an unreachable core is
  waited for. Snapshots are summarised 20 at a time
  (`summary.SUMMARIES_AT_ONCE`, on threads of their own), those with a breach
  first, so that a burst reaches respond before its 60-second fallback
  [opensrm-xko6]. An event with an unparseable timestamp is passed over and
  counted in `correlate_event_timestamps_unparseable` [opensrm-4epo], and a
  record that does not convert is logged as `correlate_record_unreadable`.
  `_build_snapshot`: builds `correlation_snapshot`
  assessment `{domain, window metadata, event_count, event_types,
  peak_severity, affected_services, environment_source="default",
  nl_summary=await generate_summary(snapshot_data, window.events)`
  (non-blocking, 5s timeout — P3-D.3 implemented),
  `change_candidates`, `change_lookup}` (opensrm-l6qh.3, below),
  `breaches` (opensrm-pf17.1, `breaches.py`): one entry per breach event,
  `{source_id, service, kind, slo, current, target, status, at}`, earliest
  instant first. `kind` is `slo_status` (from the assessment's `data`:
  `slo_name`, `current_sli`, `objective`, `status`) or `quality_breach`
  (from the verdict's `metadata.custom`: `slo_name` else `threshold_key`,
  `current_value`, `target`, `severity`). Missing or non-numeric values
  are null. Id format
  `"csn-{service}-{environment}-{hex16}"` (derived_ids.py: from the first
  quality breach, else the first infrastructure breach, else the earliest
  event, opensrm-vsgd). Orphaned empty
  windows skipped. In this and every other id a worker module sends to
  core, a service's, an SLO's or an environment's name goes through
  `derived_ids.id_part`, which puts `-` for anything but a letter, a digit,
  `-`, `_` or `.` (`team/pay` gives `csn-team-pay-...`): with a `/` in the
  id, core stores the record and no read finds it [opensrm-a62mf].
  - `verdict_to_event`: `quality_breach` → QUALITY_SCORE + 0.9;
    others → VERDICT + 0.5.
  - `assessment_to_event`: EXHAUSTED / CRITICAL → METRIC_BREACH;
    others → ALERT. Severity: EXHAUSTED=1.0, CRITICAL=0.8,
    WARNING=0.5, HEALTHY=0.1, default=0.3.
  - Environment hardcoded `"production"` (v2 adds env to assessment
    model).
  - Deploy and config changes (opensrm-l6qh.3, `change_lookup.py`):
    `lookup_change_candidates` anchors on the window's earliest event
    timestamp (the first breach, `_window_anchor`), reads each affected
    service's manifest (`GET /manifests/{service}`) for its direct
    dependencies (refs normalized by common's `normalize_service_ref`),
    then pages `GET /changes` for those services and the window's
    environment over `[anchor - lookback, anchor + skew]`, up to 10
    pages. Settings `change_lookback_seconds` (1800) and
    `change_skew_seconds` (60), from `--change-lookback-seconds` /
    `--change-skew-seconds`, read once at startup. Ranking is
    `correlation/changes.py::rank_change_candidates`: signed seconds
    before the anchor, closest-before first, same service ahead of a
    dependency, then id; duplicate ids (a row repeated across pages)
    once. Each candidate is `{id, service, change_type, occurred_at,
    summary, seconds_before_anchor, same_service, dependency_of}`;
    `change_lookup = {status, lookback_seconds, skew_seconds}` with
    status `failed` (a page failed: empty list) > `capped` (page cap
    hit) > `partial` (a manifest missing or unreadable) > `ok`.
    Fail-open, never raises; `failed` and `capped` log and increment
    `errors_total(component="correlate", error_type="change_lookup" |
    "change_lookup_capped")`. A change never opens a window.
    `find_change_candidates` (legacy CLI, `engine.py`) calls the same
    ranking with no skew.
  - Context (opensrm-tko8.4, `context.py`; design
    `nthlayer/docs/superpowers/specs/2026-12-16-deterministic-context-design.md`):
    `context` beside `breaches`, items `{kind, title, ref, source,
    applies_to: {service, slo}}` resolved by fixed rules from each
    breached service's own manifest, as the change lookup already read it
    (no extra fetch): `ownership.runbook` and `ownership.documentation`
    one service-wide item each (`slo` null), and each breached SLO's
    `indicator_query` one `slo_query` item for that SLO. An absent field
    gives no item; a service breached twice gives each item once. A
    breached service whose manifest could not be read gives no items, a
    `correlate_context_manifest_unavailable` log and
    `errors_total(component="correlate", error_type="context_manifest")`;
    one the lookup never read (it failed first) gives one
    `correlate_context_manifests_not_read` line, and an unexpected error
    `error_type="context_failed"`. Changes are not copied in, dependencies' pointers are not read, and
    context never fails a snapshot.
- `CorrelateTopologyModule` (P3-D.2, 1h): lazy-imports
  `detect_topology_divergence()` from
  `nthlayer_workers.correlate.traces.topology`; also calls
  `_check_guarantee_mismatches()` for edge-level SLO checks. Emits one
  `topology_drift` assessment per cycle (not per-service):
  `id="tdr-topology-{uuid8}"`, `service="__topology__"`.
  `_logged_no_backend` flag prevents repeat logging when Tempo not
  configured. Three drift categories: `declared_not_observed` /
  `observed_not_declared` / `guarantee_mismatches`.
- `CorrelateContractModule` (P3-D.2, 1h): compares each contract's
  availability promise with the service's availability SLOs, chosen by type,
  not by name [opensrm-rgab5]. The reading is observe's
  (`SLOMetricCollector`): the good ratio over the SLO's own window, from the
  error budget generate writes. An SLO's own query is never run, as it is
  often a rate over five minutes. The lowest reading below the promise is a
  divergence, with the SLO's name and window; `observed=0.0` is one too (total
  outage, opensrm-e1gk). A promise nothing can be read for is logged
  (`contract_promise_not_judged`) and never reported; one that is not a ratio
  0.0–1.0 is skipped with a warning. A `latency_p99` promise reads "99% of
  requests finish within this", so it is judged by latency SLOs, each a share of
  requests within its own bound (`threshold_ms`, served since core 5.9.0)
  [opensrm-wr7nr]. Under 99% within the promise or longer breaks it, and the
  lowest such share is reported, with its bound in `within_ms`. 99% or more
  within the promise or less keeps it, if every latency SLO could be read. Any
  other reading says nothing, and alone leaves the promise not judged. A promise
  that is not a duration is skipped with a warning, and a share of exactly 0
  counts as unread: generate's rule gives that for a bound the histogram has no
  bucket for.
  `total_promises` counts those not judged too, so the rest were not all kept.
  Emits `contract_divergence` assessment `id="cdv-{service}-{uuid8}"` only on
  divergence. Skips services with no contracts.

Module-level helpers in `worker.py`:
`_check_guarantee_mismatches(manifests, evidence) -> list[dict{source,
target, metric, promised, observed, tempo_window="1h"}]`.
`_parse_latency_ms(str) -> float | None` (`"200ms"` → 200.0,
`"1s"` → 1000.0). For the contract module: `_is_ratio` (a promise is 0 to 1),
`_slos_of_kind` (which SLOs speak for it), `_judge_availability` and
`_judge_latency` (broken, not judged, or kept) and `_log_not_judged`.

`summary.py` — P3-D.3 NL summary generation for correlation snapshots.
`SnapshotSummary` Pydantic model: `summary: str max_length=500`,
`notable_omissions: list[str] default []`,
`confidence: float = Field(ge=0.0, le=1.0, default=0.0)`
(opensrm-w7q.3 acceptance criterion).

`generate_summary(snapshot_data, events, model=None) -> dict | None`:
async, 5s `SUMMARY_TIMEOUT`, `structured_call_with_usage()` on the module's own
threads. Each call sends one `nthlayer.llm.call` event, with its tokens when it
succeeds [opensrm-8o6.8].
Returns `{"summary": ..., "notable_omissions": [...], "confidence":
float}` or None on any failure (non-blocking). `SYSTEM_PROMPT` defines
confidence as groundedness in supplied sample events: 1.0 = every
claim cites a sample event, 0.0 = generic. Instructs model to lower
confidence when `notable_omissions` is non-empty.

`_select_sample_events(events, max_samples=10)`: first event + most
severe + most recent per service, deduplicated by ID, capped at
`max_samples`. `_record_failure`: structlog warning +
`errors_total.labels(component="correlate",
error_type="summary_{reason}").inc()` + the event (`_report_call`) — all
lazy-imported, non-blocking. `_classify_failure`:
`TimeoutError → "timeout"`, `"validation"` / `"pydantic"` in
classname → `"validation_error"`, else → `"llm_unavailable"`.
SYSTEM_PROMPT: 2-4 sentence SRE-facing observations, no root-cause
speculation. Imports `structured_call_with_usage` from
`nthlayer_common.llm_structured`.

`cli.py` — `nthlayer-correlate` CLI. Subcommands: `serve` (continuous
snapshot generation via `_serve_loop` — opens SQLiteAssessmentStore
from `config.verdict_store_path`, opensrm-saun.1.2.1 removes
`nthlayer_learn.store.VerdictStore`, persist via
`SQLiteAssessmentStore` sharing verdict-store db file), `replay`
(replay scenario fixture via `replay_command` — calls
`model.interpret()` which returns `Assessment` instances), `status`
(show event store stats), `correlate` (live triggered — writes
`correlation_snapshot` ASSESSMENT to `SQLiteAssessmentStore` sharing
verdict store db file; `--reasoning` / `--no-reasoning` mutually
exclusive group (default reasoning=True); `--model` flag for
reasoning model override; `--max-tokens` (default 16000) for its reply
cap, thinking included; `--trace-backend choices=["tempo"]` +
`--tempo-endpoint` + `--trace-detail choices=["summary","full"]`;
when `--trace-backend=tempo`, instantiates
`TempoTraceBackend(endpoint, use_service_graphs=True)`;
`correlate_command()` accepts trace_backend Protocol +
`trace_baseline_window="1h"`; `_gather()` queries
`get_trace_evidence(services, start, end, baseline_window)` then
closes backend via `aclose()`; topology divergence computed
post-gather via `detect_topology_divergence` from `traces.topology`;
`evidence_sources` dict includes `trace_backend` backend name +
`query_time_ms`; `--respond-args` forwarding guards against
injection — only allows keys `{"specs-dir", "config", "notify"}`;
decision_store_path write skipped (`write_decision_assessment` helper
pending, opensrm-saun.1.2.1); Slack notification skipped on assessment
path (opensrm-saun.1.2.1)).

`_proximity_confidence`: linear decay 1.0→0.0 over 30-minute window
(uses `nthlayer_common.parsing.clamp`). `_parse_duration`: lookup
dict `{ms, s, m, h, d, w}` multipliers (no regex).
`scenario_event_to_sitrep`: `parse_relative_time` parses `"T+Nm"`
format.

`reasoning.py` — `reason_about_correlations`: used by `correlate`
subcommand (live triggered path) — produces verdict. Distinct from
`snapshot/model.py` `ModelInterface` which is used by serve / replay
(cold path, produces assessments).

`snapshot/model.py` — `ModelInterface`. Cold-path ZFC judgment
boundary (opensrm-saun.1.2.1). Used by serve + replay subcommands.
`interpret(prompt, groups, assessment_store=None) ->
list[Assessment]` (Assessment dataclass from
`observe/assessment.py`, not dicts). `assessment_store` param
renamed from `verdict_store` (breaking for legacy callers).
`_build_child_assessment(parsed) -> Assessment(id="csn-{service}-{uuid8}",
kind="correlation_snapshot", producer="nthlayer-correlate",
data={group_id, summary, action, confidence, reasoning, tags})`.
`_build_parent_assessment(children, *, group_count, degraded=False) ->`
roll-up `Assessment(service="__snapshot__", data.parent_ids=[child.id,
...])` — lineage anchor for downstream consumers. Degraded mode:
`confidence=0.0`, `tags=["degraded"]`, `reasoning="template-based,
model unavailable"`. Empty groups → `[]` (no vacuous parent emitted).
Valid actions: `{"flag", "escalate", "defer"}`. `escalate` in any
child bubbles to parent `action="escalate"`. Cold-path aligns with
hot-path `CorrelateSessionModule` which already used
`submit_assessment`.

## `respond/` — LLM-powered incident response

`cli.py` — `nthlayer-respond` CLI. Subcommands: `status`, `replay` (`--scenario`, `--config`,
`--no-model`), `approve <incident_id> [--approved-by]`, `reject
<incident_id> --reason [--rejected-by]`, `resume <incident_id>`,
`respond --trigger-verdict --specs-dir --verdict-store [--notify]
[--model]`. SRE experience subcommands: `oncall [--specs-dir]`,
`brief <incident_id> [--verdict-store]`, `shift-report --from <ISO>
--to <ISO> [--verdict-store]`, `suppress <service> <metric> --window
<hh:mm-hh:mm> --reason <str> --baseline <float> [--multiplier
<float>]`, `post-incident <incident_id> [--verdict-store]`,
`delegate <incident_id> [--safe-actions-only] [--max-duration
<Nh|Nm>] [--delegated-by]`. Mock support: `_make_mock_call_model`
(single response) + `_make_sequenced_mock` (successive responses per
call index) for `--no-model` replay. opensrm-saun.1.2.1:
`_build_incident_context` emits mock `csn-*` assessment id (not
verdict id) for `trigger_verdict_ids` in `--no-model` mode.
`"sitrep"` accepted as alias for `"nthlayer-correlate"` in
`trigger_source`.

`config.py` — `RespondConfig`: existing fields + P3-E.1 worker-mode
additions (`cycle_interval_seconds=30.0`,
`fallback_threshold_seconds=60.0`,
`terminal_retention_seconds=86400.0`, `step_timeout_seconds=90.0`).
All four validated `>= 0` in `__post_init__` (negative silently
inverts cutoff semantics). YAML key path `workers.respond.*`.

`coordinator.py` — P3-E.1 changes:

- `AWAITING_APPROVAL` early-return guard in `_run_pipeline`
  (idempotent under worker polling — resumption is P3-E.3).
- Per-step `asyncio.wait_for(step_timeout_seconds)` →
  `IncidentState.FAILED` on timeout.
- `mark_failed` is the one way to FAILED. It leaves the agents that did not
  finish in `metadata["handover_pending"]`, for the worker to hand over
  [opensrm-g8eaa].
- `context.error` format convention `"<reason>: <details>"` (e.g.
  `"step_timeout: triage exceeded 90s"`,
  `"unrecoverable: <exc>"`).
- Escalation gate reads `metadata["escalation_pending"]` (set at
  write-time, no verdict re-fetch).
- PIPELINE: `[TRIAGE] → [INVESTIGATION, COMMUNICATION] →
  [REMEDIATION] → [COMMUNICATION]` (4 steps, step 1 parallel).
- Bead 1: `_build_approval_custom(action, target, approved_by) ->
  {"proposed_action": action, "target": target, "approved_by":
  approved_by or "human"}` — fixed 3-key shape on both `approve()`
  success and failure paths so downstream consumers pattern-match
  without defensive `in` checks.
- `_run_parallel_step` uses `zip(roles, results, strict=True)` on the
  `asyncio.gather` fan-in (opensrm-po23) — gather contractually
  preserves task order and count, so `strict=True` surfaces any
  future refactor that breaks the invariant loudly instead of
  silently truncating.

`context_store.py` — `SQLiteContextStore` remains for legacy CLI.
`incident_context_to_dict` / `incident_context_from_dict` moved to
module-level public exports (used by `worker.py` for
`component_state` roundtrip). `from_dict` validates required fields
(`id`, `state`, `created_at`, `updated_at`, `trigger_source`) —
corrupt blobs raise ValueError so `restore_state` can skip
gracefully. `verdict_chain` preserved across roundtrip (load-bearing
for lineage continuity post-restart).

The legacy `serve` subcommand and its `ApprovalServer` (unauthenticated,
on `0.0.0.0:8090`, taking `approved_by` from the request body) were removed
in 8.0.0 [opensrm-1knc.1]: an approval is an operator's verdict in core
(`approval.py`), and `docs/upgrading-8.0.md` says what to do instead.

`verdict_submission.py` — P3-E.1:
`submit_verdict_to_core(client, verdict, *, deployment_id) -> Submission`:
`STORED`, `ALREADY_STORED` (409: core holds another verdict under the id),
`FAILED` (core cannot take it now) or `REFUSED` (400, 413 or 422: it never
will). All are truthy, so compare or read `in_core`, never test the value.
Calls `to_dict(verdict)` before `wrap_verdict` — serialises Verdict
dataclass to wire-canonical dict (id / type / created_at field
names). Wraps in CloudEvents envelope via
`wrap_verdict(component="respond")`. Submits via
`CoreAPIClient.submit_verdict()`. Never raises — failure logged +
`errors_total(component="respond",
error_type="verdict_submit").inc()`. The caller adds to `verdict_chain` only
what is `in_core`, so no `parent_ids` dangle.

An incident never goes on from a verdict core does not hold [opensrm-nn18m].
`AgentBase._send` keeps each agent's verdict in `metadata["step_verdicts"]`, by
role, from before it is sent until the step ends. When core could not take one
(`FAILED`), `_require_in_core` raises `VerdictNotStored`, a `StepMustWait`: the
coordinator logs `step_waits_for_core` and leaves the incident where it is. So it
does when the step timeout runs out with every agent's answer in, since the
client's retries on a core that never answers outlast the step. Next cycle
`execute` sends each kept verdict again (`_resend`; core takes it once) and goes
on from the answer in it, without the model. An answer of `ALREADY_STORED` is read
back from core; while that fails, each try counts in `errors_total(component="respond",
error_type="verdict_read")` and the step waits. A `REFUSED` verdict is dropped and
the agent writes its degraded one; if that is refused too, `VerdictRefused` fails
the incident and it is handed over.
The drive stops at an incident that waits, and that incident goes last, so a core
that hangs costs one step timeout a cycle, not one for each incident.
Rejected: going on and sending the verdict late. It would then stand after later
ones in `verdict_chain`, whose last entry `_settle_approval` takes for the
proposal.

Slack is told of a triage or remediation verdict (`base.NOTICES`) when
`SLACK_WEBHOOK_URL` is set [opensrm-c99de]: in `execute` or `_resend`, once core
has answered `STORED`. `ALREADY_STORED` is another run's verdict, and that run's
to tell. The verdict's id goes into `metadata["slack_told"]` before the send, which
`SLACK_SEND_SECONDS` (10) bounds: a step that times out during it runs again and
must not repeat the message. No error of the send reaches the incident.

`worker.py` — P3-E.1 implemented. `RespondModule(WorkerModule)`:
`process_cycle()` = `_ingest_triggers` → `_drive_active_incidents` →
`_hand_over_failed_incidents` → `_create_pending_cases` →
`_settle_approvals` → `_resolve_cases_of_resolved_incidents` →
`_prune_terminal_incidents`.
`_hand_over_failed_incidents` (opensrm-g8eaa) writes, for each agent in
`metadata["handover_pending"]`, the answer it gave in the step, or else the
degraded one it was cut off before writing (`AgentBase.hand_over`), since the
Bench knows a failed agent only by its verdict. It stops at the first one core
cannot take, goes on past one core refuses, tries what is left again next cycle,
and puts that incident last. It runs
before `_create_pending_cases`, so a case without a breach verdict can anchor on
it.
`_settle_approvals` (opensrm-zcup) reads, for each AWAITING_APPROVAL
incident, the decision under its remediation verdict (`approval.py`
`read_decision`: `derived.reversed` → reject, an `approval` child with
`judgment.action` `approve` and core's `recorded_by` stamp → approve, by
that principal (core admits an approval only from an operator; an
unstamped one does not count and logs `respond_approval_unstamped`,
opensrm-95ni), reject wins, an outcome other than
pending → escalate). Reject escalates and writes nothing. Approve runs the
action only with `RESPOND_APPROVED_ACTIONS` on: refused (escalate) for no
action, an action other than the one held (`proposal_differs`), an unknown action, a `stub` binding or a running cooldown; else
marker to core (`put_component_state`), re-read, handler (with the
approval id as `idempotency_key`, sent as the `Idempotency-Key` header).
Success means the call succeeded AND its verify check passed (`verified`
True, opensrm-7vt9); a call that succeeded unverified (check failed, could
not run, no data, or none configured) escalates `verification_failed`
with execution state `unverified`. Success resolves
the incident, submits a remediation verdict under the approval (custom
`approved_action`, not `proposed_action`) and confirms the remediation
verdict's outcome via `POST /verdicts/{id}/outcome` (retried each cycle
until written; 409 = already written; 422 `outcome_not_open` is final:
an override that landed since the read escalates `rejected_during_run`,
another outcome in effect ends the write with execution outcome
`not_open`, and a failed re-read leaves it pending for the next cycle,
opensrm-7rrt). Failure escalates and leaves the
outcome pending. A restored `started` marker escalates without rerunning.
Cooldowns live in `_cooldowns`, persisted as `cooldowns` in the state.
`_resolve_cases_of_resolved_incidents` resolves, in core
(`PUT /cases/{id}/resolve`), the case of each incident that reached
RESOLVED, with the incident's last verdict as the resolution
(opensrm-j9io). ESCALATED, FAILED and AWAITING_APPROVAL leave the case
open: those need a person. Each incident is settled once, recorded on
its context as `metadata["case_resolution"]`: `resolved`,
`already_resolved` (409: someone else resolved it), `no_case` (404:
none was opened, or its creation failed) or `no_verdict`. Any other
answer is retried next cycle.
`_NoopContextStore`: `save()=noop`, `load()` / `list_active()` /
`list_all()` raise `NotImplementedError` (worker owns state via
`_incidents` — loud failure on misuse beats silent wrong-answer).
`_is_terminal_and_aged()`: prunes RESOLVED / ESCALATED / FAILED
incidents older than `terminal_retention_seconds`; handles naive
datetime (`replace tzinfo=UTC`), malformed timestamp → not-aged
fail-open (debug log). The triggers of pruned incidents stay in
`_pruned_triggers` (saved as `pruned_triggers`, the newest
`PRUNED_TRIGGERS_KEPT`), so that their breaches open nothing again and lend no
id to another incident [opensrm-9rij]. Core cannot answer this instead: an
incident lost before it was saved must be opened again under the same id.

Trigger ingestion:

- Both come from one `ChangeFeed`. `wait_for_change` returns on a new
  `correlation_snapshot` or `approval`, so respond acts on either within about
  a second and not at its interval [opensrm-iibu].
- Primary = `correlation_snapshot` assessments (`_ingest_snapshot`).
- Fallback = `quality_breach` verdicts older than
  `fallback_threshold_seconds` that no snapshot names
  (`_ingest_orphan_breaches`).

A breach read from the feed waits in `_breaches_waiting` until a snapshot names
it or it is old enough. None is taken for an orphan while the feed has rows
unread or core does not answer, since its snapshot may be among them.
`_incidents_triggered_from()` is the union of `trigger_verdict_ids` across the
incidents kept and `_pruned_triggers`. A snapshot whose breaches
(`parent_ids`) all have had an incident opens no other
(`respond_snapshot_already_covered`). Incident opening delegates to
`worker_helpers.open_from_snapshot` / `open_from_breach`.

State blob: `component_state("respond") = {feed, breaches_waiting: {id →
verdict}, pruned_triggers: [id], cooldowns: {action → {target → time}},
incidents: {id → IncidentContext}}`, with `pruned_triggers` left out while it is
empty; the `cursors` saved before 9.1 are taken up by `restore_state`. `get_state()`
prunes terminal-and-aged incidents. `parent_ids` on first incident
verdict = `trigger_verdict_ids` (cross-module lineage bridge).
Escalation flag `metadata["escalation_pending"]` set at write-time
(no per-step API round-trips).

One instance runs at a time, under the runner's lease on the module
(`leases.py`). An approved action also awaits `confirm_lease` after its marker
is written; unconfirmed, nothing runs and the incident waits
(`respond_approved_action_waits_for_lease`). Pre-designed split:
`RespondTriggerModule` (10s) + `RespondPipelineModule` (30s).
`SQLiteVerdictStore` + `SQLiteContextStore` removed from worker path
(kept for legacy CLI, deleted Phase 4).

`worker_helpers.py` — P3-E.1:

- `open_from_snapshot(snap, config, *, tiers) -> IncidentContext`
  (`trigger_source="nthlayer-correlate"`, rich metadata:
  `blast_radius` / `correlation_summary` / `peak_severity` /
  `event_count` / `affected_services` / `escalation_threshold`).
  When the snapshot carries `breaches`, `service_context_from_breaches`
  sets `metadata["service_context"]` from the earliest breach on the
  incident's service (else the earliest breach), so the agents' prompts
  name the breached SLO, its value, target and status, and a
  `quality_breach` turns on the AI-quality guidance (opensrm-pf17.1).
  `_build_service_context_prompt` prints the value as
  `Current value: X (target: Y)` with no comparison sign, and no value
  line when the value is null.
- `open_from_breach(breach, config, *, tiers) -> IncidentContext`
  (`trigger_source="nthlayer-measure-fallback"`,
  `metadata.fallback_reason="no_correlation_snapshot"`). The breach's
  severity and the case briefing are read through `respond/measure_verdict.py`,
  which reads a verdict from `metadata.custom` / `subject.summary` only; a
  stored 4.x verdict (values in `data`) reads as carrying none, and the
  orphan-breach path logs `respond_breach_not_to_dict_shape` (opensrm-bdpr,
  opensrm-dcyy).
  Both set `IncidentContext.service` (the snapshot's
  `data.domain.service`, else its first affected service; the breach's
  `service`; `"unknown"` when none is named; the worker opens the case
  with the same value), which `_emit_verdict` stamps on every respond
  verdict (opensrm-dm33).
- `_make_incident_id(service, trigger_id) -> "INC-{SERVICE}-{hex16}"`, derived
  from the first breach with no incident yet, else the snapshot, so a repeat
  after a takeover gives the same incident [opensrm-vsgd].
- An agent's verdict id is derived from the incident, role, pipeline step and
  judgment action, and `metadata.custom.result` holds the agent's whole
  result. On a 409 the agent reads the stored verdict and goes on from that
  result; a remediation taken that way always waits for a person. While it
  cannot be read, the step runs again next cycle. An approved action runs only
  if it is the one in the approved verdict (else `proposal_differs`).

`agents/response_models.py` — Pydantic BaseModel classes for
Instructor-backed structured calls (P3-E.2). One model per agent.
Field names match canonical `parse_response` dict keys. Aliases for
legacy field names live in `parse_response`, not here:

- `TriageResponse(severity int 0-4, blast_radius list[str],
  affected_slos list[str], assigned_team str|None, reasoning,
  confidence)`.
- `HypothesisModel(description, confidence, evidence list[str],
  change_candidate str|None)`.
- `InvestigationResponse(hypotheses list[HypothesisModel],
  root_cause str|None, root_cause_confidence, reasoning,
  confidence)`.
- `CommunicationUpdateModel(channel default "status_page",
  update_type default "initial", content)`.
- `CommunicationResponse(updates list[CommunicationUpdateModel],
  reasoning, confidence)`.
- `AutonomyReductionRequest(recommended bool, target_agent, reason)`.
- `RemediationResponse(proposed_action str|None, target str|None,
  risk_assessment, requires_human_approval bool default True,
  autonomy_reduction AutonomyReductionRequest, reasoning,
  confidence)`.

`agents/base.py` — `AgentBase` ABC. Transport here, judgment in
subclasses. `__init__` accepts `client` (CoreAPIClient, worker mode)
or `verdict_store` (legacy CLI mode) — exactly one must be set
(raises ValueError if neither or both). `deployment_id` kwarg for
CloudEvents envelope. Class attr `response_model: type | None = None`
— when set by subclass, `execute` routes through
`_call_model_structured` (Instructor + validation retry + OTel cost
event) instead of raw text path.

`_call_model`: `asyncio.wait_for` + `asyncio.to_thread(llm_call)`.
`_call_model_structured(system_prompt, user_prompt, response_model,
max_retries=3)`: calls `structured_call_with_usage` via
`asyncio.to_thread`, emits `nthlayer.llm.call` OTel event via
`emit_llm_event` (provider from `model.split("/")`,
`caller="respond.{role.value}"`), returns
`result.data.model_dump_json()` so existing `parse_response` (JSON
string → dataclass) is reused without rewrite.

`_emit_verdict` sets the verdict's top-level `service` and
`subject.service` from `context.service`, so core's `service` column is
set and `GET /verdicts?service=` returns the respond chain
(opensrm-dm33). The coordinator's own approve / approval-failed
verdicts do the same. A context restored from state saved before the field
existed has `service=None`, and its verdicts carry none.

`_emit_verdict` accepts `metadata: dict | None = None` kwarg forwarded
to `verdict_create` unchanged — subclasses attach role-specific
structured fields (e.g. `RemediationAgent` populates
`metadata.custom.proposed_action` / `target` so bench brief reads
structured fields without parsing free-form strings).

Per-agent subclasses (`triage.py`, `investigation.py`,
`communication.py`, `remediation.py`):

- **TriageAgent**: `role=TRIAGE`, `default_timeout=15`,
  `response_model=TriageResponse` (P3-E.2 structured call path).
  `build_prompt` uses `_build_service_context_prompt`, prunes
  topology to trigger service + 1 hop. `parse_response` accepts both
  `assigned_team` and `team_assignment` field names, clamps severity
  0-4. `_post_execute` hook: when any trigger verdict has tag
  `agent_model_update` AND `result.severity <= 2`, logs
  `autonomy_reduction_not_applied` (agent `triage`). Respond reduces
  nothing: the Arbiter route it used to POST to is retired and core
  serves no replacement (opensrm-5d71). RemediationAgent reports a
  model-recommended reduction the same way; `autonomy_reduced` stays
  False.
- **InvestigationAgent**: `role=INVESTIGATION`, `default_timeout=60`,
  `response_model=InvestigationResponse` (P3-E.2). Reads
  nthlayer-correlate correlation verdicts from verdict store via
  `trigger_verdict_ids`. Topology pruned to blast radius + 1 hop.
  `parse_response` accepts both `description` and `hypothesis` field
  names for hypotheses. The prompt renders `metadata["correlation_summary"]`
  and, from `open_from_snapshot`'s copies of the snapshot's
  `change_candidates` / `change_lookup`, a "Recent changes" section: one
  line per change (whitespace collapsed, summary cut to 200 chars, at
  most 20 shown), "change history unavailable" when the lookup failed
  (opensrm-l6qh.3). A hypothesis `change_candidate` that is not one of
  the listed ids becomes null with a warning, as rule 10 treats
  hallucinated actions. Mechanical threshold check clears
  `root_cause` when `root_cause_confidence < threshold` (config
  `root_cause_threshold`, default 0.7).
- **Manifest context in prompts** (`respond/agents/context_lines.py`,
  opensrm-tko8.5): `open_from_snapshot` copies the snapshot's `context`
  (opensrm-tko8.4) to `metadata["context"]`, and the triage and
  investigation prompts render it after the service context, one line per
  item (`- <title> (<service>): <ref>`, whitespace collapsed, title and
  service cut to 100 chars and ref to 500, a cut value ending in `…`, at most
  20 shown). A snapshot without usable context leaves both
  prompts byte-identical.
- **CommunicationAgent**: `role=COMMUNICATION`, `default_timeout=20`,
  `response_model=CommunicationResponse` (P3-E.2). Two-phase: Phase 1
  (remediation is None) drafts initial status update; Phase 2
  (remediation set) drafts resolution update. `parse_response`
  accepts both `updates` and `messages` arrays, synthesises flat
  update from `title` / `impact_description` / `current_status` /
  `summary` / `message` when no structured array. `_apply_result`
  appends Phase 2 updates (`.extend`) rather than replacing Phase 1.
- **RemediationAgent**: `role=REMEDIATION`, `default_timeout=30`,
  `response_model=RemediationResponse` (P3-E.2). Constructor accepts
  `safe_action_registry: SafeActionRegistry | None` (None in worker
  mode, deliberately: every proposal then waits for a person; approved
  actions run in the worker's `_settle_approvals`, opensrm-zcup). **Approval ratchet** —
  `registry.requires_approval=True` can never be downgraded by model.
  Rejects hallucinated actions (not in registry) →
  `proposed_action=None` + `requires_human_approval=True`.
  None-registry path (opensrm-saun.1.3): when registry is None,
  `parse_response` preserves `proposed_action` but forces
  `requires_human_approval=True` + logs warning. `_post_execute`
  guard (`self._registry is not None`) prevents AttributeError.
  `parse_response` accepts `proposed_action` / `recommended_action` /
  `action` and `target` / `target_service` field name aliases.
  `_build_metadata(result) -> {"custom": {"proposed_action":
  result.proposed_action, "target": result.target}}` (both keys
  always present — None disambiguates rejected/missing from absent).
  `_build_degraded_metadata() -> {"custom": {"proposed_action":
  None, "target": None}}` (explicit None so brief renders "manual
  intervention required" without inferring degradation from absence).
  Bead 1 (structured remediation emission): these 4 sites emit
  structured fields read by bench brief for `recommended_action` /
  `recommended_target`.

`notification_backends/slack_backend.py` — `SlackNotificationBackend`:
`send()` (DM) + `send_to_channel()` (channel post with `@here`).
Threading (opensrm-st4s.4): `_thread_anchors: dict[tuple[incident_id,
channel], str]` tracks first successful `message_ts` per
`(incident_id, channel)`. Subsequent sends pass stored ts as
`thread_ts`. DM thread key=`(incident_id, slack_id)`, channel thread
key=`(incident_id, channel)` — independent. `@here` suppressed on
thread replies (`include_at_here = thread_ts is None`, so re-paging
doesn't defeat threading). Failed first-send does not anchor (next
attempt restarts top-level). `_build_incident_blocks(payload, *,
include_at_here=False)` builds Block Kit. `SEVERITY_EMOJI` lookup
dict `{1→red, 2→orange, 3→yellow, 4→blue}`.

`oncall/runner.py` — `EscalationRunner`: `start_escalation` → fires
due steps immediately → background `_run_loop`. `_execute_step`
routes all `backend.send` / `send_to_channel` calls through
`_safe_send` wrapper (opensrm-st4s.4) which catches any uncaught
exception and converts to `NotificationResult(delivered=False,
error="<exc_type>: <msg>")` — belt-and-braces so a future backend bug
cannot kill the escalation step. `_safe_send(incident_id, channel,
recipient_name, send_fn, *args)`. `acknowledge()` cancels background
task. `slack_channel` step uses `backends["slack_dm"]` for
`send_to_channel` (channel name resolved from `_slack_channel`).

## `learn/` — LLM-powered retrospective + calibration + retention

`cli.py` — `nthlayer-learn` CLI: `accuracy` / `list` / `retrospective` /
`recommendations`. With `--core-url` the first three read core
(`core_reads.py`), where `serve` writes; without it they read a SQLite file
(`--db`) and say that `serve` does not write it. `recommendations --incident`
always reads core. An incident is found by the id of the incident, its case,
its snapshot, a breach in the snapshot or the retrospective
(`find_retrospective`). Only `add_dependency` can come of a stored
retrospective, since learn stores no SLO evaluations or classified root causes
in one [opensrm-8e06]. Logs go to stderr (`cli_output.log_to_stderr`), so stdout
holds only what the command prints. On a v2 manifest, `--apply-to` skips a
recommendation for `spec.slos` or `spec.deployment`, which v2 does not have,
and says what to do instead; it also skips a dependency common's v2 parser
would not load, whether the plan holds it or the manifest already does. A plan
made from core is named by the incident's snapshot, so its recommendation ids
and PR branch are the same whichever id was asked for. Imports re-pointed to
`nthlayer_common.verdicts.{serialise, sqlite_store, store}` (was
`nthlayer_learn.*`; silently broken until opensrm-jmy.2 RM.7 fallout
fix).

`retrospective.py` — Walks verdict lineage to produce post-incident
analysis. Imports re-pointed to `nthlayer_common.verdicts.{core,
models, store}` (was `nthlayer_learn.*`; silently broken until
opensrm-jmy.2 RM.7 fallout fix). `_compute_financial_impact`
(opensrm-jmy.1): refactored to call
`nthlayer_common.outcomes.compute_financial_impact` +
`estimate_decisions_in_window`. Metric path uses
`breach_counts_by_service[svc]` as `decisions_affected`
(`volume_source="metric"`); spec_estimate fallback prorates from
`estimated_daily_decisions` over incident window
(`volume_source="spec_estimate"`). `blast_radius` accepts both str
list and `[{"service": ...}]` dict list. Multi-service aggregation:
iterates blast_radius, accumulates per-service `FinancialImpact`,
returns aggregate dict `{estimated, currency, decisions_affected,
failure_mode, volume_source}` or None when no service has an
outcomes block. Duplicate manifests per service deduplicated by
`metadata.name`.

`_load_manifests_from_specs` (opensrm-jmy.21) returns
`LoadedManifests(manifests, parse_failures)` over both `*.yaml` and
`*.yml`, sorted. `manifests` feeds `declared_dependencies_by_service`
(`_extract_declared_dependencies`, opensrm-jmy.21) and
`_compute_financial_impact`; `parse_failures` reaches callers as
`retro.metadata.custom["manifest_parse_failures"]` — always present, 0
on a clean load — and as the CLI's "Manifest parse failures: N" line
(opensrm-oh27). A file that fails to load is counted only when
`_foreign_yaml_reason` finds evidence it was aiming at being a
manifest; foreign YAML sharing the directory is dropped with a
`manifest_file_ignored` debug log carrying the reason. Parse failures
log `manifest_parse_failed` with `spec_file` and `error`.
`LoadedManifests.suffix_collisions` (see "Directory scans" below) reaches
callers as `retro.metadata.custom["manifest_suffix_collisions"]`, a count,
always present, and as the CLI's "Manifest files not read: N" line; each
collision logs `manifest_suffix_collision` with `stem`, `kept` and
`dropped` [opensrm-j9wq].

### Directory scans [opensrm-j9wq]

Three places read manifests from a directory: learn's
`_load_manifests_from_specs`, observe's `spec_loader.load_specs` (the
`collect` and `verify` commands) and measure's
`adapters/prometheus.load_specs` (`evaluate-once`). The observe and measure
worker modules do not: they read manifests from core's API.

All three call nthlayer-common's `scan_manifest_files()`, never
`iter_manifest_files()`. When a directory holds `svc.yaml` and `svc.yml`,
common reads the `.yaml` and sets the other aside; nothing checks that the
two declare the same service, so the one set aside may be a service that is
then missing from the figures. `scan_manifest_files` returns each such pair
as a `SuffixCollision(stem, kept, dropped)`; `iter_manifest_files` raises a
`ManifestCollisionWarning` instead, which Python shows once per process for
a call site and which never reaches structlog. So each loader carries
`suffix_collisions: tuple[SuffixCollision, ...]` on its result beside
`parse_failures`, logs every collision on every scan (`spec_suffix_collision`
in observe, `manifest_suffix_collision` in learn, a stdlib warning in
measure's adapter), and the CLIs print one stderr line per file not read.
A collision is a caveat on the output, as a parse failure is, not an error:
the run continues on the kept file.

A CLI run therefore reports a collision twice, as it does a parse failure:
the loader's log line (for whoever collects logs) and the CLI's stderr line
(for whoever is reading the output). With no logging configured the first
is visible too, structlog's on stdout and stdlib's on stderr.

The scan does not look inside the files. If the kept `.yaml` fails to parse
and the `.yml` set aside is valid, the service is in neither: the run shows
one parse failure and one collision for the same name.

`recommendations.py` — NEW (opensrm-jmy.2): `SpecRecommendation` +
`Recommendation` dataclasses + `analyze_incident()` glue.
`Recommendation` fields: service / type / rationale / proposed_value
/ confidence(0.0) / path / current_value / financial_impact /
evidence([]). Attribute named `field` uses `import dataclasses` +
`dataclasses.field()` to avoid collision with `dataclasses.field`.
`SpecRecommendation.requires_human_review` hardcoded True (raises
ValueError if False per spec §2). Confidence bounded 0.0-1.0.
`to_yaml() -> {apiVersion: opensrm.io/v1, kind: SpecRecommendation,
...}` dropping empty optional fields.

Two heuristics:

- `tighten_slo`: judgment SLO breach gap >80% of error budget →
  mid-point blend between observed and target at confidence 0.7;
  skipped for classical SLOs and `target=100`.
- `add_deploy_gate`: change-shaped root causes `{deploy,
  model_deploy, config_change, model_regression}` → gate proposal at
  confidence 0.65, or operator-fill placeholder at 0.4.

Constants: `_TIGHTEN_SLO_GAP_FRACTION=0.80`, `_TIGHTEN_SLO_BLEND=0.5`.
Full `--apply-to` / `--pr` / spec patch generation deferred to
opensrm-jmy.6.

`worker.py` — P3-F.1 splits into two WorkerModule impls:

- `LearnOutcomeModule` (60s): examines each pending verdict at two
  ages, in two sweeps with a cursor each (`cursor`, `expiry_cursor` in
  `component_state`, opensrm-lpbi). The resolution sweep reads verdicts
  as they pass `--min-resolution-age-hours` (1h) and records an outcome
  a descendant already shows. The expiry sweep reads them again as they
  pass the expiry threshold: the lineage is re-read, a signal that
  arrived in between is recorded (late, at that age), and a verdict
  that still has none is expired, at most `--max-expiries-per-cycle`
  (100) in a cycle, and never more than the one page of 1000 a sweep
  reads. Each verdict examined costs one lineage read: a sweep
  that made any logs `lineage_reads`, in `outcome_expiry_sweep` or
  `outcome_resolution_sweep`, to read beside the runner's
  `cycle_complete` and its `duration_ms`.

  A sweep reads from its cursor to its age cutoff, oldest first, and
  moves the cursor to the end of the window it read, whether or not the
  window held a candidate. It asks `GET /verdicts` for `order=asc`
  (core 4.1.0, by `created_at` then `id`), at most 1000. A full page
  stops short of its last `created_at`: the verdicts sharing that instant
  are left to the next read, which starts a microsecond before it (core
  before 5.1.1 compared the text producers wrote, and `13:00:00.5+00:00`
  sorts below the bound `13:00:00.500000+00:00`). A full page all at one instant, or
  ending at or before the cursor, is not read
  (`outcome_page_unadvanceable`), and a core that does not echo the order
  (`order_not_applied`, older than 4.1.0) reads nothing (opensrm-6imd).
  If core does not answer a lineage read
  or a resolution (a transport failure or a 5xx), the sweep stops at
  that verdict and returns to it next cycle. A 4xx other than the 409
  below is core's answer for that verdict: it is logged and passed.

  Core holds the record of what is resolved. `POST
  /verdicts/{id}/outcome` creates an `out-<id>` child and never marks
  the original, but every core read (since core 4.2.0) returns the
  original with its outcome in effect, read from that child. So a
  verdict whose own outcome child exists reads as resolved on the page
  and is skipped: nothing is posted and no signal is emitted. One
  resolved after the page was read (an outcome, or an operator
  override) is skipped too: the lineage read finds a child naming it by
  `outcome_of`. A POST that still races it is answered 409 when the
  child is `out-<id>`, which means the same (opensrm-i0jq).

  An operator override (`POST /verdicts/{id}/override`) is a resolution
  too, and gets one `calibration_signal` with `observed_outcome`
  `overridden` and `resolution_path` `override` (opensrm-g6y4). Since
  core 4.2.0 the override is a child of type `outcome_resolution` that
  names the original by a `reverses` relation, and the original reads
  as overridden. A sweep that meets the child reads the original for its
  confidence and emits the signal; one that meets the original with
  `derived.reversed` true emits it from that read, which covers an
  override recorded after the child's window was passed and one a core
  before 4.2.0 made in place, once core 4.2.0 or later serves the read (an
  older core's reads carry no `derived` block, so they give no signal).
  Core stamps the child at the override's own
  time, so an override delivered later than `minimum_resolution_age_hours`
  falls behind the resolution cursor and is reached by the expiry sweep
  only: with `expiry_threshold_days` 0 it gets no signal. The assessment id is
  `cal-override-<verdict id>`, so core's 409 on a second POST means the
  signal was already sent. Core unavailable (a 5xx, a 429 or no answer) halts
  the sweep at that row; another 4xx is logged and passed. Learn posts
  no outcome for an overridden verdict: the override is its outcome.

  Resolution paths:
  1. lineage: downstream verdict references this one.
  2. calibration_sampling: ground-truth label exists.
  3. downstream_signal: external event attributed via `parent_ids`.
  4. score_outcome_divergence: confidence vs observed outcome.
  5. expiry: still pending at the expiry age (7d) → "expired", by the
     expiry sweep only. The cycles after an upgrade work through every
     older pending verdict, 100 per cycle.

  "Pending" is read as core reads it: a verdict with no `outcome` key, a
  null `outcome` or no `outcome.status` is pending (`_outcome_status`,
  opensrm-eel4). Measure's `quality_breach` and `autonomy_change` verdicts
  carry no `outcome`, and would otherwise never be resolved.
  `outcome_resolution` verdicts, which core also stores without one, are
  resolution records and are skipped.

  Emits `calibration_signal` assessment on resolution (NOT on expiry
  — absence of signal is not a quality signal). `calibration_signal`
  data: `{verdict_id, verdict_type, expressed_confidence,
  observed_outcome, calibration_delta, resolution_path,
  producer_system}`. Expiry threshold configurable via
  `workers.learn.expiry_threshold_days` (default 7).
- `LearnRetrospectiveModule` (30s): one retrospective per
  `correlation_snapshot`, written once the incident has run its course
  (opensrm-91pa). A snapshot new from the `ChangeFeed`, and with no
  retrospective in core naming it yet, is held in `_pending`. The
  feed's position and the pending set are in `get_state`, and a restart goes
  on from them. A process that starts with no state reads core's newest page
  of snapshots again. No snapshot gets a second
  retrospective: its id is always `retro-<snapshot id>`
  (`retrospective_id`), core refuses a duplicate id with 409, and the
  module treats that as done. Reading core's newest page of
  retrospectives first only saves the work of re-reading a finished
  snapshot's chain. A start with no state can lose only a pending
  snapshot that has fallen off the snapshot page.
  Each cycle, for each pending snapshot:
  - `fetch_incident_chain(client, snapshot)` reads the chain BY
    LINEAGE: the snapshot's trigger verdicts (`data.parent_ids`) plus
    every descendant of the snapshot id. Respond's first verdict names
    the snapshot id in `parent_ids` and each later one chains to the
    one before, and core's `/verdicts/{id}/descendants` answers for any
    ancestor id. It is the one place that knows how an incident's
    verdicts are found. `outcome_resolution` children are not
    decisions and stay out of the chain; a decision is in
    `resolved_ids` when core's read of it names an outcome in effect
    (`derived.outcome_in_effect_id`, opensrm-i0jq). A failed read gives
    no chain (retry next cycle), never half of one.
  - `has_open_case(client, ids, service)`: whether core holds an
    unresolved case, for the service respond files the incident under
    (`incident_service`), whose `underlying_verdict` is in the chain
    (respond anchors a case on a trigger). It asks for `state=open`, every
    unresolved case in one read (core 5.8.0), then for `pending` and
    `leased`, because an older core answers `open` with an empty list. On
    such a core a case that changes hands between the two reads can still be
    missed (opensrm-si0p1). A failed read, an answer that is no list, or a
    full page (1000) of that service's open cases, is "cannot tell".
  - `retrospective_closure(...)` decides: `max_age` once the snapshot
    is `--retrospective-max-age-hours` old (default 24), whatever the
    incident's state; `quiet` once no open case anchors on the chain
    and nothing has joined it for `--retrospective-quiet-minutes`
    (default 10). The quiet clock runs from core's timestamps (the
    newest decision, or the snapshot when that is newer), so a restart
    does not reset it.
  A failed submission leaves the snapshot pending. So does a chain
  that cannot be read: a retrospective is never written from half a
  chain, and one that is still unreadable at twice the maximum age is
  given up (`retrospective_abandoned`). A snapshot that raises is treated the
  same (`retrospective_failed`), and the others go on [opensrm-gvuvo]; a
  dropped connection to core gives up none. Known limit: if respond does not
  act within the quiet period, no case exists yet to hold the
  incident open, and it closes as `quiet` with its triggers alone.
  Retrospective data:
  `{correlation_snapshot_id, closed_by, duration_minutes,
  decisions_affected, verdict_count, root_cause, blast_radius,
  timeline[:20], recommendations, outcome_coverage{resolved, pending,
  total}}`. Each recommendation has a `type` and a `detail`: `slo_gate` (an
  SLO was breached), `threshold_gate` (a judgment threshold was),
  `dependency_review` (more than 3 services affected), `change_control` (more
  than 5 verdicts). `closed_by` is `quiet` or `max_age`; a `max_age`
  retrospective may describe an open incident. `outcome_coverage`
  counts a decision as resolved when core's read of it names an outcome
  in effect (`derived.outcome_in_effect_id`), whatever that outcome is.
  Learn reads core's derived outcome throughout, so it needs nthlayer-core
  4.2.0 or later: against an older core, no decision reads as resolved.

Both assessment kinds (`retrospective`, `calibration_signal`) added
to `ASSESSMENT_KINDS` in `nthlayer_common/cloudevents.py` [P3-F.1].

## YAML data contracts

```
src/nthlayer_workers/prompts/   # YAML prompt data-contract files
                     # (package data: shipped in the wheel, located
                     # by nthlayer_workers/data.py, opensrm-tpxk)
                     # (name/version/system/response_schema; no logic
                     # in YAML — schema defined once, used in prompt
                     # loader and parser)
  triage.yaml        # severity 0-4, blast_radius[], affected_slos[],
                     # assigned_team, confidence
  communication.yaml
  investigation.yaml
  remediation.yaml
  reasoning.yaml
  snapshot.yaml
  evaluator.yaml     # ModelEvaluator prompt (P3-C.3): dimensions,
                     # agent_name, task_id, output_content. Loaded via
                     # load_prompt(PROMPTS_DIR / "evaluator.yaml").

src/nthlayer_workers/registry/
  safe-actions.yaml  # Safe action policy: 5 actions each with risk /
                     # requires_approval / cooldown_seconds /
                     # target_type / applicable_to / not_applicable_to /
                     # blast_radius / estimated_recovery / binding:
                     #   rollback (high, requires_approval, stub:
                     #     nothing supplies previous_revision, so its
                     #     webhook was removed, opensrm-7vt9)
                     #   scale_up (low, no approval, stub, not
                     #     applicable to ai-gate — AI gate failures are
                     #     judgment quality issues not capacity)
                     #   disable_feature_flag (medium, requires_approval,
                     #     stub)
                     #   reduce_autonomy (low, no approval,
                     #     target_type=agent, ai-gate only, stub —
                     #     autonomy ratchet is one-way safe)
                     #   pause_pipeline (medium, requires_approval, stub)
                     # Enforcement logic (novel action rejection,
                     # approval ratchet, applicability checks) stays in
                     # Python — this file is policy only.
```

## Tests

Test layout broadly mirrors `src/` per-module:

```
tests/
  test_runner.py                 # ModuleRunner tests
  test_core_identity.py          # opensrm-u9wc startup /whoami check
  test_runner_tasks.py           # a task per module, heartbeat task [opensrm-xko6]
  test_change_feed.py            # ChangeFeed over a fake core 5.7.0 (core_feed.py)
  test_runner_shutdown.py        # SIGTERM drain / final-save bounds [opensrm-c07l]
  test_workflow_actions.py       # opensrm-j31lx: outside actions pinned to a
                                 # commit, no workflow merges, and the jobs
                                 # that may write or read a secret
  test_propose_lock.py           # opensrm-5bnjc: scripts/propose_lock.py over
                                 # local git remotes, and lock-refresh.yml
  release-smoke/                 # Walks every module via pkgutil,
                                 # asserts every __all__ resolves;
                                 # pins the resolved nthlayer-common
                                 # major (EXPECTED_MAJORS)
  observe/
    test_observe_worker.py       # All three modules + helpers
    test_cli_notes.py            # opensrm-dhd5: what replaced each command
    test_gate_adapter.py
    test_slo_collector.py
    test_store.py
    test_assessment.py
    test_decision_records.py
    test_cli_decision_records.py
    test_explanation.py          # 22 tests inc. drift causes + cold-start
  scenarios/synthetic/           # 12 respond scenario YAML fixtures
  measure/
    test_evaluator.py            # P3-C.3 ModelEvaluator
    test_measure_worker.py       # Severity-based autonomy ratchet etc.
  correlate/
    scenarios/synthetic/         # 5 correlate scenarios (co-located
                                 # to avoid filename collision with
                                 # respond's set)
    test_session.py
    test_correlate_worker.py     # incl. snapshot change fields, breaches, serve flags
    test_breaches.py             # opensrm-pf17.1 breach entries
    test_timestamps.py           # opensrm-c6sf parse_aware + mixed-form cursor
    test_poll_cursor.py          # what the session module reads, keeps over a restart, sends
    test_timestamp_sites.py      # opensrm-o7kk temporal, dedup, window restore
    test_text_order_sites.py     # opensrm-ma17 summary samples, first/last seen
    test_store_instants.py       # opensrm-ffpk store ts_utc windows + migration
    test_change_lookup.py        # opensrm-l6qh.3 change lookup + status
    test_context.py              # opensrm-tko8.4 snapshot context rules
    test_correlation_changes.py  # rank_change_candidates (signed, skew)
    test_topology_module.py
    test_contract_module.py
    test_summary.py              # P3-D.3 NL summary
    test_snapshot_model.py       # opensrm-saun.1.2.1 Assessment
                                 # emission
    test_correlate_command.py
    test_reasoning.py
  respond/
    test_agent_base.py
    test_remediation.py
    test_config.py
    test_coordinator.py
    test_respond_worker.py       # P3-E.1
    test_respond_feed.py         # opensrm-iibu incidents and wake-ups from the feed
    test_service_context.py      # opensrm-pf17.1 breach -> agent prompts
    test_manifest_context.py     # opensrm-tko8.5 snapshot context -> agent prompts
    test_respond_worker_integration.py  # End-to-end milestone
    test_runner.py               # EscalationRunner
    test_schedule.py             # resolve_oncall (st4s.5)
  learn/
    test_learn_worker.py         # Both LearnOutcomeModule +
                                 # LearnRetrospectiveModule
    test_outcome_absent_key.py   # opensrm-eel4: real measure verdicts
                                 # (no outcome key) through learn
    test_cli_core.py             # opensrm-8e06: the learn commands over a
                                 #   real HTTP fake of core (http_core.py)
    test_add_dependency_v2.py    # opensrm-tct0: what --apply-to writes to v2
    test_recommendations.py      # 22 tests, opensrm-jmy.2
    test_retrospective_financial.py  # 10 tests, opensrm-jmy.1
```

(Full per-test inventory is in the test files themselves — running
`pytest --collect-only` is faster than maintaining a static list.)

## Runtime dependencies

- `nthlayer-common` (range in `pyproject.toml`; editable local, path
  `../nthlayer-common`) — shared utilities, verdict model, decision
  records, LLM wrapper, CoreAPIClient.
- `httpx>=0.27` — HTTP client.
- `pyyaml>=6.0` — YAML parsing.
- `structlog>=24.1.0` — structured logging.
- `scipy>=1.11`, `numpy>=1.24` — statistical analysis
  (measure / correlate).

Dev: `pytest>=8.2`, `pytest-asyncio>=0.23`
(`asyncio_mode = "auto"`), `respx>=0.21` (HTTP mocking), `ruff>=0.8`.

`pyproject.toml` is authoritative.
