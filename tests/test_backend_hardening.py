"""Regression coverage for backend security, isolation and rendering."""

import logging
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import OperationalError
from starlette.websockets import WebSocketDisconnect
from test_phase3_to_5_integration import b64, frames, trip_fixtures
from test_phase6_to_8_integration import api as api
from test_phase6_to_8_integration import project, register, seed_clip, write_video
from uvicorn.logging import AccessFormatter

from sw_ai.renderer import MockTTSProvider, RenderOutcome, render_edl, resolve_ffmpeg
from sw_api import db as tables
from sw_api import edl as edl_routes
from sw_api.auth import TokenQueryFilter, install_token_redaction
from sw_contracts.director import EDLDocument
from sw_worker import media_jobs


def source_clip(app, pid, *, label):
    asset_id = seed_clip(app, pid, f"{label}.mp4", [(label, 0, 2000)])
    with tables.session(app.state.engine) as db:
        segment_id = db.execute(
            select(tables.segments.c.id).where(tables.segments.c.asset_id == asset_id)
        ).scalar_one()
        key = db.execute(select(tables.objects.c.storage_key)
                         .join(tables.assets, tables.assets.c.original_object_id == tables.objects.c.id)
                         .where(tables.assets.c.id == asset_id)).scalar_one()
    return {
        "clip_id": "v1", "narrative_node_id": "n1", "segment_id": segment_id,
        "asset_id": asset_id, "asset_key": key, "source_in": 0, "source_out": 1,
        "timeline_in": 0, "timeline_out": 1, "reason": label,
    }


def minimal_edl(clip):
    return {
        "resolution": "160x120", "fps": 10, "total_duration_sec": 1,
        "video_tracks": [clip], "subtitle_tracks": [], "audio_tracks": [],
    }


@pytest.fixture
def timeline(api):
    client, app = api
    _, headers = register(client)
    _, outsider = register(client)
    pid = project(client, headers)["id"]
    other = project(client, outsider)["id"]
    clip = source_clip(app, pid, label="owned")
    foreign_clip = source_clip(app, other, label="foreign")
    document = minimal_edl(clip)
    version_id = str(uuid4())
    with tables.session(app.state.engine) as db:
        db.execute(insert(tables.edl_versions).values(
            id=version_id, project_id=pid, version=1, change_summary="Fixture",
            edl_json=document, render_status="pending"
        ))
    return client, app, headers, pid, version_id, document, foreign_clip


@pytest.mark.parametrize("case", [
    "video_key", "video_ids", "ambient_key", "bgm_key", "unbound_bgm", "unknown_bgm", "disguised_bgm",
])
def test_patch_and_legacy_render_reject_forged_keys(timeline, monkeypatch, case):
    client, app, headers, pid, version_id, document, foreign = timeline
    url = f"/api/v1/projects/{pid}/edl/1"
    bgm = client.get("/api/v1/bgm", headers=headers).json()["items"][0]
    if case == "video_key":
        document["video_tracks"][0]["asset_key"] = foreign["asset_key"]
    elif case == "video_ids":
        document["video_tracks"][0].update(segment_id=foreign["segment_id"], asset_id=foreign["asset_id"])
    else:
        track = {
            "id": "a1", "track_type": "bgm", "start_sec": 0, "end_sec": 1,
            "audio_key": foreign["asset_key"], "bgm_track_id": bgm["id"],
        }
        if case == "ambient_key":
            track.update(track_type="ambient", narrative_node_id="n1", bgm_track_id=None)
        elif case == "unbound_bgm":
            track["bgm_track_id"] = None
        elif case == "unknown_bgm":
            track["bgm_track_id"] = str(uuid4())
        elif case == "disguised_bgm":
            track.update(track_type="ambient", narrative_node_id="n1")
        document["audio_tracks"] = [track]

    def unexpected_render(*args, **kwargs):
        pytest.fail("Forged EDL reached the renderer")

    monkeypatch.setattr(edl_routes, "render_edl", unexpected_render)
    response = client.patch(url, headers=headers, json={"edl": document})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
    with tables.session(app.state.engine) as db:
        db.execute(update(tables.edl_versions).where(tables.edl_versions.c.id == version_id)
                   .values(edl_json=document))
    response = client.post(f"{url}/render", headers=headers)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert client.get(url, headers=headers).json()["render_status"] == "pending"


