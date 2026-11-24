"""O(1)-memory FFmpeg raw-frame streaming and on-demand full-resolution capture."""

from __future__ import annotations

import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import numpy as np
from PIL import Image

from video_scribe.ingest.probe import probe_video
from video_scribe.schemas.video import ROIBox, VideoMeta

_STDERR_CAP_BYTES = 128 * 1024
_SUBPROCESS_TIMEOUT_SEC = 300.0
_TIMESTAMP_BACKOFFS_SEC = (0.0, 0.05, 0.15, 0.4, 1.0)
_IMAGE_CODECS = {
    "png": ["-c:v", "png"],
    "jpg": ["-c:v", "mjpeg", "-q:v", "2"],
    "jpeg": ["-c:v", "mjpeg", "-q:v", "2"],
    "webp": ["-c:v", "libwebp", "-quality", "90"],
}


class FFmpegStreamError(RuntimeError):
    """Raised when an FFmpeg frame-streaming or capture subprocess fails."""


def _ffmpeg_executable() -> str:
    executable = shutil.which("ffmpeg")
    if executable is None:
        raise FFmpegStreamError("ffmpeg executable not found on PATH; install FFmpeg and retry")
    return executable


def scan_frame_size(meta: VideoMeta, scan_width: int) -> tuple[int, int]:
    """Even-width-preserving output size for a scan frame at ``scan_width``."""
    if scan_width <= 0:
        raise ValueError("scan_width must be strictly positive")
    width = max(2, int(scan_width))
    if width % 2 != 0:
        width += 1
    height = max(2, int(round(meta.height * width / meta.width)))
    if height % 2 != 0:
        height += 1
    return width, height


def _tail_text(chunks: list[bytes], limit: int = 4000) -> str:
    raw = b"".join(chunks)
    return raw.decode("utf-8", errors="replace")[-limit:].strip()


def _start_stderr_drain(proc: subprocess.Popen[bytes]) -> tuple[threading.Thread, list[bytes]]:
    """Drain stderr in a background thread so Windows pipes can never deadlock."""
    chunks: list[bytes] = []
    total = 0

    def _drain() -> None:
        nonlocal total
        stream = proc.stderr
        if stream is None:
            return
        while True:
            try:
                piece = stream.read(8192)
            except (OSError, ValueError):
                # The parent closes the pipe while shutting down an early exit.
                break
            if not piece:
                break
            if total < _STDERR_CAP_BYTES:
                chunks.append(piece)
                total += len(piece)

    thread = threading.Thread(target=_drain, name="ffmpeg-stderr-drain", daemon=True)
    thread.start()
    return thread, chunks


def _read_exact(stream, num_bytes: int) -> bytes | None:
    parts: list[bytes] = []
    remaining = num_bytes
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        parts.append(chunk)
        remaining -= len(chunk)
    return b"".join(parts)


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive shutdown
        pass


def _close_pipe(stream: object | None) -> None:
    """Close a subprocess pipe, tolerating already-closed or missing handles."""
    if stream is None:
        return
    try:
        stream.close()  # type: ignore[attr-defined]
    except (OSError, ValueError):  # pragma: no cover - defensive shutdown
        pass


def stream_gray_frames(
    video_path: Path,
    *,
    start_sec: float = 0.0,
    duration_sec: float | None = None,
    fps: float = 2.0,
    width: int = 480,
    meta: VideoMeta | None = None,
) -> Iterator[tuple[int, float, np.ndarray]]:
    """Yield ``(frame_index, timestamp_sec, gray_2d)`` one frame at a time.

    ``meta`` may be supplied by the caller to avoid probing again. The FFmpeg
    subprocess writes raw ``gray`` bytes to stdout, so steady-state memory is
    exactly one frame buffer regardless of video length.
    """
    if fps <= 0.0:
        raise ValueError("fps must be strictly positive")
    if start_sec < 0.0:
        raise ValueError("start_sec must be non-negative")
    if duration_sec is not None and duration_sec <= 0.0:
        return
    path = Path(video_path)
    video_meta = meta or probe_video(path)
    out_w, out_h = scan_frame_size(video_meta, width)
    frame_bytes = out_w * out_h

    command = [
        _ffmpeg_executable(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
    ]
    if start_sec > 0.0:
        command += ["-ss", f"{start_sec:.6f}"]
    command += ["-i", str(path)]
    if duration_sec is not None:
        command += ["-t", f"{duration_sec:.6f}"]
    command += [
        "-an",
        "-sn",
        "-dn",
        "-vf",
        f"fps={fps:.6f},scale={out_w}:{out_h}:flags=bilinear",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]

    proc = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )
    stderr_thread, stderr_chunks = _start_stderr_drain(proc)
    try:
        if proc.stdout is None:  # pragma: no cover - impossible with PIPE
            raise FFmpegStreamError("FFmpeg stdout pipe was not created")
        frame_index = 0
        while True:
            buffer = _read_exact(proc.stdout, frame_bytes)
            if buffer is None:
                break
            frame = np.frombuffer(buffer, dtype=np.uint8).reshape(out_h, out_w).copy()
            yield frame_index, start_sec + frame_index / fps, frame
            frame_index += 1

        return_code = proc.wait(timeout=_SUBPROCESS_TIMEOUT_SEC)
        if return_code != 0:
            stderr_thread.join(timeout=5.0)
            detail = _tail_text(stderr_chunks) or f"exit code {return_code}"
            raise FFmpegStreamError(
                f"FFmpeg scan failed for {path.name} at {start_sec:.2f}s: {detail}"
            )
    finally:
        _stop_process(proc)
        stderr_thread.join(timeout=5.0)
        _close_pipe(proc.stdout)
        _close_pipe(proc.stderr)


