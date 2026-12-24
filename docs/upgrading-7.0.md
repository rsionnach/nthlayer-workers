# Upgrading to nthlayer-workers 7.0

7.0.0 changes what counts as a successful approved action, as decided in
nthlayer's `docs/superpowers/decisions/actuation-authority.md` (rules 2 to 5,
opensrm-7vt9). It matters only with `RESPOND_APPROVED_ACTIONS` on (default
off), which is still not for production use until the authentication work
lands (rule 1). It is a major release because an approved action that used
to resolve its incident may now escalate it, on purpose.

## What changed

| case | 6.x | 7.0 |
|---|---|---|
| the webhook call succeeded, its verify check passed | resolved, outcome confirmed | the same |
| the call succeeded, the check failed, could not run or returned no data | resolved, outcome confirmed | escalated (`verification_failed`), outcome left pending |
| the call succeeded, the binding has no `verify_after` | resolved, outcome confirmed | escalated (`verification_failed`): nothing showed it worked |
| a `{{variable}}` nothing fills (in the URL, headers, body or verify query) | sent literally | refused before the call, escalated (`execution_failed`) |
| a variable rendered into the URL | as is | percent-encoded (`/`, `?`, `#` cannot change the path) |
| a variable rendered into the verify query | as is | escaped as a PromQL string (`"` and `\\` cannot close the label value) |
| verify answer | passed only when the first sample read 1.0 | passes when every sample is 1; any 0 fails; any other value fails as not boolean; none is no data |
| the call | no idempotency key | `Idempotency-Key: <approval id>` |
| the packaged `rollback` | an ArgoCD webhook posting `{{previous_revision}}` literally | `binding: stub` (an approved rollback escalates `stub_binding`) |

An escalated run is never run again: the incident goes to an operator with
the reason, and the execution record says `unverified`.

## What to do

- **Write verify queries as boolean comparisons.** A filter comparison
  (`... < 0.01`) returns the compared value, which is never 1, so it can
  never pass. Use `bool`, and aggregate so there is one series:

  ```yaml
  verify_after:
    wait: 60
    query: >
      (sum(rate(http_server_request_duration_count{service="{{service}}", status=~"5.."}[2m])) or vector(0))
      / sum(rate(http_server_request_duration_count{service="{{service}}"}[2m]))
      < bool 0.01
  ```

  The `or vector(0)` matters: right after a rollback the new pods may have
  served no 5xx yet, so no 5xx series exists, `sum()` over nothing is an
  empty answer, and an empty answer is no data, which escalates. With no
  traffic at all the ratio is 0/0 (NaN), which compares false, so the check
  fails: no request has shown the action worked.

- **Give every webhook binding a `verify_after`.** Without one, a run cannot
  succeed.
- **A rollback needs its revision.** The packaged binding is gone because
  nothing supplied `previous_revision`. A binding of your own must fill it,
  or it is refused.
- **Retries:** `retry.attempts` still defaults to 1. Ask for more only when
  the endpoint honours `Idempotency-Key`.

Not changed here: who may approve (rule 1, the authentication epic).

## Later in 7.x: the standalone `respond` coordinator

The standalone `respond` CLI and server now apply rule 2 as well
(opensrm-hhyd). An approved action (`coordinator.approve`) and an action the
remediation agent runs on its own (`requires_human_approval: false`) count as
done only when the call succeeded and its verify check passed. Anything else
escalates the incident with the reason (`Action failed: ...` or `Action ran,
not verified: ...`), and `remediation.executed` stays false. The packaged
actions are stubs with no verify check, so outside `respond replay` (whose
scenarios simulate an action that works) a run of one now escalates. The
standalone path still sends no idempotency key.
