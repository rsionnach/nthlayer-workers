"""Deterministic context for correlation snapshots (opensrm-tko8.4).

When a window closes, the context its breaches need is resolved from the
breached service's manifest by fixed rules, and stored on the snapshot beside
``breaches`` so what was on the table when a decision was made is in core.
Design: nthlayer/docs/superpowers/specs/2026-12-16-deterministic-context-design.md.

One item::

    {kind, title, ref, source, applies_to: {service, slo}}

The rules (v1), per breach on the manifest's service:

1. ``ownership.runbook``: one ``runbook`` item, service-wide (``slo`` None).
2. ``ownership.documentation``: one ``documentation`` item, service-wide.
3. the breached SLO's ``indicator_query``: one ``slo_query`` item for that SLO.

A field that is absent gives no item; two breaches on one service give each
service-wide item once, and each SLO's query once. Changes are not copied in
(they stay in ``change_candidates``), and only the breached service's own
pointers are read, never a dependency's.

The manifest is the dict core serves at ``GET /manifests/{service}``
(nthlayer-core ``catalogue.manifest_to_dict``): ``ownership`` holds only the
pointers set, and an SLO carries ``indicator_query`` only when its parser set
one.
"""
from __future__ import annotations

from typing import Any

import structlog
from nthlayer_common.changes import normalize_service_ref

logger = structlog.get_logger()

KIND_RUNBOOK = "runbook"
KIND_DOCUMENTATION = "documentation"
KIND_SLO_QUERY = "slo_query"

# (ownership key, kind, title), in the order the items are listed.
_SERVICE_WIDE = (
    ("runbook", KIND_RUNBOOK, "Runbook"),
    ("documentation", KIND_DOCUMENTATION, "Documentation"),
)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _service_of(value: Any) -> str | None:
    name = _text(value)
    return normalize_service_ref(name) if name else None


def resolve_context(manifest: dict | None, breaches: list[dict]) -> list[dict]:
    """The context items ``manifest`` gives for the breaches on its service.

    Pure: reads only its arguments, never raises on a malformed manifest or
    breach (an unusable field gives no item), and returns ``[]`` when
    ``manifest`` is ``None`` (unreadable) or no breach is on its service.
    Service-wide items come first, then one ``slo_query`` item per breached
    SLO in breach order.
    """
    if not isinstance(manifest, dict):
        return []
    service = _service_of(manifest.get("name"))
    if service is None:
        return []
    on_service = [
        b for b in breaches if isinstance(b, dict) and _service_of(b.get("service")) == service
    ]
    if not on_service:
        return []

    items: list[dict] = []
    ownership = _mapping(manifest.get("ownership"))
    for key, kind, title in _SERVICE_WIDE:
        ref = _text(ownership.get(key))
        if ref is not None:
            items.append(_item(kind, title, ref, f"manifest:ownership.{key}", service, None))

    queries: dict[str, str] = {}
    slos = manifest.get("slos")
    for slo in slos if isinstance(slos, list) else []:
        slo = _mapping(slo)
        name, query = _text(slo.get("name")), _text(slo.get("indicator_query"))
        if name is not None and query is not None:
            queries.setdefault(name, query)
    seen: set[str] = set()
    for breach in on_service:
        slo_name = _text(breach.get("slo"))
        if slo_name is None or slo_name in seen or slo_name not in queries:
            continue
        seen.add(slo_name)
        items.append(_item(
            KIND_SLO_QUERY, f"SLO query: {slo_name}", queries[slo_name],
            "manifest:slos.indicator_query", service, slo_name,
        ))
    return items


def _item(kind: str, title: str, ref: str, source: str, service: str, slo: str | None) -> dict:
    return {
        "kind": kind,
        "title": title,
        "ref": ref,
        "source": source,
        "applies_to": {"service": service, "slo": slo},
    }


def breached_services(breaches: list[dict]) -> list[str]:
    """Each service a breach names, normalized, in first-breach order."""
    services: list[str] = []
    for breach in breaches:
        service = _service_of(breach.get("service")) if isinstance(breach, dict) else None
        if service is not None and service not in services:
            services.append(service)
    return services


def snapshot_context(manifests: dict[str, dict | None], breaches: list[dict]) -> list[dict]:
    """The snapshot's ``context``: each breached service's items, in order.

    ``manifests`` is what the change lookup read (normalized service name to
    the manifest, or ``None`` when it could not be read), so no manifest is
    fetched twice. The keys agree with each manifest's ``name``: core looks a
    manifest up by its exact name, and both sides are normalized.

    - A breached service whose manifest was read and could not be used
      (``None``) gives no items and a counted, logged miss
      (``errors_total{component="correlate", error_type="context_manifest"}``).
    - One the lookup never read (it failed first, and has counted that as
      ``change_lookup``) gives no items and one log line for the snapshot,
      not a miss per service.
    - Anything else that goes wrong gives no context, a
      ``correlate_context_failed`` log and
      ``errors_total{..., error_type="context_failed"}``.

    Never raises: context never fails a snapshot.
    """
    try:
        items: list[dict] = []
        not_read: list[str] = []
        for service in breached_services(breaches):
            if service not in manifests:
                not_read.append(service)
                continue
            manifest = manifests[service]
            if not isinstance(manifest, dict):
                logger.warning("correlate_context_manifest_unavailable", service=service)
                _count("context_manifest")
                continue
            items.extend(resolve_context(manifest, breaches))
        if not_read:
            logger.info("correlate_context_manifests_not_read", services=not_read)
        return items
    except Exception as exc:  # noqa: BLE001 - fail-open: never block the snapshot
        logger.warning(
            "correlate_context_failed", error=str(exc), error_class=type(exc).__name__,
        )
        _count("context_failed")
        return []


def _count(error_type: str) -> None:
    try:
        from nthlayer_common.metrics import errors_total

        errors_total.labels(component="correlate", error_type=error_type).inc()
    except Exception:  # noqa: BLE001 - metrics infra may not be configured
        pass
