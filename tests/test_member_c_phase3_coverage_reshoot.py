"""Tests for Member C Phase 3: storyboard global checks, feasibility gate, ranking and NarrativeGraph bridge."""

from uuid import uuid4

from sw_ai.narrative import draft_storyboard, parse_intent
from sw_ai.providers import MockEmbeddingProvider, MockLLMProvider
from sw_ai.reshoot import classify_gap, feasibility_gate, plan_from_narrative_graph, plan_reshoots
from sw_ai.storyboard import OrderConstraint, validate_order_edges, validate_storyboard_global
from sw_contracts.models import CoverageReport, RequirementCoverage


def _report(pid, key, coverage, usable_ms=0, min_ms=4000, selected=()):
    return CoverageReport(
        project_id=pid,
        node_key=key,
        coverage=coverage,
        evaluated_manifest_hash="a" * 64,
        checked_requirements=[key],
        requirement_results=[
            RequirementCoverage(
                requirement_key=key,
                state=coverage,
                candidate_refs=list(selected),
                qualified_refs=list(selected) if coverage == "covered" else [],
                selected_refs=list(selected),
                reason_codes=["test"],
            )
        ],
        candidate_refs=list(selected),
        selected_evidence_refs=list(selected),
        selection_complete=coverage == "covered",
        uncertainty_reasons=[f"{key}:semantic_unknown"] if coverage == "uncertain" else [],
        reason_codes=["test"],
        search_complete=coverage != "uncertain",
        usable_duration_ms=usable_ms,
        minimum_duration_ms=min_ms,
    )


def test_global_validation_detects_cycles_budget_reuse_and_preserves_r0():
    assert "order_cycle_detected" in validate_order_edges(
        {"a", "b"}, [OrderConstraint("a", "b"), OrderConstraint("b", "a")]
    )
    pid, shared = uuid4(), uuid4()
    nodes = [
        {"node_key": "a", "position": 0, "minimum_duration_ms": 4000, "budget_ms": 8000, "required": True, "resolution": "accepted"},
        {"node_key": "b", "position": 1, "minimum_duration_ms": 4000, "budget_ms": 8000, "required": True, "resolution": "accepted"},
        {"node_key": "c", "position": 2, "minimum_duration_ms": 4000, "budget_ms": 8000, "required": True, "resolution": "skipped"},
    ]
    reports = {
        "a": _report(pid, "a", "covered", 4000, selected=[shared]),
        "b": _report(pid, "b", "covered", 4000, selected=[shared]),
        "c": _report(pid, "c", "missing", 0),
    }
    res = validate_storyboard_global(16000, nodes, reports, [OrderConstraint("a", "b")])
    assert res.valid is True
    assert res.original_required_count == 3 and res.original_required_covered == 2
    assert res.adjusted_required_count == 2 and res.adjusted_required_covered == 2
    assert "cross_node_evidence_reuse" in res.warnings
    assert shared in res.duplicate_evidence_refs

    over = validate_storyboard_global(12000, nodes, reports)
    assert over.valid is False and "total_budget_exceeds_target_duration" in over.errors


def test_feasibility_gate_and_lexicographic_ranking_with_narrative_bridge():
    assert classify_gap("uncertain") == "semantic_unknown"
    feas, reasons, action, alts = feasibility_gate("no_supporting_material", {"event_ended": True})
    assert feas is False and "event_already_ended_no_reenactment" in reasons
    assert action == "substitute" and "reshoot" not in alts

    pid = uuid4()
    nodes = [
        {"node_key": "n_unknown", "title": "U", "goal": "g", "requirements": ["r1"], "minimum_duration_ms": 5000, "budget_ms": 8000, "required": True},
        {"node_key": "n_known", "title": "K", "goal": "g", "requirements": ["r2"], "minimum_duration_ms": 4000, "budget_ms": 8000, "required": True},
        {"node_key": "n_ended", "title": "E", "goal": "g", "requirements": ["r3"], "minimum_duration_ms": 6000, "budget_ms": 8000, "required": True},
    ]
    reports = {n["node_key"]: _report(pid, n["node_key"], "missing") for n in nodes}
    ranked = plan_reshoots(
        nodes,
        reports,
        feasibility_by_node={"n_ended": {"event_ended": True}},
        estimated_costs={"n_known": 10},
    )
    assert [p.node_key for p in ranked] == ["n_known", "n_unknown", "n_ended"]
    assert ranked[1].estimated_cost == "unknown"

    # Bridge from PR #1's NarrativeGraph works seamlessly.
    parsed = parse_intent("毕业季旅行记录 60 秒", provider=MockLLMProvider())
    draft = draft_storyboard(parsed.intent, [], embedding=MockEmbeddingProvider())
    first_id = draft.graph.nodes[0].node_id
    bridged = plan_from_narrative_graph(draft.graph, feasibility_by_node={first_id: {"event_ended": True}})
    assert bridged
    first_prop = next(p for p in bridged if p.node_key == first_id)
    assert first_prop.feasible_for_reshoot is False and first_prop.recommended_action == "substitute"
