"""Correlate worker modules — session windows, topology drift, contract divergence.

Three modules implementing WorkerModule protocol:
- CorrelateSessionModule: event correlation via session windows (10s)
- CorrelateTopologyModule: declared vs observed topology from Tempo (1h)
- CorrelateContractModule: promised vs observed availability and latency from
  Prometheus (1h)
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from nthlayer_common.api_client import APIResult, CoreAPIClient
from nthlayer_common.cloudevents import wrap_assessment
from nthlayer_common.manifest.thresholds import duration_milliseconds

from nthlayer_workers.change_feed import (
    AUTONOMY_CHANGE,
    DRIFT_SIGNAL,
    QUALITY_BREACH,
    SLO_STATUS,
    ChangeFeed,
)
from nthlayer_workers.correlate.breaches import snapshot_breaches
from nthlayer_workers.correlate.session import (
    CorrelationDomain,
    SessionWindow,
    SessionWindowManager,
)
from nthlayer_workers.correlate.timestamps import parse_aware
from nthlayer_workers.correlate.types import EventType, SitRepEvent
from nthlayer_workers.derived_ids import derived_id, id_part, verdict_service
from nthlayer_workers.measure.adapters.prometheus import _classical_kind
from nthlayer_workers.observe.slo.collector import ServiceSLO, SLOMetricCollector, SLOResult
from nthlayer_workers.observe.worker import _extract_service_slos

logger = structlog.get_logger()

# Answers that say core read the snapshot and will never take it.
_REFUSED_FOR_GOOD = frozenset({400, 409, 422})
# Any other refusal may pass, but is not waited out for longer than this:
# the snapshots behind it wait too. respond has opened an incident for the
# breach by then. A core that cannot be reached is waited for.
_REFUSED_TOO_LONG_SECONDS = 300.0

_EVENT_TYPES = (QUALITY_BREACH, AUTONOMY_CHANGE, SLO_STATUS, DRIFT_SIGNAL)


@dataclass
class CorrelateSessionModule:
    """Session window-based event correlation.

    Each process_cycle():
    1. Reads new verdicts + assessments from core's change feed
    2. Converts to SitRepEvents, ingests into session windows
    3. Closes windows that hit their close conditions
    4. For each closed window, builds correlation_snapshot assessment
    5. Submits snapshots to core, and again next cycle those it did not take

    It runs on its interval only, not when the feed has a row: a breach closes
    its window in the cycle that reads it, so one cycle for each row would put
    the breaches of one incident in a snapshot each [opensrm-iibu].
    """

    client: CoreAPIClient
    gap_seconds: float = 60.0
    max_duration_seconds: float = 900.0
    # Deploy and config changes attached to each snapshot (opensrm-l6qh.3):
    # those in [first breach - lookback, first breach + skew].
    change_lookback_seconds: float = 1800.0
    change_skew_seconds: float = 60.0

    def __post_init__(self):
        self._manager = SessionWindowManager(
            gap_seconds=self.gap_seconds,
            max_duration_seconds=self.max_duration_seconds,
        )
        self._feed = ChangeFeed(self.client, _EVENT_TYPES, module=self.name)
        # time.monotonic() since when core has refused the oldest unsent snapshot.
        self._refused_since: float | None = None
        # Snapshots core has not taken yet, oldest first.
        self._unsent: list[dict] = []

    @property
    def name(self) -> str:
        return "correlate"

    async def restore_state(self, state: dict | None) -> None:
        """Restore the feed's position, unsent snapshots and open window
        metadata from component_state."""
        if not state:
            return
        if "feed" in state:
            self._feed.restore(state["feed"])
        else:
            for event_type in _EVENT_TYPES:
                self._feed.start_from(event_type, state.get("cursor"), state.get("seen"))
        self._unsent = list(state.get("unsent") or [])
        windows = state.get("windows", {})
        for key, metadata in windows.items():
            parts = key.split(":", 1)
            if len(parts) == 2:
                domain = CorrelationDomain(service=parts[0], environment=parts[1])
                self._manager.restore_window(domain, metadata)
                logger.info("correlate_window_restored", domain=str(domain))

    async def process_cycle(self) -> None:
        """One correlation cycle."""
        # Before any new one: respond opens incidents in the order core
        # stored their snapshots.
        await self._send_unsent()

        # 1. Read core's new events
        events = await self._read_events()

        # 2. Ingest into session windows
        for event in events:
            try:
                self._manager.ingest(event)
            except Exception:  # noqa: BLE001 - one event must not cost the others
                logger.exception("correlate_event_ingest_failed", event_id=event.id)

        # 3. Close ready windows (with no new event too: gap timeout)
        closed = self._manager.close_ready()

        # 4. Build and submit their snapshots
        if closed:
            await self._emit_snapshots(closed)

        # 5. Last: a window still open is saved without its events, which are
        # read again after a restart
        self._feed.settle({
            event.id for window in self._manager.open_windows.values() for event in window.events
        })

    async def get_state(self) -> dict:
        """Return the feed's position, unsent snapshots and open window
        metadata for persistence."""
        state: dict[str, Any] = {"feed": self._feed.state()}
        if self._unsent:
            state["unsent"] = list(self._unsent)
        state["windows"] = self._manager.to_state()
        return state

    async def _read_events(self) -> list[SitRepEvent]:
        """The verdicts and assessments not ingested yet, as events."""
        events = []
        for record_type, record in await self._feed.read():
            to_event = verdict_to_event if record_type.kind == "verdict" else assessment_to_event
            try:
                events.append(to_event(record))
            except Exception:  # noqa: BLE001 - one record must not cost the others
                logger.exception("correlate_record_unreadable", record_id=record["id"])
        # An event whose timestamp does not parse cannot be placed in a window.
        dated = [event for event in events if parse_aware(event.timestamp) is not None]
        if len(dated) < len(events):
            logger.warning("correlate_event_timestamps_unparseable", count=len(events) - len(dated))
        return dated

    async def _send_unsent(self) -> None:
        """Submit the snapshots core has not taken, oldest first, as they were
        built: core answers a repeat of one it stored as taken. Stops at one
        core did not take, unless it is given up. One that core holds with
        other content is done: a worker that ran this module before built it
        for the same breach, and that one stands [opensrm-vsgd]."""
        while self._unsent:
            assessment = self._unsent[0]
            try:
                result = await self.client.submit_assessment(
                    wrap_assessment(assessment, component="correlate"))
            except Exception as exc:  # noqa: BLE001 - e.g. httpx.DecodingError
                result = APIResult(ok=False, status_code=0, error=repr(exc))
            domain = assessment["data"]["domain"]
            domain_name = f"{domain['service']}:{domain['environment']}"
            if result.ok:
                logger.info(
                    "correlate_snapshot_emitted",
                    snapshot_id=assessment["id"],
                    domain=domain_name,
                    event_count=assessment["data"]["event_count"],
                    close_reason=assessment["data"]["window"]["close_reason"],
                )
            elif result.status_code == 409 and result.error == "duplicate":
                logger.info("correlate_snapshot_already_stored",
                            snapshot_id=assessment["id"], domain=domain_name)
            else:
                now = time.monotonic()
                if result.status_code == 0:  # no answer: not a refusal
                    self._refused_since = None
                elif self._refused_since is None:
                    self._refused_since = now
                dropped = result.status_code in _REFUSED_FOR_GOOD or (
                    self._refused_since is not None
                    and now - self._refused_since > _REFUSED_TOO_LONG_SECONDS)
                logger.warning(
                    "correlate_snapshot_submit_failed",
                    snapshot_id=assessment["id"],
                    domain=domain_name,
                    status_code=result.status_code,
                    error=result.error,
                    detail=result.detail,
                    dropped=dropped,
                    unsent=len(self._unsent) - dropped,
                )
                if not dropped:
                    return
            del self._unsent[0]
            self._refused_since = None

    async def _emit_snapshots(self, windows: list[SessionWindow]) -> None:
        """Build and submit the snapshots of closed windows, those with a
        breach first: respond waits 60 seconds for a breach's snapshot, so
        they are summarised at the same time, up to SUMMARIES_AT_ONCE."""
        from nthlayer_workers.correlate.summary import SUMMARIES_AT_ONCE

        windows = sorted(windows, key=lambda window: not window.has_trigger)
        for start in range(0, len(windows), SUMMARIES_AT_ONCE):
            built: list[tuple[dict, SessionWindow]] = []
            for window in windows[start:start + SUMMARIES_AT_ONCE]:
                if not window.events:
                    # Orphaned window from crash recovery with no re-fetched
                    # events. Skip rather than producing a phantom empty snapshot.
                    continue
                try:
                    built.append((await self._build_snapshot(window), window))
                except Exception:  # noqa: BLE001 - one window must not cost the others
                    logger.exception("correlate_snapshot_build_failed", domain=str(window.domain))
            await asyncio.gather(*(_summarise(*snapshot) for snapshot in built))
            self._unsent.extend(assessment for assessment, _ in built)
            await self._send_unsent()

    async def _build_snapshot(self, window: SessionWindow) -> dict:
        """The correlation_snapshot assessment of a closed window, without its
        summary."""
        now = datetime.now(UTC)
        reason = window.close_reason(now, self.gap_seconds, self.max_duration_seconds)

        # Verdict IDs of QUALITY_SCORE events that triggered this snapshot.
        # respond's open_from_snapshot reads parent_ids to anchor cases on a
        # verdict id (snapshots are assessments; assessment ids would 404 on
        # the bench's verdict-ancestors lineage walk).
        # See docs/superpowers/decisions/verdict-assessment-taxonomy-boundary.md
        # See docs/superpowers/decisions/eager-case-creation.md
        # Earliest first, so that the first, which respond derives the
        # incident's id from, does not depend on the order they were read in.
        events = sorted(window.events, key=_by_time)
        trigger_verdict_ids = [e.id for e in events if e.type == EventType.QUALITY_SCORE]
        first = _id_event(events)

        snapshot_data = {
            "domain": {
                "service": window.domain.service,
                "environment": window.domain.environment,
            },
            "window": {
                "opened_at": window.opened_at.isoformat(),
                "closed_at": now.isoformat(),
                "duration_seconds": (now - window.opened_at).total_seconds(),
                "close_reason": reason,
            },
            "event_count": len(window.events),
            "event_types": _count_by_type(window.events),
            "peak_severity": max((e.severity for e in window.events), default=0.0),
            "affected_services": sorted({e.service for e in window.events}),
            # "default" for v1.5 — assessments don't carry environment.
            # v2 adds "manifest" and "event" sources.
            "environment_source": "default",
            # parent_ids: triggering breach verdicts. Read by
            # respond.worker_helpers.open_from_snapshot for incident
            # context lineage and by respond's case-creation path for
            # the case's underlying_verdict anchor.
            "parent_ids": trigger_verdict_ids,
            # What broke and by how much, for respond's agents (opensrm-pf17.1).
            "breaches": snapshot_breaches(window.events),
        }

        # Deploy and config changes before the first breach (opensrm-l6qh.3).
        # Fail-open: a failed lookup gives an empty list and status "failed".
        from nthlayer_workers.correlate.change_lookup import lookup_change_candidates

        change_lookup = await lookup_change_candidates(
            self.client,
            services=[window.domain.service, *snapshot_data["affected_services"]],
            environment=window.domain.environment,
            anchor=_window_anchor(window),
            lookback_seconds=self.change_lookback_seconds,
            skew_seconds=self.change_skew_seconds,
        )
        snapshot_data.update(change_lookup.as_snapshot_fields())

        # The context the breached service's manifest gives (runbook,
        # documentation, the breached SLO's query), from the manifests the
        # change lookup read: no extra fetch [opensrm-tko8.4]. Never raises.
        from nthlayer_workers.correlate.context import snapshot_context

        snapshot_data["context"] = snapshot_context(
            change_lookup.manifests, snapshot_data["breaches"],
        )

        return {
            "id": derived_id(
                f"csn-{id_part(window.domain.service)}-{id_part(window.domain.environment)}",
                first.id),
            "created_at": now.isoformat(),
            "kind": "correlation_snapshot",
            "service": window.domain.service,
            "data": snapshot_data,
        }


async def _summarise(assessment: dict, window: SessionWindow) -> None:
    """P3-D.3: add the NL summary, None on any failure (5s timeout)."""
    from nthlayer_workers.correlate.summary import generate_summary

    summary = None
    try:
        summary = await generate_summary(assessment["data"], window.events)
    except Exception:  # noqa: BLE001 - a snapshot goes without its summary
        logger.exception("correlate_summary_raised", domain=str(window.domain))
    assessment["data"]["nl_summary"] = summary


# ---------------------------------------------------------------------------
# Event conversion
# ---------------------------------------------------------------------------


def verdict_to_event(verdict: dict) -> SitRepEvent:
    """Convert a core verdict dict to a SitRepEvent."""
    return SitRepEvent(
        id=verdict.get("id", "unknown"),
        timestamp=verdict.get("created_at", datetime.now(UTC).isoformat()),
        source=f"verdict:{verdict.get('type', 'unknown')}",
        type=EventType.QUALITY_SCORE if verdict.get("type") == "quality_breach" else EventType.VERDICT,
        service=verdict_service(verdict),
        environment=verdict.get("environment") or "production",
        severity=_severity_from_verdict(verdict),
        payload=verdict,
    )


def assessment_to_event(assessment: dict) -> SitRepEvent:
    """Convert a core assessment dict to a SitRepEvent."""
    return SitRepEvent(
        id=assessment.get("id", "unknown"),
        timestamp=assessment.get("created_at", datetime.now(UTC).isoformat()),
        source=f"assessment:{assessment.get('kind', 'unknown')}",
        type=EventType.METRIC_BREACH if _is_breach(assessment) else EventType.ALERT,
        service=assessment.get("service", "unknown"),
        # Assessments don't carry environment; default production.
        # Known limitation — v2 adds environment to assessment model.
        environment="production",
        severity=_severity_from_assessment(assessment),
        payload=assessment,
    )


def _severity_from_verdict(verdict: dict) -> float:
    """Extract severity 0.0-1.0 from a verdict."""
    # quality_breach is always high severity
    if verdict.get("type") == "quality_breach":
        return 0.9
    return 0.5


def _severity_from_assessment(assessment: dict) -> float:
    """Extract severity 0.0-1.0 from an assessment."""
    status = assessment.get("data", {}).get("status", "")
    return {
        "EXHAUSTED": 1.0,
        "CRITICAL": 0.8,
        "WARNING": 0.5,
        "HEALTHY": 0.1,
    }.get(status, 0.3)


def _is_breach(assessment: dict) -> bool:
    """Check if an assessment represents a breach condition."""
    status = assessment.get("data", {}).get("status", "")
    return status in ("EXHAUSTED", "CRITICAL")


def _count_by_type(events: list[SitRepEvent]) -> dict[str, int]:
    """Count events by type."""
    counts: dict[str, int] = {}
    for e in events:
        counts[e.type.value] = counts.get(e.type.value, 0) + 1
    return counts


def _id_event(events: list[SitRepEvent]) -> SitRepEvent:
    """The event a snapshot's id comes from: the first quality breach, else
    the first infrastructure breach, else the first event. ``events`` is
    earliest first.

    A window read again may hold newer events. While this event is the same,
    so is the id, and core keeps the snapshot it has [opensrm-vsgd].
    """
    for kind in (EventType.QUALITY_SCORE, EventType.METRIC_BREACH):
        for event in events:
            if event.type == kind:
                return event
    return events[0]


def _by_time(event: SitRepEvent) -> tuple[datetime, str]:
    """Sort key: by instant, then id. A time that does not parse goes last."""
    return parse_aware(event.timestamp) or datetime.max.replace(tzinfo=UTC), event.id


def _window_anchor(window: SessionWindow) -> datetime:
    """The earliest event timestamp in the window: the first breach.

    Naive timestamps read as UTC. Falls back to ``opened_at`` only when no
    event timestamp parses.
    """
    times = []
    for event in window.events:
        parsed = parse_aware(event.timestamp)
        if parsed is not None:
            times.append(parsed)
    return min(times, default=window.opened_at)


# ---------------------------------------------------------------------------
# CorrelateTopologyModule — declared vs observed topology from Tempo
# ---------------------------------------------------------------------------


@dataclass
class CorrelateTopologyModule:
    """Periodic topology drift detection.

    Compares declared dependencies (manifests) against observed
    service-to-service edges (Tempo traces). Produces topology_drift
    assessments when mismatches are found.

    No-op when trace_backend is None (Tempo not configured).
    """

    client: CoreAPIClient
    trace_backend: Any = None  # TempoTraceBackend or None
    _logged_no_backend: bool = False

    @property
    def _configured(self) -> bool:
        return self.trace_backend is not None

    @property
    def name(self) -> str:
        return "correlate.topology"

    async def restore_state(self, state: dict | None) -> None:
        pass

    async def process_cycle(self) -> None:
        if not self._configured:
            if not self._logged_no_backend:
                logger.info("topology_module_no_trace_backend")
                self._logged_no_backend = True
            return

        from nthlayer_workers.correlate.traces.topology import detect_topology_divergence

        # Fetch manifests
        result = await self.client.get_manifests()
        if not result.ok or not result.data:
            return

        manifests = result.data

        # Build declared deps from manifests
        declared_deps: dict[str, dict] = {}
        for m in manifests:
            service = m.get("name")
            if not service:
                continue
            deps = [d.get("name") for d in m.get("dependencies", []) if d.get("name")]
            declared_deps[service] = {"dependencies": deps}

        # Get trace evidence for all services
        service_names = list(declared_deps.keys())
        try:
            end = datetime.now(UTC)
            start = end - timedelta(hours=1)
            evidence = await self.trace_backend.get_trace_evidence(
                services=service_names,
                start=start,
                end=end,
            )
        except Exception:
            logger.warning("topology_trace_query_failed")
            return

        if not evidence or not evidence.services:
            return

        # Detect topology divergence
        divergence = detect_topology_divergence(evidence, declared_deps)

        # Check guarantee mismatches from edge data
        guarantee_mismatches = _check_guarantee_mismatches(manifests, evidence)

        has_drift = (
            divergence.declared_not_observed
            or divergence.observed_not_declared
            or guarantee_mismatches
        )

        if not has_drift:
            return

        # Emit one assessment per divergence (org-level)
        now = datetime.now(UTC)
        assessment = {
            "id": f"tdr-topology-{uuid.uuid4().hex[:8]}",
            "created_at": now.isoformat(),
            "kind": "topology_drift",
            "service": "__topology__",
            "data": {
                "declared_not_observed": [
                    {"source": s, "target": t}
                    for s, t in divergence.declared_not_observed
                ],
                "observed_not_declared": [
                    {"source": s, "target": t}
                    for s, t in divergence.observed_not_declared
                ],
                "guarantee_mismatches": guarantee_mismatches,
                "total_declared": sum(
                    len(v.get("dependencies", []))
                    for v in declared_deps.values()
                ),
                "total_observed": len({
                    (e.source_service, e.target_service)
                    for svc in evidence.services
                    for e in svc.callees
                }),
                "drift_detected": True,
            },
        }
        await self.client.submit_assessment(wrap_assessment(assessment, component="correlate"))

    async def get_state(self) -> dict:
        return {}


def _check_guarantee_mismatches(
    manifests: list[dict], evidence: Any
) -> list[dict]:
    """Check if observed edge metrics violate declared dependency guarantees."""
    # Build edge lookup from trace evidence
    edge_lookup: dict[tuple[str, str], Any] = {}
    for svc_profile in evidence.services:
        for edge in svc_profile.callees:
            edge_lookup[(edge.source_service, edge.target_service)] = edge

    mismatches: list[dict] = []
    for m in manifests:
        service = m.get("name")
        if not service:
            continue
        for dep in m.get("dependencies", []):
            dep_name = dep.get("name")
            if not dep_name:
                continue
            edge = edge_lookup.get((service, dep_name))
            if not edge:
                continue

            # Check availability (error rate)
            slo = dep.get("slo", {})
            if slo and isinstance(slo, dict):
                promised_avail = slo.get("availability")
                if promised_avail is not None and edge.request_count > 0:
                    observed_avail = 1.0 - (edge.error_count / edge.request_count)
                    if observed_avail < promised_avail:
                        mismatches.append({
                            "source": service,
                            "target": dep_name,
                            "metric": "availability",
                            "promised": promised_avail,
                            "observed": round(observed_avail, 6),
                            "tempo_window": "1h",
                        })

                promised_latency = slo.get("latency_p99")
                if promised_latency is not None and edge.request_count > 0:
                    # Parse "200ms" → 200.0
                    promised_ms = _parse_latency_ms(promised_latency)
                    if promised_ms is not None and edge.p99_latency_ms > promised_ms:
                        mismatches.append({
                            "source": service,
                            "target": dep_name,
                            "metric": "latency_p99",
                            "promised": promised_latency,
                            "observed": f"{edge.p99_latency_ms:.0f}ms",
                            "tempo_window": "1h",
                        })

    return mismatches


def _parse_latency_ms(latency_str: str) -> float | None:
    """Parse latency string like '200ms' or '1s' to milliseconds. For the topology
    check only: a contract's promise is read with common's duration_milliseconds."""
    s = latency_str.strip().lower()
    if s.endswith("ms"):
        try:
            return float(s[:-2])
        except ValueError:
            return None
    if s.endswith("s"):
        try:
            return float(s[:-1]) * 1000
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# CorrelateContractModule — promised vs observed from Prometheus
# ---------------------------------------------------------------------------


# Why a promise could not be judged, in ``contract_promise_not_judged``.
NO_AVAILABILITY_SLO = "no availability SLO"
NO_LATENCY_SLO = "no latency SLO"
# After a latency SLO's name.
NO_LATENCY_BOUND = ("no latency bound: its manifest has no latency-threshold annotation, "
                    "or nthlayer-core is older than 5.9.0")
# generate's rule counts no fast requests, not no data, when the histogram has no
# bucket at the bound: a share of 0 is then not a measurement.
NO_FAST_REQUESTS = "no request within {:.15g}ms, or the histogram has no bucket there"
# The share of requests a p99 promise is about.
_P99 = 0.99
# Digits kept of a good ratio. It is worked back from an error budget, which
# loses the last few to rounding.
_RATIO_PLACES = 9


@dataclass
class CorrelateContractModule:
    """Periodic contract divergence detection.

    Compares what each service promises its callers (``contracts`` in the
    manifest) with what Prometheus measured, and writes a contract_divergence
    assessment for each contract that is broken.

    The measured side is observe's reading of the error budget generate writes
    for each SLO: the good ratio over the SLO's own window [opensrm-rgab5]. An
    SLO's own query is not used, as it is often a rate over five minutes. An
    availability promise is compared with that ratio, and a latency promise with
    the share of requests within a latency SLO's bound [opensrm-wr7nr]. A promise
    the readings cannot settle is logged, and never reported as broken.
    """

    client: CoreAPIClient
    prometheus_url: str
    # Kept across cycles, as it remembers what it has warned about.
    _collector: SLOMetricCollector = field(init=False)

    def __post_init__(self) -> None:
        self._collector = SLOMetricCollector(self.prometheus_url)

    @property
    def name(self) -> str:
        return "correlate.contract"

    async def restore_state(self, state: dict | None) -> None:
        pass

    async def process_cycle(self) -> None:
        result = await self.client.get_manifests()
        if not result.ok or not result.data:
            return

        for manifest in result.data:
            service = manifest.get("name")
            if not service or not manifest.get("contracts"):
                continue
            try:
                await self._check_service_contracts(service, manifest)
            except Exception:
                logger.warning("contract_check_failed", service=service, exc_info=True)

    async def _check_service_contracts(self, service: str, manifest: dict) -> None:
        """Check all contracts for a single service."""
        availability_readings: list[SLOResult] | None = None
        latency_readings: list[tuple[float | None, SLOResult]] | None = None
        for contract in manifest["contracts"]:
            name, promise = contract["name"], contract["promise"]
            divergences: list[dict] = []

            promised = promise.get("availability")
            if promised is not None and not _is_ratio(promised):
                logger.warning("contract_availability_not_ratio",
                               service=service, contract=name, value=promised)
            elif promised is not None:
                if availability_readings is None:
                    availability_readings = await self._collector.collect(
                        _slos_of_kind(manifest, "availability"))
                broken, not_judged_reason = _judge_availability(promised, availability_readings)
                if broken is not None:
                    divergences.append(broken)
                elif not_judged_reason is not None:
                    _log_not_judged(service, name, "availability", not_judged_reason)

            promised = promise.get("latency_p99")
            promised_ms = None
            if promised is not None:
                try:
                    promised_ms = duration_milliseconds(promised)
                except ValueError:
                    logger.warning("contract_latency_not_duration",
                                   service=service, contract=name, value=promised)
            if promised_ms is not None:
                if latency_readings is None:
                    latency_readings = await self._read_latencies(manifest)
                broken, not_judged_reason = _judge_latency(
                    promised, promised_ms, latency_readings)
                if broken is not None:
                    divergences.append(broken)
                elif not_judged_reason is not None:
                    _log_not_judged(service, name, "latency_p99", not_judged_reason)

            if not divergences:
                continue

            assessment = {
                "id": f"cdv-{id_part(service)}-{uuid.uuid4().hex[:8]}",
                "created_at": datetime.now(UTC).isoformat(),
                "kind": "contract_divergence",
                "service": service,
                "data": {
                    "contract_name": name,
                    "divergences": divergences,
                    # Those not judged too: the rest were not all kept.
                    "total_promises": sum(1 for k in ("availability", "latency_p99")
                                          if promise.get(k) is not None),
                    "divergence_count": len(divergences),
                },
            }
            result = await self.client.submit_assessment(wrap_assessment(assessment, component="correlate"))
            if not result.ok:
                logger.warning(
                    "contract_divergence_submit_failed",
                    service=service,
                    error=result.error,
                )

    async def _read_latencies(self, manifest: dict) -> list[tuple[float | None, SLOResult]]:
        """Each latency SLO of the manifest: its bound in milliseconds, None when
        core serves none, and its reading."""
        slos = _slos_of_kind(manifest, "latency")
        readings = await self._collector.collect(slos)
        return [(s.slo.threshold_ms, r) for s, r in zip(slos, readings, strict=True)]

    async def get_state(self) -> dict:
        return {}


def _is_ratio(value: object) -> bool:
    """Whether a promised availability is a number from 0 to 1. common refuses
    any other in a v2 manifest; from an srm/v1 one (deprecated) it is kept as
    written, a percentage say, and core serves it so."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1


