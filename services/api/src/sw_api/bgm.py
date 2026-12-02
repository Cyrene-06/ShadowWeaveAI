"""Phase 6 preset BGM routes: the royalty-free mood library and its recommender.

The library is global (not project-scoped) but still authenticated: every route needs a
valid access token, and the JSON tags are filtered in Python because PostgreSQL JSONB
and SQLite JSON disagree on array containment. The first listing seeds the six standard
moods, so a fresh deployment is never empty.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError

from sw_ai import bgm_library
from sw_contracts.director import (
    BGM_ENERGY_LEVELS,
    BGM_MOODS,
    BgmListResponse,
    BgmRecommendItem,
    BgmRecommendResponse,
    BgmTrackRead,
)
from sw_contracts.validation import RuleError

from . import db as t


def _track_view(row) -> BgmTrackRead:    return BgmTrackRead(
        id=UUID(str(row["id"])),
        title=row["title"],
        mood_tags=[str(tag) for tag in (row["mood_tags"] or [])],
        style_tags=[str(tag) for tag in (row["style_tags"] or [])],
        energy_level=row["energy_level"],
        tempo_bpm=row["tempo_bpm"],
        duration_sec=row["duration_sec"],
        storage_path=row["storage_path"],
        license_note=row["license_note"],
        is_active=bool(row["is_active"]),
    )


def seed_library(db) -> None:
    """Idempotently insert the six-mood placeholder library (shared by other routes)."""
    if db.execute(select(func.count()).select_from(t.bgm_tracks)).scalar():
        return
    for row in bgm_library.seed_rows():
        try:
            with db.begin_nested():
                db.execute(insert(t.bgm_tracks).values(**row))
        except IntegrityError:
            # A concurrent request seeded the same path first; nothing to do.
            continue


def library_rows(db) -> list[dict]:
    """All active tracks in a deterministic order (the library is small by design)."""
    rows = db.execute(
        select(t.bgm_tracks)
        .where(t.bgm_tracks.c.is_active.is_(True))
        .order_by(t.bgm_tracks.c.energy_level, t.bgm_tracks.c.title)
    ).mappings().all()
    return [dict(row) for row in rows]


def bgm_routes(engine, db_session, user) -> APIRouter:
    router = APIRouter(tags=["bgm"])

    def seed_if_empty(db) -> None:
        seed_library(db)

    def all_tracks(db) -> list[dict]:
        return library_rows(db)

    def check_mood(mood: str | None) -> str | None:
        value = (mood or "").strip().lower() or None
        if value is not None and value not in BGM_MOODS:
            raise RuleError(
                "INVALID_ARGUMENT", f"未知情绪：{mood}，可选 {', '.join(BGM_MOODS)}"
            )
        return value

    def check_energy(energy: str | None) -> str | None:
        value = (energy or "").strip().lower() or None
        if value is not None and value not in BGM_ENERGY_LEVELS:
            raise RuleError(
                "INVALID_ARGUMENT", f"未知能量档位：{energy}，可选 {', '.join(BGM_ENERGY_LEVELS)}"
            )
        return value

    @router.get("/api/v1/bgm", response_model=BgmListResponse)
    def list_bgm(mood: str | None = Query(default=None, max_length=16),
                 style: str | None = Query(default=None, max_length=32),
                 energy_level: str | None = Query(default=None, max_length=8),
                 uid=Depends(user), db=Depends(db_session)):
        seed_if_empty(db)
        mood_key = check_mood(mood)
        energy_key = check_energy(energy_level)
        rows = bgm_library.filter_tracks(
            all_tracks(db), mood=mood_key, style=style, energy_level=energy_key
        )
        return BgmListResponse(
            items=[_track_view(row) for row in rows],
            total=len(rows),
            mood=mood_key,
            energy_level=energy_key,
        )

    @router.get("/api/v1/bgm/recommend", response_model=BgmRecommendResponse)
    def recommend_bgm(mood: str | None = Query(default=None, max_length=16),
                      style: str | None = Query(default=None, max_length=32),
                      energy_level: str | None = Query(default=None, max_length=8),
                      limit: int = Query(default=3, ge=1, le=20),
                      uid=Depends(user), db=Depends(db_session)):
        seed_if_empty(db)
        mood_key = check_mood(mood)
        energy_key = check_energy(energy_level)
        matches = bgm_library.recommend(
            all_tracks(db), mood=mood_key, style=style, energy_level=energy_key, limit=limit
        )
        return BgmRecommendResponse(
            mood=mood_key,
            style=style,
            energy_level=energy_key,
            items=[
                BgmRecommendItem(
                    track=_track_view(match.track), score=match.score, matched=match.matched
                )
                for match in matches
            ],
        )

    return router
