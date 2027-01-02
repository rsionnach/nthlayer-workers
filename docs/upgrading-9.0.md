# Upgrading to nthlayer-workers 9.0

9.0.0 lets several workers processes run against one core. A process now takes
a lease in core for each module and runs the module only while it holds the
lease (opensrm-6aww). It is a major release because it needs nthlayer-core
5.3.0 or later, the first with leases.

**What to do:** upgrade core to 5.3.0 or later first. With an older core no
module runs, and the worker logs `lease_unsupported`. The `nthlayer`
meta-package already installs a newer core. No setting turns leases off.

While you upgrade workers, stop the 8.x process before starting 9.0. An 8.x
worker takes no lease, so the new one would run beside it.

## What changes

| case | 8.x | 9.0 |
|---|---|---|
| a second process with the same modules | both ran everything | stands by |
| the worker stops cleanly | nothing runs until it is started again | a standby takes over about 5 seconds after the final save |
| the worker is killed | the same | a standby takes over within 35 seconds |
| a killed worker is started again | runs at once | waits up to 35 seconds for its old lease to expire |
| core is unreachable until 25 seconds after a lease was last renewed (an outage of 14 seconds can be enough) | cycles go on and fail | modules stop, then start again from the state core has |

- **`--instance-id`** still names the process in the heartbeat, so give each
  process its own. Two that share a name are still two lease holders.
- **The heartbeat's `module_status`** gains `lease_held` and `lease_holder`. A
  standby's modules show `restored: false`, which is normal.
- **An approved action** runs only after core confirms the lease. If core does
  not answer, the incident waits for the next cycle.
- **A hung module keeps its lease,** so a standby does not take over from it.
  Watch `running_since` in `module_status`.

## 9.1: records come from core's change feed

`correlate.session`, `respond` and `learn.retrospective` follow core's change
feed (opensrm-iibu, opensrm-ace3). There is nothing to do: the saved cursors
are taken up at the first start.

**Upgrade core to 5.7.0 or later to get it.** With an older core these modules
list the newest 1000 records of each type at every cycle and log
`feed_not_served` once. An upgraded core is followed from the next cycle.

- **A burst is read whole.** Before, more than 100 new records of one type
  between two cycles lost the older ones.
- **`respond` starts within about a second** of a snapshot or an approval,
  not at its next cycle. `--respond-interval` still sets how often it runs
  otherwise.
- **If core's store is replaced** by an older backup, the modules log
  `feed_cursor_ahead` and go on from what it holds.
- **`feed_cursor_given_up`** means core listed its records but failed to send
  the feed for 30 seconds (an hour, when it did not list one of the types
  either). The modules list the newest 1000 of each type and follow from there.
- **`feed_list_shortened`** means an older core failed to list a type for 15
  minutes, as one record it cannot send makes it. The modules read what came
  since, the newest 100 at a time, and may miss older ones. A restart of the
  worker in those 15 minutes, or a failure of another kind (core not reached,
  say), begins them again, so it can miss a few more.
- **`feed_backlog`** means more than 10,000 rows were waiting. The rest are
  read in the next cycles.
- **Renamed:** the log event `correlate_cursor_timestamps_unparseable` is now
  `correlate_event_timestamps_unparseable`.

**Going back to 9.0:** it does not read the position 9.1 saved, so it takes up
the newest 100 records of each type again. `correlate` can send a snapshot of
events it has already grouped, and `respond` can open an incident again when it
was resolved more than 24 hours ago.

### 9.1.1: failed and pruned incidents

There is nothing to do.

- **An incident that fails says so in core** (opensrm-g8eaa). When a step runs
  past `step_timeout_seconds`, or respond itself fails, respond writes the
  degraded verdict (`degraded`, `human-takeover-required`) of each agent that did
  not finish. The Bench names those agents and asks for a person, where it used
  to wait for them for ever. A verdict core does not take is tried again every
  cycle until the incident is pruned; respond then logs
  `respond_handover_abandoned`, and the Bench goes on waiting. An incident
  that failed before the upgrade is not marked: in the Bench, look for a case
  still waiting for an agent long after it opened.
- **A breach whose incident was pruned is still taken as handled**
  (opensrm-9rij). respond keeps the newest 1000 triggers of pruned incidents, so
  a late snapshot that names an old breach and a new one opens an incident for
  the new one, and no longer reopens the old.

### 9.1.2: contract promises

`correlate.contract` compared promises with the wrong numbers (opensrm-rgab5).

- **Availability** is now read as observe reads it: the good ratio over the
  SLO's own window, from the error budget rules nthlayer-generate writes. Before,
  the SLO's own query was run once, often a rate over five minutes, and reported
  as 30 days. Without those rules loaded in Prometheus nothing is reported.
- **Any availability SLO counts,** whatever its name. Before, only one named
  exactly `availability` did, so expect a first report for a promise that was
  broken all along.
- **Latency promises are no longer reported.** An SLO's 99% was read as 990 ms, so
  any promise shorter than that was reported as broken. They will be judged once
  core serves the bound of a latency SLO.
