"""Phase 3-5 integration: life events, dual-track shooting and the reshoot loop.

These tests exercise the real FastAPI app on SQLite (no mocked router), the real
``sw_ai`` algorithms (mock providers, deterministic output) and the real Alembic
chain. Media rows are inserted directly because producing an MP4 would only test
ffmpeg, not the phase 3-5 logic.
"""

import base64
import time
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
from starlette.websockets import WebSocketDisconnect

from sw_ai.providers import MockVLMProvider
from sw_ai.shooting import FAST_TRACK_BUDGET_MS
from sw_api import db as tables
from sw_api.app import create_app
from sw_contracts import digest

ROOT = Path(__file__).resolve().parents[1]
CREATIVE_TABLES = ("life_events", "segment_embeddings", "project_intents", "storyboards", "reshoot_tasks")


# --------------------------------------------------------------------- fixtures
@pytest.fixture
def api(tmp_path):
    app = create_app("sqlite:///" + (tmp_path / "db.sqlite3").as_posix(), tmp_path / "artifacts", True)
    tables.metadata.create_all(app.state.engine)
    with TestClient(app) as client:
        yield client, app
    app.state.engine.dispose()


def register(client, email=None):
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": email or (uuid4().hex + "@example.test"),
            "password": "phase-three-test-password",
            "display_name": "Tester",
            "client_kind": "mobile",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return body, {"Authorization": "Bearer " + body["access_token"]}


def project(client, headers, key=None, name="毕业旅行", scenario="travel"):
    response = client.post(
        "/api/v1/projects",
        headers={**headers, "Idempotency-Key": key or uuid4().hex},
        json={"name": name, "scenario": scenario},
    )
    assert response.status_code == 201, response.text
    return response.json()


def seed_clip(app, project_id, name, segments, *, brightness=0.6, sharpness=320.0):
    """Insert one already-analyzed video with published segments (no ffmpeg)."""
    asset_id, object_id, job_id, run_id = (str(uuid4()) for _ in range(4))
    checksum = digest({"project": project_id, "name": name})
    duration = max(out for _, _, out in segments)
    with tables.session(app.state.engine) as db:
        db.execute(insert(tables.objects).values(
            id=object_id, project_id=project_id, storage_key=f"original/{project_id}/{object_id}.mp4",
            sha256=checksum, size_bytes=2048,
        ))
        db.execute(insert(tables.assets).values(
            id=asset_id, project_id=project_id, original_object_id=object_id, media_type="video",
            duration_ms=duration, sha256=checksum, license_info={"source_and_rights": "synthetic fixture"},
        ))
        db.execute(insert(tables.jobs).values(id=job_id, project_id=project_id, state="succeeded"))
        db.execute(insert(tables.analyses).values(
            id=run_id, project_id=project_id, asset_id=asset_id, root_job_id=job_id, state="succeeded",
            config_hash=digest({"fixture": True}), config_snapshot={"fixture": True},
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
    return asset_id


def trip_fixtures(app, project_id):
    seed_clip(app, project_id, "出发的车站.mp4", [("清晨的车站，行李箱轮子滚动，人物回头挥手", 0, 6000)])
    seed_clip(app, project_id, "海边聚会.mp4", [("傍晚的海边，朋友们光脚在沙滩上奔跑，浪花漫过脚背", 0, 6000)])
    seed_clip(app, project_id, "朋友聚会.mp4", [("室内暖光下朋友们举杯相碰，桌上摆满食物", 0, 5000)])
    seed_clip(app, project_id, "图书馆自习.mp4", [("安静的图书馆自习区，人物低头翻书", 0, 5000)])


# ----------------------------------------------------------------- frame helpers
def encode(image) -> bytes:
    ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 92])
    assert ok
    return buffer.tobytes()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def canvas(value=120, width=480, height=360):
    return np.full((height, width, 3), value, dtype=np.uint8)