def _grab_gray_frame(
    video_path: Path,
    timestamp_sec: float,
    meta: VideoMeta,
    width: int,
) -> np.ndarray | None:
    out_w, out_h = scan_frame_size(meta, width)
    frame_bytes = out_w * out_h
    command = [
        _ffmpeg_executable(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-ss",
        f"{max(timestamp_sec, 0.0):.6f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale={out_w}:{out_h}:flags=bilinear",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    completed = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        shell=False,
        timeout=_SUBPROCESS_TIMEOUT_SEC,
    )
    if completed.returncode != 0 or len(completed.stdout) < frame_bytes:
        return None
    buffer = completed.stdout[:frame_bytes]
    return np.frombuffer(buffer, dtype=np.uint8).reshape(out_h, out_w).copy()


def sample_gray_frames(
    video_path: Path,
    meta: VideoMeta,
    *,
    num_samples: int = 60,
    width: int = 480,
) -> list[np.ndarray]:
    """Uniformly sample low-res grayscale frames for Auto-ROI analysis.

    Each sample uses a fast input seek, so cost scales with ``num_samples``
    rather than with video duration.
    """
    if num_samples <= 0:
        raise ValueError("num_samples must be strictly positive")
    path = Path(video_path)
    end_sec = max(0.0, meta.duration_sec * 0.98)
    timestamps: list[float] = []
    if num_samples == 1:
        timestamps.append(0.0)
    else:
        timestamps = [end_sec * index / (num_samples - 1) for index in range(num_samples)]

    frames: list[np.ndarray] = []
    for timestamp in timestamps:
        frame = _grab_gray_frame(path, timestamp, meta, width)
        for backoff in (0.05, 0.15, 0.4, 1.0):
            if frame is not None:
                break
            frame = _grab_gray_frame(path, max(0.0, timestamp - backoff), meta, width)
        if frame is not None:
            frames.append(frame)
    if not frames:
        raise FFmpegStreamError(f"Unable to sample any frames from {path.name}")
    return frames


def capture_full_res_frame(
    video_path: Path,
    timestamp_sec: float,
    output_path: Path,
    *,
    roi_crop: ROIBox | None = None,
    image_format: str = "png",
) -> tuple[int, int]:
    """Capture one full-resolution frame (optionally ROI-cropped) and return its size."""
    fmt = image_format.lower().lstrip(".")
    codec_args = _IMAGE_CODECS.get(fmt)
    if codec_args is None:
        raise ValueError(f"Unsupported image_format: {image_format!r}")
    if timestamp_sec < 0.0:
        raise ValueError("timestamp_sec must be non-negative")

    path = Path(video_path)
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    base_command = [
        _ffmpeg_executable(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
    ]
    crop_args: list[str] = []
    if roi_crop is not None:
        crop_args = [
            "-vf",
            f"crop={roi_crop.width}:{roi_crop.height}:{roi_crop.x}:{roi_crop.y}",
        ]

    detail = ""
    attempted: list[float] = []
    for backoff in _TIMESTAMP_BACKOFFS_SEC:
        attempt_sec = max(0.0, timestamp_sec - backoff)
        attempted.append(attempt_sec)
        command = [
            *base_command,
            "-ss",
            f"{attempt_sec:.6f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            *crop_args,
            *codec_args,
            "-update",
            "1",
            str(target),
        ]
        target.unlink(missing_ok=True)
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            shell=False,
            timeout=_SUBPROCESS_TIMEOUT_SEC,
        )
        if completed.returncode == 0 and target.is_file():
            with Image.open(target) as image:
                return int(image.width), int(image.height)
        detail = completed.stderr.decode("utf-8", errors="replace").strip()[-2000:]
        if completed.returncode == 0:
            detail = detail or f"no image written at {attempt_sec:.3f}s"

    raise FFmpegStreamError(
        f"FFmpeg frame capture failed at {timestamp_sec:.3f}s for {path.name} "
        f"after {len(attempted)} attempts (last at {attempted[-1]:.3f}s): {detail}"
    )
