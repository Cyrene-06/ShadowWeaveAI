"""Phase 7 rendering: TTS, SRT and CPU-friendly FFmpeg / OpenCV MP4 output.

Design goals:

* **CPU-only**: ``-preset veryfast -crf 23 -threads 2`` keeps a laptop fan quiet; the
  OpenCV fallback writes the film with ``cv2.VideoWriter`` when no ``ffmpeg`` exists.
* **Deterministic command**: :func:`build_ffmpeg_command` is a pure function, so a test
  can assert ``xfade`` / ``amix`` / ``subtitles`` / ``-preset veryfast`` without
  executing anything.
* **Real artefacts**: :func:`render_edl` always writes a playable MP4 (H.264 when
  FFmpeg is available, MPEG-4 part 2 through OpenCV otherwise) and returns its size.
* **Metered TTS**: both providers record ``tts.synthesize`` usage on the shared
  :class:`~sw_ai.providers.CostMeter`, so Phase 8's cost panel sees the narration too.

Renderer inputs are plain paths: the API resolves object-storage keys to local files
(``artifact_dir``) and passes a ``resolve`` callable, which keeps this module free of
database and storage concerns.
"""

from __future__ import annotations

import asyncio
import io
import math
import os
import shutil
import subprocess
import time
import wave
from abc import ABC, abstractmethod
from array import array
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from sw_contracts.director import (
    AudioTrackItem,
    EDLDocument,
    SubtitleTrackItem,
    VideoTrackItem,
)
from sw_contracts.validation import RuleError

from .edl_engine import parse_resolution
from .providers import CostMeter, env_flag, get_cost_meter

#: Default voice names (identical to the official edge-tts Chinese voices).
DEFAULT_FEMALE_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_MALE_VOICE = "zh-CN-YunxiNeural"

#: Mock WAV parameters: 16 kHz / mono / 16-bit is light and universally readable.
MOCK_SAMPLE_RATE = 16_000
MOCK_SAMPLE_WIDTH = 2
MOCK_CHANNELS = 1
MOCK_SECONDS_PER_CHAR = 0.06
MOCK_MIN_DURATION_SEC = 0.4
MOCK_MAX_DURATION_SEC = 30.0

#: Longest transition allowed at a cut (seconds).
MAX_TRANSITION_SEC = 0.5
#: BGM gain with and without a voiceover on top (the "duck" value).
BGM_BASE_VOLUME = 0.35
BGM_DUCK_VOLUME = 0.12
#: Defensive cap for the OpenCV path (a broken EDL must not render forever).
MAX_OUTPUT_FRAMES = 3000
#: CPU-friendly encoder settings, mirrored in the tests.
FFMPEG_PRESET = "veryfast"
FFMPEG_CRF = 23
FFMPEG_THREADS = 2
FFMPEG_AUDIO_RATE = 44_100


# ------------------------------------------------------------------------- TTS
@dataclass(slots=True)
class TTSResult:
    """One synthesis result."""

    audio_bytes: bytes
    media_type: str
    duration_sec: float
    voice: str

    @property
    def size_bytes(self) -> int:
        return len(self.audio_bytes)

    @property
    def extension(self) -> str:
        if "wav" in self.media_type:
            return ".wav"
        if "mpeg" in self.media_type or "mp3" in self.media_type:
            return ".mp3"
        return ".bin"


def resolve_voice(voice: str | None, default: str = DEFAULT_FEMALE_VOICE) -> str:
    value = (voice or "").strip()
    if not value:
        return default
    if value.lower() in {"male", "man", "男", "男声", "yunxi"}:
        return DEFAULT_MALE_VOICE
    if value.lower() in {"female", "woman", "女", "女声", "xiaoxiao"}:
        return DEFAULT_FEMALE_VOICE
    return value


def estimate_speech_duration(text: str) -> float:
    """Rough Chinese reading time (4 characters per second, 0.6 s floor)."""
    return max(0.6, len((text or "").strip()) / 4.0)


