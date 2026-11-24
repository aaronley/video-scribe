"""FFprobe metadata probing with a fast partial-content SHA-256 fingerprint."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from video_scribe.schemas.video import VideoMeta

_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB head + 1 MiB tail keeps multi-GB hashing < 10 ms
_PROBE_TIMEOUT_SEC = 120.0


class ProbeError(RuntimeError):
    """Raised when ffprobe is missing or cannot decode video metadata."""


def _ffprobe_executable() -> str:
    executable = shutil.which("ffprobe")
    if executable is None:
        raise ProbeError("ffprobe executable not found on PATH; install FFmpeg and retry")
    return executable


def _to_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0.0 else None


def _parse_rate(value: str | None) -> float | None:
    """Parse ffprobe rational frame rates such as ``30000/1001``."""
    if not value:
        return None
    text = str(value).strip()
    if "/" in text:
        numerator, _, denominator = text.partition("/")
        num = _to_float(numerator)
        den = _to_float(denominator)
        if num is None or den is None:
            return None
        return num / den
    return _to_float(text)


def compute_partial_sha256(video_path: Path) -> str:
    """Hash first 1 MiB + last 1 MiB + byte size; constant cost for huge videos."""
    path = Path(video_path)
    size = path.stat().st_size
    head_len = min(size, _HASH_CHUNK_BYTES)
    tail_len = min(size - head_len, _HASH_CHUNK_BYTES)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        digest.update(handle.read(head_len))
        if tail_len > 0:
            handle.seek(size - tail_len)
            digest.update(handle.read(tail_len))
    digest.update(str(size).encode("ascii"))
    return digest.hexdigest()


def probe_video(video_path: Path) -> VideoMeta:
    """Probe a video with ``ffprobe`` (JSON) and return the frozen ``VideoMeta`` contract."""
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video file not found: {path}")
    resolved_path = path.resolve()

    command = [
        _ffprobe_executable(),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(resolved_path),
    ]
    completed = subprocess.run(
        command,
        shell=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=_PROBE_TIMEOUT_SEC,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        suffix = detail[-1] if detail else "unknown ffprobe failure"
        raise ProbeError(f"ffprobe failed for {path.name}: {suffix}")

    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ProbeError(f"ffprobe returned malformed JSON for {path.name}") from exc

    streams = payload.get("streams") or []
    video_stream = next(
        (stream for stream in streams if stream.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        raise ProbeError(f"No video stream found in {path.name}")

    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    if width <= 0 or height <= 0:
        raise ProbeError(f"Invalid video dimensions {width}x{height} for {path.name}")

    fmt = payload.get("format") or {}
    duration = _to_float(fmt.get("duration")) or _to_float(video_stream.get("duration"))
    if duration is None:
        raise ProbeError(f"Unable to determine duration for {path.name}")

    real_fps = _parse_rate(video_stream.get("r_frame_rate"))
    avg_fps = _parse_rate(video_stream.get("avg_frame_rate"))
    fps = real_fps or avg_fps or 25.0
    effective_avg = avg_fps or fps
    is_vfr = False
    if real_fps is not None and avg_fps is not None:
        tolerance = max(0.01, 0.02 * max(real_fps, avg_fps))
        is_vfr = abs(real_fps - avg_fps) > tolerance

    file_size = int(fmt.get("size") or path.stat().st_size)
    return VideoMeta(
        path=str(resolved_path),
        duration_sec=duration,
        width=width,
        height=height,
        fps=fps,
        avg_fps=effective_avg,
        is_vfr=is_vfr,
        codec=str(video_stream.get("codec_name") or ""),
        file_size_bytes=max(file_size, 0),
        sha256_head=compute_partial_sha256(path),
    )
