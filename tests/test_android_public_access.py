"""Regression coverage for the public API used by Android and Flutter Web."""

import re
from pathlib import Path

import pytest

from test_phase6_to_8_integration import agent_run, api as api, edl_of, project, register, trip_fixtures

ROOT = Path(__file__).resolve().parents[1]
WEB_ORIGIN = "https://frontend.example.test"


def test_rendered_video_streaming_and_authentication(api):
    client, app = api
    _, owner = register(client)
    _, outsider = register(client)
    project_id = project(client, owner)["id"]
    trip_fixtures(app, project_id, limit=4, write_media=True)
    assert agent_run(client, owner, project_id, auto_skip_missing=True)["status"] == "completed"

    edl = edl_of(client, owner, project_id, 1)["edl"]
    clip = {**edl["video_tracks"][0], "timeline_in": 0.0, "timeline_out": 1.0}
    compact = {
        "resolution": "160x120", "fps": 10, "total_duration_sec": 1.0,
        "video_tracks": [clip], "subtitle_tracks": [], "audio_tracks": [],
    }
    prefix = f"/api/v1/projects/{project_id}/edl"
    patched = client.patch(f"{prefix}/1", headers=owner, json={"edl": compact})
    assert patched.status_code == 200, patched.text
    version = patched.json()["version"]
    video = f"{prefix}/{version}/video"

    pending = client.get(video, headers=owner)
    assert pending.status_code == 404
    assert pending.json()["error"]["code"] == "NOT_FOUND"

    rendered = client.post(f"{prefix}/{version}/render", headers=owner, json={"sync": True})
    assert rendered.status_code == 200, rendered.text
    assert rendered.json()["render_status"] == "completed"

    full = client.get(video, headers={**owner, "Origin": WEB_ORIGIN})
    assert full.status_code == 200
    assert full.headers["content-type"] == "video/mp4"
    assert full.headers["accept-ranges"] == "bytes"
    assert full.content[4:8] == b"ftyp"

    partial = client.get(video, headers={**owner, "Range": "bytes=0-15"})
    assert partial.status_code == 206
    assert partial.headers["content-type"] == "video/mp4"
    assert partial.headers["content-range"] == f"bytes 0-15/{len(full.content)}"
    assert partial.headers["content-length"] == "16"
    assert partial.content == full.content[:16]

    unsatisfiable = client.get(video, headers={**owner, "Range": f"bytes={len(full.content)}-"})
    assert unsatisfiable.status_code == 416
    assert unsatisfiable.headers["content-range"] == f"bytes */{len(full.content)}"

    missing = client.get(video, headers=outsider)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "NOT_FOUND"
    unauthorized = client.get(video)
    assert unauthorized.status_code == 401
    assert unauthorized.json()["error"]["code"] == "UNAUTHENTICATED"

    grant_route = f"{prefix}/{version}/video-token"
    assert client.post(grant_route).status_code == 401
    assert client.post(grant_route, headers=outsider).status_code == 404
    grant = client.post(grant_route, headers=owner)
    assert grant.status_code == 200, grant.text
    credential = {"token": grant.json()["token"]}
    browser = client.get(video, params=credential, headers={"Range": "bytes=0-15"})
    assert browser.status_code == 206
    assert browser.content == full.content[:16]
    assert client.get(f"{prefix}/1/video", params=credential).status_code == 404
    assert client.get(video, params={"token": owner["Authorization"].split()[1]}).status_code == 401
    assert client.get("/api/v1/projects", headers={"Authorization": f"Bearer {credential['token']}"}).status_code == 401

    (Path(app.state.artifact_dir) / rendered.json()["output_video_path"]).unlink()
    removed = client.get(video, headers=owner)
    assert removed.status_code == 404
    assert removed.json()["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize(
    ("origins", "allowed", "credentials"),
    [
        ("*", "*", None),
        (f" {WEB_ORIGIN}, * ", "*", None),
        (f" https://other.example.test , {WEB_ORIGIN} ", WEB_ORIGIN, "true"),
    ],
)
def test_public_cors(origins, allowed, credentials, monkeypatch, request):
    monkeypatch.setenv("WEB_ORIGINS", origins)
    client, _ = request.getfixturevalue("api")
    path = "/api/v1/health"
    preflight = client.options(path, headers={
        "Origin": WEB_ORIGIN,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "Authorization, Range",
    })
    assert preflight.status_code == 200, preflight.text
    assert "range" in preflight.headers["access-control-allow-headers"].lower()
    assert {"GET", "POST", "PATCH", "DELETE", "OPTIONS"} <= set(
        preflight.headers["access-control-allow-methods"].split(", ")
    )

    response = client.get(path, headers={"Origin": WEB_ORIGIN})
    assert response.status_code == 200
    assert {"content-range", "accept-ranges", "content-length", "x-request-id"} <= set(
        response.headers["access-control-expose-headers"].lower().split(", ")
    )
    for result in (preflight, response):
        assert result.headers["access-control-allow-origin"] == allowed
        assert result.headers.get("access-control-allow-credentials") == credentials


def test_public_deployment_assets_and_flutter_api_surface():
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert docker.startswith("FROM python:3.12-slim")
    assert "ffmpeg fonts-noto-cjk" in docker
    assert "pip install --no-cache-dir -r requirements.lock.txt" in docker
    assert "pip install --no-cache-dir --no-deps -e ." in docker
    assert docker.index("alembic upgrade head") < docker.index("uvicorn sw_api.app:app")
    assert "--port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'" in docker
    assert not re.search(r"torch|librosa|media-asr", docker, re.IGNORECASE)

    blueprint = (ROOT / "render.yaml").read_text(encoding="utf-8")
    for value in ('runtime: docker', 'plan: free', 'healthCheckPath: /api/v1/health', 'generateValue: true'):
        assert value in blueprint
    for key, value in (("MOCK_AI", "true"), ("APP_ENV", "staging"), ("ENABLE_PHASE_ONE_REPLAY", "false")):
        assert re.search(rf'key: {key}\s+value: "{value}"', blueprint)

    preview = (ROOT / "scripts/start_public_preview.ps1").read_text(encoding="utf-8")
    for value in ("cloudflared.exe", "127.0.0.1:8000", "trycloudflare", "$PublicUrl/api/v1", "$PublicUrl/docs"):
        assert value in preview

    guide = (ROOT / "docs/android-public-deploy.md").read_text(encoding="utf-8")
    for value in (
        "onrender.com", "start_public_preview.ps1", "Docker + Caddy", "/edl/{version}/video",
        "flutter build apk --debug --dart-define=API_BASE_URL=https://",
    ):
        assert value in guide

    flutter = (ROOT / "apps/mobile/lib/api.dart").read_text(encoding="utf-8")
    assert "defaultValue: 'http://127.0.0.1:8000/api/v1'" in flutter
    assert "set baseUrl(String value)" in flutter
    for name in (
        "shootingWebSocketUri", "edlVideoUri", "edlVideoPlaybackUri", "extractEvents", "listEvents",
        "semanticSearch", "shootingChecklist", "analyzeFrame", "parseIntent", "generateStoryboard",
        "getStoryboard", "reshootTasks", "updateReshootTask", "fulfillReshootTask", "listBgm",
        "recommendBgm", "runAgents", "confirmAgents", "agentRuns", "edlVersions", "edlDetail",
        "edlDiff", "nlEditEdl", "rollbackEdl", "renderEdl", "projectMetrics",
    ):
        assert re.search(rf"\b{name}\(", flutter), name
