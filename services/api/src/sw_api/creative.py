"""Authorized phase 3-5 routes: life events, semantic search, shooting and storyboards.

Everything hangs off the existing authentication and authorization closures, so the
JWT rules, project ownership checks and ``ErrorEnvelope`` shell are the same as the
phase-one/two routes. New behaviour is limited to:

* Phase 3 - event extraction (cached segment enrichment), event listing, semantic search.
* Phase 4 - shooting checklist, one-shot frame analysis and a live WebSocket where the
  CPU fast track answers immediately while a throttled VLM answer arrives later.
* Phase 5 - intent parsing, storyboard generation, reshoot task listing/updating and
  the fulfill loop that re-scores coverage with the newly uploaded footage.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError
from sqlalchemy import case, delete, func, insert, select, update

from sw_ai import events as event_ai
from sw_ai import narrative as narrative_ai
from sw_ai import shooting as shooting_ai
from sw_ai.providers import ProviderError
from sw_contracts import digest
from sw_contracts.creative import (
    CreativeIntent,
    CoverageReport,
    EventExtractRequest,
    EventExtractionResult,
    IntentParseRequest,
    IntentParseResult,
    LifeEventList,
    NarrativeGraph,
    ReshootFulfillRequest,
    ReshootFulfillResult,
    ReshootTaskUpdate,
    ReshootTaskView,
    SemanticSearchRequest,
    SemanticSearchResult,
    ShootingChecklist,
    ShootingChecklistRequest,
    ShootingFrameAnalysis,
    ShootingFrameRequest,
    StoryboardGenerateRequest,
    StoryboardView,
)
from sw_contracts.validation import RuleError

from . import db as t

#: Upper bound on segments read per request; a 50-clip project stays well below it.
MAX_SEGMENTS = 800

#: WebSocket close codes (4000-4999 is the application range).
WS_UNAUTHENTICATED = 4401
WS_NOT_FOUND = 4404


def _decode_frame_base64(value: str) -> bytes:
    """Accept both bare base64 and a ``data:image/jpeg;base64,`` prefix."""
    raw = value.split(",", 1)[1] if value.startswith("data:") else value
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuleError("INVALID_ARGUMENT", "frame_base64 is not valid base64") from exc
    if not data:
        raise RuleError("INVALID_ARGUMENT", "frame_base64 decoded to an empty frame")
    return data


def creative_routes(engine, db_session, user, authenticate, access, providers, advisor) -> APIRouter:
    router = APIRouter(tags=["creative"])

    # ------------------------------------------------------------------ helpers
    def load_records(db, project_id: str, *, asset_ids: list[str] | None = None) -> list[event_ai.SegmentRecord]:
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
            .limit(MAX_SEGMENTS)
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
            changed = db.execute(
                update(t.segment_embeddings)
                .where(t.segment_embeddings.c.segment_id == record.segment_id)
                .values(**values)
            ).rowcount
            if not changed:
                db.execute(insert(t.segment_embeddings).values(segment_id=record.segment_id, **values))

    def event_model(row) -> event_ai.LifeEvent:
        return event_ai.LifeEvent(
            event_id=str(row["id"]),
            project_id=str(row["project_id"]),
            event_type=row["event_type"],
            title=row["title"],
            summary=row["summary"],
            mood=row["mood"],
            tags=[str(tag) for tag in (row["tags"] or [])],
            start_time=row["start_time"],
            end_time=row["end_time"],
            highlight_score=float(row["highlight_score"]),
            segment_ids=[str(segment) for segment in (row["segment_ids"] or [])],
            embedding=[float(value) for value in (row["embedding"] or [])],
            scene=row["event_type"],
        )

    def load_events(db, project_id: str, *, event_type: str | None = None,
                    mood: str | None = None) -> list[event_ai.LifeEvent]:
        c = t.life_events.c
        stmt = select(t.life_events).where(c.project_id == project_id)
        if event_type:
            stmt = stmt.where(c.event_type == event_type)
        if mood:
            stmt = stmt.where(c.mood == mood)
        rows = db.execute(stmt.order_by(c.highlight_score.desc(), c.event_type, c.id)).mappings().all()
        return [event_model(row) for row in rows]

    def task_view(row) -> ReshootTaskView:
        return ReshootTaskView(
            id=UUID(str(row["id"])),
            project_id=UUID(str(row["project_id"])),
            storyboard_id=UUID(str(row["storyboard_id"])),
            node_id=row["node_id"],
            node_stage=row["node_stage"],
            missing_reason=row["missing_reason"],
            guidance_text=row["guidance_text"],
            shot_type=row["shot_type"],
            camera_movement=row["camera_movement"],
            target_mood=row["target_mood"],
            suggested_duration_sec=int(row["suggested_duration_sec"]),
            priority=row["priority"],
            status=row["status"],
            fulfilled_asset_id=row["fulfilled_asset_id"],
            created_at=row["created_at"],
        )

    def get_task(db, task_id: UUID):
        row = db.execute(
            select(t.reshoot_tasks).where(t.reshoot_tasks.c.id == str(task_id))
        ).mappings().first()
        if not row:
            raise RuleError("NOT_FOUND", "Reshoot task not found")
        return row

    def get_storyboard(db, project_id: str, storyboard_id: str | None = None):
        c = t.storyboards.c
        stmt = select(t.storyboards).where(c.project_id == project_id)
        if storyboard_id:
            stmt = stmt.where(c.id == str(storyboard_id))
        row = db.execute(stmt.order_by(c.version.desc()).limit(1)).mappings().first()
        if not row:
            raise RuleError("NOT_FOUND", "Storyboard not found")
        return row

    def tasks_for(db, project_id: str, storyboard_id: str | None = None) -> list[ReshootTaskView]:
        c = t.reshoot_tasks.c
        rank = case((c.priority == "high", 0), (c.priority == "medium", 1), else_=2)
        stmt = select(t.reshoot_tasks).where(c.project_id == project_id)
        if storyboard_id:
            stmt = stmt.where(c.storyboard_id == storyboard_id)
        rows = db.execute(stmt.order_by(rank, c.created_at, c.node_id)).mappings().all()
        return [task_view(row) for row in rows]

    def storyboard_view(db, row) -> StoryboardView:
        return StoryboardView(
            id=UUID(str(row["id"])),
            project_id=UUID(str(row["project_id"])),
            version=int(row["version"]),
            outline_text=row["outline_text"],
            narrative_graph=NarrativeGraph.model_validate(row["narrative_graph"]),
            coverage_report=CoverageReport.model_validate(row["coverage_report"]),
            overall_coverage=float(row["overall_coverage"]),
            missing_node_count=int(row["missing_node_count"]),
            reshoot_tasks=tasks_for(db, str(row["project_id"]), str(row["id"])),
            created_at=row["created_at"],
        )

    def save_storyboard(db, project_id: str, intent_id: str | None,
                        draft: narrative_ai.StoryboardDraft) -> str:
        c = t.storyboards.c
        version = int(
            db.execute(select(func.max(c.version)).where(c.project_id == project_id)).scalar() or 0
        ) + 1
        storyboard_id = str(uuid4())
        db.execute(
            insert(t.storyboards).values(
                id=storyboard_id,
                project_id=project_id,
                version=version,
                intent_id=intent_id,
                outline_text=draft.outline_text,
                narrative_graph=draft.graph.model_dump(mode="json"),
                coverage_report=draft.coverage.model_dump(mode="json"),
                overall_coverage=draft.coverage.overall_coverage,
                missing_node_count=draft.coverage.missing_nodes,
                coverage_threshold=draft.threshold,
                created_at=t.now(),
            )
        )
        return storyboard_id

    def reconcile_tasks(db, project_id: str, storyboard_id: str, draft: narrative_ai.StoryboardDraft,
                        *, fulfilled_task_id: str | None = None,
                        fulfilled_asset_id: str | None = None) -> None:
        """Keep one actionable task per node and retire the ones that got covered.

        A task is *reused* by node id so the client keeps a stable identity and the
        pending task of a still-missing node keeps its history but gains the latest
        guidance and the new storyboard revision.
        """
        specs = {spec.node_id: spec for spec in narrative_ai.reshoot_specs(draft)}
        rows = {
            row["node_id"]: row
            for row in db.execute(
                select(t.reshoot_tasks).where(t.reshoot_tasks.c.project_id == project_id)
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
                db.execute(
                    insert(t.reshoot_tasks).values(
                        id=str(uuid4()), project_id=project_id, node_id=node_id, status="pending",
                        created_at=t.now(), **values,
                    )
                )
                continue
            if existing["id"] == fulfilled_task_id:
                continue
            if existing["status"] in {"completed", "skipped"}:
                # Never undo a human decision; only refresh the descriptive fields.
                db.execute(
                    update(t.reshoot_tasks)
                    .where(t.reshoot_tasks.c.id == existing["id"])
                    .values(**{key: value for key, value in values.items() if key != "storyboard_id"})
                )
            else:
                db.execute(
                    update(t.reshoot_tasks)
                    .where(t.reshoot_tasks.c.id == existing["id"])
                    .values(status="pending", **values)
                )
        for node_id, row in rows.items():
            if node_id in specs or row["id"] == fulfilled_task_id:
                continue
            if row["status"] == "pending":
                # The node is covered now, so the task is done without a new upload.
                db.execute(
                    update(t.reshoot_tasks)
                    .where(t.reshoot_tasks.c.id == row["id"])
                    .values(status="completed", storyboard_id=storyboard_id)
                )
        if fulfilled_task_id:
            db.execute(
                update(t.reshoot_tasks)
                .where(t.reshoot_tasks.c.id == fulfilled_task_id,
                       t.reshoot_tasks.c.project_id == project_id)
                .values(status="completed", fulfilled_asset_id=fulfilled_asset_id,
                        storyboard_id=storyboard_id)
            )

    def persist_intent(db, project_id: str, parsed: narrative_ai.ParsedIntent, prompt_text: str) -> dict:
        c = t.project_intents.c
        revision = int(
            db.execute(select(func.max(c.revision)).where(c.project_id == project_id)).scalar() or 0
        ) + 1
        intent_id = str(uuid4())
        db.execute(
            insert(t.project_intents).values(
                id=intent_id, project_id=project_id, revision=revision, prompt_text=prompt_text,
                intent=parsed.intent.model_dump(mode="json"), provider=parsed.provider,
                model=parsed.model, is_mock=parsed.is_mock, created_at=t.now(),
            )
        )
        return {
            "id": intent_id, "project_id": project_id, "revision": revision,
            "prompt_text": prompt_text, "intent": parsed.intent.model_dump(mode="json"),
            "provider": parsed.provider, "model": parsed.model, "is_mock": parsed.is_mock,
        }

    def latest_intent(db, project_id: str):
        c = t.project_intents.c
        return db.execute(
            select(t.project_intents).where(c.project_id == project_id).order_by(c.revision.desc()).limit(1)
        ).mappings().first()

    def enriched_records(db, project_id: str, *, force: bool = False,
                         allow_vlm: bool = True) -> tuple[list, event_ai.EnrichmentResult]:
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

    # ------------------------------------------------------------------ Phase 3
    @router.post("/api/v1/projects/{project_id}/events/extract", response_model=EventExtractionResult)
    def extract_events(project_id: UUID, body: EventExtractRequest | None = None,
                       uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid, write=True)
        request = body or EventExtractRequest()
        pid = str(project_id)
        records, result = enriched_records(db, pid, force=request.force)
        events, groups = event_ai.build_event_clusters(
            records, project_id=project_id, window_hours=request.window_hours,
            embedding=providers.embedding,
        )
        source_hash = digest({"segments": [record.source_hash for record in records],
                              "window_hours": request.window_hours})
        db.execute(delete(t.life_events).where(t.life_events.c.project_id == pid))
        for event in events:
            db.execute(
                insert(t.life_events).values(
                    **event.to_dict(), source_hash=source_hash, created_at=t.now()
                )
            )
        return EventExtractionResult(
            project_id=project_id,
            segments=len(records),
            groups=groups,
            events=len(events),
            event_ids=[UUID(event.event_id) for event in events],
            event_types=[event.event_type for event in events],
            time_window_hours=request.window_hours,
            enriched_segments=result.enriched,
            skipped_segments=result.skipped,
            embedding_calls=result.embedding_calls,
            provider=result.provider,
            model=result.model,
        )

    @router.get("/api/v1/projects/{project_id}/events", response_model=LifeEventList)
    def list_events(project_id: UUID, event_type: str | None = Query(default=None, max_length=32),
                    mood: str | None = Query(default=None, max_length=32),
                    uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        events = load_events(db, str(project_id), event_type=event_type, mood=mood)
        return LifeEventList(
            items=[event.to_view() for event in events],
            total=len(events),
            event_type=event_type,
            mood=mood,
        )

    @router.post("/api/v1/projects/{project_id}/search", response_model=SemanticSearchResult)
    def search_events(project_id: UUID, body: SemanticSearchRequest,
                      uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        pid = str(project_id)
        records, _ = enriched_records(db, pid, allow_vlm=False)
        events = load_events(db, pid) if body.target in {"all", "events"} else []
        try:
            return event_ai.semantic_search(
                body.query,
                embedding=providers.embedding,
                segments=records,
                events=events,
                target=body.target,
                top_k=body.top_k,
                event_type=body.event_type,
                mood=body.mood,
            )
        except ProviderError as exc:
            raise RuleError("INVALID_ARGUMENT", str(exc)) from exc

    # ------------------------------------------------------------------ Phase 4
    @router.post("/api/v1/projects/{project_id}/shooting-checklist", response_model=ShootingChecklist)
    def shooting_checklist(project_id: UUID, body: ShootingChecklistRequest | None = None,
                           uid=Depends(user), db=Depends(db_session)):
        project = access(db, project_id, uid, write=True)
        request = body or ShootingChecklistRequest()
        theme = narrative_ai.infer_theme(request.user_intent or project["name"])
        return shooting_ai.build_checklist(
            project_id=project_id,
            theme=theme,
            style=None,
            mood=None,
            user_intent=request.user_intent,
            item_count=request.item_count,
            llm=providers.llm,
        )

    @router.post("/api/v1/projects/{project_id}/shooting/analyze-frame",
                 response_model=ShootingFrameAnalysis)
    async def analyze_frame(project_id: UUID, body: ShootingFrameRequest,
                            uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        pid = str(project_id)
        frame = _decode_frame_base64(body.frame_base64)
        try:
            analysis = await run_in_threadpool(
                advisor.analyze, pid, frame,
                active_task_title=body.active_task_title, client_ts_ms=body.client_ts_ms,
            )
        except ValueError as exc:
            raise RuleError("INVALID_ARGUMENT", f"Frame could not be decoded: {exc}") from exc
        if body.request_vlm_advice and advisor.try_begin_semantic(pid):
            try:
                analysis.semantic_advice = await run_in_threadpool(
                    advisor.semantic_advice, pid, frame,
                    active_task_id=body.active_task_id,
                    active_task_title=body.active_task_title,
                    fast=analysis.fast_track,
                )
            except ProviderError as exc:
                raise RuleError("DEPENDENCY_UNAVAILABLE", f"Semantic advice failed: {exc}") from exc
            finally:
                advisor.end_semantic(pid)
        return analysis

    @router.websocket("/ws/projects/{project_id}/shooting")
    async def shooting_socket(websocket: WebSocket, project_id: UUID):
        request_id = str(uuid4())
        with t.session(engine) as db:
            try:
                uid = socket_identity(websocket, db)
                access(db, project_id, uid)
            except RuleError as exc:
                await websocket.close(
                    code=WS_UNAUTHENTICATED if exc.code == "UNAUTHENTICATED" else WS_NOT_FOUND
                )
                return
        await websocket.accept()
        pid = str(project_id)
        await websocket.send_json({
            "type": "ready",
            "project_id": pid,
            "request_id": request_id,
            "throttle_seconds": advisor.throttle_seconds,
            "fast_track_budget_ms": shooting_ai.FAST_TRACK_BUDGET_MS,
        })

        async def deliver_semantic(frame: bytes, body: ShootingFrameRequest,
                                   fast: ShootingFrameAnalysis) -> None:
            try:
                advice = await run_in_threadpool(
                    advisor.semantic_advice, pid, frame,
                    active_task_id=body.active_task_id,
                    active_task_title=body.active_task_title,
                    fast=fast.fast_track,
                )
                await websocket.send_json(shooting_ai.semantic_message(advice, pid))
            except (ProviderError, ValueError) as exc:
                await safe_error("DEPENDENCY_UNAVAILABLE", f"Semantic advice failed: {exc}")
            except RuntimeError:
                # The socket went away while the VLM was thinking; nothing to report.
                pass
            finally:
                advisor.end_semantic(pid)

        async def safe_error(code: str, message: str) -> None:
            try:
                await websocket.send_json({
                    "type": "error",
                    "request_id": request_id,
                    "error": {"code": code, "message": message, "retryable": code == "DEPENDENCY_UNAVAILABLE",
                              "details": []},
                })
            except RuntimeError:
                pass

        background: set[asyncio.Task] = set()
        try:
            while True:
                try:
                    payload = await websocket.receive_json()
                except ValueError:
                    await safe_error("INVALID_ARGUMENT", "Frame message must be a JSON object")
                    continue
                if str(payload.get("type") or "frame") in {"close", "bye", "end"}:
                    break
                try:
                    body = ShootingFrameRequest.model_validate(payload)
                    frame = _decode_frame_base64(body.frame_base64)
                except ValidationError:
                    await safe_error("INVALID_ARGUMENT", "Frame message does not match the contract")
                    continue
                except RuleError as exc:
                    await safe_error(exc.code, str(exc))
                    continue
                try:
                    analysis = await run_in_threadpool(
                        advisor.analyze, pid, frame,
                        active_task_title=body.active_task_title, client_ts_ms=body.client_ts_ms,
                    )
                except ValueError as exc:
                    await safe_error("INVALID_ARGUMENT", f"Frame could not be decoded: {exc}")
                    continue
                # The fast track is always sent first: a slow VLM never delays it.
                await websocket.send_json(shooting_ai.frame_message(analysis))
                if body.request_vlm_advice and advisor.try_begin_semantic(pid):
                    task = asyncio.create_task(deliver_semantic(frame, body, analysis))
                    background.add(task)
                    task.add_done_callback(background.discard)
        except WebSocketDisconnect:
            pass
        finally:
            for task in list(background):
                task.cancel()
            advisor.reset(pid)

    def socket_identity(websocket: WebSocket, db):
        """Authenticate a WebSocket using ``?token=`` or a Bearer header."""
        token = websocket.query_params.get("token") or ""
        if not token:
            header = websocket.headers.get("authorization", "")
            token = header[7:] if header.startswith("Bearer ") else ""
        if not token:
            raise RuleError("UNAUTHENTICATED", "A valid access token is required")
        return authenticate(SimpleNamespace(headers={"Authorization": f"Bearer {token}"}), db)

    # ------------------------------------------------------------------ Phase 5
    @router.post("/api/v1/projects/{project_id}/intent", response_model=IntentParseResult)
    def parse_intent(project_id: UUID, body: IntentParseRequest,
                     uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid, write=True)
        try:
            parsed = narrative_ai.parse_intent(
                body.prompt_text, provider=providers.llm,
                target_duration_sec=body.target_duration_sec, style=body.style, mood=body.mood,
            )
        except ProviderError as exc:
            raise RuleError("INVALID_ARGUMENT", str(exc)) from exc
        row = persist_intent(db, str(project_id), parsed, body.prompt_text)
        return IntentParseResult(
            project_id=project_id,
            revision=row["revision"],
            intent=parsed.intent,
            provider=parsed.provider,
            model=parsed.model,
            is_mock=parsed.is_mock,
            latency_ms=parsed.latency_ms,
        )

    @router.post("/api/v1/projects/{project_id}/storyboard/generate", response_model=StoryboardView)
    def generate_storyboard(project_id: UUID, body: StoryboardGenerateRequest | None = None,
                            uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid, write=True)
        request = body or StoryboardGenerateRequest()
        pid = str(project_id)
        intent_row = latest_intent(db, pid)
        if request.prompt_override:
            try:
                parsed = narrative_ai.parse_intent(request.prompt_override, provider=providers.llm)
            except ProviderError as exc:
                raise RuleError("INVALID_ARGUMENT", str(exc)) from exc
            intent_row = persist_intent(db, pid, parsed, request.prompt_override)
        elif intent_row is None:
            raise RuleError("INVALID_ARGUMENT", "Parse a creative intent before generating a storyboard")
        intent = CreativeIntent.model_validate(intent_row["intent"])
        records, _ = enriched_records(db, pid)
        draft = narrative_ai.draft_storyboard(
            intent, records, embedding=providers.embedding, threshold=request.coverage_threshold
        )
        storyboard_id = save_storyboard(db, pid, intent_row["id"], draft)
        reconcile_tasks(db, pid, storyboard_id, draft)
        return storyboard_view(db, get_storyboard(db, pid, storyboard_id))

    @router.get("/api/v1/projects/{project_id}/storyboard", response_model=StoryboardView)
    def read_storyboard(project_id: UUID, uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        return storyboard_view(db, get_storyboard(db, str(project_id)))

    @router.get("/api/v1/projects/{project_id}/reshoot-tasks", response_model=list[ReshootTaskView])
    def list_reshoot_tasks(project_id: UUID, uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        return tasks_for(db, str(project_id))

    @router.patch("/api/v1/reshoot-tasks/{task_id}", response_model=ReshootTaskView)
    def update_reshoot_task(task_id: UUID, body: ReshootTaskUpdate,
                            uid=Depends(user), db=Depends(db_session)):
        row = get_task(db, task_id)
        access(db, row["project_id"], uid, write=True)
        db.execute(
            update(t.reshoot_tasks)
            .where(t.reshoot_tasks.c.id == str(task_id))
            .values(status=body.status)
        )
        return task_view(get_task(db, task_id))

    @router.post("/api/v1/reshoot-tasks/{task_id}/fulfill", response_model=ReshootFulfillResult)
    def fulfill_reshoot_task(task_id: UUID, body: ReshootFulfillRequest,
                             uid=Depends(user), db=Depends(db_session)):
        row = get_task(db, task_id)
        pid = str(row["project_id"])
        access(db, pid, uid, write=True)
        if row["status"] != "pending":
            raise RuleError("VERSION_CONFLICT", "Only a pending reshoot task can be fulfilled")
        asset_id = str(body.new_asset_id)
        asset = db.execute(
            select(t.assets.c.id).where(t.assets.c.project_id == pid, t.assets.c.id == asset_id)
        ).first()
        if not asset:
            raise RuleError("NOT_FOUND", "The uploaded asset is not part of this project")
        if not load_records(db, pid, asset_ids=[asset_id]):
            raise RuleError("INVALID_ARGUMENT", "The uploaded footage has no published segments yet")
        storyboard = get_storyboard(db, pid, row["storyboard_id"])
        intent_row = None
        if storyboard["intent_id"]:
            intent_row = db.execute(
                select(t.project_intents).where(
                    t.project_intents.c.project_id == pid,
                    t.project_intents.c.id == storyboard["intent_id"],
                )
            ).mappings().first()
        records, _ = enriched_records(db, pid)
        draft = narrative_ai.refresh_storyboard(
            NarrativeGraph.model_validate(storyboard["narrative_graph"]),
            records,
            embedding=providers.embedding,
            threshold=float(storyboard["coverage_threshold"]),
            intent=CreativeIntent.model_validate(intent_row["intent"]) if intent_row else None,
        )
        node = next((item for item in draft.graph.nodes if item.node_id == row["node_id"]), None)
        if node is None:
            raise RuleError("INVALID_ARGUMENT", "The storyboard no longer contains this node")
        if node.coverage_score < draft.threshold:
            raise RuleError(
                "INVALID_ARGUMENT",
                f"New footage still does not cover the {row['node_stage']} node: {node.missing_reason}",
            )
        storyboard_id = save_storyboard(db, pid, storyboard["intent_id"], draft)
        reconcile_tasks(
            db, pid, storyboard_id, draft,
            fulfilled_task_id=str(task_id), fulfilled_asset_id=asset_id,
        )
        return ReshootFulfillResult(
            previous_coverage=float(storyboard["overall_coverage"]),
            new_coverage=draft.coverage.overall_coverage,
            task=task_view(get_task(db, task_id)),
            storyboard=storyboard_view(db, get_storyboard(db, pid, storyboard_id)),
        )

    return router
