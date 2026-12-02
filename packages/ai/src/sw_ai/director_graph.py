"""Phase 6: the LangGraph 7-agent collaborative director.

Main graph (a real ``langgraph.graph.StateGraph``, compiled per run)::

    START -> director -> vision -> writer -> camera
                                     ├─(gaps & no auto-skip & not confirmed) -> pause -> END
                                     └─-> editor -> audio -> reviewer
                                              ↑                   │
                                              └─(rejected & retry<2)─┘
                                                                  └─-> finalize -> END

* ``pause`` writes an ``agent_runs`` row (``status='waiting_confirmation'``) whose
  ``payload_json`` holds the whole serialisable state, so ``confirm`` can resume;
* ``finalize`` persists exactly one immutable EDL version and flips the workflow to
  ``completed`` (review passed) or ``failed`` (retries exhausted);
* the resume graph starts at ``editor`` and only re-runs ``editor -> audio ->
  reviewer``, so a human confirmation never re-pays for LLM or embedding calls;
* every node is timed and audited through :meth:`DirectorBackend.record_run`.

This module owns **no SQL**: the API implements :class:`DirectorBackend` with
SQLAlchemy Core, exactly like ``sw_ai.events`` / ``sw_ai.narrative`` do.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Protocol, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from sw_contracts.creative import CoverageReport, CreativeIntent, NarrativeGraph, NarrativeNode
from sw_contracts.director import EDLDocument, ReviewReport

from .bgm_library import MOOD_LABELS, default_energy_for_pacing
from .edl_engine import attach_audio, compose_edl
from .events import SegmentRecord
from .narrative import (
    ParsedIntent,
    StoryboardDraft,
    draft_storyboard,
    outline,
    parse_intent,
    reshoot_specs,
)
from .providers import EmbeddingProvider, LLMProvider, clamp

logger = logging.getLogger(__name__)

#: The seven creative agents plus the two graph control nodes.
AGENT_NAMES: tuple[str, ...] = (
    "director", "vision", "writer", "camera", "editor", "audio", "reviewer",
)
#: ``agent_runs.agent_name`` of the human-in-the-loop control node.
HUMAN_CONFIRMATION_AGENT = "human_confirmation"
#: Hard retry ceiling: the reviewer can send the cut back to the editor twice.
MAX_REVIEW_RETRIES = 2
#: LangGraph recursion budget (7 nodes + 2 retries = 13 steps, with headroom).
RECURSION_LIMIT = 40

#: Reviewer thresholds (all explainable and asserted by the tests).
MAX_DUPLICATE_RATIO = 0.05
MAX_DURATION_DEVIATION = 0.15
MIN_SUBTITLE_ACCURACY = 0.75
MIN_AUDIO_SYNC = 0.6
MIN_OVERALL_SCORE = 65.0
AUDIO_TOLERANCE = 0.6

#: Pacing -> shots per second, used for the director's scheduling directive.
PACING_SHOT_DENSITY: dict[str, float] = {"slow": 0.25, "medium": 0.4, "fast": 0.7}
#: One narration line never exceeds this many characters.
MAX_SCRIPT_LENGTH = 160


# --------------------------------------------------------------------- backend
class DirectorBackend(Protocol):
    """Everything the graph needs from the API (implemented with SQLAlchemy Core)."""

    project_id: str
    project_name: str
    llm: LLMProvider
    embedding: EmbeddingProvider

    def segments(self) -> list[SegmentRecord]:
        """Enriched, active published segments of the project."""

    def asset_keys(self) -> dict[str, str]:
        """``asset_id -> storage key`` for the renderer."""

    def events(self) -> list[dict[str, Any]]:
        """Life-event rows (may be empty)."""

    def latest_intent(self) -> dict[str, Any] | None:
        """The newest persisted ``CreativeIntent`` payload, if any."""

    def latest_storyboard(self) -> dict[str, Any] | None:
        """``{"id", "version", "narrative_graph", "coverage_report", "coverage_threshold"}``."""

    def store_storyboard(self, draft: StoryboardDraft, *, prompt: str | None,
                         threshold: float) -> dict[str, Any]:
        """Persist a new storyboard version; returns ``{"id", "version"}``."""

    def sync_reshoot_tasks(self, storyboard_id: str, draft: StoryboardDraft) -> list[dict[str, Any]]:
        """Upsert one task per missing node; returns the tasks with their status."""

    def recommend_bgm(self, mood: str, energy: str) -> dict[str, Any] | None:
        """Best preset track for a mood (``id`` / ``title`` / ``storage_path``)."""

    def store_edl_version(self, edl: EDLDocument, review: ReviewReport | None,
                          summary: str) -> int:
        """Insert an immutable version (``max(version) + 1``) and return its number."""

    def record_run(self, *, agent_name: str, thread_id: str, step_index: int, status: str,
                   summary: str, payload: dict[str, Any], duration_ms: int) -> dict[str, Any]:
        """Write one ``agent_runs`` audit row and return it as a dict."""

    def pending_reshoot_count(self) -> int:
        """Number of ``reshoot_tasks`` still ``pending`` for the project."""


# ----------------------------------------------------------------------- state
class AgentState(TypedDict, total=False):
    """The serialisable state passed between graph nodes.

    Every value must survive ``json.dumps`` because a paused workflow stores the whole
    state in ``agent_runs.payload_json`` (no ORM object may leak into it).
    """

    project_id: str
    thread_id: str
    step_index: int
    user_prompt: str | None
    auto_skip_missing: bool
    coverage_threshold: float
    confirmed_continue: bool

    creative_intent: dict[str, Any]
    available_segments: list[dict[str, Any]]
    life_events: list[dict[str, Any]]

    storyboard_id: str | None
    storyboard_version: int | None
    narrative_graph: dict[str, Any]
    reshoot_tasks: list[dict[str, Any]]
    script_by_node: dict[str, str]

    edl_draft: dict[str, Any]
    selected_bgm_ids: list[str]

    review_report: dict[str, Any] | None
    review_passed: bool
    retry_count: int

    status: str
    edl_version: int | None
    decision_logs: list[dict[str, Any]]


@dataclass(slots=True)
class NodeOutcome:
    """A node's state delta plus what the audit trail should record."""

    update: dict[str, Any]
    summary: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WorkflowResult:
    """What the API turns into ``AgentWorkflowResponse``."""

    thread_id: str
    status: str
    edl_version: int | None = None
    review_report: dict[str, Any] | None = None
    pending_reshoot_count: int = 0
    decision_logs: list[dict[str, Any]] = field(default_factory=list)
    edl: EDLDocument | None = None


