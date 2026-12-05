"""Tests for Member C Phase 5: atomic budget ledger, checkpoint idempotency, retries and fault fences."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from sw_ai.orchestration_guard import (
    BudgetPolicy,
    CheckpointGuard,
    TransientProviderError,
    WorkflowBudgetLedger,
    execute_bounded_call,
)
from sw_contracts.validation import RuleError


def test_parallel_budget_reservation_never_overspends():
    ledger = WorkflowBudgetLedger(BudgetPolicy(max_calls=5, max_tokens=10_000, max_cost_cny=1.0))

    def try_reserve(_):
        try:
            res = ledger.reserve(role="visual", estimated_tokens=100, estimated_cost_cny=0.01)
            ledger.settle(res, actual_tokens=100, actual_cost_cny=0.01)
            return True
        except RuleError as exc:
            assert exc.code == "BUDGET_EXCEEDED"
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(try_reserve, range(12)))
    assert sum(results) == 5
    assert ledger.calls_used == 5
    assert ledger.snapshot()["calls_remaining"] == 0


def test_transient_429_retries_bounded_and_charged_to_budget():
    ledger = WorkflowBudgetLedger(BudgetPolicy.for_kind("local_edit", max_retries_per_call=2))
    guard = CheckpointGuard(thread_id="t-1", graph_version="v1", active_lease_token="lease-ok")
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientProviderError(429, "rate limited")
        return {"ok": True}, 200, 0.001

    value, attempts = execute_bounded_call(
        role="editor",
        ledger=ledger,
        guard=guard,
        lease_token="lease-ok",
        operation_key="op-replan-1",
        call_fn=flaky,
    )
    assert value == {"ok": True}
    assert attempts == 3
    assert ledger.calls_used == 3
    assert ledger.unknown_cost_failures == 2

    # Replay of same operation_key after crash does NOT re-call or re-charge budget!
    replayed, replay_attempts = execute_bounded_call(
        role="editor",
        ledger=ledger,
        guard=guard,
        lease_token="lease-ok",
        operation_key="op-replan-1",
        call_fn=flaky,
    )
    assert replayed == {"ok": True}
    assert replay_attempts == 0
    assert ledger.calls_used == 3


def test_checkpoint_fences_reject_stale_lease_incompatible_graph_cancel_and_duplicate_approval():
    guard = CheckpointGuard(thread_id="t-2", graph_version="v1", active_lease_token="lease-2")
    side_effects = {"count": 0}

    def commit_once():
        side_effects["count"] += 1
        return {"committed": side_effects["count"]}

    first, was_replay = guard.apply_approval_once(
        approval_id="appr-1", decision="approved", lease_token="lease-2", apply_fn=commit_once
    )
    second, second_replay = guard.apply_approval_once(
        approval_id="appr-1", decision="approved", lease_token="lease-2", apply_fn=commit_once
    )
    assert was_replay is False and second_replay is True
    assert first == second and side_effects["count"] == 1

    # Stale lease rejected.
    with pytest.raises(RuleError) as exc:
        guard.verify_active(lease_token="lease-1")
    assert exc.value.code == "LEASE_LOST"

    # Graph version mismatch rejected.
    with pytest.raises(RuleError) as exc:
        guard.verify_active(lease_token="lease-2", graph_version="v2")
    assert exc.value.code == "VERSION_CONFLICT"

    # Cancellation stops subsequent stage execution.
    guard.cancel()
    with pytest.raises(RuleError) as exc:
        guard.execute_idempotent(operation_key="op-after-cancel", lease_token="lease-2", action=lambda: 1)
    assert exc.value.code == "CANCELLED"
