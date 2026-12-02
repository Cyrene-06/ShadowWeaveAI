"""Deterministic Chinese scene/event vocabulary shared by the Phase 3-5 pipelines.

``MOCK_AI=true`` must still produce stable, reviewable results. Instead of random
noise, every mock provider maps a prompt (or a frame digest) onto one of the scene
profiles below, so the same input always yields the same event type, caption and
highlight score. The same vocabulary normalises real model output, which keeps the
cloud and mock paths on one enum set.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

LIFE_EVENT_TYPES: tuple[str, ...] = (
    "travel_departure",
    "beach_trip",
    "friends_gathering",
    "campus_sports",
    "graduation",
    "daily_vlog",
)

EVENT_TYPE_LABELS: dict[str, str] = {
    "travel_departure": "旅行出发",
    "beach_trip": "海边出游",
    "friends_gathering": "朋友聚会",
    "campus_sports": "校园运动",
    "graduation": "毕业时刻",
    "daily_vlog": "日常记录",
}

#: Scene key -> keywords. Order is priority (beach before the generic "朋友").
SCENE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "beach": ("海边", "海滩", "沙滩", "大海", "海浪", "浪花", "看海", "sea", "beach", "ocean"),
    "library": ("图书馆", "自习", "看书", "读书", "书架", "复习", "考研", "安静", "library"),
    "graduation": ("毕业", "学士服", "毕业照", "抛帽", "答辩", "拨穗", "graduation"),
    "campus_sports": ("操场", "球场", "篮球", "足球", "跑步", "运动", "跑道", "体育馆", "比赛", "sports"),
    "travel": ("旅行", "出发", "车站", "机场", "高铁", "火车", "行李", "旅途", "登机", "自驾", "travel"),
    "party": ("聚会", "聚餐", "朋友", "举杯", "生日", "火锅", "唱歌", "烧烤", "party", "friends"),
    "daily": ("日常", "vlog", "早餐", "通勤", "散步", "房间", "阳台", "宠物", "猫", "daily"),
}

EVENT_TYPE_BY_SCENE: dict[str, str] = {
    "beach": "beach_trip",
    "library": "daily_vlog",
    "graduation": "graduation",
    "campus_sports": "campus_sports",
    "travel": "travel_departure",
    "party": "friends_gathering",
    "daily": "daily_vlog",
}

SCENE_ORDER: tuple[str, ...] = (
    "beach",
    "library",
    "campus_sports",
    "graduation",
    "travel",
    "party",
    "daily",
)

#: Camera-movement labels shared by the shooting, narrative and API layers.
MOVEMENT_LABELS: dict[str, str] = {
    "push_in": "缓慢推近",
    "pull_out": "缓慢拉远",
    "pan": "横向摇移",
    "follow": "跟拍主体",
    "static": "固定机位",
    "tilt": "上下摇移",
}

#: Default shot size and movement per narrative stage.
SHOT_LABELS: dict[str, tuple[str, str]] = {
    "开场": ("远景", "static"),
    "发展": ("中景", "pan"),
    "转折": ("近景", "follow"),
    "高潮": ("特写", "push_in"),
    "收尾": ("空镜", "pull_out"),
}

STAGE_MOODS: dict[str, str] = {
    "开场": "cinematic",
    "发展": "upbeat",
    "转折": "warm",
    "高潮": "emotional",
    "收尾": "nostalgic",
}


@dataclass(frozen=True, slots=True)
class SceneProfile:
    scene: str
    caption: str
    people_count: int
    actions: tuple[str, ...]
    mood: str
    camera_movement: str
    highlight_score: float
    title: str
    summary: str
    tags: tuple[str, ...]


SCENE_PROFILES: dict[str, SceneProfile] = {
    "beach": SceneProfile(
        scene="海边沙滩",
        caption="傍晚的海边，朋友们光脚在沙滩上奔跑追逐，浪花一遍遍漫过脚背，镜头缓慢横移。",
        people_count=4,
        actions=("奔跑", "欢笑", "踏浪"),
        mood="upbeat",
        camera_movement="pan",
        highlight_score=92.0,
        title="海边与朋友的夏日聚会",
        summary="朋友们在海边沙滩奔跑踏浪、对着镜头大笑，海浪声与笑声交织，适合作为成片的高光开场。",
        tags=("海边", "朋友", "聚会", "夏天", "高光"),
    ),
    "library": SceneProfile(
        scene="图书馆",
        caption="安静的图书馆自习区，桌面摊着笔记与台灯，人物低头翻书，固定机位。",
        people_count=1,
        actions=("翻书", "写字"),
        mood="calm",
        camera_movement="static",
        highlight_score=58.0,
        title="图书馆里的安静自习",
        summary="图书馆自习的日常片段，光线柔和、环境安静，适合作为叙事中的过渡与铺垫。",
        tags=("图书馆", "自习", "安静", "日常"),
    ),
    "campus_sports": SceneProfile(
        scene="校园操场",
        caption="校园操场上有人在跑步、投篮，夕阳把跑道照成暖橙色，镜头跟随人物移动。",
        people_count=5,
        actions=("跑步", "投篮", "击掌"),
        mood="upbeat",
        camera_movement="follow",
        highlight_score=85.0,
        title="校园操场上的运动时光",
        summary="校园运动片段，跑道与球场交替出现，人物奔跑、投篮并相互击掌，适合搭配高能量 BGM。",
        tags=("校园", "运动", "操场", "青春"),
    ),
    "graduation": SceneProfile(
        scene="毕业典礼",
        caption="毕业典礼现场，身穿学士服的同学排成两排合影，随后把学士帽高高抛起。",
        people_count=8,
        actions=("合影", "抛帽", "拥抱"),
        mood="emotional",
        camera_movement="push_in",
        highlight_score=95.0,
        title="毕业典礼上的抛帽瞬间",
        summary="毕业典礼的仪式感片段：合影、拥抱与抛帽，情绪浓烈，是整支毕业纪念短片的情绪高点。",
        tags=("毕业", "学士服", "抛帽", "合影"),
    ),
    "travel": SceneProfile(
        scene="旅途车站",
        caption="清晨的车站大厅，行李箱轮子在地面滚动，人物回头挥手，镜头从背后跟随。",
        people_count=2,
        actions=("拉行李", "回头挥手", "检票"),
        mood="cinematic",
        camera_movement="follow",
        highlight_score=80.0,
        title="旅行出发的清晨车站",
        summary="旅行出发片段：清晨的车站、滚动的行李箱与回头挥手，适合作为叙事开篇。",
        tags=("旅行", "出发", "车站", "清晨"),
    ),
    "party": SceneProfile(
        scene="朋友聚会",
        caption="室内暖光下的朋友聚会，桌上摆满食物，大家举杯相碰，镜头在人群中穿行。",
        people_count=6,
        actions=("举杯", "大笑", "夹菜"),
        mood="warm",
        camera_movement="follow",
        highlight_score=88.0,
        title="朋友聚会上的举杯时刻",
        summary="朋友聚会的热闹片段，暖光、食物与举杯的大笑，适合交代人物关系与情绪温度。",
        tags=("朋友", "聚会", "举杯", "暖光"),
    ),
    "daily": SceneProfile(
        scene="日常生活",
        caption="日常生活的居家片段，窗边光线柔和，人物在桌边整理物品，固定机位。",
        people_count=1,
        actions=("整理物品", "发呆"),
        mood="nostalgic",
        camera_movement="static",
        highlight_score=62.0,
        title="居家日常的安静片段",
        summary="居家的日常记录，窗边柔光与缓慢的动作构成平静的生活质感，可作为叙事留白。",
        tags=("日常", "居家", "生活"),
    ),
}

_KEYWORD_POOL: tuple[str, ...] = tuple(
    sorted(
        {
            keyword
            for keywords in SCENE_KEYWORDS.values()
            for keyword in keywords
            if not keyword.isascii()
        }
        | {"毕业", "旅行", "运动", "聚会", "自习", "朋友", "家人", "校园", "合影", "欢笑"},
        key=lambda item: (-len(item), item),
    )
)


def detect_scene(text: str | None) -> str | None:
    """Return the first scene key hit by priority, or ``None``."""
    if not text:
        return None
    lowered = str(text).lower()
    for scene, keywords in SCENE_KEYWORDS.items():
        for keyword in keywords:
            if keyword in lowered:
                return scene
    return None


def deterministic_scene(seed: bytes | None, *, fallback: str = "daily") -> str:
    """Byte-hash rotation so identical frames always map to the same scene."""
    if not seed:
        return fallback
    digest = hashlib.blake2b(seed, digest_size=8).digest()
    return SCENE_ORDER[int.from_bytes(digest, "big") % len(SCENE_ORDER)]


def extract_keywords(text: str | None, *, limit: int = 6) -> list[str]:
    """Extract dictionary keywords (used for mock tags and event tags)."""
    if not text:
        return []
    lowered = str(text).lower()
    matched: list[str] = []
    for keyword in _KEYWORD_POOL:
        if keyword in lowered and keyword not in matched:
            matched.append(keyword)
        if len(matched) >= limit:
            break
    return matched


def normalize_event_type(value: str | None, *, text: str | None = None) -> str:
    """Normalise a model/LLM event type onto the fixed enum, inferring from text."""
    raw = (value or "").strip().lower()
    if raw in LIFE_EVENT_TYPES:
        return raw
    for event_type, label in EVENT_TYPE_LABELS.items():
        if raw and (raw == label or label in raw):
            return event_type
    scene = detect_scene(text)
    if scene is not None:
        return EVENT_TYPE_BY_SCENE.get(scene, "daily_vlog")
    return "daily_vlog"


__all__ = [
    "EVENT_TYPE_BY_SCENE",
    "EVENT_TYPE_LABELS",
    "LIFE_EVENT_TYPES",
    "MOVEMENT_LABELS",
    "SCENE_KEYWORDS",
    "SCENE_ORDER",
    "SCENE_PROFILES",
    "SHOT_LABELS",
    "STAGE_MOODS",
    "SceneProfile",
    "detect_scene",
    "deterministic_scene",
    "extract_keywords",
    "normalize_event_type",
]
