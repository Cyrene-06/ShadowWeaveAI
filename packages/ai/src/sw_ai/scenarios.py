"""Phase 7 five-scenario profiles and deterministic offline benchmark case builders.

Covers all five target scenarios defined in ``docs/requirements.md``:
``campus``, ``travel``, ``family_friends``, ``vlog``, ``organization``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid5

from sw_contracts.director import AudioTrackItem, EDLDocument, SubtitleTrackItem, VideoTrackItem

ScenarioKey = Literal["campus", "travel", "family_friends", "vlog", "organization"]

SCENARIO_NS = UUID("8f9de0c3-432b-4769-8586-45a28c5c2614")


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    key: ScenarioKey
    label: str
    default_mood: str
    default_pacing: Literal["slow", "medium", "fast"]
    target_duration_sec: int
    prompt_template: str
    required_nodes: tuple[tuple[str, str, str], ...]  # (node_key, title, requirement)
    typical_ended_event_node: str


FIVE_SCENARIOS: dict[ScenarioKey, ScenarioSpec] = {
    "campus": ScenarioSpec(
        key="campus",
        label="校园生活",
        default_mood="nostalgic",
        default_pacing="medium",
        target_duration_sec=60,
        prompt_template="剪辑一段校园毕业季回忆短片，60秒，保留同学采访与收尾合影。",
        required_nodes=(
            ("N1", "校园开场空镜", "campus_opening"),
            ("N2", "同学采访与互动", "campus_interview"),
            ("N3", "毕业合影与告别", "campus_closing"),
        ),
        typical_ended_event_node="N3",
    ),
    "travel": ScenarioSpec(
        key="travel",
        label="旅行记录",
        default_mood="cinematic",
        default_pacing="medium",
        target_duration_sec=90,
        prompt_template="制作一段海边旅行纪实短片，90秒，突出出发、沿途风景与日落收尾。",
        required_nodes=(
            ("N1", "车站出发启程", "travel_departure"),
            ("N2", "海边风景漫游", "travel_scenery"),
            ("N3", "日落海风收尾", "travel_sunset"),
        ),
        typical_ended_event_node="N1",
    ),
    "family_friends": ScenarioSpec(
        key="family_friends",
        label="家庭与朋友记录",
        default_mood="warm",
        default_pacing="slow",
        target_duration_sec=60,
        prompt_template="整理一段家庭朋友聚会温暖记录，60秒，保留举杯祝福和欢笑特写。",
        required_nodes=(
            ("N1", "聚会准备与入场", "gathering_intro"),
            ("N2", "餐桌举杯与欢笑", "gathering_toast"),
            ("N3", "分别拥抱收尾", "gathering_goodbye"),
        ),
        typical_ended_event_node="N2",
    ),
    "vlog": ScenarioSpec(
        key="vlog",
        label="个人 Vlog",
        default_mood="upbeat",
        default_pacing="fast",
        target_duration_sec=45,
        prompt_template="做一个节奏轻快的日常个人 Vlog，45秒，包含早起打卡、工作片段和晚间总结。",
        required_nodes=(
            ("N1", "清晨打卡开场", "vlog_morning"),
            ("N2", "日常专注过程", "vlog_work"),
            ("N3", "晚间回顾总结", "vlog_outro"),
        ),
        typical_ended_event_node="N1",
    ),
    "organization": ScenarioSpec(
        key="organization",
        label="小型组织宣传",
        default_mood="cinematic",
        default_pacing="medium",
        target_duration_sec=90,
        prompt_template="制作小型社团活动宣传片，90秒，展示活动亮点、成员发言与招新口号。",
        required_nodes=(
            ("N1", "组织亮点开场", "org_intro"),
            ("N2", "核心成员发言", "org_speech"),
            ("N3", "活动成果与口号", "org_cta"),
        ),
        typical_ended_event_node="N2",
    ),
}


def build_scenario_fixture(scenario: ScenarioKey) -> dict[str, object]:
    """Build deterministic synthetic EDL, segment pool and lock fixtures for one scenario."""
    spec = FIVE_SCENARIOS[scenario]
    segments = []
    video_tracks = []
    subtitle_tracks = []
    cursor = 0.0

    for idx, (node_id, title, req_key) in enumerate(spec.required_nodes):
        sid = str(uuid5(SCENARIO_NS, f"{scenario}:seg:{node_id}"))
        aid = str(uuid5(SCENARIO_NS, f"{scenario}:asset:{node_id}"))
        dur = 4.0
        segments.append(
            {
                "id": sid,
                "asset_id": aid,
                "start_sec": 0.0,
                "end_sec": dur,
                "caption": f"{spec.label} {title} {req_key}",
                "transcript": f"{title} 现场记录",
                "quality_score": 82.0,
                "requirement_key": req_key,
            }
        )
        video_tracks.append(
            VideoTrackItem(
                clip_id=f"{scenario}-c{idx + 1}",
                narrative_node_id=node_id,
                segment_id=sid,
                asset_id=aid,
                source_in=0.0,
                source_out=dur,
                timeline_in=cursor,
                timeline_out=cursor + dur,
                speed=1.0,
                transition_in="fade" if idx == 0 else "cut",
                reason=f"{spec.label}：{title}",
            )
        )
        subtitle_tracks.append(
            SubtitleTrackItem(
                id=f"{scenario}-sub{idx + 1}",
                narrative_node_id=node_id,
                text=title,
                start_sec=cursor,
                end_sec=cursor + dur - 0.5,
            )
        )
        cursor += dur

    # Add one unused spare cinematic segment for local opening replacement tests.
    spare_sid = str(uuid5(SCENARIO_NS, f"{scenario}:seg:spare"))
    spare_aid = str(uuid5(SCENARIO_NS, f"{scenario}:asset:spare"))
    segments.append(
        {
            "id": spare_sid,
            "asset_id": spare_aid,
            "start_sec": 0.0,
            "end_sec": 4.0,
            "caption": f"{spec.label} 电影感逆光光影大片开场备选",
            "transcript": "开场环境备选镜头",
            "quality_score": 94.0,
            "requirement_key": spec.required_nodes[0][2],
        }
    )

    edl = EDLDocument(
        total_duration_sec=cursor,
        resolution="1280x720",
        fps=30,
        video_tracks=video_tracks,
        subtitle_tracks=subtitle_tracks,
        audio_tracks=[
            AudioTrackItem(
                id=f"{scenario}-vo1",
                track_type="voiceover",
                narrative_node_id="N2",
                start_sec=4.0,
                end_sec=8.0,
                volume=1.0,
                audio_key=f"vo/{scenario}.wav",
            ),
            AudioTrackItem(
                id=f"{scenario}-bgm1",
                track_type="bgm",
                narrative_node_id=None,
                start_sec=0.0,
                end_sec=cursor,
                volume=0.3,
                audio_key=f"bgm/{spec.default_mood}.mp3",
            ),
        ],
    )
    return {
        "scenario": scenario,
        "spec": spec,
        "edl": edl,
        "segments": segments,
        "locked_node_ids": ["N2", "N3"],
        "spare_segment_id": spare_sid,
    }
