# Upgrading to nthlayer-workers 5.0

5.0.0 changes the shape of every verdict the measure module sends to core
(opensrm-bdpr). Its `quality_breach` verdicts (an SLO breach, and a judgment
threshold breach) and its `autonomy_change` verdicts used to be flat dicts
with a top-level `data` key. They are now
`nthlayer_common.verdicts.Verdict.to_dict`, the one verdict shape every
producer sends, as decided in nthlayer's
`docs/superpowers/decisions/verdict-wire-shape.md` (opensrm-7t3q). It is a
major release because anything outside workers that reads these verdicts
from core by `data.<key>` stops finding them.

5.0.0 also carries two changes with upgrade steps of their own, described
at the end of this page: outcome sweeps need nthlayer-core 4.1.0
(opensrm-6imd), and judgment thresholds read the `nthlayer_*` series
(opensrm-7pv8).

Nothing to do for the verdicts' ids, `type`, `service` and `created_at`:
they stay top-level, with the same values. Core filters on `type` and
`service` as before.

## Where each value moved

| verdict | 4.x | 5.0 |
|---|---|---|
| SLO `quality_breach` | `data.slo_name`, `data.slo_key`, `data.severity`, `data.judgment_type`, `data.target`, `data.current_value` | `metadata.custom.<same key>` |
| | (no summary) | `subject.summary`: `<slo_name> breach on <service>: <current_value> vs target <target>` |
| | `parent_ids: [<evaluation assessment id>]` (or `[""]` with none) | `relations: [{kind: evidence, id: <evaluation id>, target_kind: assessment}]` (none without an id); `parent_ids: []` |
| threshold `quality_breach` | `data.threshold_key`, `data.threshold_type`, `data.severity`, `data.outcome`, `data.breaching_bounds` | `metadata.custom.<same key>` |
| | `data.summary` | `subject.summary` |
| | `parent_ids: [<threshold evaluation id>]` | `relations: [{kind: evidence, ...}]`; `parent_ids: []` |
| `autonomy_change` | `data.previous_level`, `data.new_level`, `data.breaching_slo_count` | `metadata.custom.<same key>` |
| | `data.reason` | `subject.summary` and `judgment.reasoning` |
| | `parent_ids: [<breach verdict ids>]` | `relations: [{kind: cause, id: <breach id>, target_kind: verdict}, ...]`, and `parent_ids` unchanged |

5.0 kept an `autonomy_change`'s breaches in `parent_ids` as well, because
core then built lineage and retention from `parent_ids` only. Since
opensrm-hq2z they are `cause` relations only and `parent_ids` is `[]`; see
"5.1: autonomy_change breaches are causes only" below.

Every verdict also gains the canonical fields: `version`, `producer`
(`{system: nthlayer-measure}`), `subject` (`type: evaluation`), `judgment`
(`flag` for a breach, `escalate` for an autonomy change, confidence 1.0),
`outcome` (`pending`), `lineage` and `metadata`.

## What changes for readers in the ecosystem

- **respond** reads a breach's severity and briefing from the new places.
  Until 5.5 it also read a 4.x verdict's `data`; see "5.5" below.
- **learn**'s calibration signal for a resolved measure verdict now carries
  a `calibration_delta` (the verdict expresses confidence 1.0); for a 4.x
  verdict it stays `null`. A 5.0 verdict's `outcome` is `pending` rather
  than absent, which core and learn already read the same way.
- **bench** already reads `subject.summary`, `judgment.reasoning` and
  `metadata.custom.severity`, so its situation board and escalation toasts
  now see measure's breaches.
- Overriding a measure verdict through core (`POST /verdicts/{id}/override`)
  reads it with `from_dict`, which requires `version`, `producer`, `subject`
  and `judgment`: a 4.x verdict has none of them, a 5.0 one has all four.
- The nthlayer front door's integration harness reads both shapes since
  opensrm-ff9w.

If you query core for these verdicts yourself, read `metadata.custom.<key>`
and `subject.summary`, and fall back to `data.<key>` (and `data.summary` /
`data.reason`) for verdicts written before the upgrade.

## 5.5: respond reads measure verdicts only in the 5.0 shape

