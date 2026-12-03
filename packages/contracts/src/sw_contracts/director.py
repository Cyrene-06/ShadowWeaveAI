"""Phase 6-8 contracts: multi-agent direction, EDL versions, rendering and metrics.

Everything here is shared by the API, the ``sw_ai`` engines and the tests, so the
published JSON stays the single source of truth for HTTP payloads:

* Phase 6 - ``AgentRunRequest`` / ``AgentConfirmRequest`` / ``AgentWorkflowResponse``
  and ``AgentRunRead`` (one audited decision per graph node);
* Phase 7 - the three-layer ``EDLDocument`` (video / subtitle / audio), the strict
  ``ReviewReport``, the version chain (``EDLVersionSummary`` / ``EDLVersionDetail``),
  the node-scoped diff and the natural-language replan / rollback / render receipts;
* Phase 8 - ``ProjectMetricsResponse`` with zero-division-safe rates and explicit
  numerator/denominator counts.

``models.py`` is deliberately untouched: it is the frozen Phase 1/2 contract surface
that ``scripts/export_contracts.py --check`` compares against.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from .creative import MOODS
from .models import Contract

# --------------------------------------------------------------------- 枚举常量
TRANSITIONS = ("cut", "fade", "crossfade")
AUDIO_TRACK_TYPES = ("bgm", "voiceover", "ambient")
EDL_RENDER_STATUSES = ("pending", "rendering", "completed", "failed")
WORKFLOW_STATUSES = ("running", "waiting_confirmation", "completed", "failed", "aborted")
CONFIRM_ACTIONS = ("continue", "abort")
CHANGE_TYPES = ("added", "modified", "removed")
BGM_ENERGY_LEVELS = ("low", "medium", "high")
BGM_MOODS = MOODS


# ------------------------------------------------------------------ Phase 6 / 7
class VideoTrackItem(Contract):
    """One use of a source clip on the film timeline."""

    clip_id: str = Field(min_length=1, max_length=64)
    narrative_node_id: str = Field(min_length=1, max_length=64)
    segment_id: str = Field(min_length=1, max_length=64)
    asset_id: str = Field(min_length=1, max_length=64)
    asset_key: str | None = Field(default=None, max_length=512)
    source_in: float = Field(ge=0)
    source_out: float = Field(gt=0)
    timeline_in: float = Field(ge=0)
    timeline_out: float = Field(gt=0)
    transition_in: Literal["cut", "fade", "crossfade"] = "cut"
    speed: float = Field(default=1.0, gt=0, le=4)
    reason: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def ranges(self):
        if self.source_out <= self.source_in:
            raise ValueError("empty or reversed source interval")
        if self.timeline_out <= self.timeline_in:
            raise ValueError("empty or reversed timeline interval")
        return self


class SubtitleTrackItem(Contract):
    """One subtitle line, bound to the narrative node it belongs to."""

    id: str = Field(min_length=1, max_length=64)
    narrative_node_id: str = Field(min_length=1, max_length=64)
    start_sec: float = Field(ge=0)
    end_sec: float = Field(gt=0)
    text: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def ordered(self):
        if self.end_sec <= self.start_sec:
            raise ValueError("subtitle interval is empty or reversed")
        return self


class AudioTrackItem(Contract):
    """One BGM / voiceover / ambient entry on the audio timeline."""

    id: str = Field(min_length=1, max_length=64)
    track_type: Literal["bgm", "voiceover", "ambient"]
    narrative_node_id: str | None = Field(default=None, max_length=64)
    bgm_track_id: str | None = Field(default=None, max_length=64)
    audio_key: str | None = Field(default=None, max_length=512)
    voiceover_text: str | None = Field(default=None, max_length=2000)
    start_sec: float = Field(ge=0)
    end_sec: float = Field(gt=0)
    volume: float = Field(default=1.0, ge=0, le=2)
    duck_under_voiceover: bool = True
    fade_in: float = Field(default=0.5, ge=0, le=10)
    fade_out: float = Field(default=0.5, ge=0, le=10)

    @model_validator(mode="after")
    def ordered(self):
        if self.end_sec <= self.start_sec:
            raise ValueError("audio interval is empty or reversed")
        if self.track_type == "voiceover" and not (self.voiceover_text or self.audio_key):
            raise ValueError("voiceover requires text or an existing audio key")
        return self


class EDLDocument(Contract):
    """A complete edit decision list for one immutable version."""

    resolution: str = Field(default="1280x720", pattern=r"^\d{2,5}x\d{2,5}$")
    fps: int = Field(default=30, ge=1, le=120)
    total_duration_sec: float = Field(gt=0)
    video_tracks: list[VideoTrackItem] = Field(min_length=1, max_length=200)
    subtitle_tracks: list[SubtitleTrackItem] = Field(default_factory=list, max_length=500)
    audio_tracks: list[AudioTrackItem] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def ordered_timeline(self):
        previous = 0.0
        for clip in self.video_tracks:
            if clip.timeline_in + 1e-3 < previous:
                raise ValueError(f"timeline regresses at node {clip.narrative_node_id}")
            previous = clip.timeline_out
        return self

    def node_order(self) -> list[str]:
        """Narrative node order as edited on the timeline (deduplicated)."""
        return list(dict.fromkeys(clip.narrative_node_id for clip in self.video_tracks))


class ReviewReport(Contract):
    """Structured reviewer verdict (all rates are 0..1, the score is 0..100)."""

    passed: bool
    overall_score: float = Field(ge=0, le=100)
    narrative_completeness_score: float = Field(ge=0, le=1)
    visual_quality_score: float = Field(ge=0, le=1)
    audio_sync_score: float = Field(ge=0, le=1)
    subtitle_accuracy_score: float = Field(ge=0, le=1)
    duplicate_clip_ratio: float = Field(ge=0, le=1)
    duration_deviation_ratio: float = Field(ge=0)
    issues: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class EDLVersionSummary(Contract):
    """Version list item: counts only, never the whole document."""

    id: UUID
    project_id: UUID
    version: int = Field(ge=1)
    parent_version: int | None = None
    change_summary: str = ""
    render_status: Literal["pending", "rendering", "completed", "failed"]
    output_video_path: str | None = None
    total_duration_sec: float = Field(ge=0)
    video_clip_count: int = Field(ge=0)
    subtitle_count: int = Field(ge=0)
    audio_track_count: int = Field(ge=0)
    review_passed: bool | None = None
    created_at: datetime


class EDLVersionDetail(EDLVersionSummary):
    """One version plus the full EDL and the reviewer report."""

    edl: EDLDocument
    review_report: ReviewReport | None = None


class EDLManualUpdateRequest(Contract):
    """Human timeline tweak: the full document is validated, then version + 1."""

    edl: EDLDocument
    change_summary: str = Field(default="前端时间轴手动微调", max_length=2000)


class EDLNaturalLanguageEditRequest(Contract):
    """Natural-language partial replan request."""

    instruction: str = Field(min_length=1, max_length=2000)
    base_version: int | None = Field(default=None, ge=1)


class EDLPartialReplanResponse(Contract):
    """Only the affected nodes were recomputed; everything else stayed locked."""

    base_version: int = Field(ge=1)
    new_version: int = Field(ge=1)
    affected_node_ids: list[str]
    preserved_node_ids: list[str]
    replan_duration_ms: int = Field(ge=0)
    change_summary: str
    edl_version: int = Field(ge=1)


class EDLVideoChange(Contract):
    narrative_node_id: str
    change_type: Literal["added", "modified", "removed"]
    changed_fields: list[str] = Field(default_factory=list)
    before: VideoTrackItem | None = None
    after: VideoTrackItem | None = None


class EDLSubtitleChange(Contract):
    narrative_node_id: str
    subtitle_id: str
    change_type: Literal["added", "modified", "removed"]
    changed_fields: list[str] = Field(default_factory=list)
    before: SubtitleTrackItem | None = None
    after: SubtitleTrackItem | None = None


class EDLAudioChange(Contract):
    narrative_node_id: str | None = None
    audio_id: str
    track_type: Literal["bgm", "voiceover", "ambient"]
    change_type: Literal["added", "modified", "removed"]
    changed_fields: list[str] = Field(default_factory=list)
    before: AudioTrackItem | None = None
    after: AudioTrackItem | None = None


class EDLDiffResponse(Contract):
    """Structured diff grouped by narrative node and by track."""

    v1: int = Field(ge=1)
    v2: int = Field(ge=1)
    unchanged_node_ids: list[str]
    changed_node_ids: list[str]
    video_changes: list[EDLVideoChange] = Field(default_factory=list)
    subtitle_changes: list[EDLSubtitleChange] = Field(default_factory=list)
    audio_changes: list[EDLAudioChange] = Field(default_factory=list)
    duration_delta_sec: float


class EDLRollbackResponse(Contract):
    """Rollback copies history into a new immutable version."""

    target_version: int = Field(ge=1)
    new_version: int = Field(ge=1)
    parent_version: int = Field(ge=1)
    change_summary: str
    edl_version: EDLVersionSummary
    created_at: datetime


class EDLRenderRequest(Contract):
    sync: bool = True


class EDLRenderResponse(Contract):
    version: int = Field(ge=1)
    render_status: Literal["pending", "rendering", "completed", "failed"]
    output_video_path: str | None = None
    duration_sec: float | None = Field(default=None, ge=0)
    method: str | None = Field(default=None, max_length=32)
    srt_generated: bool = False
    message: str = "ok"


# --------------------------------------------------------------------- Phase 6
class AgentRunRequest(Contract):
    """Start the 7-agent workflow for one project."""

    prompt: str | None = Field(default=None, max_length=2000)
    auto_skip_missing: bool = False
    coverage_threshold: float = Field(default=0.6, ge=0.05, le=0.95)


class AgentConfirmRequest(Contract):
    action: Literal["continue", "abort"]
    note: str | None = Field(default=None, max_length=500)


class AgentRunRead(Contract):
    """One audited agent step (``payload`` is the structured node output)."""

    id: UUID
    project_id: UUID
    thread_id: str
    agent_name: str
    step_index: int = Field(ge=0)
    status: str
    decision_summary: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int = Field(default=0, ge=0)
    created_at: datetime


class AgentWorkflowResponse(Contract):
    """Workflow receipt: thread id, status, produced version and the step trace."""

    thread_id: str
    status: Literal["running", "waiting_confirmation", "completed", "failed", "aborted"]
    edl_version: int | None = None
    review_report: ReviewReport | None = None
    pending_reshoot_count: int = Field(default=0, ge=0)
    decision_logs: list[AgentRunRead] = Field(default_factory=list)


# --------------------------------------------------------------------- Phase 6 BGM
class BgmTrackRead(Contract):
    """One preset royalty-free BGM track."""

    id: UUID
    title: str
    mood_tags: list[str]
    style_tags: list[str]
    energy_level: Literal["low", "medium", "high"]
    tempo_bpm: int | None = Field(default=None, ge=30, le=300)
    duration_sec: float | None = Field(default=None, ge=0)
    storage_path: str
    license_note: str | None = None
    is_active: bool = True


class BgmListResponse(Contract):
    items: list[BgmTrackRead]
    total: int = Field(ge=0)
    mood: str | None = None
    energy_level: str | None = None


class BgmRecommendItem(Contract):
    track: BgmTrackRead
    score: float = Field(ge=0)
    matched: list[str] = Field(default_factory=list)


class BgmRecommendResponse(Contract):
    mood: str | None = None
    style: str | None = None
    energy_level: str | None = None
    items: list[BgmRecommendItem] = Field(default_factory=list)


# --------------------------------------------------------------------- Phase 8
class ReshootCounts(Contract):
    total: int = Field(default=0, ge=0)
    pending: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)


class RenderCounts(Contract):
    pending: int = Field(default=0, ge=0)
    rendering: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)


class ReviewScoresSummary(Contract):
    passed: bool
    overall_score: float = Field(ge=0, le=100)
    narrative_completeness_score: float = Field(ge=0, le=1)
    visual_quality_score: float = Field(ge=0, le=1)
    audio_sync_score: float = Field(ge=0, le=1)
    subtitle_accuracy_score: float = Field(ge=0, le=1)
    duplicate_clip_ratio: float = Field(default=0.0, ge=0, le=1)
    duration_deviation_ratio: float = Field(default=0.0, ge=0)
    issues: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class AssetStatsSummary(Contract):
    media_asset_count: int = Field(default=0, ge=0)
    segment_count: int = Field(default=0, ge=0)
    valid_segment_count: int = Field(default=0, ge=0)
    life_event_count: int = Field(default=0, ge=0)
    storyboard_version_count: int = Field(default=0, ge=0)
    edl_version_count: int = Field(default=0, ge=0)


class ProjectMetricsResponse(Contract):
    """Competition dashboard metrics; every rate is zero-division safe."""

    project_id: UUID
    story_node_coverage_rate: float = Field(ge=0, le=1)
    covered_story_nodes: int = Field(default=0, ge=0)
    total_story_nodes: int = Field(default=0, ge=0)
    clip_duplicate_rate: float = Field(ge=0, le=1)
    reshoot_completion_rate: float = Field(ge=0, le=1)
    reshoot_counts: ReshootCounts = Field(default_factory=ReshootCounts)
    avg_partial_replan_ms: float | None = Field(default=None, ge=0)
    partial_replan_count: int = Field(default=0, ge=0)
    render_success_rate: float | None = Field(default=None, ge=0, le=1)
    render_counts: RenderCounts = Field(default_factory=RenderCounts)
    review_scores: ReviewScoresSummary | None = None
    asset_stats: AssetStatsSummary = Field(default_factory=AssetStatsSummary)
    cost_summary: dict[str, Any] = Field(default_factory=dict)
    latest_storyboard_version: int | None = Field(default=None, ge=1)
    latest_edl_version: int | None = Field(default=None, ge=1)
    generated_at: datetime


__all__ = [name for name in dir() if name[0].isupper()]