def test_patch_reconstructs_missing_authoritative_keys(timeline):
    client, _, headers, pid, _, document, _ = timeline
    bgm = client.get("/api/v1/bgm", headers=headers).json()["items"][0]
    key = document["video_tracks"][0].pop("asset_key")
    document["audio_tracks"] = [
        {"id": "a1", "track_type": "bgm", "start_sec": 0, "end_sec": 1, "bgm_track_id": bgm["id"]},
        {"id": "a2", "track_type": "ambient", "start_sec": 0, "end_sec": 1, "narrative_node_id": "n1"},
    ]
    response = client.patch(f"/api/v1/projects/{pid}/edl/1", headers=headers, json={"edl": document})
    assert response.status_code == 200, response.text
    edl = response.json()["edl"]
    assert edl["video_tracks"][0]["asset_key"] == key
    assert [item["audio_key"] for item in edl["audio_tracks"]] == [bgm["storage_path"], key]


@pytest.mark.parametrize("field", [
    "resolution_width", "resolution_height", "total_duration_sec",
    "video_tracks", "audio_tracks", "subtitle_tracks",
])
def test_public_edl_limits(timeline, field):
    client, _, headers, pid, _, document, _ = timeline
    clip = document["video_tracks"][0]
    if field == "resolution_width":
        document["resolution"] = "3842x2160"
    elif field == "resolution_height":
        document["resolution"] = "3840x2162"
    elif field == "total_duration_sec":
        document["total_duration_sec"] = clip["timeline_out"] = 1801
    elif field == "video_tracks":
        document["total_duration_sec"] = 201
        document[field] = [
            {**clip, "clip_id": f"v{i}", "timeline_in": i, "timeline_out": i + 1}
            for i in range(201)
        ]
    elif field == "audio_tracks":
        document[field] = [
            {"id": f"a{i}", "track_type": "ambient", "narrative_node_id": "n1",
             "start_sec": 0, "end_sec": 1}
            for i in range(101)
        ]
    else:
        document[field] = [
            {"id": f"s{i}", "narrative_node_id": "n1", "start_sec": 0, "end_sec": 1,
             "text": "Subtitle"}
            for i in range(501)
        ]
    response = client.patch(f"/api/v1/projects/{pid}/edl/1", headers=headers, json={"edl": document})
    assert response.status_code == 422, response.text


def test_render_claim_commits_before_encoder_and_rejects_concurrent_render(timeline, monkeypatch):
    client, app, headers, pid, _, document, _ = timeline
    route = f"/api/v1/projects/{pid}/edl/1"
    started = Event()
    release = Event()

    def encoder(edl, *, output_path, workdir, resolve, tts):
        assert edl.video_tracks[0].asset_key == document["video_tracks"][0]["asset_key"]
        started.set()
        assert release.wait(15), "Concurrent database work was blocked by render"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"video")
        return RenderOutcome(output_path, "ffmpeg", 5, 0.1, None, 0, 1)

    monkeypatch.setattr(edl_routes, "render_edl", encoder)
    with ThreadPoolExecutor(max_workers=2) as pool:
        primary = pool.submit(client.post, f"{route}/render", headers=headers)
        try:
            assert started.wait(5)
            with app.state.engine.connect() as connection:
                assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
                assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 30000
            assert client.get(route, headers=headers).json()["render_status"] == "rendering"
            assert pool.submit(project, client, headers, "Independent write").result(timeout=5)
            duplicate = pool.submit(client.post, f"{route}/render", headers=headers).result(timeout=5)
            assert duplicate.status_code == 409
            assert duplicate.json()["error"]["code"] == "VERSION_CONFLICT"
        finally:
            release.set()
        receipt = primary.result(timeout=5)
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["render_status"] == "completed"


def test_render_records_unexpected_failure(timeline, monkeypatch):
    client, _, headers, pid, _, _, _ = timeline
    route = f"/api/v1/projects/{pid}/edl/1"

    def bad_encoder(*args, **kwargs):
        raise RuntimeError("encoder broke")

    monkeypatch.setattr(edl_routes, "render_edl", bad_encoder)
    with pytest.raises(RuntimeError, match="encoder broke"):
        client.post(f"{route}/render", headers=headers)
    row = client.get(route, headers=headers).json()
    assert row["render_status"] == "failed"
    assert row["output_video_path"] is None


def test_media_worker_backs_off_and_recovers_after_sqlite_lock(monkeypatch, tmp_path):
    attempts = iter([False, False, True])
    delays = []

    def claim(engine):
        if not next(attempts):
            raise OperationalError("SELECT 1", {}, sqlite3.OperationalError("database is locked"))
        return None

    monkeypatch.setattr(media_jobs, "claim", claim)
    monkeypatch.setattr(media_jobs.time, "sleep", delays.append)
    media_jobs.run_forever(None, tmp_path, once=True)
    assert delays == [1, 2]


