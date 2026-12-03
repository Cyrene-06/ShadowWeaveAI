"""Shared segment pool: read published segments, enrich them and cache the result.

Phase 3 (events / search), Phase 5 (storyboards / reshoots) and Phase 6-7 (director,
EDL) all need the same view of a project's footage: the *active* published segments
joined with their observations, their enrichment cache and their embeddings. Keeping
that in one place means the agent workflow and the creative routes cannot drift apart
in how they read - or how they pay for - the same data.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from sw_ai import events as event_ai

from . import db as t

#: Upper bound on segments read per request; a 50-clip project stays well below it.
MAX_SEGMENTS = 800


def load_records(db, project_id: str, *, asset_ids: list[str] | None = None,
                 limit: int = MAX_SEGMENTS) -> list[event_ai.SegmentRecord]:
    """Read published segments in the shape ``sw_ai.events`` expects."""
    segments, observations, catalog, assets = (
        t.segments, t.media_observations, t.media_catalog, t.assets,
    )
    stmt = (
        select(
            segments.c.id, segments.c.asset_id, segments.c.project_id,
            segments.c.in_ms, segments.c.out_ms, catalog.c.name,
            observations.c.frame_ms, observations.c.transcript, observations.c.signals,
            assets.c.created_at,
        )
        .select_from(
            segments
            .join(observations, (observations.c.segment_id == segments.c.id)
                  & (observations.c.project_id == segments.c.project_id))
            .join(catalog, (catalog.c.asset_id == segments.c.asset_id)
                  & (catalog.c.project_id == segments.c.project_id))
            .join(assets, (assets.c.id == segments.c.asset_id)
                  & (assets.c.project_id == segments.c.project_id))
        )
        .where(segments.c.project_id == project_id,
               catalog.c.active_analysis_id == segments.c.analysis_run_id)
        .order_by(assets.c.created_at, segments.c.asset_id, segments.c.in_ms)
        .limit(limit)
    )
    if asset_ids:
        stmt = stmt.where(segments.c.asset_id.in_([str(item) for item in asset_ids]))
    rows = db.execute(stmt).mappings().all()
    return [
        event_ai.SegmentRecord(
            segment_id=str(row["id"]),
            asset_id=str(row["asset_id"]),
            project_id=str(row["project_id"]),
            name=str(row["name"]),
            in_ms=int(row["in_ms"]),
            out_ms=int(row["out_ms"]),
            transcript=event_ai.transcript_text(row["transcript"]),
            signals=dict(row["signals"] or {}),
            frame_ms=int(row["frame_ms"] or 0),
            captured_at=row["created_at"],
        )
        for row in rows
    ]


def load_cache(db, project_id: str) -> dict[str, dict[str, Any]]:
    rows = db.execute(
        select(t.segment_embeddings).where(t.segment_embeddings.c.project_id == project_id)
    ).mappings()
    return {str(row["segment_id"]): dict(row) for row in rows}


def store_enrichments(db, project_id: str, records, result: event_ai.EnrichmentResult) -> None:
    for record in records:
        if not record.enriched or not record.embedding:
            continue
        values = {
            "project_id": project_id,
            "caption": record.caption,
            "scene": record.scene,
            "mood": record.mood,
            "tags": list(record.tags),
            "transcript": record.transcript,
            "highlight_score": record.highlight_score,
            "quality_score": record.quality_score,
            "embedding": list(record.embedding),
            "provider": result.provider,
            "model": result.model,
            "source_hash": record.source_hash,
            "updated_at": t.now(),
        }
        refresh = (
            update(t.segment_embeddings)
            .where(t.segment_embeddings.c.segment_id == record.segment_id,
                   t.segment_embeddings.c.project_id == project_id)
            .values(**values)
        )
        if db.execute(refresh).rowcount:
            continue
        try:
            with db.begin_nested():
                db.execute(insert(t.segment_embeddings).values(segment_id=record.segment_id, **values))
        except IntegrityError:
            if not db.execute(refresh).rowcount:
                raise


def enriched_records(db, project_id: str, providers, *, force: bool = False,
                     allow_vlm: bool = True) -> tuple[list, event_ai.EnrichmentResult]:
    """Load the pool and enrich it through the app's provider bundle (cached)."""
    records = load_records(db, project_id)
    cache = load_cache(db, project_id)
    if allow_vlm:
        result = event_ai.enrich_segments(
            records, vlm=providers.vlm, embedding=providers.embedding, cache=cache, force=force
        )
        if result.enriched:
            store_enrichments(db, project_id, records, result)
        return records, result
    event_ai.apply_cache(records, cache)
    result = event_ai.EnrichmentResult(provider=providers.vlm.name, model=providers.vlm.model)
    result.embedding_calls = event_ai.ensure_embeddings(records, providers.embedding)
    return records, result


__all__ = [
    "MAX_SEGMENTS",
    "enriched_records",
    "load_cache",
    "load_records",
    "store_enrichments",
]
