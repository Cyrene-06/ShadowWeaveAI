"""Phase 5: creative intent parsing, narrative constraint graph, gaps and reshoots.

The pipeline is deliberately explainable end to end:

1. :func:`parse_intent` turns a Chinese free-text brief into a
   ``CreativeIntent`` with a fixed stage plan, duration budget, must-have visuals
   and the user's own constraints. A real LLM may refine the wording, but the
   stage plan stays deterministic so the graph (and therefore the coverage number)
   is reproducible.
2. :func:`draft_storyboard` builds a 4-6 node narrative graph, matches every node
   against the real segment pool by cosine similarity plus required-visual keyword
   hits, and self-reports coverage. A clip already claimed by an earlier node is
   penalised, so one beautiful shot cannot "cover" the whole story.
3. :func:`reshoot_specs` turns every node below the threshold into a concrete,
   executable reshoot task (shot type, movement, duration, must-see visuals and a
   fallback when the moment cannot be recreated).
4. :func:`refresh_storyboard` replays the same matching on a new segment pool, which
   is how a fulfilled reshoot raises coverage instead of merely being marked done.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sw_contracts.creative import (
    NARRATIVE_STAGES,
    CreativeIntent,
    CoverageReport,
    NarrativeEdge,
    NarrativeGraph,
    NarrativeNode,
)

from .events import SegmentRecord, ensure_embeddings
from .lexicon import (
    EVENT_TYPE_BY_SCENE,
    EVENT_TYPE_LABELS,
    MOVEMENT_LABELS,
    detect_scene,
    extract_keywords,
)
from .providers import EmbeddingProvider, LLMProvider, ProviderError, clamp, cosine_similarity

#: A node is "covered" once its blended score reaches this fraction.
DEFAULT_COVERAGE_THRESHOLD = 0.6

#: Raw similarity window that is mapped onto 0..1 coverage. Calibrated on the
#: lexicon-hash embeddings: a真匹配 lands around 0.19-0.37 because a node query is a
#: few words while a segment document is a full sentence, and an unrelated clip stays
#: below 0.08.
SIMILARITY_FLOOR = 0.10
SIMILARITY_CEILING = 0.30

#: How much a repeated best-match clip loses when it was already used.
REUSE_PENALTY = 0.7


@dataclass(frozen=True, slots=True)
class StagePlan:
    """One narrative beat: what to shoot, how, and why it matters."""

    title: str
    goal: str
    visuals: tuple[str, ...]
    shot_type: str
    camera_movement: str
    mood: str
    weight: float
    transition: str
    keywords: tuple[str, ...]


STAGE_PLAYBOOK: dict[str, StagePlan] = {
    "开场": StagePlan(
        title="出发启程",
        goal="交代人物、地点与时间，让观众在 5 秒内知道这趟故事从哪里开始。",
        visuals=("车站", "行李", "清晨"),
        shot_type="远景",
        camera_movement="static",
        mood="cinematic",
        weight=0.18,
        transition="由出发的期待切入场景，节拍可以稍慢，先给环境再给人物。",
        keywords=("出发", "车站", "机场", "行李", "启程", "清晨", "旅途"),
    ),
    "发展": StagePlan(
        title="途中展开",
        goal="用连续的现场片段建立节奏，把人物关系和目的地交代清楚。",
        visuals=("海边", "朋友", "风景"),
        shot_type="中景",
        camera_movement="pan",
        mood="upbeat",
        weight=0.24,
        transition="镜头从环境过渡到人物动作，音乐进入主歌。",
        keywords=("海边", "沙滩", "风景", "校园", "操场", "白天", "旅行"),
    ),
    "转折": StagePlan(
        title="情绪转折",
        goal="给出一个关系或情绪上的变化，让后面的高潮不显得突然。",
        visuals=("朋友", "聚会", "夜景"),
        shot_type="近景",
        camera_movement="follow",
        mood="warm",
        weight=0.22,
        transition="从白天的移动切到夜晚的停留，节奏收紧，人声进入。",
        keywords=("朋友", "聚会", "夜晚", "举杯", "火锅", "相聚"),
    ),
    "高潮": StagePlan(
        title="高光时刻",
        goal="把整支短片最想留下的瞬间放在这里，允许放慢剪辑让情绪落地。",
        visuals=("毕业", "学士服", "抛帽"),
        shot_type="特写",
        camera_movement="push_in",
        mood="emotional",
        weight=0.24,
        transition="音乐推到最强，前后各留半秒静帧给这个瞬间。",
        keywords=("毕业", "学士服", "抛帽", "合影", "拥抱", "答辩", "婚礼"),
    ),
    "收尾": StagePlan(
        title="告别收束",
        goal="回望并收束情绪，给观众一个离开画面的理由。",
        visuals=("返程", "夕阳", "空镜"),
        shot_type="空镜",
        camera_movement="pull_out",
        mood="nostalgic",
        weight=0.12,
        transition="拉远或留白收尾，声音先淡出，画面后黑。",
        keywords=("返程", "夕阳", "空镜", "告别", "回望", "结束"),
    ),
}

STAGE_ORDER: tuple[str, ...] = ("开场", "发展", "转折", "高潮", "收尾")

_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

_CONSTRAINT_MARKERS = ("要", "必须", "不要", "不能", "需要", "时长", "竖屏", "横屏", "结尾", "开头", "风格")

_PRIORITY_BY_STAGE = {"转折": "high", "高潮": "high", "发展": "medium", "开场": "low", "收尾": "low"}


@dataclass(slots=True)
class ParsedIntent:
    """Intent plus the provider receipt returned to the API."""

    intent: CreativeIntent
    provider: str
    model: str
    is_mock: bool
    latency_ms: float
    llm_refined: bool = False


def _cn_number(token: str) -> int:
    token = token.strip()
    if not token:
        return 0
    if token.isdigit():
        return int(token)
    if token == "十":
        return 10
    if "十" in token:
        left, _, right = token.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(token, 0)


def _find_duration(text: str) -> int | None:
    """Find the first duration expression (``3分钟`` / ``九十秒`` / ``2 min``)."""
    numerals = "0-9一二两三四五六七八九十"
    for pattern, factor in (
        (rf"([{numerals}]+)\s*(?:分钟|分|min)", 60),
        (rf"([{numerals}]+)\s*(?:秒钟|秒|s(?![a-z]))", 1),
    ):
        match = re.search(pattern, text)
        if match:
            value = _cn_number(match.group(1))
            if value:
                return value * factor
    return None


def infer_theme(text: str) -> str:
    """Compose a short Chinese theme, e.g. ``毕业旅行短片``."""
    parts: list[str] = []
    if "毕业" in text:
        parts.append("毕业")
    if any(word in text for word in ("旅行", "旅游", "旅途", "行程", "出发", "自驾")):
        parts.append("旅行")
    if not parts:
        scene = detect_scene(text)
        if scene is not None:
            label = EVENT_TYPE_LABELS.get(EVENT_TYPE_BY_SCENE.get(scene, "daily_vlog"), "日常记录")
            parts.append(label.replace("出游", "").replace("时刻", ""))
    if not parts:
        parts.append("日常记录")
    return ("".join(dict.fromkeys(parts)) + "短片")[:120]


def infer_style(text: str, style: str | None) -> str:
    if style:
        return style[:64]
    if "胶片" in text:
        return "胶片颗粒"
    if "日系" in text or "清新" in text:
        return "日系清新"
    if "电影" in text or "cinematic" in text.lower():
        return "电影感"
    return "纪实电影感"


def infer_pacing(text: str) -> str:
    if any(word in text for word in ("慢", "舒缓", "文艺", "平静", "温柔")):
        return "slow"
    if any(word in text for word in ("快", "燃", "紧凑", "节奏感", "高能")):
        return "fast"
    return "medium"


def _stages_for(duration_sec: int) -> list[str]:
    """Four beats for very short pieces, otherwise the full five."""
    if duration_sec <= 45:
        return ["开场", "发展", "高潮", "收尾"]
    return list(STAGE_ORDER)


def _constraints(text: str, *, limit: int = 5) -> list[str]:
    clauses = [clause.strip() for clause in text.replace("；", "。").replace(";", "。").split("。")]
    expanded: list[str] = []
    for clause in clauses:
        expanded.extend(part.strip() for part in clause.split("，") if part.strip())
    picked = [clause for clause in expanded if any(marker in clause for marker in _CONSTRAINT_MARKERS)]
    return [clause[:120] for clause in dict.fromkeys(picked)][:limit]


def _must_include(text: str) -> list[str]:
    keywords = extract_keywords(text, limit=6)
    return list(dict.fromkeys(keywords))[:6]


def parse_intent(
    prompt_text: str,
    *,
    provider: LLMProvider | None = None,
    target_duration_sec: int | None = None,
    style: str | None = None,
    mood: str | None = None,
) -> ParsedIntent:
    """Parse a Chinese creative brief into a validated ``CreativeIntent``."""
    started = time.perf_counter()
    text = str(prompt_text or "").strip()
    if not text:
        raise ProviderError("prompt_text must not be blank")
    duration = int(clamp(target_duration_sec or _find_duration(text) or 180, 5, 28_800))
    stages = _stages_for(duration)
    must_include = _must_include(text)
    mood_arc: list[str] = []
    if mood:
        mood_arc.append(mood)
    for stage in stages:
        beat = STAGE_PLAYBOOK[stage].mood
        if beat not in mood_arc:
            mood_arc.append(beat)
    intent = CreativeIntent(
        theme=infer_theme(text),
        target_duration_sec=duration,
        narrative_stages=stages,
        mood_arc=mood_arc[:8],
        visual_style=infer_style(text, style),
        pacing=infer_pacing(text),  # type: ignore[arg-type]
        must_include=must_include,
        user_constraints=_constraints(text),
    )
    provider_name, model_name, is_mock, refined = "rule_based", "intent-heuristics-v1", True, False
    if provider is not None:
        provider_name, model_name, is_mock = provider.name, provider.model, bool(provider.is_mock)
        if not is_mock:
            intent, refined = _refine(intent, provider)
    return ParsedIntent(
        intent=intent,
        provider=provider_name,
        model=model_name,
        is_mock=is_mock,
        latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
        llm_refined=refined,
    )


def _refine(intent: CreativeIntent, provider: LLMProvider) -> tuple[CreativeIntent, bool]:
    """Let a real LLM improve wording, never the stage plan or the duration."""
    try:
        payload = provider.generate_json(
            "把用户的创作意图整理成 JSON：theme、visual_style、pacing(slow|medium|fast)、"
            "mood_arc、must_include、user_constraints。只输出 JSON。\n用户输入：\n"
            + intent.model_dump_json(),
            schema=CreativeIntent,
            system="You are a film planner. Reply with one JSON object.",
            max_tokens=800,
        )
    except (ProviderError, TypeError, ValueError):
        return intent, False
    if not isinstance(payload, Mapping) or not payload:
        return intent, False
    merged: dict[str, Any] = intent.model_dump()
    for key in ("theme", "visual_style", "pacing"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            merged[key] = value.strip()[:64]
    for key in ("mood_arc", "must_include", "user_constraints"):
        value = payload.get(key)
        if isinstance(value, list) and value:
            merged[key] = [str(item)[:120] for item in value][:8]
    try:
        return CreativeIntent.model_validate(merged), True
    except ValidationError:
        return intent, False


@dataclass(slots=True)
class StoryboardDraft:
    """A storyboard plus the coverage self-assessment needed to build tasks."""

    graph: NarrativeGraph
    coverage: CoverageReport
    outline_text: str
    threshold: float
    duplicate_penalty_applied: bool = False

    def missing(self) -> list[NarrativeNode]:
        return [node for node in self.graph.nodes if node.is_missing]


def _node_visuals(stage: str, must_include: Sequence[str]) -> list[str]:
    plan = STAGE_PLAYBOOK[stage]
    visuals = list(plan.visuals)
    for keyword in must_include:
        if keyword in plan.keywords and keyword not in visuals:
            visuals.append(keyword)
    return visuals
def _assign_extra_visuals(stages: Sequence[str], must_include: Sequence[str]) -> dict[str, list[str]]:
    """Give every must-have keyword to the stage that can actually show it."""
    extra: dict[str, list[str]] = {stage: [] for stage in stages}
    for keyword in must_include:
        target = None
        for stage in stages:
            if keyword in STAGE_PLAYBOOK[stage].keywords:
                target = stage
                break
        if target is None and "高潮" in extra:
            target = "高潮"
        if target is not None and keyword not in extra[target]:
            extra[target].append(keyword)
    return extra


def _node_text(node: NarrativeNode) -> str:
    """What a node "looks like" for retrieval: its must-see visuals and its beat.

    The prose ``goal`` is deliberately excluded - it is written for humans and would
    dilute the vector with words no clip can contain.
    """
    return " ".join([*node.required_visuals, node.stage, node.title])


def _record_lookup(records: Sequence[SegmentRecord]) -> dict[str, SegmentRecord]:
    return {str(record.segment_id): record for record in records}


def _blended_similarity(node: NarrativeNode, record: SegmentRecord, node_vector: Sequence[float]) -> float:
    """Cosine plus a small, bounded bonus for each required visual that is visible."""
    if not record.embedding:
        return 0.0
    similarity = max(0.0, cosine_similarity(node_vector, record.embedding))
    text = record.semantic_text().lower()
    hits = sum(1 for visual in node.required_visuals if visual and visual.lower() in text)
    return similarity + min(0.15, 0.05 * hits)


def _coverage_from_similarity(value: float) -> float:
    span = SIMILARITY_CEILING - SIMILARITY_FLOOR
    return round(clamp((float(value) - SIMILARITY_FLOOR) / span, 0.0, 1.0), 4)


def match_nodes(
    nodes: Sequence[NarrativeNode],
    records: Sequence[SegmentRecord],
    embedding: EmbeddingProvider,
    *,
    threshold: float,
) -> bool:
    """Score every node against the pool; returns whether the reuse penalty fired."""
    ensure_embeddings(records, embedding)
    node_vectors: dict[str, list[float]] = {}
    claimed: dict[str, str] = {}
    penalised = False
    for node in nodes:
        text = _node_text(node)
        vector = node_vectors.get(text)
        if vector is None:
            vector = embedding.embed_text(text, metadata={"stage": "node"})
            node_vectors[text] = vector
        best_record: SegmentRecord | None = None
        best_raw = 0.0
        for record in records:
            raw = _blended_similarity(node, record, vector)
            if best_record is None or raw > best_raw or (
                raw == best_raw and str(record.segment_id) < str(best_record.segment_id)
            ):
                best_record, best_raw = record, raw
        score = _coverage_from_similarity(best_raw)
        if best_record is not None and claimed.get(str(best_record.segment_id)) not in {None, node.node_id}:
            if score > 0:
                penalised = True
            score = round(score * REUSE_PENALTY, 4)
        if best_record is not None and score > 0:
            claimed[str(best_record.segment_id)] = node.node_id
            node.matched_segment_ids = [UUID(str(best_record.segment_id))]
        else:
            node.matched_segment_ids = []
        node.coverage_score = score
        node.is_missing = score < threshold
        threshold_similarity = SIMILARITY_FLOOR + threshold * (SIMILARITY_CEILING - SIMILARITY_FLOOR)
        node.missing_reason = (
            f"素材库中没有同时包含「{'、'.join(node.required_visuals)}」的画面，"
            f"最接近的片段相似度只有 {best_raw:.2f}（需要 {threshold_similarity:.2f} 以上）"
            if node.is_missing
            else None
        )
    return penalised


def _build_nodes(intent: CreativeIntent) -> list[NarrativeNode]:
    stages = [stage for stage in intent.narrative_stages if stage in STAGE_PLAYBOOK] or list(STAGE_ORDER)
    extra = _assign_extra_visuals(stages, intent.must_include)
    weights = [STAGE_PLAYBOOK[stage].weight for stage in stages]
    scale = intent.target_duration_sec / sum(weights)
    nodes: list[NarrativeNode] = []
    for index, stage in enumerate(stages):
        plan = STAGE_PLAYBOOK[stage]
        visuals = [*_node_visuals(stage, intent.must_include)]
        for keyword in extra.get(stage, []):
            if keyword not in visuals:
                visuals.append(keyword)
        nodes.append(
            NarrativeNode(
                node_id=f"n{index + 1:02d}",
                order_index=index,
                stage=stage,
                title=plan.title,
                goal=plan.goal,
                target_mood=plan.mood,
                duration_budget_sec=round(weights[index] * scale, 2),
                required_visuals=visuals[:8],
                shot_type=plan.shot_type,
                camera_movement=plan.camera_movement,
            )
        )
    return nodes


def _edges_for(nodes: Sequence[NarrativeNode]) -> list[NarrativeEdge]:
    return [
        NarrativeEdge(
            from_node_id=left.node_id,
            to_node_id=right.node_id,
            transition_note=STAGE_PLAYBOOK[right.stage].transition
            if right.stage in STAGE_PLAYBOOK
            else "顺场过渡，保持同一场景的运动方向。",
        )
        for left, right in zip(nodes, nodes[1:], strict=False)
    ]


def _coverage_report(nodes: Sequence[NarrativeNode], *, threshold: float, penalised: bool) -> CoverageReport:
    weights = [max(0.0, node.duration_budget_sec) for node in nodes]
    if sum(weights) <= 0:
        weights = [1.0] * len(nodes)
    total_weight = sum(weights) or 1.0
    weighted = sum(node.coverage_score * weight for node, weight in zip(nodes, weights, strict=False))
    overall = round(clamp(weighted / total_weight, 0.0, 1.0), 4)
    scores = {node.node_id: round(node.coverage_score, 4) for node in nodes}
    covered = sum(1 for node in nodes if node.coverage_score >= threshold)
    return CoverageReport(
        overall_coverage=overall,
        total_nodes=len(nodes),
        covered_nodes=covered,
        missing_nodes=len(nodes) - covered,
        duplicate_penalty_applied=penalised,
        node_scores=scores,
    )


def outline(graph: NarrativeGraph, intent: CreativeIntent) -> str:
    """Human-readable outline stored with the storyboard."""
    lines = [
        f"《{intent.theme}》 {len(graph.nodes)} 个节点 / 目标 {intent.target_duration_sec} 秒 / "
        f"风格 {intent.visual_style} / 节奏 {intent.pacing}"
    ]
    for node in sorted(graph.nodes, key=lambda item: item.order_index):
        mark = "缺" if node.is_missing else "有"
        lines.append(
            f"{node.order_index + 1}. [{mark}] {node.stage} · {node.title} — {node.shot_type}/"
            f"{MOVEMENT_LABELS.get(node.camera_movement, node.camera_movement)} "
            f"{node.duration_budget_sec:.0f}s（覆盖 {node.coverage_score:.0%}）"
        )
    return "\n".join(lines)


def draft_storyboard(
    intent: CreativeIntent,
    records: Sequence[SegmentRecord],
    *,
    embedding: EmbeddingProvider,
    threshold: float = DEFAULT_COVERAGE_THRESHOLD,
) -> StoryboardDraft:
    """Build the narrative graph and score it against the available footage."""
    nodes = _build_nodes(intent)
    penalised = match_nodes(nodes, records, embedding, threshold=threshold)
    graph = NarrativeGraph(
        nodes=nodes,
        edges=_edges_for(nodes),
        total_duration_budget_sec=round(sum(node.duration_budget_sec for node in nodes), 2),
    )
    return StoryboardDraft(
        graph=graph,
        coverage=_coverage_report(nodes, threshold=threshold, penalised=penalised),
        outline_text=outline(graph, intent),
        threshold=threshold,
        duplicate_penalty_applied=penalised,
    )


def refresh_storyboard(
    graph: NarrativeGraph,
    records: Sequence[SegmentRecord],
    *,
    embedding: EmbeddingProvider,
    threshold: float = DEFAULT_COVERAGE_THRESHOLD,
    intent: CreativeIntent | None = None,
) -> StoryboardDraft:
    """Re-run matching on the same graph after new footage arrived (reshoot 回流).

    Node ids, order and duration budgets are preserved so the client can diff the
    new version against the previous one; only the matched clips, the scores and the
    missing markers change.
    """
    refreshed = graph.model_copy(deep=True)
    nodes = list(refreshed.nodes)
    penalised = match_nodes(nodes, records, embedding, threshold=threshold)
    refreshed.nodes = nodes
    if intent is None:
        intent = CreativeIntent(
            theme="补拍重算",
            target_duration_sec=max(5, int(refreshed.total_duration_budget_sec)),
            narrative_stages=[node.stage for node in nodes][:6] or ["开场", "发展", "收尾"],
            mood_arc=[node.target_mood for node in nodes][:8] or ["warm"],
            visual_style="沿用原风格",
            pacing="medium",
            must_include=[],
            user_constraints=[],
        )
    return StoryboardDraft(
        graph=refreshed,
        coverage=_coverage_report(nodes, threshold=threshold, penalised=penalised),
        outline_text=outline(refreshed, intent),
        threshold=threshold,
        duplicate_penalty_applied=penalised,
    )


@dataclass(slots=True)
class ReshootSpec:
    """Everything the API needs to persist one reshoot task."""

    node_id: str
    node_stage: str
    missing_reason: str
    guidance_text: str
    shot_type: str
    camera_movement: str
    target_mood: str
    suggested_duration_sec: int
    priority: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_stage": self.node_stage,
            "missing_reason": self.missing_reason,
            "guidance_text": self.guidance_text,
            "shot_type": self.shot_type,
            "camera_movement": self.camera_movement,
            "target_mood": self.target_mood,
            "suggested_duration_sec": self.suggested_duration_sec,
            "priority": self.priority,
        }


def _guidance(node: NarrativeNode) -> str:
    plan = STAGE_PLAYBOOK.get(node.stage)
    visuals = "、".join(node.required_visuals) or "该节点的关键画面"
    duration = int(clamp(round(node.duration_budget_sec * 0.3) or 4, 3, 12))
    movement = MOVEMENT_LABELS.get(node.camera_movement, node.camera_movement)
    fallback = (
        "若现场已经无法复现，用同期照片 + 环境声补足并在任务里标记 skipped，不要伪造现场。"
        if plan is not None
        else "若无法补拍，可用已有素材做结构替代并说明原因。"
    )
    return (
        f"补拍一个{node.shot_type}：{node.title}。{movement}，约 {duration} 秒，画面里必须出现{visuals}；"
        f"先给环境再给主体，保持{node.target_mood}的调性。{fallback}"
    )


def reshoot_specs(
    draft: StoryboardDraft,
    *,
    threshold: float | None = None,
) -> list[ReshootSpec]:
    """Concrete reshoot tasks for every missing node, highest priority first."""
    limit = draft.threshold if threshold is None else threshold
    specs: list[ReshootSpec] = []
    for node in sorted(draft.graph.nodes, key=lambda item: item.order_index):
        if node.coverage_score >= limit:
            continue
        specs.append(
            ReshootSpec(
                node_id=node.node_id,
                node_stage=node.stage,
                missing_reason=node.missing_reason or f"缺少{node.stage}节点的可用画面",
                guidance_text=_guidance(node),
                shot_type=node.shot_type,
                camera_movement=node.camera_movement,
                target_mood=node.target_mood,
                suggested_duration_sec=int(clamp(round(node.duration_budget_sec * 0.3) or 4, 3, 12)),
                priority=_PRIORITY_BY_STAGE.get(node.stage, "medium"),
            )
        )
    order = {"high": 0, "medium": 1, "low": 2}
    specs.sort(key=lambda spec: (order[spec.priority], spec.node_id))
    return specs


def graph_summary(draft: StoryboardDraft) -> dict[str, Any]:
    """Compact, JSON-safe summary used in logs and diagnostics."""
    return {
        "nodes": len(draft.graph.nodes),
        "overall_coverage": draft.coverage.overall_coverage,
        "missing_nodes": draft.coverage.missing_nodes,
        "duplicate_penalty_applied": draft.coverage.duplicate_penalty_applied,
        "threshold": draft.threshold,
    }


def stage_names() -> Iterable[str]:
    """Published stage enum, re-exported so callers do not import two modules."""
    return NARRATIVE_STAGES


__all__ = [
    "DEFAULT_COVERAGE_THRESHOLD",
    "NarrativeGraph",
    "ParsedIntent",
    "REUSE_PENALTY",
    "ReshootSpec",
    "SIMILARITY_CEILING",
    "SIMILARITY_FLOOR",
    "STAGE_ORDER",
    "STAGE_PLAYBOOK",
    "StagePlan",
    "StoryboardDraft",
    "detect_scene",
    "draft_storyboard",
    "graph_summary",
    "infer_pacing",
    "infer_style",
    "infer_theme",
    "match_nodes",
    "outline",
    "parse_intent",
    "refresh_storyboard",
    "reshoot_specs",
    "stage_names",
]