respond no longer reads a measure verdict's top-level `data` (opensrm-dcyy).
A `quality_breach` stored by workers 4.x opens its case with no severity and
the briefing `unknown breach on <service>: ? vs target ?`, and respond logs
`respond_breach_not_to_dict_shape` with the breach id. respond reaches such a
breach only on its orphan-breach path, and only when its breach cursor starts
before the breach: after a respond state reset, while core still holds 4.x
verdicts (the default verdict TTL is 90 days). To avoid it, upgrade to 5.5
once 4.x measure verdicts have expired, or keep respond's component state.

## 5.4: respond acts on the Bench's decision for a waiting proposal

An incident in `AWAITING_APPROVAL` used to wait until it aged out. Respond
now reads the decision recorded in core under the remediation verdict, each
cycle (opensrm-zcup):

- **Reject** (the Bench's override, `override-<remediation id>`): the
  incident escalates. Nothing is written; the Bench resolved the case.
- **Approve** (a child of type `approval` with `judgment.action` `approve`,
  from any producer, recorded): with `RESPOND_APPROVED_ACTIONS` **off** (the
  default) the incident keeps waiting, as before. With it on, the action
  runs once and, on success, the incident resolves and the remediation
  verdict's outcome is confirmed (`POST /verdicts/{id}/outcome`).
  Reject wins over approve, and the override is read again just before the
  handler is called.
- An action with a `binding: stub` policy entry is never run for an approval
  (a stub's success is not an execution): the incident escalates. So does an
  action the registry does not know, one in cooldown, a handler that fails,
  and a remediation verdict whose outcome was settled some other way.
- Respond writes an execution-started marker to its component_state before
  calling the handler. Restored with no result, the run is not repeated:
  the incident escalates.
- Safe-action cooldowns are kept in respond's component_state under
  `cooldowns`, so a restart does not forget a recent run.
- The remediation agent still gets no registry in worker mode, so every
  proposal waits for a person, `requires_approval: false` ones included.
- A reject made in the Bench while the action runs is not overwritten:
  respond reads the verdict again before confirming its outcome, and
  escalates instead (`rejected_during_run`).

A webhook binding also needs `NTHLAYER_WEBHOOK_ALLOWLIST` to name its host;
without it the call fails closed and the incident escalates.

The handler runs inside respond's cycle, and the runner runs modules one
after another: a binding with retries and `verify_after` (the shipped
`rollback` can take about 100 seconds) holds every module, heartbeats
included, until it returns. A shutdown that cancels it mid-run leaves the
started marker, and the incident escalates after the restart. (Since 8.1 each
module runs in its own task, so it holds only respond [opensrm-xko6].)

## 5.1: autonomy_change breaches are causes only, with nthlayer-core 4.2.0

An `autonomy_change` names its breaches as `cause` relations only; its
`parent_ids` is now `[]` (opensrm-hq2z). `parent_ids` is chain lineage
(verdict-wire-shape.md decision 3), and a breach caused the change rather
than preceding it in a chain.

- **Upgrade core to 4.2.0 first.** Core 4.2.0 (opensrm-gz58) keeps a verdict
  alive while a younger verdict names it by a `cause` relation. An older core
  retains by `parent_ids` only, so against it a breach older than the verdict
  retention window could be pruned while the `autonomy_change` it caused
  survives.
- Core's lineage reads (`GET /verdicts/{id}/ancestors`, `/descendants`) no
  longer link a new `autonomy_change` to its breaches; read its `relations`
  for them. Verdicts written before the upgrade keep their `parent_ids`, and
  learn still tells a child's resolution record from the breach's own for
  those. An `execution` chained under a new `autonomy_change` would no longer
  confirm its breach through lineage; none is, because correlate builds its
  triggers from `quality_breach` verdicts only, so respond's executions chain
  from the breaches themselves.
- Core 4.2.0 keeps a breach through a `cause` relation only while the
  `autonomy_change` naming it is itself inside the retention window
  (one hop; opensrm-ck42 proposes keeping it while any kept verdict names it).

## 5.0: outcome sweeps read oldest first, with nthlayer-core 4.1.0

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

## 5.0: judgment thresholds read the `nthlayer_*` series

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
- This release declares `nthlayer-common>=5.16.0`, so the names follow
  from the workers version alone; it cannot read the old names.
- nthlayer-generate 5.0.0's judgment recording rules use the same names
  (nthlayer-common's `docs/upgrading-5.15.md`).
