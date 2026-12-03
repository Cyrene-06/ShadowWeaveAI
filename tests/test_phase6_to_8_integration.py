"""Phase 6-8 integration: LangGraph director, EDL versions/render and metrics.

These tests run the real FastAPI app on SQLite, the real ``sw_ai`` engines (mock
providers, deterministic output), the real ``langgraph`` state machine and the real
Alembic chain. Media rows are inserted directly, and only the render test writes an
actual MP4, because producing video would otherwise only test OpenCV, not the logic.
"""

import wave
from pathlib import Path
from runpy import run_path
from uuid import uuid4

import cv2
import numpy as np
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, insert, select, text

from sw_ai import director_graph
from sw_ai.bgm_library import seed_rows
from sw_ai.edl_engine import compose_edl
from sw_ai.events import SegmentRecord
from sw_ai.narrative import draft_storyboard, parse_intent
from sw_ai.providers import MockEmbeddingProvider
from sw_ai.renderer import (
    MockTTSProvider,
    build_ffmpeg_command,
    generate_srt,
    render_edl,
)
from sw_api import db as tables
from sw_api.app import create_app
from sw_contracts import digest
from sw_contracts.director import (
    EDLDocument,
    ReviewReport,
    SubtitleTrackItem,
)

ROOT = Path(__file__).resolve().parents[1]
PHASE_SIX_TABLES = ("bgm_tracks", "agent_runs", "edl_versions")


# --------------------------------------------------------------------- fixtures
@pytest.fixture
def api(tmp_path):
    app = create_app("sqlite:///" + (tmp_path / "db.sqlite3").as_posix(), tmp_path / "artifacts", False)
    tables.metadata.create_all(app.state.engine)
    with TestClient(app) as client:
        yield client, app
    app.state.engine.dispose()


def register(client, email=None):
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": email or (uuid4().hex + "@example.test"),
            "password": "phase-six-test-password",
            "display_name": "Tester",
            "client_kind": "mobile",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return body, {"Authorization": "Bearer " + body["access_token"]}


def project(client, headers, name="毕业旅行", scenario="travel"):
    response = client.post(
        "/api/v1/projects",
        headers={**headers, "Idempotency-Key": uuid4().hex},
        json={"name": name, "scenario": scenario},
    )
    assert response.status_code == 201, response.text
    return response.json()


