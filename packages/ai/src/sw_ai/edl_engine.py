"""Phase 7 EDL engine: composition, strict validation, partial replan, diff, rollback.

The module is pure: it receives the EDL document plus the project's published segments
and never touches a database. The API (``sw_api.edl``) owns persistence, immutability
and the ``agent_runs`` audit row.

Why ``narrative_node_id`` is the binding key
-------------------------------------------
Every video clip carries the narrative node it serves, so a natural-language request
like "把开头换成更有电影感的镜头" can be resolved to **one** node and everything else
can stay byte-identical. The measured guarantee is:

* an unaffected node keeps ``clip_id`` / ``segment_id`` / ``asset_id`` / ``source_in`` /
  ``source_out`` / ``speed`` / ``transition_in`` / ``reason`` unchanged;
* its subtitle lines keep ``id`` and ``text`` unchanged;
* only ``timeline_in`` / ``timeline_out`` (and the derived subtitle window) may shift
  when an earlier clip changes length, because the film has to stay contiguous.
"""

from __future__ import annotations

import copy
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sw_contracts.creative import NarrativeNode
from sw_contracts.director import (
    CHANGE_TYPES,  # noqa: F401 - re-exported for callers
    EDLDiffResponse,
    EDLDocument,
    EDLAudioChange,
    EDLSubtitleChange,
    EDLVideoChange,
    SubtitleTrackItem,
    VideoTrackItem,
)
from sw_contracts.validation import RuleError

from .providers import clamp

#: Timeline comparison tolerance (seconds): clients round to 3 decimals.
TIMELINE_EPS = 1e-3
#: Allowed gap between ``total_duration_sec`` and the last ``timeline_out``.
DURATION_EPS = 0.1
#: Slowest playback used to stretch a short clip over a longer narrative budget.
MIN_CLIP_SPEED = 0.25
#: One subtitle line never exceeds this many characters.
MAX_SUBTITLE_CHARS = 24
#: Retry duration-factor bounds (only applied when the reviewer rejected the cut).
MIN_DURATION_FACTOR = 0.5
MAX_DURATION_FACTOR = 2.0
#: Default output preset (CPU friendly).
DEFAULT_RESOLUTION = "1280x720"
DEFAULT_FPS = 30

_RESOLUTION_RE = re.compile(r"^\s*(\d{2,5})\s*[xX×]\s*(\d{2,5})\s*$")
_NODE_ID_RE = re.compile(r"\bn\d{1,3}\b", re.IGNORECASE)

#: Position words -> semantic slot.
_POSITION_PATTERNS: dict[str, str] = {
    "first": r"开头|片头|第一段|首段|第1段|开场|起始|最开始",
    "middle": r"中间|中段|第二段|第2段|中部",
    "last": r"结尾|片尾|最后|尾声|收尾|结束|最终",
}
#: Clip replacement intent.
_CLIP_INTENT_RE = re.compile(
    r"换镜头|换个镜头|换一个镜头|换一批|重选|重新选|替换镜头|电影感|电影|大片|"
    r"史诗|质感|高级|镜头语言|更有画面感|更燃|更震撼"
)
#: Pacing intent.
_FASTER_RE = re.compile(r"节奏加快|加快|快一点|更快|紧凑|缩短|提速")
_SLOWER_RE = re.compile(r"节奏放慢|放慢|慢一点|更慢|舒缓|拉长")
#: Subtitle intent.
_SUBTITLE_RE = re.compile(r"改字幕|换字幕|修改字幕|字幕改|重写字幕|更新字幕")
#: BGM intent (only an explicit music word may change the soundtrack).
_BGM_RE = re.compile(r"音乐|配乐|bgm|背景乐|歌曲|插曲", re.IGNORECASE)
#: Mood keyword -> one of the six standard moods.
_MOOD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "emotional": ("抒情", "动情", "感人", "催泪", "情绪", "深情"),
    "warm": ("温暖", "治愈", "温馨", "亲子", "暖一点"),
    "nostalgic": ("怀旧", "回忆", "毕业", "旧时光", "复古"),
    "upbeat": ("欢快", "活力", "开心", "轻快", "燃一点", "活泼"),
    "cinematic": ("电影感", "史诗", "大片", "震撼", "大气"),
    "calm": ("平静", "安静", "舒缓", "留白", "空灵"),
}
#: Style keywords used to score replacement candidates.
_STYLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "cinematic": ("电影", "cinematic", "光影", "构图", "大片", "史诗", "逆光", "远景"),
    "warm": ("温暖", "warm", "阳光", "笑", "拥抱", "家人"),
    "upbeat": ("奔跑", "欢快", "upbeat", "运动", "活力", "跳跃"),
    "nostalgic": ("回忆", "旧", "nostalgic", "毕业", "老照片"),
    "calm": ("安静", "calm", "空镜", "风景", "留白"),
    "emotional": ("离别", "拥抱", "眼泪", "emotional", "告别"),
}

#: BGM volume used when the soundtrack is (re)attached.
BGM_VOLUME = 0.35
VOICEOVER_VOLUME = 1.0
AMBIENT_VOLUME = 0.12


