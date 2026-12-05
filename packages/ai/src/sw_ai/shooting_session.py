"""Phase 6 stateful shooting guidance session: hint cooldowns, scene caching and offline degradation.

Implements ``docs/design/agent-design.md`` (§5.4, §8.1, §13) and ``FR-CAM-006/007/008``:
- Suppresses duplicate rapid-fire hints with per-category cooldowns and user mute preferences.
- Caches cloud semantic advice by quantized scene signature + active task to prevent redundant calls.
- Degrades gracefully when cloud VLM fails or times out, keeping local fast-track active and never
  mixing cloud semantic latency into local P95 metrics.
- Tracks remaining open capture/reshoot tasks so completed shots stop triggering stale prompts.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sw_contracts.creative import FastTrackAnalysis, SemanticTrackAdvice

from .providers import ProviderError
from .shooting import ShootingAdvisor


@dataclass(frozen=True, slots=True)
class FieldGuidanceFrame:
    fast_track: FastTrackAnalysis
    visible_tips: tuple[str, ...]
    suppressed_tip_count: int
    semantic_advice: SemanticTrackAdvice | None
    semantic_from_cache: bool
    degraded_mode: bool
    degradation_reason: str | None
    active_task_id: str | None
    remaining_task_ids: tuple[str, ...]


@dataclass(slots=True)
class LatencySplitMetrics:
    fast_track_ms: list[float] = field(default_factory=list)
    cloud_semantic_ms: list[float] = field(default_factory=list)

    @staticmethod
    def _p95(values: list[float]) -> float | None:
        if not values:
            return None
        ordered = sorted(values)
        idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
        return round(ordered[idx], 2)

    def summary(self) -> dict[str, Any]:
        return {
            "fast_track_samples": len(self.fast_track_ms),
            "fast_track_p95_ms": self._p95(self.fast_track_ms),
            "cloud_semantic_samples": len(self.cloud_semantic_ms),
            "cloud_semantic_p95_ms": self._p95(self.cloud_semantic_ms),
        }


def _tip_category(tip: str) -> str:
    lower = tip.casefold()
    if any(k in lower for k in ("暗", "曝", "逆光", "光", "light", "expos")):
        return "lighting"
    if any(k in lower for k in ("抖", "稳", "糊", "焦", "shake", "blur", "sharp")):
        return "stability"
    return "composition"


def _scene_signature(fast: FastTrackAnalysis, active_task_id: str | None) -> str:
    comp_bucket = int(fast.composition_score // 15)
    sharp_bucket = int(fast.sharpness_score // 20)
    return f"{fast.lighting_status}:{comp_bucket}:{sharp_bucket}:{active_task_id or ''}"


class ShootingSessionController:
    """Per-session controller coordinating local fast-track tips, VLM caching and open task checklists."""

    def __init__(
        self,
        advisor: ShootingAdvisor,
        *,
        project_id: str,
        session_id: str,
        task_ids: Sequence[str] = (),
        tip_cooldown_sec: float = 3.0,
        clock_fn=time.monotonic,
    ) -> None:
        self.advisor = advisor
        self.project_id = project_id
        self.session_id = session_id
        self.tip_cooldown_sec = tip_cooldown_sec
        self._clock = clock_fn
        self._open_tasks: list[str] = list(dict.fromkeys(task_ids))
        self._completed_tasks: set[str] = set()
        self._muted_categories: set[str] = set()
        self._last_tip_at: dict[str, float] = {}
        self._semantic_cache: dict[str, SemanticTrackAdvice] = {}
        self.metrics = LatencySplitMetrics()

    def mute_category(self, category: str) -> None:
        self._muted_categories.add(category)

    def unmute_category(self, category: str) -> None:
        self._muted_categories.discard(category)

    def mark_task_completed(self, task_id: str) -> None:
        self._completed_tasks.add(task_id)
        self._open_tasks = [t for t in self._open_tasks if t != task_id]

    @property
    def remaining_tasks(self) -> tuple[str, ...]:
        return tuple(self._open_tasks)

    def _active_task(self, requested_task_id: str | None) -> str | None:
        if requested_task_id and requested_task_id not in self._completed_tasks:
            return requested_task_id
        return self._open_tasks[0] if self._open_tasks else None

    def process_frame(
        self,
        frame_bytes: bytes,
        *,
        requested_task_id: str | None = None,
        active_task_title: str | None = None,
        request_vlm: bool = False,
    ) -> FieldGuidanceFrame:
        now = self._clock()
        active_task = self._active_task(requested_task_id)
        analysis = self.advisor.analyze(
            self.project_id,
            frame_bytes,
            session_id=self.session_id,
            active_task_title=active_task_title,
        )
        fast = analysis.fast_track
        self.metrics.fast_track_ms.append(float(fast.latency_ms))

        visible: list[str] = []
        suppressed = 0
        for tip in fast.quick_tips:
            category = _tip_category(tip)
            if category in self._muted_categories:
                suppressed += 1
                continue
            last_seen = self._last_tip_at.get(tip)
            if last_seen is not None and (now - last_seen) < self.tip_cooldown_sec:
                suppressed += 1
                continue
            self._last_tip_at[tip] = now
            visible.append(tip)

        advice: SemanticTrackAdvice | None = None
        from_cache = False
        degraded = False
        degrade_reason: str | None = None

        if request_vlm:
            sig = _scene_signature(fast, active_task)
            cached = self._semantic_cache.get(sig)
            if cached is not None:
                advice = cached
                from_cache = True
            else:
                try:
                    t0 = time.perf_counter()
                    advice = self.advisor.semantic_advice(
                        self.project_id,
                        frame_bytes,
                        active_task_id=active_task,
                        active_task_title=active_task_title,
                        fast=fast,
                    )
                    self.metrics.cloud_semantic_ms.append(round((time.perf_counter() - t0) * 1000.0, 2))
                    self._semantic_cache[sig] = advice
                except ProviderError as exc:
                    degraded = True
                    degrade_reason = f"cloud_semantic_unavailable:{exc}"

        return FieldGuidanceFrame(
            fast_track=fast,
            visible_tips=tuple(visible),
            suppressed_tip_count=suppressed,
            semantic_advice=advice,
            semantic_from_cache=from_cache,
            degraded_mode=degraded,
            degradation_reason=degrade_reason,
            active_task_id=active_task,
            remaining_task_ids=self.remaining_tasks,
        )
