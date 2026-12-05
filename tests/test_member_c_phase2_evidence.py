"""Tests for Member C Phase 2: grounded EvidenceResolver, no-answer rejection and manifest synthesis."""

from uuid import uuid4

import pytest
from sw_ai.evidence_resolver import EvidenceResolver, EvidenceReviewInput, SourceSegment
from sw_ai.providers import MockEmbeddingProvider
from sw_contracts.validation import RuleError


def _seg(pid, *, name="clip.mp4", transcript="", tags=(), caption="", aid=None, rid=None, emb=()):
    return SourceSegment(
        project_id=pid,
        asset_id=aid or uuid4(),
        segment_id=uuid4(),
        analysis_run_id=rid or uuid4(),
        in_ms=0,
        out_ms=8000,
        asset_duration_ms=10000,
        source_sha256="a" * 64,
        analysis_content_hash="b" * 64,
        name=name,
        transcript=transcript,
        human_tags=tuple(tags),
        caption=caption,
        embedding=tuple(emb),
    )


def test_retrieval_grounding_no_answer_and_cross_project_rejection():
    pid, other = uuid4(), uuid4()
    emb = MockEmbeddingProvider()
    s1 = _seg(
        pid,
        name="step.m4v",
        transcript="one giant leap for mankind",
        caption="登月第一步特写",
        emb=emb.embed_text("one giant leap for mankind 登月第一步"),
    )
    s2 = _seg(
        pid,
        name="view.m4v",
        transcript="magnificent desolation beautiful view",
        caption="月球表面远景",
        emb=emb.embed_text("magnificent desolation beautiful view 月球表面"),
    )
    resolver = EvidenceResolver(min_cosine=0.22)

    hit = resolver.retrieve(pid, [s1, s2], query="giant leap", embedding_provider=emb)
    assert len(hit.candidates) == 1
    assert hit.candidates[0].segment_id == s1.segment_id
    assert hit.candidates[0].semantic_support == "unknown"

    no_ans = resolver.retrieve(pid, [s1, s2], query="underwater submarine volcano", embedding_provider=emb)
    assert no_ans.candidates == []
    assert no_ans.strategy == "no_hits"

    with pytest.raises(RuleError) as exc:
        resolver.retrieve(pid, [s1, _seg(other, transcript="leak")], query="leak")
    assert exc.value.code == "FORBIDDEN"


def test_mixed_analysis_versions_and_automated_supported_promotion_are_blocked():
    pid, aid = uuid4(), uuid4()
    s1 = _seg(pid, aid=aid, rid=uuid4(), transcript="a")
    s2 = _seg(pid, aid=aid, rid=uuid4(), transcript="b")
    resolver = EvidenceResolver()

    with pytest.raises(RuleError) as exc:
        resolver.validate_pool(pid, [s1, s2])
    assert exc.value.code == "INVALID_ARGUMENT"

    # Model observation cannot self-promote to semantic_support='supported'.
    with pytest.raises(RuleError) as exc:
        resolver.build_manifest(
            pid,
            [s1],
            [
                EvidenceReviewInput(
                    segment_id=s1.segment_id,
                    analysis_run_id=s1.analysis_run_id,
                    in_ms=0,
                    out_ms=4000,
                    requirement_keys=("opening",),
                    method="model_observation",
                    semantic_support="supported",
                    quality_usable=True,
                )
            ],
        )
    assert exc.value.code == "FORBIDDEN"

    # Human annotation builds a valid, deterministic EvidenceManifest.
    manifest = resolver.build_manifest(
        pid,
        [s1],
        [
            EvidenceReviewInput(
                segment_id=s1.segment_id,
                analysis_run_id=s1.analysis_run_id,
                in_ms=0,
                out_ms=4000,
                requirement_keys=("opening",),
                method="human_annotation",
                semantic_support="supported",
                quality_usable=True,
            )
        ],
    )
    assert len(manifest.evidence) == 1
    assert manifest.evidence[0].semantic_support == "supported"
