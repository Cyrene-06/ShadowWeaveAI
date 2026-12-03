"""Lightweight, pluggable AI providers for Phase 3-5.

Design rules:

* ``MOCK_AI=true`` (the default) is fully offline and deterministic: no API key,
  no network, no model weights. Every mock maps the prompt / frame digest onto a
  fixed scene profile (see :mod:`sw_ai.lexicon`), so tests can assert exact output.
* Cloud providers speak the OpenAI-compatible HTTP protocol (DashScope, SiliconFlow,
  DeepSeek ...) with a single ``httpx`` call each; they are only constructed when an
  API key is configured, so the default install stays dependency-free at runtime.
* Every call is metered by :class:`CostMeter` (in-process, thread-safe) so cost is
  observable without a database table or a paid account.
* Embeddings are always 1024-dimensional and L2-normalised, matching the
  ``life_events.embedding`` JSON column, so a dot product equals cosine similarity.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import unicodedata
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .lexicon import SCENE_PROFILES, detect_scene, deterministic_scene

EMBEDDING_DIM = 1024

#: Cloud unit prices in CNY. Only used to estimate cost; override per deployment.
DEFAULT_COST_TABLE: dict[str, dict[str, float]] = {
    "llm": {"per_1k_input_tokens": 0.001, "per_1k_output_tokens": 0.002},
    "vlm": {"per_1k_input_tokens": 0.008, "per_1k_output_tokens": 0.008},
    "embedding": {"per_1k_input_tokens": 0.0005},
}

MAX_RECORDS = 2000
_usage_project: ContextVar[str | None] = ContextVar("usage_project", default=None)


@contextmanager
def project_usage(project_id: str | None):
    token = _usage_project.set(project_id)
    try:
        yield
    finally:
        _usage_project.reset(token)


class ProviderError(RuntimeError):
    """Raised when a cloud provider is unavailable or returns an unusable payload."""


def clamp(value: float, low: float, high: float) -> float:
    """Clamp a number into ``[low, high]`` (non-finite values fall back to ``low``)."""
    if not math.isfinite(float(value)):
        return low
    return max(low, min(high, float(value)))


def estimate_tokens(text: str) -> int:
    """Cheap token estimate: CJK characters roughly one token each, else 4 chars/token."""
    value = str(text or "")
    cjk = len(re.findall(r"[\u4e00-\u9fff]", value))
    return max(1, cjk + (len(value) - cjk) // 4)


# --------------------------------------------------------------------- 计量
def _round(value: float, digits: int = 6) -> float:
    return round(float(value), digits)


@dataclass(slots=True)
class UsageRecord:
    """One metered provider call."""

    provider: str
    model: str
    operation: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    estimated_cost_cny: float = 0.0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    metadata: dict[str, Any] = field(default_factory=dict)
    project_id: str | None = None

    @property
    def total_tokens(self) -> int:
        return int(self.input_tokens) + int(self.output_tokens)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "operation": self.operation,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": _round(self.latency_ms, 1),
            "estimated_cost_cny": _round(self.estimated_cost_cny),
            "created_at": self.created_at.isoformat(),
            "metadata": dict(self.metadata),
        }


class CostMeter:
    """Thread-safe in-memory cost aggregation (API process and tests share one)."""

    def __init__(self, *, cost_table: Mapping[str, Mapping[str, float]] | None = None,
                 max_records: int = MAX_RECORDS) -> None:
        self._cost_table = {key: dict(value) for key, value in (cost_table or DEFAULT_COST_TABLE).items()}
        self._max_records = max(1, int(max_records))
        self._records: list[UsageRecord] = []
        self._lock = threading.Lock()

    def estimate_cost_cny(self, operation: str, *, input_tokens: int = 0, output_tokens: int = 0) -> float:
        rates = self._cost_table.get(str(operation or "").split(".", 1)[0].strip().lower(), {})
        cost = (
            float(input_tokens) / 1000.0 * float(rates.get("per_1k_input_tokens", 0.0))
            + float(output_tokens) / 1000.0 * float(rates.get("per_1k_output_tokens", 0.0))
        )
        return _round(max(0.0, cost))

    def record(self, *, provider: str, model: str, operation: str, input_tokens: int = 0,
               output_tokens: int = 0, latency_ms: float = 0.0,
               metadata: Mapping[str, Any] | None = None, project_id: str | None = None) -> UsageRecord:
        item = UsageRecord(
            provider=str(provider or "unknown"),
            model=str(model or "unknown"),
            operation=str(operation or "unknown"),
            input_tokens=max(0, int(input_tokens)),
            output_tokens=max(0, int(output_tokens)),
            latency_ms=max(0.0, float(latency_ms)),
            estimated_cost_cny=self.estimate_cost_cny(
                operation, input_tokens=input_tokens, output_tokens=output_tokens
            ),
            metadata=dict(metadata or {}),
            project_id=str(project_id) if project_id is not None else _usage_project.get(),
        )
        with self._lock:
            self._records.append(item)
            if len(self._records) > self._max_records:
                del self._records[: len(self._records) - self._max_records]
        return item

    @property
    def records(self) -> tuple[UsageRecord, ...]:
        with self._lock:
            return tuple(self._records)

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)

    def reset(self) -> None:
        with self._lock:
            self._records.clear()

    def snapshot(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.records]

    def summary(self, *, project_id: str | None = None) -> dict[str, Any]:
        buckets: dict[str, dict[str, float]] = defaultdict(
            lambda: {"calls": 0, "tokens": 0, "cost_cny": 0.0, "latency_ms": 0.0}
        )
        records = self.records
        if project_id is not None:
            records = tuple(item for item in records if item.project_id == str(project_id))
        for item in records:
            for key in (f"provider:{item.provider}", f"operation:{item.operation}"):
                bucket = buckets[key]
                bucket["calls"] += 1
                bucket["tokens"] += item.total_tokens
                bucket["cost_cny"] += item.estimated_cost_cny
                bucket["latency_ms"] += item.latency_ms
        groups = {
            kind: {
                key.split(":", 1)[1]: {
                    "calls": int(value["calls"]),
                    "total_tokens": int(value["tokens"]),
                    "cost_cny": _round(value["cost_cny"]),
                }
                for key, value in buckets.items()
                if key.startswith(kind + ":")
            }
            for kind in ("provider", "operation")
        }
        return {
            "calls": len(records),
            "total_tokens": sum(item.total_tokens for item in records),
            "total_cost_cny": _round(sum(item.estimated_cost_cny for item in records)),
            "latency_ms": _round(sum(item.latency_ms for item in records), 2),
            "by_provider": groups["provider"],
            "by_operation": groups["operation"],
        }


# --------------------------------------------------------------------- 向量
_STOP_CHARS = frozenset(
    "的了着和与及或是在有就都也还很更又再被把给对从到向为以于其之而但却只"
    "我你他她它们这那哪个一不没很太啊吧呢吗呀哦嗯"
)

#: Longest-first synonym folding so colloquial wording maps to one semantic core.
_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("海滩", "海边"), ("沙滩", "海边"), ("大海", "海边"), ("海浪", "海边"),
    ("看海", "海边"), ("beach", "海边"), ("seaside", "海边"), ("ocean", "海边"),
    ("好友", "朋友"), ("伙伴", "朋友"), ("同学们", "朋友"), ("friends", "朋友"),
    ("friend", "朋友"), ("聚餐", "聚会"), ("相聚", "聚会"), ("party", "聚会"),
    ("自习室", "图书馆"), ("看书", "图书馆"), ("读书", "图书馆"), ("library", "图书馆"),
    ("操场", "校园"), ("球场", "校园"), ("campus", "校园"),
    ("毕业典礼", "毕业"), ("graduation", "毕业"),
)

_BIGRAM_WEIGHT = 1.0
_UNIGRAM_WEIGHT = 0.35
_WORD_WEIGHT = 1.0

_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD = re.compile(r"[a-z0-9]+")


def l2_normalize(vector: Sequence[float], *, dim: int = EMBEDDING_DIM) -> list[float]:
    """Resize to ``dim`` and L2-normalise (zero vectors pass through)."""
    values = [float(item) for item in vector[:dim]]
    if len(values) < dim:
        values.extend([0.0] * (dim - len(values)))
    norm = math.sqrt(sum(item * item for item in values))
    if norm <= 0.0:
        return values
    return [item / norm for item in values]


def cosine_similarity(left: Sequence[float] | None, right: Sequence[float] | None) -> float:
    """Pure-Python cosine similarity; ``0.0`` when either side is empty."""
    if not left or not right:
        return 0.0
    size = min(len(left), len(right))
    dot = left_norm = right_norm = 0.0
    for index in range(size):
        a, b = float(left[index]), float(right[index])
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0.0 or right_norm <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / math.sqrt(left_norm * right_norm)))


def _normalize_text(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text or "")).lower()
    for source, target in _SYNONYMS:
        if source in value:
            value = value.replace(source, target)
    return value


def _features(text: str) -> list[tuple[str, float]]:
    normalized = _normalize_text(text)
    features: list[tuple[str, float]] = []
    for run in _CJK_RUN.findall(normalized):
        trimmed = "".join(char for char in run if char not in _STOP_CHARS)
        features.extend((f"u:{char}", _UNIGRAM_WEIGHT) for char in trimmed)
        features.extend(
            (f"b:{trimmed[index:index + 2]}", _BIGRAM_WEIGHT) for index in range(len(trimmed) - 1)
        )
    for word in _ASCII_WORD.findall(normalized):
        if len(word) == 1 and not word.isdigit():
            continue
        features.append((f"w:{word}", _WORD_WEIGHT))
    return features


def _project(features: Sequence[tuple[str, float]], *, dim: int) -> list[float]:
    """Signed hash projection: one feature always lands on one dimension/sign."""
    counts: dict[str, float] = defaultdict(float)
    for feature, weight in features:
        counts[feature] += float(weight)
    vector = [0.0] * dim
    for feature, weight in counts.items():
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        index = value % dim
        sign = 1.0 if (value >> 63) & 1 else -1.0
        vector[index] += sign * ((1.0 + math.log(weight)) if weight >= 1.0 else weight)
    return vector


class EmbeddingProvider(ABC):
    """Text embedding abstraction (1024-d, L2-normalised, synchronous)."""

    name = "embedding"
    model = "unknown"
    is_mock = False
    dim = EMBEDDING_DIM

    def __init__(self, *, model: str | None = None, cost_meter: CostMeter | None = None) -> None:
        if model:
            self.model = model
        self.cost_meter = cost_meter if cost_meter is not None else CostMeter()
        self.last_usage: UsageRecord | None = None

    @abstractmethod
    def embed_text(self, text: str, *, metadata: Mapping[str, Any] | None = None) -> list[float]:
        """Vectorise one text."""

    def embed_texts(self, texts: Sequence[str], *,
                    metadata: Mapping[str, Any] | None = None) -> list[list[float]]:
        return [self.embed_text(text, metadata=metadata) for text in texts]

    def embed_query(self, text: str, *, metadata: Mapping[str, Any] | None = None) -> list[float]:
        if not (text or "").strip():
            raise ProviderError("embedding input must not be blank")
        return self.embed_text(text, metadata=metadata)


class MockEmbeddingProvider(EmbeddingProvider):
    """Deterministic hash projection with a bounded per-process cache.

    Semantically related Chinese text scores far higher than unrelated text, and the
    same text always yields the same vector. The cache keeps repeated storyboard /
    search calls from recomputing the same 1024-d projection.
    """

    name = "mock"
    is_mock = True

    def __init__(self, *, model: str = "mock-embedding-v1", cost_meter: CostMeter | None = None,
                 cache_size: int = 512) -> None:
        super().__init__(model=model, cost_meter=cost_meter)
        self._cache: dict[str, list[float]] = {}
        self._cache_size = max(1, int(cache_size))
        self.embedding_calls = 0
        self.cache_hits = 0

    def embed_text(self, text: str, *, metadata: Mapping[str, Any] | None = None) -> list[float]:
        key = str(text or "")
        cached = self._cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        started = time.perf_counter()
        vector = l2_normalize(_project(_features(key), dim=self.dim), dim=self.dim)
        if len(self._cache) >= self._cache_size:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = vector
        self.embedding_calls += 1
        self.last_usage = self.cost_meter.record(
            provider=self.name, model=self.model, operation="embedding.embed",
            input_tokens=estimate_tokens(key),
            latency_ms=(time.perf_counter() - started) * 1000.0,
            metadata={"mock": True, "dim": self.dim, **dict(metadata or {})},
        )
        return vector


class OpenAICompatibleEmbeddingProvider(EmbeddingProvider):
    """``POST {base}/embeddings`` against DashScope / SiliconFlow / OpenAI."""

    name = "openai_compatible"

    def __init__(self, *, base_url: str, api_key: str, model: str = "text-embedding-v3",
                 timeout: float = 30.0, cost_meter: CostMeter | None = None) -> None:
        if not api_key:
            raise ProviderError("cloud embedding requires an API key")
        super().__init__(model=model, cost_meter=cost_meter)
        self.base_url = (base_url or "").strip().rstrip("/")
        self._api_key = api_key
        self.timeout = float(timeout)

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/embeddings"):
            return self.base_url
        if not self.base_url:
            raise ProviderError("cloud embedding requires EMBEDDING_API_BASE")
        return f"{self.base_url}/embeddings"

    def embed_text(self, text: str, *, metadata: Mapping[str, Any] | None = None) -> list[float]:
        import httpx

        started = time.perf_counter()
        try:
            response = httpx.post(
                self.endpoint,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={"model": self.model, "input": [text], "dimensions": self.dim},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"embedding request failed: {exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            raise ProviderError(f"embedding returned {response.status_code}")
        payload = response.json()
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not items or not isinstance(items[0].get("embedding"), list):
            raise ProviderError("embedding response is missing data[0].embedding")
        vector = l2_normalize(items[0]["embedding"], dim=self.dim)
        usage = payload.get("usage") if isinstance(payload, dict) else None
        tokens = int((usage or {}).get("prompt_tokens") or estimate_tokens(text))
        self.last_usage = self.cost_meter.record(
            provider=self.name, model=self.model, operation="embedding.embed",
            input_tokens=tokens, latency_ms=(time.perf_counter() - started) * 1000.0,
            metadata={"dim": self.dim, **dict(metadata or {})},
        )
        return vector


# ------------------------------------------------------------------- 语言模型
def _resolve_ref(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
        return schema
    return root.get("$defs", {}).get(ref.split("/")[-1], {})


def _schema_skeleton(node: dict[str, Any], root: dict[str, Any]) -> Any:
    """Build a deterministic, schema-shaped value (mock output, never a guess)."""
    node = _resolve_ref(node, root)
    if "anyOf" in node:
        branches = [item for item in node["anyOf"] if item.get("type") != "null"]
        return _schema_skeleton(branches[0], root) if branches else None
    kind = node.get("type")
    if kind == "object":
        properties = node.get("properties", {})
        required = set(node.get("required", []))
        return {key: _schema_skeleton(value, root) for key, value in properties.items() if key in required}
    if kind == "array":
        return []
    if kind == "integer":
        return 0
    if kind == "number":
        return 0.0
    if kind == "boolean":
        return False
    if kind == "string":
        return ""
    return None


class LLMProvider(ABC):
    """Text generation abstraction; only JSON output is consumed by Phase 5."""

    name = "llm"
    model = "unknown"
    is_mock = False

    def __init__(self, *, model: str | None = None, cost_meter: CostMeter | None = None) -> None:
        if model:
            self.model = model
        self.cost_meter = cost_meter if cost_meter is not None else CostMeter()
        self.last_usage: UsageRecord | None = None

    @abstractmethod
    def generate_json(self, prompt: str, *, schema: Any = None, system: str | None = None,
                      max_tokens: int = 1200, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Return a JSON object; ``schema`` is a pydantic model used for structure only."""


