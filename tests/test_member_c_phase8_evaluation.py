"""Tests for Member C Phase 8: evaluation metrics, zero-denominator N/A and 5-scenario ablation."""

from sw_ai.evaluation_harness import (
    GapEvalCase,
    LocalEditRecord,
    compute_evidence_metrics,
    compute_gap_metrics,
    compute_local_edit_metrics,
    compute_r0_coverage_metrics,
    compute_reshoot_metrics,
    run_five_scenario_ablation,
    safe_ratio,
)


def test_zero_denominator_returns_none_and_conservative_recall_keeps_u_gap():
    assert safe_ratio(0, 0) is None

    # Empty set -> all ratios must be None (N/A), never 0.0 or 1.0.
    empty_gap = compute_gap_metrics([])
    assert empty_gap.gap_precision is None
    assert empty_gap.conservative_recall is None
    assert empty_gap.uncertain_rate is None
    assert empty_gap.decision_coverage is None

    cases = [
        GapEvalCase("1", "campus", "N1", "gap", "missing", "natural"),
        GapEvalCase("2", "campus", "N2", "gap", "uncertain", "natural"),  # U_gap stays in G!
        GapEvalCase("3", "campus", "N3", "gap", "timeout", "synthetic_removal", failure_reason="vlm_timeout"),
        GapEvalCase("4", "campus", "N4", "covered", "insufficient", "natural"),  # FP
        GapEvalCase("5", "campus", "N5", "covered", "covered", "natural"),  # TN
        GapEvalCase("6", "campus", "N6", "indeterminate", "uncertain", "natural"),  # excluded from P/R
    ]
    report = compute_gap_metrics(cases)
    assert report.indeterminate_count == 1
    assert report.real_gap_count == 3  # TP(1) + U_gap(2)
    assert report.tp == 1
    assert report.fp == 1
    assert report.u_gap == 2
    assert report.gap_precision == 0.5  # 1 / (1 + 1)
    assert report.conservative_recall == round(1 / 3, 6)  # 1 / 3, U_gap NOT dropped
    assert report.failure_reasons == {"vlm_timeout": 1}
    assert set(report.by_origin) == {"natural", "synthetic_removal"}


def test_evidence_r0_reshoot_and_local_edit_hard_failure_accounting():
    # Zero citations gives N/A validity, but 0.0 required-fact verifiability (cannot game by omitting refs).
    ev = compute_evidence_metrics(
        valid_references=0,
        total_references=0,
        verified_required_facts=0,
        total_required_facts=4,
    )
    assert ev.reference_validity_rate is None
    assert ev.required_fact_verifiability_rate == 0.0

    # R0 keeps skipped node N3 in denominator; adjusted removes N3.
    cov = compute_r0_coverage_metrics(
        r0_node_ids=["N1", "N2", "N3"],
        supported_final_node_ids=["N1", "N2"],
        skipped_or_relaxed_node_ids=["N3"],
    )
    assert cov.r0_original_coverage_rate == round(2 / 3, 6)
    assert cov.adjusted_coverage_rate == 1.0
    assert cov.skipped_or_relaxed_rate == round(1 / 3, 6)

    # Reshoot keeps unfulfilled submitted tasks in denominator and separates pending confirmation.
    reshoot = compute_reshoot_metrics(
        executable_proposals=2,
        pending_confirmation_proposals=1,
        total_proposals=3,
        fulfilled_tasks=1,
        submitted_tasks=2,
        unable_tasks=1,
    )
    assert reshoot.executable_suggestion_rate == round(2 / 3, 6)
    assert reshoot.verification_pass_rate == 0.5

    # Local edit surfaces even a single lock violation as a hard failure.
    local = compute_local_edit_metrics(
        [
            LocalEditRecord("t1", True, 2, 2, 0, 2, 1, 4.0),
            LocalEditRecord("t2", False, 1, 2, 1, 2, 3, 12.0, failure_code="LOCKED_NODE_MODIFIED"),
        ]
    )
    assert local.locked_hard_failures == 1
    assert local.out_of_scope_hard_failures == 1
    assert local.locked_protection_rate == 0.75
    assert local.failure_breakdown == {"LOCKED_NODE_MODIFIED": 1}


def test_five_scenario_ablation_harness_runs_honestly_and_passes_invariants():
    report = run_five_scenario_ablation(seed=42, code_commit="test-sha")
    assert report["provenance"] == "synthetic_offline_benchmark"
    assert report["model_called"] is False
    assert report["human_blind_review"] is None
    assert len(report["scenarios"]) == 5

    conds = report["conditions"]
    assert set(conds) == {"A", "B", "C", "D1", "D1b", "D2", "D3"}
    assert conds["A"]["status"] == "requires_human_study"

    # Full pipeline C catches every gap cleanly, protects 100% locks, 0 out-of-scope changes,
    # and recomputes fewer clips than full-EDL baseline D2.
    c = conds["C"]
    b = conds["B"]
    d1 = conds["D1"]
    d2 = conds["D2"]
    assert c["gap_metrics"]["gap_precision"] == 1.0
    assert c["gap_metrics"]["conservative_recall"] == 1.0
    assert b["gap_metrics"]["conservative_recall"] == 0.0
    assert d1["gap_metrics"]["conservative_recall"] == 0.0
    assert c["local_edit_metrics"]["locked_protection_rate"] == 1.0
    assert c["local_edit_metrics"]["locked_hard_failures"] == 0
    assert c["local_edit_metrics"]["out_of_scope_change_rate"] == 0.0
    assert c["local_edit_metrics"]["avg_recomputed_clips"] < d2["local_edit_metrics"]["avg_recomputed_clips"]
    assert c["review_pass_count"] == 5

    # Reliability fault-injection suite: >= 10 faults, 0 duplicate committed versions.
    rel = report["reliability_injection"]
    assert rel["passed"] is True
    assert rel["injected_faults"] >= 10
    assert rel["duplicate_committed_versions"] == 0