def _slos_of_kind(manifest: dict, kind: str) -> list[ServiceSLO]:
    """The manifest's SLOs of *kind* (availability, latency), by type and whatever
    their name, as common's ``validate_contracts`` selects them. A judgment SLO
    has the availability type too, and is not one. One with no type and the kind
    in its name is kept: the collector refuses to read it, and the log then
    names it."""
    return [s for s in _extract_service_slos([manifest])
            if not s.slo.judgment_type and _classical_kind(s.slo) == kind]


def _judge_availability(
    promised: float, readings: list[SLOResult]
) -> tuple[dict | None, str | None]:
    """``(divergence, None)`` when the promise is broken, ``(None, reason)``
    when it could not be judged, ``(None, None)`` when it is kept.

    One SLO that reads below *promised* breaks it, whatever the others say, and
    the lowest is reported; to call it kept, all of them must have been read."""
    if not readings:
        return None, NO_AVAILABILITY_SLO
    read = [(round(r.current_sli / 100, _RATIO_PLACES), r)
            for r in readings if r.current_sli is not None]
    if read:
        observed, lowest = min(read, key=lambda pair: pair[0])
        if observed < promised:
            return {
                "metric": "availability",
                "promised": promised,
                "observed": observed,
                "slo": lowest.name,
                "window": lowest.window,
            }, None
    unread = [f"{r.name}: {r.error}" for r in readings if r.current_sli is None]
    return None, "; ".join(unread) or None


