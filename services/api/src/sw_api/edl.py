"""Phase 7 routes: EDL versions, partial replanning, diffs, rollback and rendering.

Route order matters: ``/edl/diff`` is registered **before** ``/edl/{version}`` so the
literal segment is not swallowed by the version converter. Every route reuses the JWT
dependency, the project-ownership closure and the ``ErrorEnvelope`` shell, so a foreign
project is indistinguishable from a missing one (both 404).

Immutability contract: a new document never edits an existing row. Manual tweaks,
replans and rollbacks all append ``max(version) + 1``; ``parent_version`` records where
the content came from, which makes the chain auditable and rollback reversible.
"""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import jwt
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy import func, insert, select, update

from sw_ai import bgm_library
from sw_ai import edl_engine
from sw_ai.events import quality_from_signals
from sw_ai.renderer import RenderOutcome, TTSProvider, render_edl
from sw_contracts.director import (
    EDLDiffResponse,
    EDLDocument,
    EDLManualUpdateRequest,
    EDLNaturalLanguageEditRequest,
    EDLPartialReplanResponse,
    EDLRenderRequest,
    EDLRenderResponse,
    EDLRollbackResponse,
    EDLVersionDetail,
    EDLVersionSummary,
    ReviewReport,
)
from sw_contracts.validation import RuleError
from sw_worker.media_jobs import object_path

from . import db as t
from .auth import ScopedTokenResponse
from .bgm import library_rows, seed_library

#: Sub-directory of the artifact root that receives rendered MP4 files.
RENDER_SUBDIR = "renders"
VIDEO_TOKEN_AUDIENCE = "shadowweave-edl-video"
VIDEO_TOKEN_TTL = timedelta(minutes=15)
MP4_CONTENT = {"video/mp4": {"schema": {"type": "string", "format": "binary"}}}


def project_segments(db, project_id: str) -> dict[str, dict]:
    """Every active published segment of a project with its render key and quality."""
    segments, observations, catalog, assets, objects = (
        t.segments, t.media_observations, t.media_catalog, t.assets, t.objects,
    )
    rows = db.execute(
        select(
            segments.c.id, segments.c.asset_id, segments.c.in_ms, segments.c.out_ms,
            catalog.c.name, observations.c.transcript, observations.c.signals,
            objects.c.storage_key,
        )
        .select_from(
            segments
            .join(observations, (observations.c.segment_id == segments.c.id)
                  & (observations.c.project_id == segments.c.project_id))
            .join(catalog, (catalog.c.asset_id == segments.c.asset_id)
                  & (catalog.c.project_id == segments.c.project_id))
            .join(assets, (assets.c.id == segments.c.asset_id)
                  & (assets.c.project_id == segments.c.project_id))
            .join(objects, (objects.c.id == assets.c.original_object_id)
                  & (objects.c.project_id == assets.c.project_id))
        )
        .where(segments.c.project_id == project_id,
               catalog.c.active_analysis_id == segments.c.analysis_run_id)
        .order_by(assets.c.created_at, segments.c.asset_id, segments.c.in_ms)
    ).mappings().all()
    result: dict[str, dict] = {}
    for index, row in enumerate(rows):
        signals = dict(row["signals"] or {})
        transcript = row["transcript"]
        if isinstance(transcript, list):
            text = " ".join(str(item.get("text") or "") for item in transcript if item)
        else:
            text = str(transcript or "")
        result[str(row["id"])] = {
            "id": str(row["id"]),
            "asset_id": str(row["asset_id"]),
            "asset_key": str(row["storage_key"]),
            "start_sec": round(int(row["in_ms"]) / 1000.0, 3),
            "end_sec": round(int(row["out_ms"]) / 1000.0, 3),
            "caption": str(row["name"] or ""),
            "transcript": text[:500],
            "quality_score": quality_from_signals(signals),
            "segment_index": index,
            "tags": [],
        }
    return result


