"""``nthlayer-learn``: how verdicts and incidents turned out, from core or a file."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from nthlayer_common.telemetry import init_telemetry
from nthlayer_common.verdicts.serialise import to_dict
from nthlayer_common.verdicts.sqlite_store import SQLiteVerdictStore
from nthlayer_common.verdicts.store import AccuracyFilter, VerdictFilter

from nthlayer_workers import TELEMETRY_SERVICE_NAME
from nthlayer_workers.cli_output import log_to_stderr
from nthlayer_workers.learn._apply import apply_recommendations, format_summary
from nthlayer_workers.learn._gh import (
    PreflightError,
    PRResult,
    check_branch_available,
    check_gh_auth,
    check_gh_installed,
    check_git_repo,
    check_remote,
    create_pr_via_gh,
)
from nthlayer_workers.learn.recommendations import (
    SpecRecommendation,
    analyze_incident,
    parse_plan_file,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from nthlayer_common.api_client import CoreAPIClient
    from nthlayer_common.verdicts.models import AccuracyReport

DEFAULT_CORE_URL = "http://localhost:8000"
DEFAULT_DB = "verdicts.db"
# What find_retrospective takes.
INCIDENT_IDS = "ID of the incident, its case, snapshot, retrospective or a breach in it"

_DURATION_RE = re.compile(r"^(\d+)(s|m|h|d|w)$")

_VALID_INCIDENT_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")

_DURATION_UNITS: dict[str, int] = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


def _parse_window(window: str) -> timedelta:
    match = _DURATION_RE.match(window)
    if not match:
        raise argparse.ArgumentTypeError(
            f"Invalid duration '{window}'. Use format: 30d, 24h, 7d, etc."
        )
    value, unit = int(match.group(1)), match.group(2)
    return timedelta(seconds=value * _DURATION_UNITS[unit])


def _core_url(value: str) -> str:
    """An address the client can use. An empty one, as from an unset shell
    variable, must not read as "not given": the command would answer from the
    file instead."""
    try:
        url = urlsplit(value)
        valid = url.scheme in ("http", "https") and bool(url.hostname) and url.port != 0
    except ValueError:  # a port over 65535, or half an IPv6 address
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError(f"{value!r} is not an address like {DEFAULT_CORE_URL}")
    return value


def _add_source_args(parser: argparse.ArgumentParser) -> None:
    """Where a command reads verdicts from: core, or a SQLite file."""
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--core-url", type=_core_url, default=None,
                        help="Read from the core at this URL, where serve writes")
    source.add_argument("--db", default=None,
                        help=f"Read this SQLite file instead (default: {DEFAULT_DB}). "
                             "Nothing in serve writes it")


def _open_db(args: argparse.Namespace) -> SQLiteVerdictStore:
    path = args.db or DEFAULT_DB
    print(
        f"note: reading {path}, a file serve does not write; "
        "pass --core-url to read what core holds",
        file=sys.stderr,
    )
    return SQLiteVerdictStore(path)


def _ask_core(core_url: str, question: Callable[[CoreAPIClient], Awaitable[Any]]) -> Any:
    """What ``question`` answers with a client for ``core_url``; exits 1, saying
    why, when core cannot answer it."""
    import httpx
    from nthlayer_common.api_client import CoreAPIClient

    from nthlayer_workers.learn.core_reads import CoreReadError

    try:
        client = CoreAPIClient(base_url=core_url)
    except ValueError as exc:  # NTHLAYER_CORE_TOKEN is not one core could accept
        raise SystemExit(f"error: {exc}") from None

    async def ask() -> Any:
        async with client:
            return await question(client)

    try:
        return asyncio.run(ask())
    except CoreReadError as exc:
        raise SystemExit(f"error: {exc} (core: {core_url})") from None
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise SystemExit(f"error: could not read core at {core_url}: {exc}") from None


def _find_retrospective(core_url: str, ref: str) -> dict:
    from nthlayer_workers.learn.core_reads import find_retrospective

    # The id goes into a URL path.
    if not _VALID_INCIDENT_ID_RE.match(ref) or not ref.strip("."):
        raise SystemExit(f"error: {ref!r} is not an id: ids hold letters, digits, '.', '_' and '-'")
    return _ask_core(core_url, lambda client: find_retrospective(client, ref))


def _cmd_accuracy(args: argparse.Namespace) -> None:
    from_time = None
    if args.window:
        from_time = datetime.now(UTC) - _parse_window(args.window)

    if args.core_url:
        from nthlayer_workers.learn.core_reads import accuracy_report

        _print_accuracy(_ask_core(
            args.core_url, lambda client: accuracy_report(client, args.producer, from_time)))
        return

    store = _open_db(args)
    try:
        _print_accuracy(store.accuracy(AccuracyFilter(
            producer_system=args.producer,
            from_time=from_time,
        )))
    finally:
        store.close()


def _print_accuracy(report: AccuracyReport) -> None:
    print(f"Accuracy Report: {report.producer}")
    print(f"  Total verdicts:    {report.total}")
    print(f"  Resolved:          {report.total_resolved}")
    print(f"  Confirmation rate: {report.confirmation_rate * 100:.1f}%")
    print(f"  Override rate:     {report.override_rate * 100:.1f}%")
    print(f"  Partial rate:      {report.partial_rate * 100:.1f}%")
    print(f"  Pending rate:      {report.pending_rate * 100:.1f}%")
    print(f"  Mean confidence (confirmed):  {report.mean_confidence_on_confirmed:.3f}")
    print(f"  Mean confidence (overridden): {report.mean_confidence_on_overridden:.3f}")


def _list_from_core(args: argparse.Namespace) -> None:
    from nthlayer_workers.learn.core_reads import (
        confidence,
        outcome_status,
        producer_system,
        read_verdicts,
    )

    async def newest(client: CoreAPIClient) -> list[dict]:
        found: list[dict] = []
        async for verdict in read_verdicts(
            client, verdict_type=args.type or None, producer=args.producer or None,
            status=args.status or None,
        ):
            found.append(verdict)
            if len(found) == args.limit:  # 0 is no limit, as it is for --db
                break
        return found

    verdicts = _ask_core(args.core_url, newest)
    if args.format == "json":
        print(json.dumps(verdicts, indent=2))
        return
    if not verdicts:
        print("No verdicts found.")
        return
    for v in verdicts:
        ts = v["created_at"][:16].replace("T", " ")
        value = confidence(v)
        conf = "-" if value is None else f"{value:.2f}"
        print(
            f"{v['id']}  {ts}  {outcome_status(v)!s:<12}  conf={conf}  "
            f"{producer_system(v) or '-'}  {v['type']}  {v.get('service') or '-'}"
        )


def _cmd_list(args: argparse.Namespace) -> None:
    if args.core_url:
        _list_from_core(args)
        return
    store = _open_db(args)
    try:
        verdicts = store.query(VerdictFilter(
            producer_system=args.producer,
            status=args.status,
            subject_type=args.type,
            limit=args.limit,
        ))

        fmt = getattr(args, "format", "table")

        if fmt == "json":
            print(json.dumps([to_dict(v) for v in verdicts], indent=2, default=str))
            return

        if not verdicts:
            print("No verdicts found.")
            return

        for v in verdicts:
            ts = v.timestamp.strftime("%Y-%m-%d %H:%M")
            status = v.outcome.status
            conf = f"{v.judgment.confidence:.2f}"
            print(
                f"{v.id}  {ts}  {status:<12}  "
                f"conf={conf}  {v.producer.system}  {v.subject.ref}"
            )
    finally:
        store.close()


def _cmd_retrospective(args: argparse.Namespace) -> None:
    if args.core_url:
        if args.specs_dir or args.decision_store:
            raise SystemExit(
                "error: --specs-dir and --decision-store do not apply to --core-url, "
                "which shows the retrospective learn already wrote"
            )
        retro = _find_retrospective(args.core_url, args.incident_verdict)
        data = retro.get("data") or {}
        print(f"Retrospective: {retro['id']}")
        print(f"  Service:      {retro.get('service')}")
        print(f"  Snapshot:     {data.get('correlation_snapshot_id')}")
        print(f"  Closed by:    {data.get('closed_by')}")
        _print_retrospective(data)
        return

    from nthlayer_workers.learn.retrospective import build_retrospective

    store = _open_db(args)
    decision_store = None
    if getattr(args, "decision_store", None):
        from nthlayer_common.records.sqlite_store import SQLiteDecisionRecordStore
        decision_store = SQLiteDecisionRecordStore(args.decision_store)
    try:
        retro = build_retrospective(
            incident_verdict_id=args.incident_verdict,
            verdict_store=store,
            specs_dir=args.specs_dir,
            decision_store=decision_store,
        )
        custom = retro.metadata.custom or {}
        print(f"Retrospective: {retro.id}")
        print(f"  Incident:     {custom.get('incident_verdict_id')}")
        _print_retrospective(custom)
        impact = custom.get("financial_impact")
        if impact:
            print(f"  Financial impact: ${impact.get('estimated', 0):.2f} ({impact.get('failure_mode')})")
        # opensrm-oh27: an unparseable manifest drops its service from the
        # figures above. Print the count so the reader knows the numbers
        # were computed over a subset rather than over everything.
        parse_failures = custom.get("manifest_parse_failures", 0)
        if parse_failures:
            print(
                f"  Manifest parse failures: {parse_failures} "
                "(figures computed over a subset; see manifest_parse_failed logs)"
            )
        # opensrm-j9wq: a file set aside for sharing its name with another
        # may declare a different service, which the figures then omit.
        suffix_collisions = custom.get("manifest_suffix_collisions", 0)
        if suffix_collisions:
            print(
                f"  Manifest files not read: {suffix_collisions} "
                "(same name as another file with the other suffix; "
                "see manifest_suffix_collision logs)"
            )
    except KeyError as e:
        print(f"Error: {e}", file=__import__("sys").stderr)
        __import__("sys").exit(1)
    finally:
        store.close()


def _print_retrospective(figures: dict) -> None:
    """The figures a retrospective has wherever it was read from."""
    print(f"  Duration:     {figures.get('duration_minutes', 0):.1f} minutes")
    print(f"  Decisions:    {figures.get('decisions_affected', 0)} affected")
    print(f"  Verdicts:     {figures.get('verdict_count', 0)} in chain")
    blast = figures.get("blast_radius", [])
    print(f"  Blast radius: {', '.join(blast) if blast else 'unknown'}")
    recs = figures.get("recommendations", [])
    if recs:
        print("  Recommendations:")
        for r in recs:
            print(f"    - [{r.get('type')}] {r.get('detail')}")


def _add_recommendations_subcommand(subparsers) -> None:
    """Add the recommendations subcommand (jmy.6)."""
    p = subparsers.add_parser(
        "recommendations",
        help="Inspect / apply Learn → Spec recommendations from a retrospective",
    )

    # Input source (mutually exclusive, one required)
    input_group = p.add_mutually_exclusive_group(required=True)
    input_group.add_argument("--incident", help=f"{INCIDENT_IDS}; reads its retrospective from core")
    input_group.add_argument("--from", dest="from_path",
                              help="Read a saved plan.yaml as input")

    p.add_argument("--core-url", type=_core_url, default=None,
                    help=f"Core to read --incident from (default: {DEFAULT_CORE_URL})")

    # Outputs (orthogonal, optional). With none, the plan is printed.
    p.add_argument("--output", help="Write plan to this file before any apply")
    p.add_argument("--apply-to", dest="apply_to",
                    help="Apply plan to manifests in this specs directory")
    p.add_argument("--pr", action="store_true",
                    help="Create a GitHub PR with the manifest changes (requires --apply-to)")

    # Modifiers
    p.add_argument("--force", action="store_true",
                    help="Override drift_detected skips (drift-only; per jmy.6 § 7)")
    p.add_argument("--base", default="main",
                    help="Base branch for --pr (default: main)")
    p.add_argument("--draft", action="store_true",
                    help="Create the PR as a draft")
    p.add_argument("--specs-dir",
                    help="For --output: include preview field per recommendation")
    p.add_argument("--json", action="store_true",
                    help="Emit a single structured JSON document to stdout at end-of-run (requires --apply-to)")
    p.add_argument("--interactive", action="store_true",
                    help="Walk recommendations in a TUI (a/r/m/n/p/q). Requires --apply-to or --output.")

    selection_group = p.add_mutually_exclusive_group()
    selection_group.add_argument(
        "--include", dest="include",
        help="Comma-separated rec ids to apply; mutually exclusive with --exclude. "
             "Requires --apply-to.",
    )
    selection_group.add_argument(
        "--exclude", dest="exclude",
        help="Comma-separated rec ids to skip; mutually exclusive with --include. "
             "Requires --apply-to.",
    )

    p.set_defaults(func=_cmd_recommendations)


def _cmd_recommendations(args: argparse.Namespace) -> None:
    """Dispatch the recommendations subcommand (jmy.6)."""
    # Validation: --pr requires --apply-to
    if args.pr and not args.apply_to:
        raise SystemExit("error: --pr requires --apply-to")
    if args.json and not args.apply_to:
        raise SystemExit("error: --json requires --apply-to")
    if (args.include or args.exclude) and not args.apply_to:
        raise SystemExit("error: --include/--exclude requires --apply-to")
    if args.interactive and not (args.apply_to or args.output):
        raise SystemExit("error: --interactive requires --apply-to or --output")
    if args.interactive and args.json:
        raise SystemExit("error: --interactive and --json are mutually exclusive")
    if args.core_url and not args.incident:
        raise SystemExit("error: --core-url requires --incident")

    # Resolve input source
    if args.from_path:
        plan = parse_plan_file(Path(args.from_path))
    else:
        plan = _build_plan_from_incident(args.incident, args.core_url or DEFAULT_CORE_URL)

    # --include / --exclude: filter recommendations before apply (jmy.24)
    # NOTE: filter runs BEFORE --output so the snapshot reflects the
    # effective plan an operator actually applied (GitOps "save what I
    # ran" workflow). Pre-filter snapshots: drop the selection flags.
    if args.include or args.exclude:
        requested = (args.include or args.exclude).split(",")
        requested = [s.strip() for s in requested if s.strip()]
        plan_ids = {r.id for r in plan.recommendations}
        # Dedup missing list preserving first-seen order so a user passing
        # `--include rec-typo,rec-typo` doesn't see the same id twice.
        missing = list(dict.fromkeys(
            rid for rid in requested if rid not in plan_ids
        ))
        if missing:
            joined = ", ".join(missing)
            # Unknown ids are a data error → exit 2.
            # (Pre-flight requirement checks above use string-SystemExit
            # which exits 1.)
            print(
                f"error: --include/--exclude id(s) not found in plan: {joined}",
                file=sys.stderr,
            )
            raise SystemExit(2)
        if args.include:
            keep = set(requested)
            plan.recommendations = [r for r in plan.recommendations if r.id in keep]
        else:  # args.exclude
            drop = set(requested)
            plan.recommendations = [r for r in plan.recommendations if r.id not in drop]

    # --interactive: walk the (post-filter) plan in a TUI; user decides
    # accept/reject/modify per rec. Returns a new plan containing only
    # accepted recs (with any modifications applied). Runs BEFORE
    # --output so the snapshot reflects the operator's final selection.
    if args.interactive:
        from nthlayer_workers.learn._interactive_app import run_walkthrough
        plan = run_walkthrough(plan, specs_dir=args.apply_to)

    # --output: write plan to file (post-filter so it reflects the
    # effective plan, opensrm-jmy.24 P3 R5).
    if args.output:
        Path(args.output).write_text(plan.to_yaml())
    elif not args.apply_to:
        print(plan.to_yaml(), end="")

    # --apply-to: apply plan to specs directory
    apply_result = None
    if args.apply_to:
        apply_result = apply_recommendations(
            plan, Path(args.apply_to), force=args.force,
        )
        print(format_summary(apply_result), file=sys.stderr)

    # --pr: create GitHub PR with manifest changes
    pr_result: PRResult | None = None
    if args.pr:
        pr_result = _run_pr_path(plan, args, apply_result)

    if args.json:
        applied = apply_result.applied if apply_result is not None else []
        skipped = apply_result.skipped if apply_result is not None else []
        doc: dict[str, Any] = {
            "applied": [
                {"id": o.id, "service": o.service, "field": o.field}
                for o in applied
            ],
            "skipped": [
                # field included so consumers reading "which YAML path
                # was the skipped rec aimed at" don't lose data when
                # ALREADY_APPLIED routes here (opensrm-1mja). Pre-1mja
                # an ALREADY_APPLIED rec lived in applied[] and exposed
                # field; symmetric serialisation preserves that.
                {"id": o.id, "service": o.service, "field": o.field,
                 "outcome": o.outcome.value, "detail": o.detail}
                for o in skipped
            ],
            "pr_url": pr_result.url if pr_result else None,
            "pr_number": pr_result.number if pr_result else None,
        }
        exit_code = apply_result.exit_code if apply_result is not None else 0
        if pr_result is not None and not pr_result.ok:
            # Prefix matches the stderr error template in non-JSON mode so
            # operators see the same phrasing in both output modes.
            doc["pr_error"] = f"gh pr create failed: {pr_result.error}"
            exit_code = 1
        doc["exit_code"] = exit_code
        print(json.dumps(doc), file=sys.stdout)
        if exit_code != 0:
            raise SystemExit(exit_code)
        return

    # Non-JSON mode: emit PR outcome (success URL to stdout, error block to stderr)
    if pr_result is not None:
        if not pr_result.ok:
            branch = f"learn/recommendations/{plan.incident}"
            print(
                f"Error: PR creation failed\n\n"
                f"  gh pr create failed: {pr_result.error}\n\n"
                f"  Your manifest changes are committed on branch\n"
                f"  {branch}.\n\n"
                f"  Options:\n"
                f"    Retry:   gh pr create --base {args.base} --head {branch}\n"
                f"    Discard: git branch -D {branch}\n\n"
                f"  Exit code: 1",
                file=sys.stderr,
            )
            raise SystemExit(1)
        print(f"PR created: {pr_result.url}")

    # Exit code: from apply if --apply-to was used, else 0
    if apply_result is not None and apply_result.exit_code != 0:
        raise SystemExit(apply_result.exit_code)


def _build_plan_from_incident(incident_id: str, core_url: str) -> SpecRecommendation:
    """The plan for the retrospective learn wrote for the incident."""
    from nthlayer_workers.learn.core_reads import plan_input

    retrospective = _find_retrospective(core_url, incident_id)
    found = plan_input(retrospective)
    snapshot_id = retrospective["id"].removeprefix("retro-")
    # Named by its snapshot, so one incident gives one plan, with one set of
    # recommendation ids and one PR branch, whichever of its ids was asked for.
    plan = analyze_incident(found, snapshot_id)
    if not plan.recommendations:
        print(f"note: {incident_id} gives no recommendations", file=sys.stderr)
    elif "declared_dependencies_by_service" not in found["incident_custom"]:
        print(
            "note: the retrospective does not say which dependencies "
            f"{plan.recommendations[0].service} declares, so some of these may be "
            "declared already; --apply-to skips those",
            file=sys.stderr,
        )
    return plan


def _run_pr_path(plan, args, apply_result) -> PRResult | None:
    """Drive the --pr workflow: pre-flight + branch + commit + push + PR.

    Returns the PRResult from `gh pr create` (success or soft-failure), or None
    when no PR was attempted (nothing applied). Hard failures — preflight, git
    commit, git push — still raise SystemExit because they happen before/around
    the apply and don't fit the end-of-run JSON model.
    """
    if apply_result is None or not apply_result.modified_files:
        # Nothing was changed; no PR to open
        return None

    if not _VALID_INCIDENT_ID_RE.match(plan.incident):
        print(
            f"Error: incident id {plan.incident!r} contains invalid characters\n"
            f"\n"
            f"  Incident IDs must match [a-zA-Z0-9._-]+. Branch names are derived\n"
            f"  from the incident id; characters outside this set produce confusing\n"
            f"  git errors or unsafe branch names.\n"
            f"\n"
            f"  Exit code: 2",
            file=sys.stderr,
        )
        raise SystemExit(2)

    specs_dir = Path(args.apply_to)
    branch = f"learn/recommendations/{plan.incident}"

    # Pre-flight (gh-first, branch-last)
    try:
        check_gh_installed()
        check_gh_auth()
        check_git_repo(specs_dir)
        check_remote(specs_dir)
        check_branch_available(specs_dir, branch)
    except PreflightError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    # Create branch
    _run_git(specs_dir, ["checkout", "-b", branch])

    # Stage only files actually modified by recommendations
    for path in apply_result.modified_files:
        _run_git(specs_dir, ["add", str(path.relative_to(specs_dir))])

    # Commit
    commit_message = _build_commit_message(plan, apply_result, args)
    _run_git(specs_dir, ["commit", "-m", commit_message])

    # Push
    push = subprocess.run(
        ["git", "push", "-u", "origin", branch],
        cwd=specs_dir, capture_output=True, text=True, check=False,
    )
    if push.returncode != 0:
        print(
            f"Error: Push to origin failed\n\n"
            f"  git push failed: {push.stderr.strip()}\n\n"
            f"  Your manifest changes are committed on branch\n"
            f"  {branch} (local only).\n\n"
            f"  Options:\n"
            f"    Retry:   git push -u origin {branch}\n"
            f"    Discard: git branch -D {branch}\n\n"
            f"  Exit code: 1",
            file=sys.stderr,
        )
        raise SystemExit(1)

    # Create PR
    title = f"Apply NthLayer recommendations from {plan.incident}"
    body = _build_pr_body(plan, apply_result, args)
    pr = create_pr_via_gh(
        title=title, body=body, branch=branch, cwd=specs_dir,
        base=args.base, draft=args.draft,
    )

    # Soft-failure (pr.ok == False) and success both return to caller — the
    # caller decides between human-readable stderr and structured JSON output.
    return pr


def _run_git(cwd, args: list[str]) -> None:
    """Run a git command in cwd; raise SystemExit on non-zero returncode."""
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"git {args[0]} failed: {result.stderr.strip()}")


def _build_commit_message(plan, apply_result, args) -> str:
    """Build the structured commit message per jmy.6 design § 6.3."""
    lines = [f"Apply NthLayer recommendations from {plan.incident}", ""]
    for r in apply_result.applied:
        rec = next((x for x in plan.recommendations if x.id == r.id), None)
        if rec is None:
            continue
        change = _format_change(rec)
        lines.append(f"- {r.id}  {rec.type:<15}  {r.service:<14} {r.field}  {change}")
    lines.append("")
    if args.from_path:
        lines.append(f"Plan: {args.from_path}")
    lines.append("Generated by: nthlayer-workers")
    lines.append("Tool: NthLayer learn module")
    return "\n".join(lines)


def _format_change(rec) -> str:
    """Format the change notation for a recommendation."""
    if rec.current_value is None:
        return "(none) → (added)"
    return f"{rec.current_value} → {rec.proposed_value}"


def _build_pr_body(plan, apply_result, args) -> str:
    """Build the PR body per jmy.6 design § 6.4."""
    lines = ["## Changes", "", "| ID | Type | Service | Field | Change |", "|---|---|---|---|---|"]
    for r in apply_result.applied:
        rec = next((x for x in plan.recommendations if x.id == r.id), None)
        if rec is None:
            continue
        lines.append(
            f"| `{r.id}` | `{rec.type}` | `{r.service}` | `{r.field}` | {_format_change(rec)} |"
        )
    if apply_result.skipped:
        lines.append("")
        lines.append("## Skipped")
        lines.append("")
        lines.append("| ID | Reason | Next step |")
        lines.append("|---|---|---|")
        for r in apply_result.skipped:
            next_step = "Investigate" if r.outcome.value == "drift_detected" else "Verify"
            lines.append(f"| `{r.id}` | `{r.outcome.value}` | {next_step} |")
    lines.extend([
        "", "---", "",
        "## Context",
        "",
        f"**Incident:** `{plan.incident}`",
        f"**Plan generated:** {plan.generated_at.isoformat()}",
        "",
        "---",
        "",
        "Generated by NthLayer learn module. Human review and merge required.",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="nthlayer-learn", description="Ask how verdicts and incidents turned out")
    sub = parser.add_subparsers(dest="command")
    sub.required = True

    # accuracy
    acc = sub.add_parser("accuracy", help="Show accuracy report for a producer")
    acc.add_argument("--producer", required=True, help="Producer system name")
    acc.add_argument("--window", default=None, help="Time window (e.g. 30d, 24h)")
    _add_source_args(acc)

    # list
    lst = sub.add_parser("list", help="List verdicts")
    lst.add_argument("--producer", default=None, help="Filter by producer")
    lst.add_argument("--status", default=None, help="Filter by outcome status")
    lst.add_argument("--type", default=None, help="Filter by type: the verdict's in core, its subject's in --db")
    lst.add_argument("--limit", type=int, default=20, help="Max results (default 20)")
    lst.add_argument("--format", default="table", choices=["table", "json"], help="Output format (default: table)")
    _add_source_args(lst)

    # retrospective
    retro = sub.add_parser("retrospective", help="Show an incident's retrospective")
    retro.add_argument("--incident-verdict", required=True,
                       help=f"Incident verdict ID; with --core-url, the {INCIDENT_IDS}")
    retro.add_argument("--specs-dir", default=None, help="Directory of OpenSRM spec YAMLs (for financial impact)")
    _add_source_args(retro)
    retro.add_argument("--decision-store", default=None, help="Path to decision record SQLite DB for content-addressed records")

    # recommendations
    _add_recommendations_subcommand(sub)

    args = parser.parse_args(argv)
    init_telemetry(TELEMETRY_SERVICE_NAME)
    log_to_stderr()

    if args.command == "accuracy":
        _cmd_accuracy(args)
    elif args.command == "list":
        _cmd_list(args)
    elif args.command == "retrospective":
        _cmd_retrospective(args)
    elif args.command == "recommendations":
        _cmd_recommendations(args)
