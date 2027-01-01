# src/nthlayer_respond/safe_actions/registry.py
"""Safe action registry — closed callable registry with cooldown persistence."""
from __future__ import annotations

import inspect
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog

from nthlayer_workers.respond.types import IncidentContext

logger = structlog.get_logger(__name__)


@dataclass
class SafeAction:
    """A pre-approved action the remediation agent may execute."""

    name: str
    description: str              # included in remediation agent's prompt
    target_type: str              # "service", "agent", "feature_flag", "arbiter"
    requires_approval: bool       # model can escalate, never downgrade
    cooldown_seconds: int
    handler: Callable             # async (target, context, **kwargs) -> dict
    blast_radius_check: Callable | None = None  # (target, topology_dict) -> bool
    # True when the handler only logs what it would do (``binding: stub`` in
    # the policy). A stub's success is not an execution: the worker never
    # runs one for an approved action [opensrm-zcup].
    stub: bool = False


class SafeActionRegistry:
    """Closed registry of safe actions with cooldown tracking.

    Actions are registered at startup.  Unknown names fail with KeyError at
    both get() and execute() time — no runtime eval of arbitrary names.

    Cooldowns are kept in one of two places. With ``cooldown_store_path``
    (the respond CLI) they are a local SQLite file. Without one (the worker)
    they are the ``cooldowns`` mapping, ``{action name: {target: epoch
    seconds}}``, which the registry updates in place and its owner persists:
    the worker keeps it in respond's component_state in core, so a restart
    does not forget a recent execution [opensrm-zcup].
    """

    def __init__(
        self,
        cooldown_store_path: str | None = None,
        *,
        cooldowns: dict[str, dict[str, float]] | None = None,
    ) -> None:
        if cooldown_store_path is not None and cooldowns is not None:
            raise ValueError("pass cooldown_store_path or cooldowns, not both")
        self._actions: dict[str, SafeAction] = {}
        self._db_path = cooldown_store_path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._cooldowns = cooldowns if cooldowns is not None else {}
        if cooldown_store_path is not None:
            self._conn = sqlite3.connect(cooldown_store_path, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._init_db()

    # ------------------------------------------------------------------ #
    # DB                                                                   #
    # ------------------------------------------------------------------ #

    def _init_db(self) -> None:
        assert self._conn is not None
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cooldown_log (
                    action_name TEXT NOT NULL,
                    target       TEXT NOT NULL,
                    executed_at  REAL NOT NULL,
                    PRIMARY KEY (action_name, target)
                )
                """
            )
            self._conn.commit()

    def _record_execution(self, name: str, target: str) -> None:
        if self._conn is None:
            self._cooldowns.setdefault(name, {})[target] = time.time()
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cooldown_log (action_name, target, executed_at)
                VALUES (?, ?, ?)
                ON CONFLICT(action_name, target) DO UPDATE SET executed_at=excluded.executed_at
                """,
                (name, target, time.time()),
            )
            self._conn.commit()

    def _last_executed_at(self, name: str, target: str) -> float | None:
        if self._conn is None:
            return self._cooldowns.get(name, {}).get(target)
        with self._lock:
            row = self._conn.execute(
                "SELECT executed_at FROM cooldown_log WHERE action_name=? AND target=?",
                (name, target),
            ).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------ #
    # Public API                                                           #
    # ------------------------------------------------------------------ #

    def register(self, action: SafeAction) -> None:
        """Register an action at startup."""
        self._actions[action.name] = action
        logger.debug("Registered safe action", action_name=action.name)

    def get(self, name: str) -> SafeAction:
        """Return the action by name; raises KeyError if not registered."""
        try:
            return self._actions[name]
        except KeyError:
            raise KeyError(f"Unknown safe action: {name!r}") from None

    def list_actions(self) -> list[dict]:
        """Return [{name, description}, ...] for use in agent prompts."""
        return [
            {"name": a.name, "description": a.description}
            for a in self._actions.values()
        ]

    def check_cooldown(self, name: str, target: str) -> bool:
        """Return True if the cooldown period has elapsed (safe to execute)."""
        action = self.get(name)
        if action.cooldown_seconds == 0:
            return True
        last = self._last_executed_at(name, target)
        if last is None:
            return True
        elapsed = time.time() - last
        return elapsed >= action.cooldown_seconds

    async def execute(
        self,
        name: str,
        target: str,
        context: IncidentContext,
        **kwargs,
    ) -> dict:
        """Validate, check cooldown, check blast radius, call handler, log.

        Returns {"success": bool, "detail": str, "verified": bool | None,
        "verification_detail": str | None, "timestamp": str}.
        Raises KeyError for unknown action names.
        Raises RuntimeError when cooldown or blast radius check fails.
        """
        action = self.get(name)  # KeyError propagates

        # Cooldown check
        if not self.check_cooldown(name, target):
            action_obj = self._actions[name]
            raise RuntimeError(
                f"Action {name!r} on target {target!r} is in cooldown "
                f"({action_obj.cooldown_seconds}s between executions)."
            )

        # Blast radius check
        if action.blast_radius_check is not None:
            allowed = action.blast_radius_check(target, context)
            if not allowed:
                raise RuntimeError(
                    f"blast radius check failed for action {name!r} on target {target!r}. "
                    "Action blocked to prevent over-broad impact."
                )

        # Call handler (supports both sync and async handlers)
        if inspect.iscoroutinefunction(action.handler):
            result = await action.handler(target, context, **kwargs)
        else:
            result = action.handler(target, context, **kwargs)

        # Record execution for cooldown tracking
        self._record_execution(name, target)

        timestamp = datetime.now(UTC).isoformat()
        logger.info(
            "Executed safe action %r on target %r at %s — success=%s",
            name, target, timestamp, result.get("success"),
        )

        # verified / verification_detail are the handler's verify check,
        # which the caller needs to count a run as done [opensrm-7vt9]:
        # missing (a handler with no check) reads as None, not verified.
        return {
            "success": result.get("success", False),
            "detail": result.get("detail", ""),
            "verified": result.get("verified"),
            "verification_detail": result.get("verification_detail"),
            "timestamp": timestamp,
        }


RUN_FAILED = "failed"
RUN_UNVERIFIED = "unverified"


def run_shortfall(result: dict) -> tuple[str, str] | None:
    """What keeps an executed action from counting as done: ``RUN_FAILED`` or
    ``RUN_UNVERIFIED``, and why ("" when a failed call gave no reason). None
    when it is done.

    Done means the call succeeded AND its verify check passed (actuation
    decision rule 2, opensrm-7vt9): a call that returned 200 and changed
    nothing is the case the check exists for, and a handler with no check
    (``verified`` None) is not verified [opensrm-hhyd].
    """
    if result.get("success") is not True:
        return RUN_FAILED, str(result.get("detail") or "")
    if result.get("verified") is not True:
        return RUN_UNVERIFIED, str(result.get("verification_detail") or "no verify check result")
    return None


def run_failure(result: dict) -> str | None:
    """``run_shortfall`` in a sentence, for a record a person reads."""
    shortfall = run_shortfall(result)
    if shortfall is None:
        return None
    kind, why = shortfall
    said = "Action failed" if kind == RUN_FAILED else "Action ran, not verified"
    return f"{said}: {why}" if why else said