# --------------------------------------------------------------------- helpers
def json_safe(value: Any) -> Any:
    """Recursively convert datetimes / UUIDs so a state snapshot stays serialisable."""
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def visual_segment(record: SegmentRecord, asset_key: str) -> dict[str, Any]:
    """Flatten one enriched record into the JSON shape the editor consumes."""
    return {
        "id": str(record.segment_id),
        "asset_id": str(record.asset_id),
        "asset_key": asset_key or "",
        "segment_index": int(record.in_ms // 1000),
        "start_sec": round(record.in_ms / 1000.0, 3),
        "end_sec": round(record.out_ms / 1000.0, 3),
        "duration_sec": round(record.duration_ms / 1000.0, 3),
        "caption": (record.caption or "")[:500],
        "transcript": (record.transcript or "")[:500],
        "quality_score": round(clamp(record.quality_score, 0.0, 100.0), 2),
        "tags": list(record.tags),
        "mood": record.mood,
        "scene": record.scene,
    }


def _execute(
    backend: DirectorBackend,
    state: AgentState,
    agent_name: str,
    handler: Callable[[], NodeOutcome],
) -> dict[str, Any]:
    """Run one node with timing, auditing and a decision-log entry."""
    step = int(state.get("step_index") or 0)
    thread_id = str(state.get("thread_id") or "")
    started = time.perf_counter()
    try:
        outcome = handler()
    except Exception as exc:
        duration_ms = max(0, int((time.perf_counter() - started) * 1000))
        backend.record_run(
            agent_name=agent_name, thread_id=thread_id, step_index=step, status="failed",
            summary=f"{agent_name} 执行失败：{exc.__class__.__name__}",
            payload={"error": f"{exc.__class__.__name__}: {exc}"[:500]},
            duration_ms=duration_ms,
        )
        logger.warning(
            "agent node failed | project=%s thread=%s agent=%s error=%s",
            backend.project_id, thread_id, agent_name, exc.__class__.__name__,
        )
        raise

    duration_ms = max(0, int((time.perf_counter() - started) * 1000))
    payload = json_safe(outcome.payload)
    row = backend.record_run(
        agent_name=agent_name, thread_id=thread_id, step_index=step, status="completed",
        summary=outcome.summary[:4000], payload=payload, duration_ms=duration_ms,
    )
    entry = {
        "id": str(row.get("id") or uuid.uuid4()),
        "project_id": backend.project_id,
        "thread_id": thread_id,
        "agent_name": agent_name,
        "step_index": step,
        "status": "completed",
        "decision_summary": outcome.summary[:4000],
        "payload": payload,
        "duration_ms": duration_ms,
        "created_at": json_safe(row.get("created_at")) or datetime.now().isoformat(),
    }
    update = dict(outcome.update)
    update["step_index"] = step + 1
    update["decision_logs"] = [*(state.get("decision_logs") or []), entry]
    return update


# ---------------------------------------------------------------------- nodes
def director_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Turn the creative brief into a global scheduling directive."""

    def handler() -> NodeOutcome:
        prompt = (state.get("user_prompt") or "").strip()
        if prompt:
            parsed: ParsedIntent = parse_intent(prompt, provider=backend.llm)
            source = "用户需求解析"
        else:
            stored = backend.latest_intent()
            if stored:
                parsed = ParsedIntent(
                    intent=CreativeIntent.model_validate(stored), provider="stored_intent",
                    model="project_intent", is_mock=True, latency_ms=0.0,
                )
                source = "项目既有意图"
            else:
                parsed = parse_intent(backend.project_name, provider=backend.llm)
                source = "项目名称推导"

        intent = parsed.intent
        density = PACING_SHOT_DENSITY.get(intent.pacing, 0.4)
        mood_arc = list(intent.mood_arc) or ["warm"]
        directive = {
            "theme": intent.theme,
            "target_duration_sec": int(intent.target_duration_sec),
            "pacing": intent.pacing,
            "mood_arc": mood_arc,
            "visual_style": intent.visual_style,
            "narrative_stages": list(intent.narrative_stages),
            "must_include": list(intent.must_include),
            "user_constraints": list(intent.user_constraints),
            "shot_density_per_sec": density,
            "avg_shot_duration_sec": round(clamp(1.0 / density, 1.5, 12.0), 2),
        }
        summary = (
            f"确定主题「{intent.theme}」（{source}）：目标时长 {intent.target_duration_sec}s、"
            f"{_pacing_label(intent.pacing)}，情绪曲线 {' → '.join(mood_arc)}，"
            f"视觉风格「{intent.visual_style}」，平均镜头时长约 "
            f"{directive['avg_shot_duration_sec']}s。"
        )
        return NodeOutcome(
            update={
                "creative_intent": {**intent.model_dump(mode="json"), "directive": directive},
                "status": "running",
            },
            summary=summary,
            payload={
                "intent": intent.model_dump(mode="json"),
                "directive": directive,
                "provider": parsed.provider,
                "model": parsed.model,
                "is_mock": parsed.is_mock,
            },
        )

    return _execute(backend, state, "director", handler)


def vision_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Inventory the usable footage (read-only: choosing clips is the editor's job)."""

    def handler() -> NodeOutcome:
        records = backend.segments()
        keys = backend.asset_keys()
        segments = [visual_segment(record, keys.get(str(record.asset_id), "")) for record in records]
        events = backend.events()

        usable = round(sum(item["duration_sec"] for item in segments), 2)
        average = (
            round(sum(item["quality_score"] for item in segments) / len(segments), 2)
            if segments
            else 0.0
        )
        # Semantic duplicates: identical caption+transcript pairs are the same beat
        # twice, which is what the reviewer's duplicate-clip ratio penalises.
        seen: set[str] = set()
        duplicates = 0
        for item in segments:
            signature = f"{item['caption']}|{item['transcript']}".strip().lower()
            if signature and signature in seen:
                duplicates += 1
            seen.add(signature)

        highlights = [str(item.get("title") or "") for item in events[:3]]
        payload = {
            "segments": len(segments),
            "usable_duration_sec": usable,
            "avg_quality_score": average,
            "duplicate_segments": duplicates,
            "life_events": len(events),
            "highlights": highlights,
        }
        summary = (
            f"盘点素材：{len(segments)} 个可用镜头（平均质量 {average:.1f}，可用时长 "
            f"{usable:.1f}s），同义重复片段 {duplicates} 个，生活事件画像 {len(events)} 个"
            + (f"，高光事件：{'、'.join(highlights)}。" if highlights else "。")
        )
        return NodeOutcome(
            update={"available_segments": segments, "life_events": json_safe(events)},
            summary=summary,
            payload=payload,
        )

    return _execute(backend, state, "vision", handler)


def writer_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Reuse or create the storyboard, then write one narration line per node."""

    def handler() -> NodeOutcome:
        threshold = float(state.get("coverage_threshold") or 0.6)
        intent_payload = state.get("creative_intent") or {}
        intent = CreativeIntent.model_validate(
            {key: value for key, value in intent_payload.items() if key != "directive"}
        )
        segments = [
            SegmentRecord(
                segment_id=str(item["id"]),
                asset_id=str(item["asset_id"]),
                project_id=backend.project_id,
                name=str(item.get("caption") or item.get("id")),
                in_ms=int(round(_number(item.get("start_sec")) * 1000)),
                out_ms=int(round(_number(item.get("end_sec")) * 1000)),
                transcript=str(item.get("transcript") or ""),
                caption=str(item.get("caption") or ""),
                tags=[str(tag) for tag in item.get("tags") or []],
                mood=item.get("mood"),
                scene=item.get("scene"),
                quality_score=_number(item.get("quality_score"), 60.0),
            )
            for item in state.get("available_segments") or []
        ]

        storyboard = backend.latest_storyboard()
        graph_payload = (storyboard or {}).get("narrative_graph") or {}
        reused = bool(storyboard) and bool(graph_payload.get("nodes"))
        if reused:
            graph = NarrativeGraph.model_validate(graph_payload)
            storyboard_id = str(storyboard["id"])
            storyboard_version = int(storyboard["version"])
            threshold = float(storyboard.get("coverage_threshold") or threshold)
            draft = StoryboardDraft(
                graph=graph,
                coverage=CoverageReport.model_validate(storyboard.get("coverage_report") or {}),
                outline_text=str(storyboard.get("outline_text") or ""),
                threshold=threshold,
            )
        else:
            draft = draft_storyboard(intent, segments, embedding=backend.embedding, threshold=threshold)
            stored = backend.store_storyboard(
                draft, prompt=state.get("user_prompt"), threshold=threshold
            )
            storyboard_id = str(stored["id"])
            storyboard_version = int(stored["version"])
            graph = draft.graph

        scripts = {
            node.node_id: _build_script(node, intent.theme)
            for node in sorted(graph.nodes, key=lambda item: item.order_index)
        }
        tasks = backend.sync_reshoot_tasks(storyboard_id, draft)
        pending = sum(1 for item in tasks if str(item.get("status")) == "pending")
        missing = sum(1 for node in graph.nodes if node.is_missing)
        budget = round(sum(_number(node.duration_budget_sec) for node in graph.nodes), 1)
        payload = {
            "storyboard_id": storyboard_id,
            "storyboard_version": storyboard_version,
            "reused": reused,
            "nodes": [
                {
                    "node_id": node.node_id,
                    "stage": node.stage,
                    "title": node.title,
                    "target_mood": node.target_mood,
                    "duration_budget_sec": round(_number(node.duration_budget_sec), 2),
                    "coverage_score": round(_number(node.coverage_score), 4),
                    "is_missing": node.is_missing,
                    "script": scripts[node.node_id],
                }
                for node in sorted(graph.nodes, key=lambda item: item.order_index)
            ],
            "total_duration_budget_sec": budget,
            "missing_nodes": missing,
            "pending_reshoot_count": pending,
        }
        summary = (
            f"{'复用' if reused else '生成'}故事板 v{storyboard_version}：{len(graph.nodes)} 个叙事节点 / "
            f"时间预算 {budget:.1f}s，为 {len(scripts)} 个节点撰写旁白与字幕脚本"
            + (f"，其中 {missing} 个节点素材不足。" if missing else "，素材全部覆盖。")
        )
        return NodeOutcome(
            update={
                "storyboard_id": storyboard_id,
                "storyboard_version": storyboard_version,
                "narrative_graph": graph.model_dump(mode="json"),
                "script_by_node": scripts,
                "reshoot_tasks": tasks,
                "coverage_threshold": threshold,
            },
            summary=summary,
            payload=payload,
        )

    return _execute(backend, state, "writer", handler)


def camera_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Summarise the gaps and their executable reshoot guidance."""

    def handler() -> NodeOutcome:
        graph = NarrativeGraph.model_validate(state.get("narrative_graph") or {})
        tasks = list(state.get("reshoot_tasks") or [])
        pending = [item for item in tasks if str(item.get("status")) == "pending"]
        missing_ids = sorted(node.node_id for node in graph.nodes if node.is_missing)
        auto_skip = bool(state.get("auto_skip_missing"))
        confirmed = bool(state.get("confirmed_continue"))

        if pending:
            guide = "；".join(
                f"{item.get('node_stage')}（{item.get('priority')}）：{str(item.get('guidance_text'))[:60]}"
                for item in pending[:3]
            )
            if auto_skip:
                decision = "已开启 auto_skip_missing，剪辑 Agent 将跳过缺口继续成片。"
            elif confirmed:
                decision = "已获得人工确认，剪辑 Agent 将跳过缺口继续成片。"
            else:
                decision = "未开启自动跳过，工作流将在此中断并等待人工确认。"
            summary = (
                f"检测到 {len(pending)} 个待补拍节点（叙事图标记缺失 {len(missing_ids)} 个）："
                f"{guide}。{decision}"
            )
        else:
            summary = f"全部 {len(graph.nodes)} 个叙事节点素材齐备，无需补拍，可直接进入剪辑。"

        payload = {
            "missing_node_ids": missing_ids,
            "pending_count": len(pending),
            "total_tasks": len(tasks),
            "auto_skip_missing": auto_skip,
            "confirmed_continue": confirmed,
            "needs_confirmation": bool(pending) and not auto_skip and not confirmed,
            "tasks": tasks,
        }
        return NodeOutcome(update={"reshoot_tasks": tasks}, summary=summary, payload=payload)

    return _execute(backend, state, "camera", handler)


def editor_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Compose the video + subtitle tracks from the graph and the clip pool."""

    def handler() -> NodeOutcome:
        graph = NarrativeGraph.model_validate(state.get("narrative_graph") or {})
        intent = state.get("creative_intent") or {}
        target = _number(intent.get("target_duration_sec"))
        pacing = str(intent.get("pacing") or "medium")
        previous_report = state.get("review_report") or None
        retry_count = int(state.get("retry_count") or 0)
        if previous_report and previous_report.get("passed") is False:
            retry_count += 1

        edl = compose_edl(
            list(graph.nodes),
            list(state.get("available_segments") or []),
            dict(state.get("script_by_node") or {}),
            target_duration_sec=target,
            pacing=pacing,
            retry_count=retry_count,
            previous_report=previous_report,
            previous_edl=state.get("edl_draft") or {},
        )
        total = float(edl.total_duration_sec)
        deviation = round(abs(total - target) / target, 4) if target > 0 else 0.0
        payload = {
            "video_tracks": len(edl.video_tracks),
            "subtitle_tracks": len(edl.subtitle_tracks),
            "total_duration_sec": total,
            "target_duration_sec": target,
            "duration_deviation_ratio": deviation,
            "retry_count": retry_count,
            "transitions": [clip.transition_in for clip in edl.video_tracks],
            "reasons": [clip.reason for clip in edl.video_tracks],
        }
        retry_note = f"，第 {retry_count} 次重试" if retry_count else ""
        summary = (
            f"生成 EDL：{len(edl.video_tracks)} 个镜头 / {len(edl.subtitle_tracks)} 条字幕，"
            f"总时长 {total:.1f}s（目标 {target:.1f}s，偏差 {deviation:.1%}）{retry_note}。"
        )
        return NodeOutcome(
            update={"edl_draft": edl.model_dump(mode="json"), "retry_count": retry_count},
            summary=summary,
            payload=payload,
        )

    return _execute(backend, state, "editor", handler)


def audio_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Pick preset BGM per mood and declare voiceover / ambient tracks."""

    def handler() -> NodeOutcome:
        edl = EDLDocument.model_validate(state.get("edl_draft") or {})
        graph = NarrativeGraph.model_validate(state.get("narrative_graph") or {})
        intent = state.get("creative_intent") or {}
        energy = default_energy_for_pacing(str(intent.get("pacing") or "medium"))
        mood_by_node = {node.node_id: node.target_mood for node in graph.nodes}
        mood_arc = intent.get("mood_arc") or ["warm"]
        fallback = str(mood_arc[0]) if isinstance(mood_arc, list) and mood_arc else "warm"

        tracks: dict[str, dict[str, Any] | None] = {}
        for mood in dict.fromkeys([*mood_by_node.values(), fallback]):
            tracks[mood] = backend.recommend_bgm(mood, energy)

        updated = attach_audio(
            edl,
            mood_by_node=mood_by_node,
            scripts=dict(state.get("script_by_node") or {}),
            bgm_by_mood=tracks,
            fallback_mood=fallback,
        )
        selected = list(
            dict.fromkeys(str(track["id"]) for track in tracks.values() if track is not None)
        )
        titles = [str(track["title"]) for track in tracks.values() if track is not None]
        voiceovers = sum(1 for item in updated.audio_tracks if item.track_type == "voiceover")
        ambients = sum(1 for item in updated.audio_tracks if item.track_type == "ambient")
        payload = {
            "bgm_count": len(selected),
            "bgm_titles": titles,
            "voiceover_count": voiceovers,
            "ambient_count": ambients,
            "total_audio_tracks": len(updated.audio_tracks),
            "energy_level": energy,
        }
        summary = (
            f"匹配预置 BGM {len(selected)} 首"
            + (f"（{'、'.join(titles[:3])}）" if titles else "（音乐库暂无同名情绪曲目）")
            + f"，生成 {voiceovers} 条旁白与 {ambients} 条原声音轨，"
            "BGM 默认在旁白出现时闪避并淡入淡出。"
        )
        return NodeOutcome(
            update={"edl_draft": updated.model_dump(mode="json"), "selected_bgm_ids": selected},
            summary=summary,
            payload=payload,
        )

    return _execute(backend, state, "audio", handler)


def reviewer_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Accept or reject the cut on narrative / visual / audio / subtitle grounds."""

    def handler() -> NodeOutcome:
        edl = EDLDocument.model_validate(state.get("edl_draft") or {})
        graph = NarrativeGraph.model_validate(state.get("narrative_graph") or {})
        intent = state.get("creative_intent") or {}
        report = evaluate_edl(
            edl,
            target_duration_sec=_number(intent.get("target_duration_sec")),
            narrative_node_ids=[node.node_id for node in graph.nodes],
            script_by_node=dict(state.get("script_by_node") or {}),
            segments_by_id={
                str(item["id"]): item for item in (state.get("available_segments") or [])
            },
            coverage_threshold=float(state.get("coverage_threshold") or 0.6),
        )
        retry_count = int(state.get("retry_count") or 0)
        payload = {**report.model_dump(mode="json"), "retry_count": retry_count}
        verdict = "通过" if report.passed else "不通过，退回剪辑重试"
        summary = (
            f"审片{verdict}：综合 {report.overall_score:.1f} 分，"
            f"叙事覆盖 {report.narrative_completeness_score:.0%}、"
            f"重复率 {report.duplicate_clip_ratio:.1%}、"
            f"时长偏差 {report.duration_deviation_ratio:.1%}、"
            f"字幕匹配 {report.subtitle_accuracy_score:.0%}、"
            f"音画同步 {report.audio_sync_score:.0%}"
            + (f"；问题：{'；'.join(report.issues[:2])}" if report.issues else "。")
        )
        return NodeOutcome(
            update={
                "review_report": report.model_dump(mode="json"),
                "review_passed": report.passed,
                "retry_count": retry_count,
            },
            summary=summary,
            payload=payload,
        )

    return _execute(backend, state, "reviewer", handler)


def pause_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Persist the waiting snapshot and end this graph run."""
    pending = [item for item in (state.get("reshoot_tasks") or []) if item.get("status") == "pending"]
    step = int(state.get("step_index") or 0)
    summary = (
        f"检测到 {len(pending)} 个待补拍节点且未开启自动跳过，"
        "工作流暂停等待人工确认（continue 继续 / abort 中止）。"
    )
    entry_id = str(uuid.uuid4())
    entry = {
        "id": entry_id,
        "project_id": backend.project_id,
        "thread_id": str(state.get("thread_id") or ""),
        "agent_name": HUMAN_CONFIRMATION_AGENT,
        "step_index": step,
        "status": "waiting_confirmation",
        "decision_summary": summary,
        "payload": {
            "pending_reshoot_count": len(pending),
            "missing_node_ids": [item.get("node_id") for item in pending],
        },
        "duration_ms": 0,
        "created_at": datetime.now().isoformat(),
    }
    updated_logs = [*(state.get("decision_logs") or []), entry]
    snapshot = json_safe({
        **state,
        "status": "waiting_confirmation",
        "step_index": step + 1,
        "decision_logs": updated_logs,
    })
    pause_payload = {
        "snapshot": snapshot,
        "pending_reshoot_count": len(pending),
        "missing_node_ids": [item.get("node_id") for item in pending],
    }
    row = backend.record_run(
        agent_name=HUMAN_CONFIRMATION_AGENT,
        thread_id=str(state.get("thread_id") or ""),
        step_index=step,
        status="waiting_confirmation",
        summary=summary,
        payload=pause_payload,
        duration_ms=0,
    )
    entry["id"] = str(row.get("id") or entry_id)
    if row.get("created_at"):
        entry["created_at"] = json_safe(row.get("created_at"))
    logger.info(
        "agent workflow waiting confirmation | project=%s thread=%s pending=%s",
        backend.project_id, state.get("thread_id"), len(pending),
    )
    return {
        "status": "waiting_confirmation",
        "step_index": step + 1,
        "decision_logs": updated_logs,
    }


def finalize_node(backend: DirectorBackend, state: AgentState) -> dict[str, Any]:
    """Persist one immutable EDL version and settle the workflow status."""
    edl = EDLDocument.model_validate(state.get("edl_draft") or {})
    report_payload = state.get("review_report")
    report = ReviewReport.model_validate(report_payload) if report_payload else None
    passed = bool(state.get("review_passed"))
    retry_count = int(state.get("retry_count") or 0)
    summary = (
        f"LangGraph 7-Agent 协同导演（{'审片通过' if passed else '审片未通过'}）："
        f"{len(edl.video_tracks)} 个镜头 / {len(edl.subtitle_tracks)} 条字幕 / "
        f"{len(edl.audio_tracks)} 条音轨，总时长 {edl.total_duration_sec:.1f}s，"
        f"重试 {retry_count} 次"
        + (f"，审片得分 {report.overall_score:.1f}。" if report else "。")
    )
    version = backend.store_edl_version(edl, report, summary)
    logger.info(
        "agent workflow finalized | project=%s thread=%s version=%s passed=%s retry=%s",
        backend.project_id, state.get("thread_id"), version, passed, retry_count,
    )
    return {
        "edl_version": version,
        "status": "completed" if passed else "failed",
    }


# ------------------------------------------------------------------ routing
def route_after_camera(state: AgentState) -> str:
    """Missing footage without auto-skip (and no human confirmation) pauses the run."""
    pending = [item for item in (state.get("reshoot_tasks") or []) if item.get("status") == "pending"]
    needs = bool(pending) and not bool(state.get("auto_skip_missing")) and not bool(
        state.get("confirmed_continue")
    )
    return "pause" if needs else "editor"


def route_after_review(state: AgentState) -> str:
    """Passed -> finalize; rejected with retries left -> editor; else finalize failed."""
    if bool(state.get("review_passed")):
        return "finalize"
    if int(state.get("retry_count") or 0) < MAX_REVIEW_RETRIES:
        return "editor"
    logger.warning(
        "review retries exhausted, finalizing failed report | thread=%s", state.get("thread_id")
    )
    return "finalize"


# --------------------------------------------------------------------- graphs
def build_director_graph(backend: DirectorBackend):
    """Compile the full 7-agent graph (director -> ... -> reviewer -> finalize)."""
    builder = StateGraph(AgentState)
    builder.add_node("director", lambda state: director_node(backend, state))
    builder.add_node("vision", lambda state: vision_node(backend, state))
    builder.add_node("writer", lambda state: writer_node(backend, state))
    builder.add_node("camera", lambda state: camera_node(backend, state))
    builder.add_node("editor", lambda state: editor_node(backend, state))
    builder.add_node("audio", lambda state: audio_node(backend, state))
    builder.add_node("reviewer", lambda state: reviewer_node(backend, state))
    builder.add_node("pause", lambda state: pause_node(backend, state))
    builder.add_node("finalize", lambda state: finalize_node(backend, state))

    builder.add_edge(START, "director")
    builder.add_edge("director", "vision")
    builder.add_edge("vision", "writer")
    builder.add_edge("writer", "camera")
    builder.add_conditional_edges("camera", route_after_camera, {"pause": "pause", "editor": "editor"})
    builder.add_edge("pause", END)
    builder.add_edge("editor", "audio")
    builder.add_edge("audio", "reviewer")
    builder.add_conditional_edges(
        "reviewer", route_after_review, {"editor": "editor", "finalize": "finalize"}
    )
    builder.add_edge("finalize", END)
    return builder.compile()


def build_resume_graph(backend: DirectorBackend):
    """Compile the resume graph: only ``editor -> audio -> reviewer -> finalize``."""
    builder = StateGraph(AgentState)
    builder.add_node("editor", lambda state: editor_node(backend, state))
    builder.add_node("audio", lambda state: audio_node(backend, state))
    builder.add_node("reviewer", lambda state: reviewer_node(backend, state))
    builder.add_node("finalize", lambda state: finalize_node(backend, state))

    builder.add_edge(START, "editor")
    builder.add_edge("editor", "audio")
    builder.add_edge("audio", "reviewer")
    builder.add_conditional_edges(
        "reviewer", route_after_review, {"editor": "editor", "finalize": "finalize"}
    )
    builder.add_edge("finalize", END)
    return builder.compile()


# ---------------------------------------------------------------------- entry
def initial_state(
    backend: DirectorBackend,
    *,
    thread_id: str,
    prompt: str | None = None,
    auto_skip_missing: bool = False,
    coverage_threshold: float = 0.6,
) -> AgentState:
    return {
        "project_id": backend.project_id,
        "thread_id": thread_id,
        "step_index": 0,
        "user_prompt": prompt,
        "auto_skip_missing": bool(auto_skip_missing),
        "coverage_threshold": float(coverage_threshold),
        "confirmed_continue": False,
        "creative_intent": {},
        "available_segments": [],
        "life_events": [],
        "storyboard_id": None,
        "storyboard_version": None,
        "narrative_graph": {},
        "reshoot_tasks": [],
        "script_by_node": {},
        "edl_draft": {},
        "selected_bgm_ids": [],
        "review_report": None,
        "review_passed": False,
        "retry_count": 0,
        "status": "running",
        "edl_version": None,
        "decision_logs": [],
    }


def run_director_workflow(
    backend: DirectorBackend,
    *,
    prompt: str | None = None,
    auto_skip_missing: bool = False,
    coverage_threshold: float = 0.6,
    thread_id: str | None = None,
) -> WorkflowResult:
    """Start one 7-agent run (synchronous; the API request thread does the work)."""
    thread = (thread_id or uuid.uuid4().hex)[:64]
    graph = build_director_graph(backend)
    final = graph.invoke(
        initial_state(
            backend,
            thread_id=thread,
            prompt=prompt,
            auto_skip_missing=auto_skip_missing,
            coverage_threshold=coverage_threshold,
        ),
        config={"recursion_limit": RECURSION_LIMIT},
    )
    return build_result(backend, final)


def resume_director_workflow(
    backend: DirectorBackend, snapshot: dict[str, Any], *, note: str | None = None
) -> WorkflowResult:
    """Resume a paused workflow after a human ``continue`` (no LLM re-spend)."""
    state = dict(snapshot)
    state["status"] = "running"
    state["confirmed_continue"] = True
    if note:
        state["confirmation_note"] = note
    graph = build_resume_graph(backend)
    final = graph.invoke(state, config={"recursion_limit": RECURSION_LIMIT})
    return build_result(backend, final)


def abort_director_workflow(
    backend: DirectorBackend, snapshot: dict[str, Any], *, note: str | None = None,
    step_index: int | None = None,
) -> WorkflowResult:
    """Human ``abort``: audit the decision and leave no EDL version behind."""
    thread_id = str(snapshot.get("thread_id") or "")
    step = int(step_index if step_index is not None else int(snapshot.get("step_index") or 0) + 1)
    row = backend.record_run(
        agent_name=HUMAN_CONFIRMATION_AGENT,
        thread_id=thread_id,
        step_index=step,
        status="aborted",
        summary=f"人工中止协同导演工作流：{note or '未填写原因'}",
        payload={"action": "abort", "note": note},
        duration_ms=0,
    )
    entry = {
        "id": str(row.get("id") or uuid.uuid4()),
        "project_id": backend.project_id,
        "thread_id": thread_id,
        "agent_name": HUMAN_CONFIRMATION_AGENT,
        "step_index": step,
        "status": "aborted",
        "decision_summary": f"人工中止协同导演工作流：{note or '未填写原因'}",
        "payload": {"action": "abort", "note": note},
        "duration_ms": 0,
        "created_at": json_safe(row.get("created_at")) or datetime.now().isoformat(),
    }
    logs = [*(snapshot.get("decision_logs") or []), entry]
    return WorkflowResult(
        thread_id=thread_id,
        status="aborted",
        pending_reshoot_count=backend.pending_reshoot_count(),
        decision_logs=logs,
    )


def build_result(backend: DirectorBackend, state: dict[str, Any]) -> WorkflowResult:
    edl_payload = state.get("edl_draft") or {}
    edl = EDLDocument.model_validate(edl_payload) if edl_payload else None
    return WorkflowResult(
        thread_id=str(state.get("thread_id") or ""),
        status=str(state.get("status") or "running"),
        edl_version=(int(state["edl_version"]) if state.get("edl_version") is not None else None),
        review_report=state.get("review_report"),
        pending_reshoot_count=backend.pending_reshoot_count(),
        decision_logs=list(state.get("decision_logs") or []),
        edl=edl,
    )


# -------------------------------------------------------------- reviewer maths
def evaluate_edl(
    edl: EDLDocument,
    *,
    target_duration_sec: float,
    narrative_node_ids: Sequence[str],
    script_by_node: dict[str, str],
    segments_by_id: dict[str, dict[str, Any]],
    coverage_threshold: float = 0.6,
) -> ReviewReport:
    """Pure, monkeypatchable four-dimension review of one cut."""
    issues: list[str] = []
    suggestions: list[str] = []

    clips = edl.video_tracks
    node_ids = [str(item) for item in narrative_node_ids]
    bound = {clip.narrative_node_id for clip in clips}
    total_nodes = len(node_ids)
    completeness = (
        round(sum(1 for node in node_ids if node in bound) / total_nodes, 4) if total_nodes else 0.0
    )
    if total_nodes and completeness < 1.0:
        missing = [node for node in node_ids if node not in bound]
        issues.append(f"叙事覆盖不完整：{len(missing)} 个节点没有对应镜头")
        suggestions.append("为缺失节点补充素材，或开启 auto_skip_missing 自动跳过")

    total_clips = len(clips)
    unique_clips = len({clip.segment_id for clip in clips})
    duplicate_ratio = round(1.0 - unique_clips / total_clips, 4) if total_clips else 0.0
    if duplicate_ratio > MAX_DUPLICATE_RATIO:
        issues.append(f"镜头重复率 {duplicate_ratio:.1%} 超过 {MAX_DUPLICATE_RATIO:.0%}")
        suggestions.append("为重复节点替换未使用的镜头，优先保留高质量素材")

    total_duration = float(edl.total_duration_sec or 0.0)
    deviation = (
        round(abs(total_duration - target_duration_sec) / target_duration_sec, 4)
        if target_duration_sec > 0
        else 0.0
    )
    if deviation > MAX_DURATION_DEVIATION:
        issues.append(
            f"总时长 {total_duration:.1f}s 相对目标 {target_duration_sec:.1f}s "
            f"偏差 {deviation:.1%} 超过 ±{MAX_DURATION_DEVIATION:.0%}"
        )
        suggestions.append("按目标时长微调镜头时长或慢放补足叙事预算")

    subtitle_accuracy = _subtitle_accuracy(edl, node_ids, script_by_node)
    if script_by_node and subtitle_accuracy < MIN_SUBTITLE_ACCURACY:
        issues.append(f"字幕与旁白匹配度 {subtitle_accuracy:.0%} 偏低")
        suggestions.append("按旁白脚本重新切分字幕行，确保覆盖完整")

    audio_sync = _audio_sync(edl)
    if audio_sync < MIN_AUDIO_SYNC:
        issues.append(f"音画同步得分 {audio_sync:.0%} 偏低（存在无音轨覆盖的镜头）")
        suggestions.append("为每个镜头补齐 BGM / 原声轨并保持时间轴对齐")

    visual_quality = _visual_quality(clips, segments_by_id)
    if visual_quality < 0.5:
        issues.append(f"画面质量得分 {visual_quality:.0%} 偏低")
        suggestions.append("优先选用 quality_score 更高的镜头")

    overall = round(
        100.0
        * (
            0.30 * completeness
            + 0.20 * visual_quality
            + 0.20 * audio_sync
            + 0.15 * subtitle_accuracy
            + 0.15 * max(0.0, 1.0 - deviation)
        ),
        2,
    )
    passed = (
        bool(clips)
        and completeness >= coverage_threshold
        and duplicate_ratio <= MAX_DUPLICATE_RATIO
        and deviation <= MAX_DURATION_DEVIATION
        and subtitle_accuracy >= MIN_SUBTITLE_ACCURACY
        and audio_sync >= MIN_AUDIO_SYNC
        and overall >= MIN_OVERALL_SCORE
    )
    if passed and not issues:
        suggestions.append("可进入 Phase 7 FFmpeg 渲染")
    return ReviewReport(
        passed=passed,
        overall_score=overall,
        narrative_completeness_score=completeness,
        visual_quality_score=visual_quality,
        audio_sync_score=audio_sync,
        subtitle_accuracy_score=subtitle_accuracy,
        duplicate_clip_ratio=duplicate_ratio,
        duration_deviation_ratio=deviation,
        issues=issues,
        suggestions=suggestions,
    )


def _normalize(text: str) -> str:
    return re.sub(r"[\s，。！？、；：,.!?;:\"'（）()【】\[\]]", "", text or "")


def _subtitle_accuracy(
    edl: EDLDocument, node_ids: Sequence[str], script_by_node: dict[str, str]
) -> float:
    scored = [node for node in node_ids if (script_by_node.get(node) or "").strip()]
    if not scored:
        return 1.0
    hits = 0.0
    for node in scored:
        script = _normalize(script_by_node.get(node, ""))
        text = _normalize(
            "".join(item.text for item in edl.subtitle_tracks if item.narrative_node_id == node)
        )
        if not text:
            continue
        if text == script:
            hits += 1.0
        elif script and (script.startswith(text[:12]) or text in script or script in text):
            hits += 0.6
    return round(hits / len(scored), 4)


def _audio_sync(edl: EDLDocument) -> float:
    clips = edl.video_tracks
    if not clips:
        return 0.0
    covered = 0
    for clip in clips:
        if any(
            track.start_sec <= clip.timeline_in + AUDIO_TOLERANCE
            and track.end_sec >= clip.timeline_out - AUDIO_TOLERANCE
            for track in edl.audio_tracks
        ):
            covered += 1
    return round(covered / len(clips), 4)


def _visual_quality(clips: Sequence[Any], segments_by_id: dict[str, dict[str, Any]]) -> float:
    if not clips:
        return 0.0
    scores = [
        _number((segments_by_id.get(clip.segment_id) or {}).get("quality_score"), 60.0) / 100.0
        for clip in clips
    ]
    return round(min(1.0, max(0.0, sum(scores) / len(scores))), 4)


# --------------------------------------------------------------------- scripts
def _build_script(node: NarrativeNode, theme: str) -> str:
    """Deterministic narration text (also the TTS and subtitle source)."""
    visuals = "、".join(
        str(item).strip() for item in node.required_visuals[:3] if str(item).strip()
    )
    mood = MOOD_LABELS.get(str(node.target_mood), "自然")
    parts = [f"{node.stage}，{node.title}。"]
    goal = (node.goal or "").strip()
    if goal:
        parts.append(goal if goal.endswith(("。", "！", "？")) else f"{goal}。")
    if visuals:
        parts.append(f"画面里有{visuals}，")
    parts.append(f"让这一段落在{mood}的情绪里，成为「{theme}」的一部分。")
    return "".join(parts).replace("，。", "。")[:MAX_SCRIPT_LENGTH]


def _pacing_label(pacing: str) -> str:
    return {"slow": "慢节奏", "fast": "快节奏"}.get(pacing, "中等节奏")


def storyboard_draft_from_row(row: dict[str, Any], threshold: float) -> StoryboardDraft:
    """Rebuild a ``StoryboardDraft`` from a stored storyboard row (API/diagnostics)."""
    graph = NarrativeGraph.model_validate(row.get("narrative_graph") or {})
    coverage = CoverageReport.model_validate(row.get("coverage_report") or {})
    intent = CreativeIntent.model_validate(row.get("intent") or {
        "theme": "storyboard",
        "target_duration_sec": max(5, int(graph.total_duration_budget_sec)),
        "narrative_stages": [node.stage for node in graph.nodes][:6] or ["开场", "发展", "收尾"],
        "mood_arc": [node.target_mood for node in graph.nodes][:8] or ["warm"],
        "visual_style": "沿用原风格",
        "pacing": "medium",
        "must_include": [],
        "user_constraints": [],
    })
    return StoryboardDraft(
        graph=graph,
        coverage=coverage,
        outline_text=outline(graph, intent),
        threshold=threshold,
    )


def reshoot_task_rows(draft: StoryboardDraft) -> list[dict[str, Any]]:
    """Ready-to-persist task rows for every node below the coverage threshold."""
    return [
        {**spec.to_dict(), "status": "pending", "fulfilled_asset_id": None}
        for spec in reshoot_specs(draft)
    ]


__all__ = [
    "AGENT_NAMES",
    "AUDIO_TOLERANCE",
    "AgentState",
    "DirectorBackend",
    "HUMAN_CONFIRMATION_AGENT",
    "MAX_DUPLICATE_RATIO",
    "MAX_DURATION_DEVIATION",
    "MAX_REVIEW_RETRIES",
    "MIN_AUDIO_SYNC",
    "MIN_OVERALL_SCORE",
    "MIN_SUBTITLE_ACCURACY",
    "NodeOutcome",
    "RECURSION_LIMIT",
    "WorkflowResult",
    "abort_director_workflow",
    "build_director_graph",
    "build_result",
    "build_resume_graph",
    "evaluate_edl",
    "initial_state",
    "json_safe",
    "reshoot_task_rows",
    "resume_director_workflow",
    "route_after_camera",
    "route_after_review",
    "run_director_workflow",
    "storyboard_draft_from_row",
    "visual_segment",
]