def edl_routes(engine, db_session, user, authenticate, access, providers, artifact_dir: Path,
               tts: TTSProvider, *, jwt_secret: str) -> APIRouter:
    router = APIRouter(tags=["edl"])
    root = Path(artifact_dir)

    # ------------------------------------------------------------------ helpers
    def load_version(db, project_id: str, version: int):
        row = db.execute(
            select(t.edl_versions).where(
                t.edl_versions.c.project_id == project_id,
                t.edl_versions.c.version == int(version),
            )
        ).mappings().first()
        if not row:
            raise RuleError("NOT_FOUND", f"EDL 版本 v{version} 不存在")
        return row

    def rendered_video(db, project_id: UUID, version: int, uid: str) -> Path:
        access(db, project_id, uid)
        row = load_version(db, str(project_id), version)
        if row["render_status"] != "completed" or not row["output_video_path"]:
            raise RuleError("NOT_FOUND", f"EDL 版本 v{version} 尚未生成成片")
        folder = root.resolve() / RENDER_SUBDIR / str(project_id)
        path = (root / row["output_video_path"]).resolve()
        if not path.is_relative_to(folder) or not path.is_file():
            raise RuleError("NOT_FOUND", f"EDL 版本 v{version} 的成片文件不可用")
        return path

    def version_or_latest(db, project_id: str, version: int | None):
        if version is None:
            row = db.execute(
                select(t.edl_versions)
                .where(t.edl_versions.c.project_id == project_id)
                .order_by(t.edl_versions.c.version.desc())
                .limit(1)
            ).mappings().first()
            if not row:
                raise RuleError("NOT_FOUND", "项目尚未生成任何 EDL 版本")
            return row
        return load_version(db, project_id, int(version))

    def next_version(db, project_id: str) -> int:
        c = t.edl_versions.c
        return int(
            db.execute(select(func.max(c.version)).where(c.project_id == project_id)).scalar()
            or 0
        ) + 1

    def document(row) -> EDLDocument:
        try:
            return EDLDocument.model_validate(row["edl_json"] or {})
        except ValidationError as exc:
            raise RuleError("INVALID_ARGUMENT", "Saved EDL does not match the contract") from exc

    def summary(row) -> EDLVersionSummary:
        payload = dict(row["edl_json"] or {})
        review = row["review_report_json"] or {}
        return EDLVersionSummary(
            id=UUID(str(row["id"])),
            project_id=UUID(str(row["project_id"])),
            version=int(row["version"]),
            parent_version=row["parent_version"],
            change_summary=str(row["change_summary"] or ""),
            render_status=row["render_status"],
            output_video_path=row["output_video_path"],
            total_duration_sec=float(payload.get("total_duration_sec") or 0.0),
            video_clip_count=len(payload.get("video_tracks") or []),
            subtitle_count=len(payload.get("subtitle_tracks") or []),
            audio_track_count=len(payload.get("audio_tracks") or []),
            review_passed=(bool(review.get("passed")) if isinstance(review, dict) and review else None),
            created_at=row["created_at"],
        )

    def detail(row) -> EDLVersionDetail:
        review = (
            ReviewReport.model_validate(row["review_report_json"])
            if row["review_report_json"]
            else None
        )
        return EDLVersionDetail(
            **summary(row).model_dump(),
            edl=document(row),
            review_report=review,
        )

    def validate(db, project_id: str, edl: EDLDocument) -> EDLDocument:
        segments, assets, objects = t.segments, t.assets, t.objects
        rows = db.execute(
            select(segments.c.id, segments.c.asset_id, segments.c.in_ms, segments.c.out_ms,
                   objects.c.storage_key)
            .select_from(
                segments.join(assets, (assets.c.id == segments.c.asset_id)
                              & (assets.c.project_id == segments.c.project_id))
                .join(objects, (objects.c.id == assets.c.original_object_id)
                      & (objects.c.project_id == assets.c.project_id))
            )
            .where(segments.c.project_id == project_id,
                   segments.c.id.in_({clip.segment_id for clip in edl.video_tracks}))
        ).mappings()
        source_rows = {
            row["id"]: {
                "asset_id": row["asset_id"],
                "asset_key": row["storage_key"],
                "start_sec": row["in_ms"] / 1000,
                "end_sec": row["out_ms"] / 1000,
            }
            for row in rows
        }
        bgm = t.bgm_tracks.c
        bgm_ids = {audio.bgm_track_id for audio in edl.audio_tracks if audio.bgm_track_id}
        bgm_keys = dict(db.execute(
            select(bgm.id, bgm.storage_path).where(bgm.id.in_(bgm_ids))
        ).all()) if bgm_ids else {}
        return edl_engine.validate_edl(edl, segments=source_rows, bgm_keys=bgm_keys)

    def node_titles(db, project_id: str) -> dict[str, str]:
        row = db.execute(
            select(t.storyboards.c.narrative_graph)
            .where(t.storyboards.c.project_id == project_id)
            .order_by(t.storyboards.c.version.desc())
            .limit(1)
        ).first()
        titles: dict[str, str] = {}
        for node in (row[0] if row else {} or {}).get("nodes") or []:
            node_id = str(node.get("node_id") or "")
            if node_id:
                titles[node_id] = str(node.get("stage") or "") + "·" + str(node.get("title") or "")
        return titles

    def insert_version(db, project_id: str, *, version: int, parent: int | None, summary_text: str,
                       edl: EDLDocument, review: dict | None) -> str:
        version_id = str(uuid4())
        t.insert_version(
            db,
            insert(t.edl_versions).values(
                id=version_id,
                project_id=project_id,
                version=version,
                parent_version=parent,
                change_summary=summary_text[:2000],
                edl_json=edl.model_dump(mode="json"),
                review_report_json=review,
                render_status="pending",
                output_video_path=None,
                created_at=t.now(),
            )
        )
        return version_id

    def resolver():
        def resolve(key: str) -> Path | None:
            try:
                path = object_path(root, key)
            except RuleError:
                return None
            return path if path.is_file() else None

        return resolve

    # ------------------------------------------------------------------ versions
    @router.get("/api/v1/projects/{project_id}/edl/versions", response_model=list[EDLVersionSummary])
    def list_versions(project_id: UUID, uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        rows = db.execute(
            select(t.edl_versions)
            .where(t.edl_versions.c.project_id == str(project_id))
            .order_by(t.edl_versions.c.version.desc())
        ).mappings().all()
        return [summary(row) for row in rows]

    # Registered before ``/{version}`` so "diff" is never parsed as a version number.
    @router.get("/api/v1/projects/{project_id}/edl/diff", response_model=EDLDiffResponse)
    def diff_versions(project_id: UUID, v1: int = Query(ge=1), v2: int = Query(ge=1),
                      uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        pid = str(project_id)
        left, right = load_version(db, pid, v1), load_version(db, pid, v2)
        return edl_engine.diff_edl(document(left), document(right), v1=v1, v2=v2)

    @router.get("/api/v1/projects/{project_id}/edl/{version}", response_model=EDLVersionDetail)
    def read_version(project_id: UUID, version: int, uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid)
        return detail(load_version(db, str(project_id), version))

    @router.post("/api/v1/projects/{project_id}/edl/{version}/video-token",
                 response_model=ScopedTokenResponse)
    def issue_video_token(project_id: UUID, version: int, uid=Depends(user), db=Depends(db_session)):
        """Issue a short-lived JWT for native browser video elements."""
        rendered_video(db, project_id, version, uid)
        current = t.now()
        token = jwt.encode(
            {
                "sub": uid,
                "aud": VIDEO_TOKEN_AUDIENCE,
                "iss": "shadowweave",
                "iat": current,
                "exp": current + VIDEO_TOKEN_TTL,
                "project_id": str(project_id),
                "version": version,
            },
            jwt_secret,
            algorithm="HS256",
        )
        return {"token": token, "expires_in": int(VIDEO_TOKEN_TTL.total_seconds())}

    @router.get(
        "/api/v1/projects/{project_id}/edl/{version}/video",
        response_class=FileResponse,
        openapi_extra={"security": [{"BearerAuth": []}, {}]},
        responses={
            200: {"content": MP4_CONTENT},
            206: {"description": "Partial Content", "content": MP4_CONTENT},
        },
    )
    def read_video(project_id: UUID, version: int, request: Request,
                   token: str | None = None, db=Depends(db_session, scope="function")):
        """Stream the rendered MP4 with an access token or a scoped playback JWT."""
        if "authorization" in request.headers or token is None:
            uid = authenticate(request, db)
        else:
            try:
                claims = jwt.decode(
                    token, jwt_secret, algorithms=["HS256"],
                    audience=VIDEO_TOKEN_AUDIENCE, issuer="shadowweave",
                    options={"require": ["sub", "exp"]},
                )
                uid = str(UUID(claims["sub"]))
            except (jwt.PyJWTError, ValueError):
                raise RuleError("UNAUTHENTICATED", "A valid playback token is required") from None
            if claims.get("project_id") != str(project_id) or claims.get("version") != version:
                raise RuleError("NOT_FOUND", "Rendered video not found")
        return FileResponse(
            rendered_video(db, project_id, version, uid),
            media_type="video/mp4",
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @router.patch("/api/v1/projects/{project_id}/edl/{version}", response_model=EDLVersionDetail)
    def patch_version(project_id: UUID, version: int, body: EDLManualUpdateRequest,
                      uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid, write=True)
        pid = str(project_id)
        base = load_version(db, pid, version)
        validated = validate(db, pid, body.edl)
        new_version = next_version(db, pid)
        insert_version(
            db, pid, version=new_version, parent=int(version),
            summary_text=(body.change_summary or "").strip()
            or f"前端时间轴手动微调（基于 v{version}）",
            edl=validated, review=base["review_report_json"],
        )
        return detail(load_version(db, pid, new_version))

    # ------------------------------------------------------------- partial replan
    @router.post(
        "/api/v1/projects/{project_id}/edl/nl-edit", response_model=EDLPartialReplanResponse
    )
    def natural_language_edit(project_id: UUID, body: EDLNaturalLanguageEditRequest,
                              uid=Depends(user), db=Depends(db_session)):
        access(db, project_id, uid, write=True)
        pid = str(project_id)
        instruction = body.instruction.strip()
        if not instruction:
            raise RuleError("INVALID_ARGUMENT", "自然语言修改指令不能为空")
        started = time.perf_counter()

        base = version_or_latest(db, pid, body.base_version)
        base_edl = validate(db, pid, document(base))
        segments = project_segments(db, pid)
        if not segments:
            raise RuleError("INVALID_ARGUMENT", "项目内没有可用片段，无法进行局部重规划")

        intent = edl_engine.resolve_intent(
            instruction,
            node_order=base_edl.node_order(),
            llm=providers.llm,
            node_summary="；".join(f"{k}:{v}" for k, v in node_titles(db, pid).items())[:800],
        )
        if not intent.has_intent():
            raise RuleError(
                "INVALID_ARGUMENT",
                "无法从指令中解析出可执行的修改（请说明位置、换镜头 / 改字幕 / 节奏 / 配乐）",
            )

        bgm_track = None
        bgm_before = None
        if intent.bgm_mood:
            seed_library(db)
            matches = bgm_library.recommend(
                library_rows(db), mood=intent.bgm_mood, limit=1
            )
            if matches:
                bgm_track = matches[0].track
                current = next(
                    (
                        item
                        for item in base_edl.audio_tracks
                        if item.track_type == "bgm" and item.bgm_track_id
                    ),
                    None,
                )
                if current is not None:
                    previous = db.execute(
                        select(t.bgm_tracks.c.title).where(
                            t.bgm_tracks.c.id == str(current.bgm_track_id)
                        )
                    ).scalar()
                    bgm_before = str(previous) if previous else None

        new_version = next_version(db, pid)
        outcome = edl_engine.apply_replan(
            base_edl,
            base_version=int(base["version"]),
            new_version=new_version,
            instruction=instruction,
            intent=intent,
            segments=list(segments.values()),
            node_titles=node_titles(db, pid),
            bgm_track=bgm_track,
            bgm_before_title=bgm_before,
        )
        candidate = validate(db, pid, outcome.edl)
        elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
        insert_version(
            db, pid, version=new_version, parent=int(base["version"]),
            summary_text=outcome.change_summary, edl=candidate,
            review=base["review_report_json"],
        )
        db.execute(
            insert(t.agent_runs).values(
                id=str(uuid4()),
                project_id=pid,
                thread_id=f"edl-replan-{uuid4().hex[:16]}",
                agent_name="editor",
                step_index=0,
                status="completed",
                decision_summary=(
                    f"局部重规划 v{base['version']} → v{new_version}：改写 "
                    f"{len(outcome.affected_node_ids)} 个节点"
                    f"（{', '.join(outcome.affected_node_ids) or '无'}），锁定 "
                    f"{len(outcome.preserved_node_ids)} 个节点，耗时 {elapsed_ms}ms。"
                )[:4000],
                payload_json={
                    "operation": "partial_replan",
                    "instruction": instruction,
                    "base_version": int(base["version"]),
                    "new_version": new_version,
                    "affected_node_ids": outcome.affected_node_ids,
                    "preserved_node_ids": outcome.preserved_node_ids,
                    "replaced_node_ids": outcome.replaced_node_ids,
                    "rewritten_subtitle_node_ids": outcome.rewritten_subtitle_node_ids,
                    "replan_duration_ms": elapsed_ms,
                    "bgm_mood": intent.bgm_mood,
                    "bgm_from": outcome.bgm_before,
                    "bgm_to": outcome.bgm_after,
                    "llm_used": intent.llm_used,
                },
                duration_ms=elapsed_ms,
                created_at=t.now(),
            )
        )
        return EDLPartialReplanResponse(
            base_version=int(base["version"]),
            new_version=new_version,
            affected_node_ids=outcome.affected_node_ids,
            preserved_node_ids=outcome.preserved_node_ids,
            replan_duration_ms=elapsed_ms,
            change_summary=outcome.change_summary,
            edl_version=new_version,
        )

    # ------------------------------------------------------------------ rollback
    @router.post(
        "/api/v1/projects/{project_id}/edl/{version}/rollback",
        response_model=EDLRollbackResponse,
    )
    def rollback_version(project_id: UUID, version: int, uid=Depends(user),
                         db=Depends(db_session)):
        access(db, project_id, uid, write=True)
        pid = str(project_id)
        target = load_version(db, pid, version)
        validated = validate(db, pid, edl_engine.copy_document(document(target)))
        new_version = next_version(db, pid)
        change_summary = (
            f"回滚到历史版本 v{target['version']}（父版本 v{target['version']}）：复制 "
            f"{len(validated.video_tracks)} 个镜头 / {len(validated.subtitle_tracks)} 条字幕 / "
            f"{len(validated.audio_tracks)} 条音轨，原历史版本保持不变。"
        )
        insert_version(
            db, pid, version=new_version, parent=int(target["version"]),
            summary_text=change_summary, edl=validated, review=target["review_report_json"],
        )
        row = load_version(db, pid, new_version)
        return EDLRollbackResponse(
            target_version=int(target["version"]),
            new_version=new_version,
            parent_version=int(target["version"]),
            change_summary=change_summary,
            edl_version=summary(row),
            created_at=row["created_at"],
        )

    # -------------------------------------------------------------------- render
    @router.post(
        "/api/v1/projects/{project_id}/edl/{version}/render",
        response_model=EDLRenderResponse,
        openapi_extra={"security": [{"BearerAuth": []}]},
    )
    def render_version(project_id: UUID, version: int, request: Request,
                       body: EDLRenderRequest | None = None):
        pid = str(project_id)
        with t.session(engine) as db:
            access(db, project_id, authenticate(request, db), write=True)
            row = load_version(db, pid, version)
            edl = validate(db, pid, document(row))
            if not (body or EDLRenderRequest()).sync:
                return EDLRenderResponse(
                    version=version, render_status=row["render_status"],
                    output_video_path=row["output_video_path"], method="deferred",
                    message="未安排异步渲染，请使用 sync=true 渲染",
                )
            version_id = row["id"]
            version_row = t.edl_versions.c
            claimed = db.execute(
                update(t.edl_versions)
                .where(version_row.id == version_id, version_row.render_status != "rendering")
                .values(render_status="rendering", output_video_path=None)
            )
            if claimed.rowcount != 1:
                raise RuleError("VERSION_CONFLICT", "此 EDL 版本正在渲染")

        folder = root / RENDER_SUBDIR / pid
        output_path = folder / f"v{version}_{uuid4().hex[:8]}.mp4"
        workdir = folder / f"work-{uuid4().hex[:8]}"
        relative = None
        try:
            outcome: RenderOutcome = render_edl(
                edl, output_path=output_path, workdir=workdir,
                resolve=resolver(), tts=tts,
            )
            relative = (Path(RENDER_SUBDIR) / pid / output_path.name).as_posix()
        finally:
            with t.session(engine) as db:
                db.execute(
                    update(t.edl_versions)
                    .where(t.edl_versions.c.id == version_id)
                    .values(render_status="completed" if relative else "failed",
                            output_video_path=relative)
                )
            _cleanup(workdir)

        return EDLRenderResponse(
            version=int(version),
            render_status="completed",
            output_video_path=relative,
            duration_sec=outcome.elapsed_sec,
            method=outcome.method,
            srt_generated=bool(outcome.srt_content),
            message=(
                f"渲染完成（{outcome.method}）：{outcome.video_bytes} 字节 / "
                f"{outcome.rendered_clips} 个镜头 / {outcome.voiceover_count} 条旁白"
            ),
        )

    return router


def _cleanup(workdir: Path) -> None:
    """Remove the temporary render workspace (never the rendered MP4 itself)."""
    if not workdir.exists():
        return
    for item in sorted(workdir.rglob("*"), reverse=True):
        try:
            item.unlink() if item.is_file() else item.rmdir()
        except OSError:  # pragma: no cover - best effort cleanup
            continue
    try:
        workdir.rmdir()
    except OSError:  # pragma: no cover - best effort cleanup
        pass


__all__ = ["RENDER_SUBDIR", "edl_routes", "project_segments"]