class TTSProvider(ABC):
    """Text-to-speech abstraction (synchronous so the API stays synchronous)."""

    name = "tts"
    model = "unknown"
    is_mock = False

    def __init__(self, *, voice: str = DEFAULT_FEMALE_VOICE, cost_meter: CostMeter | None = None) -> None:
        self.voice = resolve_voice(voice)
        self.cost_meter = cost_meter if cost_meter is not None else get_cost_meter()
        self.last_usage: Any = None

    @abstractmethod
    def synthesize(self, text: str, *, voice: str | None = None) -> TTSResult:
        """Synthesise one narration line."""

    def _validate_text(self, text: str) -> str:
        value = (text or "").strip()
        if not value:
            raise RuleError("INVALID_ARGUMENT", "旁白文本不能为空")
        return value

    def _record(self, *, duration_sec: float, latency_ms: float, chars: int) -> None:
        self.last_usage = self.cost_meter.record(
            provider=self.name,
            model=self.model,
            operation="tts.synthesize",
            input_tokens=chars,
            latency_ms=latency_ms,
            metadata={"chars": chars, "duration_sec": round(duration_sec, 3), "mock": self.is_mock},
        )


class MockTTSProvider(TTSProvider):
    """``MOCK_AI=true``: a valid, deterministic 16-bit PCM WAV built with ``wave``."""

    name = "mock-tts"
    model = "wave-pcm-mock"
    is_mock = True

    def synthesize(self, text: str, *, voice: str | None = None) -> TTSResult:
        content = self._validate_text(text)
        selected = resolve_voice(voice, self.voice)
        started = time.perf_counter()
        duration = min(
            MOCK_MAX_DURATION_SEC,
            max(MOCK_MIN_DURATION_SEC, MOCK_SECONDS_PER_CHAR * len(content)),
        )
        audio = _build_wav_bytes(duration)
        self._record(
            duration_sec=duration,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            chars=len(content),
        )
        return TTSResult(
            audio_bytes=audio,
            media_type="audio/wav",
            duration_sec=round(duration, 3),
            voice=selected,
        )


class EdgeTTSProvider(TTSProvider):
    """Production path: ``edge-tts`` Chinese narration (no API key, needs network)."""

    name = "edge-tts"
    model = "edge-tts"
    is_mock = False

    def __init__(self, *, voice: str = DEFAULT_FEMALE_VOICE, rate: str = "+0%",
                 volume: str = "+0%", cost_meter: CostMeter | None = None) -> None:
        super().__init__(voice=voice, cost_meter=cost_meter)
        self.rate = rate
        self.volume = volume

    def synthesize(self, text: str, *, voice: str | None = None) -> TTSResult:
        content = self._validate_text(text)
        selected = resolve_voice(voice, self.voice)
        started = time.perf_counter()
        try:
            audio, boundary_sec = asyncio.run(self._stream(content, selected))
        except RuleError:
            raise
        except Exception as exc:  # noqa: BLE001 - network / dependency failures
            raise RuleError(
                "DEPENDENCY_UNAVAILABLE", f"edge-tts 语音合成失败：{exc.__class__.__name__}"
            ) from exc
        if not audio:
            raise RuleError("DEPENDENCY_UNAVAILABLE", "edge-tts 未返回音频数据")
        duration = boundary_sec or estimate_speech_duration(content)
        self._record(
            duration_sec=duration,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            chars=len(content),
        )
        return TTSResult(
            audio_bytes=audio,
            media_type="audio/mpeg",
            duration_sec=round(duration, 3),
            voice=selected,
        )

    async def _stream(self, text: str, voice: str) -> tuple[bytes, float]:
        import edge_tts  # imported lazily: the mock path never loads the network stack

        communicate = edge_tts.Communicate(text, voice, rate=self.rate, volume=self.volume)
        chunks: list[bytes] = []
        boundary = 0.0
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                chunks.append(bytes(chunk["data"]))
            elif chunk.get("type") == "WordBoundary":
                # edge-tts reports 100-nanosecond units.
                boundary = max(
                    boundary,
                    (float(chunk.get("offset") or 0.0) + float(chunk.get("duration") or 0.0))
                    / 10_000_000.0,
                )
        return b"".join(chunks), boundary


def _build_wav_bytes(duration_sec: float) -> bytes:
    """Deterministic low-volume sine with a slow envelope (readable by any player)."""
    sample_count = max(1, int(duration_sec * MOCK_SAMPLE_RATE))
    samples = array("h")
    for index in range(sample_count):
        moment = index / MOCK_SAMPLE_RATE
        envelope = 0.55 + 0.35 * math.sin(2 * math.pi * 3.0 * moment)
        value = int(1800 * envelope * math.sin(2 * math.pi * 220.0 * moment))
        samples.append(max(-32768, min(32767, value)))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(MOCK_CHANNELS)
        handle.setsampwidth(MOCK_SAMPLE_WIDTH)
        handle.setframerate(MOCK_SAMPLE_RATE)
        handle.writeframes(samples.tobytes())
    return buffer.getvalue()


