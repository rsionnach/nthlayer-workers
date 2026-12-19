"""Prometheus polling adapter — queries Prometheus HTTP API for SLO breaches."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from nthlayer_common.manifest import (
    ERROR_BUDGET_REMAINING,
    ManifestLoadError,
    SuffixCollision,
    foreign_yaml_reason,
    judgment_ratio_query,
    load_manifest,
    scan_manifest_files,
)
from nthlayer_common.manifest.models import SLODefinition as ManifestSLO

logger = logging.getLogger(__name__)


@dataclass
class SLODefinition:
    """An SLO parsed from an OpenSRM spec."""

    service: str
    slo_name: str
    slo_type: str  # "traditional" | "judgment"
    target: float
    window: str
    query: str  # PromQL query that returns the current value
    # The judgment kind (reversal_rate, calibration, ...). The breach check
    # dispatches on THIS, not on slo_name: in v2 metadata.name is
    # author-chosen and independent of spec.judgment_type, so a judgment SLO
    # called anything else would fall to the classical branch (opensrm-fxln).
    # How to read `query`'s value, chosen by _query_for when it built the
    # query. The breach rule and the query are one decision: an
    # overrides/decisions RATE must be inverted, a `slo:*:ratio` recording
    # rule or a judgment SLO's declared query must not, an error budget is
    # signed against zero, and `not_evaluable` has an empty query that is
    # never sent. Keeping them apart meant the four judgment types then
    # without a builder got an SLI query and the
    # inverting rule, reading a healthy 0.99 as 1.0% (opensrm-fxln).
    #
    # Deliberately has NO default. A wrong default here is silent: the value
    # still evaluates, still writes a verdict, and is simply the wrong
    # answer — the failure shape this whole bead is about.
    query_kind: str
    judgment_type: str | None = None


@dataclass
class EvaluationResult:
    """Result of evaluating a single SLO."""

    service: str
    slo_name: str
    slo_type: str
    target: float
    current_value: float
    breach: bool
    consecutive: int
    # The un-hysteresised verdict for THIS window. Persisted so the next
    # cycle can count consecutive windows without re-deriving the rule from
    # current_value and target — which needs the query_kind it does not have.
    raw_breach: bool


@dataclass(frozen=True)
class LoadedSpecs:
    """Outcome of scanning a specs directory (opensrm-fxln).

    ``parse_failures`` counts FILES that failed to load while aiming to be a
    manifest. It travels with the SLOs because everything downstream
    evaluates ``slos`` alone: without it, a service whose manifest failed to
    parse contributes nothing and is indistinguishable from one declaring no
    SLOs — so the SLOs that would have breached are simply never evaluated.
    """

    slos: list[SLODefinition] = field(default_factory=list)
    parse_failures: int = 0
    # Files the scan set aside because another file has the same name with
    # the other manifest suffix (svc.yaml beside svc.yml; .yaml is read).
    # The two need not declare the same service, so the one set aside may be
    # a service whose SLOs are never evaluated (opensrm-j9wq).
    suffix_collisions: tuple[SuffixCollision, ...] = ()


def load_specs(specs_dir: Path) -> LoadedSpecs:
    """Load OpenSRM specs from a directory and extract SLO definitions.

    Uses ``load_manifest`` rather than reading YAML by hand. The previous
    implementation read ``spec.slos``, which exists only in srm/v1 — a v2
    manifest carries ``spec.slo`` and ``spec.judgment_slo``, so it yielded
    ZERO SLOs with no error and no warning (opensrm-fxln). The ecosystem
    migrated to v2 under opensrm-ih0v, so anything migrated was silently
    unmeasured.

    Going through the parser also removes two reimplementations that had
    drifted: a four-name judgment-type list that disagreed with
    the judgment SLO types, and a target normalisation that duplicated the
    0-100 convention nthlayer-common owns.
    """
    slos: list[SLODefinition] = []
    parse_failures = 0
    if not specs_dir.is_dir():
        return LoadedSpecs()

    # scan_manifest_files returns the collisions as data, so they are
    # reported on every scan; iter_manifest_files raised a warning Python
    # shows once per process (opensrm-j9wq).
    scan = scan_manifest_files(specs_dir)
    for collision in scan.suffix_collisions:
        logger.warning(
            "Manifest %s was not read: %s has the same name apart from its "
            "extension and was read instead",
            collision.dropped, collision.kept.name,
        )

    for spec_file in scan.files:
        try:
            manifest = load_manifest(spec_file, suppress_deprecation_warning=True)
        except (ManifestLoadError, FileNotFoundError, ValueError, OSError) as exc:
            reason = foreign_yaml_reason(spec_file)
            if reason is not None:
                logger.debug("Ignoring non-manifest file %s: %s", spec_file, reason)
                continue
            parse_failures += 1
            logger.warning("Failed to load manifest %s: %s", spec_file, exc)
            continue

        for slo in manifest.slos:
            # _query_for picks the query and its breach rule together. It
            # takes a judgment SLO's own indicator_query as an SLI, kind
            # "ratio", which is never inverted (opensrm-hkb6), and never a
            # classical SLO's: evaluate_slos reads those through the error
            # budget, which breaches on `current < 0.0`, so an SLI there
            # would make availability unbreachable.
            query, query_kind = _query_for(manifest.name, slo)
            slos.append(SLODefinition(
                service=manifest.name,
                slo_name=slo.name,
                slo_type="judgment" if slo.judgment_type else "traditional",
                judgment_type=slo.judgment_type,
                target=slo.target,
                window=slo.window or "7d",
                query=query,
                query_kind=query_kind,
            ))

    return LoadedSpecs(
        slos=slos,
        parse_failures=parse_failures,
        suffix_collisions=tuple(scan.suffix_collisions),
    )


# The classical kinds generate writes an error budget for (ruling D5,
# opensrm-zo0o). Throughput, freshness, lag and custom have none until
# time-slice budgets exist (opensrm-vcxm).
BUDGETED_KINDS = frozenset({"availability", "latency", "error_rate"})


def _classical_kind(slo: ManifestSLO) -> str | None:
    """The SLO's kind as generate classifies it, or None for one it writes
    no rules for (freshness, lag, custom).

    A copy of generate's ``_slo_kind`` (recording_rules/manifest_builder.py),
    kept identical so measure asks for exactly the budgets generate writes:
    substring on the lowered type, falling back to the name when no type is
    set, because srm/v1 and legacy pass an explicit ``type:`` through
    unnormalised (opensrm-hiw2). TODO(opensrm-ltlw): move it to
    nthlayer-common so the two cannot drift.
    """
    # str(): srm/v1 loads `name: 404` as an int.
    slo_type = str(slo.slo_type or slo.name).lower()
    for needle, kind in (
        ("availability", "availability"),
        ("latency", "latency"),
        ("error", "error_rate"),
        ("throughput", "throughput"),
    ):
        if needle in slo_type:
            return kind
    return None


def _query_for(service: str, slo: ManifestSLO) -> tuple[str, str]:
    """PromQL for an SLO: synthesised, except a judgment SLO's own
    indicator_query, which wins as a "ratio" SLI (opensrm-hkb6).

    Returns ``(query, query_kind)``. The kind is not decoration: it is how
    evaluate_slos knows whether the number coming back is a rate to invert,
    a good-ratio SLI, or a signed error budget. Deriving it later from the
    SLO's name or type cannot work — that is precisely what broke.

    Judgment SLOs get their declared indicator_query if they have one (only
    srm/v1 declares one), else the queries built below, or the
    recording-rule convention when their type has no builder. A classical
    SLO of a request-ratio kind reads the error budget generate writes for
    it: by ruling Z1 (opensrm-zo0o) each one is good/total against its
    objective, so one series and one breach rule cover them all. Every
    other classical kind is ``not_evaluable`` with an empty query (ruling
    D5): generate writes no budget for it, so there is nothing to ask
    Prometheus, and evaluate_slos reports it rather than querying a series
    nobody writes. Judgment SLOs always get a query, one reaching
    evaluation with none would be dropped silently, unless nthlayer-common's
    ratio contract refuses the window or name: then ``not_evaluable``,
    with a warning giving the reason (opensrm-wo62.3).
    """
    name = slo.name
    if slo.judgment_type and slo.indicator_query:
        # A judgment SLO that declares its own query wins over the builders
        # (opensrm-hkb6), as it does in the measure worker. The query is an
        # SLI already, so its kind is "ratio", never inverted. Only srm/v1
        # declares one; nthlayer/demo/specs/r5-gate.yaml's outcomes SLO reads
        # incorrect outcomes over gate passes, which the contract's
        # incorrect-over-resolved ratio would misread.
        return slo.indicator_query, "ratio"
    if slo.judgment_type:
        # Keyed by judgment_type, not name: _JUDGMENT_SLO_QUERIES is a map of
        # judgment KINDS. Only 3 of the 5 V2_JUDGMENT_SLO_TYPES have a builder;
        # the rest fall through to the recording-rule convention below rather
        # than yielding an empty query, which Prometheus 400s and which then
        # reads as no-data (opensrm-fxln).
        try:
            built = judgment_query(service, slo.judgment_type, slo.window)
        except ValueError as exc:
            # nthlayer-common's ratio contract refuses a window or name
            # the manifest parsers accept unchecked (srm/v1 loads
            # `window: 1h30m`); a query built from it would be rejected
            # by Prometheus and read as no data. Not evaluable instead,
            # and say why, at WARNING: workers configures no logging, and
            # Python's last-resort handler shows WARNING and above only.
            logger.warning(
                "%s/%s is not evaluable: %s", service, slo.name, exc,
            )
            return "", "not_evaluable"
        if built is not None:
            return built
    if not slo.judgment_type:
        if _classical_kind(slo) not in BUDGETED_KINDS:
            return "", "not_evaluable"
        # The selector filters to this SLO, as each series carries
        # slo=<name> (opensrm-h0at).
        return (
            ERROR_BUDGET_REMAINING.selector(service=service, slo=name),
            "error_budget",
        )
    return f'slo:{name}:ratio{{service="{service}"}}', "ratio"


# PromQL builders keyed by judgment TYPE (spec.judgment_type), not by the
# SLO's name — in v2 the two are independent. Lambdas take (service,
# window).
#
# reversal_rate is nthlayer-common's judgment ratio contract
# (judgment_ratio_query, opensrm-wo62.3): nthlayer_reversals_total over
# nthlayer_decisions_total, A1 §4.5's names (N1) on a `service` label equal
# to the manifest's metadata.name (N3), the expression nthlayer-generate's
# recording rules record. Zero, not no data, when there are decisions and no
# reversal yet (a counter has no series before its first event); no sample,
# not NaN, for a window with no decisions. It was a bare reversals/decisions
# division until then, and gen_ai_* names until opensrm-vgub, with no
# fallback to those.
#
# outcomes is the same contract (opensrm-90xp.2): incorrect over correct or
# incorrect nthlayer_outcomes_total, so an outcome still awaited or
# resolved indeterminate is in neither count, and no sample when none is
# resolved in the window.
#
# high_confidence_failure still reads the pre-A1 gen_ai_* counters. §4.5
# redefines it over outcomes, which needs the decision/outcome join
# (opensrm-r860); it moves under opensrm-9v3o.
_JUDGMENT_SLO_QUERIES = {
    "reversal_rate": lambda service, window: judgment_ratio_query(
        "reversal_rate", service, window
    ),
    "outcomes": lambda service, window: judgment_ratio_query(
        "outcomes", service, window
    ),
    "high_confidence_failure": lambda service, window: (
        f'sum(increase(gen_ai_overrides_hcf_total{{service="{service}"}}[{window}]))'
        f' / '
        f'sum(increase(gen_ai_decisions_total{{service="{service}",confidence_bucket="high"}}[{window}]))'
    ),
}


# What each builder's value means, parallel to _JUDGMENT_SLO_QUERIES above.
# A judgment_type absent from both maps falls through to the recording-rule
# convention and its "ratio" kind — never to an inverting rule it was not
# built for.
_JUDGMENT_QUERY_KINDS = {
    "reversal_rate": "judgment_rate",
    "outcomes": "judgment_rate",
    "high_confidence_failure": "judgment_rate",
}


def judgment_query(service: str, judgment_type: str, window: str | None) -> tuple[str, str] | None:
    """The synthesised ``(query, kind)`` for a judgment SLO, or None when its
    type has no builder.

    Shared by the CLI (``_query_for``) and the measure worker, which uses it
    when a judgment SLO declares no ``indicator_query``, as no v2
    ``spec.judgment_slo`` entry does (opensrm-7jzr). Every builder's value is
    a 0.0-1.0 RATE (kind ``judgment_rate``): the SLI is its inverse.

    The default window is for an absent window only: a falsy one (srm/v1
    `window: 0` or "") reaches the contract and is refused. Raises the
    ValueError nthlayer-common's ratio contract raises for a window or name
    it refuses.
    """
    builder = _JUDGMENT_SLO_QUERIES.get(judgment_type)
    if builder is None:
        return None
    return builder(service, "7d" if window is None else window), _JUDGMENT_QUERY_KINDS[judgment_type]


def evaluation_custom_metadata(result: EvaluationResult) -> dict:
    """The verdict `metadata.custom` blob for one evaluation.

    One definition, shared by the CLI that writes it and
    count_consecutive_breaches that reads it back. They disagreed before:
    the writer stored a 0-1 rate under `current_value` beside a 0-100
    `target`, and the reader compared them (opensrm-fxln).
    """
    return {
        "slo_type": result.slo_type,
        "slo_name": result.slo_name,
        "target": result.target,
        "current_value": result.current_value,
        "breach": result.breach,
        "raw_breach": result.raw_breach,
        "consecutive": result.consecutive,
    }


async def query_prometheus(
    client: httpx.AsyncClient,
    prometheus_url: str,
    promql: str,
) -> float | None:
    """Execute a PromQL instant query and return the scalar value, or None on failure."""
    try:
        resp = await client.get(
            f"{prometheus_url}/api/v1/query",
            params={"query": promql},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        results = data.get("data", {}).get("result", [])
        if not results:
            return None
        # Take the first result's value
        value_pair = results[0].get("value", [])
        if len(value_pair) < 2:
            return None
        val = float(value_pair[1])
        # NaN check (Prometheus returns "NaN" for division by zero)
        if val != val:  # NaN check
            return None
        return val
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        logger.debug("Prometheus query failed: %s — %s", promql, exc)
        return None


async def query_firing_alerts(
    client: httpx.AsyncClient,
    prometheus_url: str,
    service: str | None = None,
) -> list[dict[str, Any]]:
    """Query Prometheus for currently firing alerts, optionally filtered by service."""
    try:
        resp = await client.get(
            f"{prometheus_url}/api/v1/alerts",
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        alerts = data.get("data", {}).get("alerts", [])
        firing = [a for a in alerts if a.get("state") == "firing"]
        if service:
            firing = [a for a in firing if a.get("labels", {}).get("service") == service]
        return firing
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.debug("Alert query failed: %s", exc)
        return []


def count_consecutive_breaches(
    verdicts: list,
    service: str,
    slo_name: str,
) -> int:
    """Count consecutive recent evaluation verdicts with breach=True for a service/SLO.

    Verdicts should be sorted newest-first. Counts from the most recent
    backward until a non-breach is found.
    """
    count = 0
    for v in verdicts:
        custom = getattr(v.metadata, "custom", {}) or {}
        if (
            v.subject.type == "evaluation"
            and v.subject.ref == service
            and custom.get("slo_name") == slo_name
        ):
            # Read the window's own raw_breach, do NOT re-derive it. The
            # post-hysteresis `breach` flag is a catch-22 — it needs the
            # threshold already met — but re-deriving from current_value and
            # target needs the query_kind a stored verdict does not carry,
            # and the arithmetic that was here compared a 0-1 rate against a
            # 0-100 target, so it never counted a judgment window at all.
            #
            # Verdicts written before opensrm-fxln have no raw_breach and
            # stop the count. That costs one restarted hysteresis window per
            # SLO at upgrade; guessing their breach state would cost worse.
            if custom.get("raw_breach") is True:
                count += 1
            else:
                break
    return count


async def evaluate_slos(
    prometheus_url: str,
    slos: list[SLODefinition],
    verdict_store,
    hysteresis_threshold: int = 3,
) -> list[EvaluationResult]:
    """Evaluate all SLOs against Prometheus and return results.

    Uses the verdict store to determine consecutive breach count for hysteresis.
    """
    from nthlayer_common.verdicts import VerdictFilter

    results: list[EvaluationResult] = []

    # How far back to read. A flat limit=20 starved the counter: one cycle
    # over N SLOs writes N verdicts, so once a run covered 20 SLOs the
    # window held less than a single full cycle, `consecutive` could never
    # pass 1, and the threshold was unreachable — the same dead end the
    # raw_breach fix closed, arrived at by pagination instead of arithmetic.
    # It became reachable when load_specs went from yielding zero SLOs on a
    # v2 manifest to yielding all of them.
    #
    # NOT scoped with VerdictFilter.subject_service: measure writes the
    # service into subject.ref and leaves subject.service None, so that
    # filter matches nothing. Setting it now would scope the query to
    # verdicts written after this change and silently shorten history for
    # every SLO already running. count_consecutive_breaches filters on
    # ref + slo_name itself; this only has to fetch a window wide enough to
    # contain the answer.
    #
    # Wide enough = threshold cycles of every SLO in the run, plus headroom
    # for other writers of subject_type="evaluation" under this same
    # producer_system (tiering/promotion is one).
    history_limit = (hysteresis_threshold + 1) * max(len(slos), 1) * 2

    async with httpx.AsyncClient() as client:
        for slo in slos:
            if slo.query_kind == "not_evaluable":
                # E3's no_data_source: there is nothing to query, for one of
                # two causes. A classical kind generate writes no error
                # budget for, or a judgment SLO whose window or name the
                # ratio contract refused (warned at load, with the reason).
                # The CLI reports it; nothing to count toward hysteresis.
                logger.info(
                    "%s/%s is not evaluable (no_data_source): nothing to query",
                    slo.service, slo.slo_name,
                )
                continue
            current_value = await query_prometheus(client, prometheus_url, slo.query)
            if current_value is None:
                if slo.query_kind == "error_budget":
                    # Not debug: for a classical SLO this is usually not a
                    # scrape gap but a budget generate chose not to write (an
                    # objective or latency bound it cannot trust), or rules
                    # older than generate 4.1.0, and the SLO is then never
                    # evaluated. WARNING because workers configures no
                    # logging, so stdlib shows nothing below it; the CLI also
                    # lists the SLO as NO DATA.
                    logger.warning(
                        "No error budget value for %s/%s; not evaluated "
                        "(Prometheus did not answer, or the series is missing: "
                        "generate skips a budget whose objective or latency "
                        "bound it cannot trust, and before 4.1.0 wrote only "
                        "availability budgets)",
                        slo.service, slo.slo_name,
                    )
                else:
                    # Debug, by the opensrm-zo0o ruling: a judgment query
                    # with nothing to read is often ordinary (no decisions
                    # in the window, or no reversal yet), though it is also
                    # what an exporter that does not write the series looks
                    # like. The CLI lists the SLO as NO DATA either way, so
                    # it is not lost.
                    logger.debug("No data for %s/%s, skipping", slo.service, slo.slo_name)
                continue

            # Dispatch on the kind of number the query returns, decided by
            # _query_for when it built the query. Never on the SLO's name or
            # type: in v2 metadata.name is author-chosen, and 2 of the 5
            # V2_JUDGMENT_SLO_TYPES have no builder, so both are the wrong
            # question to ask about a value's units (opensrm-fxln).
            if slo.query_kind == "judgment_rate":
                # Prometheus returns a 0.0-1.0 RATE; the target is a 0-100
                # SLI (hard rule 1), and the SLI is the rate's inverse:
                # reversal_rate 98.5 means "at least 98.5% not reversed".
                #
                # measure/worker.py:242 scales WITHOUT inverting, correctly:
                # it reads get_sli_value(indicator_query), already an SLI.
                # The inversion belongs to _query_for's synthesised
                # overrides/decisions ratio, not to judgment SLOs at large.
                sli_pct = (1.0 - current_value) * 100
                raw_breach = sli_pct < slo.target
            elif slo.query_kind == "error_budget":
                # The error budget is signed — negative is overspent.
                # The target is not consulted; it is baked into the rule.
                raw_breach = current_value < 0.0
            else:
                # "ratio", for a judgment SLO's declared query or a type
                # with no builder: either way a 0-1 good-ratio SLI against a
                # 0-100 target, so it scales but does not invert — the same
                # arithmetic as worker.py:242. Comparing the two conventions
                # directly, as this branch used to, breaches every window.
                raw_breach = current_value * 100 < slo.target

            # Get consecutive breach count from verdict store
            recent = verdict_store.query(VerdictFilter(
                producer_system="nthlayer-measure",
                subject_type="evaluation",
                limit=history_limit,
            ))
            # Sort newest first
            recent.sort(key=lambda v: v.timestamp, reverse=True)
            consecutive = count_consecutive_breaches(recent, slo.service, slo.slo_name)

            if raw_breach:
                consecutive += 1
            else:
                consecutive = 0

            # Hysteresis: judgment SLOs only breach after N consecutive windows
            if slo.slo_type == "judgment":
                breach = consecutive >= hysteresis_threshold
            else:
                # Traditional SLOs: Prometheus `for` duration handles hysteresis
                breach = raw_breach

            results.append(EvaluationResult(
                service=slo.service,
                slo_name=slo.slo_name,
                slo_type=slo.slo_type,
                target=slo.target,
                current_value=current_value,
                breach=breach,
                consecutive=consecutive,
                raw_breach=raw_breach,
            ))

    return results
