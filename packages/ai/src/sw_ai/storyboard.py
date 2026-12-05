"""Phase 3 storyboard-level global validation (DAG order, duration budget, reuse and R0 coverage)."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sw_contracts.models import CoverageReport


@dataclass(frozen=True, slots=True)
class OrderConstraint:
    before_node_key: str
    after_node_key: str


@dataclass(frozen=True, slots=True)
class GlobalStoryboardValidation:
    valid: bool
    total_budget_ms: int
    target_duration_ms: int
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    duplicate_evidence_refs: tuple[UUID, ...] = ()
    unaddressed_required_nodes: tuple[str, ...] = ()
    original_required_count: int = 0
    original_required_covered: int = 0
    adjusted_required_count: int = 0
    adjusted_required_covered: int = 0

    @property
    def original_required_coverage_rate(self) -> float | None:
        if self.original_required_count == 0:
            return None
        return self.original_required_covered / self.original_required_count

    @property
    def adjusted_required_coverage_rate(self) -> float | None:
        if self.adjusted_required_count == 0:
            return None
        return self.adjusted_required_covered / self.adjusted_required_count


def validate_order_edges(node_keys: set[str], edges: Sequence[OrderConstraint]) -> list[str]:
    """Validate storyboard node order constraints are acyclic and reference valid nodes."""
    errors: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()
    outgoing: dict[str, list[str]] = defaultdict(list)
    indegree = {key: 0 for key in node_keys}

    for edge in edges:
        pair = (edge.before_node_key, edge.after_node_key)
        if edge.before_node_key not in node_keys or edge.after_node_key not in node_keys:
            errors.append(f"order_unknown_node:{edge.before_node_key}->{edge.after_node_key}")
            continue
        if edge.before_node_key == edge.after_node_key:
            errors.append(f"order_self_loop:{edge.before_node_key}")
            continue
        if pair in seen_pairs:
            errors.append(f"order_duplicate_edge:{edge.before_node_key}->{edge.after_node_key}")
            continue
        seen_pairs.add(pair)
        outgoing[edge.before_node_key].append(edge.after_node_key)
        indegree[edge.after_node_key] += 1

    queue = deque(sorted(key for key, degree in indegree.items() if degree == 0))
    visited = 0
    while queue:
        current = queue.popleft()
        visited += 1
        for child in sorted(outgoing[current]):
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if visited != len(node_keys):
        errors.append("order_cycle_detected")
    return errors


def validate_storyboard_global(
    target_duration_ms: int,
    nodes: Sequence[Mapping[str, Any]],
    reports_by_key: Mapping[str, CoverageReport],
    order_edges: Sequence[OrderConstraint] = (),
) -> GlobalStoryboardValidation:
    """Evaluate storyboard-wide constraints while keeping original R0 required-node denominator intact."""
    node_keys = {str(row["node_key"]) for row in nodes}
    errors = validate_order_edges(node_keys, order_edges)
    warnings: list[str] = []
    evidence_users: dict[UUID, list[str]] = defaultdict(list)
    unaddressed_required: list[str] = []
    total_budget_ms = 0

    original_required_count = 0
    original_required_covered = 0
    adjusted_required_count = 0
    adjusted_required_covered = 0

    for row in sorted(nodes, key=lambda item: (int(item.get("position", 0)), str(item["node_key"]))):
        key = str(row["node_key"])
        resolution = str(row.get("resolution", "unresolved"))
        required = bool(row.get("required", True))
        report = reports_by_key.get(key)
        coverage = report.coverage if report else str(row.get("coverage", "uncertain"))
        min_ms = int(row["minimum_duration_ms"])
        budget_ms = int(row["budget_ms"])

        if min_ms > budget_ms:
            errors.append(f"node_minimum_exceeds_budget:{key}")
        if resolution != "skipped":
            total_budget_ms += budget_ms

        if required:
            original_required_count += 1
            if coverage == "covered":
                original_required_covered += 1
            if resolution != "skipped":
                adjusted_required_count += 1
                if coverage == "covered":
                    adjusted_required_covered += 1
            if coverage != "covered" and resolution in {"unresolved", "accepted"}:
                unaddressed_required.append(key)

        if report:
            for ref in report.selected_evidence_refs:
                evidence_users[ref].append(key)

    if total_budget_ms > target_duration_ms:
        errors.append("total_budget_exceeds_target_duration")
    elif total_budget_ms == 0 and nodes:
        errors.append("all_nodes_skipped_zero_duration")

    duplicate_refs = tuple(sorted((ref for ref, used in evidence_users.items() if len(used) > 1), key=str))
    if duplicate_refs:
        warnings.append("cross_node_evidence_reuse")

    return GlobalStoryboardValidation(
        valid=not errors and not unaddressed_required,
        total_budget_ms=total_budget_ms,
        target_duration_ms=target_duration_ms,
        errors=tuple(errors),
        warnings=tuple(warnings),
        duplicate_evidence_refs=duplicate_refs,
        unaddressed_required_nodes=tuple(unaddressed_required),
        original_required_count=original_required_count,
        original_required_covered=original_required_covered,
        adjusted_required_count=adjusted_required_count,
        adjusted_required_covered=adjusted_required_covered,
    )
