"""NthLayer workers CLI — run all worker modules."""

import argparse
import asyncio
import math
import sys
from collections.abc import Callable
from functools import partial

from nthlayer_common.telemetry import init_telemetry

from nthlayer_workers import TELEMETRY_SERVICE_NAME, __version__
from nthlayer_workers.gate_defaults import (
    DEFAULT_MAX_EVIDENCE_AGE_SECONDS,
    GATE_ASSESSMENT_FETCH_LIMIT,
)
from nthlayer_workers.runner import ModuleRunner, WorkerModule

# The largest --change-lookback-seconds or --change-skew-seconds, and the
# largest --max-evidence-age: 30 days each, which keeps datetime arithmetic
# in range. Separate names, so either can change without moving the other.
_MAX_CHANGE_WINDOW_SECONDS = 30 * 24 * 3600
_MAX_EVIDENCE_AGE_SECONDS = 30 * 24 * 3600


def _seconds(value: str) -> float:
    """argparse type: seconds from 0 to 30 days (datetime arithmetic stays in range)."""
    seconds = float(value)
    if not math.isfinite(seconds) or not 0 <= seconds <= _MAX_CHANGE_WINDOW_SECONDS:
        raise argparse.ArgumentTypeError(
            f"must be a number of seconds from 0 to {_MAX_CHANGE_WINDOW_SECONDS}, got {value!r}"
        )
    return seconds


def _module_selection(value: str) -> frozenset[str]:
    """argparse type for --modules: the SERVE_MODULES names it selects.

    Each comma-separated entry is one module, or a component, which is all of
    its modules [opensrm-xko6].
    """
    selected: set[str] = set()
    for entry in value.split(","):
        entry = entry.strip()
        matches = {name for name in SERVE_MODULES if entry in (name, _component(name))}
        if not matches:
            raise argparse.ArgumentTypeError(
                f"no module or component {entry!r}; {_names_taken()}"
            )
        selected |= matches
    return frozenset(selected)


def _component(module: str) -> str:
    """The component of a SERVE_MODULES name: the part before the dot."""
    return module.split(".")[0]


def _names_taken() -> str:
    """What --modules takes. ``measure`` and ``respond`` are modules by that
    very name, so they are not listed again as components."""
    components = dict.fromkeys(
        _component(name) for name in SERVE_MODULES if name != _component(name))
    return f"modules: {', '.join(SERVE_MODULES)}; components: {', '.join(components)}"


def _evidence_age(value: str) -> float:
    """argparse type: seconds above 0, up to 30 days [opensrm-ju45].

    Zero would refuse every reading; the ceiling keeps the cutoff's
    datetime arithmetic in range.
    """
    seconds = float(value)
    if not math.isfinite(seconds) or not 0 < seconds <= _MAX_EVIDENCE_AGE_SECONDS:
        raise argparse.ArgumentTypeError(
            f"must be a number of seconds above 0, up to {_MAX_EVIDENCE_AGE_SECONDS}, "
            f"got {value!r}"
        )
    return seconds


