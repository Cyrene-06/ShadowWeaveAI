"""Phase 6 routes: the LangGraph 7-agent collaborative director.

The route layer is thin on purpose: it implements
:class:`sw_ai.director_graph.DirectorBackend` with SQLAlchemy Core (the same style as
``creative.py``), then hands control to the compiled graph. Everything the graph does -
including the human pause - is audited in ``agent_runs`` inside the request transaction,
so a failed run leaves no half-written storyboard or EDL version behind.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, insert, select, update

from sw_ai import bgm_library
from sw_ai import director_graph as graph
from sw_ai import narrative as narrative_ai
from sw_ai.events import SegmentRecord
from sw_contracts.director import (
    AgentConfirmRequest,
    AgentRunRead,
    AgentRunRequest,
    AgentWorkflowResponse,
    EDLDocument,
    ReviewReport,
)
from sw_contracts.validation import RuleError

from . import db as t
from . import segment_pool


class DirectorSession:
    """One request-scoped implementation of :class:`DirectorBackend`."""

    def __init__(self, db, project, thread_id: str, providers) -> None:
        self.db = db
        self.providers = providers
        self.thread_id = thread_id
        self.project_id = str(project["id"])
        self.project_name = str(project["name"])
        self.llm = providers.llm
        self.embedding = providers.embedding
        self._records: list[SegmentRecord] | None = None

    # ------------------------------------------------------------- read side
    def segments(self) -> list[SegmentRecord]:
        if self._records is None:
            records, _ = segment_pool.enriched_records(self.db, self.project_id, self.providers)
            self._records = records
        return self._records

    def asset_keys(self) -> dict[str, str]:
        obj, asset = t.objects, t.assets
        rows = self.db.execute(
            select(asset.c.id, obj.c.storage_key)
            .select_from(asset.join(obj, (obj.c.id == asset.c.original_object_id)
                                    & (obj.c.project_id == asset.c.project_id)))
            .where(asset.c.project_id == self.project_id)
        ).all()
        return {str(asset_id): str(key) for asset_id, key in rows}

    def events(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            select(t.life_events)
            .where(t.life_events.c.project_id == self.project_id)
            .order_by(t.life_events.c.highlight_score.desc(), t.life_events.c.id)
            .limit(20)
        ).mappings().all()
        return [
            {
                "id": str(row["id"]),
                "event_type": row["event_type"],
                "title": row["title"],
                "summary": str(row["summary"] or "")[:500],
                "mood": row["mood"],
                "highlight_score": float(row["highlight_score"] or 0.0),
                "segment_count": len(row["segment_ids"] or []),
            }
            for row in rows
        ]

    def latest_intent(self) -> dict[str, Any] | None:
        row = self.db.execute(
            select(t.project_intents.c.intent)
            .where(t.project_intents.c.project_id == self.project_id)
            .order_by(t.project_intents.c.revision.desc())
            .limit(1)
        ).first()
        return dict(row[0]) if row and row[0] else None

    def latest_storyboard(self) -> dict[str, Any] | None:
        row = self.db.execute(
            select(t.storyboards)
            .where(t.storyboards.c.project_id == self.project_id)
            .order_by(t.storyboards.c.version.desc())
            .limit(1)
        ).mappings().first()
        if not row:
            return None
        return {
            "id": str(row["id"]),
            "version": int(row["version"]),
            "narrative_graph": dict(row["narrative_graph"] or {}),
            "coverage_report": dict(row["coverage_report"] or {}),
            "outline_text": str(row["outline_text"] or ""),
            "coverage_threshold": float(row["coverage_threshold"]),
        }

    def pending_reshoot_count(self) -> int:
        return int(
            self.db.execute(
                select(func.count())
                .select_from(t.reshoot_tasks)
                .where(t.reshoot_tasks.c.project_id == self.project_id,
                       t.reshoot_tasks.c.status == "pending")
            ).scalar()
            or 0
        )

    def recommend_bgm(self, mood: str, energy: str) -> dict[str, Any] | None:
        from .bgm import seed_library

        seed_library(self.db)
        rows = self.db.execute(
            select(t.bgm_tracks).where(t.bgm_tracks.c.is_active.is_(True))
        ).mappings().all()
        matches = bgm_library.recommend([dict(row) for row in rows], mood=mood,
                                        energy_level=energy, limit=1)
        if not matches:
            # Empty or unfamiliar library: fall back to any active track so the film
            # still has music instead of silence.
            matches = bgm_library.recommend([dict(row) for row in rows], limit=1)
        if not matches:
            return None
        return dict(matches[0].track)

    # ------------------------------------------------------------ write side
    def store_storyboard(self, draft, *, prompt: str | None, threshold: float) -> dict[str, Any]:
        c = t.storyboards.c
        version = int(
            self.db.execute(
                select(func.max(c.version)).where(c.project_id == self.project_id)
            ).scalar()
            or 0
        ) + 1
        storyboard_id = str(uuid4())
        self.db.execute(
            insert(t.storyboards).values(
                id=storyboard_id,
                project_id=self.project_id,
                version=version,
                intent_id=None,
                outline_text=draft.outline_text,
                narrative_graph=draft.graph.model_dump(mode="json"),
                coverage_report=draft.coverage.model_dump(mode="json"),
                overall_coverage=draft.coverage.overall_coverage,
                missing_node_count=draft.coverage.missing_nodes,
                coverage_threshold=threshold,
                created_at=t.now(),
            )
        )
        return {"id": storyboard_id, "version": version, "prompt": prompt}

    def sync_reshoot_tasks(self, storyboard_id: str, draft) -> list[dict[str, Any]]:
        """One task per missing node; human ``completed`` / ``skipped`` is never undone."""
        self.db.execute(
            update(t.projects)
            .where(t.projects.c.id == self.project_id)
            .values(revision=t.projects.c.revision)
        )
        specs = {spec.node_id: spec for spec in narrative_ai.reshoot_specs(draft)}
        rows = {
            row["node_id"]: row
            for row in self.db.execute(
                select(t.reshoot_tasks).where(t.reshoot_tasks.c.project_id == self.project_id)
            ).mappings()
        }
        for node_id, spec in specs.items():
            values = {
                "storyboard_id": storyboard_id,
                "node_stage": spec.node_stage,
                "missing_reason": spec.missing_reason,
                "guidance_text": spec.guidance_text,
                "shot_type": spec.shot_type,
                "camera_movement": spec.camera_movement,
                "target_mood": spec.target_mood,
                "suggested_duration_sec": spec.suggested_duration_sec,
                "priority": spec.priority,
            }
            existing = rows.get(node_id)
            if existing is None:
                self.db.execute(
                    insert(t.reshoot_tasks).values(
                        id=str(uuid4()), project_id=self.project_id, node_id=node_id,
                        status="pending", created_at=t.now(), **values,
                    )
                )
            elif existing["status"] in {"completed", "skipped"}:
                self.db.execute(
                    update(t.reshoot_tasks)
                    .where(t.reshoot_tasks.c.id == existing["id"])
                    .values(**{key: value for key, value in values.items() if key != "storyboard_id"})
                )
            else:
                self.db.execute(
                    update(t.reshoot_tasks)
                    .where(t.reshoot_tasks.c.id == existing["id"])
                    .values(status="pending", **values)
                )
        for node_id, row in rows.items():
            if node_id in specs or row["status"] != "pending":
                continue
            # The node is covered now: retire its task without inventing an upload.
            self.db.execute(
                update(t.reshoot_tasks)
                .where(t.reshoot_tasks.c.id == row["id"])
                .values(status="completed", storyboard_id=storyboard_id)
            )
        return self.tasks()

    def tasks(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            select(t.reshoot_tasks)
            .where(t.reshoot_tasks.c.project_id == self.project_id)
            .order_by(t.reshoot_tasks.c.created_at, t.reshoot_tasks.c.node_id)
        ).mappings().all()
        return [
            {
                "id": str(row["id"]),
                "node_id": row["node_id"],
                "node_stage": row["node_stage"],
                "missing_reason": row["missing_reason"],
                "guidance_text": row["guidance_text"],
                "shot_type": row["shot_type"],
                "camera_movement": row["camera_movement"],
                "target_mood": row["target_mood"],
                "suggested_duration_sec": int(row["suggested_duration_sec"]),
                "priority": row["priority"],
                "status": row["status"],
            }
            for row in rows
        ]

    def store_edl_version(self, edl: EDLDocument, review: ReviewReport | None,
                          summary: str) -> int:
        c = t.edl_versions.c
        previous = int(
            self.db.execute(
                select(func.max(c.version)).where(c.project_id == self.project_id)
            ).scalar()
            or 0
        )
        version = previous + 1
        self.db.execute(
            insert(t.edl_versions).values(
                id=str(uuid4()),
                project_id=self.project_id,
                version=version,
                parent_version=previous or None,
                change_summary=summary[:2000],
                edl_json=edl.model_dump(mode="json"),
                review_report_json=review.model_dump(mode="json") if review else None,
                render_status="pending",
                output_video_path=None,
                created_at=t.now(),
            )
        )
        return version

    def record_run(self, *, agent_name: str, thread_id: str, step_index: int, status: str,
                   summary: str, payload: dict[str, Any], duration_ms: int) -> dict[str, Any]:
        row = {
            "id": str(uuid4()),
            "project_id": self.project_id,
            "thread_id": thread_id or self.thread_id,
            "agent_name": agent_name,
            "step_index": int(step_index),
            "status": status,
            "decision_summary": (summary or "")[:4000],
            "payload_json": payload,
            "duration_ms": max(0, int(duration_ms)),
            "created_at": t.now(),
        }
        self.db.execute(insert(t.agent_runs).values(**row))
        return row


def _workflow_response(result: graph.WorkflowResult) -> AgentWorkflowResponse:
    review = ReviewReport.model_validate(result.review_report) if result.review_report else None
    return AgentWorkflowResponse(
        thread_id=result.thread_id,
        status=result.status,
        edl_version=result.edl_version,
        review_report=review,
        pending_reshoot_count=result.pending_reshoot_count,
        decision_logs=[AgentRunRead.model_validate(entry) for entry in result.decision_logs],
    )


def _run_views(rows) -> list[AgentRunRead]:
    return [
        AgentRunRead(
            id=UUID(str(row["id"])),
            project_id=UUID(str(row["project_id"])),
            thread_id=str(row["thread_id"]),
            agent_name=str(row["agent_name"]),
            step_index=int(row["step_index"]),
            status=str(row["status"]),
            decision_summary=str(row["decision_summary"] or ""),
            payload=dict(row["payload_json"] or {}),
            duration_ms=int(row["duration_ms"]),
            created_at=row["created_at"],
        )
        for row in rows
    ]


def agent_routes(engine, db_session, user, access, providers) -> APIRouter:
    router = APIRouter(tags=["agents"])

    def waiting_run(db, project_id: str, thread_id: str):
        return db.execute(
            select(t.agent_runs)
            .where(
                t.agent_runs.c.project_id == project_id,
                t.agent_runs.c.thread_id == thread_id,
                t.agent_runs.c.agent_name == graph.HUMAN_CONFIRMATION_AGENT,
                t.agent_runs.c.status == "waiting_confirmation",
            )
            .order_by(t.agent_runs.c.step_index.desc())
            .limit(1)
        ).mappings().first()

    @router.post(
        "/api/v1/projects/{project_id}/agents/run", response_model=AgentWorkflowResponse
    )
    def run_agents(project_id: UUID, body: AgentRunRequest | None = None,
                   uid=Depends(user), db=Depends(db_session)):
        project = access(db, project_id, uid, write=True)
        request = body or AgentRunRequest()
        backend = DirectorSession(db, project, str(uuid4()), providers)
        result = graph.run_director_workflow(
            backend,
            prompt=request.prompt,
            auto_skip_missing=request.auto_skip_missing,
            coverage_threshold=request.coverage_threshold,
        )
        return _workflow_response(result)

    @router.post(
        "/api/v1/projects/{project_id}/agents/{thread_id}/confirm",
        response_model=AgentWorkflowResponse,
    )
    def confirm_agents(project_id: UUID, thread_id: str, body: AgentConfirmRequest,
                       uid=Depends(user), db=Depends(db_session)):
        project = access(db, project_id, uid, write=True)
        pid = str(project_id)
        waiting = waiting_run(db, pid, thread_id)
        if not waiting:
            raise RuleError("NOT_FOUND", "待确认的 Agent 工作流不存在或已处理")
        snapshot = dict((waiting["payload_json"] or {}).get("snapshot") or {})
        if not snapshot:
            raise RuleError("NOT_FOUND", "待确认工作流缺少状态快照")
        note = (body.note or "").strip() or None
        backend = DirectorSession(db, project, thread_id, providers)
        waiting_step = int(waiting["step_index"])

        if body.action == "abort":
            db.execute(
                update(t.agent_runs)
                .where(t.agent_runs.c.id == waiting["id"])
                .values(
                    status="aborted",
                    decision_summary=(
                        f"{waiting['decision_summary']}｜用户中止：{note or '未填写原因'}"
                    )[:4000],
                )
            )
            result = graph.abort_director_workflow(
                backend, snapshot, note=note, step_index=waiting_step + 1
            )
        else:
            db.execute(
                update(t.agent_runs)
                .where(t.agent_runs.c.id == waiting["id"])
                .values(
                    status="completed",
                    decision_summary=(
                        f"{waiting['decision_summary']}｜用户确认继续："
                        f"{note or '继续自动跳过缺失节点'}"
                    )[:4000],
                )
            )
            snapshot["step_index"] = waiting_step + 1
            result = graph.resume_director_workflow(backend, snapshot, note=note)
        return _workflow_response(result)

    @router.get(
        "/api/v1/projects/{project_id}/agents/runs", response_model=list[AgentRunRead]
    )
    def list_agent_runs(project_id: UUID, thread_id: str | None = Query(default=None, max_length=64),
                        uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        stmt = select(t.agent_runs).where(t.agent_runs.c.project_id == str(project_id))
        if thread_id:
            stmt = stmt.where(t.agent_runs.c.thread_id == thread_id)
        rows = db.execute(
            stmt.order_by(t.agent_runs.c.step_index, t.agent_runs.c.created_at)
        ).mappings().all()
        return _run_views(rows)

    return router


__all__ = ["DirectorSession", "agent_routes"]
