# nthlayer-workers

**Tier 2 of the [NthLayer](https://github.com/rsionnach/nthlayer) ecosystem.** Consolidated runtime process containing five worker modules: **observe**, **measure**, **correlate**, **respond**, **learn**. Communicates with [`nthlayer-core`](https://github.com/rsionnach/nthlayer-core) (Tier 1) exclusively via HTTP API — never accesses the SQLite store directly.

```bash
pip install nthlayer-workers
nthlayer-workers serve --core-url http://localhost:8000
```

## What it is

A single Python process running five cooperating modules behind a `ModuleRunner`. Each module has its own cycle interval, persists state to core's `component_state` for crash recovery, and submits verdicts and assessments to core via [`CoreAPIClient`](https://github.com/rsionnach/nthlayer-common). Worker failure is degradation, not outage.

- **Apache 2.0** licensed.
- **No direct DB access.** Everything goes through the core HTTP API.
- **Each module runs in one process at a time.** A process takes a lease in core for each module it runs. Start a second process and it stands by, taking over within 35 seconds if the first one dies. `serve --modules` splits the modules across processes. Needs nthlayer-core 5.3.0 or later.

## The five modules

### observe

Deterministic runtime infrastructure — SLO assessment, drift detection, topology discovery. No LLM. Three sub-modules registered separately with the runner:

| Module | Cycle | Output |
|---|---|---|
| `observe.collect` | 60 s | `slo_status` assessments + portfolio rollup |
| `observe.drift` | 1800 s | `drift_signal` assessments per (service, tier, slo, window) |
| `observe.topology` | 86400 s | `dependency_graph` assessment with blast-radius analysis |

Also ships a CLI-only **deploy gate**: `nthlayer-workers gate --service X` resolves the service tier, fetches the newest 1,000 `slo_status` readings (core's page cap; an SLO with none among them is not seen, and when the page is full `readings_since` in the output says how far back it goes), runs `check_deploy()`, and submits a `deploy_gate` assessment. Exit codes: 0=APPROVED/WARNING, 1=could not evaluate (core unreachable, unknown tier, or no SLO reading newer than `--max-evidence-age`, default 180 s), 2=BLOCKED. The most-spent SLO decides. See `docs/upgrading-6.0.md`.

### measure

LLM-aware AI decision quality evaluation. One-way safety ratchet. 60 s cycle.

- Per judgment SLO: queries Prometheus, submits `judgment_slo_evaluation` assessment.
- On HEALTHY → BREACH transition: emits `quality_breach` verdict with severity (`low` / `high` / `critical`).
- Severity-based deterministic governance reduces autonomy (`fully_autonomous → autonomous → limited_autonomous → advisor → observer`); emits `autonomy_change` verdict if reduced. Which breaches count and how far each one moves autonomy are operator settings (`MEASURE_SLO_AUTONOMY`, `MEASURE_THRESHOLD_AUTONOMY`, `MEASURE_AUTONOMY_*`; see `docs/upgrading-4.0.md`).
- Since 5.0 both verdicts are `Verdict.to_dict` records: payload in `metadata.custom`, readable line in `subject.summary`, lineage as typed relations (see `docs/upgrading-5.0.md`).
- Autonomy is a **one-way ratchet** — never restored without explicit human approval.
- Quality scoring of agent outputs uses Instructor-backed structured LLM calls (`ModelEvaluator`).

### correlate

asyncio session-window correlation, topology drift, contract divergence. Three sub-modules:

| Module | Cycle | Output |
|---|---|---|
| `correlate.session` | 10 s | `correlation_snapshot` assessments — windows close on 60 s gap, 15 m max, or `quality_breach` trigger; each carries the deploy and config changes from core's `GET /changes` in the 30 min before the first breach (60 s skew), ranked closest-before first, on the services and their manifest dependencies |
| `correlate.topology` | 3600 s | `topology_drift` assessment (Tempo backend optional) |
| `correlate.contract` | 3600 s | `contract_divergence` assessment per contract whose availability or latency promise the service's SLOs did not meet over their window (needs generate's error budget rules, and nthlayer-core 5.9.0 for latency) |

Snapshots include a non-blocking 5 s NL summary generated via Instructor. Each call sends an `nthlayer.llm.call` event, with its tokens when it succeeds. Failures are logged and counted, never raised.

### respond

Multi-agent incident-response coordinator. 30 s cycle. Trigger ingestion is **situation-shaped**:

- **Primary trigger:** `correlation_snapshot` assessments, acted on within about a second (nthlayer-core 5.7.0 or later; at the next cycle with an older core).
- **Fallback:** `quality_breach` verdicts older than `fallback_threshold_seconds` with no associated snapshot — used when correlate is degraded.

Pipeline: `[TRIAGE] → [INVESTIGATION, COMMUNICATION] → [REMEDIATION] → [COMMUNICATION]`. Each step is an Instructor-backed agent producing a verdict; `AWAITING_APPROVAL` is the worker-mode pause point; respond reads the Bench's approve or reject from core each cycle (an approval counts only when core stamped it with the principal that made it, an operator on core 5.1.0+ with token auth; see `docs/upgrading-8.0.md`) and runs an approved action only with `RESPOND_APPROVED_ACTIONS` on (default off; see `docs/upgrading-5.0.md`, "5.4"), and counts it done only when the call succeeded and its boolean `verify_after` check passed; otherwise the incident escalates (see `docs/upgrading-7.0.md`). Per-step `asyncio.wait_for(step_timeout_seconds)`. The first incident verdict's `parent_ids` are the trigger verdict IDs — that's the cross-module lineage bridge.

State (`{feed, breaches_waiting, incidents}`) persisted to `component_state`. Terminal incidents pruned after 24 h.

### learn

LLM-powered retrospective + outcome resolution. Two sub-modules:

| Module | Cycle | Output |
|---|---|---|
| `learn.outcome` | 60 s | `calibration_signal` assessments — resolves pending verdicts via five paths: lineage, calibration sampling, downstream signal, score-outcome divergence, expiry |
| `learn.retrospective` | 30 s | `retrospective` assessments — one per `correlation_snapshot`, written once the incident's verdict chain has gone quiet with no open case, or after 24 h |

Calibration signals fire only on real resolution, never on expiry — absence is not a quality signal.

## CLI

```bash
# Start the worker runtime (registers all modules)
nthlayer-workers serve \
  --core-url http://localhost:8000 \
  --instance-id worker-01 \
  --prometheus-url http://localhost:9090 \
  [--collect-interval 60] [--drift-interval 1800] [--topology-interval 86400] \
  [--correlate-interval 10] [--topology-drift-interval 3600] [--contract-interval 3600] \
  [--change-lookback-seconds 1800] [--change-skew-seconds 60] \
  [--measure-interval 60] [--respond-interval 30] \
  [--outcome-interval 60] [--retrospective-interval 30] \
  [--expiry-threshold-days 7] [--max-expiries-per-cycle 100] \
  [--retrospective-quiet-minutes 10] [--retrospective-max-age-hours 24]

# Run only some modules (a component name is all of its modules)
nthlayer-workers serve --modules respond,learn --instance-id worker-respond

# Deploy gate (CLI-only in v1.5)
nthlayer-workers gate --service payment-api [--tier critical] [--commit-sha SHA] \
  [--core-url http://localhost:8000] [--max-evidence-age 180] [--allow-missing-evidence]

# Print version
nthlayer-workers -V
```

## How it talks to core

Every module is a `WorkerModule` Protocol implementation: `name`, `restore_state`, `process_cycle`, `get_state`. `ModuleRunner` orchestrates:

1. Each module waits for its lease in core, then loads its feed position / dedup / hysteresis from `GET /component-state/{name}`. If the lease is lost, the cycle is cancelled and a new instance starts again from here.
2. Each module then runs in its own task: `process_cycle()` whenever its interval has elapsed, whatever the others are doing. `correlate.session`, `respond` and `learn.retrospective` read what is new from core's change feed (`GET /events`, nthlayer-core 5.7.0; an older core is listed at each cycle, see `docs/upgrading-9.0.md`, "9.1"), and a snapshot or an approval runs `respond` at once. Output is submitted to core as verdicts (CloudEvents-wrapped) or assessments.
3. After each cycle: `put_component_state(name, get_state())` — state survives restart.
4. Heartbeat emitted to core when a module's cycle ended, its `restore_state` raised or its lease changed hands, at most one a second, and every 10 seconds otherwise. It carries each module's status: restored, restore failed, last success, last failure, consecutive failures, `lease_held` and `lease_holder`, and `running_since` for a cycle in progress. A hung module does not stop the heartbeat: look for an old `running_since`.
5. SIGTERM/SIGINT → graceful shutdown → final state persist, leases released, heartbeat.

Cycle failures are logged and counted, never raised. The runner keeps going.

## Configuration

Worker-specific config lives under `workers.{module}.*` in the unified `nthlayer.yaml` consumed via [`nthlayer_common.config.Config`](https://github.com/rsionnach/nthlayer-common). Examples:

```yaml
workers:
  respond:
    cycle_interval_seconds: 30.0
    fallback_threshold_seconds: 60.0
    terminal_retention_seconds: 86400.0
    step_timeout_seconds: 90.0
  learn:
    expiry_threshold_days: 7
```

`nthlayer-workers serve` asks the model in `NTHLAYER_MODEL`, by default the one
nthlayer-common names (`nthlayer_common.BUILT_IN_MODEL`, now
`anthropic/claude-sonnet-5`). `nthlayer.yaml` has no key for it. The commands
run by hand start from the same default, and each can name another:

| Command (`python -m ...`) | File, given with `--config` | Key |
|---|---|---|
| `nthlayer_workers.respond` | `respond.yaml` | `agents.model` |
| `nthlayer_workers.measure` | `measure.yaml` | `evaluator.model` |
| `nthlayer_workers.correlate.cli serve` and `replay` | no default | `model.model` |

`respond respond --model` wins over the file. `correlate correlate` reads no
file, only `--model` and `--max-tokens` (default 16,000; lower it for a model
with a small context window, or set `model.max_tokens` for `serve` and
`replay`). `NTHLAYER_LLM_TIMEOUT` (seconds, default 60) limits
each attempt at correlate's reasoning call, so one that is retried can take
longer.

## Container image

The `Dockerfile` builds an image that runs `nthlayer-workers serve`, the same
process a pip install runs. `nthlayer-common` comes from PyPI within the
declared range, not from the sibling checkout.

```bash
git clone https://github.com/rsionnach/nthlayer-workers && cd nthlayer-workers
docker build -t nthlayer-workers .
docker run --rm -e NTHLAYER_LLM_STUB=canned nthlayer-workers \
  --core-url http://nthlayer-core:8000 --prometheus-url http://prometheus:9090
```

- Build from a clean checkout. The build context is the working tree, so an
  untracked module under `src/` would be packaged into the image.
- Everything after the image name is `serve`'s flags. The image sets no
  defaults for them, because serve's own defaults point at `localhost`, which
  inside a container is the container itself.
- A core that requires tokens needs one with the `writer` role, passed as
  `-e NTHLAYER_CORE_TOKEN=...`. The worker checks it against core's `/whoami`
  at startup and exits with the reason if core refuses it or it cannot write.
- Workers listen on no port and keep no local state (state lives in core,
  under `component_state`), so the image exposes nothing and has no volume.
  A worker container can be restarted or replaced at any time.
- Run as many replicas as you like. For each module, one process holds the
  lease in core and runs it, and the others stand by. After a clean stop,
  another takes over within about 5 seconds of the final save. After a crash it takes up to 35, and that includes
  restarting a single worker that was killed. A module that hangs keeps its
  lease: watch `running_since` in the heartbeat's `module_status`.
- Give each process its own `--instance-id` (default `workers-1`). It labels
  the heartbeat, and core keeps one heartbeat per id, so processes sharing one
  hide each other.
- On SIGTERM, serve finishes the work in hand and saves each module's state,
  within 20 seconds even while core is unreachable (10s for work still
  running, then 10s for the final save), so the default 30-second grace
  period is enough (serve has no flag to change these). A second SIGTERM stops it at once without saving. One
  exception: a blocking call already running in a thread, such as an LLM
  request, finishes before the process exits.
- Set `SLACK_WEBHOOK_URL` to have `respond` post each new incident and each
  proposed action to Slack (see `docs/upgrading-9.0.md`, "9.6").
- It runs as the non-root uid/gid 10001, the same as the `nthlayer-core`
  image.
- No credentials are baked in. Pass `ANTHROPIC_API_KEY` (or the key for your
  `NTHLAYER_MODEL` provider) at run time, or `NTHLAYER_LLM_STUB=canned` for
  the free canned LLM.

`scripts/docker_smoke.sh` builds the image and checks `serve --help`, the
version, `pip check`, the uid, that the prompts, safe-action policy and
score-store schema load, and that serve starts and keeps running while
core is unreachable. `tests/test_dockerfile.py` checks the Dockerfile against
the package without docker.

## NthLayer ecosystem

| Repo | Tier | Role |
|---|---|---|
| [`opensrm`](https://github.com/rsionnach/opensrm) | — | The OpenSRM specification |
| [`nthlayer-common`](https://github.com/rsionnach/nthlayer-common) | — | Shared library — verdicts, manifests, LLM wrapper, CoreAPIClient |
| [`nthlayer-generate`](https://github.com/rsionnach/nthlayer-generate) | — | Build-time compiler |
| [`nthlayer-core`](https://github.com/rsionnach/nthlayer-core) | **1** | HTTP API + state |
| [`nthlayer-workers`](https://github.com/rsionnach/nthlayer-workers) | **2** | This repo |
| [`nthlayer-bench`](https://github.com/rsionnach/nthlayer-bench) | **3** | Operator TUI |
| [`nthlayer`](https://github.com/rsionnach/nthlayer) | — | Project front door + meta-package |

The v1.5 consolidation absorbed five previously-standalone repos (`nthlayer-observe`, `nthlayer-measure`, `nthlayer-correlate`, `nthlayer-respond`, `nthlayer-learn`) into this single process. Those repos are now archived with deprecation releases on PyPI pointing here.

## Licence

Apache 2.0
