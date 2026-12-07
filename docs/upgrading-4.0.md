# Upgrading to nthlayer-workers 4.0

4.0.0 brings the telemetry workers emits into line with OpenSRM Addendum A1
(opensrm-ju8r). It is a major release because every OTel event the measure
module emits is renamed, and their attribute keys change. Dashboards, alerts
or trace queries keyed on the old names stop matching. Nothing in the
NthLayer ecosystem reads them; the change is visible only to your own
observability setup.

A1 §4.0 bars `gen_ai.*` names for anything OpenSRM or NthLayer defines. The
measure module's scores are grader evaluations, so they now use the upstream
OpenTelemetry grader event, `gen_ai.evaluation.result` (A1 §4.4). Its other
events become `nthlayer.*` implementation events.

In 4.0 the events were span events on the current span. Nothing in workers
made a span recording, so none of them was ever exported. From 4.1 they are
OTel log records, as A1 §4.0 describes (opensrm-quqo): each record's
`event_name` is the event name, its attributes are the keys below, and its
Timestamp is when the event happened. The `nthlayer.llm.call` events the
respond agents and correlate's summary emit start exporting the same way. A
deployment that ran its own recording TracerProvider and read these as span
events must read them as logs instead.

To export them, set an OTLP endpoint (`OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` or
`OTEL_EXPORTER_OTLP_ENDPOINT`). The exporter is gRPC only, so point it at a
collector's gRPC port (4317, not 4318); `OTEL_EXPORTER_OTLP_PROTOCOL` is not
read. Every workers CLI calls nthlayer-common's `init_telemetry` at
startup. All of them report `service.name` `nthlayer-workers`; set
`OTEL_SERVICE_NAME` per process to tell them apart. The SDK and gRPC exporter
(`nthlayer-common[otel]`, which pulls in grpcio and protobuf) are now
installed with workers. Query the events as logs, not spans. A one-shot CLI
command flushes its events as it exits, and with the collector unreachable it
waits up to `OTEL_EXPORTER_OTLP_TIMEOUT` (10s by default) to do so; set it
lower where that matters, e.g. in scripts.

## 4.2: every classical SLO is evaluated from its error budget

From 4.2 (opensrm-zo0o, ruling Z1) `nthlayer-measure` evaluates every
classical SLO from `slo:error_budget_remaining:ratio{service, slo}`, the
series nthlayer-generate writes, and breaches when it goes negative. Before,
only availability SLOs read it; a latency SLO named `latency` compared a
percentile in seconds with its target, and every other classical SLO read
`slo:<name>:ratio`, which nothing wrote for error_rate, throughput, freshness,
lag or custom, so they were never evaluated.

**Deploy nthlayer-generate 4.1.0's recording rules first.** Earlier
generate releases write a budget for availability SLOs only, so with them a
latency or error_rate SLO now reads no data and is not evaluated, where
workers 4.1 evaluated a latency SLO from its percentile. Budgets also read low for their
first window after the rules are deployed, as generate's upgrade note
explains.