def _at_least_one(value: str) -> int:
    """argparse type: a whole number, 1 or more."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a whole number, 1 or more, got {value!r}")
    return number


def build_parser() -> argparse.ArgumentParser:
    """The ``nthlayer-workers`` argument parser (separate so tests can parse)."""
    parser = argparse.ArgumentParser(description="NthLayer workers")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    # -- serve: start all worker modules --
    serve_parser = sub.add_parser("serve", help="Start the workers process")
    serve_parser.add_argument("--core-url", default="http://localhost:8000",
                              help="Core API URL (default: http://localhost:8000)")
    serve_parser.add_argument("--instance-id", default="workers-1",
                              help="This process's name in heartbeats and leases "
                                   "(default: workers-1)")
    serve_parser.add_argument("--modules", type=_module_selection, metavar="NAME[,NAME...]",
                              default=frozenset(SERVE_MODULES),
                              help="Run only these modules (default: all). A component name "
                                   "selects all of its modules. One process runs a module at a "
                                   "time; another that names it stands by. Give each process "
                                   "its own --instance-id "
                                   f"({_names_taken()}).")
    serve_parser.add_argument("--prometheus-url", default="http://localhost:9090",
                              help="Prometheus URL (default: http://localhost:9090)")
    serve_parser.add_argument("--collect-interval", type=int, default=60,
                              help="SLO collection + portfolio cycle interval in seconds (default: 60)")
    serve_parser.add_argument("--drift-interval", type=int, default=1800,
                              help="Drift analysis cycle interval in seconds (default: 1800)")
    serve_parser.add_argument("--topology-interval", type=int, default=86400,
                              help="Topology/blast-radius cycle interval in seconds (default: 86400)")
    serve_parser.add_argument("--correlate-interval", type=int, default=10,
                              help="Correlate session window cycle interval in seconds (default: 10)")
    serve_parser.add_argument("--change-lookback-seconds", type=_seconds, default=1800.0,
                              help="Attach deploy and config changes up to this many seconds "
                                   "before a window's first breach to its snapshot (default: 1800)")
    serve_parser.add_argument("--change-skew-seconds", type=_seconds, default=60.0,
                              help="Also attach changes up to this many seconds after the first "
                                   "breach, for clock skew (default: 60)")
    serve_parser.add_argument("--topology-drift-interval", type=int, default=3600,
                              help="Correlate topology drift cycle interval in seconds (default: 3600)")
    serve_parser.add_argument("--contract-interval", type=int, default=3600,
                              help="Correlate contract divergence cycle interval in seconds (default: 3600)")
    serve_parser.add_argument("--tempo-endpoint", default=None,
                              help="Tempo endpoint URL (optional — topology module is no-op if not set)")
    serve_parser.add_argument("--measure-interval", type=int, default=60,
                              help="Measure evaluation cycle interval in seconds (default: 60)")
    serve_parser.add_argument("--outcome-interval", type=int, default=60,
                              help="Learn outcome resolution cycle interval in seconds (default: 60)")
    serve_parser.add_argument("--retrospective-interval", type=int, default=30,
                              help="Learn retrospective cycle interval in seconds (default: 30)")
    serve_parser.add_argument("--retrospective-quiet-minutes", type=float, default=10,
                              help="Write an incident's retrospective once no verdict has joined "
                                   "its chain for this many minutes and no open case anchors on "
                                   "it (default: 10)")
    serve_parser.add_argument("--retrospective-max-age-hours", type=float, default=24,
                              help="Write the retrospective at this age whatever the state of "
                                   "the incident (default: 24)")
    serve_parser.add_argument("--expiry-threshold-days", type=int, default=7,
                              help="Verdict expiry threshold in days (default: 7)")
    serve_parser.add_argument("--max-expiries-per-cycle", type=_at_least_one, default=100,
                              help="The most verdicts to expire in one learn outcome cycle, "
                                   "each a write to core; the rest follow in the next. A cycle "
                                   "reads at most 1000 verdicts for this, so a higher number "
                                   "does no more. To expire none, set --expiry-threshold-days 0 (default: 100)")
    serve_parser.add_argument("--min-resolution-age-hours", type=int, default=1,
                              help="Minimum verdict age before resolution attempts in hours (default: 1)")
    serve_parser.add_argument("--respond-interval", type=int, default=30,
                              help="Respond worker cycle interval in seconds (default: 30)")

    # -- gate: deploy gate evaluation (CLI-only, not a worker module) --
    gate_parser = sub.add_parser("gate", help="Evaluate deployment gate for a service")
    gate_parser.add_argument("--service", required=True, help="Service name")
    gate_parser.add_argument("--tier", default=None,
                             help="Service tier (default: resolved from manifest)")
    gate_parser.add_argument("--commit-sha", default=None, help="Commit SHA (informational)")
    gate_parser.add_argument("--core-url", default="http://localhost:8000",
                             help="Core API URL (default: http://localhost:8000)")
    gate_parser.add_argument("--max-evidence-age", type=_evidence_age,
                             default=DEFAULT_MAX_EVIDENCE_AGE_SECONDS, metavar="SECONDS",
                             help="A reading older than this is not evidence; with none "
                                  "newer, the gate cannot evaluate and exits 1 "
                                  f"(default: {DEFAULT_MAX_EVIDENCE_AGE_SECONDS:g}, "
                                  "three collect intervals)")
    gate_parser.add_argument("--allow-missing-evidence", action="store_true",
                             help="With no fresh reading, answer WARNING (exit 0) instead "
                                  "of exit 1; the JSON decision records that it was used")

    return parser


def correlate_session_module(client, args: argparse.Namespace):
    """Build ``CorrelateSessionModule`` from ``serve``'s arguments."""
    from nthlayer_workers.correlate.worker import CorrelateSessionModule

    return CorrelateSessionModule(
        client=client,
        change_lookback_seconds=args.change_lookback_seconds,
        change_skew_seconds=args.change_skew_seconds,
    )


def _observe_collect(client, args: argparse.Namespace):
    from nthlayer_workers.observe.worker import ObserveCollectModule

    return ObserveCollectModule(client=client, prometheus_url=args.prometheus_url)


def _observe_drift(client, args: argparse.Namespace):
    from nthlayer_workers.observe.worker import ObserveDriftModule

    return ObserveDriftModule(client=client, prometheus_url=args.prometheus_url)