- **A stored divergence** now has the `slo` it was read from, and its `window` is
  that SLO's own, no longer always `30d`.
- **`contract_promise_not_judged`** in the log says which promise could not be
  compared, and why.
- **An SLO window written as a bare number** (`duration: 30`) no longer stops
  `observe.collect` from reading the service's other SLOs. It counts as 30 days,
  as any window that cannot be read does, and logs `unknown_window_format`.

`contract_divergence` assessments stored before 9.1.2 are not reliable.

### 9.1.3: what core does not take

- **An incident waits for core** (opensrm-nn18m). When core cannot take an
  agent's verdict (no answer, a server error, a refused token), respond keeps it
  and sends the same verdict again next cycle. Before, the verdict was dropped and
  the incident went on, so the Bench could wait for that agent for ever, or a
  proposal could wait for a decision nobody could see. While it waits respond logs
  `step_waits_for_core`, which replaces `step_waits_for_stored_verdict`. There is
  no limit to the wait.
- **A verdict core refuses as invalid** (400, 413 or 422) becomes a degraded one,
  so a person takes over. If core refuses that too, the incident fails with
  `verdict_refused: ...` and respond goes on trying to hand it over, for as long
  as it keeps the incident. `respond_verdict_submit_failed` now logs core's
  reason as `detail`.
- **One snapshot that cannot be worked no longer stops the others**
  (opensrm-gvuvo). learn logs `retrospective_failed` for it, tries again each
  cycle, and gives it up at twice the maximum age.

## 9.2: the learn commands read core

- **`nthlayer-learn accuracy`, `list` and `retrospective` take `--core-url`**
  (opensrm-8e06) and then answer from core, where `serve` writes. Without it they
  read a SQLite file as before, and now say on stderr that `serve` does not write
  it. `retrospective --core-url` shows the retrospective learn stored, and takes
  the id of the incident, its case, its snapshot, a breach in it or the
  retrospective itself.
- **`nthlayer-learn recommendations --incident <id>` works.** It reads the stored
  retrospective from core and prints the plan, or writes it with `--output`. Only
  `add_dependency` can come of it. The plan is named by the incident's snapshot.
  This and `retrospective --core-url` need nthlayer-core 5.7.0 or later.
- **On a v2 manifest, `--apply-to` writes only what v2 loads** (opensrm-tct0). A
  dependency goes in as `service: component:default/<name>`; before, it went in as
  `name` and `type`, and the manifest no longer loaded. Such an entry left by an
  older release is now reported: replace it by hand. Recommendations for
  `spec.slos` and `spec.deployment`, which v2 does not have, are skipped with the
  reason.
- **`python -m nthlayer_workers.observe` says what replaced each command**
  (opensrm-dhd5), on stderr. No command or exit code changed.
- **Logs of both go to stderr**, so stdout holds only what the command prints.

### 9.2.1: an open case is not missed

**Upgrade core to 5.8.0 or later to get it.** These workers run with an older
core too, but the first gap below stays.

- **learn asks core for open cases in one read** (opensrm-si0p1). It read the
  pending cases and then the leased ones, so a case whose lease was released or
  expired between the two was in neither, and the incident's one retrospective
  could be written while its case was open. It now asks for `state=open` first.
  When that finds nothing it still reads the two states, because an older core
  answers `open` with an empty list. learn now reads up to 1,000 cases at a
  time, not 100. A full page still leaves the retrospective waiting, because the
  incident's case may be beyond it.
- **An answer about cases that is not a list** leaves the retrospective waiting,
  and learn logs `open_cases_unreadable`. Before, it counted as no open case.

## 9.4: clearer logs

There is nothing to do, unless you alert on one of these events.

**The change feed** (opensrm-ok7qm)

- Every `feed_*` event names its `module`.
- `feed_list_failed` is logged once for each type, and again when the error
  changes. It was logged at every attempt.
- `feed_read_recovered` and `feed_list_recovered` are new. They say that the feed,
  or a type's list, is read again, and in `was` what had failed. An outage that
  cost the module its lease ends with `lease_taken` instead: the module starts
  again from its saved state, and neither event follows.
- `feed_rows_without_record` names the first five rows (`seq`, `kind`, `id`) in
  `first`. Core had no record to send for them: it was pruned, or cannot be sent.

**The leases** (opensrm-ekl8)

- While core is down the lease requests no longer log a line for each retry. A
  renewal that keeps failing is tried once more a second before the module has to
  stop, so an outage may last as long as before.
- `lease_not_taken` and `lease_renewal_failed` say `connection_failed` or
  `timeout`, with the reason in `detail`. They said `TimeoutError()` for both.
- `lease_unsupported` has the answer's `error` and `detail`. A 404 can also come
  from a proxy, or from a `--core-url` that is not core's.
- One failed answer when the worker stops now leaves its lease to expire, so a
  standby takes over within 35 seconds and not about 5.

**`correlate` and `respond`** (opensrm-t21p, opensrm-oo4t)