# ------------------------------------------------------------------ composition
def _pick_segment(
    node: NarrativeNode,
    segments: Sequence[Mapping[str, Any]],
    used: set[str],
    *,
    avoid_duplicates: bool,
) -> dict[str, Any] | None:
    """Prefer the Phase 5 match, then required-visual hits, quality and uniqueness."""
    candidates = [dict(item) for item in segments if item.get("id")]
    if not candidates:
        return None
    matched = {str(item) for item in (node.matched_segment_ids or [])}

    def score(item: dict[str, Any]) -> tuple:
        text = f"{item.get('caption') or ''} {item.get('transcript') or ''}".lower()
        hits = sum(
            1
            for token in node.required_visuals
            if str(token).strip() and str(token).strip().lower() in text
        )
        return (
            0 if str(item["id"]) in used else 1,
            1 if str(item["id"]) in matched else 0,
            hits,
            float(item.get("quality_score") or 0.0),
            -float(item.get("segment_index") or 0),
            str(item["id"]),
        )

    ordered = sorted(candidates, key=score, reverse=True)
    if avoid_duplicates:
        fresh = [item for item in ordered if str(item["id"]) not in used]
        if fresh:
            return fresh[0]
    return ordered[0]


def transition_for(index: int, previous_mood: str | None, mood: str, pacing: str) -> str:
    if index == 0:
        return "fade"
    if previous_mood != mood:
        return "crossfade"
    return "cut" if pacing in {"fast", "medium", "slow"} else "cut"


def build_reason(
    *,
    node: NarrativeNode,
    segment: Mapping[str, Any],
    play: float,
    speed: float,
    transition: str,
    matched: bool,
    retry: int,
) -> str:
    """Explainable selection reason (narrative role, hit visuals, quality, retry)."""
    text = f"{segment.get('caption') or ''} {segment.get('transcript') or ''}".lower()
    tokens = [
        str(token)
        for token in node.required_visuals
        if str(token).strip() and str(token).strip().lower() in text
    ]
    visual_hint = "、".join(tokens[:3]) or "叙事氛围"
    source = "叙事匹配镜头" if matched else "备用高质量镜头"
    speed_note = f"，{speed:.2f}x 慢放补足预算" if speed < 1.0 else ""
    retry_note = f"；第 {retry} 次重试按审片建议重算时长" if retry else ""
    return (
        f"「{node.stage}·{node.title}」目标情绪 {node.target_mood}："
        f"选用{source}（画面命中 {visual_hint}，质量 "
        f"{float(segment.get('quality_score') or 0.0):.1f}），按 {play:.1f}s "
        f"铺满时间轴{speed_note}，转场 {transition} 承接上一段{retry_note}。"
    )[:500]


def split_script(text: str) -> list[str]:
    """Split a narration line on Chinese punctuation, then hard-wrap long pieces."""
    pieces = [piece.strip() for piece in re.split(r"(?<=[。！？；!?;])", text or "") if piece.strip()]
    lines: list[str] = []
    for piece in pieces or [str(text or "")]:
        while len(piece) > MAX_SUBTITLE_CHARS:
            lines.append(piece[:MAX_SUBTITLE_CHARS])
            piece = piece[MAX_SUBTITLE_CHARS:]
        if piece:
            lines.append(piece)
    return lines or [str(text or "")[:MAX_SUBTITLE_CHARS]]


def build_subtitles(
    *, node_id: str, script: str, start: float, end: float
) -> list[SubtitleTrackItem]:
    """Distribute the narration over the clip window proportionally to characters."""
    text = (script or "").strip()
    if not text or end <= start:
        return []
    lines = split_script(text)
    total_chars = sum(len(line) for line in lines) or 1
    duration = end - start
    items: list[SubtitleTrackItem] = []
    cursor = start
    for index, line in enumerate(lines):
        share = duration * len(line) / total_chars
        line_start = round(cursor, 3)
        line_end = round(end if index == len(lines) - 1 else min(end, cursor + share), 3)
        if line_end <= line_start:
            line_end = round(min(end, line_start + 0.4), 3)
        items.append(
            SubtitleTrackItem(
                id=uuid.uuid4().hex[:16],
                narrative_node_id=node_id,
                start_sec=max(0.0, line_start),
                end_sec=max(0.001, line_end),
                text=line[:200],
            )
        )
        cursor = line_end
    return items


def duration_factor(previous_report: Mapping[str, Any] | None, previous_edl: Mapping[str, Any],
                    target: float) -> float:
    """Duration correction factor, applied only after a rejected review."""
    if not previous_report or previous_report.get("passed") is not False or target <= 0:
        return 1.0
    previous_total = float(previous_edl.get("total_duration_sec") or 0.0)
    if previous_total <= 0:
        return 1.0
    return round(clamp(target / previous_total, MIN_DURATION_FACTOR, MAX_DURATION_FACTOR), 4)


def has_duplicate_issue(previous_report: Mapping[str, Any] | None) -> bool:
    if not previous_report or previous_report.get("passed") is not False:
        return False
    return float(previous_report.get("duplicate_clip_ratio") or 0.0) > 0.0


