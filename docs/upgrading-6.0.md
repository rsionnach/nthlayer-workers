# Upgrading to nthlayer-workers 6.0

6.0.0 makes the deploy gate (`nthlayer-workers gate`) fail closed, as decided
in nthlayer's `docs/superpowers/decisions/fail-closed.md` (item 1). It is a
major release because a pipeline that deployed on the old answers will now
stop, on purpose, in three cases.

## What changed

| case | 5.x | 6.0 |
|---|---|---|
| no `slo_status` reading for the service (including a misspelled `--service`) | APPROVED, exit 0 | could not evaluate, exit 1 (opensrm-ju45) |
| every SLO's newest reading older than `--max-evidence-age` (default 180 s, three collect intervals) | decided on the old readings | could not evaluate, exit 1, the stale SLOs named (opensrm-ju45) |
| some SLOs stale, others fresh | decided on all of them | decided on the fresh ones; at least WARNING, the stale ones named |
| several SLOs | budget averaged across them (95% + 40% consumed read as 32.5% left) | the SLO that has spent the most decides, and is named (opensrm-bc5a) |
| unknown tier (`--tier gold`) | standard thresholds | exit 1, the known tiers named (opensrm-bc5a) |
| tier alias `tier-1`/`tier-2`/`tier-3` from the manifest | standard thresholds | critical, standard and low thresholds |
| manifest with no tier | standard thresholds | exit 1; pass `--tier` |
| tier `high` | standard thresholds (common 6.0 had no `high` row) | high thresholds: warning at 20% left, blocked at 5% (common 6.1.0, opensrm-ely6, via the 6.1.1 floor) |

Exit codes are otherwise unchanged: 0 = APPROVED or WARNING, 1 = could not
evaluate, 2 = BLOCKED. Exit 1 already meant "could not evaluate" (core
unreachable); it now also covers missing evidence.

When the gate cannot evaluate, it prints a JSON object with
`"decision": "COULD_NOT_EVALUATE"`, a `message` and `stale_slos`, and writes
no `deploy_gate` assessment to core, since no decision was taken.

The JSON for a decision gains `worst_slo` (the SLO that decided, or null) and
`stale_slos`.

## Opting back in

`--allow-missing-evidence` restores the permissive answer for missing or
stale evidence only: WARNING, exit 0, with `"allow_missing_evidence": true`
in the printed JSON and in the `deploy_gate` assessment. It never softens a
decision taken on fresh readings. `--max-evidence-age SECONDS` (above 0, up
to 30 days) widens the window, for example when `serve` runs with a longer
`--collect-interval`.

The legacy `python -m nthlayer_workers.observe check-deploy` reads the same
evaluator: with no fresh reading in its store it prints
`COULD_NOT_EVALUATE` and exits 1 (its WARNING code), storing no
`deploy_gate` assessment. It has no new flags.