Throughput, freshness, lag and custom SLOs have no budget (D5,
opensrm-vcxm), so measure no longer queries anything for them: `evaluate-once`
lists each as `NOT EVALUABLE (no_data_source)`, writes no verdict for it, and
counts them in its closing summary. A request-ratio SLO whose budget series
is missing is logged as a warning (`No error budget value for <service>/<slo>;
not evaluated`) and skipped. That is expected when generate's guard skipped
its budget (generate's README lists when); otherwise generate 4.1.0's rules
are not deployed.

Two other readers of the budget change with it:

- **correlate** reports the service's worst budget with
  `bottomk(1, ...)` rather than `min(...)`, and its `error_budget_exhausted`
  event payload gains `slo`, naming the overspent SLO.
- **drift** (worker mode) analyses only SLOs Prometheus holds a budget series
  for. Judgment SLOs and budget-less classical SLOs no longer log
  `drift_analysis_failed` every cycle; if the lookup itself fails, it logs
  `drift_budget_discovery_failed` once per service and skips that service for
  the cycle.

The `latency_seconds` query kind, its duration-unit table and
`SLODefinition.unit` in `measure/adapters/prometheus.py` are removed.

## 4.3: `evaluate-once` reads reversal rate from the A1 series

`nthlayer-measure evaluate-once` computes a `reversal_rate` judgment SLO from
`nthlayer_reversals_total` over `nthlayer_decisions_total`, the names OpenSRM
Addendum A1 §4.5 gives these counters. It read `gen_ai_overrides_total` over
`gen_ai_decisions_total` before, and there is no fallback to those names.

**Export the `nthlayer_*` counters before upgrading**, each with a `service`
label equal to the manifest's `metadata.name`. If only the `gen_ai_*`
counters exist, a `reversal_rate` SLO returns no value and gets no verdict.
`evaluate-once` now lists every queried SLO that returned nothing as
`NO DATA`, judgment SLOs included, and counts them in its closing summary;
before, only classical SLOs with a missing error budget were listed.

`NO DATA` on a `reversal_rate` SLO has a second, harmless cause: a service
that has counted decisions but no reversal yet. Prometheus has no
`nthlayer_reversals_total` series for it until the first reversal, so the
rate is empty, not zero. That was already so under the old names; it is
only visible now.

Not changed: the worker (`nthlayer-workers serve`) evaluates the query
written in the manifest, so it reads whatever series that query names. The
`high_confidence_failure` query still reads the `gen_ai_*` counters; A1
redefines that rate over outcomes, and it moves in a later release.

## 4.3: one quantity is named reversal rate

OpenSRM Addendum A1's reversals over all decisions
(`nthlayer_reversals_total / nthlayer_decisions_total`) is the only figure
NthLayer calls a reversal rate. Every other figure of that name in
nthlayer-workers is renamed or removed in this release, with no alias: the
old names stop working.

| Where | Old name | Now |
|---|---|---|
| respond `/metrics` | gauge `nthlayer_verdict_reversal_rate` | removed; it was `1 - nthlayer_verdict_accuracy` |
| `nthlayer-measure calibrate --agent`, JSON | `reversal_rate` | `evaluation_override_rate` |
| `nthlayer-measure calibrate --agent`, JSON | `reversal_rate_target`, `reversal_rate_compliant` | removed |
| event `nthlayer.calibration.report` | attribute `reversal_rate` | `evaluation_override_rate` |
| event `nthlayer.calibration.report` | attribute `reversal_rate_compliant` | removed |
| `nthlayer-measure status`, JSON | `reversal_rate` | `evaluation_override_rate` |
| measure config (`measure.yaml`) | `detection.max_reversal_rate` | `detection.max_evaluation_override_rate` |
| measure config (`measure.yaml`) | `agents[].manifest` | removed |
| degradation alert | `metric_name` `reversal_rate` | `evaluation_override_rate` |

Python names, for code that imports nthlayer-workers:

| Old | Now |
|---|---|
| `TrendWindow.reversal_rate` | `TrendWindow.evaluation_override_rate` |
| `SLOThresholds.max_reversal_rate`, `DetectionConfig.max_reversal_rate` | `max_evaluation_override_rate` on both |
| `JudgmentSLOReport.reversal_rate` | `JudgmentSLOReport.evaluation_override_rate` |
| `JudgmentSLOReport.reversal_rate_target`, `.reversal_rate_compliant` | removed |
| `JudgmentSLOChecker(store, slo=...)` | `JudgmentSLOChecker(store, quality_threshold=...)` |
| `emit_calibration_report_event(reversal_rate=..., compliant=...)` | `evaluation_override_rate=...`; `compliant` removed |
| module `nthlayer_workers.measure.manifest` (`JudgmentSLO`, `load_manifest`) | removed |
| `AgentConfig.manifest` | removed |
| `VerdictChainEvidence.downstream_reversal_rate` | `downstream_overridden_ratio` |

What to do:

- **Dashboards and alerts** that read `nthlayer_verdict_reversal_rate` show
  no data after the upgrade, without an error. Use
  `1 - nthlayer_verdict_accuracy` for the same number, or the A1 counters
  for the reversal rate.
- **`measure.yaml`**: rename `detection.max_reversal_rate`, and delete
  `agents[].manifest`. A config that still has either key is refused at
  load, with an error that names the key.
- **Anything that reads the calibrate or status JSON, or the
  `nthlayer.calibration.report` event**: read `evaluation_override_rate`.

`evaluation_override_rate` is overridden evaluations over all evaluations
in the window, counted from the measure score store. It is not
`override_rate` in `calibrate --verdict`, which is overridden verdicts over
resolved verdicts.

`calibrate --agent` no longer reads the agent's manifest and no longer says
whether a reversal-rate SLO is met: it compared the manifest's ceiling for
one quantity against a different one. The reversal-rate SLO is evaluated
from the A1 counters, by the measure module and by `evaluate-once`.

Not changed: the `reversal_rate` judgment SLO type, the manifest keys that
declare it, and the SLO's name in verdicts and alerts.

## 4.6: outcome sweeps read oldest first, with nthlayer-core 4.1.0

learn.outcome's two sweeps (resolution and expiry) now ask core for
verdicts oldest first, `GET /verdicts?order=asc`, instead of reading
newest-first pages and narrowing a full one by halving (opensrm-6imd).

- **Upgrade core to 4.1.0 first.** Core 4.0.x ignores `order` and serves
  newest first. nthlayer-common 5.16.0 sees that core did not echo
  `X-Verdict-Order` and refuses the page, so against an older core both
  sweeps read nothing: no outcome is resolved or expired, and each cycle
  logs `outcome_query_failed` at warning with `error: order_not_applied`.
  The cursors stay where they are, and the sweeps resume where they left
  off once core is upgraded.
- A full page whose verdicts cannot move the cursor (every one at the
  same `created_at`, the last with no readable time, or ending within a
  microsecond of the cursor) logs `outcome_page_unadvanceable` at error
  every cycle, and the sweep stays put rather than skipping verdicts.
  Short of an unreadable time, that takes 1000 verdicts within a
  microsecond or two.
- Requires nthlayer-common 5.16.0.

## 4.6: judgment thresholds read the `nthlayer_*` series

The threshold sampler reads three series by the names OpenSRM Addendum A1
§4.5 gives them, and no longer by their `gen_ai_*` names (opensrm-7pv8). A1
rule N1 reserves `gen_ai_` for upstream GenAI conventions; a series OpenSRM
defines uses `nthlayer_`.

| Threshold bound | Before | Now |
|---|---|---|
| `calibration.maximum_expected_calibration_error` | `gen_ai_calibration_ece` | `nthlayer_calibration_ece` |
| `calibration.maximum_brier_score` | `gen_ai_calibration_brier` | `nthlayer_calibration_brier` |
| `feedback_latency.maximum_p50` / `maximum_p90` | `gen_ai_feedback_latency_seconds` | `nthlayer_feedback_latency_seconds` |

Kinds, labels, quantiles and windows are unchanged: the calibration gauges
still carry `service`, `bins` and `window`, and feedback latency is still a
histogram read through its `_bucket` series over 30 days.

- **Export the new names.** There is no fallback. A series still exported
  as `gen_ai_*` is read as no data: the bound is not evaluable (`no_data`),
  so it can neither breach nor recover, and never reaches the autonomy
  ratchet. Nothing errors.
- **Check the cut-over.** For each service with a judgment threshold,
  query `nthlayer_calibration_ece{service="<svc>"}` (and
  `nthlayer_feedback_latency_seconds_bucket{service="<svc>"}` for a
  latency bound) in Prometheus and confirm it returns a series. A missed
  rename shows as a `no_data` sample whose reason reads
  `no nthlayer_calibration_ece series with …` (or
  `no nthlayer_feedback_latency_seconds_bucket series with …`).
- **Earlier releases are affected too.** The names come from
  nthlayer-common's `THRESHOLD_SERIES`, which changed in common 5.15.0.
  Workers 4.4 and 4.5 accept any common below 6, so a fresh install of
  either resolves 5.15.0 or later and reads the new names. To keep reading
  the old names on 4.4 or 4.5, pin `nthlayer-common<5.15`.
- This release declares `nthlayer-common>=5.15.0`, so the names follow
  from the workers version alone; it cannot read the old names.
- nthlayer-generate 5.0.0's judgment recording rules use the same names
  (nthlayer-common's `docs/upgrading-5.15.md`).

## 4.5: worker state survives a restart, with nthlayer-core 4.0.13

Every worker module saves its state to core after each cycle and restores it
at startup. Core up to 4.0.12 kept only three keys of what a module sent
(`last_cursor`, `hysteresis_state`, `dedup_cache`), none of which any module
writes, and answered 200: no module restored anything after a restart, and
nothing said so (opensrm-youu). Measure's autonomy levels, respond's open
incidents, correlate's windows and every module's cursor started afresh.

- **Upgrade core to 4.0.13** for state to survive. It stores the whole state.
  With an older core this release behaves as before, except that the logs now
  show it (below).
- `state_restored` carries `keys`, the keys the module's saved state holds,
  and `had_state` is true only when there are any. Against core 4.0.12 or
  earlier every module logs `had_state: false`.
- A save core answers with an error now logs `state_persist_failed` (after a
  cycle) or `shutdown_persist_failed` (at shutdown) at warning, with
  `status_code`, `error` and `detail`. Core 4.0.13 refuses with 422 a state it
  could not return as sent, for example one nested more than 512 levels. A
  `status_code` of 0 means core never answered. The module keeps running; its
  next cycle saves again.
- **Upgrade core first.** Workers restarted afterwards restore state at
  once: the running workers' next save, after a cycle or the one every
  worker makes at shutdown, already reaches core 4.0.13 and is kept,
  whichever workers release makes it. Upgrade workers first and they
  restore state from the first restart after core is upgraded. State saved
  while core was 4.0.12 or earlier is lost either way: it was never kept.

## 4.5: the autonomy ratchet is an operator setting

Which breaches reduce a service's autonomy, and by how much, can now be set
(opensrm-3g06). With nothing set, measure behaves as before.

All are read once at startup: restart the worker to change them.

| Variable | Default | Meaning |
|---|---|---|
| `MEASURE_SLO_AUTONOMY` | on (`off`/`false`/`no`/`0` disable) | Judgment SLO breaches feed the autonomy ratchet. |
| `MEASURE_THRESHOLD_AUTONOMY` | off (`1`/`true`/`yes`/`on` enable) | Judgment threshold breaches feed it (unchanged, from 3.0). |
| `MEASURE_AUTONOMY_LOW` | `1` | Reaction to one open breach of severity low. |
| `MEASURE_AUTONOMY_HIGH` | `2` | Reaction to one open breach of severity high. Every threshold breach is high. |
| `MEASURE_AUTONOMY_CRITICAL` | `observer` | Reaction to one open breach of severity critical. |
| `MEASURE_AUTONOMY_MULTIPLE` | `advisor` | Reaction when a service has several breaches open and none is critical. |
| `MEASURE_AUTONOMY_MULTIPLE_CRITICAL` | `observer` | The same, when one of them is critical. |

- **A reaction is a number or a level.** `0` to `4` is how many levels to
  drop down the ladder `fully_autonomous` → `autonomous` →
  `limited_autonomous` → `advisor` → `observer`. `autonomous`, `limited_autonomous`, `advisor` or `observer`
  is the level to drop to; a service already at or below it stays where it
  is. Anything else is logged as `measure_env_invalid` and the default is
  used.
- **`0` switches one reaction off.** The breach is still reported
  (`quality_breach`) and still counts as an open breach if another opens
  beside it, but it sends no `autonomy_change`.
- **The reactions are independent.** Nothing makes `MULTIPLE` at least as
  strong as `HIGH`: set them together.
- **`MEASURE_SLO_AUTONOMY` warns about a value it does not know.** `on`,
  `true`, `yes` and `1` are on; `off`, `false`, `no` and `0` are off; unset
  or blank is on. Anything else is logged as `measure_env_invalid` and the
  signal stays on, so a mistyped "off" is visible in the log and not taken
  for one.
- **With `MEASURE_SLO_AUTONOMY` off**, SLO breaches are reported and open
  cases as before, and do not count in governance, not even beside a
  threshold breach. With both signals off the ratchet never moves.
- **Turning a signal on does not apply the ratchet to breaches already
  open.** An SLO breach that opened while its signal was off stays out of
  governance until it recovers; its next breach counts. A breach governed
  before the signal went off counts again once it is back on, without a
  second `autonomy_change`. Threshold breaches have behaved this way since
  3.0.
- **The ratchet is still one-way.** No setting raises autonomy, and recovery
  does not restore it. A recovered SLO that breaches again reduces again.
- The settings are for the whole deployment. There is no per-service
  override, and the severity boundaries (200% and 500% of the error budget)
  are not settings (opensrm-376a).

## 4.4: respond resolves the case of a resolved incident

Respond opens a case in core for each incident and used to leave it open
for good. It now resolves the case when the incident reaches `RESOLVED`,
naming the incident's last verdict as the resolution.

- Cases of incidents that end `ESCALATED` or `FAILED`, or that are
  `AWAITING_APPROVAL`, stay open: those need a person.
- An open case in core now means an incident still needs attention. The
  pending queue no longer fills with incidents respond has finished.
- A case an operator resolved first is left as they resolved it.
- A case an operator holds a lease on is resolved all the same when its
  incident resolves, and core drops the lease.

## 4.4: observe reads error budgets from generate's recording rules

`observe.collect` and `nthlayer-observe collect` no longer evaluate an SLO's
own query. They read `slo:error_budget_remaining:ratio{service, slo}`, the
series nthlayer-generate's recording rules write, as measure has since
4.2. Availability, latency and error-rate SLOs are read this way.

Before, every SLO's own query was read as a good ratio, which is right for
an availability ratio and wrong for anything else: a latency SLO whose
query is a p95 of 0.2 s was reported as an SLI of 20% with its budget
`EXHAUSTED`, and a custom SLO answering 97 (a percentage) as 9700% and
`HEALTHY`. A deploy gate that was `BLOCKED` by such a reading clears on
the first collection after the upgrade.

**Load the recording rules from nthlayer-generate 4.1.0 or later into
Prometheus before upgrading.** There is no fallback to the manifest's query:

- Until the rules are loaded, every classical SLO reads `NO_DATA` with the
  error `no error budget series`, and the deploy gate returns `WARNING`
  ("No budget data for N SLOs").
- There is no backfill. The rules compute each budget over the SLO's window
  from the samples Prometheus has, so for the first window after the rules
  load, the gate acts on a budget that covers only the time since they were
  deployed.

What else changes:

- **Judgment SLOs** (reversal rate and the like) are no longer read by
  observe: they get `NO_DATA` with `not_evaluable: judgment SLOs are
  evaluated by measure`. Measure evaluates them, from the A1 counters.
  Correlate therefore gets no breach event from observe for a judgment
  SLO; it still gets measure's `quality_breach` verdict.
- **A good/total pair no longer makes an SLO readable.** Throughput,
  freshness, custom and unrecognised kinds are `NO_DATA` `not_evaluable`
  whatever queries they carry, because generate writes them no budget.
- **The objective on a reading is the one the budget was computed
  against**, the `objective` label of the series, not the manifest's
  target. They differ while a changed manifest waits for its rules to be
  regenerated; observe then logs `slo_objective_differs_from_manifest` once
  per service and SLO. `total_budget_minutes`, `burned_minutes` and
  `current_sli` follow the series' objective.
- **The numbers change for availability SLOs.** `percent_consumed` was a
  5-minute error ratio scaled to the whole window; it is now the share of
  the budget used over the window. `current_sli` is the good ratio over the
  window, not over the last 5 minutes.
- **An SLO with no `slo_type`** is no longer assumed to be availability. It
  gets `NO_DATA` with `not_evaluable: no slo_type`, and observe logs
  `slo_without_type_not_evaluated` once per service and SLO.
- **A budget with no requests behind it** (the rule's value is not a
  number) reads `NO_DATA` with `error budget is not a finite number`.
- **The deploy gate warns when it has no budget to judge.** When a service
  has readings and none carries a budget, the gate returned `APPROVED`
  with 100% remaining; it now returns `WARNING`, and `budget_remaining_pct`
  is `null` in the `gate` and `check-deploy` output and in the
  `deploy_gate` assessment. A service with no readings at all is still
  approved by default.

## 4.4: retrospectives are written when the incident is over

`learn.retrospective` wrote a retrospective the moment a correlation
snapshot appeared, from the verdicts on the service inside the snapshot's
window. Respond acts after that window closes, so the retrospective never
contained anything respond did.

Now:

- **The chain is found by lineage**: the snapshot's trigger verdicts, plus
  every verdict that descends from the snapshot. That includes respond's
  triage, investigation, communication and remediation verdicts, and
  excludes other incidents on the same service.
- **The retrospective waits for the incident.** It is written once nothing
  has joined the chain for `--retrospective-quiet-minutes` (default 10) and
  no unresolved case in core is anchored on the chain. An incident whose
  case is still open waits for the case to be resolved.
- **It is written at `--retrospective-max-age-hours` (default 24)
  regardless**, so an incident that is never resolved still gets one.
- **`closed_by`** on the retrospective says which: `quiet` or `max_age`. A
  `max_age` retrospective may describe an incident that is still open.
- **`outcome_coverage`** counts a decision as resolved when core holds an
  outcome for it. It read the decision's own `outcome` field before, which
  core does not update when an outcome is resolved.

Two limits to know about:

- If respond does not act on a snapshot within the quiet period (it is
  stopped, or far behind), there is no case yet to hold the incident open,
  and its retrospective is written as `quiet` with the trigger verdicts
  alone.
- After a workers restart, learn reads core's newest 100 snapshots again.
  None gets a second retrospective: a retrospective's id is now
  `retro-<snapshot id>`, and core refuses a duplicate. A snapshot still
  waiting for its retrospective that is older than those 100 is not picked
  up again.

What to expect: a retrospective now arrives at least the quiet period after
the last verdict, and for an incident with a case, not before the case is
resolved or 24 hours pass. Anything that waits for a retrospective right
after a snapshot needs to allow for that, or lower the two flags.

## Breaking changes

### `gen_ai.decision.evaluated` → per-dimension grader events + a summary

One event per evaluation becomes one `gen_ai.evaluation.result` per scored
dimension, plus one `nthlayer.evaluation.completed` per evaluation.

| Old (`gen_ai.decision.evaluated`) | New |
|---|---|
| one event per evaluation | one `gen_ai.evaluation.result` per dimension |
| — | `gen_ai.evaluation.name` = the dimension |
| — | `gen_ai.evaluation.score.value` = its score |
| — | `nthlayer.evaluator.kind` = `implementation` |
| `task_id` | `nthlayer.decision.id` (omitted when empty) |
| `agent_name` | `gen_ai.agent.name` |
| `eval_id` | `nthlayer.evaluation.id` |
| `evaluator_model` | `nthlayer.evaluator.model` |
| `confidence` | `nthlayer.evaluator.confidence` |
| `dimension_count` | `nthlayer.evaluation.dimension_count` (summary event) |
| `cost_usd` | `nthlayer.evaluation.cost_usd` (summary event) |
| `alert_count` | `nthlayer.evaluation.alert_count` (summary event) |
| — | `nthlayer.evaluation.auto_approved` (summary event) |

Per-evaluation facts are on the summary event only, so cost is no longer
repeated, and summed, once per dimension. An **auto-approved** output emits
the summary and no grader events: no evaluator ran, so its configured scores
are nobody's opinion (A1 §3).

### `gen_ai.override.applied` → a human grader event

A human's corrected dimension score is a `gen_ai.evaluation.result` with
`nthlayer.evaluator.kind` = `human` (A1 §4.4).

| Old (`gen_ai.override.applied`) | New (`gen_ai.evaluation.result`) |
|---|---|
| `dimension` | `gen_ai.evaluation.name` |
| `corrected_score` | `gen_ai.evaluation.score.value` |
| `original_score` | `nthlayer.evaluation.original_score` |
| `corrector` | `nthlayer.evaluator.actor` |
| `eval_id` | `nthlayer.evaluation.id` |
| — | `nthlayer.decision.id` (the evaluated task) |

### Renamed, attributes unchanged

| Old | New |
|---|---|
| `gen_ai.calibration.report` | `nthlayer.calibration.report` |
| `gen_ai.agent.state.changed` | `nthlayer.autonomy.changed` |

### `gen_ai.provider.name` on LLM-call events

Workers used to report `unknown` whenever a model string had no
`provider/` prefix, and always on correlate's summary-failure path. It now
derives the provider: an explicit prefix wins, `claude*` is `anthropic`, and
`gpt*`, `o1*` and `o3*` are `openai`. Anything else is still `unknown`. A
correlate failure with no model configured now reports nthlayer-common's
default model rather than `default`.