def compose_edl(
    nodes: Sequence[NarrativeNode],
    segments: Sequence[Mapping[str, Any]],
    scripts: Mapping[str, str],
    *,
    target_duration_sec: float,
    pacing: str = "medium",
    retry_count: int = 0,
    previous_report: Mapping[str, Any] | None = None,
    previous_edl: Mapping[str, Any] | None = None,
    resolution: str = DEFAULT_RESOLUTION,
    fps: int = DEFAULT_FPS,
) -> EDLDocument:
    """Build the video + subtitle tracks from the narrative graph and clip pool."""
    ordered = sorted(nodes, key=lambda item: item.order_index)
    if not ordered:
        raise RuleError("INVALID_ARGUMENT", "叙事图为空，无法生成 EDL")
    if not segments:
        raise RuleError("INVALID_ARGUMENT", "项目内没有可用镜头，请先上传并完成素材分析")

    factor = duration_factor(previous_report, previous_edl or {}, float(target_duration_sec))
    avoid_duplicates = has_duplicate_issue(previous_report)

    clips: list[VideoTrackItem] = []
    subtitles: list[SubtitleTrackItem] = []
    used: set[str] = set()
    timeline = 0.0
    previous_mood: str | None = None

    for index, node in enumerate(ordered):
        segment = _pick_segment(node, segments, used, avoid_duplicates=avoid_duplicates)
        if segment is None:  # pragma: no cover - guarded by the non-empty pool above
            continue
        used.add(str(segment["id"]))

        desired = max(1.0, float(node.duration_budget_sec or 1.0) * factor)
        source_start = float(segment.get("start_sec") or 0.0)
        source_end = float(segment.get("end_sec") or 0.0)
        source_length = max(0.5, source_end - source_start)
        speed = 1.0
        if source_length + 1e-6 < desired:
            speed = round(max(MIN_CLIP_SPEED, source_length / desired), 3)
        play = max(0.5, round(min(desired, source_length / speed), 3))

        transition = transition_for(index, previous_mood, node.target_mood, pacing)
        timeline_in = round(timeline, 3)
        timeline_out = round(timeline + play, 3)
        clips.append(
            VideoTrackItem(
                clip_id=uuid.uuid4().hex[:16],
                narrative_node_id=node.node_id,
                segment_id=str(segment["id"]),
                asset_id=str(segment["asset_id"]),
                asset_key=(str(segment["asset_key"]) if segment.get("asset_key") else None),
                source_in=round(source_start, 3),
                source_out=round(min(source_end, source_start + play * speed), 3),
                timeline_in=timeline_in,
                timeline_out=timeline_out,
                transition_in=transition,
                speed=speed,
                reason=build_reason(
                    node=node,
                    segment=segment,
                    play=play,
                    speed=speed,
                    transition=transition,
                    matched=str(segment["id"]) in {str(item) for item in (node.matched_segment_ids or [])},
                    retry=retry_count,
                ),
            )
        )
        timeline = timeline_out
        previous_mood = node.target_mood
        subtitles.extend(
            build_subtitles(
                node_id=node.node_id,
                script=scripts.get(node.node_id, ""),
                start=timeline_in,
                end=timeline_out,
            )
        )

    return EDLDocument(
        resolution=resolution,
        fps=fps,
        total_duration_sec=round(max(0.1, timeline), 3),
        video_tracks=clips,
        subtitle_tracks=subtitles,
        audio_tracks=[],
    )


def attach_audio(
    edl: EDLDocument,
    *,
    mood_by_node: Mapping[str, str],
    scripts: Mapping[str, str],
    bgm_by_mood: Mapping[str, Mapping[str, Any] | None],
    fallback_mood: str = "warm",
) -> EDLDocument:
    """Attach one BGM, one voiceover and one ambient entry per clip.

    A missing library track never blocks the film: the audio tracks are simply skipped
    and the reviewer's audio-sync score reflects that honestly.
    """
    audio_tracks: list[Any] = []
    for clip in edl.video_tracks:
        mood = mood_by_node.get(clip.narrative_node_id) or fallback_mood
        track = bgm_by_mood.get(mood)
        if track is not None:
            audio_tracks.append(
                {
                    "id": uuid.uuid4().hex[:16],
                    "track_type": "bgm",
                    "narrative_node_id": clip.narrative_node_id,
                    "bgm_track_id": str(track["id"]),
                    "audio_key": str(track["storage_path"]),
                    "start_sec": clip.timeline_in,
                    "end_sec": clip.timeline_out,
                    "volume": BGM_VOLUME,
                    "duck_under_voiceover": True,
                    "fade_in": 0.8 if not audio_tracks else 0.4,
                    "fade_out": 0.6,
                }
            )
        script = (scripts.get(clip.narrative_node_id) or "").strip()
        if script:
            audio_tracks.append(
                {
                    "id": uuid.uuid4().hex[:16],
                    "track_type": "voiceover",
                    "narrative_node_id": clip.narrative_node_id,
                    "voiceover_text": script,
                    "start_sec": clip.timeline_in,
                    "end_sec": clip.timeline_out,
                    "volume": VOICEOVER_VOLUME,
                    "duck_under_voiceover": False,
                    "fade_in": 0.1,
                    "fade_out": 0.1,
                }
            )
        audio_tracks.append(
            {
                "id": uuid.uuid4().hex[:16],
                "track_type": "ambient",
                "narrative_node_id": clip.narrative_node_id,
                "audio_key": clip.asset_key,
                "start_sec": clip.timeline_in,
                "end_sec": clip.timeline_out,
                "volume": AMBIENT_VOLUME,
                "duck_under_voiceover": True,
                "fade_in": 0.2,
                "fade_out": 0.2,
            }
        )
    return EDLDocument.model_validate({**edl.model_dump(mode="json"), "audio_tracks": audio_tracks})


# ------------------------------------------------------------------ validation
def parse_resolution(value: str) -> tuple[int, int]:
    match = _RESOLUTION_RE.match(value or "")
    if match is None:
        raise RuleError("INVALID_ARGUMENT", f"分辨率格式非法：{value!r}，应为 1280x720 形式")
    width, height = int(match.group(1)), int(match.group(2))
    if width < 16 or height < 16:
        raise RuleError("INVALID_ARGUMENT", "分辨率过小，宽高至少为 16 像素")
    return width, height


