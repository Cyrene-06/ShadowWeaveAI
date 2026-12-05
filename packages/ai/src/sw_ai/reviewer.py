"""Phase 7 deterministic multi-track reviewer and cross-version issue tracker.

Implements ``docs/design/agent-design.md`` (§5.6, §5.7, §8.4, §13) and ``FR-REV-001~006``:
- Separates deterministic hard errors, warnings and subjective suggestions.
- Reports explicit ``checked_scopes`` and ``not_applicable`` when audio/subtitles are absent
  (never reporting "passed" for an unchecked scope).
- Tracks issue resolutions across EDL versions without mutating historical reports.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sw_contracts.director import EDLDocument

IssueCategory = Literal["narrative", "repetition", "quality", "audio_masking", "subtitle", "duration"]
IssueSeverity = Literal["hard_error", "warning", "suggestion"]


@dataclass(frozen=True, slots=True)
class ReviewAuditIssue:
    issue_key: str
    category: IssueCategory
    severity: IssueSeverity
    node_id: str | None
    clip_id: str | None
    timeline_in: float | None
    timeline_out: float | None
    evidence: str
    suggestion: str
    deterministic: bool = True


@dataclass(frozen=True, slots=True)
class ReviewAuditReport:
    edl_version: int
    passed: bool
    hard_error_count: int
    warning_count: int
    checked_scopes: tuple[str, ...]
    not_applicable: dict[str, str]
    issues: tuple[ReviewAuditIssue, ...]
    overall_summary: str


def audit_edl_version(
    edl: EDLDocument,
    *,
    edl_version: int,
    target_duration_sec: float | None = None,
    required_node_ids: Sequence[str] = (),
    segment_quality_by_id: Mapping[str, float] | None = None,
    max_subtitle_chars: int = 24,
) -> ReviewAuditReport:
    """Run deterministic multi-track review checks with explicit scope applicability."""
    issues: list[ReviewAuditIssue] = []
    checked: list[str] = ["narrative", "repetition", "duration"]
    not_applicable: dict[str, str] = {}

    present_nodes = {str(clip.narrative_node_id) for clip in edl.video_tracks}
    for req_node in required_node_ids:
        if req_node not in present_nodes:
            issues.append(
                ReviewAuditIssue(
                    issue_key=f"narrative:missing:{req_node}",
                    category="narrative",
                    severity="hard_error",
                    node_id=req_node,
                    clip_id=None,
                    timeline_in=None,
                    timeline_out=None,
                    evidence=f"Required narrative node '{req_node}' is absent from video_tracks",
                    suggestion=f"Restore or reshoot footage covering node '{req_node}'",
                )
            )

    if target_duration_sec is not None and target_duration_sec > 0:
        deviation = abs(edl.total_duration_sec - target_duration_sec) / target_duration_sec
        if deviation > 0.25:
            issues.append(
                ReviewAuditIssue(
                    issue_key="duration:target_deviation",
                    category="duration",
                    severity="warning",
                    node_id=None,
                    clip_id=None,
                    timeline_in=0.0,
                    timeline_out=edl.total_duration_sec,
                    evidence=f"Total duration {edl.total_duration_sec:.1f}s deviates {deviation:.0%} from target {target_duration_sec:.1f}s",
                    suggestion="Trim or extend non-locked clips to approach target duration",
                )
            )

    seg_counts = Counter(str(clip.segment_id) for clip in edl.video_tracks)
    for clip in edl.video_tracks:
        sid = str(clip.segment_id)
        if seg_counts[sid] > 1:
            issues.append(
                ReviewAuditIssue(
                    issue_key=f"repetition:{clip.narrative_node_id}:{sid}",
                    category="repetition",
                    severity="warning",
                    node_id=str(clip.narrative_node_id),
                    clip_id=clip.clip_id,
                    timeline_in=clip.timeline_in,
                    timeline_out=clip.timeline_out,
                    evidence=f"Segment {sid} appears {seg_counts[sid]} times in video_tracks",
                    suggestion="Replace duplicate segment with an alternate unused clip",
                )
            )

    if segment_quality_by_id:
        checked.append("quality")
        for clip in edl.video_tracks:
            score = segment_quality_by_id.get(str(clip.segment_id))
            if score is not None and score < 45.0:
                issues.append(
                    ReviewAuditIssue(
                        issue_key=f"quality:low:{clip.narrative_node_id}",
                        category="quality",
                        severity="warning",
                        node_id=str(clip.narrative_node_id),
                        clip_id=clip.clip_id,
                        timeline_in=clip.timeline_in,
                        timeline_out=clip.timeline_out,
                        evidence=f"Segment quality score {score:.1f} is below 45.0 threshold",
                        suggestion="Consider replacing or reshooting this segment",
                    )
                )
    else:
        not_applicable["quality"] = "no_segment_quality_metrics_provided"

    if edl.subtitle_tracks:
        checked.append("subtitle")
        for sub in edl.subtitle_tracks:
            if sub.start_sec < 0 or sub.end_sec > edl.total_duration_sec + 0.1 or sub.end_sec <= sub.start_sec:
                issues.append(
                    ReviewAuditIssue(
                        issue_key=f"subtitle:range:{sub.id}",
                        category="subtitle",
                        severity="hard_error",
                        node_id=str(sub.narrative_node_id),
                        clip_id=sub.id,
                        timeline_in=sub.start_sec,
                        timeline_out=sub.end_sec,
                        evidence=f"Subtitle '{sub.id}' window [{sub.start_sec}, {sub.end_sec}] exceeds timeline [0, {edl.total_duration_sec}]",
                        suggestion="Clamp subtitle timing inside its parent clip window",
                    )
                )
            if len(sub.text) > max_subtitle_chars:
                issues.append(
                    ReviewAuditIssue(
                        issue_key=f"subtitle:overflow:{sub.id}",
                        category="subtitle",
                        severity="warning",
                        node_id=str(sub.narrative_node_id),
                        clip_id=sub.id,
                        timeline_in=sub.start_sec,
                        timeline_out=sub.end_sec,
                        evidence=f"Subtitle '{sub.id}' has {len(sub.text)} chars (> {max_subtitle_chars})",
                        suggestion="Split or shorten subtitle line for mobile readability",
                    )
                )
    else:
        not_applicable["subtitle"] = "no_subtitle_tracks_present"

    if edl.audio_tracks:
        checked.append("audio_masking")
        bgms = [a for a in edl.audio_tracks if a.track_type == "bgm"]
        vos = [a for a in edl.audio_tracks if a.track_type == "voiceover"]
        if not bgms or not vos:
            not_applicable["audio_masking_overlap"] = "requires_both_bgm_and_voiceover"
        else:
            for vo in vos:
                for bgm in bgms:
                    overlaps = bgm.start_sec < vo.end_sec and vo.start_sec < bgm.end_sec
                    if overlaps and bgm.volume >= vo.volume * 0.8:
                        issues.append(
                            ReviewAuditIssue(
                                issue_key=f"audio_masking:{vo.id}:{bgm.id}",
                                category="audio_masking",
                                severity="warning",
                                node_id=str(vo.narrative_node_id) if vo.narrative_node_id else None,
                                clip_id=bgm.id,
                                timeline_in=max(vo.start_sec, bgm.start_sec),
                                timeline_out=min(vo.end_sec, bgm.end_sec),
                                evidence=f"BGM volume ({bgm.volume:.2f}) masks overlapping voiceover ({vo.volume:.2f})",
                                suggestion="Duck BGM volume below 0.35 during voiceover narration",
                            )
                        )
    else:
        not_applicable["audio_masking"] = "no_audio_tracks_present"

    hard_errors = sum(1 for i in issues if i.severity == "hard_error")
    warnings = sum(1 for i in issues if i.severity == "warning")
    passed = hard_errors == 0
    summary = (
        f"v{edl_version} passed deterministic review ({warnings} warnings)"
        if passed
        else f"v{edl_version} blocked by {hard_errors} hard error(s) and {warnings} warning(s)"
    )
    return ReviewAuditReport(
        edl_version=edl_version,
        passed=passed,
        hard_error_count=hard_errors,
        warning_count=warnings,
        checked_scopes=tuple(checked),
        not_applicable=not_applicable,
        issues=tuple(issues),
        overall_summary=summary,
    )


def track_issue_resolutions(
    previous: ReviewAuditReport,
    current: ReviewAuditReport,
) -> dict[str, Any]:
    """Compare historical and new review reports without mutating the historical report."""
    prev_keys = {issue.issue_key for issue in previous.issues}
    curr_keys = {issue.issue_key for issue in current.issues}
    return {
        "previous_version": previous.edl_version,
        "current_version": current.edl_version,
        "resolved_issues": sorted(prev_keys - curr_keys),
        "still_open_issues": sorted(prev_keys & curr_keys),
        "newly_introduced_issues": sorted(curr_keys - prev_keys),
    }
