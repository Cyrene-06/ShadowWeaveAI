"""Phase 8 route: one read-only dashboard of the project's quantitative metrics.

Coverage / duplicate / reshoot / replan / render / review / asset / cost are all
computed from tables the earlier phases already own, so the panel can be polled at any
frequency without triggering an AI call or writing a row.

Two deliberate design rules:

* **Zero-division safe**: any rate whose denominator is 0 returns ``0.0``; a nullable
  metric (average replan latency, render success rate, review scores) returns ``None``.
  An empty project therefore renders a full dashboard instead of a 500.
* **Explainable**: rates are rounded to 4 decimals and the numerator/denominator counts
  are returned alongside, so the UI can print "12 / 15" and be verified by hand.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import ValidationError
from sqlalchemy import func, select

from sw_contracts.creative import CoverageReport
from sw_contracts.director import (
    AssetStatsSummary,
    EDLDocument,
    ProjectMetricsResponse,
    RenderCounts,
    ReshootCounts,
    ReviewReport,
    ReviewScoresSummary,
)

from . import db as t

logger = logging.getLogger(__name__)

#: ``agent_runs.payload_json.operation`` value written by the partial replan route.
PARTIAL_REPLAN_OPERATION = "partial_replan"
RATE_DIGITS = 4
DURATION_DIGITS = 2


def safe_rate(numerator: float, denominator: float) -> float:
    """Zero-division-safe ratio, rounded to 4 decimals."""
    if denominator <= 0:
        return 0.0
    return round(max(0.0, float(numerator)) / float(denominator), RATE_DIGITS)


def metrics_routes(engine, db_session, user, access, providers) -> APIRouter:
    router = APIRouter(tags=["metrics"])

    def count(db, table, *conditions) -> int:
        stmt = select(func.count()).select_from(table)
        if conditions:
            stmt = stmt.where(*conditions)
        return int(db.execute(stmt).scalar() or 0)

    def latest_storyboard(db, project_id: str):
        return db.execute(
            select(t.storyboards)
            .where(t.storyboards.c.project_id == project_id)
            .order_by(t.storyboards.c.version.desc())
            .limit(1)
        ).mappings().first()

    def latest_edl(db, project_id: str):
        return db.execute(
            select(t.edl_versions)
            .where(t.edl_versions.c.project_id == project_id)
            .order_by(t.edl_versions.c.version.desc())
            .limit(1)
        ).mappings().first()

    def story_coverage(row) -> tuple[float, int, int]:
        """``(rate, covered, total)``; falls back to the graph when the report is bad."""
        if not row:
            return 0.0, 0, 0
        try:
            report = CoverageReport.model_validate(row["coverage_report"] or {})
        except ValidationError:  # pragma: no cover - defensive against legacy rows
            report = None
        if report is not None and report.total_nodes > 0:
            total = int(report.total_nodes)
            covered = max(0, min(total, int(report.covered_nodes)))
            return safe_rate(covered, total), covered, total
        nodes = ((row["narrative_graph"] or {}).get("nodes")) or []
        total = len(nodes)
        covered = sum(1 for node in nodes if not node.get("is_missing"))
        return safe_rate(covered, total), covered, total

    def clip_duplicate_rate(row) -> float:
        if not row:
            return 0.0
        try:
            edl = EDLDocument.model_validate(row["edl_json"] or {})
        except ValidationError:  # pragma: no cover - defensive against legacy rows
            logger.warning("invalid edl payload | edl_version_id=%s", row["id"])
            return 0.0
        total = len(edl.video_tracks)
        if total <= 0:
            return 0.0
        unique = len({clip.segment_id for clip in edl.video_tracks})
        return safe_rate(total - unique, total)

    def reshoot_stats(db, project_id: str) -> tuple[ReshootCounts, float]:
        rows = db.execute(
            select(t.reshoot_tasks.c.status, func.count())
            .where(t.reshoot_tasks.c.project_id == project_id)
            .group_by(t.reshoot_tasks.c.status)
        ).all()
        counts = ReshootCounts()
        for status, amount in rows:
            value = int(amount or 0)
            counts.total += value
            if status == "pending":
                counts.pending += value
            elif status == "completed":
                counts.completed += value
            elif status == "skipped":
                counts.skipped += value
        return counts, safe_rate(counts.completed, counts.total)

    def partial_replan_stats(db, project_id: str) -> tuple[float | None, int]:
        rows = db.execute(
            select(t.agent_runs.c.payload_json, t.agent_runs.c.duration_ms).where(
                t.agent_runs.c.project_id == project_id
            )
        ).all()
        durations: list[int] = []
        for payload, duration_ms in rows:
            if not isinstance(payload, dict):
                continue
            if payload.get("operation") != PARTIAL_REPLAN_OPERATION:
                continue
            elapsed = payload.get("replan_duration_ms")
            if elapsed is None:
                elapsed = payload.get("duration_ms")
            if elapsed is None:
                elapsed = duration_ms
            durations.append(max(0, int(elapsed or 0)))
        if not durations:
            return None, 0
        return round(sum(durations) / len(durations), DURATION_DIGITS), len(durations)

    def render_stats(db, project_id: str) -> tuple[RenderCounts, float | None]:
        rows = db.execute(
            select(t.edl_versions.c.render_status, func.count())
            .where(t.edl_versions.c.project_id == project_id)
            .group_by(t.edl_versions.c.render_status)
        ).all()
        counts = RenderCounts()
        for status, amount in rows:
            value = int(amount or 0)
            if status == "pending":
                counts.pending += value
            elif status == "rendering":
                counts.rendering += value
            elif status == "completed":
                counts.completed += value
            elif status == "failed":
                counts.failed += value
        finished = counts.completed + counts.failed
        if finished <= 0:
            return counts, None
        return counts, safe_rate(counts.completed, finished)

    def review_scores(row) -> ReviewScoresSummary | None:
        if not row or not row["review_report_json"]:
            return None
        try:
            report = ReviewReport.model_validate(row["review_report_json"])
        except ValidationError:  # pragma: no cover - defensive against legacy rows
            return None
        return ReviewScoresSummary(
            passed=report.passed,
            overall_score=round(float(report.overall_score), DURATION_DIGITS),
            narrative_completeness_score=float(report.narrative_completeness_score),
            visual_quality_score=float(report.visual_quality_score),
            audio_sync_score=float(report.audio_sync_score),
            subtitle_accuracy_score=float(report.subtitle_accuracy_score),
            duplicate_clip_ratio=float(report.duplicate_clip_ratio),
            duration_deviation_ratio=float(report.duration_deviation_ratio),
            issues=list(report.issues),
            suggestions=list(report.suggestions),
        )

    def asset_stats(db, project_id: str) -> AssetStatsSummary:
        assets = count(db, t.media_catalog, t.media_catalog.c.project_id == project_id)
        segments = count(db, t.segments, t.segments.c.project_id == project_id)
        return AssetStatsSummary(
            media_asset_count=assets,
            segment_count=segments,
            # Phase 2 stores no perceptual-hash duplicate flag, so every published
            # segment counts as valid; the field stays for contract stability.
            valid_segment_count=segments,
            life_event_count=count(db, t.life_events, t.life_events.c.project_id == project_id),
            storyboard_version_count=count(
                db, t.storyboards, t.storyboards.c.project_id == project_id
            ),
            edl_version_count=count(
                db, t.edl_versions, t.edl_versions.c.project_id == project_id
            ),
        )

    def cost_summary(*, project_id: str) -> dict[str, Any]:
        raw = providers.cost_meter.summary(project_id=project_id)
        return {
            "total_calls": int(raw.get("calls", 0)),
            "total_tokens": int(raw.get("total_tokens", 0)),
            "latency_ms": round(float(raw.get("latency_ms", 0.0)), DURATION_DIGITS),
            "estimated_cost_cny": float(raw.get("total_cost_cny", 0.0)),
            "by_provider": raw.get("by_provider", {}),
            "by_operation": raw.get("by_operation", {}),
        }

    @router.get(
        "/api/v1/projects/{project_id}/metrics", response_model=ProjectMetricsResponse
    )
    def project_metrics(project_id: UUID, uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        pid = str(project_id)
        storyboard = latest_storyboard(db, pid)
        edl = latest_edl(db, pid)
        coverage_rate, covered, total = story_coverage(storyboard)
        reshoot_counts, reshoot_rate = reshoot_stats(db, pid)
        average_replan, replan_count = partial_replan_stats(db, pid)
        render_counts, render_rate = render_stats(db, pid)
        return ProjectMetricsResponse(
            project_id=project_id,
            story_node_coverage_rate=coverage_rate,
            covered_story_nodes=covered,
            total_story_nodes=total,
            clip_duplicate_rate=clip_duplicate_rate(edl),
            reshoot_completion_rate=reshoot_rate,
            reshoot_counts=reshoot_counts,
            avg_partial_replan_ms=average_replan,
            partial_replan_count=replan_count,
            render_success_rate=render_rate,
            render_counts=render_counts,
            review_scores=review_scores(edl),
            asset_stats=asset_stats(db, pid),
            cost_summary=cost_summary(project_id=pid),
            latest_storyboard_version=(int(storyboard["version"]) if storyboard else None),
            latest_edl_version=(int(edl["version"]) if edl else None),
            generated_at=datetime.now(timezone.utc),
        )

    return router


__all__ = ["PARTIAL_REPLAN_OPERATION", "metrics_routes", "safe_rate"]