def _observe_topology(client, args: argparse.Namespace):
    from nthlayer_workers.observe.worker import ObserveTopologyModule

    return ObserveTopologyModule(client=client, prometheus_url=args.prometheus_url)


def _correlate_topology(client, args: argparse.Namespace):
    from nthlayer_workers.correlate.worker import CorrelateTopologyModule

    trace_backend = None
    if args.tempo_endpoint:
        from nthlayer_workers.correlate.traces.tempo import TempoTraceBackend

        trace_backend = TempoTraceBackend(endpoint=args.tempo_endpoint)
    return CorrelateTopologyModule(client=client, trace_backend=trace_backend)


def _correlate_contract(client, args: argparse.Namespace):
    from nthlayer_workers.correlate.worker import CorrelateContractModule

    return CorrelateContractModule(client=client, prometheus_url=args.prometheus_url)


def _learn_outcome(client, args: argparse.Namespace):
    from nthlayer_workers.learn.worker import LearnOutcomeModule

    return LearnOutcomeModule(
        client=client,
        expiry_threshold_days=args.expiry_threshold_days,
        minimum_resolution_age_hours=args.min_resolution_age_hours,
        max_expiries_per_cycle=args.max_expiries_per_cycle,
    )


def _learn_retrospective(client, args: argparse.Namespace):
    from nthlayer_workers.learn.worker import LearnRetrospectiveModule

    return LearnRetrospectiveModule(
        client=client,
        quiet_minutes=args.retrospective_quiet_minutes,
        max_age_hours=args.retrospective_max_age_hours,
    )


def _measure(client, args: argparse.Namespace):
    from nthlayer_workers.measure.worker import MeasureModule

    return MeasureModule(client=client, prometheus_url=args.prometheus_url)


def _respond(client, args: argparse.Namespace):
    from nthlayer_workers.respond.config import RespondConfig
    from nthlayer_workers.respond.worker import RespondModule

    config = RespondConfig(cycle_interval_seconds=float(args.respond_interval))
    return RespondModule(client=client, config=config)


# What serve can run, in registration order: the name --modules takes, the
# function that builds the module, and the argument holding its interval. The
# name is the module's own (its component_state key), but for the session
# module: that one saves as "correlate", which --modules reads as the component.
SERVE_MODULES: dict[str, tuple[Callable[..., WorkerModule], str]] = {
    "observe.collect": (_observe_collect, "collect_interval"),
    "observe.drift": (_observe_drift, "drift_interval"),
    "observe.topology": (_observe_topology, "topology_interval"),
    "correlate.session": (correlate_session_module, "correlate_interval"),
    "correlate.topology": (_correlate_topology, "topology_drift_interval"),
    "correlate.contract": (_correlate_contract, "contract_interval"),
    "learn.outcome": (_learn_outcome, "outcome_interval"),
    "learn.retrospective": (_learn_retrospective, "retrospective_interval"),
    "measure": (_measure, "measure_interval"),
    "respond": (_respond, "respond_interval"),
}


def main():
    parser = build_parser()
    args = parser.parse_args()
    init_telemetry(TELEMETRY_SERVICE_NAME)

    if args.command == "serve":
        from nthlayer_common.api_client import CoreAPIClient

        runner = ModuleRunner(
            core_url=args.core_url,
            instance_id=args.instance_id,
            client=CoreAPIClient(base_url=args.core_url),
            lease_client=CoreAPIClient(base_url=args.core_url, max_retries=0),
        )
        for name, (build, interval_arg) in SERVE_MODULES.items():
            if name in args.modules:
                client = CoreAPIClient(base_url=args.core_url)  # see register()
                new_module = partial(build, client, args)
                runner.register(
                    new_module(),
                    interval_seconds=getattr(args, interval_arg),
                    client=client,
                    rebuild=new_module,
                )

        from nthlayer_workers.runner import CoreAuthRefused

        try:
            asyncio.run(runner.run())
        except CoreAuthRefused as exc:
            # Printed to stderr; exit status 1 [opensrm-u9wc].
            raise SystemExit(f"nthlayer-workers: {exc}") from None

    elif args.command == "gate":
        exit_code = _run_gate(args)
        sys.exit(exit_code)

    else:
        parser.print_help()
        sys.exit(1)


def _run_gate(args: argparse.Namespace) -> int:
    """Run deploy gate evaluation.

    Exit codes:
        0 = APPROVED or WARNING (deploy allowed; WARNING text on stderr)
        1 = could not evaluate: core unreachable, an unknown tier, or no
            fresh SLO reading for the service (no reading newer than
            --max-evidence-age) [opensrm-ju45, opensrm-bc5a]. Deploy
            scripts decide; --allow-missing-evidence turns the missing
            evidence case into WARNING.
        2 = BLOCKED (do not deploy)
    """
    return asyncio.run(_gate_async(args))


