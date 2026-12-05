"""Phase 6-8 tables: preset BGM library, agent audit trail and the EDL version chain.

The definitions here are mirrored verbatim into
``migrations/snapshots/phase_six_schema.py`` so the migration can run offline (and so
``compare_metadata`` against a real PostgreSQL schema stays empty). Phase 1-5 tables
are untouched: everything below only *adds* tables and references ``projects`` by id.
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


def phase_six_schema(metadata):
    # Copied into migrations/snapshots on release; keep the two files identical.
    bgm_tracks = Table(
        "bgm_tracks", metadata,
        Column("id", String(36), primary_key=True),
        Column("title", String(200), nullable=False),
        Column("mood_tags", JSON, nullable=False),
        Column("style_tags", JSON, nullable=False),
        Column("energy_level", String(8), nullable=False),
        Column("tempo_bpm", Integer),
        Column("duration_sec", Float),
        Column("storage_path", Text, nullable=False),
        Column("license_note", String(255)),
        Column("is_active", Boolean, nullable=False, default=True),
        UniqueConstraint("storage_path"),
        CheckConstraint("energy_level IN ('low','medium','high')"),
        CheckConstraint("tempo_bpm IS NULL OR tempo_bpm BETWEEN 30 AND 300"),
        CheckConstraint("duration_sec IS NULL OR duration_sec > 0"),
        Index("ix_bgm_tracks_energy", "energy_level", "is_active"),
    )
    agent_runs = Table(
        "agent_runs", metadata,
        Column("id", String(36), primary_key=True),
        Column("project_id", String(36), nullable=False),
        Column("thread_id", String(64), nullable=False),
        Column("agent_name", String(32), nullable=False),
        Column("step_index", Integer, nullable=False),
        Column("status", String(32), nullable=False),
        Column("decision_summary", Text, nullable=False),
        Column("payload_json", JSON, nullable=False),
        Column("duration_ms", Integer, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False, default=now),
        ForeignKeyConstraint(["project_id"], ["projects.id"]),
        CheckConstraint(
            "status IN ('running','completed','waiting_confirmation','aborted','failed')"
        ),
        CheckConstraint("step_index >= 0 AND duration_ms >= 0"),
        Index("ix_agent_runs_thread", "project_id", "thread_id", "step_index"),
    )
    edl_versions = Table(
        "edl_versions", metadata,
        Column("id", String(36), primary_key=True),
        Column("project_id", String(36), nullable=False),
        Column("version", Integer, nullable=False),
        Column("parent_version", Integer),
        Column("change_summary", Text, nullable=False),
        Column("edl_json", JSON, nullable=False),
        Column("review_report_json", JSON),
        Column("render_status", String(16), nullable=False),
        Column("output_video_path", Text),
        Column("created_at", DateTime(timezone=True), nullable=False, default=now),
        UniqueConstraint("project_id", "version"),
        UniqueConstraint("project_id", "id"),
        ForeignKeyConstraint(["project_id"], ["projects.id"]),
        CheckConstraint("version >= 1 AND (parent_version IS NULL OR parent_version >= 1)"),
        CheckConstraint("render_status IN ('pending','rendering','completed','failed')"),
        Index("ix_edl_versions_project", "project_id", "version"),
    )
    return bgm_tracks, agent_runs, edl_versions
