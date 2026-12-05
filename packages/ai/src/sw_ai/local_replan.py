"""Phase 4 dependency-aware local replanning guard (detailed-design §8.3, evaluation.md §4.2).

Wraps ``sw_ai.edl_engine`` with pre-solve impact propagation, explicit lock protection, pre-frozen
approval scopes, independent post-solve full-EDL verification and signed draft confirmation:
- Target lock protection rate = 100% (any unauthorized mutation to a locked node hard-fails).
- Target out-of-scope change rate = 0 (scope is frozen BEFORE solving, never widened post-hoc).
- Ambiguous global prompts without an explicit target slot flag ``needs_scope_confirmation``.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sw_contracts import digest
from sw_contracts.director import EDLDiffResponse, EDLDocument
from sw_contracts.validation import RuleError

from .edl_engine import ReplanIntent, ReplanOutcome, apply_replan, diff_edl, heuristic_intent

_EXPLICIT_TARGET_RE = re.compile(
    r"开头|片头|第一段|首段|第1段|开场|起始|最开始|中间|中段|第二段|第2段|中部|"
    r"结尾|片尾|最后|尾声|收尾|结束|最终|\bn\d{1,3}\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class LocalImpactPreview:
    base_content_hash: str
    requested_target_nodes: tuple[str, ...]
    predicted_affected_nodes: tuple[str, ...]
    approved_scope_nodes: tuple[str, ...]
    causes: dict[str, tuple[str, ...]]
    propagation_paths: dict[str, tuple[str, ...]]
    locked_conflicts: tuple[str, ...]
    unapproved_nodes: tuple[str, ...]
    affected_ratio: float
    severity: Literal["low", "medium", "high", "blocked"]
    needs_scope_confirmation: bool
    reasons: tuple[str, ...]
    intent: ReplanIntent


@dataclass(frozen=True, slots=True)
class GuardedReplanDraft:
    base_version: int
    new_version: int
    base_content_hash: str
    preview: LocalImpactPreview
    outcome: ReplanOutcome
    diff: EDLDiffResponse
    actual_changed_nodes: tuple[str, ...]
    locked_protection_rate: float | None
    out_of_scope_change_rate: float | None
    requested_unlock_nodes: tuple[str, ...]
    payload_hash: str
    elapsed_ms: float


def edl_content_hash(edl: EDLDocument) -> str:
    """Canonical SHA-256 digest of an EDL document."""
    return digest(edl.model_dump(mode="json"))


def _node_snapshot(edl: EDLDocument) -> dict[str, dict[str, Any]]:
    clips = {str(c.narrative_node_id): c for c in edl.video_tracks}
    subs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sub in edl.subtitle_tracks:
        subs[str(sub.narrative_node_id)].append({"id": sub.id, "text": sub.text})
    result: dict[str, dict[str, Any]] = {}
    for node_id, clip in clips.items():
        result[node_id] = {
            "clip_id": clip.clip_id,
            "segment_id": str(clip.segment_id),
            "asset_id": str(clip.asset_id),
            "source_in": round(float(clip.source_in), 3),
            "source_out": round(float(clip.source_out), 3),
            "speed": round(float(clip.speed), 3),
            "transition_in": clip.transition_in,
            "subtitles": subs.get(node_id, []),
        }
    return result


def _validate_dependency_dag(
    node_ids: set[str],
    dependencies: Mapping[str, Sequence[str]],
) -> dict[str, list[str]]:
    """Build prerequisite -> dependents adjacency map and reject cycles or dangling refs."""
    dependents: dict[str, list[str]] = defaultdict(list)
    indegree = {nid: 0 for nid in node_ids}
    for dependent, prereqs in dependencies.items():
        if dependent not in node_ids:
            raise RuleError("INVALID_TIMELINE", f"Unknown dependent node '{dependent}'")
        for prereq in prereqs:
            if prereq not in node_ids or prereq == dependent:
                raise RuleError("INVALID_TIMELINE", f"Dangling or self dependency: {dependent} -> {prereq}")
            dependents[prereq].append(dependent)
            indegree[dependent] += 1
    queue = deque(sorted(k for k, deg in indegree.items() if deg == 0))
    seen = 0
    while queue:
        cur = queue.popleft()
        seen += 1
        for nxt in sorted(dependents[cur]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if seen != len(node_ids):
        raise RuleError("INVALID_TIMELINE", "Dependency cycle detected in local replan graph")
    return dependents


def predict_edl_impact(
    base: EDLDocument,
    *,
    instruction: str,
    locked_node_ids: Sequence[str] = (),
    unlock_node_ids: Sequence[str] = (),
    approved_node_ids: Sequence[str] | None = None,
    explicit_dependencies: Mapping[str, Sequence[str]] | None = None,
) -> LocalImpactPreview:
    """Compute prerequisite -> dependent impact closure BEFORE candidate EDL generation."""
    order = base.node_order()
    node_set = set(order)
    if not order:
        raise RuleError("INVALID_TIMELINE", "Base EDL has no video nodes")
    locked = set(locked_node_ids)
    unlock = set(unlock_node_ids)
    if not unlock <= locked:
        raise RuleError("INVALID_ARGUMENT", "unlock_node_ids must be a subset of locked_node_ids")

    dependents = _validate_dependency_dag(node_set, explicit_dependencies or {})
    intent = heuristic_intent(instruction, order)
    targets = tuple(n for n in order if n in set(intent.affected_node_ids))
    ambiguous = not bool(_EXPLICIT_TARGET_RE.search(instruction or "")) and not bool(intent.bgm_mood)

    found: set[str] = set(targets)
    causes: dict[str, list[str]] = {k: ["explicit_target"] for k in targets}
    paths: dict[str, list[str]] = {k: [k] for k in targets}
    queue = deque(targets)
    while queue:
        cur = queue.popleft()
        for child in sorted(dependents[cur]):
            cand_path = paths[cur] + [child]
            prev_path = paths.get(child)
            if prev_path is None or (len(cand_path), cand_path) < (len(prev_path), prev_path):
                paths[child] = cand_path
            causes.setdefault(child, []).append(f"depends_on:{cur}")
            if child not in found:
                found.add(child)
                queue.append(child)

    predicted = tuple(n for n in order if n in found)
    approved = tuple(order) if approved_node_ids is None else tuple(n for n in order if n in set(approved_node_ids))
    if approved_node_ids is not None:
        if not set(approved_node_ids) <= node_set:
            raise RuleError("INVALID_ARGUMENT", "approved_node_ids contains unknown node")
        approved_set = set(approved_node_ids)
    else:
        approved_set = set(predicted)
        approved = predicted

    effective_locked = locked - unlock
    locked_conflicts = tuple(n for n in predicted if n in effective_locked)
    unapproved = tuple(n for n in predicted if n not in approved_set)
    ratio = round(len(predicted) / max(1, len(order)), 4)

    reasons: list[str] = []
    if locked_conflicts:
        reasons.append("locked_content_in_predicted_impact")
    if unapproved:
        reasons.append("predicted_impact_exceeds_approved_scope")
    if ambiguous:
        reasons.append("ambiguous_or_global_target")
    if ratio > 0.5:
        reasons.append("broad_dependency_blast_radius")

    severity: Literal["low", "medium", "high", "blocked"] = (
        "blocked"
        if locked_conflicts
        else "high"
        if (unapproved or ambiguous)
        else "medium"
        if ratio > 0.5
        else "low"
    )
    return LocalImpactPreview(
        base_content_hash=edl_content_hash(base),
        requested_target_nodes=targets,
        predicted_affected_nodes=predicted,
        approved_scope_nodes=approved,
        causes={k: tuple(sorted(set(v))) for k, v in sorted(causes.items())},
        propagation_paths={k: tuple(v) for k, v in sorted(paths.items())},
        locked_conflicts=locked_conflicts,
        unapproved_nodes=unapproved,
        affected_ratio=ratio,
        severity=severity,
        needs_scope_confirmation=bool(unapproved or ambiguous or locked_conflicts),
        reasons=tuple(reasons),
        intent=intent,
    )


def guarded_apply_replan(
    base: EDLDocument,
    *,
    base_version: int,
    new_version: int,
    instruction: str,
    segments: Sequence[Mapping[str, Any]],
    locked_node_ids: Sequence[str] = (),
    unlock_node_ids: Sequence[str] = (),
    approved_node_ids: Sequence[str] | None = None,
    explicit_dependencies: Mapping[str, Sequence[str]] | None = None,
    node_titles: Mapping[str, str] | None = None,
    bgm_track: Mapping[str, Any] | None = None,
    bgm_before_title: str | None = None,
    allow_ambiguous: bool = False,
) -> GuardedReplanDraft:
    """Execute local replanning with hard pre-solve scope/lock gates and post-solve full-diff checks."""
    started = time.perf_counter()
    preview = predict_edl_impact(
        base,
        instruction=instruction,
        locked_node_ids=locked_node_ids,
        unlock_node_ids=unlock_node_ids,
        approved_node_ids=approved_node_ids,
        explicit_dependencies=explicit_dependencies,
    )
    if preview.locked_conflicts:
        raise RuleError(
            "LOCKED_CONTENT_CHANGED",
            f"Locked nodes cannot be edited without explicit unlock: {', '.join(preview.locked_conflicts)}",
        )
    if preview.unapproved_nodes:
        raise RuleError(
            "SCOPE_APPROVAL_REQUIRED",
            f"Predicted impact exceeds approved scope: {', '.join(preview.unapproved_nodes)}",
        )
    if "ambiguous_or_global_target" in preview.reasons and not allow_ambiguous:
        raise RuleError(
            "SCOPE_APPROVAL_REQUIRED",
            "Instruction target is ambiguous; confirm explicit target nodes before replanning",
        )

    # Expand intent to match the pre-approved predicted closure.
    scoped_intent = ReplanIntent(
        affected_node_ids=list(preview.predicted_affected_nodes),
        replace_clips=preview.intent.replace_clips,
        pacing_factor=preview.intent.pacing_factor,
        rewrite_subtitles=preview.intent.rewrite_subtitles,
        bgm_mood=preview.intent.bgm_mood,
        style_keywords=list(preview.intent.style_keywords),
    )
    outcome = apply_replan(
        base,
        base_version=base_version,
        new_version=new_version,
        instruction=instruction,
        intent=scoped_intent,
        segments=segments,
        node_titles=node_titles,
        bgm_track=bgm_track,
        bgm_before_title=bgm_before_title,
    )
    diff = diff_edl(base, outcome.edl, v1=base_version, v2=new_version)

    # Independent post-solve full normalized comparison (evaluation.md §4.2).
    before = _node_snapshot(base)
    after = _node_snapshot(outcome.edl)
    all_nodes = sorted(set(before) | set(after))
    changed = tuple(n for n in all_nodes if before.get(n) != after.get(n))

    protected_locked = sorted(set(locked_node_ids) - set(unlock_node_ids))
    if protected_locked:
        intact = sum(1 for n in protected_locked if before.get(n) == after.get(n))
        lock_rate: float | None = intact / len(protected_locked)
        if intact != len(protected_locked):
            raise RuleError("LOCKED_CONTENT_CHANGED", "Post-solve verification detected locked node mutation")
    else:
        lock_rate = None

    approved_set = set(preview.approved_scope_nodes)
    outside_universe = [n for n in all_nodes if n not in approved_set]
    if outside_universe:
        outside_changed = [n for n in outside_universe if before.get(n) != after.get(n)]
        out_rate: float | None = len(outside_changed) / len(outside_universe)
        if outside_changed:
            raise RuleError(
                "SCOPE_APPROVAL_REQUIRED",
                f"Post-solve verification detected out-of-scope mutation: {', '.join(outside_changed)}",
            )
    else:
        out_rate = None

    unlock_sorted = tuple(sorted(set(unlock_node_ids)))
    payload_hash = digest(
        {
            "base_version": base_version,
            "base_content_hash": preview.base_content_hash,
            "candidate_edl": outcome.edl.model_dump(mode="json"),
            "approved_scope_nodes": list(preview.approved_scope_nodes),
            "requested_unlock_nodes": list(unlock_sorted),
        }
    )
    return GuardedReplanDraft(
        base_version=base_version,
        new_version=new_version,
        base_content_hash=preview.base_content_hash,
        preview=preview,
        outcome=outcome,
        diff=diff,
        actual_changed_nodes=changed,
        locked_protection_rate=lock_rate,
        out_of_scope_change_rate=out_rate,
        requested_unlock_nodes=unlock_sorted,
        payload_hash=payload_hash,
        elapsed_ms=round((time.perf_counter() - started) * 1000.0, 2),
    )


def confirm_replan_draft(
    draft: GuardedReplanDraft,
    *,
    current_head_version: int,
    expected_payload_hash: str,
    confirmed_unlock_nodes: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate draft confirmation gate (base revision CAS, payload digest and unlock parity)."""
    if current_head_version != draft.base_version:
        raise RuleError("VERSION_CONFLICT", "Project head version changed since draft creation")
    if expected_payload_hash != draft.payload_hash:
        raise RuleError("INVALID_ARGUMENT", "Draft payload_hash does not match reviewed candidate")
    if tuple(sorted(set(confirmed_unlock_nodes))) != draft.requested_unlock_nodes:
        raise RuleError("INVALID_ARGUMENT", "Confirmed unlock_node_ids differ from reviewed draft")
    return {
        "valid": True,
        "base_version": draft.base_version,
        "new_version": draft.new_version,
        "payload_hash": draft.payload_hash,
    }
