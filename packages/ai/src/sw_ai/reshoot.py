"""Phase 3 gap classification, feasibility gate and deterministic reshoot ranking.

Implements ``docs/design/detailed-design.md`` (§7.4):
- Classifies gaps into four distinct categories: ``no_supporting_material``,
  ``quality_or_duration_shortfall``, ``semantic_unknown``, ``global_constraint_conflict``.
- Runs a feasibility gate BEFORE ranking: ended events never suggest reenactment as reshoot;
  unknown conditions require confirmation rather than silent approval.
- Ranks feasible tasks deterministically by lexicographic tuple while keeping unknown cost explicit.
- Provides ``plan_from_narrative_graph`` to integrate directly with ``sw_ai.narrative`` graphs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sw_contracts.creative import NarrativeGraph
from sw_contracts.models import CoverageReport

from .storyboard import GlobalStoryboardValidation

GapCategory = Literal[
    "no_supporting_material",
    "quality_or_duration_shortfall",
    "semantic_unknown",
    "global_constraint_conflict",
]

RecommendedAction = Literal["reshoot", "substitute", "restructure", "skipped", "review_more"]

SEVERITY_RANK: dict[str, int] = {
    "missing": 0,
    "insufficient": 1,
    "uncertain": 2,
    "covered": 3,
}


@dataclass(frozen=True, slots=True)
class GapProposal:
    node_key: str
    required: bool
    coverage: Literal["covered", "insufficient", "uncertain", "missing"]
    gap_category: GapCategory
    feasible_for_reshoot: bool
    feasibility_reasons: tuple[str, ...]
    recommended_action: RecommendedAction
    alternative_actions: tuple[str, ...]
    expected_added_duration_ms: int
    estimated_cost: int | Literal["unknown"]
    priority: int
    rank: int
    instruction: str
    purpose: str
    suggested_duration_ms: int | None


def classify_gap(coverage: str, *, node_has_global_conflict: bool = False) -> GapCategory:
    if node_has_global_conflict:
        return "global_constraint_conflict"
    if coverage == "uncertain":
        return "semantic_unknown"
    if coverage == "insufficient":
        return "quality_or_duration_shortfall"
    return "no_supporting_material"


def feasibility_gate(
    gap_category: GapCategory,
    context: Mapping[str, Any] | None,
) -> tuple[bool, tuple[str, ...], RecommendedAction, tuple[str, ...]]:
    """Evaluate feasibility prior to ranking. Ended events never recommend reshoot reenactment."""
    ctx = context or {}
    if gap_category == "semantic_unknown":
        return (
            False,
            ("semantic_support_unverified_review_or_search_first",),
            "review_more",
            ("substitute", "restructure", "skipped"),
        )
    if gap_category == "global_constraint_conflict":
        return (
            False,
            ("global_constraint_conflict_resolve_structure_first",),
            "restructure",
            ("substitute", "skipped"),
        )

    reasons: list[str] = []
    if ctx.get("event_ended") is True:
        reasons.append("event_already_ended_no_reenactment")
    if ctx.get("can_revisit") is False:
        reasons.append("location_or_subject_unavailable")
    if ctx.get("equipment_ready") is False:
        reasons.append("equipment_unavailable")
    if ctx.get("rights_available") is False:
        reasons.append("rights_or_consent_unavailable")
    if reasons:
        return False, tuple(reasons), "substitute", ("restructure", "skipped")

    unknowns = tuple(
        f"condition_unknown:{field}"
        for field in ("can_revisit", "equipment_ready", "rights_available")
        if field in ctx and ctx[field] is None
    )
    if unknowns:
        return False, unknowns, "review_more", ("reshoot", "substitute", "restructure", "skipped")

    return True, ("feasible_for_reshoot",), "reshoot", ("substitute", "restructure", "skipped")


def plan_reshoots(
    nodes: Sequence[Mapping[str, Any]],
    reports_by_key: Mapping[str, CoverageReport],
    global_report: GlobalStoryboardValidation | None = None,
    *,
    feasibility_by_node: Mapping[str, Mapping[str, Any]] | None = None,
    user_priorities: Mapping[str, int] | None = None,
    estimated_costs: Mapping[str, int | str] | None = None,
) -> list[GapProposal]:
    """Generate deterministically ranked reshoot and alternative proposals for unresolved gaps."""
    feasibility_by_node = feasibility_by_node or {}
    user_priorities = user_priorities or {}
    estimated_costs = estimated_costs or {}
    global_errors = global_report.errors if global_report else ()

    raw: list[dict[str, Any]] = []
    for node in nodes:
        key = str(node["node_key"])
        report = reports_by_key.get(key)
        coverage = report.coverage if report else str(node.get("coverage", "uncertain"))
        node_conflict = any(
            err.endswith(f":{key}") or err in {"order_cycle_detected", "total_budget_exceeds_target_duration"}
            for err in global_errors
        )
        if coverage == "covered" and not node_conflict:
            continue

        gap_category = classify_gap(coverage, node_has_global_conflict=(node_conflict and coverage == "covered"))
        feasible, reasons, recommended, alternatives = feasibility_gate(
            gap_category, feasibility_by_node.get(key)
        )
        usable_ms = report.usable_duration_ms if report else 0
        min_ms = int(node["minimum_duration_ms"])
        expected_added = max(0, min_ms - usable_ms) if coverage != "covered" else 0
        if expected_added == 0 and coverage != "covered":
            expected_added = min_ms

        raw_cost = estimated_costs.get(key, "unknown")
        cost: int | Literal["unknown"] = (
            raw_cost
            if (isinstance(raw_cost, int) and not isinstance(raw_cost, bool) and raw_cost >= 0)
            else "unknown"
        )
        priority = max(0, min(100, int(user_priorities.get(key, 0))))
        suggested_ms = max(min_ms, int(min_ms * 1.25)) if feasible else None

        reqs = ", ".join(str(r) for r in node.get("requirements", ()))
        title = str(node.get("title", key))
        if recommended == "reshoot":
            instruction = f"Capture footage for '{title}' ({key}) covering: {reqs}."
        elif recommended == "review_more":
            instruction = f"Review existing candidates or confirm conditions for '{title}' ({key})."
        elif recommended == "restructure":
            instruction = f"Adjust storyboard order or duration budget for '{title}' ({key})."
        else:
            instruction = (
                f"Event/condition blocks reshoot for '{title}' ({key}); choose substitute, restructure or skip."
            )

        raw.append(
            {
                "node_key": key,
                "required": bool(node.get("required", True)),
                "coverage": coverage,
                "gap_category": gap_category,
                "feasible_for_reshoot": feasible,
                "feasibility_reasons": reasons,
                "recommended_action": recommended,
                "alternative_actions": alternatives,
                "expected_added_duration_ms": expected_added,
                "estimated_cost": cost,
                "priority": priority,
                "instruction": instruction,
                "purpose": f"Resolve {gap_category} on node '{key}': {node.get('goal', '')}",
                "suggested_duration_ms": suggested_ms,
            }
        )

    def sort_key(item: dict[str, Any]) -> tuple:
        cost_unknown = item["estimated_cost"] == "unknown"
        numeric_cost = 0 if cost_unknown else int(item["estimated_cost"])
        return (
            not item["feasible_for_reshoot"],
            cost_unknown,
            -item["priority"],
            not item["required"],
            SEVERITY_RANK[item["coverage"]],
            -item["expected_added_duration_ms"],
            numeric_cost,
            item["node_key"],
        )

    raw.sort(key=sort_key)
    return [GapProposal(**item, rank=index + 1) for index, item in enumerate(raw)]


def plan_from_narrative_graph(
    graph: NarrativeGraph,
    *,
    feasibility_by_node: Mapping[str, Mapping[str, Any]] | None = None,
    user_priorities: Mapping[str, int] | None = None,
    estimated_costs: Mapping[str, int | str] | None = None,
) -> list[GapProposal]:
    """Bridge PR #1's ``NarrativeGraph`` into the feasibility-gated deterministic gap planner."""
    nodes = []
    for node in graph.nodes:
        if not node.is_missing:
            coverage = "covered"
        elif node.matched_segment_ids and node.coverage_score > 0.0:
            coverage = "insufficient"
        else:
            coverage = "missing"
        min_ms = max(1000, int(round(node.duration_budget_sec * 1000)))
        nodes.append(
            {
                "node_key": node.node_id,
                "title": f"{node.stage} · {node.title}",
                "goal": node.goal,
                "requirements": list(node.required_visuals or [node.stage]),
                "minimum_duration_ms": min_ms,
                "budget_ms": min_ms,
                "required": node.stage in {"开场", "高潮", "收尾"} or node.is_missing,
                "coverage": coverage,
            }
        )
    return plan_reshoots(
        nodes,
        {},
        feasibility_by_node=feasibility_by_node,
        user_priorities=user_priorities,
        estimated_costs=estimated_costs,
    )