def test_project_metrics_only_include_usage_from_that_project(api):
    client, app = api
    _, owner = register(client)
    _, outsider = register(client)
    pid = project(client, owner)["id"]
    foreign = project(client, outsider)["id"]
    empty = project(client, owner)["id"]
    seed_clip(app, pid, "one.mp4", [("One clip", 0, 2000)])
    seed_clip(app, foreign, "two.mp4", [("Unrelated clip", 0, 2000)])

    def metrics(project_id, headers):
        response = client.get(f"/api/v1/projects/{project_id}/metrics", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["cost_summary"]

    def search(project_id, headers):
        response = client.post(f"/api/v1/projects/{project_id}/search", headers=headers,
                               json={"query": "clip", "target": "segments"})
        assert response.status_code == 200, response.text

    search(pid, owner)
    baseline = metrics(pid, owner)
    assert baseline["total_calls"] > 0
    assert baseline["total_tokens"] > 0
    search(foreign, outsider)
    meter = app.state.providers.cost_meter
    meter.record(project_id=foreign, provider="other-provider", model="test",
                 operation="llm", input_tokens=10_000, latency_ms=8000)
    assert metrics(foreign, outsider)["by_provider"]["other-provider"]["calls"] == 1
    assert metrics(pid, owner) == baseline
    assert metrics(empty, owner) == {
        "total_calls": 0, "total_tokens": 0, "latency_ms": 0, "estimated_cost_cny": 0,
        "by_provider": {}, "by_operation": {},
    }


def test_audio_less_ambient_renders_as_h264(tmp_path):
    ffmpeg = resolve_ffmpeg()
    if ffmpeg is None:
        pytest.skip("FFmpeg unavailable")
    source = tmp_path / "source.mp4"
    write_video(source, seconds=2)
    document = minimal_edl({
        "clip_id": "c1", "narrative_node_id": "n1", "segment_id": "s1", "asset_id": "a1",
        "asset_key": "source", "source_in": 0, "source_out": 1, "timeline_in": 0,
        "timeline_out": 1, "reason": "Silent footage",
    })
    document["audio_tracks"] = [
        {"id": "ambient", "track_type": "ambient", "narrative_node_id": "n1", "start_sec": 0, "end_sec": 1},
    ]
    result = render_edl(
        EDLDocument.model_validate(document), resolve=lambda key: source,
        output_path=tmp_path / "output.mp4", workdir=tmp_path / "work",
        tts=MockTTSProvider(), ffmpeg_bin=ffmpeg,
    )
    assert result.method == "ffmpeg"
    inspection = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(result.output_path), "-map", "0:v:0",
         "-t", "0", "-f", "null", "-"],
        capture_output=True, check=True, timeout=10,
    )
    assert b"Video: h264" in inspection.stderr


def test_shooting_rejects_rest_query_token_and_scopes_ws_grant(api):
    client, _ = api
    login, headers = register(client)
    _, outsider = register(client)
    pid = project(client, headers)["id"]
    other = project(client, headers)["id"]
    path = f"/ws/projects/{pid}/shooting"
    endpoint = f"/api/v1/projects/{pid}/shooting/ws-token"
    assert client.post(endpoint).status_code == 401
    assert client.post(endpoint, headers=outsider).status_code == 404
    grant = client.post(endpoint, headers=headers)
    assert grant.status_code == 200
    assert grant.json()["expires_in"] == 300
    scoped = grant.json()["token"]
    claims = jwt.decode(scoped, options={"verify_signature": False})
    assert claims["aud"] == "shooting_ws"
    assert claims["project_id"] == pid
    assert claims["exp"] - claims["iat"] == 300
    with client.websocket_connect(f"{path}?token={scoped}") as socket:
        assert socket.receive_json()["type"] == "ready"
    with client.websocket_connect(path, headers=headers) as socket:
        assert socket.receive_json()["type"] == "ready"
    for request_headers in ({}, headers):
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(f"{path}?token={login['access_token']}", headers=request_headers):
                pytest.fail("REST token accepted in a WS URL")
        assert exc.value.code == 4401
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/projects/{other}/shooting?token={scoped}"):
            pytest.fail("Scoped token accepted in another project")
    assert exc.value.code == 4404
    assert client.get("/api/v1/projects", headers={"Authorization": f"Bearer {scoped}"}).status_code == 401