def _judge_latency(
    promised: str, promised_ms: float, readings: list[tuple[float | None, SLOResult]]
) -> tuple[dict | None, str | None]:
    """As ``_judge_availability``, for "99% of requests finish within *promised*",
    with each latency SLO's bound in milliseconds beside its reading.

    A latency SLO says which share of requests finished within its own bound. It
    breaks the promise when the bound is the promise or longer, and fewer than
    99% made even that. It shows the promise kept when the bound is the promise
    or shorter, and 99% made it. Any other reading says nothing about the promise
    [opensrm-wr7nr].

    One SLO that breaks it is enough, and the lowest share is reported; to call it
    kept, all of them must have been read."""
    if not readings:
        return None, NO_LATENCY_SLO
    breaking: list[tuple[float, float, SLOResult]] = []
    kept = unread = False
    reasons: list[str] = []
    for bound, reading in readings:
        if reading.current_sli is None:
            unread = True
            reasons.append(f"{reading.name}: {reading.error}")
            continue
        if bound is None:
            reasons.append(f"{reading.name}: {NO_LATENCY_BOUND}")
            continue
        share = round(reading.current_sli / 100, _RATIO_PLACES)
        if share <= 0:
            unread = True
            reasons.append(f"{reading.name}: {NO_FAST_REQUESTS.format(bound)}")
        elif share < _P99 and bound >= promised_ms:
            breaking.append((share, bound, reading))
        elif share >= _P99 and bound <= promised_ms:
            kept = True
        else:
            reasons.append(f"{reading.name}: {share * 100:.9g}% within {bound:.15g}ms")
    if breaking:
        share, bound, lowest = min(breaking, key=lambda b: b[0])
        return {
            "metric": "latency_p99",
            "promised": promised,
            # The share of requests, not a latency: no SLO measures the p99 itself.
            "observed": share,
            "within_ms": bound,
            "slo": lowest.name,
            "window": lowest.window,
        }, None
    if kept and not unread:
        return None, None
    return None, "; ".join(reasons)


def _log_not_judged(service: str, contract: str, metric: str, reason: str) -> None:
    logger.info("contract_promise_not_judged",
                service=service, contract=contract, metric=metric, reason=reason)