def blob(image, cx_ratio, cy_ratio, width=90, height=110, value=200):
    h, w = image.shape[:2]
    cx, cy = int(w * cx_ratio), int(h * cy_ratio)
    image[cy - height // 2:cy + height // 2, cx - width // 2:cx + width // 2] = value
    return image


def frames():
    dark = encode(blob(canvas(25), 0.5, 0.5, value=55))
    bright = encode(blob(canvas(238), 0.5, 0.5, value=252))
    backlit = canvas(85)
    backlit[: int(backlit.shape[0] * 0.42)] = 242
    backlit = encode(blob(backlit, 0.5, 0.70, width=120, height=150, value=25))
    thirds = blob(canvas(120), 2 / 3, 1 / 3, value=195)
    blurred = cv2.GaussianBlur(thirds, (0, 0), 6)
    shift = np.float32([[1, 0, 9], [0, 1, 7]])
    shifted = cv2.warpAffine(thirds, shift, (thirds.shape[1], thirds.shape[0]), borderMode=cv2.BORDER_REPLICATE)
    return {
        "dark": dark,
        "bright": bright,
        "backlit": backlit,
        "thirds": encode(thirds),
        "center": encode(blob(canvas(120), 0.5, 0.5, value=195)),
        "blurred": encode(blurred),
        "shifted": encode(shifted),
    }


# --------------------------------------------------------------------- phase 3
def test_life_event_extraction_and_semantic_search(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    seed_clip(app, pid, "海边聚会.mp4", [
        ("傍晚的海边，朋友们光脚在沙滩上奔跑，浪花一遍遍漫过脚背", 0, 5000),
        ("大家一起在海边合影，笑得很开心", 5000, 9000),
    ])
    seed_clip(app, pid, "图书馆自习.mp4", [("安静的图书馆里，人物低头翻书复习", 0, 5000)])

    first = client.post(f"/api/v1/projects/{pid}/events/extract", headers=headers, json={})
    assert first.status_code == 200, first.text
    receipt = first.json()
    assert receipt["segments"] == 3
    assert receipt["groups"] == 2 and receipt["events"] == 2
    assert sorted(receipt["event_types"]) == ["beach_trip", "daily_vlog"]
    assert receipt["enriched_segments"] == 3 and receipt["skipped_segments"] == 0
    assert receipt["embedding_calls"] == 3
    assert receipt["provider"] == "mock" and receipt["embedding_dim"] == 1024
    assert len(receipt["event_ids"]) == 2

    # Second run must hit the persisted cache: no VLM call, no embedding call.
    second = client.post(f"/api/v1/projects/{pid}/events/extract", headers=headers, json={}).json()
    assert second["enriched_segments"] == 0 and second["skipped_segments"] == 3
    assert second["embedding_calls"] == 0 and second["events"] == 2

    with tables.session(app.state.engine) as db:
        assert db.scalar(select(tables.life_events.c.id).where(
            tables.life_events.c.project_id == pid).limit(1)) is not None
        cached = db.execute(select(tables.segment_embeddings)).mappings().all()
        assert len(cached) == 3
        assert all(len(row["embedding"]) == 1024 for row in cached)

    listing = client.get(f"/api/v1/projects/{pid}/events", headers=headers).json()
    assert listing["total"] == 2
    assert listing["items"][0]["highlight_score"] >= listing["items"][1]["highlight_score"]
    beach = next(item for item in listing["items"] if item["event_type"] == "beach_trip")
    assert len(beach["segment_ids"]) == 2
    filtered = client.get(
        f"/api/v1/projects/{pid}/events", headers=headers, params={"event_type": "beach_trip"}
    ).json()
    assert filtered["total"] == 1 and filtered["event_type"] == "beach_trip"

    found = client.post(
        f"/api/v1/projects/{pid}/search", headers=headers,
        json={"query": "海边和朋友一起玩的聚会视频", "top_k": 5},
    )
    assert found.status_code == 200, found.text
    hits = found.json()
    assert hits["dialect"].endswith("1024d")
    assert [hit["event_type"] for hit in hits["events"]][:2] == ["beach_trip", "daily_vlog"]
    assert hits["events"][0]["similarity_score"] > hits["events"][1]["similarity_score"]
    assert hits["segments"][0]["name"] == "海边聚会.mp4"
    assert all(hit["name"] != "图书馆自习.mp4" for hit in hits["segments"][:2])
    assert hits["segments"][0]["fusion_score"] >= hits["segments"][-1]["fusion_score"]

    # ``force`` is an explicit user request: it re-runs the VLM + embedding.
    forced = client.post(
        f"/api/v1/projects/{pid}/events/extract", headers=headers, json={"force": True}
    ).json()
    assert forced["enriched_segments"] == 3 and forced["embedding_calls"] == 3


def test_event_extraction_of_empty_project_is_safe(api):
    client, _ = api
    _, headers = register(client)
    created = project(client, headers)
    receipt = client.post(
        f"/api/v1/projects/{created['id']}/events/extract", headers=headers, json={"window_hours": 6}
    )
    assert receipt.status_code == 200
    assert receipt.json()["events"] == 0 and receipt.json()["time_window_hours"] == 6
    assert client.get(f"/api/v1/projects/{created['id']}/events", headers=headers).json()["total"] == 0


# --------------------------------------------------------------------- phase 4
def test_shooting_fast_track_thresholds_and_checklist(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers, name="毕业旅行", scenario="travel")
    pid = created["id"]
    checklist = client.post(
        f"/api/v1/projects/{pid}/shooting-checklist", headers=headers,
        json={"user_intent": "毕业旅行纪念", "item_count": 7},
    )
    assert checklist.status_code == 200, checklist.text
    plan = checklist.json()
    assert 5 <= plan["total"] <= 8 and plan["total"] == len(plan["items"])
    assert len({item["task_id"] for item in plan["items"]}) == plan["total"]
    assert {item["stage"] for item in plan["items"]} == {"开场", "发展", "转折", "高潮", "收尾"}
    assert [item["priority"] for item in plan["items"]] == list(range(1, plan["total"] + 1))
    assert plan["theme"] and plan["provider"] == "rule_based"

    samples = frames()
    advisor = app.state.shooting_advisor
    advisor.reset(pid)

    def analyze(name, **extra):
        response = client.post(
            f"/api/v1/projects/{pid}/shooting/analyze-frame", headers=headers,
            json={"frame_base64": b64(samples[name]), "client_ts_ms": 1, **extra},
        )
        assert response.status_code == 200, response.text
        return response.json()

    dark = analyze("dark")
    assert dark["fast_track"]["lighting_status"] == "underexposed"
    bright = analyze("bright")
    assert bright["fast_track"]["lighting_status"] == "overexposed"
    assert analyze("backlit")["fast_track"]["lighting_status"] == "backlit"
    good = analyze("thirds")
    assert good["fast_track"]["lighting_status"] == "good"
    assert good["fast_track"]["composition_score"] > 80
    assert 0.6 < good["fast_track"]["subject_center"][0] < 0.75
    centered = analyze("center")
    assert centered["fast_track"]["composition_score"] < 60
    blurred = analyze("blurred")
    assert blurred["fast_track"]["sharpness_score"] < 40
    assert blurred["fast_track"]["sharpness_score"] < good["fast_track"]["sharpness_score"]
    for result in (dark, bright, good, blurred, centered):
        assert result["fast_track"]["latency_ms"] < FAST_TRACK_BUDGET_MS
        assert result["fast_track"]["quick_tips"]
        assert result["semantic_advice"] is None

    # Stability needs a previous frame: identical frames are stable, a jump is not.
    advisor.reset(pid)
    analyze("thirds")
    assert analyze("thirds")["fast_track"]["stability_status"] == "stable"
    assert analyze("shifted")["fast_track"]["stability_status"] == "shaky"

    # An explicit VLM request is answered synchronously over HTTP, once.
    advised = analyze("thirds", request_vlm_advice=True)
    assert advised["semantic_advice"] is not None
    advice = advised["semantic_advice"]
    assert advice["camera_movement"] in {"push_in", "pull_out", "pan", "follow", "static", "tilt"}
    assert advice["framing_tip"] and advice["spoken_guidance"]
    assert advisor.semantic_started == 1
    throttled = analyze("thirds", request_vlm_advice=True)
    assert throttled["semantic_advice"] is None
    assert advisor.semantic_rejected >= 1


def test_semantic_track_guards_throttle_and_reentrancy(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    advisor = app.state.shooting_advisor
    advisor.reset(pid)
    assert advisor.try_begin_semantic(pid) is True
    # Re-entrancy: a second start is refused even if the throttle window has passed.
    assert advisor.try_begin_semantic(pid, now=time.monotonic() + 60) is False
    advisor.end_semantic(pid)
    # After release the 4 s throttle still applies.
    assert advisor.try_begin_semantic(pid) is False
    advisor.reset(pid)
    assert advisor.try_begin_semantic(pid, now=time.monotonic() + 120) is True
    advisor.end_semantic(pid)

    bad_base64 = client.post(
        f"/api/v1/projects/{pid}/shooting/analyze-frame", headers=headers,
        json={"frame_base64": "@@@not-base64@@@"},
    )
    assert bad_base64.status_code == 422
    assert bad_base64.json()["error"]["code"] == "INVALID_ARGUMENT"
    not_an_image = client.post(
        f"/api/v1/projects/{pid}/shooting/analyze-frame", headers=headers,
        json={"frame_base64": b64(b"this is not a jpeg")},
    )
    assert not_an_image.status_code == 422
    assert "decoded" in not_an_image.json()["error"]["message"].lower()


def test_cors_preflight_allows_patch_and_delete(api):
    client, _ = api
    response = client.options(
        "/api/v1/reshoot-tasks/00000000-0000-0000-0000-000000000000",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code == 200, response.text
    allowed = response.headers["access-control-allow-methods"]
    assert {"GET", "POST", "PATCH", "DELETE"} <= {method.strip() for method in allowed.split(",")}


def test_websocket_fast_track_is_not_blocked_by_slow_vlm(api):
    client, app = api
    body, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    samples = frames()

    class SlowVLM(MockVLMProvider):
        name = "slow-mock"
        model = "slow-vlm-v1"

        def __init__(self, delay=1.0):
            super().__init__()
            self.delay = delay
            self.calls = 0

        def analyze(self, frames, *, transcript=None, hint=None, metadata=None):
            self.calls += 1
            time.sleep(self.delay)
            return super().analyze(frames, transcript=transcript, hint=hint, metadata=metadata)

    slow = SlowVLM()
    app.state.providers.vlm = slow
    advisor = app.state.shooting_advisor
    advisor.reset(pid)
    token = body["access_token"]
    frame = b64(samples["thirds"])

    with client.websocket_connect(f"/ws/projects/{pid}/shooting?token={token}") as socket:
        ready = socket.receive_json()
        assert ready["type"] == "ready" and ready["project_id"] == pid
        assert ready["throttle_seconds"] >= 4.0

        started = time.perf_counter()
        socket.send_json({"frame_base64": frame, "client_ts_ms": 11, "request_vlm_advice": True})
        first = socket.receive_json()
        fast_ms = (time.perf_counter() - started) * 1000
        assert first["type"] == "fast_track"
        assert first["client_ts_ms"] == 11
        assert first["fast_track"]["latency_ms"] < FAST_TRACK_BUDGET_MS
        assert fast_ms < 600, f"fast track waited for the VLM ({fast_ms:.0f} ms)"

        second = socket.receive_json()
        assert second["type"] == "semantic_advice"
        assert second["semantic_advice"]["spoken_guidance"]
        assert second["semantic_advice"]["latency_ms"] >= 900
        assert slow.calls == 1

        # Same project, immediately after: throttled, yet the fast track still answers.
        socket.send_json({"frame_base64": frame, "request_vlm_advice": True})
        third = socket.receive_json()
        assert third["type"] == "fast_track"
        assert advisor.semantic_started == 1 and advisor.semantic_rejected >= 1

        socket.send_json({"frame_base64": "not-base64!!"})
        assert socket.receive_json()["type"] == "error"

        socket.send_json({"type": "close"})

    # Authentication is still enforced on the socket handshake.
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/ws/projects/{pid}/shooting"):
            pass
    app.state.providers.vlm = MockVLMProvider()


# --------------------------------------------------------------------- phase 5
def test_intent_storyboard_and_reshoot_loop(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    trip_fixtures(app, pid)

    prompt = (
        "帮我做一支三分钟的毕业旅行纪念短片，要有出发、海边、朋友，"
        "结尾一定要有毕业典礼抛帽的镜头"
    )
    parsed = client.post(f"/api/v1/projects/{pid}/intent", headers=headers,
                         json={"prompt_text": prompt, "target_duration_sec": 180})
    assert parsed.status_code == 200, parsed.text
    intent = parsed.json()
    assert intent["revision"] == 1 and intent["is_mock"] is True
    assert intent["intent"]["theme"].startswith("毕业旅行")
    assert intent["intent"]["target_duration_sec"] == 180
    assert len(intent["intent"]["narrative_stages"]) in {4, 5}
    assert {"毕业", "海边"} <= set(intent["intent"]["must_include"])
    assert intent["intent"]["user_constraints"]
    assert intent["latency_ms"] < 1000

    generated = client.post(f"/api/v1/projects/{pid}/storyboard/generate", headers=headers, json={})
    assert generated.status_code == 200, generated.text
    board = generated.json()
    assert board["version"] == 1
    assert 4 <= len(board["narrative_graph"]["nodes"]) <= 6
    assert len(board["narrative_graph"]["edges"]) == len(board["narrative_graph"]["nodes"]) - 1
    assert board["missing_node_count"] >= 1
    assert board["coverage_report"]["missing_nodes"] == board["missing_node_count"]
    assert board["overall_coverage"] < 0.8
    assert set(board["coverage_report"]["node_scores"]) == {
        node["node_id"] for node in board["narrative_graph"]["nodes"]
    }
    climax = next(node for node in board["narrative_graph"]["nodes"] if node["stage"] == "高潮")
    assert climax["is_missing"] is True and climax["missing_reason"]
    assert "毕业" in "".join(climax["required_visuals"])

    tasks = client.get(f"/api/v1/projects/{pid}/reshoot-tasks", headers=headers).json()
    assert len(tasks) >= 1
    climax_task = next(task for task in tasks if task["node_id"] == climax["node_id"])
    assert climax_task["priority"] == "high" and climax_task["status"] == "pending"
    assert climax_task["shot_type"] and climax_task["camera_movement"]
    assert "补拍" in climax_task["guidance_text"] and "毕业" in climax_task["guidance_text"]
    assert climax_task["guidance_text"].endswith("不要伪造现场。")
    assert climax_task["storyboard_id"] == board["id"]

    assert client.get(f"/api/v1/projects/{pid}/storyboard", headers=headers).json()["id"] == board["id"]

    # A human can park a task without inventing footage.
    tail_task = next(task for task in tasks if task["node_id"] != climax["node_id"])
    parked = client.patch(f"/api/v1/reshoot-tasks/{tail_task['id']}", headers=headers,
                          json={"status": "skipped"})
    assert parked.status_code == 200, parked.text
    assert parked.json()["status"] == "skipped"

    # The reshoot comes back as a new analyzed asset: coverage must be recomputed.
    new_asset = seed_clip(app, pid, "毕业典礼.mp4", [
        ("毕业典礼上，身穿学士服的同学把帽子高高抛起，随后拥抱合影", 0, 6000),
    ])
    fulfilled = client.post(f"/api/v1/reshoot-tasks/{climax_task['id']}/fulfill", headers=headers,
                            json={"new_asset_id": new_asset})
    assert fulfilled.status_code == 200, fulfilled.text
    closure = fulfilled.json()
    assert closure["new_coverage"] > closure["previous_coverage"] + 0.15
    assert closure["new_coverage"] == pytest.approx(closure["previous_coverage"] + 0.24, abs=0.05)
    assert closure["task"]["status"] == "completed"
    assert closure["task"]["fulfilled_asset_id"] == new_asset
    assert closure["storyboard"]["version"] == board["version"] + 1
    assert closure["storyboard"]["missing_node_count"] < board["missing_node_count"]
    assert closure["task"]["storyboard_id"] == closure["storyboard"]["id"]
    upgraded = next(
        node for node in closure["storyboard"]["narrative_graph"]["nodes"]
        if node["node_id"] == climax["node_id"]
    )
    assert upgraded["is_missing"] is False and upgraded["coverage_score"] >= 0.6
    assert upgraded["matched_segment_ids"]

    latest = client.get(f"/api/v1/projects/{pid}/storyboard", headers=headers).json()
    assert latest["version"] == closure["storyboard"]["version"]
    assert latest["overall_coverage"] == closure["new_coverage"]
    statuses = {
        task["node_id"]: task["status"]
        for task in client.get(f"/api/v1/projects/{pid}/reshoot-tasks", headers=headers).json()
    }
    assert statuses[climax["node_id"]] == "completed"
    # A human "skipped" decision survives the regeneration instead of being reopened.
    assert statuses[tail_task["node_id"]] == "skipped"

    # A second fulfillment of the same task is a version conflict, not a silent pass.
    again = client.post(f"/api/v1/reshoot-tasks/{climax_task['id']}/fulfill", headers=headers,
                        json={"new_asset_id": new_asset})
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "VERSION_CONFLICT"
    assert again.headers["Cache-Control"] == "no-store"


def test_reshoot_fulfill_rejects_footage_that_does_not_cover_the_node(api):
    client, app = api
    _, headers = register(client)
    created = project(client, headers)
    pid = created["id"]
    trip_fixtures(app, pid)
    client.post(f"/api/v1/projects/{pid}/intent", headers=headers,
                json={"prompt_text": "三分钟毕业旅行纪念短片，结尾要有毕业典礼抛帽"})
    board = client.post(f"/api/v1/projects/{pid}/storyboard/generate", headers=headers, json={}).json()
    task = next(
        task for task in board["reshoot_tasks"]
        if task["node_stage"] == "高潮"
    )
    unrelated = seed_clip(app, pid, "食堂早餐.mp4", [("食堂里吃早餐，窗外阳光很好", 0, 4000)])
    rejected = client.post(f"/api/v1/reshoot-tasks/{task['id']}/fulfill", headers=headers,
                           json={"new_asset_id": unrelated})
    assert rejected.status_code == 422
    assert "does not cover" in rejected.json()["error"]["message"]
    # Nothing was published: the storyboard is still version 1.
    assert client.get(f"/api/v1/projects/{pid}/storyboard", headers=headers).json()["version"] == 1


def test_duplicate_clip_penalty_keeps_one_shot_from_covering_every_node(api):
    from sw_ai.events import SegmentRecord, enrich_segments
    from sw_ai.narrative import draft_storyboard, parse_intent
    from sw_ai.providers import MockEmbeddingProvider, MockVLMProvider

    embedding = MockEmbeddingProvider()
    vlm = MockVLMProvider()
    records = [
        SegmentRecord(segment_id=str(uuid4()), asset_id=str(uuid4()), project_id=str(uuid4()),
                      name="海边聚会.mp4", in_ms=0, out_ms=5000,
                      transcript="傍晚的海边，朋友们在沙滩上奔跑，浪花漫过脚背"),
    ]
    enrich_segments(records, vlm=vlm, embedding=embedding)
    intent = parse_intent("两分钟的毕业旅行纪念短片，要有海边和朋友").intent
    draft = draft_storyboard(intent, records, embedding=embedding)
    match_counts = [
        node.node_id for node in draft.graph.nodes if node.matched_segment_ids
    ]
    assert len(match_counts) >= 2
    assert draft.coverage.duplicate_penalty_applied is True
    assert any(
        node.coverage_score < 1.0 for node in draft.graph.nodes if node.matched_segment_ids
    )


# --------------------------------------------------------------------- security
def test_cross_user_isolation_on_every_creative_route(api):
    client, app = api
    _, owner = register(client)
    created = project(client, owner)
    pid = created["id"]
    trip_fixtures(app, pid)
    client.post(f"/api/v1/projects/{pid}/events/extract", headers=owner, json={})
    client.post(f"/api/v1/projects/{pid}/intent", headers=owner,
                json={"prompt_text": "三分钟毕业旅行短片，结尾要有毕业典礼抛帽"})
    board = client.post(f"/api/v1/projects/{pid}/storyboard/generate", headers=owner, json={}).json()
    task = board["reshoot_tasks"][0]

    _, foreign = register(client)
    forbidden = [
        client.get(f"/api/v1/projects/{pid}/events", headers=foreign),
        client.post(f"/api/v1/projects/{pid}/events/extract", headers=foreign, json={}),
        client.post(f"/api/v1/projects/{pid}/search", headers=foreign, json={"query": "海边"}),
        client.post(f"/api/v1/projects/{pid}/shooting-checklist", headers=foreign, json={}),
        client.post(f"/api/v1/projects/{pid}/intent", headers=foreign, json={"prompt_text": "偷看"}),
        client.get(f"/api/v1/projects/{pid}/storyboard", headers=foreign),
        client.get(f"/api/v1/projects/{pid}/reshoot-tasks", headers=foreign),
        client.patch(f"/api/v1/reshoot-tasks/{task['id']}", headers=foreign, json={"status": "completed"}),
        client.post(f"/api/v1/reshoot-tasks/{task['id']}/fulfill", headers=foreign,
                    json={"new_asset_id": str(uuid4())}),
    ]
    for response in forbidden:
        assert response.status_code == 404, response.text

    # Missing token stays 401 and never leaks whether the project exists.
    assert client.get(f"/api/v1/projects/{pid}/events").status_code == 401
    unauthenticated = client.websocket_connect(f"/ws/projects/{pid}/shooting")
    with pytest.raises(WebSocketDisconnect) as closed:
        with unauthenticated:
            pass
    assert closed.value.code in {4401, 1008}


# ---------------------------------------------------------------------- alembic
def test_alembic_0003_matches_metadata_and_round_trips(tmp_path, monkeypatch):
    database = tmp_path / "migration.sqlite3"
    url = "sqlite:///" + database.as_posix()
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "services/api/migrations"))
    config.set_main_option("sqlalchemy.url", url)

    migration = run_path(
        str(ROOT / "services/api/migrations/versions/0003_creative_events_reshoot.py")
    )
    assert migration["revision"] == "0003_creative_events_reshoot"
    assert migration["down_revision"] == "0002"  # 0002_media_catalog.py

    # Stop at 0003: later revisions (0004) add their own tables and are covered by
    # their own migration test.
    revision = "0003_creative_events_reshoot"
    command.upgrade(config, revision)
    engine = create_engine(url)
    inspector = inspect(engine)
    names = set(inspector.get_table_names())
    assert set(CREATIVE_TABLES) <= names
    # Phase 1/2 tables are untouched and still present.
    assert {"users", "projects", "segments", "assets", "media_catalog", "media_observations"} <= names
    with engine.connect() as connection:
        assert connection.execute(text("select version_num from alembic_version")).scalar() == revision
    for name in CREATIVE_TABLES:
        migrated = {column["name"] for column in inspector.get_columns(name)}
        assert migrated == {column.name for column in tables.metadata.tables[name].columns}, name

    command.downgrade(config, "base")
    assert not set(CREATIVE_TABLES) & set(inspect(engine).get_table_names())
    command.upgrade(config, revision)
    assert set(CREATIVE_TABLES) <= set(inspect(engine).get_table_names())
    engine.dispose()
    command.downgrade(config, "base")
    engine = create_engine(url)
    assert "life_events" not in inspect(engine).get_table_names()
    engine.dispose()
