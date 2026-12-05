"""Tests for Member C Phase 6: shooting tip cooldowns, scene cache, offline degradation and task progress."""

from uuid import uuid4

import cv2
import numpy as np
from sw_ai.providers import MockVLMProvider, ProviderError, VLMProvider
from sw_ai.shooting import ShootingAdvisor
from sw_ai.shooting_session import ShootingSessionController


def _dark_jpeg_bytes() -> bytes:
    img = np.full((240, 320, 3), 18, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


class _FailingVLM(VLMProvider):
    provider_name = "failing-vlm"
    model_name = "none"

    def analyze(self, *args, **kwargs):
        raise ProviderError("network timeout")


def test_shooting_session_cooldown_mute_scene_cache_and_task_progress():
    now = {"t": 10.0}
    pid = str(uuid4())
    advisor = ShootingAdvisor(vlm_getter=lambda: MockVLMProvider())
    ctrl = ShootingSessionController(
        advisor,
        project_id=pid,
        session_id="sess-1",
        task_ids=["task-opening", "task-closing"],
        tip_cooldown_sec=3.0,
        clock_fn=lambda: now["t"],
    )
    frame = _dark_jpeg_bytes()

    f1 = ctrl.process_frame(frame, request_vlm=True)
    assert f1.active_task_id == "task-opening"
    assert f1.visible_tips  # dark frame emits lighting/sharpness tips
    assert f1.semantic_advice is not None and f1.semantic_from_cache is False

    # Same frame 1 second later: identical tips suppressed by cooldown, VLM served from scene cache!
    now["t"] = 11.0
    f2 = ctrl.process_frame(frame, request_vlm=True)
    assert f2.suppressed_tip_count >= len(f1.visible_tips)
    assert f2.semantic_from_cache is True

    # Completing task-opening advances active task to task-closing automatically.
    ctrl.mark_task_completed("task-opening")
    now["t"] = 15.0
    ctrl.mute_category("lighting")
    f3 = ctrl.process_frame(frame, requested_task_id="task-opening", request_vlm=False)
    assert f3.active_task_id == "task-closing"
    assert f3.remaining_task_ids == ("task-closing",)


def test_cloud_vlm_failure_degrades_gracefully_and_separates_latency_metrics():
    pid = str(uuid4())
    advisor = ShootingAdvisor(vlm_getter=lambda: _FailingVLM())
    ctrl = ShootingSessionController(advisor, project_id=pid, session_id="sess-offline")
    frame = _dark_jpeg_bytes()

    res = ctrl.process_frame(frame, request_vlm=True)
    assert res.degraded_mode is True
    assert res.degradation_reason and "cloud_semantic_unavailable" in res.degradation_reason
    assert res.fast_track.lighting_status == "underexposed"
    summary = ctrl.metrics.summary()
    assert summary["fast_track_samples"] == 1
    assert summary["cloud_semantic_samples"] == 0
    assert summary["fast_track_p95_ms"] is not None
