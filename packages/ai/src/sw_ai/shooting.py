"""Phase 4: dual-track shooting guidance on CPU only (no GPU, no model weights).

Track 1 - the fast track - is pure OpenCV on a downscaled frame: exposure, backlight,
focus/sharpness, hand-held stability and rule-of-thirds composition. Its budget is
80 ms per frame and it never waits for the network.

Track 2 - the semantic track - is a VLM reading of the same frame. It is throttled to
one request per ``throttle_seconds`` per project and guarded against re-entrancy, so a
slow cloud call can never queue up behind a live camera preview.

``ShootingAdvisor`` holds the only mutable state (previous frame per project, VLM
throttle bookkeeping). The frame analysis itself is a pure function, which is what
makes the latency and the threshold behaviour testable.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import cv2
import numpy as np

from sw_contracts.creative import (
    CAMERA_MOVEMENTS,
    NARRATIVE_STAGES,
    FastTrackAnalysis,
    SemanticTrackAdvice,
    ShootingChecklist,
    ShootingChecklistItem,
    ShootingFrameAnalysis,
)

from .providers import LLMProvider, ProviderError, VLMProvider, clamp
from .lexicon import (
    MOVEMENT_LABELS,
    SCENE_PROFILES,
    SHOT_LABELS,
    STAGE_MOODS,
    detect_scene,
    extract_keywords,
)

#: Hard budget for the local track. Anything above this is a regression.
FAST_TRACK_BUDGET_MS = 80.0

#: Cloud semantic advice is rate limited; a live preview runs at 10-30 fps.
THROTTLE_SECONDS = 4.0

#: Analysis resolution: large enough for composition, small enough to be microseconds.
ANALYSIS_WIDTH = 320
ANALYSIS_HEIGHT = 240

#: Rule-of-thirds intersections, normalised.
THIRDS = ((1 / 3, 1 / 3), (2 / 3, 1 / 3), (1 / 3, 2 / 3), (2 / 3, 2 / 3))


def decode_frame(frame: bytes) -> np.ndarray:
    """Decode an uploaded JPEG/PNG into a BGR image; raises ValueError when invalid."""
    if not frame:
        raise ValueError("empty frame")
    buffer = np.frombuffer(frame, dtype=np.uint8)
    image = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
    if image is None or image.size == 0:
        raise ValueError("frame is not a decodable image")
    return image


def _resize(image: np.ndarray) -> np.ndarray:
    height, width = image.shape[:2]
    if width <= 0 or height <= 0:
        raise ValueError("frame has no pixels")
    scale = min(ANALYSIS_WIDTH / width, ANALYSIS_HEIGHT / height, 1.0)
    if scale >= 1.0:
        return image
    return cv2.resize(image, (max(1, int(width * scale)), max(1, int(height * scale))),
                      interpolation=cv2.INTER_AREA)


def _region(gray: np.ndarray, y0: float, y1: float, x0: float, x1: float) -> np.ndarray:
    height, width = gray.shape[:2]
    return gray[int(height * y0):max(int(height * y1), int(height * y0) + 1),
                int(width * x0):max(int(width * x1), int(width * x0) + 1)]


@dataclass(slots=True)
class FrameFeatures:
    """Raw measurements behind one fast-track verdict (kept for diagnostics/tests)."""

    brightness: float
    clipped_ratio: float
    dark_ratio: float
    sky_mean: float
    subject_mean: float
    sharpness_raw: float
    subject_center: tuple[float, float] | None
    thirds_distance: float
    motion_px: float


def _subject_center(gray: np.ndarray) -> tuple[tuple[float, float] | None, float]:
    """Gradient-energy centroid, i.e. where the visual detail sits."""
    height, width = gray.shape[:2]
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    energy = gx * gx + gy * gy
    total = float(energy.sum())
    if total <= 1e-6:
        return None, 1.0
    xs = np.arange(width, dtype=np.float32)
    ys = np.arange(height, dtype=np.float32)
    cx = float((energy.sum(axis=0) * xs).sum() / total)
    cy = float((energy.sum(axis=1) * ys).sum() / total)
    x = clamp(cx / max(1, width - 1), 0.0, 1.0)
    y = clamp(cy / max(1, height - 1), 0.0, 1.0)
    distance = min(math.hypot(x - tx, y - ty) for tx, ty in THIRDS)
    return (round(x, 4), round(y, 4)), distance


def measure_frame(image: np.ndarray, previous_gray: np.ndarray | None = None) -> tuple[FrameFeatures, np.ndarray]:
    """Compute every fast-track signal for one frame (pure, no shared state)."""
    small = _resize(image)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    brightness = float(gray.mean()) / 255.0
    clipped = float((gray >= 245).mean())
    dark = float((gray <= 15).mean())
    sky = float(_region(gray, 0.0, 0.25, 0.0, 1.0).mean())
    subject = float(_region(gray, 0.30, 0.75, 0.30, 0.70).mean())
    laplacian = cv2.Laplacian(gray, cv2.CV_32F, ksize=3)
    sharpness = float(laplacian.var())
    center, distance = _subject_center(gray)
    motion = 0.0
    if previous_gray is not None and previous_gray.shape == gray.shape:
        try:
            (dx, dy), _ = cv2.phaseCorrelate(previous_gray.astype(np.float32), gray.astype(np.float32))
            motion = float(math.hypot(dx, dy))
        except cv2.error:  # pragma: no cover - degenerate uniform frames
            motion = float(np.abs(gray.astype(np.int16) - previous_gray.astype(np.int16)).mean())
    features = FrameFeatures(
        brightness=round(brightness, 5),
        clipped_ratio=round(clipped, 5),
        dark_ratio=round(dark, 5),
        sky_mean=round(sky, 2),
        subject_mean=round(subject, 2),
        sharpness_raw=round(sharpness, 3),
        subject_center=center,
        thirds_distance=round(distance, 5),
        motion_px=round(motion, 3),
    )
    return features, gray


def lighting_status(features: FrameFeatures) -> str:
    """Classify exposure; backlight wins when the sky is much brighter than the subject."""
    if features.brightness >= 0.80 or features.clipped_ratio >= 0.30:
        return "overexposed"
    if features.brightness <= 0.20 or features.dark_ratio >= 0.55:
        return "underexposed"
    if features.sky_mean - features.subject_mean >= 55.0 and features.sky_mean >= 150.0:
        return "backlit"
    return "good"


def stability_status(features: FrameFeatures) -> str:
    """Hand-held stability from the inter-frame phase-correlation shift."""
    if features.motion_px <= 1.0:
        return "stable"
    if features.motion_px <= 4.0:
        return "slight_shake"
    return "shaky"


def sharpness_score(features: FrameFeatures) -> float:
    """Map Laplacian variance onto 0-100 with a log curve (1 px blur is still usable)."""
    value = max(0.0, float(features.sharpness_raw))
    return round(clamp(100.0 * math.log1p(value) / math.log1p(800.0), 0.0, 100.0), 2)


def composition_score(features: FrameFeatures) -> float:
    """Rule-of-thirds score: 100 on an intersection, ~48 dead centre, <30 at the edge."""
    if features.subject_center is None:
        return 0.0
    return round(clamp(100.0 * (1.0 - features.thirds_distance / 0.45), 0.0, 100.0), 2)


def quick_tips(features: FrameFeatures, lighting: str, stability: str,
               composition: float, sharpness: float) -> list[str]:
    """At most four short, actionable Chinese hints - the ones a phone can show."""
    tips: list[str] = []
    if lighting == "underexposed":
        tips.append("画面偏暗：向光源靠近或开启补光，保持主体面部明亮")
    elif lighting == "overexposed":
        tips.append("画面过曝：避开直射光，降低曝光补偿约 -1EV")
    elif lighting == "backlit":
        tips.append("逆光：让主体侧身或开启 HDR，避免天空抢走曝光")
    if sharpness < 35.0:
        tips.append("画面偏虚：点击屏幕对焦并保持 1 秒静止")
    if stability == "shaky":
        tips.append("手持抖动明显：双肘夹紧身体或寻找支撑点")
    elif stability == "slight_shake":
        tips.append("轻微抖动：呼吸放慢，按下录制后先停半秒")
    if composition < 55.0 and features.subject_center is not None:
        tips.append("构图居中：把主体移到画面三分之一交叉点，留出视线方向的空间")
    elif composition >= 80.0:
        tips.append("构图到位：保持主体在三分之一交点，再补一个特写")
    if not tips:
        tips.append("光线与构图都不错：可以开始录制，注意保持机位稳定")
    return tips[:4]


def analyze_frame_bytes(frame: bytes, previous_gray: np.ndarray | None = None) -> tuple[FastTrackAnalysis, np.ndarray]:
    """Run the whole local track on one encoded frame; returns the verdict and the gray frame."""
    started = time.perf_counter()
    image = decode_frame(frame)
    features, gray = measure_frame(image, previous_gray)
    lighting = lighting_status(features)
    stability = stability_status(features)
    sharpness = sharpness_score(features)
    composition = composition_score(features)
    tips = quick_tips(features, lighting, stability, composition, sharpness)
    latency = (time.perf_counter() - started) * 1000.0
    return (
        FastTrackAnalysis(
            composition_score=composition,
            lighting_status=lighting,  # type: ignore[arg-type]
            stability_status=stability,  # type: ignore[arg-type]
            sharpness_score=sharpness,
            subject_center=features.subject_center,
            quick_tips=tips,
            latency_ms=round(latency, 2),
        ),
        gray,
    )


class ShootingAdvisor:
    """Stateful dual-track advisor shared by HTTP and WebSocket callers.

    The fast track is synchronous and cheap. The semantic track must be started
    through :meth:`try_begin_semantic` so the throttle and the re-entrancy guard are
    applied atomically before any expensive work is scheduled; :meth:`end_semantic`
    releases the guard even when the call fails.
    """

    def __init__(
        self,
        *,
        vlm_getter: Callable[[], VLMProvider],
        throttle_seconds: float = THROTTLE_SECONDS,
    ) -> None:
        self._vlm_getter = vlm_getter
        self.throttle_seconds = float(throttle_seconds)
        self._lock = threading.Lock()
        self._previous: dict[tuple[str, str | None], np.ndarray] = {}
        self._last_started: dict[str, float] = {}
        self._inflight: set[str] = set()
        self.semantic_started = 0
        self.semantic_rejected = 0
        self.last_vlm_latency_ms: float | None = None

    # ------------------------------------------------------------------ fast track
    def analyze(self, project_id: str | UUID, frame: bytes, *, active_task_title: str | None = None,
                client_ts_ms: int | None = None, session_id: str | None = None) -> ShootingFrameAnalysis:
        """Fast track only: never blocks on the VLM and never touches the network."""
        key = (str(project_id), session_id)
        with self._lock:
            previous = self._previous.get(key)
        fast, gray = analyze_frame_bytes(frame, previous)
        if active_task_title and fast.composition_score < 55.0:
            fast.quick_tips = [
                *fast.quick_tips[:3],
                f"当前任务「{active_task_title[:20]}」：把主体挪到三分之一交点再录",
            ][:4]
        with self._lock:
            self._previous[key] = gray
            if len(self._previous) > 200:
                self._previous.pop(next(iter(self._previous)))
        return ShootingFrameAnalysis(
            project_id=UUID(str(project_id)),
            client_ts_ms=client_ts_ms,
            fast_track=fast,
            semantic_advice=None,
        )

    @staticmethod
    def interframe_change(previous: np.ndarray | None, current: np.ndarray) -> float:
        """Normalised inter-frame change; 0 is identical, >0.35 means the camera moved."""
        if previous is None or previous.shape != current.shape:
            return 0.0
        delta = np.abs(current.astype(np.int16) - previous.astype(np.int16)).mean() / 255.0
        return float(delta)

    # -------------------------------------------------------------- semantic track
    def try_begin_semantic(self, project_id: str | UUID, *, now: float | None = None) -> bool:
        """Atomically claim the semantic track; ``False`` means throttled or busy."""
        key = str(project_id)
        moment = time.monotonic() if now is None else float(now)
        with self._lock:
            if key in self._inflight:
                self.semantic_rejected += 1
                return False
            last = self._last_started.get(key)
            if last is not None and moment - last < self.throttle_seconds:
                self.semantic_rejected += 1
                return False
            self._inflight.add(key)
            self._last_started[key] = moment
            self.semantic_started += 1
            return True

    def end_semantic(self, project_id: str | UUID) -> None:
        with self._lock:
            self._inflight.discard(str(project_id))

    def semantic_advice(self, project_id: str | UUID, frame: bytes, *, active_task_id: str | None = None,
                        active_task_title: str | None = None,
                        fast: FastTrackAnalysis | None = None) -> SemanticTrackAdvice:
        """Ask the VLM for one shot suggestion and turn it into spoken guidance."""
        started = time.perf_counter()
        vlm = self._vlm_getter()
        try:
            analysis = vlm.analyze(
                [frame],
                hint=f"实时取景。当前任务：{active_task_title or '自由拍摄'}",
                metadata={"project_id": str(project_id), "task_id": active_task_id or ""},
            )
        except ProviderError:
            raise
        movement = analysis.camera_movement if analysis.camera_movement in CAMERA_MOVEMENTS else "static"
        profile = SCENE_PROFILES.get(detect_scene(analysis.scene) or "daily") or SCENE_PROFILES["daily"]
        duration = int(clamp(round(3 + 0.8 * len(analysis.actions)), 3, 12))
        lighting = fast.lighting_status if fast is not None else "good"
        framing = (
            f"当前场景是{analysis.scene}，把人放在画面三分之一处，背景保留{profile.scene}的环境信息"
            if lighting == "good"
            else f"当前场景是{analysis.scene}，先处理{lighting}再构图，主体放在三分之一交叉点"
        )
        progress = (
            f"正在拍「{active_task_title}」：{MOVEMENT_LABELS[movement]}，约 {duration} 秒即可收工"
            if active_task_title
            else f"还没有选定任务：可以拍一个{MOVEMENT_LABELS[movement]}的空镜作为转场素材"
        )
        spoken = f"{MOVEMENT_LABELS[movement]}，保持 {duration} 秒；{analysis.mood}的情绪，注意{analysis.scene}的光线。"
        self.last_vlm_latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return SemanticTrackAdvice(
            camera_movement=movement,  # type: ignore[arg-type]
            suggested_duration_sec=duration,
            framing_tip=framing,
            task_progress_hint=progress,
            spoken_guidance=spoken,
            scene=analysis.scene,
            latency_ms=self.last_vlm_latency_ms,
        )

    def clear_session(self, project_id: str | UUID, session_id: str) -> None:
        with self._lock:
            self._previous.pop((str(project_id), session_id), None)

    def reset(self, project_id: str | UUID | None = None) -> None:
        """Drop per-project frame history (used between shooting sessions)."""
        with self._lock:
            if project_id is None:
                self._previous.clear()
                self._last_started.clear()
                self._inflight.clear()
            else:
                key = str(project_id)
                for session in [item for item in self._previous if item[0] == key]:
                    self._previous.pop(session, None)
                self._last_started.pop(key, None)
                self._inflight.discard(key)


# ----------------------------------------------------------------- checklist
@dataclass(frozen=True, slots=True)
class _ShotIdea:
    stage: str
    title: str
    shot_type: str
    camera_movement: str
    composition_tip: str
    duration_sec: int


CHECKLIST_TEMPLATE: tuple[_ShotIdea, ...] = (
    _ShotIdea("开场", "出发的第一颗镜头", "远景", "static",
              "站定 3 秒不动，让人物从画面左侧走入三分之一线", 4),
    _ShotIdea("开场", "环境交代空镜", "空镜", "pan",
              "横向摇移时保持地平线水平，天空占画面上三分之一", 3),
    _ShotIdea("发展", "主体入场的跟随镜头", "中景", "follow",
              "跟拍时让主体始终落在左三分之一，前方留出走动空间", 6),
    _ShotIdea("发展", "手部与细节特写", "特写", "push_in",
              "推近到手部动作，背景虚化，避免顶光直射", 3),
    _ShotIdea("转折", "朋友之间的互动", "近景", "follow",
              "两人对话用肩后视角，让视线方向留出空白", 5),
    _ShotIdea("转折", "情绪转折的反应镜头", "近景", "static",
              "把面部放在右侧三分之一交点，等表情自然出现再按录制", 4),
    _ShotIdea("高潮", "全场高光瞬间", "全景", "pull_out",
              "先给特写再拉远露出全场，保持快门速度不低于 1/120", 6),
    _ShotIdea("高潮", "标志动作连拍", "特写", "push_in",
              "预判动作提前 1 秒开始录制，主体放在上三分之一交点", 4),
    _ShotIdea("收尾", "夕阳或离场空镜", "空镜", "pull_out",
              "逆光时对天空测光，让主体成为剪影并保留地平线", 5),
    _ShotIdea("收尾", "回望收束镜头", "中景", "static",
              "让人物回头看向镜头，画面右侧保留出发时的场景", 4),
)


#: Explicit 5-8 item plans: every stage appears, middle beats are duplicated first.
STAGE_PLANS: dict[int, tuple[str, ...]] = {
    5: ("开场", "发展", "转折", "高潮", "收尾"),
    6: ("开场", "发展", "转折", "高潮", "高潮", "收尾"),
    7: ("开场", "发展", "发展", "转折", "高潮", "高潮", "收尾"),
    8: ("开场", "发展", "发展", "转折", "转折", "高潮", "高潮", "收尾"),
}


def stage_plan(item_count: int) -> list[str]:
    """Distribute 5-8 checklist items over the five narrative stages."""
    count = int(clamp(int(item_count), 5, 8))
    return list(STAGE_PLANS[count])


def _theme_brief(theme: str, user_intent: str | None) -> str:
    text = f"{user_intent or ''} {theme}"
    keywords = extract_keywords(text, limit=4)
    if keywords:
        return "、".join(keywords)
    return theme or "日常记录"


def build_checklist(
    *,
    project_id: UUID,
    theme: str,
    style: str | None = None,
    mood: str | None = None,
    user_intent: str | None = None,
    item_count: int = 6,
    llm: LLMProvider | None = None,
) -> ShootingChecklist:
    """Deterministic pre-shoot checklist, optionally refined by a real LLM.

    The mock LLM cannot invent useful Chinese shot ideas, so the deterministic
    template is authoritative whenever the provider is a mock or returns something
    unusable. Items are always unique and always cover the five stages.
    """
    started = time.perf_counter()
    plan = stage_plan(item_count)
    brief = _theme_brief(theme, user_intent)
    provider, model = "rule_based", "stage-playbook-v1"
    proposals: dict[str, _ShotIdea] = {}
    if llm is not None and not getattr(llm, "is_mock", True):
        try:
            payload = llm.generate_json(
                "你是摄影指导。根据创作意图输出拍摄清单 JSON："
                f'{{"items":[{{"stage":"开场|发展|转折|高潮|收尾","title":"...","shot_type":"远景|全景|中景|近景|特写|空镜",'
                f'"camera_movement":"{"|".join(CAMERA_MOVEMENTS)}","composition_tip":"...",'
                f'"suggested_duration_sec":4}}]}}。主题：{theme}；风格：{style or "未指定"}；'
                f"用户意图：{user_intent or '未指定'}。需要 {len(plan)} 条。",
                system="You are a cinematographer. Reply with JSON only.",
                max_tokens=900,
            )
            for item in payload.get("items") or []:
                idea = _coerce_idea(item)
                if idea is not None and idea.stage not in proposals:
                    proposals[idea.stage] = idea
            if proposals:
                provider, model = llm.name, llm.model
        except (ProviderError, TypeError, ValueError):
            proposals = {}
    items: list[ShootingChecklistItem] = []
    pools: dict[str, list[_ShotIdea]] = {}
    for idea in CHECKLIST_TEMPLATE:
        pools.setdefault(idea.stage, []).append(idea)
    used: dict[str, int] = {}
    for index, stage in enumerate(plan):
        idea = proposals.get(stage)
        if idea is None:
            pool = pools[stage]
            offset = used.get(stage, 0)
            idea = pool[offset % len(pool)]
            used[stage] = offset + 1
        items.append(
            ShootingChecklistItem(
                task_id=f"shot-{index + 1:02d}-{stage}",
                stage=stage,  # type: ignore[arg-type]
                title=f"{brief}｜{idea.title}",
                shot_type=idea.shot_type,
                camera_movement=idea.camera_movement,
                composition_tip=idea.composition_tip,
                suggested_duration_sec=int(clamp(idea.duration_sec, 2, 15)),
                target_mood=mood or STAGE_MOODS.get(stage, "warm"),
                priority=index + 1,
            )
        )
    return ShootingChecklist(
        project_id=project_id,
        theme=theme,
        style=style,
        mood=mood,
        user_intent=user_intent,
        total=len(items),
        items=items,
        provider=provider,
        model=model,
        latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
    )


def _coerce_idea(item: Mapping[str, Any]) -> _ShotIdea | None:
    """Validate one LLM item; ``None`` means fall back to the template."""
    if not isinstance(item, Mapping):
        return None
    stage = str(item.get("stage") or "").strip()
    if stage not in NARRATIVE_STAGES:
        return None
    title = str(item.get("title") or "").strip()
    tip = str(item.get("composition_tip") or "").strip()
    shot = str(item.get("shot_type") or "").strip()
    movement = str(item.get("camera_movement") or "").strip()
    if not title or not tip or shot not in {"远景", "全景", "中景", "近景", "特写", "空镜"}:
        return None
    if movement not in CAMERA_MOVEMENTS:
        movement = SHOT_LABELS[stage][1]
    try:
        duration = int(item.get("suggested_duration_sec") or 4)
    except (TypeError, ValueError):
        duration = 4
    return _ShotIdea(stage, title[:60], shot, movement, tip[:120], int(clamp(duration, 2, 15)))


def checklist_stages(checklist: ShootingChecklist) -> list[str]:
    """Stages present in a checklist, in shooting order."""
    return [item.stage for item in checklist.items]


def frame_message(analysis: ShootingFrameAnalysis) -> dict[str, Any]:
    """Wire format for the WebSocket fast-track message."""
    return {
        "type": "fast_track",
        "project_id": str(analysis.project_id),
        "client_ts_ms": analysis.client_ts_ms,
        "fast_track": analysis.fast_track.model_dump(mode="json"),
    }


def semantic_message(advice: SemanticTrackAdvice, project_id: str | UUID) -> dict[str, Any]:
    """Wire format for the WebSocket semantic message (sent later, never blocking)."""
    return {
        "type": "semantic_advice",
        "project_id": str(project_id),
        "semantic_advice": advice.model_dump(mode="json"),
    }


__all__ = [
    "ANALYSIS_HEIGHT",
    "ANALYSIS_WIDTH",
    "CHECKLIST_TEMPLATE",
    "FAST_TRACK_BUDGET_MS",
    "MOVEMENT_LABELS",
    "SHOT_LABELS",
    "STAGE_MOODS",
    "STAGE_PLANS",
    "THROTTLE_SECONDS",
    "FrameFeatures",
    "ShootingAdvisor",
    "analyze_frame_bytes",
    "build_checklist",
    "checklist_stages",
    "composition_score",
    "decode_frame",
    "frame_message",
    "lighting_status",
    "measure_frame",
    "quick_tips",
    "semantic_message",
    "sharpness_score",
    "stage_plan",
    "stability_status",
]