def validate_edl(
    edl: EDLDocument,
    *,
    segments: Mapping[str, Mapping[str, Any]],
    bgm_keys: Mapping[str, str],
) -> EDLDocument:
    """Validate the timeline and reconstruct file keys from project and library rows."""
    width, height = parse_resolution(edl.resolution)
    if width > 3840 or height > 2160:
        raise RuleError("INVALID_ARGUMENT", "EDL 分辨率不能超过 3840x2160")
    if not 0 < edl.total_duration_sec <= 1800:
        raise RuleError("INVALID_ARGUMENT", "EDL 总时长必须大于 0 且不超过 1800 秒")
    for tracks, limit, label in (
        (edl.video_tracks, 200, "视频"), (edl.audio_tracks, 100, "音频"),
        (edl.subtitle_tracks, 500, "字幕"),
    ):
        if len(tracks) > limit:
            raise RuleError("INVALID_ARGUMENT", f"EDL {label}片段数不能超过 {limit}")

    validated = edl.model_copy(deep=True)
    asset_keys_by_node: dict[str, list[str]] = {}

    clip_ids: set[str] = set()
    previous_out = 0.0
    for index, clip in enumerate(validated.video_tracks):
        label = f"视频轨第 {index + 1} 段（节点 {clip.narrative_node_id}）"
        if clip.clip_id in clip_ids:
            raise RuleError("INVALID_ARGUMENT", f"{label} 的 clip_id 重复：{clip.clip_id}")
        clip_ids.add(clip.clip_id)
        if clip.timeline_in + TIMELINE_EPS < previous_out:
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 的时间轴发生倒退 / 重叠：timeline_in={clip.timeline_in} "
                f"< 上一段 timeline_out={previous_out}",
            )
        previous_out = clip.timeline_out

        segment = segments.get(clip.segment_id)
        if segment is None:
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 引用了不属于当前项目或不存在的片段：{clip.segment_id}",
            )
        if str(segment.get("asset_id")) != str(clip.asset_id):
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 的 asset_id 与片段所属素材不一致："
                f"{clip.asset_id} != {segment.get('asset_id')}",
            )
        key = segment["asset_key"]
        if clip.asset_key is not None and clip.asset_key != key:
            raise RuleError("INVALID_ARGUMENT", f"{label} 的 asset_key 与项目素材不一致")
        clip.asset_key = key
        asset_keys_by_node.setdefault(clip.narrative_node_id, []).append(key)
        if clip.source_in + TIMELINE_EPS < float(segment.get("start_sec") or 0.0):
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 的 source_in={clip.source_in} 早于片段起点 {segment.get('start_sec')}",
            )
        if clip.source_out > float(segment.get("end_sec") or 0.0) + TIMELINE_EPS:
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 的 source_out={clip.source_out} 超出片段范围 "
                f"{segment.get('start_sec')}-{segment.get('end_sec')}",
            )

    if previous_out > 1800 or abs(edl.total_duration_sec - previous_out) > DURATION_EPS:
        raise RuleError(
            "INVALID_ARGUMENT",
            f"total_duration_sec={edl.total_duration_sec} 与视频轨末尾 {previous_out} 不一致",
        )

    node_ids = {clip.narrative_node_id for clip in edl.video_tracks}
    seen_subtitle_ids: set[str] = set()
    for index, subtitle in enumerate(edl.subtitle_tracks):
        label = f"字幕轨第 {index + 1} 行"
        if subtitle.id in seen_subtitle_ids:
            raise RuleError("INVALID_ARGUMENT", f"{label} 的 id 重复：{subtitle.id}")
        seen_subtitle_ids.add(subtitle.id)
        if subtitle.narrative_node_id not in node_ids:
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 绑定的叙事节点 {subtitle.narrative_node_id} 不存在于视频轨",
            )
        if subtitle.end_sec > edl.total_duration_sec + 0.5:
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 结束时间 {subtitle.end_sec} 超出成片时长 {edl.total_duration_sec}",
            )

    for index, audio in enumerate(validated.audio_tracks):
        label = f"音轨第 {index + 1} 条（{audio.track_type}）"
        if audio.end_sec > edl.total_duration_sec + 0.5:
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 结束时间 {audio.end_sec} 超出成片时长 {edl.total_duration_sec}",
            )
        if audio.narrative_node_id and audio.narrative_node_id not in node_ids:
            raise RuleError(
                "INVALID_ARGUMENT",
                f"{label} 绑定的叙事节点 {audio.narrative_node_id} 不存在于视频轨",
            )
        if audio.track_type == "bgm" or audio.bgm_track_id is not None:
            key = bgm_keys.get(audio.bgm_track_id or "")
            if key is None:
                raise RuleError("INVALID_ARGUMENT", f"{label} 必须引用有效的 BGM 曲目")
            if audio.audio_key is not None and audio.audio_key != key:
                raise RuleError("INVALID_ARGUMENT", f"{label} 的 audio_key 与 BGM 曲目不一致")
            audio.audio_key = key
            audio.track_type = "bgm"
        elif audio.track_type == "ambient":
            keys = asset_keys_by_node.get(audio.narrative_node_id or "", [])
            if audio.audio_key is None:
                audio.audio_key = keys[-1] if keys else None
            else:
                key = next((key for key in keys if key == audio.audio_key), None)
                if key is None:
                    raise RuleError("INVALID_ARGUMENT", f"{label} 的 audio_key 与项目素材不一致")
                audio.audio_key = key

    return validated


# --------------------------------------------------------------- partial replan
@dataclass(slots=True)
class ReplanIntent:
    """The executable meaning of a natural-language edit instruction."""

    affected_node_ids: list[str] = field(default_factory=list)
    replace_clips: bool = False
    rewrite_subtitles: bool = False
    pacing_factor: float = 1.0
    bgm_mood: str | None = None
    style_keywords: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    llm_used: bool = False

    def has_intent(self) -> bool:
        return bool(
            self.affected_node_ids
            or self.replace_clips
            or self.rewrite_subtitles
            or self.pacing_factor != 1.0
            or self.bgm_mood
        )


