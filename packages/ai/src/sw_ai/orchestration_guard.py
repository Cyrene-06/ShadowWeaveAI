"""Phase 5 orchestration governance: atomic budget ledger, checkpoint idempotency and fault fences.

Implements the reliability guarantees from ``docs/design/agent-design.md`` (§9, §10, §12, §13, §15.2):
- Atomic budget reservation (no parallel overspend; agents cannot raise caps).
- Idempotent ``operation_key`` & ``approval_id`` checkpoint replay (crash recovery never double-commits).
- Lease token fencing, cooperative cancellation at stage boundaries and ``graph_version`` compatibility.
- Bounded transient retry (429 / 5xx / timeout) accounted against the workflow budget.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from sw_contracts.validation import RuleError

WorkflowKind = Literal["full_creation", "local_edit", "reshoot_update", "review"]

DEFAULT_CALL_LIMITS: dict[WorkflowKind, int] = {
    "full_creation": 30,
    "local_edit": 6,
    "reshoot_update": 12,
    "review": 8,
}


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    max_calls: int = 30
    max_tokens: int = 120_000
    max_cost_cny: float = 5.0
    max_retries_per_call: int = 2

    @classmethod
    def for_kind(cls, kind: WorkflowKind, **overrides: Any) -> BudgetPolicy:
        return cls(max_calls=DEFAULT_CALL_LIMITS[kind], **overrides)


@dataclass(slots=True)
class BudgetReservation:
    reservation_id: int
    role: str
    reserved_tokens: int
    reserved_cost_cny: float
    settled: bool = False


class WorkflowBudgetLedger:
    """Thread-safe budget reservation and settlement ledger preventing concurrent overspend."""

    def __init__(self, policy: BudgetPolicy) -> None:
        self.policy = policy
        self._lock = threading.Lock()
        self._next_id = 1
        self.calls_used = 0
        self.tokens_used = 0
        self.cost_cny_used = 0.0
        self.unknown_cost_failures = 0
        self._pending_tokens = 0
        self._pending_cost_cny = 0.0
        self._events: list[dict[str, Any]] = []

    def reserve(
        self,
        *,
        role: str,
        estimated_tokens: int = 0,
        estimated_cost_cny: float = 0.0,
    ) -> BudgetReservation:
        with self._lock:
            if self.calls_used + 1 > self.policy.max_calls:
                raise RuleError("BUDGET_EXCEEDED", f"Workflow call cap ({self.policy.max_calls}) reached")
            if self.tokens_used + self._pending_tokens + estimated_tokens > self.policy.max_tokens:
                raise RuleError("BUDGET_EXCEEDED", f"Workflow token cap ({self.policy.max_tokens}) reached")
            if self.cost_cny_used + self._pending_cost_cny + estimated_cost_cny > self.policy.max_cost_cny:
                raise RuleError("BUDGET_EXCEEDED", f"Workflow cost cap ({self.policy.max_cost_cny}) reached")
            self.calls_used += 1
            self._pending_tokens += estimated_tokens
            self._pending_cost_cny += estimated_cost_cny
            res = BudgetReservation(
                reservation_id=self._next_id,
                role=role,
                reserved_tokens=estimated_tokens,
                reserved_cost_cny=estimated_cost_cny,
            )
            self._next_id += 1
            return res

    def settle(
        self,
        reservation: BudgetReservation,
        *,
        actual_tokens: int = 0,
        actual_cost_cny: float | None = 0.0,
        failed: bool = False,
    ) -> None:
        with self._lock:
            if reservation.settled:
                return
            reservation.settled = True
            self._pending_tokens = max(0, self._pending_tokens - reservation.reserved_tokens)
            self._pending_cost_cny = max(0.0, self._pending_cost_cny - reservation.reserved_cost_cny)
            self.tokens_used += max(0, actual_tokens)
            if actual_cost_cny is None:
                self.unknown_cost_failures += 1
            else:
                self.cost_cny_used = round(self.cost_cny_used + max(0.0, actual_cost_cny), 6)
            self._events.append(
                {
                    "reservation_id": reservation.reservation_id,
                    "role": reservation.role,
                    "actual_tokens": actual_tokens,
                    "actual_cost_cny": actual_cost_cny,
                    "failed": failed,
                }
            )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "calls_used": self.calls_used,
                "calls_remaining": max(0, self.policy.max_calls - self.calls_used),
                "tokens_used": self.tokens_used,
                "cost_cny_used": self.cost_cny_used,
                "unknown_cost_failures": self.unknown_cost_failures,
            }


@dataclass(slots=True)
class CheckpointGuard:
    """Enforces thread_id, graph_version, lease_token, cancellation and operation_key idempotency."""

    thread_id: str
    graph_version: str
    active_lease_token: str
    cancelled: bool = False
    completed_operations: dict[str, Any] = field(default_factory=dict)
    applied_approvals: dict[str, dict[str, Any]] = field(default_factory=dict)

    def verify_active(self, *, lease_token: str, graph_version: str | None = None) -> None:
        if graph_version is not None and graph_version != self.graph_version:
            raise RuleError(
                "VERSION_CONFLICT",
                f"Incompatible graph_version '{graph_version}' for checkpoint '{self.graph_version}'",
            )
        if self.cancelled:
            raise RuleError("CANCELLED", "Workflow cancellation requested; stopping at stage boundary")
        if lease_token != self.active_lease_token:
            raise RuleError("LEASE_LOST", "Stale worker lease_token rejected")

    def execute_idempotent(
        self,
        *,
        operation_key: str,
        lease_token: str,
        graph_version: str | None = None,
        action: Callable[[], Any],
    ) -> tuple[Any, bool]:
        """Run ``action`` once per ``operation_key``; replay returns ``(cached_result, True)``."""
        self.verify_active(lease_token=lease_token, graph_version=graph_version)
        if operation_key in self.completed_operations:
            return self.completed_operations[operation_key], True
        result = action()
        self.verify_active(lease_token=lease_token, graph_version=graph_version)
        self.completed_operations[operation_key] = result
        return result, False

    def apply_approval_once(
        self,
        *,
        approval_id: str,
        decision: Literal["approved", "rejected"],
        lease_token: str,
        apply_fn: Callable[[], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        """Apply a user approval decision at most once across crash-resumes."""
        self.verify_active(lease_token=lease_token)
        if approval_id in self.applied_approvals:
            return self.applied_approvals[approval_id], True
        outcome = {"approval_id": approval_id, "decision": decision, **apply_fn()}
        self.applied_approvals[approval_id] = outcome
        return outcome, False

    def cancel(self) -> None:
        self.cancelled = True


class TransientProviderError(RuntimeError):
    """Retryable upstream failure (429 / 5xx / timeout) for bounded backoff tests."""

    def __init__(self, status_code: int, message: str = "") -> None:
        super().__init__(message or f"Transient upstream error {status_code}")
        self.status_code = status_code


def execute_bounded_call(
    *,
    role: str,
    ledger: WorkflowBudgetLedger,
    guard: CheckpointGuard,
    lease_token: str,
    operation_key: str,
    call_fn: Callable[[], tuple[Any, int, float]],
    estimated_tokens: int = 500,
    estimated_cost_cny: float = 0.002,
    backoff_base_sec: float = 0.0,
) -> tuple[Any, int]:
    """Execute one provider call with atomic budget reservation, lease fence and bounded transient retries."""
    attempts = 0
    max_attempts = 1 + max(0, ledger.policy.max_retries_per_call)
    while True:
        guard.verify_active(lease_token=lease_token)
        if operation_key in guard.completed_operations:
            return guard.completed_operations[operation_key], attempts
        reservation = ledger.reserve(
            role=role, estimated_tokens=estimated_tokens, estimated_cost_cny=estimated_cost_cny
        )
        attempts += 1
        try:
            value, actual_tokens, actual_cost = call_fn()
            guard.verify_active(lease_token=lease_token)
            ledger.settle(reservation, actual_tokens=actual_tokens, actual_cost_cny=actual_cost)
            guard.completed_operations[operation_key] = value
            return value, attempts
        except TransientProviderError as exc:
            ledger.settle(reservation, actual_tokens=0, actual_cost_cny=None, failed=True)
            if exc.status_code not in {408, 429, 500, 502, 503, 504} or attempts >= max_attempts:
                raise RuleError("DEPENDENCY_UNAVAILABLE", f"Provider failed after {attempts} attempts") from None
            if backoff_base_sec > 0:
                time.sleep(backoff_base_sec * (2 ** (attempts - 1)))
        except RuleError:
            ledger.settle(reservation, actual_tokens=0, actual_cost_cny=0.0, failed=True)
            raise
        except Exception:
            ledger.settle(reservation, actual_tokens=0, actual_cost_cny=None, failed=True)
            raise