async def _gate_async(args: argparse.Namespace) -> int:
    """Async gate evaluation — single event loop for all core API calls."""
    import json

    from nthlayer_common.api_client import CoreAPIClient

    from nthlayer_workers.observe.assessment import create, from_dict, to_dict
    from nthlayer_workers.observe.gate.evaluator import (
        NO_EVIDENCE_HINT,
        EvidenceUnavailable,
        UnknownTierError,
        check_deploy,
    )
    from nthlayer_workers.observe.store import MemoryAssessmentStore

    client = CoreAPIClient(base_url=args.core_url)

    try:
        # 1. Resolve tier from manifest if not specified
        tier = args.tier
        if tier is None:
            manifest_result = await client.get_manifest(args.service)
            if not manifest_result.ok:
                print(f"Error: could not fetch manifest for {args.service}: {manifest_result.error}", file=sys.stderr)
                return 1
            if not isinstance(manifest_result.data, dict):
                print(f"Error: malformed manifest response for {args.service}", file=sys.stderr)
                return 1
            tier = manifest_result.data.get("tier")
            if not isinstance(tier, str) or not tier:
                print(f"Error: the manifest for {args.service} names no tier; "
                      "pass --tier", file=sys.stderr)
                return 1

        # 2. Fetch SLO assessments from core into a MemoryAssessmentStore
        api_result = await client.get_assessments(
            service=args.service, kind="slo_status", limit=GATE_ASSESSMENT_FETCH_LIMIT,
        )
        if not api_result.ok:
            print(f"Error: could not fetch assessments: {api_result.error}", file=sys.stderr)
            return 1

        store = MemoryAssessmentStore()
        readings = [from_dict(d) for d in (api_result.data or [])]
        for reading in readings:
            store.put(reading)
        # A full page may leave out an SLO last read before it, which the gate
        # then cannot call stale: say how far back it looked [opensrm-4jas].
        since_field = (
            {"readings_since": min(r.created_at for r in readings).isoformat()}
            if len(readings) >= GATE_ASSESSMENT_FETCH_LIMIT else {}
        )

        # 3. Evaluate gate
        try:
            result = check_deploy(
                args.service, tier, store,
                max_evidence_age=args.max_evidence_age,
                allow_missing_evidence=args.allow_missing_evidence,
            )
        except UnknownTierError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        except EvidenceUnavailable as e:
            # Not a gate decision, so no deploy_gate assessment is written.
            print(json.dumps({
                "service": args.service,
                "decision": "COULD_NOT_EVALUATE",
                "message": e.reason,
                "stale_slos": e.stale_slos,
                **since_field,
                "recommendations": [
                    NO_EVIDENCE_HINT,
                    "--allow-missing-evidence deploys with a warning instead",
                ],
            }, indent=2))
            print(f"Error: could not evaluate: {e.reason}", file=sys.stderr)
            return 1

        # 4. Submit deploy_gate assessment to core
        assessment = create("deploy_gate", args.service, {
            "action": "deploy",
            "decision": result.result.name.lower(),
            "budget_remaining_pct": result.budget_remaining_pct,
            "warning_threshold": result.warning_threshold,
            "blocking_threshold": result.blocking_threshold,
            "slo_count": result.slo_count,
            "reasons": [result.message] + result.recommendations,
            "commit_sha": args.commit_sha,
            "parent_ids": result.reading_ids,
            **since_field,
            **({"allow_missing_evidence": True} if args.allow_missing_evidence else {}),
        })
        from nthlayer_common.cloudevents import wrap_assessment
        await client.submit_assessment(
            wrap_assessment(to_dict(assessment), component="observe.gate")
        )

        # 5. Output result
        output = {
            "service": result.service,
            "tier": result.tier,
            "decision": result.result.name,
            "budget_remaining_pct": (
                None if result.budget_remaining_pct is None
                else round(result.budget_remaining_pct, 1)
            ),
            "worst_slo": result.worst_slo,
            "stale_slos": result.stale_slos,
            **since_field,
            "message": result.message,
            "recommendations": result.recommendations,
        }
        if args.allow_missing_evidence:
            output["allow_missing_evidence"] = True
        print(json.dumps(output, indent=2))

        if result.result.name == "BLOCKED":
            return 2
        if result.result.name == "WARNING":
            print(f"WARNING: {result.message}", file=sys.stderr)
        return 0

    except Exception as e:
        print(f"Error: gate evaluation failed: {e}", file=sys.stderr)
        return 1
    finally:
        await client.close()


if __name__ == "__main__":
    main()
