"""Core's named leases for client doubles, with the answers nthlayer-core gives.

Source: nthlayer-core v5.6.5, ``Store.acquire_named_lease`` and
``release_named_lease`` (store.py) and ``post_lease`` / ``delete_lease``
(server.py): core's own clock, 200 ``granted`` or ``renewed``, 409
``lease_held`` naming the holder, 422 for a holder over 256 characters, 404
``not_found`` for a release of a lease no one holds. A lease is expired from the instant ``expires_at``.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

from nthlayer_common.api_client import APIResult


class CoreLeases:
    """The lease methods of CoreAPIClient, over a table shared by every client
    that is given the same ``leases``."""

    def __init__(self) -> None:
        self.leases: dict[str, tuple[str, float]] = {}  # name -> holder, expiry
        self.acquired: dict[str, str] = {}  # name -> acquired_at, kept by a renewal
        self.lease_calls: list[tuple[str, str]] = []  # (what core did, lease name)

    def holder_of(self, name: str) -> str | None:
        holder, expires_at = self.leases.get(name, ("", 0.0))
        return holder if expires_at > time.monotonic() else None

    def expire(self, name: str) -> None:
        """As if the TTL had passed."""
        holder, _ = self.leases[name]
        self.leases[name] = (holder, 0.0)

    def _refused(self, name: str) -> APIResult:
        self.lease_calls.append(("refused", name))
        return APIResult(ok=False, status_code=409, error="lease_held", detail={
            "name": name, "holder": self.leases[name][0], "expires_at": "2026-12-27T00:00:30.000000Z"})

    async def acquire_named_lease(self, name: str, holder: str, ttl_seconds: int) -> APIResult:
        if len(holder) > 256:
            return APIResult(ok=False, status_code=422, error="invalid_parameter",
                             detail={"param": "holder", "message": "at most 256 characters"})
        current = self.holder_of(name)
        if current not in (None, holder):
            return self._refused(name)
        status = "granted" if current is None else "renewed"
        self.leases[name] = (holder, time.monotonic() + ttl_seconds)
        if status == "granted":
            self.acquired[name] = datetime.now(UTC).isoformat()
        self.lease_calls.append((status, name))
        data: dict[str, Any] = {"name": name, "holder": holder, "status": status,
                                "acquired_at": self.acquired[name]}
        return APIResult(ok=True, status_code=200, data=data)

    async def release_named_lease(self, name: str, holder: str) -> APIResult:
        current = self.holder_of(name)
        if current is None:
            return APIResult(ok=False, status_code=404, error="not_found")
        if current != holder:
            return self._refused(name)
        del self.leases[name]
        self.lease_calls.append(("released", name))
        return APIResult(ok=True, status_code=200, data={"released": True, "name": name})


def mock_client() -> AsyncMock:
    """A mock CoreAPIClient that answers lease calls as core does. A bare
    AsyncMock's answer is not one the runner takes for a lease."""
    leases = CoreLeases()
    client = AsyncMock()
    client.acquire_named_lease = leases.acquire_named_lease
    client.release_named_lease = leases.release_named_lease
    return client