class MockLLMProvider(LLMProvider):
    """Offline LLM stand-in.

    It cannot understand Chinese semantics, so it returns a deterministic
    schema-shaped skeleton and the Phase 3-5 pipelines deliberately prefer their own
    deterministic heuristics whenever ``is_mock`` is true. Nothing is fabricated: the
    skeleton only contains empty/zero placeholders.
    """

    name = "mock"
    is_mock = True

    def __init__(self, *, model: str = "mock-llm-v1", cost_meter: CostMeter | None = None) -> None:
        super().__init__(model=model, cost_meter=cost_meter)

    def generate_json(self, prompt: str, *, schema: Any = None, system: str | None = None,
                      max_tokens: int = 1200, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        payload: dict[str, Any] = {}
        if schema is not None and hasattr(schema, "model_json_schema"):
            root = schema.model_json_schema()
            payload = _schema_skeleton(root, root) or {}
        self.last_usage = self.cost_meter.record(
            provider=self.name, model=self.model, operation="llm.generate_json",
            input_tokens=estimate_tokens(prompt) + estimate_tokens(system or ""),
            output_tokens=estimate_tokens(json.dumps(payload, ensure_ascii=False)),
            latency_ms=(time.perf_counter() - started) * 1000.0,
            metadata={"mock": True, "schema": getattr(schema, "__name__", None), **dict(metadata or {})},
        )
        return payload


class OpenAICompatibleLLMProvider(LLMProvider):
    """Chat-completions JSON mode (DeepSeek / DashScope compatible mode / vLLM)."""

    name = "openai_compatible"

    def __init__(self, *, base_url: str, api_key: str, model: str = "deepseek-chat",
                 timeout: float = 60.0, cost_meter: CostMeter | None = None,
                 provider_name: str = "cloud") -> None:
        if not api_key or not base_url:
            raise ProviderError("cloud LLM requires LLM_API_BASE and LLM_API_KEY")
        super().__init__(model=model, cost_meter=cost_meter)
        self.base_url = base_url.strip().rstrip("/")
        self._api_key = api_key
        self.timeout = float(timeout)
        self.name = provider_name

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def generate_json(self, prompt: str, *, schema: Any = None, system: str | None = None,
                      max_tokens: int = 1200, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        import httpx

        messages = [{"role": "system", "content": system or "You reply with a single JSON object."}]
        messages.append({"role": "user", "content": prompt})
        started = time.perf_counter()
        try:
            response = httpx.post(
                self.endpoint,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={"model": self.model, "messages": messages, "temperature": 0.2,
                      "max_tokens": int(max_tokens), "response_format": {"type": "json_object"}},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"LLM request failed: {exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            raise ProviderError(f"LLM returned {response.status_code}")
        payload = response.json()
        try:
            content = payload["choices"][0]["message"]["content"]
            parsed = json.loads(content)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderError("LLM response is not a JSON object") from exc
        usage = payload.get("usage") or {}
        self.last_usage = self.cost_meter.record(
            provider=self.name, model=self.model, operation="llm.generate_json",
            input_tokens=int(usage.get("prompt_tokens") or estimate_tokens(prompt)),
            output_tokens=int(usage.get("completion_tokens") or estimate_tokens(content)),
            latency_ms=(time.perf_counter() - started) * 1000.0,
            metadata=dict(metadata or {}),
        )
        return parsed if isinstance(parsed, dict) else {}


# ------------------------------------------------------------------- 视觉模型
@dataclass(slots=True)
class VLMAnalysis:
    """One structured frame/scene reading."""

    scene: str
    caption: str
    people_count: int
    actions: list[str]
    mood: str
    camera_movement: str
    highlight_score: float
    provider: str = "mock"
    model: str = "mock-vlm-v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene": self.scene,
            "caption": self.caption,
            "people_count": self.people_count,
            "actions": list(self.actions),
            "mood": self.mood,
            "camera_movement": self.camera_movement,
            "highlight_score": _round(self.highlight_score, 2),
            "provider": self.provider,
            "model": self.model,
        }


class VLMProvider(ABC):
    """Vision-language abstraction for segment tagging and live shooting advice."""

    name = "vlm"
    model = "unknown"
    is_mock = False

    def __init__(self, *, model: str | None = None, cost_meter: CostMeter | None = None) -> None:
        if model:
            self.model = model
        self.cost_meter = cost_meter if cost_meter is not None else CostMeter()
        self.last_usage: UsageRecord | None = None

    @abstractmethod
    def analyze(self, frames: Sequence[bytes], *, transcript: str | None = None,
                hint: str | None = None, metadata: Mapping[str, Any] | None = None) -> VLMAnalysis:
        """Return a structured reading for the given frame(s)."""


class MockVLMProvider(VLMProvider):
    """Deterministic scene reading: keywords first, frame digest as the tie-breaker."""

    name = "mock"
    is_mock = True

    def __init__(self, *, model: str = "mock-vlm-v1", cost_meter: CostMeter | None = None) -> None:
        super().__init__(model=model, cost_meter=cost_meter)

    def analyze(self, frames: Sequence[bytes], *, transcript: str | None = None,
                hint: str | None = None, metadata: Mapping[str, Any] | None = None) -> VLMAnalysis:
        started = time.perf_counter()
        text = " ".join(part for part in (hint, transcript, json.dumps(dict(metadata or {}),
                                                                      ensure_ascii=False)) if part)
        scene = detect_scene(text) or deterministic_scene(b"".join(frames or [b""]))
        profile = SCENE_PROFILES.get(scene) or SCENE_PROFILES["daily"]
        result = VLMAnalysis(
            scene=profile.scene,
            caption=profile.caption,
            people_count=profile.people_count,
            actions=list(profile.actions),
            mood=profile.mood,
            camera_movement=profile.camera_movement,
            highlight_score=profile.highlight_score,
            provider=self.name,
            model=self.model,
        )
        self.last_usage = self.cost_meter.record(
            provider=self.name, model=self.model, operation="vlm.analyze",
            input_tokens=estimate_tokens(text) + sum(len(frame) // 256 for frame in frames or []),
            latency_ms=(time.perf_counter() - started) * 1000.0,
            metadata={"mock": True, "frames": len(frames or []), **dict(metadata or {})},
        )
        return result


class OpenAICompatibleVLMProvider(VLMProvider):
    """Vision chat-completions (Qwen-VL / any OpenAI-compatible multimodal endpoint)."""

    name = "openai_compatible"

    def __init__(self, *, base_url: str, api_key: str, model: str = "qwen-vl-max",
                 timeout: float = 60.0, cost_meter: CostMeter | None = None) -> None:
        if not api_key or not base_url:
            raise ProviderError("cloud VLM requires VLM_API_BASE and VLM_API_KEY")
        super().__init__(model=model, cost_meter=cost_meter)
        self.base_url = base_url.strip().rstrip("/")
        self._api_key = api_key
        self.timeout = float(timeout)

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def analyze(self, frames: Sequence[bytes], *, transcript: str | None = None,
                hint: str | None = None, metadata: Mapping[str, Any] | None = None) -> VLMAnalysis:
        import base64

        import httpx

        content: list[dict[str, Any]] = [{
            "type": "text",
            "text": (
                "描述这一帧画面，输出 JSON：scene/caption/people_count/actions/mood/"
                "camera_movement/highlight_score。上下文：" + " ".join(
                    part for part in (hint, transcript) if part
                )
            ),
        }]
        for frame in list(frames or [])[:2]:
            encoded = base64.b64encode(frame).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}})
        started = time.perf_counter()
        try:
            response = httpx.post(
                self.endpoint,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={"model": self.model, "temperature": 0.2,
                      "messages": [{"role": "user", "content": content}]},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"VLM request failed: {exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            raise ProviderError(f"VLM returned {response.status_code}")
        payload = response.json()
        try:
            text = payload["choices"][0]["message"]["content"]
            parsed = json.loads(text)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderError("VLM response is not a JSON object") from exc
        usage = payload.get("usage") or {}
        self.last_usage = self.cost_meter.record(
            provider=self.name, model=self.model, operation="vlm.analyze",
            input_tokens=int(usage.get("prompt_tokens") or estimate_tokens(json.dumps(parsed))),
            output_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=(time.perf_counter() - started) * 1000.0,
            metadata=dict(metadata or {}),
        )
        profile = SCENE_PROFILES.get(detect_scene(parsed.get("scene")) or "daily")
        return VLMAnalysis(
            scene=str(parsed.get("scene") or profile.scene)[:120],
            caption=str(parsed.get("caption") or profile.caption)[:500],
            people_count=max(0, int(parsed.get("people_count") or profile.people_count)),
            actions=[str(item)[:32] for item in (parsed.get("actions") or list(profile.actions))][:6],
            mood=str(parsed.get("mood") or profile.mood)[:32],
            camera_movement=str(parsed.get("camera_movement") or profile.camera_movement)[:32],
            highlight_score=clamp(float(parsed.get("highlight_score") or profile.highlight_score), 0, 100),
            provider=self.name,
            model=self.model,
        )


# --------------------------------------------------------------------- 工厂
def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def get_cost_meter() -> CostMeter:
    """Process-wide meter shared by every provider created through the factories."""
    global _DEFAULT_METER
    if _DEFAULT_METER is None:
        _DEFAULT_METER = CostMeter()
    return _DEFAULT_METER


_DEFAULT_METER: CostMeter | None = None


def get_llm_provider(*, cost_meter: CostMeter | None = None) -> LLMProvider:
    meter = cost_meter if cost_meter is not None else get_cost_meter()
    if env_flag("MOCK_AI", True) or not os.environ.get("LLM_API_KEY"):
        return MockLLMProvider(cost_meter=meter)
    return OpenAICompatibleLLMProvider(
        base_url=os.environ.get("LLM_API_BASE", ""),
        api_key=os.environ["LLM_API_KEY"],
        model=os.environ.get("LLM_MODEL", "deepseek-chat"),
        cost_meter=meter,
    )


def get_vlm_provider(*, cost_meter: CostMeter | None = None) -> VLMProvider:
    meter = cost_meter if cost_meter is not None else get_cost_meter()
    if env_flag("MOCK_AI", True) or not os.environ.get("VLM_API_KEY"):
        return MockVLMProvider(cost_meter=meter)
    return OpenAICompatibleVLMProvider(
        base_url=os.environ.get("VLM_API_BASE", ""),
        api_key=os.environ["VLM_API_KEY"],
        model=os.environ.get("VLM_MODEL", "qwen-vl-max"),
        cost_meter=meter,
    )


def get_embedding_provider(*, cost_meter: CostMeter | None = None) -> EmbeddingProvider:
    meter = cost_meter if cost_meter is not None else get_cost_meter()
    if env_flag("MOCK_AI", True) or not os.environ.get("EMBEDDING_API_KEY"):
        return MockEmbeddingProvider(cost_meter=meter)
    return OpenAICompatibleEmbeddingProvider(
        base_url=os.environ.get("EMBEDDING_API_BASE", ""),
        api_key=os.environ["EMBEDDING_API_KEY"],
        model=os.environ.get("EMBEDDING_MODEL", "text-embedding-v3"),
        cost_meter=meter,
    )


class ProviderRegistry:
    """Lazily built provider bundle bound to an app instance.

    ``app.state.providers`` holds one registry, so a test (or a deployment override)
    can replace ``registry.vlm`` with a slow provider without touching module globals.
    """

    def __init__(self, *, cost_meter: CostMeter | None = None) -> None:
        self.cost_meter = cost_meter if cost_meter is not None else CostMeter()
        self._llm: LLMProvider | None = None
        self._vlm: VLMProvider | None = None
        self._embedding: EmbeddingProvider | None = None

    @property
    def llm(self) -> LLMProvider:
        if self._llm is None:
            self._llm = get_llm_provider(cost_meter=self.cost_meter)
        return self._llm

    @llm.setter
    def llm(self, value: LLMProvider) -> None:
        self._llm = value

    @property
    def vlm(self) -> VLMProvider:
        if self._vlm is None:
            self._vlm = get_vlm_provider(cost_meter=self.cost_meter)
        return self._vlm

    @vlm.setter
    def vlm(self, value: VLMProvider) -> None:
        self._vlm = value

    @property
    def embedding(self) -> EmbeddingProvider:
        if self._embedding is None:
            self._embedding = get_embedding_provider(cost_meter=self.cost_meter)
        return self._embedding

    @embedding.setter
    def embedding(self, value: EmbeddingProvider) -> None:
        self._embedding = value

    def summary(self) -> dict[str, Any]:
        return self.cost_meter.summary()


__all__ = [
    "DEFAULT_COST_TABLE",
    "EMBEDDING_DIM",
    "CostMeter",
    "EmbeddingProvider",
    "LLMProvider",
    "MockEmbeddingProvider",
    "MockLLMProvider",
    "MockVLMProvider",
    "OpenAICompatibleEmbeddingProvider",
    "OpenAICompatibleLLMProvider",
    "OpenAICompatibleVLMProvider",
    "ProviderError",
    "ProviderRegistry",
    "UsageRecord",
    "VLMAnalysis",
    "VLMProvider",
    "clamp",
    "cosine_similarity",
    "env_flag",
    "estimate_tokens",
    "get_cost_meter",
    "get_embedding_provider",
    "get_llm_provider",
    "get_vlm_provider",
    "l2_normalize",
]
