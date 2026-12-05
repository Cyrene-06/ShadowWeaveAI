"""Phase 3-5 creative tables: life events, segment embeddings, intents and storyboards.

The definitions here are mirrored verbatim into ``migrations/snapshots/phase_three_schema.py``
so the migration can run offline (and so ``compare_metadata`` against a real
PostgreSQL schema stays empty). Phase 1/2 tables are untouched: everything below only
*adds* tables and references ``projects`` / ``segments`` / ``assets`` by composite key.
"""

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
)


def now():
    return datetime.now(timezone.utc)


def phase_three_schema(metadata):
    # Copied into migrations/snapshots on release; keep the two files identical.
    life_events = Table(
        "life_events", metadata,
        Column("id", String(36), primary_key=True),
        Column("project_id", String(36), nullable=False),
        Column("event_type", String(32), nullable=False),
        Column("title", String(120), nullable=False),
        Column("summary", Text, nullable=False),
        Column("mood", String(16)),
        Column("tags", JSON, nullable=False),
        Column("start_time", DateTime(timezone=True)),
        Column("end_time", DateTime(timezone=True)),
        Column("highlight_score", Float, nullable=False),
        Column("segment_ids", JSON, nullable=False),
        Column("embedding", JSON, nullable=False),
        Column("source_hash", String(64), nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False, default=now),
        UniqueConstraint("project_id", "id"),
        ForeignKeyConstraint(["project_id"], ["projects.id"]),
        CheckConstraint("highlight_score >= 0 AND highlight_score <= 100"),
        Index("ix_life_events_project", "project_id", "event_type"),
    )
    segment_embeddings = Table(
        "segment_embeddings", metadata,
        Column("segment_id", String(36), primary_key=True),
        Column("project_id", String(36), nullable=False),
        Column("caption", Text, nullable=False),
        Column("scene", String(64)),
        Column("mood", String(16)),
        Column("tags", JSON, nullable=False),
        Column("transcript", Text, nullable=False),
        Column("highlight_score", Float, nullable=False),
        Column("quality_score", Float, nullable=False),
        Column("embedding", JSON, nullable=False),
        Column("provider", String(48), nullable=False),
        Column("model", String(80), nullable=False),
        Column("source_hash", String(64), nullable=False),
        Column("updated_at", DateTime(timezone=True), nullable=False, default=now),
        UniqueConstraint("project_id", "segment_id"),
        ForeignKeyConstraint(["project_id", "segment_id"], ["segments.project_id", "segments.id"]),
        CheckConstraint("quality_score >= 0 AND quality_score <= 100"),
    )
    project_intents = Table(
        "project_intents", metadata,
        Column("id", String(36), primary_key=True),
        Column("project_id", String(36), nullable=False),
        Column("revision", Integer, nullable=False),
        Column("prompt_text", Text, nullable=False),
        Column("intent", JSON, nullable=False),
        Column("provider", String(48), nullable=False),
        Column("model", String(80), nullable=False),
        Column("is_mock", Boolean, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False, default=now),
        UniqueConstraint("project_id", "revision"),
        UniqueConstraint("project_id", "id"),
        ForeignKeyConstraint(["project_id"], ["projects.id"]),
        CheckConstraint("revision >= 1"),
    )
    storyboards = Table(
        "storyboards", metadata,
        Column("id", String(36), primary_key=True),
        Column("project_id", String(36), nullable=False),
        Column("version", Integer, nullable=False),
        Column("intent_id", String(36)),
        Column("outline_text", Text, nullable=False),
        Column("narrative_graph", JSON, nullable=False),
        Column("coverage_report", JSON, nullable=False),
        Column("overall_coverage", Float, nullable=False),
        Column("missing_node_count", Integer, nullable=False),
        Column("coverage_threshold", Float, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False, default=now),
        UniqueConstraint("project_id", "version"),
        UniqueConstraint("project_id", "id"),
        ForeignKeyConstraint(["project_id"], ["projects.id"]),
        ForeignKeyConstraint(["project_id", "intent_id"], ["project_intents.project_id", "project_intents.id"]),
        CheckConstraint(
            "version >= 1 AND overall_coverage >= 0 AND overall_coverage <= 1 "
            "AND missing_node_count >= 0 AND coverage_threshold > 0 AND coverage_threshold <= 1"
        ),
    )
    reshoot_tasks = Table(
        "reshoot_tasks", metadata,
        Column("id", String(36), primary_key=True),
        Column("project_id", String(36), nullable=False),
        Column("storyboard_id", String(36), nullable=False),
        Column("node_id", String(16), nullable=False),
        Column("node_stage", String(32), nullable=False),
        Column("missing_reason", Text, nullable=False),
        Column("guidance_text", Text, nullable=False),
        Column("shot_type", String(16), nullable=False),
        Column("camera_movement", String(16), nullable=False),
        Column("target_mood", String(16), nullable=False),
        Column("suggested_duration_sec", Integer, nullable=False),
        Column("priority", String(8), nullable=False),
        Column("status", String(12), nullable=False),
        Column("fulfilled_asset_id", String(36)),
        Column("created_at", DateTime(timezone=True), nullable=False, default=now),
        UniqueConstraint("project_id", "node_id"),
        ForeignKeyConstraint(["project_id", "storyboard_id"], ["storyboards.project_id", "storyboards.id"]),
        ForeignKeyConstraint(["project_id", "fulfilled_asset_id"], ["assets.project_id", "assets.id"]),
        CheckConstraint("status IN ('pending','completed','skipped')"),
        CheckConstraint("priority IN ('high','medium','low')"),
        CheckConstraint("suggested_duration_sec BETWEEN 1 AND 60"),
        Index("ix_reshoot_tasks_status", "project_id", "status"),
    )
    return life_events, segment_embeddings, project_intents, storyboards, reshoot_tasks
