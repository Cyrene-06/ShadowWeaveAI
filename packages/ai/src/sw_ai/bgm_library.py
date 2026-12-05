"""Phase 6 preset royalty-free BGM library: seeds, scoring and recommendation.

Six standard moods line up with ``projects.intent_json.mood_arc`` and the EDL
``AudioTrackItem.track_mood`` semantics:

===========  ==========================================
mood         典型场景
===========  ==========================================
warm         日常温暖、亲子、治愈
nostalgic    回忆、毕业、旧时光
upbeat       旅行、运动、欢快剪辑
cinematic    史诗、风景大片、转场
calm         冥想、慢节奏、留白
emotional    离别、成长、情绪高潮
===========  ==========================================

Design rules:

* **Zero external assets**: the seeds are placeholder *paths* plus metadata. A
  deployment drops real royalty-free audio at those keys; the renderer skips a
  missing file instead of failing the whole film, and the seeds still make the
  library queryable and recommendable offline.
* **Deterministic ids**: an id is derived from the storage path with ``uuid5`` so
  re-seeding is idempotent and tests can assert exact ids.
* **Explainable ranking**: mood is the hard filter (when the library has that
  mood), energy is a soft preference and style only breaks ties.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid5

from sw_contracts.director import BGM_ENERGY_LEVELS, BGM_MOODS

#: Namespace for deterministic seed ids (stable across processes and machines).
BGM_NAMESPACE = UUID("2b1d0d1a-6f1c-5d3c-9a6e-4c0f7a2b7e10")

MOOD_LABELS: dict[str, str] = {
    "warm": "温暖",
    "nostalgic": "怀旧",
    "upbeat": "欢快",
    "cinematic": "电影感",
    "calm": "平静",
    "emotional": "动情",
}

ENERGY_LEVELS: tuple[str, ...] = BGM_ENERGY_LEVELS
STANDARD_MOODS: tuple[str, ...] = BGM_MOODS

#: Scoring weights. Scores only order candidates; they are not a quality claim.
MOOD_SCORE = 60.0
STYLE_SCORE = 25.0
STYLE_PARTIAL_SCORE = 12.0
ENERGY_EXACT_SCORE = 30.0
ENERGY_NEIGHBOR_SCORE = 12.0

#: Pacing -> BGM energy, so a fast cut never gets a lullaby.
PACING_ENERGY: dict[str, str] = {"slow": "low", "medium": "medium", "fast": "high"}

_LICENSE = "CC0 占位音轨（项目内合成），可自由商用，无需署名"

#: Two seeds per standard mood so a recommendation has a real runner-up.
_SEEDS: tuple[tuple[str, str, tuple[str, ...], str, int, float], ...] = (
    ("暖光客厅", "warm", ("piano", "acoustic"), "medium", 92, 90.0),
    ("午后窗边", "warm", ("guitar", "lofi"), "low", 76, 120.0),
    ("旧胶片", "nostalgic", ("piano", "tape"), "low", 70, 100.0),
    ("毕业那年", "nostalgic", ("strings", "piano"), "medium", 84, 110.0),
    ("出发上路", "upbeat", ("pop", "drums"), "high", 128, 95.0),
    ("夏日奔跑", "upbeat", ("edm", "synth"), "high", 140, 85.0),
    ("山海史诗", "cinematic", ("orchestral", "strings"), "high", 100, 130.0),
    ("远景晨雾", "cinematic", ("ambient", "orchestral"), "medium", 88, 120.0),
    ("静默湖面", "calm", ("ambient", "pad"), "low", 60, 150.0),
    ("呼吸", "calm", ("piano", "ambient"), "low", 64, 140.0),
    ("告别时刻", "emotional", ("strings", "piano"), "medium", 78, 115.0),
    ("泪光", "emotional", ("cello", "piano"), "low", 72, 105.0),
)


def seed_rows() -> list[dict[str, Any]]:
    """Row values for the six-mood placeholder library (idempotent ids)."""
    rows: list[dict[str, Any]] = []
    for index, (title, mood, styles, energy, tempo, duration) in enumerate(_SEEDS, start=1):
        # The storage path is index-based (never hashed) so the deterministic id is
        # stable across processes, machines and repeated seeding.
        storage_path = f"bgm/{mood}/{index:02d}-{mood}.wav"
        rows.append({
            "id": str(uuid5(BGM_NAMESPACE, storage_path)),
            "title": title,
            "mood_tags": [mood],
            "style_tags": list(styles),
            "energy_level": energy,
            "tempo_bpm": tempo,
            "duration_sec": float(duration),
            "storage_path": storage_path,
            "license_note": _LICENSE,
            "is_active": True,
        })
    return rows


def seed_ids() -> dict[str, str]:
    """``mood -> track id`` of the first seed for that mood (test/diagnostic helper)."""
    result: dict[str, str] = {}
    for row in seed_rows():
        result.setdefault(str(row["mood_tags"][0]), str(row["id"]))
    return result


def normalize_tags(value: str | Iterable[str] | None) -> list[str]:
    """Fold ``"warm, nostalgic"`` / ``["Warm"]`` into a lowercase deduplicated list."""
    if value is None:
        return []
    raw = value.replace("，", ",").split(",") if isinstance(value, str) else list(value)
    tags: list[str] = []
    for item in raw:
        tag = str(item).strip().lower()
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def energy_index(level: str | None) -> int | None:
    if level is None:
        return None
    try:
        return ENERGY_LEVELS.index(str(level).strip().lower())
    except ValueError:
        return None


def track_tags(track: Mapping[str, Any], field_name: str) -> list[str]:
    """Read a JSON tag column tolerantly (legacy rows may hold a plain string)."""
    raw = track.get(field_name) or []
    if isinstance(raw, str):
        return normalize_tags(raw)
    return [str(item).strip().lower() for item in raw if str(item).strip()]


def track_moods(track: Mapping[str, Any]) -> list[str]:
    """Standard moods of a track (custom tags such as ``low`` are ignored)."""
    return [tag for tag in track_tags(track, "mood_tags") if tag in STANDARD_MOODS]


def default_energy_for_pacing(pacing: str | None) -> str:
    return PACING_ENERGY.get(str(pacing or "medium").strip().lower(), "medium")


@dataclass(slots=True)
class BgmMatch:
    """One recommendation with its explainable score."""

    track: dict[str, Any]
    score: float
    matched: list[str] = field(default_factory=list)


def score_track(
    track: Mapping[str, Any],
    *,
    mood: str | None = None,
    style: str | None = None,
    energy_level: str | None = None,
) -> BgmMatch:
    """Score one track: mood +60, exact energy +30 (neighbour +12), style +25/+12."""
    row = dict(track)
    score = 0.0
    matched: list[str] = []

    mood_key = (mood or "").strip().lower()
    if mood_key and mood_key in track_tags(row, "mood_tags"):
        score += MOOD_SCORE
        matched.append("mood")

    style_key = (style or "").strip().lower()
    if style_key:
        styles = track_tags(row, "style_tags")
        if style_key in styles:
            score += STYLE_SCORE
            matched.append("style")
        elif any(style_key in item or item in style_key for item in styles):
            score += STYLE_PARTIAL_SCORE
            matched.append("style_partial")
        elif style_key in str(row.get("title") or "").lower():
            score += STYLE_PARTIAL_SCORE
            matched.append("title")

    wanted = energy_index(energy_level)
    actual = energy_index(row.get("energy_level"))
    if wanted is not None and actual is not None:
        delta = abs(wanted - actual)
        if delta == 0:
            score += ENERGY_EXACT_SCORE
            matched.append("energy")
        elif delta == 1:
            score += ENERGY_NEIGHBOR_SCORE

    return BgmMatch(track=row, score=round(score, 2), matched=matched)


def filter_tracks(
    tracks: Sequence[Mapping[str, Any]],
    *,
    mood: str | None = None,
    style: str | None = None,
    energy_level: str | None = None,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    """Filter by mood / style / energy; the JSON tags are matched in Python."""
    mood_key = (mood or "").strip().lower()
    style_key = (style or "").strip().lower()
    energy = (energy_level or "").strip().lower()
    selected: list[dict[str, Any]] = []
    for item in tracks:
        row = dict(item)
        if active_only and not bool(row.get("is_active", True)):
            continue
        if mood_key and mood_key not in track_tags(row, "mood_tags"):
            continue
        if style_key and not any(
            style_key == tag or style_key in tag or tag in style_key
            for tag in track_tags(row, "style_tags")
        ):
            continue
        if energy and str(row.get("energy_level") or "").strip().lower() != energy:
            continue
        selected.append(row)
    return selected


def recommend(
    tracks: Sequence[Mapping[str, Any]],
    *,
    mood: str | None = None,
    style: str | None = None,
    energy_level: str | None = None,
    limit: int = 3,
) -> list[BgmMatch]:
    """Rank candidates; mood is a hard filter whenever the library can honour it."""
    mood_key = (mood or "").strip().lower()
    pool = filter_tracks(tracks, active_only=True)
    # Mood-first: a warm scene must never be scored up with an unrelated sad track
    # just because the tempo matched. Degrade to energy/style only when empty.
    if mood_key:
        with_mood = [row for row in pool if mood_key in track_tags(row, "mood_tags")]
        if with_mood:
            pool = with_mood
    ranked = [
        score_track(row, mood=mood_key, style=style, energy_level=energy_level) for row in pool
    ]
    if mood_key or style or energy_level:
        ranked = [item for item in ranked if item.score > 0]
    ranked.sort(key=lambda item: (-item.score, str(item.track.get("title") or "")))
    return ranked[: max(1, int(limit))]


__all__ = [
    "BGM_NAMESPACE",
    "BgmMatch",
    "ENERGY_LEVELS",
    "MOOD_LABELS",
    "PACING_ENERGY",
    "STANDARD_MOODS",
    "default_energy_for_pacing",
    "energy_index",
    "filter_tracks",
    "normalize_tags",
    "recommend",
    "score_track",
    "seed_ids",
    "seed_rows",
    "track_moods",
    "track_tags",
]
