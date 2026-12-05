"""Phase 3: multimodal life-event clustering, segment enrichment and semantic search.

The API owns the database; this module only understands plain records. A caller maps
rows from ``media_catalog`` / ``segments`` / ``media_observations`` onto
:class:`SegmentRecord`, hands them over together with a persisted enrichment cache,
and receives the published contracts (``LifeEventView`` / ``SemanticSearchResult``)
back. That keeps the algorithm testable without a database and lets the SQLite and
PostgreSQL paths share one implementation.

Design rules:

* Segment enrichment is *cached by content hash*. A second run with unchanged input
  calls neither the VLM nor the embedding provider (``enriched=0``, ``calls=0``);
  the cache lives in ``segment_embeddings`` and is passed in as ``cache``.
* Event clustering is deterministic: segments are grouped per source asset and
  scene, then merged while the event type matches and the time gap stays inside the
  requested window. No randomness, no ordering surprises.
* Similarity is plain cosine over the 1024-d L2-normalised vectors produced by
  :mod:`sw_ai.providers`, so a text query and a stored vector are directly
  comparable and the ranking can be asserted in tests.
"""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sw_contracts.creative import (
    EventHit,
    LifeEventView,
    SegmentHit,
    SemanticSearchResult,
)

from .lexicon import (
    EVENT_TYPE_BY_SCENE,
    EVENT_TYPE_LABELS,
    SCENE_PROFILES,
    detect_scene,
    extract_keywords,
)
from .providers import (
    EMBEDDING_DIM,
    EmbeddingProvider,
    ProviderError,
    VLMProvider,
    clamp,
    cosine_similarity,
    l2_normalize,
)

#: Above this many VLM calls a single extraction run stops refining and only embeds.
MAX_ENRICH_PER_RUN = 64

#: Fusion weights: semantics dominate, technical quality only breaks near-ties.
SEGMENT_SEMANTIC_WEIGHT = 0.8
EVENT_SEMANTIC_WEIGHT = 0.7

#: Moods that are visually adjacent; used to keep a cluster's mood coherent.
_MOOD_FALLBACK = "warm"


def quality_from_signals(signals: Mapping[str, Any] | None) -> float:
    """Technical quality (0-100) from the phase-two probe signals.

    Exposure is scored against a 0.55 mid-grey target and sharpness against a
    200-unit Laplacian variance reference. Missing signals fall back to a neutral
    value instead of pretending the clip is perfect.
    """
    data = dict(signals or {})
    brightness = clamp(float(data.get("brightness", 0.55) or 0.0), 0.0, 1.0)
    sharpness = clamp(float(data.get("sharpness", 120.0) or 0.0), 0.0, 1000.0)
    exposure = max(0.0, 1.0 - abs(brightness - 0.55) / 0.45)
    crisp = min(1.0, sharpness / 200.0)
    return round(100.0 * (0.55 * exposure + 0.45 * crisp), 2)


def transcript_text(transcript: Any) -> str:
    """Flatten the stored utterance list (``[{"text": ...}]``) into one string."""
    if isinstance(transcript, str):
        return transcript.strip()
    if isinstance(transcript, Sequence):
        parts = []
        for item in transcript:
            if isinstance(item, Mapping):
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return " ".join(part for part in parts if part).strip()
    return ""


