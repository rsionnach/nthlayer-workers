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

An `autonomy_change` keeps its breaches in `parent_ids` for now because core
builds lineage and retention from `parent_ids` only. Once core reads `cause`
relations (opensrm-gz58), opensrm-hq2z removes the copy.

Every verdict also gains the canonical fields: `version`, `producer`
(`{system: nthlayer-measure}`), `subject` (`type: evaluation`), `judgment`
(`flag` for a breach, `escalate` for an autonomy change, confidence 1.0),
`outcome` (`pending`), `lineage` and `metadata`.

## What changes for readers in the ecosystem

- **respond** reads a breach's severity and briefing from the new places
  and, for verdicts core still holds from 4.x, from `data`. The fallback is
  removed under opensrm-dcyy.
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
