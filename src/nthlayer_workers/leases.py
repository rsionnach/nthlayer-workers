"""A module's lease in core: one process runs a module at a time [opensrm-6aww].

Decision: workers-module-leases.md in the front door
(nthlayer/docs/superpowers/decisions/).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field

import structlog
from nthlayer_common.api_client import APIResult, CoreAPIClient

logger = structlog.get_logger()

# The first nthlayer-core with /leases/{name}.
LEASES_SINCE_CORE = "5.3.0"


def new_holder(instance_id: str) -> str:
    """A holder name no other process has. Core takes a repeat by the same
    holder as a renewal, so two processes with one ``--instance-id`` would
    otherwise both hold the lease."""
    return f"{instance_id}/{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True)
class LeaseTimes:
    """In seconds. Core frees a lease ``ttl`` after the last renewal reached
    it. A module stops sooner, ``stop_after`` its last good renewal was sent:
    before core lets another process in, without comparing the two clocks."""

    ttl: int = 30
    stop_after: float = 25.0
    renew_every: float = 10.0
    # How soon a failed renewal, or a standby, asks again; and how long core
    # has to answer.
    retry_every: float = 5.0


@dataclass
class ModuleLease:
    """Takes, renews and gives up one module's lease."""

    client: CoreAPIClient
    module: str
    holder: str
    times: LeaseTimes = LeaseTimes()

    # Who has it, when core last said that another holder does.
    other_holder: str | None = field(default=None, init=False)
    # time.monotonic() at which this process stops, or None while not held.
    _stop_at: float | None = field(default=None, init=False)
    _lost: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _lost_because: str = field(default="", init=False)

    @property
    def name(self) -> str:
        return f"workers:{self.module}"

    @property
    def held(self) -> bool:
        return self._stop_at is not None and time.monotonic() < self._stop_at

    @property
    def current_holder(self) -> str | None:
        return self.holder if self.held else self.other_holder

    async def take(self) -> APIResult:
        """Ask for the lease; ``held`` says whether core gave it. The state of
        an earlier term is void: another holder may have run since."""
        self._stop_at = None
        self._lost = asyncio.Event()
        self._lost_because = ""
        sent = time.monotonic()
        result = await self._ask(self.times.retry_every)
        if result.ok:
            self._stop_at = sent + self.times.stop_after
        self._note_holder(result)
        return result

    async def keep(self) -> str:
        """Renew the lease until it is lost, and return why."""
        wait = self.times.renew_every
        while self.held:
            try:
                async with asyncio.timeout(min(wait, self._time_left())):
                    await self._lost.wait()
            except TimeoutError:
                pass
            if self.held:
                renewed = await self._renew()
                wait = self.times.renew_every if renewed else self.times.retry_every
        return self._lost_because or "not_renewed"

    async def confirm(self) -> bool:
        """Whether core says, now, that this process has held the lease
        without a gap. For a step that must not be done by two processes."""
        return self.held and await self._renew()

    async def release(self) -> None:
        """Give the lease up, so that another process need not wait it out.
        If core cannot be told, the lease expires."""
        if self._stop_at is None:
            return
        self._lose("released")
        try:
            result = await self.client.release_named_lease(self.name, self.holder)
        except Exception as exc:  # noqa: BLE001 - it expires instead
            logger.warning("lease_release_failed", lease=self.name, error=repr(exc))
            return
        if not result.ok and result.status_code != 404:  # 404: no one holds it
            logger.warning("lease_release_failed", lease=self.name,
                           status_code=result.status_code, error=result.error)

    async def _renew(self) -> bool:
        """Renew once. ``granted`` or a refusal from core ends the term; no
        answer leaves it to be asked again."""
        sent = time.monotonic()
        result = await self._ask(min(self.times.retry_every, self._time_left()))
        if not self.held:
            # The term ended while this was on its way, and stays ended: the
            # module may have stopped for it already.
            return False
        self._note_holder(result)
        if result.ok and result.data["status"] == "renewed":
            self._stop_at = max(self._stop_at, sent + self.times.stop_after)
            return True
        if result.ok:
            # Granted afresh: it had expired, and another may have held it.
            self._lose("lapsed")
        elif result.status_code == 409:
            self._lose("taken")
        else:
            logger.warning("lease_renewal_failed", lease=self.name,
                           status_code=result.status_code, error=result.error,
                           seconds_left=round(self._time_left(), 1))
        return False

    async def _ask(self, timeout: float) -> APIResult:
        try:
            async with asyncio.timeout(timeout):
                result = await self.client.acquire_named_lease(
                    self.name, self.holder, self.times.ttl)
        except Exception as exc:  # noqa: BLE001 - as in the runner's restore, some escape
            return APIResult(ok=False, status_code=0, error=repr(exc))
        if result.ok and not (isinstance(result.data, dict)
                              and result.data.get("status") in ("granted", "renewed")):
            # A proxy's page, say: no lease was given.
            return APIResult(ok=False, status_code=result.status_code, error="not_a_lease")
        return result

    def _note_holder(self, result: APIResult) -> None:
        held_elsewhere = result.status_code == 409 and isinstance(result.detail, dict)
        self.other_holder = result.detail.get("holder") if held_elsewhere else None

    def _time_left(self) -> float:
        return 0.0 if self._stop_at is None else max(0.0, self._stop_at - time.monotonic())

    def _lose(self, reason: str) -> None:
        self._stop_at = None
        self._lost_because = reason
        self._lost.set()
