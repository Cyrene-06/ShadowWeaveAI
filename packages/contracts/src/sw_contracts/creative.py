"""Phase 3-5 contracts: life events, semantic search, shooting guidance and narrative planning.

These models are shared by the API, the ``sw_ai`` algorithms and the tests, so the
published JSON stays the single source of truth for both HTTP and WebSocket payloads.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from .models import Contract

# --------------------------------------------------------------------- 枚举常量
LIFE_EVENT_TYPES = (
    "travel_departure",
    "beach_trip",
    "friends_gathering",
    "campus_sports",
    "graduation",
    "daily_vlog",
)
MOODS = ("warm", "nostalgic", "upbeat", "cinematic", "calm", "emotional")
SHOT_TYPES = ("远景", "全景", "中景", "近景", "特写", "空镜")
CAMERA_MOVEMENTS = ("push_in", "pull_out", "pan", "follow", "static", "tilt")
NARRATIVE_STAGES = ("开场", "发展", "转折", "高潮", "收尾")
RESHOOT_STATUSES = ("pending", "completed", "skipped")
RESHOOT_PRIORITIES = ("high", "medium", "low")


# ------------------------------------------------------------------ Phase 3
class EventExtractRequest(Contract):
    force: bool = False
    window_hours: float = Field(default=2.0, gt=0, le=24)


class LifeEventView(Contract):
    id: UUID
    project_id: UUID
    event_type: str
    title: str
    summary: str
    mood: str | None
    tags: list[str]
    start_time: datetime | None
    end_time: datetime | None
    highlight_score: float = Field(ge=0, le=100)
    segment_ids: list[str]


class LifeEventList(Contract):
    items: list[LifeEventView]
    total: int = Field(ge=0)
    event_type: str | None = None
    mood: str | None = None


class EventExtractionResult(Contract):
    project_id: UUID
    segments: int = Field(ge=0)
    groups: int = Field(ge=0)
    events: int = Field(ge=0)
    event_ids: list[UUID]
    event_types: list[str]
    time_window_hours: float = Field(gt=0)
    enriched_segments: int = Field(ge=0)
    skipped_segments: int = Field(ge=0)
    embedding_calls: int = Field(ge=0)
    provider: str
    model: str
    embedding_dim: Literal[1024] = 1024


class SemanticSearchRequest(Contract):
    query: str = Field(min_length=1, max_length=400)
    target: Literal["all", "segments", "events"] = "all"
    top_k: int = Field(default=10, ge=1, le=50)
    event_type: str | None = Field(default=None, max_length=32)
    mood: str | None = Field(default=None, max_length=32)


class SegmentHit(Contract):
    segment_id: UUID
    asset_id: UUID
    name: str
    in_ms: int = Field(ge=0)
    out_ms: int = Field(gt=0)
    caption: str
    transcript: str
    tags: list[str]
    quality_score: float = Field(ge=0, le=100)
    similarity_score: float = Field(ge=0, le=1)
    fusion_score: float = Field(ge=0, le=1)


class EventHit(Contract):
    event_id: UUID
    event_type: str
    title: str
    summary: str
    mood: str | None
    highlight_score: float = Field(ge=0, le=100)
    segment_ids: list[str]
    similarity_score: float = Field(ge=0, le=1)
    fusion_score: float = Field(ge=0, le=1)


class SemanticSearchResult(Contract):
    query: str
    target: Literal["all", "segments", "events"]
    dialect: str
    embedding_dim: Literal[1024] = 1024
    segments: list[SegmentHit]
    events: list[EventHit]
    took_ms: float = Field(ge=0)


# ------------------------------------------------------------------ Phase 4
class ShootingChecklistRequest(Contract):
    user_intent: str | None = Field(default=None, max_length=400)
    item_count: int = Field(default=6, ge=5, le=8)


class ShootingChecklistItem(Contract):
    task_id: str
    stage: Literal["开场", "发展", "转折", "高潮", "收尾"]
    title: str
    shot_type: str
    camera_movement: str
    composition_tip: str
    suggested_duration_sec: int = Field(ge=2, le=15)
    target_mood: str
    priority: int = Field(ge=1, le=8)


class ShootingChecklist(Contract):
    project_id: UUID
    theme: str
    style: str | None
    mood: str | None
    user_intent: str | None
    total: int = Field(ge=5, le=8)
    items: list[ShootingChecklistItem]
    provider: str
    model: str
    latency_ms: float = Field(ge=0)

    @model_validator(mode="after")
    def unique_tasks(self):
        if self.total != len(self.items) or len({item.task_id for item in self.items}) != self.total:
            raise ValueError("checklist total must match unique items")
        return self


class ShootingFrameRequest(Contract):
    frame_base64: str = Field(min_length=1, max_length=8_000_000)
    client_ts_ms: int | None = Field(default=None, ge=0)
    active_task_id: str | None = Field(default=None, max_length=64)
    active_task_title: str | None = Field(default=None, max_length=120)
    request_vlm_advice: bool = False


class FastTrackAnalysis(Contract):
    type: Literal["fast_track"] = "fast_track"
    composition_score: float = Field(ge=0, le=100)
    lighting_status: Literal["good", "underexposed", "overexposed", "backlit"]
    stability_status: Literal["stable", "slight_shake", "shaky"]
    sharpness_score: float = Field(ge=0, le=100)
    subject_center: tuple[float, float] | None
    quick_tips: list[str]
    latency_ms: float = Field(ge=0)


class SemanticTrackAdvice(Contract):
    type: Literal["semantic_advice"] = "semantic_advice"
    camera_movement: Literal["push_in", "pull_out", "pan", "follow", "static", "tilt"]
    suggested_duration_sec: int = Field(ge=1, le=60)
    framing_tip: str = Field(min_length=1)
    task_progress_hint: str = Field(min_length=1)
    spoken_guidance: str = Field(min_length=1)
    scene: str = Field(min_length=1)
    latency_ms: float = Field(ge=0)


class ShootingFrameAnalysis(Contract):
    project_id: UUID
    client_ts_ms: int | None
    fast_track: FastTrackAnalysis
    semantic_advice: SemanticTrackAdvice | None = None


# ------------------------------------------------------------------ Phase 5
class IntentParseRequest(Contract):
    prompt_text: str = Field(min_length=1, max_length=2000)
    target_duration_sec: int | None = Field(default=None, ge=5, le=28_800)
    style: str | None = Field(default=None, max_length=64)
    mood: Literal["warm", "nostalgic", "upbeat", "cinematic", "calm", "emotional"] | None = None


class CreativeIntent(Contract):
    theme: str = Field(min_length=1, max_length=120)
    target_duration_sec: int = Field(ge=5, le=28_800)
    narrative_stages: list[str] = Field(min_length=3, max_length=6)
    mood_arc: list[str] = Field(min_length=1, max_length=8)
    visual_style: str = Field(min_length=1, max_length=64)
    pacing: Literal["slow", "medium", "fast"]
    must_include: list[str]
    user_constraints: list[str]


class IntentParseResult(Contract):
    project_id: UUID
    revision: int = Field(ge=1)
    intent: CreativeIntent
    provider: str
    model: str
    is_mock: bool
    latency_ms: float = Field(ge=0)


class NarrativeNode(Contract):
    node_id: str = Field(min_length=1, max_length=16)
    order_index: int = Field(ge=0)
    stage: str = Field(min_length=1, max_length=32)
    title: str = Field(min_length=1, max_length=60)
    goal: str = Field(min_length=1, max_length=500)
    target_mood: str
    duration_budget_sec: float = Field(ge=0)
    required_visuals: list[str]
    shot_type: str
    camera_movement: str
    matched_segment_ids: list[UUID] = Field(default_factory=list)
    coverage_score: float = Field(default=0.0, ge=0, le=1)
    is_missing: bool = False
    missing_reason: str | None = None


class NarrativeEdge(Contract):
    from_node_id: str
    to_node_id: str
    transition_note: str


class NarrativeGraph(Contract):
    nodes: list[NarrativeNode]
    edges: list[NarrativeEdge]
    total_duration_budget_sec: float = Field(ge=0)


class CoverageReport(Contract):
    overall_coverage: float = Field(ge=0, le=1)
    total_nodes: int = Field(ge=0)
    covered_nodes: int = Field(ge=0)
    missing_nodes: int = Field(ge=0)
    duplicate_penalty_applied: bool
    node_scores: dict[str, float]


class StoryboardGenerateRequest(Contract):
    coverage_threshold: float = Field(default=0.6, gt=0, le=1)
    prompt_override: str | None = Field(default=None, max_length=2000)


class ReshootTaskView(Contract):
    id: UUID
    project_id: UUID
    storyboard_id: UUID
    node_id: str
    node_stage: str
    missing_reason: str
    guidance_text: str = Field(min_length=1)
    shot_type: str
    camera_movement: str
    target_mood: str
    suggested_duration_sec: int = Field(ge=1, le=60)
    priority: Literal["high", "medium", "low"]
    status: Literal["pending", "completed", "skipped"]
    fulfilled_asset_id: str | None
    created_at: datetime | None = None


class ReshootTaskUpdate(Contract):
    status: Literal["pending", "completed", "skipped"]


class StoryboardView(Contract):
    id: UUID
    project_id: UUID
    version: int = Field(ge=1)
    outline_text: str
    narrative_graph: NarrativeGraph
    coverage_report: CoverageReport
    overall_coverage: float = Field(ge=0, le=1)
    missing_node_count: int = Field(ge=0)
    reshoot_tasks: list[ReshootTaskView]
    created_at: datetime | None = None


class ReshootFulfillRequest(Contract):
    new_asset_id: UUID


class ReshootFulfillResult(Contract):
    previous_coverage: float = Field(ge=0, le=1)
    new_coverage: float = Field(ge=0, le=1)
    task: ReshootTaskView
    storyboard: StoryboardView


class ProviderCostSummary(Contract):
    calls: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    total_cost_cny: float = Field(ge=0)
    by_provider: dict[str, Any]


__all__ = [name for name in dir() if name[0].isupper()]
