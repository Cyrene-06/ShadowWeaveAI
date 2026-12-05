"""Phase 2 EvidenceResolver: grounded segment retrieval and manifest synthesis without fabricated support.

Bridges Phase 2 published media segments and Phase 3 semantic embeddings into verified ``EvidenceManifest``
objects while enforcing:
- strict project isolation, single active ``analysis_run_id`` per asset, and half-open ``[in_ms, out_ms)``;
- automated retrieval candidates ALWAYS default to ``semantic_support="unknown"`` (never auto-promoted);
- explicit retrieval channel provenance (``keyword_exact``, ``semantic_cosine``, ``hybrid``, ``no_hits``);
- strict cosine floor so no-answer queries return zero candidates instead of hallucinated matches.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid5

from sw_contracts import Asset, Evidence, EvidenceManifest, Segment, digest
from sw_contracts.validation import RuleError, resolve_manifest

from .providers import EmbeddingProvider, cosine_similarity

EVIDENCE_RESOLVER_NS = UUID("66f89444-3e38-4642-b1df-c7c0292d5f19")

RetrievalChannel = Literal["keyword_exact", "semantic_cosine", "hybrid", "browse"]


@dataclass(frozen=True, slots=True)
class SourceSegment:
    """Published, project-scoped segment snapshot passed into ``EvidenceResolver``."""

    project_id: UUID
    asset_id: UUID
    segment_id: UUID
    analysis_run_id: UUID
    in_ms: int
    out_ms: int
    asset_duration_ms: int
    source_sha256: str
    analysis_content_hash: str
    name: str
    transcript: str = ""
    human_tags: tuple[str, ...] = ()
    caption: str = ""
    embedding: tuple[float, ...] = ()
    asset_state: Literal["ready", "unavailable", "deleted"] = "ready"


@dataclass(frozen=True, slots=True)
class ResolvedCandidate:
    project_id: UUID
    asset_id: UUID
    segment_id: UUID
    analysis_run_id: UUID
    in_ms: int
    out_ms: int
    source_sha256: str
    analysis_content_hash: str
    name: str
    channel: RetrievalChannel
    score: float
    matched_fields: tuple[str, ...]
    semantic_support: Literal["unknown"] = "unknown"


@dataclass(frozen=True, slots=True)
class RetrievalOutcome:
    query: str
    strategy: Literal["hybrid", "keyword_exact", "semantic_cosine", "browse", "no_hits"]
    candidates: list[ResolvedCandidate]
    checked_segments: int
    rejected_invalid: int


@dataclass(frozen=True, slots=True)
class EvidenceReviewInput:
    segment_id: UUID
    analysis_run_id: UUID
    in_ms: int
    out_ms: int
    requirement_keys: tuple[str, ...]
    method: Literal["human_annotation", "tool_analysis", "model_observation"]
    semantic_support: Literal["supported", "unsupported", "unknown"]
    quality_usable: bool
    notes: str = field(default="")


def _tokens(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"[\w\u4e00-\u9fff]+", (text or "").casefold())))


def _keyword_score(query: str, seg: SourceSegment) -> tuple[float, tuple[str, ...]]:
    words = _tokens(query)
    if not words:
        return 0.0, ()
    channels = {
        "transcript": seg.transcript.casefold(),
        "human_tag": " ".join(seg.human_tags).casefold(),
        "caption": seg.caption.casefold(),
    }
    # Every query token must match at least one grounded field (prevents noisy false returns).
    if not all(any(w in text for text in channels.values()) for w in words):
        return 0.0, ()
    hit_fields = tuple(name for name, text in channels.items() if any(w in text for w in words))
    total_hits = sum(sum(w in text for w in words) for text in channels.values())
    return min(1.0, total_hits / max(1, len(words) * 2)), hit_fields


class EvidenceResolver:
    """Validates segment provenance and executes bounded keyword/semantic retrieval."""

    def __init__(self, *, min_cosine: float = 0.16) -> None:
        self.min_cosine = min_cosine

    def validate_pool(self, project_id: UUID, segments: Sequence[SourceSegment]) -> tuple[list[SourceSegment], int]:
        valid: list[SourceSegment] = []
        rejected = 0
        version_by_asset: dict[UUID, UUID] = {}
        for seg in segments:
            if seg.project_id != project_id:
                raise RuleError("FORBIDDEN", "Segment pool contains cross-project footage")
            if seg.asset_state != "ready":
                rejected += 1
                continue
            if not (0 <= seg.in_ms < seg.out_ms <= seg.asset_duration_ms):
                rejected += 1
                continue
            prev = version_by_asset.setdefault(seg.asset_id, seg.analysis_run_id)
            if prev != seg.analysis_run_id:
                raise RuleError("INVALID_ARGUMENT", "Mixed analysis_run_id for the same asset in one pool")
            valid.append(seg)
        return valid, rejected

    def retrieve(
        self,
        project_id: UUID,
        segments: Sequence[SourceSegment],
        *,
        query: str = "",
        embedding_provider: EmbeddingProvider | None = None,
        asset_id: UUID | None = None,
        from_ms: int | None = None,
        to_ms: int | None = None,
        limit: int = 10,
    ) -> RetrievalOutcome:
        if from_ms is not None and to_ms is not None and from_ms >= to_ms:
            raise RuleError("INVALID_ARGUMENT", "Search interval is empty or reversed")
        pool, rejected = self.validate_pool(project_id, segments)
        filtered = [
            seg
            for seg in pool
            if (asset_id is None or seg.asset_id == asset_id)
            and (from_ms is None or seg.out_ms > from_ms)
            and (to_ms is None or seg.in_ms < to_ms)
        ]
        cleaned = query.strip()
        if not cleaned:
            browsed = [
                ResolvedCandidate(
                    project_id=seg.project_id,
                    asset_id=seg.asset_id,
                    segment_id=seg.segment_id,
                    analysis_run_id=seg.analysis_run_id,
                    in_ms=seg.in_ms,
                    out_ms=seg.out_ms,
                    source_sha256=seg.source_sha256,
                    analysis_content_hash=seg.analysis_content_hash,
                    name=seg.name,
                    channel="browse",
                    score=0.0,
                    matched_fields=(),
                )
                for seg in sorted(filtered, key=lambda s: (s.name, str(s.asset_id), s.in_ms))[:limit]
            ]
            return RetrievalOutcome(
                query="",
                strategy="browse" if browsed else "no_hits",
                candidates=browsed,
                checked_segments=len(filtered),
                rejected_invalid=rejected,
            )

        q_vec: list[float] | None = None
        if embedding_provider is not None and any(seg.embedding for seg in filtered):
            q_vec = embedding_provider.embed_query(cleaned)

        scored: list[ResolvedCandidate] = []
        used_kw = False
        used_sem = False
        for seg in filtered:
            kw_score, fields = _keyword_score(cleaned, seg)
            sem_score = (
                cosine_similarity(q_vec, seg.embedding)
                if (q_vec is not None and seg.embedding)
                else 0.0
            )
            sem_hit = sem_score >= self.min_cosine
            if kw_score <= 0.0 and not sem_hit:
                continue
            if kw_score > 0.0 and sem_hit:
                channel: RetrievalChannel = "hybrid"
                blended = round(0.6 * kw_score + 0.4 * sem_score, 4)
                used_kw = used_sem = True
            elif kw_score > 0.0:
                channel = "keyword_exact"
                blended = round(kw_score, 4)
                used_kw = True
            else:
                channel = "semantic_cosine"
                blended = round(sem_score, 4)
                used_sem = True
                fields = ("embedding",)
            scored.append(
                ResolvedCandidate(
                    project_id=seg.project_id,
                    asset_id=seg.asset_id,
                    segment_id=seg.segment_id,
                    analysis_run_id=seg.analysis_run_id,
                    in_ms=seg.in_ms,
                    out_ms=seg.out_ms,
                    source_sha256=seg.source_sha256,
                    analysis_content_hash=seg.analysis_content_hash,
                    name=seg.name,
                    channel=channel,
                    score=blended,
                    matched_fields=fields,
                )
            )

        scored.sort(key=lambda c: (-c.score, c.name, c.in_ms, str(c.segment_id)))
        top = scored[:limit]
        strategy: Literal["hybrid", "keyword_exact", "semantic_cosine", "browse", "no_hits"]
        if not top:
            strategy = "no_hits"
        elif used_kw and used_sem:
            strategy = "hybrid"
        elif used_kw:
            strategy = "keyword_exact"
        else:
            strategy = "semantic_cosine"
        return RetrievalOutcome(
            query=cleaned,
            strategy=strategy,
            candidates=top,
            checked_segments=len(filtered),
            rejected_invalid=rejected,
        )

    def build_manifest(
        self,
        project_id: UUID,
        segments: Sequence[SourceSegment],
        reviews: Sequence[EvidenceReviewInput],
        *,
        allow_model_supported: bool = False,
    ) -> EvidenceManifest:
        """Synthesize a validated ``EvidenceManifest`` from grounded segments and reviews.

        Unless ``allow_model_supported`` is explicitly requested for a controlled ablation, automated
        ``model_observation`` / ``tool_analysis`` records are never allowed to claim ``supported``.
        """
        pool, _ = self.validate_pool(project_id, segments)
        by_seg: Mapping[UUID, SourceSegment] = {seg.segment_id: seg for seg in pool}
        assets: dict[UUID, Asset] = {}
        seg_models: dict[UUID, Segment] = {}
        evidence_rows: list[Evidence] = []
        versions: dict[str, str] = {}

        for rev in reviews:
            src = by_seg.get(rev.segment_id)
            if src is None:
                raise RuleError("NOT_FOUND", "Review references an unavailable or unknown segment")
            if src.analysis_run_id != rev.analysis_run_id:
                raise RuleError("INVALID_ARGUMENT", "Review analysis_run_id mismatches published segment")
            if not (src.in_ms <= rev.in_ms < rev.out_ms <= src.out_ms):
                raise RuleError("INVALID_ARGUMENT", "Review interval exceeds published segment bounds")
            if (
                rev.method != "human_annotation"
                and rev.semantic_support == "supported"
                and not allow_model_supported
            ):
                raise RuleError(
                    "FORBIDDEN",
                    "Automated observation cannot self-promote to semantic_support='supported'",
                )
            req_keys = sorted(set(rev.requirement_keys))
            if not req_keys:
                raise RuleError("INVALID_ARGUMENT", "Evidence requires at least one requirement_key")
            versions[str(src.asset_id)] = str(src.analysis_run_id)
            assets[src.asset_id] = Asset(
                id=src.asset_id,
                project_id=project_id,
                media_type="video",
                duration_ms=src.asset_duration_ms,
                sha256=src.source_sha256,
            )
            seg_models[src.segment_id] = Segment(
                id=src.segment_id,
                project_id=project_id,
                asset_id=src.asset_id,
                analysis_run_id=src.analysis_run_id,
                in_ms=src.in_ms,
                out_ms=src.out_ms,
            )
            eid = uuid5(
                EVIDENCE_RESOLVER_NS,
                digest(
                    {
                        "segment_id": str(src.segment_id),
                        "analysis_run_id": str(src.analysis_run_id),
                        "in_ms": rev.in_ms,
                        "out_ms": rev.out_ms,
                        "method": rev.method,
                        "semantic_support": rev.semantic_support,
                        "quality_usable": rev.quality_usable,
                        "requirement_keys": req_keys,
                    }
                ),
            )
            evidence_rows.append(
                Evidence(
                    id=eid,
                    project_id=project_id,
                    asset_id=src.asset_id,
                    segment_id=src.segment_id,
                    analysis_run_id=src.analysis_run_id,
                    in_ms=rev.in_ms,
                    out_ms=rev.out_ms,
                    method=rev.method,
                    semantic_support=rev.semantic_support,
                    quality_usable=rev.quality_usable,
                    requirement_keys=req_keys,
                )
            )

        manifest = EvidenceManifest(
            project_id=project_id,
            dataset_version="resolved-v1-" + (digest(versions) if versions else "empty"),
            assets=[assets[k] for k in sorted(assets, key=str)],
            segments=[seg_models[k] for k in sorted(seg_models, key=str)],
            evidence=sorted(evidence_rows, key=lambda item: str(item.id)),
        )
        resolve_manifest(manifest)
        return manifest