def heuristic_intent(instruction: str, node_order: Sequence[str]) -> ReplanIntent:
    """Deterministic Chinese heuristic: position words + intent words + moods."""
    intent = ReplanIntent()
    order = [str(node) for node in node_order]
    if not order:
        return intent

    positions: set[str] = set()
    for slot, pattern in _POSITION_PATTERNS.items():
        if re.search(pattern, instruction):
            positions.add(slot)
    selected: list[str] = []
    if positions:
        if "first" in positions:
            selected.append(order[0])
        if "middle" in positions:
            middle = order[len(order) // 2]
            if middle not in selected:
                selected.append(middle)
        if "last" in positions and order[-1] not in selected:
            selected.append(order[-1])
    else:
        explicit = _NODE_ID_RE.findall(instruction)
        selected = [item for item in explicit if item in order]

    intent.replace_clips = bool(_CLIP_INTENT_RE.search(instruction))
    intent.rewrite_subtitles = bool(_SUBTITLE_RE.search(instruction))
    if _FASTER_RE.search(instruction):
        intent.pacing_factor = 0.85
    elif _SLOWER_RE.search(instruction):
        intent.pacing_factor = 1.15

    if _BGM_RE.search(instruction):
        for mood, keywords in _MOOD_KEYWORDS.items():
            if any(keyword in instruction for keyword in keywords):
                intent.bgm_mood = mood
                break

    if not selected and not positions and (
        intent.replace_clips or intent.rewrite_subtitles or intent.pacing_factor != 1.0
    ):
        # A whole-film instruction without a position word ("重新选一遍镜头") applies
        # to every node; a pure BGM request never locks any clip.
        selected = list(order)

    intent.affected_node_ids = selected
    if any(word in instruction for word in ("电影感", "大片", "史诗")):
        intent.style_keywords = list(_STYLE_KEYWORDS["cinematic"])
        intent.notes.append("优先选择具备电影感光影 / 构图描述的备用镜头")
    elif "温暖" in instruction:
        intent.style_keywords = list(_STYLE_KEYWORDS["warm"])
    elif "欢快" in instruction or "活力" in instruction:
        intent.style_keywords = list(_STYLE_KEYWORDS["upbeat"])
    if intent.bgm_mood:
        intent.notes.append(f"BGM 情绪切换为 {intent.bgm_mood}")
    return intent


_REPLAN_SCHEMA_HINT = (
    "字段：affected_node_ids（只包含确实需要改动的节点）、replace_clips、"
    "update_subtitles、pacing（faster/same/slower）、bgm_mood（六种标准情绪或 null）。"
)


def resolve_intent(
    instruction: str,
    *,
    node_order: Sequence[str],
    llm: Any = None,
    node_summary: str = "",
) -> ReplanIntent:
    """Heuristic first; a real LLM only fills in what the heuristic could not parse.

    ``MOCK_AI=true`` therefore never spends a provider call, and a cloud failure can
    never change the outcome of an instruction the heuristic already understood.
    """
    intent = heuristic_intent(instruction, node_order)
    if intent.has_intent() or llm is None or getattr(llm, "is_mock", True):
        return intent
    try:
        payload = llm.generate_json(
            "你是视频剪辑局部重规划器。只输出 JSON，不要解释。\n"
            f"自然语言指令：{instruction}\n叙事节点顺序：{', '.join(node_order)}\n"
            f"节点信息：{node_summary}\n{_REPLAN_SCHEMA_HINT}",
            system="You reply with a single JSON object.",
            max_tokens=600,
            metadata={"operation": "edl.partial_replan"},
        )
    except Exception:  # noqa: BLE001 - a provider outage keeps the heuristic result
        return intent
    if not isinstance(payload, Mapping):
        return intent
    valid = set(node_order)
    affected = [str(item) for item in (payload.get("affected_node_ids") or []) if str(item) in valid]
    if affected:
        intent.affected_node_ids = affected
    intent.replace_clips = intent.replace_clips or bool(payload.get("replace_clips"))
    intent.rewrite_subtitles = intent.rewrite_subtitles or bool(payload.get("update_subtitles"))
    mood = payload.get("bgm_mood")
    if isinstance(mood, str) and mood in _MOOD_KEYWORDS:
        intent.bgm_mood = mood
    pacing = str(payload.get("pacing") or "same")
    if pacing == "faster":
        intent.pacing_factor = min(intent.pacing_factor, 0.85)
    elif pacing == "slower":
        intent.pacing_factor = max(intent.pacing_factor, 1.15)
    if not (intent.replace_clips or intent.rewrite_subtitles or intent.pacing_factor != 1.0):
        intent.affected_node_ids = []
    intent.llm_used = True
    return intent


def choose_replacement(
    *,
    current: Mapping[str, Any],
    segments: Sequence[Mapping[str, Any]],
    used_segment_ids: set[str],
    style_keywords: Sequence[str],
    instruction: str,
) -> dict[str, Any] | None:
    """Highest scoring unused clip for this node, or ``None`` when the pool is empty."""
    current_segment = str(current.get("segment_id"))
    pool = [
        dict(item)
        for item in segments
        if str(item["id"]) != current_segment and str(item["id"]) not in used_segment_ids
    ]
    if not pool:
        return None

    keywords = list(style_keywords)
    keywords.extend(item for item in _STYLE_KEYWORDS["cinematic"] if item in instruction)

    def score(item: dict[str, Any]) -> tuple[float, ...]:
        text = f"{item.get('caption') or ''} {item.get('transcript') or ''}".lower()
        hits = sum(1 for keyword in keywords if keyword.lower() in text)
        tag_text = str(item.get("tags") or "").lower()
        tag_hits = sum(1 for keyword in keywords if keyword.lower() in tag_text)
        return (
            float(hits + tag_hits),
            float(item.get("quality_score") or 0.0),
            -float(item.get("segment_index") or 0),
        )

    return sorted(pool, key=lambda item: (score(item), str(item["id"])), reverse=True)[0]


def _apply_segment_to_clip(clip: dict[str, Any], segment: Mapping[str, Any], *, instruction: str) -> None:
    """Write a replacement segment into a clip, keeping the target duration."""
    target = max(0.2, float(clip.get("timeline_out", 0)) - float(clip.get("timeline_in", 0)))
    start = float(segment.get("start_sec") or 0.0)
    end = float(segment.get("end_sec") or 0.0)
    available = max(0.1, end - start)
    speed = 1.0
    if available + TIMELINE_EPS < target:
        speed = round(max(MIN_CLIP_SPEED, available / target), 3)
        source_out = end
    else:
        source_out = start + target
    clip["clip_id"] = uuid.uuid4().hex[:16]
    clip["segment_id"] = str(segment["id"])
    clip["asset_id"] = str(segment["asset_id"])
    clip["asset_key"] = str(segment.get("asset_key") or "") or None
    clip["source_in"] = round(start, 3)
    clip["source_out"] = round(min(end, source_out), 3)
    clip["speed"] = speed
    clip["transition_in"] = "crossfade"
    clip["reason"] = (
        f"局部重规划「{instruction[:60]}」：保留原时长 {target:.1f}s，"
        f"改用未占用高匹配镜头，质量 {float(segment.get('quality_score') or 0):.1f}；"
        f"画面：{(segment.get('caption') or '（无描述）')[:80]}"
    )[:500]


def _rewrite_subtitle_text(original: str, *, caption: str | None, node_title: str) -> str:
    base = (caption or "").strip()
    if base:
        return f"镜头缓缓展开：{base[:80]}"
    if (original or "").strip():
        return f"{node_title or '这一段旅程'}，在光影里慢慢展开。"
    return f"{node_title or '这一段旅程'}的故事仍在继续。"


def realign_timeline(
    payload: dict[str, Any],
    *,
    affected: set[str],
    pacing_factor: float,
    new_asset_by_node: Mapping[str, str],
) -> None:
    """Re-lay the timeline; unaffected clips keep every source-side field intact."""
    windows: dict[str, tuple[float, float, float, float]] = {}
    cursor = 0.0
    for clip in payload.get("video_tracks") or []:
        node_id = str(clip.get("narrative_node_id"))
        old_in = float(clip.get("timeline_in") or 0.0)
        old_out = float(clip.get("timeline_out") or old_in)
        duration = max(0.2, old_out - old_in)
        if node_id in affected and pacing_factor != 1.0:
            duration = max(0.2, round(duration * pacing_factor, 3))
            source_in = float(clip.get("source_in") or 0.0)
            source_out = float(clip.get("source_out") or source_in)
            available = max(0.1, source_out - source_in)
            desired = duration * float(clip.get("speed") or 1.0)
            if abs(desired - available) > TIMELINE_EPS:
                clip["speed"] = round(max(MIN_CLIP_SPEED, min(4.0, available / duration)), 3)
        clip["timeline_in"] = round(cursor, 3)
        clip["timeline_out"] = round(cursor + duration, 3)
        windows[node_id] = (old_in, old_out, clip["timeline_in"], clip["timeline_out"])
        cursor = clip["timeline_out"]

    payload["total_duration_sec"] = round(cursor, 3)

    for subtitle in payload.get("subtitle_tracks") or []:
        window = windows.get(str(subtitle.get("narrative_node_id")))
        if window is None:
            continue
        old_in, old_out, new_in, new_out = window
        start = float(subtitle.get("start_sec") or old_in)
        end = float(subtitle.get("end_sec") or old_out)
        scale = (new_out - new_in) / (old_out - old_in) if old_out > old_in else 1.0
        subtitle["start_sec"] = round(max(new_in, min(new_out, new_in + (start - old_in) * scale)), 3)
        subtitle["end_sec"] = round(
            max(subtitle["start_sec"] + 0.1, min(new_out, new_in + (end - old_in) * scale)), 3
        )

    for audio in payload.get("audio_tracks") or []:
        node_key = audio.get("narrative_node_id")
        if not node_key:
            continue
        window = windows.get(str(node_key))
        if window is None:
            continue
        old_in, old_out, new_in, new_out = window
        start = float(audio.get("start_sec") or old_in)
        end = float(audio.get("end_sec") or old_out)
        scale = (new_out - new_in) / (old_out - old_in) if old_out > old_in else 1.0
        audio["start_sec"] = round(max(new_in, min(new_out, new_in + (start - old_in) * scale)), 3)
        audio["end_sec"] = round(
            max(audio["start_sec"] + 0.1, new_in + (end - old_in) * scale), 3
        )
        if (
            audio.get("track_type") == "ambient"
            and str(node_key) in affected
            and str(node_key) in new_asset_by_node
        ):
            audio["audio_key"] = new_asset_by_node[str(node_key)]


def apply_bgm_track(payload: dict[str, Any], track: Mapping[str, Any]) -> int:
    """Swap every BGM entry to one library track; returns how many entries changed."""
    changed = 0
    for audio in payload.get("audio_tracks") or []:
        if audio.get("track_type") != "bgm":
            continue
        audio["bgm_track_id"] = str(track["id"])
        audio["audio_key"] = str(track["storage_path"])
        changed += 1
    return changed


@dataclass(slots=True)
class ReplanOutcome:
    """A new (validated) document plus everything the API must report and audit."""

    edl: EDLDocument
    base_version: int
    affected_node_ids: list[str]
    preserved_node_ids: list[str]
    change_summary: str
    bgm_before: str | None = None
    bgm_after: str | None = None
    replaced_node_ids: list[str] = field(default_factory=list)
    rewritten_subtitle_node_ids: list[str] = field(default_factory=list)


def apply_replan(
    base: EDLDocument,
    *,
    base_version: int,
    new_version: int,
    instruction: str,
    intent: ReplanIntent,
    segments: Sequence[Mapping[str, Any]],
    node_titles: Mapping[str, str] | None = None,
    bgm_track: Mapping[str, Any] | None = None,
    bgm_before_title: str | None = None,
) -> ReplanOutcome:
    """Recompute only ``intent.affected_node_ids`` and lock everything else."""
    payload = copy.deepcopy(base.model_dump(mode="json"))
    titles = dict(node_titles or {})
    order = base.node_order()
    affected = [node for node in order if node in set(intent.affected_node_ids)]
    preserved = [node for node in order if node not in set(affected)]

    used_segment_ids = {str(item.get("segment_id")) for item in payload.get("video_tracks") or []}
    original_by_node = {
        str(item.get("narrative_node_id")): item for item in payload.get("video_tracks") or []
    }
    replaced: list[str] = []
    new_asset_by_node: dict[str, str] = {}

    if intent.replace_clips:
        for node_id in affected:
            current = original_by_node.get(node_id)
            if current is None:  # pragma: no cover - order comes from the same clips
                continue
            replacement = choose_replacement(
                current=current,
                segments=segments,
                used_segment_ids=used_segment_ids,
                style_keywords=intent.style_keywords,
                instruction=instruction,
            )
            if replacement is None:
                # No spare footage: keep the clip byte-identical and say so honestly
                # instead of silently "replanning" nothing.
                current["reason"] = (
                    f"局部重规划「{instruction[:60]}」：项目内暂无未使用的高匹配备用镜头，"
                    "保留原镜头并更新选片理由"
                )[:500]
                replaced.append(node_id)
                continue
            _apply_segment_to_clip(current, replacement, instruction=instruction)
            used_segment_ids.add(str(replacement["id"]))
            new_asset_by_node[node_id] = str(replacement.get("asset_key") or "")
            replaced.append(node_id)

    rewritten: list[str] = []
    if intent.rewrite_subtitles:
        caption_by_segment = {
            str(item["id"]): str(item.get("caption") or "") for item in segments
        }
        for subtitle in payload.get("subtitle_tracks") or []:
            node_id = str(subtitle.get("narrative_node_id"))
            if node_id not in affected:
                continue
            clip = original_by_node.get(node_id) or {}
            subtitle["text"] = _rewrite_subtitle_text(
                subtitle.get("text") or "",
                caption=caption_by_segment.get(str(clip.get("segment_id"))),
                node_title=titles.get(node_id, ""),
            )[:200]
            if node_id not in rewritten:
                rewritten.append(node_id)

    bgm_before = bgm_after = None
    if intent.bgm_mood and bgm_track is not None:
        bgm_before, bgm_after = bgm_before_title, str(bgm_track.get("title") or "")
        apply_bgm_track(payload, bgm_track)

    realign_timeline(
        payload,
        affected=set(affected),
        pacing_factor=intent.pacing_factor,
        new_asset_by_node=new_asset_by_node,
    )
    candidate = EDLDocument.model_validate(payload)
    summary = build_change_summary(
        base_version=base_version,
        new_version=new_version,
        instruction=instruction,
        affected=affected,
        preserved=preserved,
        bgm_before=bgm_before,
        bgm_after=bgm_after,
        notes=intent.notes,
    )
    return ReplanOutcome(
        edl=candidate,
        base_version=base_version,
        affected_node_ids=affected,
        preserved_node_ids=preserved,
        change_summary=summary,
        bgm_before=bgm_before,
        bgm_after=bgm_after,
        replaced_node_ids=replaced,
        rewritten_subtitle_node_ids=rewritten,
    )


def build_change_summary(
    *,
    base_version: int,
    new_version: int,
    instruction: str,
    affected: Sequence[str],
    preserved: Sequence[str],
    bgm_before: str | None = None,
    bgm_after: str | None = None,
    notes: Sequence[str] = (),
) -> str:
    pieces = [
        f"自然语言局部重规划 v{base_version} → v{new_version}：「{instruction[:80]}」",
        f"重算 {len(affected)} 个节点（{', '.join(affected) or '无'}）",
    ]
    if preserved:
        pieces.append(f"绝对锁定 {len(preserved)} 个节点（{', '.join(preserved)}）")
    if bgm_after:
        pieces.append(f"BGM 切换为 {bgm_after}" + (f"（原 {bgm_before}）" if bgm_before else ""))
    if notes:
        pieces.append("；".join(list(notes)[:2]))
    return "；".join(pieces)[:2000]


# ------------------------------------------------------------------ diff helpers
def _group_video(items: Sequence[VideoTrackItem]) -> dict[str, list[VideoTrackItem]]:
    grouped: dict[str, list[VideoTrackItem]] = {}
    for item in items:
        grouped.setdefault(item.narrative_node_id, []).append(item)
    return grouped


def _group_subtitles(
    items: Sequence[SubtitleTrackItem],
) -> dict[str, dict[str, SubtitleTrackItem]]:
    grouped: dict[str, dict[str, SubtitleTrackItem]] = {}
    for item in items:
        grouped.setdefault(item.narrative_node_id, {})[item.id] = item
    return grouped


def _group_audio(items: Sequence[Any]) -> dict[tuple[str | None, str, str], Any]:
    return {(item.narrative_node_id, item.id, item.track_type): item for item in items}


def _ordered_keys(primary: Mapping[Any, Any], fallback: Mapping[Any, Any]) -> list[Any]:
    return [*primary.keys(), *(key for key in fallback if key not in primary)]


def _changed_fields(before: Any, after: Any) -> list[str]:
    left, right = before.model_dump(), after.model_dump()
    return [key for key in type(before).model_fields if left.get(key) != right.get(key)]


def diff_edl(left: EDLDocument, right: EDLDocument, *, v1: int, v2: int) -> EDLDiffResponse:
    """Diff two documents by narrative node and by track (order preserved)."""
    node_order: list[str] = []
    changed_nodes: list[str] = []
    video_changes: list[EDLVideoChange] = []

    left_video, right_video = _group_video(left.video_tracks), _group_video(right.video_tracks)
    for node in [*right_video.keys(), *left_video.keys()]:
        if node not in node_order:
            node_order.append(node)

    for node in node_order:
        before_list, after_list = left_video.get(node, []), right_video.get(node, [])
        for index in range(max(len(before_list), len(after_list))):
            before = before_list[index] if index < len(before_list) else None
            after = after_list[index] if index < len(after_list) else None
            if before is None:
                change_type, changed_fields = "added", []
            elif after is None:
                change_type, changed_fields = "removed", []
            elif before.model_dump() != after.model_dump():
                change_type, changed_fields = "modified", _changed_fields(before, after)
            else:
                continue
            if node not in changed_nodes:
                changed_nodes.append(node)
            video_changes.append(
                EDLVideoChange(
                    narrative_node_id=node,
                    change_type=change_type,
                    changed_fields=changed_fields,
                    before=before,
                    after=after,
                )
            )

    subtitle_changes: list[EDLSubtitleChange] = []
    left_subs, right_subs = _group_subtitles(left.subtitle_tracks), _group_subtitles(right.subtitle_tracks)
    for node in _ordered_keys(right_subs, left_subs):
        if node not in node_order:
            node_order.append(node)
        before_map, after_map = left_subs.get(node, {}), right_subs.get(node, {})
        for subtitle_id in _ordered_keys(after_map, before_map):
            before, after = before_map.get(subtitle_id), after_map.get(subtitle_id)
            if before is None:
                change_type, changed_fields = "added", []
            elif after is None:
                change_type, changed_fields = "removed", []
            elif before.model_dump() != after.model_dump():
                change_type, changed_fields = "modified", _changed_fields(before, after)
            else:
                continue
            if node not in changed_nodes:
                changed_nodes.append(node)
            subtitle_changes.append(
                EDLSubtitleChange(
                    narrative_node_id=node,
                    subtitle_id=subtitle_id,
                    change_type=change_type,
                    changed_fields=changed_fields,
                    before=before,
                    after=after,
                )
            )

    audio_changes: list[EDLAudioChange] = []
    left_audio, right_audio = _group_audio(left.audio_tracks), _group_audio(right.audio_tracks)
    for key in _ordered_keys(right_audio, left_audio):
        node, audio_id, track_type = key
        before, after = left_audio.get(key), right_audio.get(key)
        if before is None:
            change_type, changed_fields = "added", []
        elif after is None:
            change_type, changed_fields = "removed", []
        elif before.model_dump() != after.model_dump():
            change_type, changed_fields = "modified", _changed_fields(before, after)
        else:
            continue
        if node and node not in node_order:
            node_order.append(node)
        if node and node not in changed_nodes:
            changed_nodes.append(node)
        audio_changes.append(
            EDLAudioChange(
                narrative_node_id=node,
                audio_id=audio_id,
                track_type=track_type,
                change_type=change_type,
                changed_fields=changed_fields,
                before=before,
                after=after,
            )
        )

    return EDLDiffResponse(
        v1=v1,
        v2=v2,
        unchanged_node_ids=[node for node in node_order if node not in changed_nodes],
        changed_node_ids=changed_nodes,
        video_changes=video_changes,
        subtitle_changes=subtitle_changes,
        audio_changes=audio_changes,
        duration_delta_sec=round(
            float(right.total_duration_sec) - float(left.total_duration_sec), 3
        ),
    )


def copy_document(document: EDLDocument) -> EDLDocument:
    """Deep, independent copy so an immutable version can never be mutated in place."""
    return EDLDocument.model_validate(copy.deepcopy(document.model_dump(mode="json")))


__all__ = [
    "BGM_VOLUME",
    "AMBIENT_VOLUME",
    "DEFAULT_FPS",
    "DEFAULT_RESOLUTION",
    "DURATION_EPS",
    "MAX_SUBTITLE_CHARS",
    "MIN_CLIP_SPEED",
    "TIMELINE_EPS",
    "VOICEOVER_VOLUME",
    "ReplanIntent",
    "ReplanOutcome",
    "apply_bgm_track",
    "apply_replan",
    "attach_audio",
    "build_change_summary",
    "build_reason",
    "build_subtitles",
    "choose_replacement",
    "compose_edl",
    "copy_document",
    "diff_edl",
    "duration_factor",
    "has_duplicate_issue",
    "heuristic_intent",
    "parse_resolution",
    "realign_timeline",
    "resolve_intent",
    "split_script",
    "transition_for",
    "validate_edl",
]