def get_tts_provider(*, cost_meter: CostMeter | None = None, voice: str | None = None) -> TTSProvider:
    """Mock by default (``MOCK_AI=true``); edge-tts only when explicitly enabled."""
    if env_flag("MOCK_AI", True):
        return MockTTSProvider(voice=voice or DEFAULT_FEMALE_VOICE, cost_meter=cost_meter)
    return EdgeTTSProvider(voice=voice or DEFAULT_FEMALE_VOICE, cost_meter=cost_meter)


# ------------------------------------------------------------------------- SRT
def format_srt_time(seconds: float) -> str:
    """Seconds -> ``HH:MM:SS,mmm``."""
    total_ms = max(0, int(round(float(seconds) * 1000.0)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def generate_srt(subtitles: Sequence[SubtitleTrackItem]) -> str:
    """Standard SRT text; illegal intervals are skipped instead of emitted broken."""
    ordered = sorted(
        (item for item in subtitles if float(item.end_sec) > float(item.start_sec)),
        key=lambda item: (float(item.start_sec), float(item.end_sec), item.id),
    )
    blocks: list[str] = []
    for item in ordered:
        text = (item.text or "").replace("\r\n", "\n").strip()
        if not text:
            continue
        blocks.append(
            f"{len(blocks) + 1}\n"
            f"{format_srt_time(item.start_sec)} --> {format_srt_time(item.end_sec)}\n{text}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


# ---------------------------------------------------------------------- FFmpeg
def resolve_ffmpeg(binary: str | None = None) -> str | None:
    """Return an executable FFmpeg path, or ``None`` so the caller can fall back."""
    candidate = binary or os.environ.get("FFMPEG_BIN") or ""
    if candidate:
        found = shutil.which(candidate) or (candidate if Path(candidate).is_file() else None)
        if found:
            return str(found)
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return None


def _has_audio_stream(path: Path, ffmpeg_bin: str) -> bool:
    probe = shutil.which("ffprobe")
    if probe:
        cmd = [probe, "-v", "error", "-select_streams", "a:0", "-show_entries",
               "stream=index", "-of", "csv=p=0", str(path)]
    else:
        # The bundled FFmpeg can check the stream map even without ffprobe on PATH.
        cmd = [ffmpeg_bin, "-v", "error", "-nostdin", "-i", str(path),
               "-map", "0:a:0", "-t", "0", "-f", "null", "-"]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and (not probe or bool(result.stdout.strip()))


def _escape_filter_path(path: str | Path) -> str:
    return str(Path(path)).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def build_subtitle_filter(srt_path: str | Path, font_path: str | Path | None = None) -> str:
    """``subtitles`` filter with a Chinese font name and escaped Windows paths."""
    parts = [f"filename='{_escape_filter_path(srt_path)}'"]
    font_name = "Microsoft YaHei"
    if font_path:
        font = Path(font_path)
        parts.append(f"fontsdir='{_escape_filter_path(font.parent)}'")
        font_name = font.stem or font_name
    parts.append(
        "force_style='"
        f"FontName={font_name},FontSize=22,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H80000000,BorderStyle=1,Outline=1,Shadow=0,MarginV=24'"
    )
    return "subtitles=" + ":".join(parts)


def _sorted_audio(tracks: Sequence[AudioTrackItem], track_type: str) -> list[AudioTrackItem]:
    return sorted(
        (item for item in tracks if item.track_type == track_type),
        key=lambda item: (float(item.start_sec), item.id),
    )


def _ambient_inputs(
    tracks: Sequence[AudioTrackItem], clips: Sequence[tuple[VideoTrackItem, Path]],
) -> list[tuple[AudioTrackItem, int]]:
    by_node = {clip.narrative_node_id: index for index, (clip, _path) in enumerate(clips)}
    by_key = {
        (clip.narrative_node_id, clip.asset_key): index for index, (clip, _path) in enumerate(clips)
    }
    inputs = []
    for audio in _sorted_audio(tracks, "ambient"):
        if audio.audio_key is None:
            index = by_node.get(audio.narrative_node_id)
        else:
            index = by_key.get((audio.narrative_node_id, audio.audio_key))
        if index is not None:
            inputs.append((audio, index))
    return inputs


def build_ffmpeg_command(
    edl: EDLDocument,
    clips: Sequence[tuple[VideoTrackItem, Path]],
    bgm: Sequence[tuple[AudioTrackItem, Path]],
    voiceovers: Sequence[tuple[AudioTrackItem, Path]],
    srt_path: Path | None,
    output_path: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    font_path: Path | None = None,
    ambient_paths: set[Path] | None = None,
) -> list[str]:
    """Deterministically build the FFmpeg argument list (no filesystem access)."""
    if not clips:
        raise RuleError("INVALID_ARGUMENT", "EDL 没有可渲染的视频轨")
    width, height = parse_resolution(edl.resolution)
    fps = int(edl.fps or 30)
    total = max(0.1, float(edl.total_duration_sec or 0.0))

    args: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    for _clip, path in clips:
        args.extend(["-i", str(path)])
    for _audio, path in bgm:
        args.extend(["-stream_loop", "-1", "-i", str(path)])
    for _audio, path in voiceovers:
        args.extend(["-i", str(path)])

    filters: list[str] = []
    labels: list[str] = []
    for position, (clip, _path) in enumerate(clips):
        label = f"v{position}"
        # ``setpts=(PTS-STARTPTS)/speed`` makes the rendered clip length equal the EDL
        # timeline length (<1 slows down), which keeps burned subtitles aligned.
        speed = max(0.1, float(clip.speed or 1.0))
        filters.append(
            f"[{position}:v]trim=start={float(clip.source_in):.3f}:end={float(clip.source_out):.3f},"
            f"setpts=(PTS-STARTPTS)/{speed:.4f},"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},fps={fps},setsar=1,format=yuv420p[{label}]"
        )
        labels.append(label)

    current = labels[0]
    current_duration = max(0.1, float(clips[0][0].timeline_out - clips[0][0].timeline_in))
    for position in range(1, len(labels)):
        clip = clips[position][0]
        clip_duration = max(0.1, float(clip.timeline_out - clip.timeline_in))
        if str(clip.transition_in) in {"fade", "crossfade"}:
            transition = round(
                max(0.1, min(MAX_TRANSITION_SEC, current_duration / 2.0, clip_duration / 2.0)), 3
            )
            offset = round(max(0.0, current_duration - transition), 3)
            label = f"vx{position}"
            filters.append(
                f"[{current}][v{position}]xfade=transition=fade:"
                f"duration={transition}:offset={offset}[{label}]"
            )
            current_duration = round(current_duration + clip_duration - transition, 3)
        else:
            label = f"vc{position}"
            filters.append(f"[{current}][v{position}]concat=n=2:v=1:a=0[{label}]")
            current_duration = round(current_duration + clip_duration, 3)
        current = label

    video_label = current
    if srt_path is not None and edl.subtitle_tracks:
        filters.append(f"[{current}]{build_subtitle_filter(srt_path, font_path)}[vsub]")
        video_label = "vsub"

    audio_labels: list[str] = []
    for position, (audio, index) in enumerate(_ambient_inputs(edl.audio_tracks, clips)):
        if ambient_paths is not None and clips[index][1] not in ambient_paths:
            continue
        clip = clips[index][0]
        duration = max(0.1, float(audio.end_sec - audio.start_sec))
        delay_ms = max(0, int(round(float(audio.start_sec) * 1000)))
        label = f"amb{position}"
        filters.append(
            f"[{index}:a]atrim=start={float(clip.source_in):.3f}:end={float(clip.source_out):.3f},"
            f"asetpts=PTS-STARTPTS,volume={float(audio.volume):.3f},"
            f"adelay={delay_ms}|{delay_ms},apad=whole_dur={duration:.3f}[{label}]"
        )
        audio_labels.append(label)

    has_voiceover = bool(voiceovers)
    offset = len(clips)
    for position, (audio, _path) in enumerate(bgm):
        index = offset + position
        duration = max(0.1, float(audio.end_sec - audio.start_sec))
        fade_in = max(0.0, min(float(audio.fade_in), duration / 2.0))
        fade_out = max(0.0, min(float(audio.fade_out), duration / 2.0))
        delay_ms = max(0, int(round(float(audio.start_sec) * 1000)))
        # Ducking: the BGM bed is lowered whenever a narration line is present.
        ducked = BGM_DUCK_VOLUME if has_voiceover and audio.duck_under_voiceover else float(audio.volume)
        label = f"bgm{position}"
        filters.append(
            f"[{index}:a]atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
            f"volume={float(audio.volume):.3f},"
            f"afade=t=in:st=0:d={fade_in:.3f},"
            f"afade=t=out:st={max(0.0, duration - fade_out):.3f}:d={fade_out:.3f},"
            f"volume={ducked:.3f},adelay={delay_ms}|{delay_ms}[{label}]"
        )
        audio_labels.append(label)

    offset += len(bgm)
    for position, (audio, _path) in enumerate(voiceovers):
        index = offset + position
        delay_ms = max(0, int(round(float(audio.start_sec) * 1000)))
        label = f"vo{position}"
        filters.append(
            f"[{index}:a]adelay={delay_ms}|{delay_ms},volume={float(audio.volume):.3f},"
            f"apad=whole_dur={total:.3f}[{label}]"
        )
        audio_labels.append(label)

    if audio_labels:
        joined = "".join(f"[{label}]" for label in audio_labels)
        filters.append(
            f"{joined}amix=inputs={len(audio_labels)}:duration=longest:"
            "dropout_transition=0:normalize=0[aout]"
        )
    else:
        args.extend(
            ["-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate={FFMPEG_AUDIO_RATE}"]
        )
        filters.append(f"[{offset + len(bgm) + len(voiceovers)}:a]anull[aout]")

    args.extend(["-filter_complex", ";".join(filters)])
    args.extend(["-map", f"[{video_label}]", "-map", "[aout]"])
    args.extend(
        [
            "-c:v", "libx264", "-preset", FFMPEG_PRESET, "-crf", str(FFMPEG_CRF),
            "-threads", str(FFMPEG_THREADS), "-pix_fmt", "yuv420p", "-r", str(fps),
            "-c:a", "aac", "-b:a", "128k", "-ar", str(FFMPEG_AUDIO_RATE),
            "-t", f"{total:.3f}", "-movflags", "+faststart", str(output_path),
        ]
    )
    return args


# --------------------------------------------------------------------- render
@dataclass(slots=True)
class RenderOutcome:
    """What the API needs to persist after a successful render."""

    output_path: Path
    method: str
    video_bytes: int
    elapsed_sec: float
    srt_content: str | None
    voiceover_count: int
    rendered_clips: int


Resolver = Callable[[str], Path | None]


def render_edl(
    edl: EDLDocument,
    *,
    output_path: Path,
    workdir: Path,
    resolve: Resolver,
    tts: TTSProvider,
    ffmpeg_bin: str | None = None,
    font_path: Path | None = None,
) -> RenderOutcome:
    """Render the document to ``output_path`` (FFmpeg if available, else OpenCV)."""
    started = time.perf_counter()
    workdir.mkdir(parents=True, exist_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    clips: list[tuple[VideoTrackItem, Path]] = []
    for clip in sorted(edl.video_tracks, key=lambda item: float(item.timeline_in)):
        path = resolve(clip.asset_key) if clip.asset_key else None
        if path is None or not Path(path).is_file():
            continue
        clips.append((clip, Path(path)))
    if not clips:
        raise RuleError("DEPENDENCY_UNAVAILABLE", "渲染失败：没有任何可用的本地素材")

    bgm: list[tuple[AudioTrackItem, Path]] = []
    for audio in _sorted_audio(edl.audio_tracks, "bgm"):
        path = resolve(audio.audio_key) if audio.audio_key else None
        if path is None or not Path(path).is_file():
            # A missing library file must not fail the film: it is simply silent.
            continue
        bgm.append((audio, Path(path)))

    voiceovers: list[tuple[AudioTrackItem, Path]] = []
    for position, audio in enumerate(_sorted_audio(edl.audio_tracks, "voiceover")):
        text = (audio.voiceover_text or "").strip()
        if not text:
            continue
        result = tts.synthesize(text)
        target = workdir / f"voice-{position}{result.extension}"
        target.write_bytes(result.audio_bytes)
        voiceovers.append((audio, target))

    subtitle_text = generate_srt(edl.subtitle_tracks)
    srt_path: Path | None = None
    if subtitle_text:
        srt_path = workdir / "subtitles.srt"
        srt_path.write_text(subtitle_text, encoding="utf-8")

    method = "opencv"
    binary = resolve_ffmpeg(ffmpeg_bin)
    if binary:
        try:
            paths = {clips[index][1] for _, index in _ambient_inputs(edl.audio_tracks, clips)}
            ambient_paths = {path for path in paths if _has_audio_stream(path, binary)}
            command = build_ffmpeg_command(
                edl, clips, bgm, voiceovers, srt_path, output_path,
                ffmpeg_bin=binary, font_path=font_path, ambient_paths=ambient_paths,
            )
            completed = subprocess.run(command, capture_output=True, timeout=900, check=False)
            if completed.returncode == 0 and _valid_video(output_path):
                method = "ffmpeg"
        except (OSError, subprocess.SubprocessError, RuleError):
            # Any FFmpeg problem degrades to OpenCV instead of failing the request.
            method = "opencv"

    if method != "ffmpeg":
        frames = _render_with_opencv(edl, clips, output_path)
        if frames <= 0 or not _valid_video(output_path):
            raise RuleError("DEPENDENCY_UNAVAILABLE", "渲染失败：未能生成有效 MP4 产物")

    return RenderOutcome(
        output_path=output_path,
        method=method,
        video_bytes=output_path.stat().st_size,
        elapsed_sec=round(time.perf_counter() - started, 3),
        srt_content=subtitle_text or None,
        voiceover_count=len(voiceovers),
        rendered_clips=len(clips),
    )


def _render_with_opencv(
    edl: EDLDocument,
    clips: Sequence[tuple[VideoTrackItem, Path]],
    output_path: Path,
) -> int:
    """Frame-by-frame concatenation into a real, readable MP4 (no audio track)."""
    width, height = parse_resolution(edl.resolution)
    fps = int(edl.fps or 30)
    writer = cv2.VideoWriter(
        str(output_path), cv2.VideoWriter_fourcc(*"mp4v"), float(fps), (width, height)
    )
    if not writer.isOpened():  # pragma: no cover - depends on the local OpenCV build
        raise RuleError("DEPENDENCY_UNAVAILABLE", "OpenCV 无法创建 MP4 编码器")

    written = 0
    try:
        for clip, path in clips:
            capture = cv2.VideoCapture(str(path))
            if not capture.isOpened():
                continue
            try:
                duration = max(0.1, float(clip.timeline_out) - float(clip.timeline_in))
                frame_count = max(1, int(round(duration * fps)))
                speed = max(0.1, float(clip.speed or 1.0))
                last: np.ndarray | None = None
                for frame_index in range(frame_count):
                    if written >= MAX_OUTPUT_FRAMES:
                        break
                    timestamp = float(clip.source_in) + (frame_index / float(fps)) * speed
                    capture.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000.0)
                    ok, frame = capture.read()
                    if not ok or frame is None:
                        if last is None:
                            break
                        frame = last
                    last = frame
                    writer.write(_fit_cover(frame, width, height))
                    written += 1
            finally:
                capture.release()
            if written >= MAX_OUTPUT_FRAMES:
                break
    finally:
        writer.release()
    return written


def _fit_cover(frame: np.ndarray, width: int, height: int) -> np.ndarray:
    """Scale-and-crop to the target frame (the equivalent of FFmpeg scale+crop)."""
    frame_height, frame_width = frame.shape[:2]
    if frame_width <= 0 or frame_height <= 0:  # pragma: no cover - defensive
        return np.zeros((height, width, 3), dtype=np.uint8)
    scale = max(width / frame_width, height / frame_height)
    new_width = max(width, int(math.ceil(frame_width * scale)))
    new_height = max(height, int(math.ceil(frame_height * scale)))
    resized = cv2.resize(frame, (new_width, new_height), interpolation=cv2.INTER_LINEAR)
    x_offset = max(0, (new_width - width) // 2)
    y_offset = max(0, (new_height - height) // 2)
    cropped = resized[y_offset:y_offset + height, x_offset:x_offset + width]
    if cropped.shape[0] != height or cropped.shape[1] != width:
        cropped = cv2.resize(cropped, (width, height))
    return cropped


def _valid_video(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


__all__ = [
    "BGM_BASE_VOLUME",
    "BGM_DUCK_VOLUME",
    "DEFAULT_FEMALE_VOICE",
    "DEFAULT_MALE_VOICE",
    "FFMPEG_PRESET",
    "FFMPEG_THREADS",
    "MAX_TRANSITION_SEC",
    "EdgeTTSProvider",
    "MockTTSProvider",
    "RenderOutcome",
    "TTSProvider",
    "TTSResult",
    "build_ffmpeg_command",
    "build_subtitle_filter",
    "estimate_speech_duration",
    "format_srt_time",
    "generate_srt",
    "get_tts_provider",
    "render_edl",
    "resolve_ffmpeg",
    "resolve_voice",
]