def test_shooting_rechecks_membership_and_expiry_on_frames(api, monkeypatch):
    client, app = api
    _, owner = register(client)
    viewer_login, viewer = register(client)
    pid = project(client, owner)["id"]
    path = f"/ws/projects/{pid}/shooting"
    viewer_id = jwt.decode(viewer_login["access_token"], options={"verify_signature": False})["sub"]
    with tables.session(app.state.engine) as db:
        db.execute(insert(tables.members).values(project_id=pid, user_id=viewer_id, role="viewer"))
    with client.websocket_connect(path, headers=viewer) as socket:
        assert socket.receive_json()["type"] == "ready"
        with tables.session(app.state.engine) as db:
            db.execute(delete(tables.members).where(tables.members.c.user_id == viewer_id))
        socket.send_json({})
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_json()
        assert exc.value.code == 4401

    grant = client.post(f"/api/v1/projects/{pid}/shooting/ws-token", headers=owner).json()["token"]
    with client.websocket_connect(f"{path}?token={grant}") as socket:
        assert socket.receive_json()["type"] == "ready"

        class AfterExpiry(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(seconds=301)

        monkeypatch.setattr(jwt.api_jwt, "datetime", AfterExpiry)
        socket.send_json({})
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_json()
        assert exc.value.code == 4401


def test_shooting_malformed_frames_and_isolated_history(api):
    client, app = api
    _, headers = register(client)
    pid = project(client, headers)["id"]
    path = f"/ws/projects/{pid}/shooting"
    samples = frames()
    advisor = app.state.shooting_advisor
    assert advisor.try_begin_semantic(pid)
    advisor.end_semantic(pid)

    def send_frame(socket, key):
        socket.send_json({"frame_base64": b64(samples[key])})
        frame = socket.receive_json()
        assert frame["type"] == "fast_track"
        return frame["fast_track"]["stability_status"]

    with client.websocket_connect(path, headers=headers) as first:
        assert first.receive_json()["type"] == "ready"
        for invalid in [[], None, 123, {"frame_base64": "data:image/jpeg;base64"},
                        {"frame_base64": "data:image/jpeg,aGVsbG8="}]:
            first.send_json(invalid)
            error = first.receive_json()
            assert error["type"] == "error"
            assert error["error"]["code"] == "INVALID_ARGUMENT"
        assert send_frame(first, "thirds") == "stable"
        with client.websocket_connect(path, headers=headers) as second:
            assert second.receive_json()["type"] == "ready"
            assert send_frame(second, "shifted") == "stable"
        assert send_frame(first, "shifted") == "shaky"
    assert not advisor.try_begin_semantic(pid)


def test_uvicorn_token_filter_redacts_error_and_access_records():
    install_token_redaction()
    install_token_redaction()
    access = logging.getLogger("uvicorn.access")
    error = logging.getLogger("uvicorn.error")
    for logger in [access, error]:
        assert sum(isinstance(item, TokenQueryFilter) for item in logger.filters) == 1

    error_record = error.makeRecord(error.name, logging.INFO, __file__, 1, '%s [accepted]',
                                    ('/ws/example?token=secret&keep=1',), None)
    assert error.filter(error_record)
    assert "token=[REDACTED]&keep=1" in error_record.getMessage()
    assert "secret" not in error_record.getMessage()

    record = access.makeRecord(
        access.name, logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ('127.0.0.1', 'GET', '/video?keep=1&%74oken=secret', '1.1', 206), None,
    )
    assert access.filter(record)
    rendered = AccessFormatter("%(client_addr)s %(request_line)s %(status_code)s").format(record)
    assert "token=[REDACTED]" in rendered
    assert "secret" not in rendered


def test_framework_404_405_use_error_envelope_and_preserve_allow(api):
    client, _ = api
    missing = client.get("/unregistered")
    wrong_method = client.delete("/api/v1/health")
    for response, status, code in [
        (missing, 404, "NOT_FOUND"), (wrong_method, 405, "METHOD_NOT_ALLOWED"),
    ]:
        assert response.status_code == status
        assert response.json()["error"]["code"] == code
        assert response.json()["error"]["details"] == []
        assert response.json()["request_id"] == response.headers["X-Request-ID"]
    assert wrong_method.headers["allow"] == "GET"


def test_unrelated_upload_cannot_claim_coverage_from_another_asset(api):
    client, app = api
    _, headers = register(client)
    pid = project(client, headers)["id"]
    prefix = f"/api/v1/projects/{pid}"
    trip_fixtures(app, pid)
    client.post(f"{prefix}/intent", headers=headers,
                json={"prompt_text": "三分钟毕业旅行纪念短片，结尾要有毕业典礼抛帽"}).raise_for_status()
    board = client.post(f"{prefix}/storyboard/generate", headers=headers).raise_for_status().json()
    task = next(task for task in board["reshoot_tasks"] if task["node_stage"] == "高潮")
    seed_clip(app, pid, "毕业典礼.mp4", [
        ("毕业典礼上，身穿学士服的同学把帽子高高抛起，随后拥抱合影", 0, 6000),
    ])
    unrelated = seed_clip(app, pid, "食堂早餐.mp4", [("食堂里吃早餐，窗外阳光很好", 0, 4000)])
    response = client.post(f"/api/v1/reshoot-tasks/{task['id']}/fulfill",
                           headers=headers, json={"new_asset_id": unrelated})
    assert response.status_code == 422
    assert "uploaded footage does not cover" in response.json()["error"]["message"]
    assert client.get(f"{prefix}/storyboard", headers=headers).json()["version"] == board["version"]
