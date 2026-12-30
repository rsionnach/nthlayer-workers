# Upgrading to nthlayer-workers 8.0

8.0.0 finishes rule 1 of nthlayer's
`docs/superpowers/decisions/actuation-authority.md`: only an authenticated
operator approves an action. It is a major release because it removes a
command and changes which approvals respond counts.

## The legacy approval server is gone (opensrm-1knc.1)

`nthlayer-respond serve` (`python -m nthlayer_workers.respond serve`) ran an
approval server on `0.0.0.0:8090` with no authentication. It took
`approved_by` from the request body, so anyone who could reach the port could
approve an action as anyone. It is removed, with:

- `nthlayer_workers.respond.server` (`ApprovalServer`, its Slack interaction
  endpoint and its `/metrics`);
- `RespondConfig.server_host`, `server_port` and `slack_signing_secret`. A
  `respond.yaml` that still has a `server:` section or `slack.signing_secret`
  loads; the settings are ignored;
- the `starlette`, `uvicorn` and `python-multipart` dependencies.

`nthlayer-workers serve` is unchanged and never ran this server.

**What to do:** approve or reject in the Bench, signed in as an operator.
Stop anything that started `nthlayer-respond serve` or posted to its
`/api/v1/incidents/<id>/approve` and `/reject` routes. The standalone
`nthlayer-respond approve` and `reject` commands are unchanged.

## An approval counts only with core's stamp (opensrm-95ni)

respond reads an approval from core (an `approval` verdict under the
remediation verdict). It now counts one only when core stamped it with
`recorded_by`, the principal that posted it. Core 5.1.0 or later (opensrm-mleh)
accepts an approval only from a principal with the `operator` role and
replaces any `recorded_by` the body sent, so the stamp names an operator.
The approver respond records (`approved_by` on the run verdict and the
execution record) is that stamp; it used to be the approval's
`producer.system`, which the sender wrote.

| approval in core | 7.x | 8.0 |
|---|---|---|
| stamped `recorded_by` (core 5.1.0+, operator) | runs, by `producer.system` | runs, by `recorded_by` |
| stamped by a core older than 5.1.0, or in `open` / `insecure-no-auth` mode | runs, by `producer.system` | runs, by `recorded_by`, which proves no operator (see below) |
| no `recorded_by` (stored before core stamped records) | runs | does not count; the incident keeps waiting and respond logs `respond_approval_unstamped` (once per set, and only while no stamped approval exists) |

**What to do:**

- Run core 5.1.0 or later with token authentication, and give the people who
  approve an `operator` token. A core older than 5.1.0 stamps records but
  admits an approval from any writer, so its stamp does not prove an
  operator. In core's `open` or `insecure-no-auth` mode every caller is the
  anonymous principal with every role, so anyone who can reach core can
  approve.
- An approval waiting from before the upgrade without a stamp: reject the
  proposal in the Bench and handle the incident by hand. Approving it there
  again cannot work, since the Bench sends the id core already holds. Or have an
  operator POST an `approval` under a new id.

This matters only with `RESPOND_APPROVED_ACTIONS` on (default off).

## 8.1: each module runs on its own (opensrm-xko6)

Each worker module runs in its own task, so a slow or hung cycle no longer
holds the others. Nothing needs changing to upgrade.

- **A hung module no longer stops the heartbeat.** It used to, so core called
  the worker degraded after 30 seconds of silence. Now a heartbeat goes out
  at least every 10 seconds while any module can run. An alert on the
  degraded component still catches a dead process, but not a hung module:
  watch `running_since` in the heartbeat's `module_status`, which holds the
  start of the cycle in progress and stays old while one hangs.
- **`serve --modules` runs only the modules it names**, so they can be split
  across processes. Give each process its own `--instance-id`, and never run
  one module in two processes: they would overwrite each other's saved state.
  Without the flag, serve runs every module, as before.

## 8.2: repeated work keeps its record ids (opensrm-vsgd)

A worker that repeats work after a restart, or after another takes over, now
gives its snapshots, incidents and agent verdicts the ids they had, so core
keeps one of each. Nothing needs changing to upgrade, and records already in
core keep their ids. Still run each module in one process only (9.0 lifts this).

- **Ids look different.** An incident is `INC-<SERVICE>-<16 hex>` and a
  snapshot `csn-<service>-<environment>-<16 hex>`. An incident id no longer
  holds the time it was opened: a script that reads the time from the id
  should read `created_at`.
- **More approvals after a takeover.** When a worker finds that a remediation
  was already proposed for its incident, it takes that proposal and waits for
  a person, even for an action that needs no approval otherwise: the first
  worker may have run it.
- **A new reason to escalate, `proposal_differs`.** respond runs an approved
  action only if the approved verdict names the action and target the incident
  holds. Otherwise a person takes over, and the record names both.