def write_video(path: Path, *, seconds=8.0, fps=10, width=160, height=120, tone=40):
    """Write a small but genuinely decodable MP4 (needed by the renderer)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    assert writer.isOpened()
    try:
        for index in range(int(seconds * fps)):
            frame = np.full((height, width, 3), (tone + index * 3) % 255, dtype=np.uint8)
            writer.write(frame)
    finally:
        writer.release()


def seed_clip(app, project_id, name, segments, *, brightness=0.6, sharpness=320.0,
              write_media=False):
    """Insert one already-analyzed video with published segments (no ffmpeg needed)."""
    asset_id, object_id, job_id, run_id = (str(uuid4()) for _ in range(4))
    checksum = digest({"project": project_id, "name": name})
    duration = max(out for _, _, out in segments)
    key = f"original/{project_id}/{object_id}.mp4"
    with tables.session(app.state.engine) as db:
        db.execute(insert(tables.objects).values(
            id=object_id, project_id=project_id, storage_key=key,
            sha256=checksum, size_bytes=2048,
        ))
        db.execute(insert(tables.assets).values(
            id=asset_id, project_id=project_id, original_object_id=object_id, media_type="video",
            duration_ms=duration, sha256=checksum, license_info={"source_and_rights": "synthetic"},
        ))
        db.execute(insert(tables.jobs).values(id=job_id, project_id=project_id, state="succeeded"))
        db.execute(insert(tables.analyses).values(
            id=run_id, project_id=project_id, asset_id=asset_id, root_job_id=job_id,
            state="succeeded", config_hash=digest({"fixture": True}),
            config_snapshot={"fixture": True},
        ))
        db.execute(insert(tables.media_catalog).values(
            asset_id=asset_id, project_id=project_id, sha256=checksum, name=name,
            latest_generation=1, active_analysis_id=run_id,
        ))
        db.execute(insert(tables.media_runs).values(
            id=run_id, project_id=project_id, asset_id=asset_id, job_id=job_id, generation=1,
            enqueued_ms=0, stage="succeeded", attempts=1, finished_ms=5,
        ))
        for label, in_ms, out_ms in segments:
            segment_id = str(uuid4())
            db.execute(insert(tables.segments).values(
                id=segment_id, project_id=project_id, asset_id=asset_id, analysis_run_id=run_id,
                in_ms=in_ms, out_ms=out_ms,
            ))
            db.execute(insert(tables.media_observations).values(
                segment_id=segment_id, project_id=project_id, frame_ms=in_ms + 400,
                frame_key=f"derived/{project_id}/{segment_id}.jpg",
                transcript=[{"in_ms": in_ms, "out_ms": out_ms, "text": label}],
                signals={"brightness": brightness, "sharpness": sharpness},
            ))
    if write_media:
        from sw_worker.media_jobs import object_path

        write_video(object_path(app.state.artifact_dir, key), tone=40 + len(name) * 7)
    return asset_id


TRIP_CLIPS = (
    ("出发的车站.mp4", "清晨的车站，行李箱轮子滚动，人物回头挥手"),
    ("海边聚会.mp4", "傍晚的海边，朋友们光脚在沙滩上奔跑，浪花漫过脚背"),
    ("朋友聚会.mp4", "室内暖光下朋友们举杯相碰，桌上摆满食物"),
    ("图书馆自习.mp4", "安静的图书馆自习区，人物低头翻书"),
    ("毕业典礼.mp4", "毕业典礼上，身穿学士服的同学把帽子高高抛起，随后拥抱合影"),
    ("返程夕阳.mp4", "返程的车窗外，夕阳慢慢落下，城市灯火亮起"),
    ("校园操场.mp4", "校园操场上，同学们在跑道上奔跑训练"),
)


def trip_fixtures(app, project_id, *, limit=7, write_media=False):
    for name, transcript in TRIP_CLIPS[:limit]:
        seed_clip(app, project_id, name, [(transcript, 0, 6000)], write_media=write_media)


def agent_run(client, headers, project_id, **body):
    payload = {"prompt": "三十秒毕业旅行纪念短片，要有出发、海边、朋友和毕业典礼", **body}
    response = client.post(f"/api/v1/projects/{project_id}/agents/run", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def edl_of(client, headers, project_id, version):
    response = client.get(f"/api/v1/projects/{project_id}/edl/{version}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


# --------------------------------------------------------------------- phase 6 BGM
def test_bgm_library_seeds_six_moods_and_recommends(api):
    client, app = api
    _, headers = register(client)

    listing = client.get("/api/v1/bgm", headers=headers)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["total"] == len(seed_rows()) == 12
    assert {tag for item in body["items"] for tag in item["mood_tags"]} == {
        "warm", "nostalgic", "upbeat", "cinematic", "calm", "emotional"
    }
    assert all(item["license_note"] and item["storage_path"].startswith("bgm/") for item in body["items"])
    assert {item["energy_level"] for item in body["items"]} == {"low", "medium", "high"}

    # Seeding is idempotent: a second listing must not duplicate the library.
    again = client.get("/api/v1/bgm", headers=headers).json()
    assert again["total"] == 12
    with tables.session(app.state.engine) as db:
        assert db.execute(select(tables.bgm_tracks)).mappings().all().__len__() == 12

    nostalgic = client.get("/api/v1/bgm", headers=headers, params={"mood": "nostalgic"}).json()
    assert nostalgic["total"] == 2
    assert all("nostalgic" in item["mood_tags"] for item in nostalgic["items"])
    assert nostalgic["mood"] == "nostalgic"

    recommended = client.get(
        "/api/v1/bgm/recommend", headers=headers,
        params={"mood": "cinematic", "energy_level": "high", "limit": 2},
    )
    assert recommended.status_code == 200, recommended.text
    payload = recommended.json()
    assert payload["mood"] == "cinematic" and payload["energy_level"] == "high"
    assert payload["items"][0]["track"]["title"] == "山海史诗"
    assert payload["items"][0]["score"] > payload["items"][1]["score"]
    assert {"mood", "energy"} <= set(payload["items"][0]["matched"])

    bad = client.get("/api/v1/bgm", headers=headers, params={"mood": "angry"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert client.get("/api/v1/bgm").status_code == 401


# ------------------------------------------------------------------- phase 6 graph
def test_agent_workflow_pauses_resumes_and_aborts(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    trip_fixtures(app, pid)

    paused = agent_run(client, headers, pid)
    assert paused["status"] == "waiting_confirmation"
    assert paused["edl_version"] is None and paused["review_report"] is None
    assert paused["pending_reshoot_count"] >= 1
    thread = paused["thread_id"]
    assert [log["agent_name"] for log in paused["decision_logs"]] == [
        "director", "vision", "writer", "camera", "human_confirmation"
    ]
    assert [log["step_index"] for log in paused["decision_logs"]] == list(range(5))
    assert paused["decision_logs"][-1]["status"] == "waiting_confirmation"
    assert paused["decision_logs"][-1]["payload"]["pending_reshoot_count"] >= 1

    runs = client.get(f"/api/v1/projects/{pid}/agents/runs", headers=headers,
                      params={"thread_id": thread}).json()
    assert [row["agent_name"] for row in runs] == [log["agent_name"] for log in paused["decision_logs"]]
    assert runs[0]["payload"]["intent"]["theme"].startswith("毕业旅行")
    assert runs[1]["payload"]["segments"] == 7
    assert runs[2]["payload"]["nodes"] and runs[2]["payload"]["storyboard_version"] == 1
    assert runs[3]["payload"]["needs_confirmation"] is True

    # Confirming twice is impossible: the waiting row was settled.
    assert client.post(f"/api/v1/projects/{pid}/agents/{thread}/confirm", headers=headers,
                       json={"action": "abort"}).json()["status"] == "aborted"
    duplicate = client.post(f"/api/v1/projects/{pid}/agents/{thread}/confirm", headers=headers,
                            json={"action": "continue"})
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "VERSION_CONFLICT"

    # A second run pauses again, and ``continue`` resumes from the editor node.
    paused_again = agent_run(client, headers, pid)
    thread = paused_again["thread_id"]
    resumed = client.post(f"/api/v1/projects/{pid}/agents/{thread}/confirm", headers=headers,
                          json={"action": "continue", "note": "缺口可以跳过"})
    assert resumed.status_code == 200, resumed.text
    result = resumed.json()
    assert result["status"] in {"completed", "failed"}
    assert result["edl_version"] == 1
    assert result["review_report"] is not None
    names = [log["agent_name"] for log in result["decision_logs"]]
    # The resume graph never re-runs director / vision / writer / camera.
    assert names == [
        "director", "vision", "writer", "camera", "human_confirmation",
        "editor", "audio", "reviewer",
    ]
    assert names.count("editor") == 1

    versions = client.get(f"/api/v1/projects/{pid}/edl/versions", headers=headers).json()
    assert [row["version"] for row in versions] == [1]
    assert versions[0]["parent_version"] is None
    assert versions[0]["rendered_status" if False else "render_status"] == "pending"
    detail = edl_of(client, headers, pid, 1)
    edl = detail["edl"]
    assert len(edl["video_tracks"]) >= 4
    storyboard = client.get(f"/api/v1/projects/{pid}/storyboard", headers=headers).json()
    assert {clip["narrative_node_id"] for clip in edl["video_tracks"]} == {
        node["node_id"] for node in storyboard["narrative_graph"]["nodes"]
    }
    assert edl["subtitle_tracks"] and edl["audio_tracks"]
    bgm_tracks = [item for item in edl["audio_tracks"] if item["track_type"] == "bgm"]
    assert bgm_tracks and all(item["bgm_track_id"] and item["duck_under_voiceover"] for item in bgm_tracks)
    assert all(clip["reason"] for clip in edl["video_tracks"])
    assert round(edl["total_duration_sec"], 3) == round(
        edl["video_tracks"][-1]["timeline_out"], 3
    )


def test_review_rejection_retries_at_most_twice(api, monkeypatch):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    trip_fixtures(app, pid, limit=4)

    calls = {"count": 0}
    real = director_graph.evaluate_edl

    def always_fails(*args, **kwargs):
        calls["count"] += 1
        report = real(*args, **kwargs)
        return report.model_copy(
            update={
                "passed": False,
                "overall_score": 41.0,
                "issues": ["构图不够电影感"],
                "suggestions": ["替换镜头"],
            }
        )

    monkeypatch.setattr(director_graph, "evaluate_edl", always_fails)
    result = agent_run(client, headers, pid, auto_skip_missing=True)

    assert result["status"] == "failed"
    assert result["review_report"]["passed"] is False
    assert calls["count"] == director_graph.MAX_REVIEW_RETRIES + 1 == 3
    names = [log["agent_name"] for log in result["decision_logs"]]
    assert names.count("reviewer") == 3
    assert names.count("editor") == 3
    assert result["edl_version"] == 1

    editor_steps = [log for log in result["decision_logs"] if log["agent_name"] == "editor"]
    assert [log["payload"]["retry_count"] for log in editor_steps] == [0, 1, 2]
    assert "第 2 次重试" in editor_steps[-1]["decision_summary"]


# --------------------------------------------------------------------- phase 7
def test_partial_replan_locks_unaffected_nodes(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    trip_fixtures(app, pid)
    first = agent_run(client, headers, pid, auto_skip_missing=True)
    assert first["status"] == "completed"

    base = edl_of(client, headers, pid, 1)["edl"]
    node_order = [clip["narrative_node_id"] for clip in base["video_tracks"]]
    last_node = node_order[-1]

    replanned = client.post(
        f"/api/v1/projects/{pid}/edl/nl-edit", headers=headers,
        json={"instruction": "结尾换成更有电影感的镜头", "base_version": 1},
    )
    assert replanned.status_code == 200, replanned.text
    result = replanned.json()
    assert result["base_version"] == 1 and result["new_version"] == 2
    assert result["affected_node_ids"] == [last_node]
    assert result["preserved_node_ids"] == node_order[:-1]
    assert result["replan_duration_ms"] >= 0
    assert result["edl_version"] == 2

    updated = edl_of(client, headers, pid, 2)["edl"]
    before = {clip["narrative_node_id"]: clip for clip in base["video_tracks"]}
    after = {clip["narrative_node_id"]: clip for clip in updated["video_tracks"]}
    assert set(before) == set(after)
    for node_id in result["preserved_node_ids"]:
        for field in ("clip_id", "segment_id", "asset_id", "source_in", "source_out",
                      "speed", "transition_in", "reason"):
            assert before[node_id][field] == after[node_id][field], (node_id, field)
    # The affected node really changed, and its new cut is explained.
    assert after[last_node]["segment_id"] != before[last_node]["segment_id"]
    assert "局部重规划" in after[last_node]["reason"]

    # Preserved subtitle lines keep identity and text; only their window may shift.
    def subtitles(edl, node_id):
        return [item for item in edl["subtitle_tracks"] if item["narrative_node_id"] == node_id]

    for node_id in result["preserved_node_ids"]:
        old, new = subtitles(base, node_id), subtitles(updated, node_id)
        assert [(item["id"], item["text"]) for item in old] == [
            (item["id"], item["text"]) for item in new
        ]

    diff = client.get(f"/api/v1/projects/{pid}/edl/diff", headers=headers,
                      params={"v1": 1, "v2": 2})
    assert diff.status_code == 200, diff.text
    payload = diff.json()
    assert payload["changed_node_ids"] == [last_node]
    assert payload["unchanged_node_ids"] == node_order[:-1]
    assert payload["video_changes"]
    assert isinstance(payload["duration_delta_sec"], float)
    # ``/edl/diff`` must not be swallowed by ``/edl/{version}``.
    assert client.get(f"/api/v1/projects/{pid}/edl/diff", headers=headers,
                      params={"v1": 1, "v2": 99}).status_code == 404

    # A pure soundtrack request must not touch a single clip.
    bgm_switch = client.post(
        f"/api/v1/projects/{pid}/edl/nl-edit", headers=headers,
        json={"instruction": "把配乐换成更抒情的音乐", "base_version": 2},
    )
    assert bgm_switch.status_code == 200, bgm_switch.text
    switched = bgm_switch.json()
    assert switched["new_version"] == 3 and switched["affected_node_ids"] == []
    assert switched["preserved_node_ids"] == node_order
    v3 = edl_of(client, headers, pid, 3)["edl"]
    old_bgm = {item["bgm_track_id"] for item in updated["audio_tracks"] if item["track_type"] == "bgm"}
    new_bgm = {item["bgm_track_id"] for item in v3["audio_tracks"] if item["track_type"] == "bgm"}
    assert len(new_bgm) == 1 and new_bgm != old_bgm
    assert [(c["clip_id"], c["segment_id"]) for c in v3["video_tracks"]] == [
        (c["clip_id"], c["segment_id"]) for c in updated["video_tracks"]
    ]
    assert "BGM 切换为" in v3["change_summary"] if "change_summary" in v3 else True

    # The replan audit row is what Phase 8's average latency is built from.
    audits = client.get(f"/api/v1/projects/{pid}/agents/runs", headers=headers).json()
    replans = [row for row in audits if row["payload"].get("operation") == "partial_replan"]
    assert len(replans) == 2
    assert replans[0]["payload"]["preserved_node_ids"] == node_order[:-1]
    assert replans[0]["payload"]["replan_duration_ms"] >= 0
    assert replans[0]["agent_name"] == "editor"


def test_manual_tweak_diff_and_immutable_rollback(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    trip_fixtures(app, pid)
    assert agent_run(client, headers, pid, auto_skip_missing=True)["status"] == "completed"
    v1 = edl_of(client, headers, pid, 1)

    import copy
    body = {"edl": copy.deepcopy(v1["edl"]), "change_summary": "手动把第二个镜头改成淡入"}
    body["edl"]["video_tracks"][1]["transition_in"] = "fade"
    patched = client.patch(f"/api/v1/projects/{pid}/edl/1", headers=headers, json=body)
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["parent_version"] == 1

    diff = client.get(f"/api/v1/projects/{pid}/edl/diff", headers=headers,
                      params={"v1": 1, "v2": 2}).json()
    assert diff["changed_node_ids"] == [v1["edl"]["video_tracks"][1]["narrative_node_id"]]
    assert diff["duration_delta_sec"] == 0.0
    assert diff["video_changes"][0]["changed_fields"] == ["transition_in"]

    # Invalid documents are rejected without creating a version.
    broken = {"edl": {**v1["edl"], "total_duration_sec": 999.0}}
    rejected = client.patch(f"/api/v1/projects/{pid}/edl/1", headers=headers,
                            json={"edl": broken["edl"]})
    assert rejected.status_code == 422
    assert "不一致" in rejected.json()["error"]["message"]
    assert [row["version"] for row in
            client.get(f"/api/v1/projects/{pid}/edl/versions", headers=headers).json()] == [2, 1]

    rolled = client.post(f"/api/v1/projects/{pid}/edl/1/rollback", headers=headers)
    assert rolled.status_code == 200, rolled.text
    receipt = rolled.json()
    assert receipt["target_version"] == 1
    assert receipt["new_version"] == 3 and receipt["parent_version"] == 1
    assert receipt["edl_version"]["change_summary"].startswith("回滚到历史版本 v1")

    # The rollback is a copy: v1 itself is untouched and still byte-identical.
    assert edl_of(client, headers, pid, 1)["edl"] == v1["edl"]
    restored = edl_of(client, headers, pid, 3)["edl"]
    assert restored["video_tracks"] == v1["edl"]["video_tracks"]
    assert restored["subtitle_tracks"] == v1["edl"]["subtitle_tracks"]


def test_edl_validation_rejects_foreign_and_broken_documents(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    trip_fixtures(app, pid)
    agent_run(client, headers, pid, auto_skip_missing=True)
    document = edl_of(client, headers, pid, 1)["edl"]

    foreign_segment = {**document}
    foreign_segment["video_tracks"] = [dict(document["video_tracks"][0])]
    foreign_segment["video_tracks"][0] = {
        **document["video_tracks"][0],
        "segment_id": str(uuid4()),
        "timeline_in": 0,
        "timeline_out": document["video_tracks"][0]["timeline_out"],
    }
    foreign_segment["total_duration_sec"] = document["video_tracks"][0]["timeline_out"]
    foreign_segment["subtitle_tracks"] = []
    foreign_segment["audio_tracks"] = []
    response = client.patch(f"/api/v1/projects/{pid}/edl/1", headers=headers,
                            json={"edl": foreign_segment})
    assert response.status_code == 422
    assert "不属于当前项目" in response.json()["error"]["message"]

    out_of_range = {**document, "subtitle_tracks": [], "audio_tracks": []}
    out_of_range["video_tracks"] = [dict(document["video_tracks"][0])]
    out_of_range["video_tracks"][0] = {
        **document["video_tracks"][0],
        "source_out": 9999.0,
        "timeline_in": 0,
        "timeline_out": 1.0,
    }
    out_of_range["total_duration_sec"] = 1.0
    response = client.patch(f"/api/v1/projects/{pid}/edl/1", headers=headers,
                            json={"edl": out_of_range})
    assert response.status_code == 422
    assert "超出片段范围" in response.json()["error"]["message"]

    unknown = client.post(f"/api/v1/projects/{pid}/edl/nl-edit", headers=headers,
                          json={"instruction": "随便看看"})
    assert unknown.status_code == 422
    assert client.get(f"/api/v1/projects/{pid}/edl/77", headers=headers).status_code == 404


# --------------------------------------------------------------------- rendering
def test_srt_ffmpeg_command_and_real_mp4(tmp_path):
    embedding = MockEmbeddingProvider()
    records = [
        SegmentRecord(segment_id=str(uuid4()), asset_id=str(uuid4()), project_id=str(uuid4()),
                      name="海边聚会.mp4", in_ms=0, out_ms=4000,
                      transcript="傍晚的海边，朋友们在沙滩上奔跑"),
    ]
    for record in records:
        record.caption = "海边奔跑"
        record.quality_score = 72.0
    intent = parse_intent("二十秒毕业旅行短片，要有海边").intent
    draft = draft_storyboard(intent, records, embedding=embedding)
    nodes = draft.graph.nodes[:2]
    for node in nodes:
        node.duration_budget_sec = 1.0
    source = tmp_path / "source.mp4"
    write_video(source, seconds=4.0)
    segments = [{
        "id": records[0].segment_id, "asset_id": records[0].asset_id,
        "asset_key": "original/demo/source.mp4", "start_sec": 0.0, "end_sec": 4.0,
        "caption": "海边奔跑", "transcript": "", "quality_score": 72.0, "segment_index": 0,
    }]
    edl = compose_edl(
        nodes, segments, {node.node_id: "海边，朋友们在沙滩上奔跑。海风很大。" for node in nodes},
        target_duration_sec=2.0, resolution="160x120", fps=10,
    )
    edl = edl.model_copy(update={"audio_tracks": []}, deep=True)
    assert edl.total_duration_sec > 0 and edl.subtitle_tracks
    assert edl.video_tracks[1].transition_in in {"cut", "fade", "crossfade"}

    srt = generate_srt(edl.subtitle_tracks)
    assert srt.startswith("1\n00:00:00,000 --> ")
    assert "海边" in srt and srt.endswith("\n")

    command = build_ffmpeg_command(
        edl, [(clip, source) for clip in edl.video_tracks], [], [], tmp_path / "s.srt",
        tmp_path / "out.mp4",
    )
    joined = " ".join(command)
    for flag in ("-preset", "veryfast", "-threads", "2", "-crf", "23", "libx264", "yuv420p",
                 "-movflags", "+faststart"):
        assert flag in joined, flag
    assert "xfade" in joined or "concat=n=2" in joined
    assert "subtitles=" in joined
    assert "-filter_complex" in joined and "[vout" not in joined

    edl_with_audio = EDLDocument.model_validate({
        **edl.model_dump(mode="json"),
        "audio_tracks": [
            {"id": "a1", "track_type": "bgm", "narrative_node_id": edl.video_tracks[0].narrative_node_id,
             "bgm_track_id": str(uuid4()), "audio_key": "bgm/warm/01-warm.wav",
             "start_sec": 0, "end_sec": 1.0, "volume": 0.35, "duck_under_voiceover": True},
            {"id": "a2", "track_type": "voiceover",
             "narrative_node_id": edl.video_tracks[0].narrative_node_id,
             "voiceover_text": "那年夏天，我们毕业了。", "start_sec": 0, "end_sec": 1.0},
        ],
    })
    with_audio = build_ffmpeg_command(
        edl_with_audio,
        [(clip, source) for clip in edl_with_audio.video_tracks],
        [(edl_with_audio.audio_tracks[0], tmp_path / "bgm.wav")],
        [(edl_with_audio.audio_tracks[1], tmp_path / "vo.wav")],
        None, tmp_path / "out2.mp4",
    )
    assert any("amix=inputs=" in part for part in with_audio)
    assert any("adi" in part or "adelay" in part for part in with_audio)

    tts = MockTTSProvider()
    result = tts.synthesize("那年夏天，我们毕业了。")
    assert result.media_type == "audio/wav" and result.extension == ".wav"
    with wave.open(str(_write_bytes(tmp_path / "narration.wav", result.audio_bytes)), "rb") as handle:
        assert handle.getnchannels() == 1 and handle.getframerate() == 16_000
        assert handle.getnframes() > 0

    outcome = render_edl(
        edl, output_path=tmp_path / "render.mp4", workdir=tmp_path / "work",
        resolve=lambda key: source if key.endswith("source.mp4") else None, tts=tts,
    )
    assert outcome.method in {"ffmpeg", "opencv"}
    assert outcome.video_bytes > 0 and outcome.srt_content
    capture = cv2.VideoCapture(str(outcome.output_path))
    try:
        assert capture.isOpened()
        ok, frame = capture.read()
        assert ok and frame is not None and frame.shape[:2] == (120, 160)
    finally:
        capture.release()


def _write_bytes(path: Path, payload: bytes) -> Path:
    path.write_bytes(payload)
    return path


def test_render_endpoint_writes_mp4_under_artifacts(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    trip_fixtures(app, pid, limit=4, write_media=True)
    assert agent_run(client, headers, pid, auto_skip_missing=True)["status"] == "completed"
    document = edl_of(client, headers, pid, 1)["edl"]

    # Hand-trim the timeline to a tiny, fast render while staying a valid document.
    clips = []
    for index, clip in enumerate(document["video_tracks"][:2]):
        clips.append({
            **clip,
            "timeline_in": round(index * 1.0, 3),
            "timeline_out": round((index + 1) * 1.0, 3),
        })
    compact = {
        "resolution": "160x120", "fps": 10, "total_duration_sec": 2.0,
        "video_tracks": clips, "subtitle_tracks": [], "audio_tracks": [],
    }
    patched = client.patch(f"/api/v1/projects/{pid}/edl/1", headers=headers,
                           json={"edl": compact, "change_summary": "压缩为渲染冒烟版本"})
    assert patched.status_code == 200, patched.text
    version = patched.json()["version"]

    rendered = client.post(f"/api/v1/projects/{pid}/edl/{version}/render", headers=headers,
                           json={"sync": True})
    assert rendered.status_code == 200, rendered.text
    receipt = rendered.json()
    assert receipt["render_status"] == "completed"
    assert receipt["method"] in {"ffmpeg", "opencv"}
    assert receipt["output_video_path"].startswith(f"renders/{pid}/v{version}_")
    assert receipt["duration_sec"] >= 0

    output = Path(app.state.artifact_dir) / receipt["output_video_path"]
    assert output.is_file() and output.stat().st_size > 0
    capture = cv2.VideoCapture(str(output))
    try:
        assert capture.isOpened()
        assert capture.read()[0] is True
    finally:
        capture.release()

    detail = edl_of(client, headers, pid, version)
    assert detail["render_status"] == "completed"
    assert detail["output_video_path"] == receipt["output_video_path"]
    # No temporary render workspace is left behind.
    assert not list((Path(app.state.artifact_dir) / "renders" / pid).glob("work-*"))

    deferred = client.post(f"/api/v1/projects/{pid}/edl/{version}/render", headers=headers,
                           json={"sync": False})
    assert deferred.status_code == 200
    assert deferred.json()["method"] == "deferred"


# --------------------------------------------------------------------- phase 8
def test_metrics_are_zero_safe_and_aggregate_the_pipeline(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]

    empty = client.get(f"/api/v1/projects/{pid}/metrics", headers=headers)
    assert empty.status_code == 200, empty.text
    payload = empty.json()
    assert payload["story_node_coverage_rate"] == 0.0
    assert payload["covered_story_nodes"] == payload["total_story_nodes"] == 0
    assert payload["clip_duplicate_rate"] == 0.0
    assert payload["reshoot_completion_rate"] == 0.0
    assert payload["reshoot_counts"]["total"] == 0
    assert payload["avg_partial_replan_ms"] is None
    assert payload["partial_replan_count"] == 0
    assert payload["render_success_rate"] is None
    assert payload["review_scores"] is None
    assert payload["asset_stats"]["media_asset_count"] == 0
    assert payload["latest_storyboard_version"] is None
    assert payload["latest_edl_version"] is None
    assert "total_calls" in payload["cost_summary"]
    assert payload["generated_at"]

    trip_fixtures(app, pid)
    assert agent_run(client, headers, pid, auto_skip_missing=True)["status"] == "completed"
    client.post(f"/api/v1/projects/{pid}/edl/nl-edit", headers=headers,
                json={"instruction": "结尾换成更有电影感的镜头"})

    metrics = client.get(f"/api/v1/projects/{pid}/metrics", headers=headers).json()
    assert metrics["latest_storyboard_version"] == 1
    assert metrics["latest_edl_version"] == 2
    assert 0.0 < metrics["story_node_coverage_rate"] <= 1.0
    assert metrics["total_story_nodes"] >= 4
    assert 0 <= metrics["covered_story_nodes"] <= metrics["total_story_nodes"]
    assert metrics["partial_replan_count"] == 1
    assert metrics["avg_partial_replan_ms"] is not None
    assert metrics["avg_partial_replan_ms"] >= 0
    assert metrics["reshoot_counts"]["total"] >= 1
    assert 0.0 <= metrics["reshoot_completion_rate"] <= 1.0
    assert metrics["review_scores"] is not None
    assert 0 <= metrics["review_scores"]["overall_score"] <= 100
    assert metrics["asset_stats"]["media_asset_count"] == 7
    assert metrics["asset_stats"]["segment_count"] == 7
    assert metrics["asset_stats"]["storyboard_version_count"] == 1
    assert metrics["asset_stats"]["edl_version_count"] == 2
    assert metrics["render_success_rate"] is None  # no terminal render yet
    assert metrics["cost_summary"]["total_calls"] > 0


def test_cross_user_isolation_on_phase_six_to_eight_routes(api):
    client, app = api
    _, owner = register(client)
    created = project(client, owner)
    pid = created["id"]
    trip_fixtures(app, pid, limit=4)
    paused = agent_run(client, owner, pid)
    thread = paused["thread_id"]
    version = 1

    _, foreign = register(client)
    forbidden = [
        client.get(f"/api/v1/projects/{pid}/agents/runs", headers=foreign),
        client.post(f"/api/v1/projects/{pid}/agents/run", headers=foreign, json={}),
        client.post(f"/api/v1/projects/{pid}/agents/{thread}/confirm", headers=foreign,
                    json={"action": "continue"}),
        client.get(f"/api/v1/projects/{pid}/edl/versions", headers=foreign),
        client.get(f"/api/v1/projects/{pid}/edl/diff", headers=foreign, params={"v1": 1, "v2": 1}),
        client.patch(f"/api/v1/projects/{pid}/edl/{version}", headers=foreign,
                     json={"edl": EDLDocument(
                         total_duration_sec=1.0,
                         video_tracks=[{
                             "clip_id": "c", "narrative_node_id": "n01", "segment_id": "s",
                             "asset_id": "a", "source_in": 0, "source_out": 1,
                             "timeline_in": 0, "timeline_out": 1, "reason": "x",
                         }],
                     ).model_dump(mode="json")}),
        client.post(f"/api/v1/projects/{pid}/edl/nl-edit", headers=foreign,
                    json={"instruction": "结尾换镜头"}),
        client.post(f"/api/v1/projects/{pid}/edl/{version}/rollback", headers=foreign),
        client.post(f"/api/v1/projects/{pid}/edl/{version}/render", headers=foreign, json={}),
        client.get(f"/api/v1/projects/{pid}/metrics", headers=foreign),
    ]
    for response in forbidden:
        assert response.status_code == 404, (response.request.url, response.text)

    assert client.get(f"/api/v1/projects/{pid}/metrics").status_code == 401
    assert client.get("/api/v1/bgm", headers=foreign).status_code == 200  # global library


# ---------------------------------------------------------------------- alembic
def test_alembic_0004_matches_metadata_and_round_trips(tmp_path, monkeypatch):
    database = tmp_path / "migration.sqlite3"
    url = "sqlite:///" + database.as_posix()
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "services/api/migrations"))
    config.set_main_option("sqlalchemy.url", url)

    migration = run_path(str(ROOT / "services/api/migrations/versions/0004_agents_edl_bgm.py"))
    assert migration["revision"] == "0004_agents_edl_bgm"
    assert migration["down_revision"] == "0003_creative_events_reshoot"

    command.upgrade(config, "head")
    engine = create_engine(url)
    inspector = inspect(engine)
    names = set(inspector.get_table_names())
    assert set(PHASE_SIX_TABLES) <= names
    assert {"users", "projects", "segments", "life_events", "storyboards", "segments"} <= names
    with engine.connect() as connection:
        assert connection.execute(text("select version_num from alembic_version")).scalar() == (
            "0004_agents_edl_bgm"
        )
    for name in PHASE_SIX_TABLES:
        migrated = {column["name"] for column in inspector.get_columns(name)}
        assert migrated == {column.name for column in tables.metadata.tables[name].columns}, name
    indexes = {index["name"] for index in inspector.get_indexes("agent_runs")}
    assert "ix_agent_runs_thread" in indexes
    assert "ix_edl_versions_project" in {index["name"] for index in inspector.get_indexes("edl_versions")}

    # Downgrading one step removes only the phase 6-8 tables.
    command.downgrade(config, "0003_creative_events_reshoot")
    remaining = set(inspect(engine).get_table_names())
    assert not set(PHASE_SIX_TABLES) & remaining
    assert {"life_events", "storyboards", "reshoot_tasks"} <= remaining

    command.upgrade(config, "head")
    assert set(PHASE_SIX_TABLES) <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_review_report_contract_round_trip():
    report = ReviewReport(
        passed=True, overall_score=88.5, narrative_completeness_score=1.0,
        visual_quality_score=0.8, audio_sync_score=1.0, subtitle_accuracy_score=0.9,
        duplicate_clip_ratio=0.0, duration_deviation_ratio=0.02,
        issues=[], suggestions=["可进入 Phase 7 FFmpeg 渲染"],
    )
    assert ReviewReport.model_validate(report.model_dump(mode="json")) == report
    subtitle = SubtitleTrackItem(id="s1", narrative_node_id="n01", start_sec=0, end_sec=1, text="你好")
    assert generate_srt([subtitle]).startswith("1\n")