def segment_content_hash(name: str, transcript: str, in_ms: int, out_ms: int) -> str:
    """Stable digest of everything that can change a segment's enrichment."""
    payload = "\x1f".join((str(name), str(transcript), str(int(in_ms)), str(int(out_ms))))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class SegmentRecord:
    """One published segment plus everything the Phase 3-5 pipelines need."""

    segment_id: str
    asset_id: str
    project_id: str
    name: str
    in_ms: int
    out_ms: int
    transcript: str = ""
    signals: dict[str, Any] = field(default_factory=dict)
    frame_ms: int = 0
    captured_at: datetime | None = None
    caption: str = ""
    tags: list[str] = field(default_factory=list)
    mood: str | None = None
    scene: str | None = None
    highlight_score: float = 0.0
    quality_score: float = 60.0
    embedding: list[float] | None = None
    enriched: bool = False
    source_hash: str = ""

    def __post_init__(self) -> None:
        self.in_ms = max(0, int(self.in_ms))
        self.out_ms = max(self.in_ms + 1, int(self.out_ms))
        self.quality_score = round(clamp(self.quality_score, 0.0, 100.0), 2)
        self.highlight_score = round(clamp(self.highlight_score, 0.0, 100.0), 2)
        if not self.source_hash:
            self.source_hash = segment_content_hash(self.name, self.transcript, self.in_ms, self.out_ms)
        if not self.tags:
            self.tags = []

    @property
    def duration_ms(self) -> int:
        return max(0, self.out_ms - self.in_ms)

    def semantic_text(self) -> str:
        """Text used for both the embedding and keyword/similarity fusion."""
        parts = [self.name, self.caption, self.transcript, " ".join(self.tags)]
        return " ".join(part for part in parts if part).strip()

    def sort_key(self) -> tuple:
        stamp = self.captured_at.timestamp() if self.captured_at else 0.0
        return (stamp, str(self.asset_id), self.in_ms, str(self.segment_id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "asset_id": self.asset_id,
            "project_id": self.project_id,
            "name": self.name,
            "in_ms": self.in_ms,
            "out_ms": self.out_ms,
            "caption": self.caption,
            "transcript": self.transcript,
            "tags": list(self.tags),
            "mood": self.mood,
            "scene": self.scene,
            "quality_score": self.quality_score,
            "highlight_score": self.highlight_score,
            "embedding": list(self.embedding or []),
            "source_hash": self.source_hash,
        }


@dataclass(slots=True)
class EnrichmentResult:
    """Counters returned to the API so the extraction receipt is auditable."""

    enriched: int = 0
    skipped: int = 0
    vlm_calls: int = 0
    embedding_calls: int = 0
    provider: str = "mock"
    model: str = "mock-vlm-v1"
    truncated: bool = False


def apply_cache(records: Sequence[SegmentRecord], cache: Mapping[str, Mapping[str, Any]] | None) -> int:
    """Restore persisted enrichment; returns how many records hit the cache."""
    if not cache:
        return 0
    hits = 0
    for record in records:
        row = cache.get(str(record.segment_id))
        if not row:
            continue
        if str(row.get("source_hash") or "") != record.source_hash:
            continue
        record.caption = str(row.get("caption") or "")
        record.scene = row.get("scene")
        record.mood = row.get("mood")
        record.tags = [str(tag) for tag in (row.get("tags") or [])]
        record.highlight_score = float(row.get("highlight_score") or 0.0)
        record.quality_score = float(row.get("quality_score") or record.quality_score)
        vector = row.get("embedding")
        record.embedding = [float(value) for value in vector] if vector else None
        record.enriched = True
        hits += 1
    return hits


def ensure_embeddings(
    records: Sequence[SegmentRecord],
    embedding: EmbeddingProvider,
    *,
    seen: dict[str, list[float]] | None = None,
) -> int:
    """Embed every record that lacks a vector; returns the number of provider calls."""
    calls = 0
    local: dict[str, list[float]] = dict(seen or {})
    for record in records:
        if record.embedding:
            continue
        text = record.semantic_text()
        vector = local.get(text)
        if vector is None:
            vector = embedding.embed_text(text, metadata={"stage": "segment"})
            local[text] = vector
            calls += 1
        record.embedding = vector
    if seen is not None:
        seen.update(local)
    return calls


def _scene_key(analysis_scene: str, text: str) -> str:
    """Map a Chinese scene label or a free transcript onto a fixed scene key."""
    for candidate in (text, analysis_scene):
        scene = detect_scene(candidate)
        if scene is not None:
            return scene
    return "daily"


def _tags_for(text: str, scene: str, *, limit: int = 8) -> list[str]:
    profile = SCENE_PROFILES.get(scene) or SCENE_PROFILES["daily"]
    tags: list[str] = []
    for tag in [*profile.tags, *extract_keywords(text)]:
        if tag and tag not in tags:
            tags.append(tag)
        if len(tags) >= limit:
            break
    return tags


def enrich_segments(
    records: Sequence[SegmentRecord],
    *,
    vlm: VLMProvider,
    embedding: EmbeddingProvider,
    cache: Mapping[str, Mapping[str, Any]] | None = None,
    force: bool = False,
    max_vlm_calls: int = MAX_ENRICH_PER_RUN,
) -> EnrichmentResult:
    """Enrich segments with one VLM reading each, reusing the persisted cache.

    ``force`` ignores the cache (an explicit user request). Otherwise a record whose
    content hash is unchanged makes zero provider calls, which is what makes the
    second extraction cheap and repeatable.
    """
    result = EnrichmentResult(provider=vlm.name, model=vlm.model)
    hits = 0 if force else apply_cache(records, cache)
    result.skipped = hits
    vectors: dict[str, list[float]] = {}
    for record in records:
        if record.enriched and not force:
            continue
        if not record.caption:
            if result.vlm_calls >= max_vlm_calls:
                result.truncated = True
                # Budget exhausted: keep the clip searchable through its own text.
                record.scene = record.scene or (detect_scene(record.semantic_text()) or "daily")
                record.tags = record.tags or _tags_for(record.semantic_text(), record.scene)
                continue
            try:
                analysis = vlm.analyze(
                    [],
                    transcript=record.transcript,
                    hint=f"{record.name} {record.semantic_text()}",
                    metadata={"segment_id": record.segment_id},
                )
            except ProviderError:
                record.scene = detect_scene(record.semantic_text()) or "daily"
                record.tags = record.tags or _tags_for(record.semantic_text(), record.scene)
                continue
            result.vlm_calls += 1
            result.provider, result.model = analysis.provider, analysis.model
            record.caption = analysis.caption
            record.mood = analysis.mood
            record.highlight_score = round(clamp(analysis.highlight_score, 0.0, 100.0), 2)
            record.scene = _scene_key(analysis.scene, record.semantic_text())
            record.tags = _tags_for(record.semantic_text(), record.scene)
        text = record.semantic_text()
        vector = vectors.get(text)
        if vector is None:
            vector = embedding.embed_text(text, metadata={"stage": "segment"})
            vectors[text] = vector
            result.embedding_calls += 1
        record.embedding = vector
        record.enriched = True
        record.quality_score = quality_from_signals(record.signals)
        result.enriched += 1
    return result


@dataclass(slots=True)
class LifeEvent:
    """One clustered life event, either transient or loaded from ``life_events``."""

    event_id: str
    project_id: str
    event_type: str
    title: str
    summary: str
    mood: str | None
    tags: list[str]
    start_time: datetime | None
    end_time: datetime | None
    highlight_score: float
    segment_ids: list[str]
    embedding: list[float] = field(default_factory=list)
    scene: str = "daily"

    def to_view(self) -> LifeEventView:
        return LifeEventView(
            id=UUID(self.event_id),
            project_id=UUID(self.project_id),
            event_type=self.event_type,
            title=self.title,
            summary=self.summary,
            mood=self.mood,
            tags=list(self.tags),
            start_time=self.start_time,
            end_time=self.end_time,
            highlight_score=round(clamp(self.highlight_score, 0.0, 100.0), 2),
            segment_ids=list(self.segment_ids),
        )

    def semantic_text(self) -> str:
        return " ".join(
            part for part in (self.title, self.summary, EVENT_TYPE_LABELS.get(self.event_type, ""), *self.tags)
            if part
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.event_id,
            "project_id": self.project_id,
            "event_type": self.event_type,
            "title": self.title,
            "summary": self.summary,
            "mood": self.mood,
            "tags": list(self.tags),
            "start_time": self.start_time,
            "end_time": self.end_time,
            "highlight_score": round(clamp(self.highlight_score, 0.0, 100.0), 2),
            "segment_ids": list(self.segment_ids),
            "embedding": list(self.embedding),
        }


@dataclass(slots=True)
class _Group:
    """Segments of one asset that share an event type (the clustering atom)."""

    asset_id: str
    event_type: str
    records: list[SegmentRecord]

    def start_time(self) -> datetime | None:
        stamps = [record.captured_at for record in self.records if record.captured_at]
        if not stamps:
            return None
        first = min(stamps)
        offset = min(record.in_ms for record in self.records)
        return first + timedelta(milliseconds=offset)

    def end_time(self) -> datetime | None:
        stamps = [record.captured_at for record in self.records if record.captured_at]
        if not stamps:
            return None
        last = max(stamps)
        offset = max(record.out_ms for record in self.records)
        return last + timedelta(milliseconds=offset)


def _event_type_for(record: SegmentRecord) -> str:
    scene = record.scene or detect_scene(record.semantic_text()) or "daily"
    return EVENT_TYPE_BY_SCENE.get(scene, "daily_vlog")


def group_segments(records: Sequence[SegmentRecord]) -> list[_Group]:
    """Group per (asset, event type) in a deterministic order."""
    buckets: OrderedDict[tuple[str, str], list[SegmentRecord]] = OrderedDict()
    for record in sorted(records, key=lambda item: item.sort_key()):
        buckets.setdefault((record.asset_id, _event_type_for(record)), []).append(record)
    groups = []
    for (asset_id, event_type), rows in buckets.items():
        groups.append(_Group(asset_id=asset_id, event_type=event_type, records=rows))
    return groups


def _merge_groups(groups: Sequence[_Group], window_hours: float) -> list[list[_Group]]:
    """Merge scene-adjacent groups of the same event type inside the time window."""
    window = timedelta(hours=max(0.0, float(window_hours)))
    ordered = sorted(
        groups,
        key=lambda group: (group.start_time() or datetime.min, group.asset_id, group.records[0].in_ms),
    )
    clusters: list[list[_Group]] = []
    for group in ordered:
        if not clusters:
            clusters.append([group])
            continue
        current = clusters[-1]
        head = current[-1]
        same_type = head.event_type == group.event_type
        left, right = head.end_time(), group.start_time()
        adjacent = left is None or right is None or (right - left) <= window
        if same_type and adjacent:
            current.append(group)
        else:
            clusters.append([group])
    return clusters


def build_event_clusters(
    records: Sequence[SegmentRecord],
    *,
    project_id: UUID,
    window_hours: float = 2.0,
    embedding: EmbeddingProvider | None = None,
) -> tuple[list[LifeEvent], int]:
    """Cluster segments into life events; returns ``(events, raw_group_count)``."""
    groups = group_segments(records)
    clusters = _merge_groups(groups, window_hours)
    events: list[LifeEvent] = []
    for cluster in clusters:
        members = [record for group in cluster for record in group.records]
        if not members:
            continue
        scene = _dominant_scene(members)
        profile = SCENE_PROFILES.get(scene) or SCENE_PROFILES["daily"]
        event_type = EVENT_TYPE_BY_SCENE.get(scene, cluster[0].event_type)
        moods = [record.mood for record in members if record.mood]
        mood = max(moods, key=moods.count) if moods else profile.mood
        highlights = [record.highlight_score or profile.highlight_score for record in members]
        qualities = [record.quality_score for record in members]
        tags: list[str] = []
        for record in members:
            for tag in record.tags or list(profile.tags):
                if tag not in tags:
                    tags.append(tag)
        tags = _ensure_type_tag(tags[:8], event_type)
        start = min((group.start_time() for group in cluster if group.start_time()), default=None)
        end = max((group.end_time() for group in cluster if group.end_time()), default=None)
        vector = _mean_vector([record.embedding for record in members])
        if vector is None and embedding is not None:
            vector = embedding.embed_text(
                f"{profile.title} {profile.summary} {' '.join(tags)}", metadata={"stage": "event"}
            )
        events.append(
            LifeEvent(
                event_id=str(uuid4()),
                project_id=str(project_id),
                event_type=event_type,
                title=profile.title,
                summary=profile.summary,
                mood=mood,
                tags=tags,
                start_time=start,
                end_time=end,
                highlight_score=round(clamp(0.65 * max(highlights) + 0.35 * (sum(qualities) / len(qualities)),
                                            0.0, 100.0), 2),
                segment_ids=[record.segment_id for record in sorted(members, key=lambda item: item.sort_key())],
                embedding=vector or [],
                scene=scene,
            )
        )
    events.sort(key=lambda event: (-event.highlight_score, event.event_type, str(event.event_id)))
    return events, len(groups)


def _ensure_type_tag(tags: list[str], event_type: str) -> list[str]:
    label = EVENT_TYPE_LABELS.get(event_type)
    if label and label not in tags and len(tags) < 8:
        return [*tags, label]
    return tags


def _dominant_scene(records: Sequence[SegmentRecord]) -> str:
    weight: dict[str, float] = {}
    for record in records:
        scene = record.scene or detect_scene(record.semantic_text()) or "daily"
        weight[scene] = weight.get(scene, 0.0) + max(1.0, record.duration_ms / 1000.0)
    return max(sorted(weight), key=lambda key: weight[key])


def _mean_vector(vectors: Sequence[Sequence[float] | None]) -> list[float] | None:
    usable = [list(vector) for vector in vectors if vector]
    if not usable:
        return None
    size = min(len(vector) for vector in usable)
    mean = [sum(vector[index] for vector in usable) / len(usable) for index in range(size)]
    return l2_normalize(mean, dim=EMBEDDING_DIM)


def _fuse(similarity: float, quality: float, *, semantic_weight: float) -> float:
    value = semantic_weight * max(0.0, similarity) + (1.0 - semantic_weight) * clamp(quality, 0.0, 1.0)
    return round(clamp(value, 0.0, 1.0), 6)


def semantic_search(
    query: str,
    *,
    embedding: EmbeddingProvider,
    segments: Sequence[SegmentRecord] = (),
    events: Sequence[LifeEvent] = (),
    target: str = "all",
    top_k: int = 10,
    event_type: str | None = None,
    mood: str | None = None,
) -> SemanticSearchResult:
    """Rank segments and events by natural-language cosine similarity.

    ``fusion_score`` mixes semantics with quality/highlight so two clips that are
    equally on-topic are still ordered by how usable they are, while the raw
    ``similarity_score`` stays available for explanations.
    """
    started = time.perf_counter()
    query = str(query or "").strip()
    if not query:
        raise ProviderError("search query must not be blank")
    vector = embedding.embed_query(query, metadata={"stage": "search"})
    limit = max(1, int(top_k))

    segment_hits: list[SegmentHit] = []
    if target in {"all", "segments"}:
        for record in segments:
            if not record.embedding:
                continue
            similarity = cosine_similarity(vector, record.embedding)
            fusion = _fuse(similarity, record.quality_score / 100.0, semantic_weight=SEGMENT_SEMANTIC_WEIGHT)
            segment_hits.append(
                SegmentHit(
                    segment_id=UUID(record.segment_id),
                    asset_id=UUID(record.asset_id),
                    name=record.name,
                    in_ms=record.in_ms,
                    out_ms=record.out_ms,
                    caption=record.caption,
                    transcript=record.transcript,
                    tags=list(record.tags),
                    quality_score=record.quality_score,
                    similarity_score=round(clamp(max(0.0, similarity), 0.0, 1.0), 6),
                    fusion_score=fusion,
                )
            )
        segment_hits.sort(key=lambda hit: (-hit.fusion_score, -hit.similarity_score, hit.name, hit.in_ms,
                                           str(hit.segment_id)))
        segment_hits = segment_hits[:limit]

    event_hits: list[EventHit] = []
    if target in {"all", "events"}:
        for event in events:
            if event_type and event.event_type != event_type:
                continue
            if mood and event.mood != mood:
                continue
            event_vector = event.embedding or embedding.embed_text(
                event.semantic_text(), metadata={"stage": "event"}
            )
            similarity = cosine_similarity(vector, event_vector)
            fusion = _fuse(similarity, event.highlight_score / 100.0, semantic_weight=EVENT_SEMANTIC_WEIGHT)
            event_hits.append(
                EventHit(
                    event_id=UUID(event.event_id),
                    event_type=event.event_type,
                    title=event.title,
                    summary=event.summary,
                    mood=event.mood,
                    highlight_score=round(clamp(event.highlight_score, 0.0, 100.0), 2),
                    segment_ids=list(event.segment_ids),
                    similarity_score=round(clamp(max(0.0, similarity), 0.0, 1.0), 6),
                    fusion_score=fusion,
                )
            )
        event_hits.sort(key=lambda hit: (-hit.fusion_score, -hit.similarity_score, hit.title, str(hit.event_id)))
        event_hits = event_hits[:limit]

    return SemanticSearchResult(
        query=query,
        target=target if target in {"all", "segments", "events"} else "all",
        dialect=f"{embedding.name}:{int(embedding.dim)}d",
        segments=segment_hits,
        events=event_hits,
        took_ms=round(max(0.0, (time.perf_counter() - started) * 1000.0), 2),
    )


def event_text_similarity(left: Sequence[float] | None, right: Sequence[float] | None) -> float:
    """Small helper kept public for diagnostics and tests."""
    return round(max(-1.0, min(1.0, cosine_similarity(left, right))), 6)


def rank_score(similarity: float, highlight: float) -> float:
    """Exposed fusion for callers that need the same ordering offline."""
    return _fuse(similarity, highlight, semantic_weight=EVENT_SEMANTIC_WEIGHT)


__all__ = [
    "EnrichmentResult",
    "LifeEvent",
    "MAX_ENRICH_PER_RUN",
    "SegmentRecord",
    "apply_cache",
    "build_event_clusters",
    "ensure_embeddings",
    "enrich_segments",
    "event_text_similarity",
    "group_segments",
    "quality_from_signals",
    "rank_score",
    "segment_content_hash",
    "semantic_search",
    "transcript_text",
]
