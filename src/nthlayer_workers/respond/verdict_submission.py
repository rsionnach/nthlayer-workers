"""Worker-mode verdict submission to core (P3-E.1).

Wraps a Verdict dataclass in a CloudEvents v1.0 envelope and submits it to
core via CoreAPIClient. A submission failure is logged, metered and returned,
never raised. The agent then keeps the verdict with its incident, which waits
until core has it [opensrm-nn18m].
"""
from __future__ import annotations

from enum import Enum

import httpx
import structlog
from nthlayer_common.api_client import CoreAPIClient
from nthlayer_common.cloudevents import wrap_verdict
from nthlayer_common.metrics import errors_total
from nthlayer_common.verdicts import Verdict, to_dict

logger = structlog.get_logger(__name__)

# ``IncidentContext.metadata`` key: the verdicts core has not taken yet, by the
# role of the agent whose they are.
UNSENT_VERDICTS = "unsent_verdicts"

# The answers by which core refuses the verdict itself, so that sending it
# again cannot help: not JSON or a bad envelope, too large, not a valid verdict.
# Any other failure may pass, a refused token's too: an operator can fix it.
_REFUSALS = frozenset({400, 413, 422})


class Submission(Enum):
    STORED = "stored"
    # Core holds another verdict under this derived id: an earlier run of the
    # same step wrote it, and it stands [opensrm-vsgd].
    ALREADY_STORED = "already_stored"
    # Core could not take it now, and may later.
    FAILED = "failed"
    # Core will never take it.
    REFUSED = "refused"

    @property
    def in_core(self) -> bool:
        return self in (Submission.STORED, Submission.ALREADY_STORED)


class StepMustWait(Exception):
    """The incident waits and runs the step again next cycle, rather than go on
    from an answer core does not hold."""


class StoredVerdictUnreadable(StepMustWait):
    """Core holds this step's verdict but it could not be read."""


class VerdictNotStored(StepMustWait):
    """Core could not take this step's verdict. It is kept in
    ``metadata[UNSENT_VERDICTS]``."""


class VerdictRefused(Exception):
    """Core will never take this verdict."""


async def submit_verdict_to_core(
    client: CoreAPIClient,
    verdict: Verdict,
    *,
    deployment_id: str | None = None,
) -> Submission:
    """Submit a verdict to core via the CloudEvents-wrapped /verdicts endpoint.

    The caller adds the verdict to ``verdict_chain`` only when it is
    ``in_core``, so ``verdict_chain[-1]`` always references a verdict that
    exists there; otherwise consumers walking ancestry via ``parent_ids`` would
    dead-end on dangling references.

    Failures are logged and counted; this function never raises. Operator
    visibility comes from the errors_total Prometheus metric
    (component="respond", error_type="verdict_submit").
    """
    envelope = wrap_verdict(
        to_dict(verdict),
        component="respond",
        deployment_id=deployment_id,
    )
    # Submit full envelope; core auto-detects and unwraps.
    # See docs/superpowers/decisions/envelope-contract-auto-detect-to-mandatory.md
    try:
        result = await client.submit_verdict(envelope)
    except httpx.HTTPError as exc:  # the client answers for some, not a dropped connection
        logger.warning("respond_verdict_submit_failed", verdict_id=verdict.id,
                       status_code=None, error=repr(exc))
        errors_total.labels(component="respond", error_type="verdict_submit").inc()
        return Submission.FAILED
    if result.error == "duplicate":
        logger.warning("respond_verdict_already_stored", verdict_id=verdict.id)
        return Submission.ALREADY_STORED
    if not result.ok:
        logger.warning(
            "respond_verdict_submit_failed",
            verdict_id=verdict.id,
            status_code=result.status_code,
            error=result.error,
        )
        errors_total.labels(component="respond", error_type="verdict_submit").inc()
        return Submission.REFUSED if result.status_code in _REFUSALS else Submission.FAILED
    return Submission.STORED