- A snapshot that another worker stored before this one took over is logged as
  `correlate_snapshot_already_stored`, no longer as a failed submit.
- `correlate_snapshot_submit_failed` has the `snapshot_id`, the `status_code`,
  core's `detail`, and how many snapshots are left to send (`unsent`).
- `errors_total{component="respond", error_type="verdict_read"}` counts the times
  respond could not read back a verdict that core holds.
- **A connection that drops during that read no longer hands the step to a
  person.** The incident waits, as it does when core answers with an error.

`--modules` lists the component names (`observe`, `correlate`, `learn`) too, in its
help and when it refuses a name.

## 9.6: respond tells Slack

**If `SLACK_WEBHOOK_URL` is set for `serve`, messages start with this version**
(opensrm-c99de). It was read before, but nothing was ever sent. Unset it if you
do not want them.

- `respond` posts two messages for an incident: one when triage has assessed it,
  one when remediation has a proposal. Each is sent once core holds the verdict
  it names. An incoming webhook cannot start a thread, so each message gives the
  incident's id.
- An agent that gives no answer posts nothing. Its incident waits for a person,
  and the Bench shows it.
- A message is tried once, for 10 seconds at most, and never stops the incident.
  One that is not sent is logged: `Slack notification failed: HTTP 404`, or
  `slack_notification_timed_out`, `slack_notification_cut_off` (the step's time
  ran out, or the worker stopped) or `slack_notification_failed` with the
  `incident` and `verdict_id`. The webhook's URL is a secret and is not logged.
- A worker killed between a message and its next save can send that message
  again, or leave out one it had not sent.

nthlayer-common 6.7.2 or later is needed, and pip installs it. With it, a core
connection that breaks is logged as `connection_failed`, where the log had the
exception (`ReadError`).

## 9.7: latency promises, and a gate that looks at all it fetched

**`correlate.contract` judges latency promises** (opensrm-wr7nr). This needs
nthlayer-core 5.9.0 or later, the first to serve a latency SLO's bound. With an
older core they stay not judged, and the log says so.

- `latency_p99: 500ms` promises that 99% of requests finish within 500 ms. A
  latency SLO measures the share of requests within its own bound, so:
  - under 99% within 500 ms or longer breaks the promise;
  - 99% or more within 500 ms or less keeps it;
  - anything else says nothing about it, and `contract_promise_not_judged` gives
    the share and the bound. Give the SLO the promise's own bound, in its
    `opensrm.nthlayer.io/latency-threshold` annotation, to have it judged every
    time.
- **The bound must be a bucket of the service's histogram** (`le="0.5"` for
  `500ms`), on every instance and for the SLO's whole window. Without one
  nthlayer-generate's rule counts no request as fast, so a share of exactly 0 is
  taken as not judged and not as broken.
- **With the bucket for only part of that, the share reads low** and a promise
  that is kept can be reported as broken: for up to a window after the bucket is
  added or removed, and for as long as some instances lack it.
- Regenerate the rules when you change the annotation. Until then the old bound's
  share is compared as if it were the new one's: the series does not say which
  bound it was made for.
- A broken one is a `contract_divergence` with `metric: latency_p99`. Its
  `promised` is the duration, `observed` the share of requests from 0 to 1, and
  `within_ms` the SLO's bound. Expect a first report for a promise that was
  broken all along.
- A promise that is not a duration is logged as `contract_latency_not_duration`.

**`nthlayer-workers gate`** (opensrm-4jas)

- **It looked at the newest 100 readings only,** of the 1000 it fetched. A service
  with more than 100 SLOs could be approved with a spent budget among the rest,
  and an SLO that had stopped reporting was soon no longer named stale. It now
  looks at all it fetched, so a gate that approved may warn or block. The legacy
  `observe check-deploy` had the same limit, and now reads its whole local store.
  Nothing prunes that store, so an SLO that was renamed or removed keeps it at a
  warning (exit 1): start a new store, or use `nthlayer-workers gate`.
- When those fill core's page of 1000, `readings_since` in the output and in the
  `deploy_gate` record gives the oldest one's time. An SLO last read before then
  is not seen.
- A `deploy_gate` record's `parent_ids` are the newest reading of each SLO, no
  longer every reading fetched.

## 9.8: what a snapshot summary costs, and the right gate for a threshold

- **`correlate.session` reports the tokens of every summary that succeeds**
  (opensrm-8o6.8), in an `nthlayer.llm.call` event with caller
  `correlate.generate_summary`. Only a failed call sent one before, so a sum of
  tokens by caller goes up with this release. The model is called exactly as
  often as before. A failed or timed-out call reports no tokens, though the
  provider may still have billed it. To export the events, set an OTLP endpoint
  ([upgrading to 4.0](upgrading-4.0.md)).
- **A retrospective no longer calls a judgment threshold an SLO** (opensrm-gl7r).
  An incident with a threshold breach gets a recommendation of its own, type
  `threshold_gate`. `slo_gate` is now there only when an SLO was breached.
  `nthlayer-workers gate` reads SLOs only, so a block on a threshold belongs in
  your deploy pipeline.
