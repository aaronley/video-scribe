"""O(1)-memory FFmpeg raw-frame streaming and on-demand full-resolution capture."""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import numpy as np
from PIL import Image, UnidentifiedImageError

from video_scribe.cancellation import (
    CancelToken,
    raise_if_cancelled,
    run_cancellable_subprocess,
)
from video_scribe.ingest.probe import probe_video, validate_local_media_path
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
    cancel_token: CancelToken | None = None,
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
    path = validate_local_media_path(video_path, require_exists=False)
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

    raise_if_cancelled(cancel_token)
    popen_kwargs: dict[str, object] = {}
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        **popen_kwargs,
    )
    stderr_thread: threading.Thread | None = None
    stderr_chunks: list[bytes] = []
    try:
        if cancel_token is not None:
            cancel_token.register_process(proc)
        stderr_thread, stderr_chunks = _start_stderr_drain(proc)
        if proc.stdout is None:  # pragma: no cover - impossible with PIPE
            raise FFmpegStreamError("FFmpeg stdout pipe was not created")
        frame_index = 0
        while True:
            raise_if_cancelled(cancel_token)
            buffer = _read_exact(proc.stdout, frame_bytes)
            if buffer is None:
                break
            raise_if_cancelled(cancel_token)
            frame = np.frombuffer(buffer, dtype=np.uint8).reshape(out_h, out_w).copy()
            yield frame_index, start_sec + frame_index / fps, frame
            frame_index += 1

        raise_if_cancelled(cancel_token)
        return_code = proc.wait(timeout=_SUBPROCESS_TIMEOUT_SEC)
        if return_code != 0:
            if stderr_thread is not None:
                stderr_thread.join(timeout=5.0)
            detail = _tail_text(stderr_chunks) or f"exit code {return_code}"
            raise FFmpegStreamError(
                f"FFmpeg scan failed for {path.name} at {start_sec:.2f}s: {detail}"
            )
    finally:
        if cancel_token is not None:
            cancel_token.unregister_process(proc)
        _stop_process(proc)
        if stderr_thread is not None:
            stderr_thread.join(timeout=5.0)
        _close_pipe(proc.stdout)
        _close_pipe(proc.stderr)


def _grab_gray_frame(
    video_path: Path,
    timestamp_sec: float,
    meta: VideoMeta,
    width: int,
    cancel_token: CancelToken | None = None,
) -> np.ndarray | None:
    path = validate_local_media_path(video_path, require_exists=False)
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
        str(path),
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
    raise_if_cancelled(cancel_token)
    if cancel_token is None:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            shell=False,
            timeout=_SUBPROCESS_TIMEOUT_SEC,
        )
    else:
        completed = run_cancellable_subprocess(
            cancel_token,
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
    cancel_token: CancelToken | None = None,
) -> list[np.ndarray]:
    """Uniformly sample low-res grayscale frames for Auto-ROI analysis.

    Each sample uses a fast input seek, so cost scales with ``num_samples``
    rather than with video duration.
    """
    if num_samples <= 0:
        raise ValueError("num_samples must be strictly positive")
    path = validate_local_media_path(video_path, require_exists=False)
    end_sec = max(0.0, meta.duration_sec * 0.98)
    timestamps: list[float] = []
    if num_samples == 1:
        timestamps.append(0.0)
    else:
        timestamps = [end_sec * index / (num_samples - 1) for index in range(num_samples)]

    frames: list[np.ndarray] = []
    for timestamp in timestamps:
        raise_if_cancelled(cancel_token)
        frame = _grab_gray_frame(path, timestamp, meta, width, cancel_token)
        for backoff in (0.05, 0.15, 0.4, 1.0):
            if frame is not None:
                break
            frame = _grab_gray_frame(
                path, max(0.0, timestamp - backoff), meta, width, cancel_token
            )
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
    cancel_token: CancelToken | None = None,
) -> tuple[int, int]:
    """Capture one full-resolution frame (optionally ROI-cropped) and return its size."""
    fmt = image_format.lower().lstrip(".")
    codec_args = _IMAGE_CODECS.get(fmt)
    if codec_args is None:
        raise ValueError(f"Unsupported image_format: {image_format!r}")
    if timestamp_sec < 0.0:
        raise ValueError("timestamp_sec must be non-negative")

    path = validate_local_media_path(video_path, require_exists=False)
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
        raise_if_cancelled(cancel_token)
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
        if cancel_token is None:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                shell=False,
                timeout=_SUBPROCESS_TIMEOUT_SEC,
            )
        else:
            completed = run_cancellable_subprocess(
                cancel_token,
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


def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(3):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.05)


def _capture_chunk_single_fallback(
    video_path: Path,
    chunk: Sequence[tuple[int, float, Path]],
    *,
    roi_crop: ROIBox | None,
    image_format: str,
    results: list[tuple[int, int] | None],
    cancel_token: CancelToken | None = None,
) -> None:
    for idx, ts_val, target in chunk:
        results[idx] = capture_full_res_frame(
            video_path,
            ts_val,
            target,
            roi_crop=roi_crop,
            image_format=image_format,
            cancel_token=cancel_token,
        )


def capture_full_res_frames_batch(
    video_path: Path,
    items: Sequence[tuple[float, Path]],
    *,
    roi_crop: ROIBox | None = None,
    image_format: str = "png",
    chunk_size: int = 24,
    max_chunk_span_sec: float = 120.0,
    max_avg_gap_sec: float = 15.0,
    max_step_gap_sec: float = 30.0,
    cancel_token: CancelToken | None = None,
) -> list[tuple[int, int]]:
    """Capture multiple full-resolution frames using chunked VFR ``select`` batches.

    Falls back per-item to :func:`capture_full_res_frame` on isolated chunks or
    any FFmpeg/decode failure so no frame is ever lost or corrupted.
    """
    fmt = image_format.lower().lstrip(".")
    codec_args = _IMAGE_CODECS.get(fmt)
    if codec_args is None:
        raise ValueError(f"Unsupported image_format: {image_format!r}")
    if chunk_size < 2:
        raise ValueError("chunk_size must be at least 2")
    if max_chunk_span_sec <= 0.0:
        raise ValueError("max_chunk_span_sec must be strictly positive")
    if max_avg_gap_sec <= 0.0:
        raise ValueError("max_avg_gap_sec must be strictly positive")
    if max_step_gap_sec <= 0.0:
        raise ValueError("max_step_gap_sec must be strictly positive")

    normalized_items: list[tuple[int, float, Path]] = []
    for idx, (ts, output_path) in enumerate(items):
        ts_val = float(ts)
        if not math.isfinite(ts_val) or ts_val < 0.0:
            raise ValueError("timestamp_sec must be finite and non-negative")
        normalized_items.append((idx, ts_val, Path(output_path)))

    if not normalized_items:
        return []

    path = validate_local_media_path(video_path, require_exists=False)
    chunks: list[list[tuple[int, float, Path]]] = []
    current: list[tuple[int, float, Path]] = []
    for entry in normalized_items:
        _idx, ts_val, _target = entry
        if not current:
            current.append(entry)
            continue
        chunk_start_ts = current[0][1]
        prev_ts = current[-1][1]
        step_gap = ts_val - prev_ts
        span = ts_val - chunk_start_ts
        avg_gap = span / len(current)
        if (
            len(current) >= chunk_size
            or step_gap <= 1e-4
            or step_gap > max_step_gap_sec
            or span > max_chunk_span_sec
            or avg_gap > max_avg_gap_sec
        ):
            chunks.append(current)
            current = [entry]
        else:
            current.append(entry)
    if current:
        chunks.append(current)

    results: list[tuple[int, int] | None] = [None] * len(normalized_items)

    for chunk in chunks:
        raise_if_cancelled(cancel_token)
        if len(chunk) == 1:
            _capture_chunk_single_fallback(
                path,
                chunk,
                roi_crop=roi_crop,
                image_format=fmt,
                results=results,
                cancel_token=cancel_token,
            )
            continue

        t_0 = chunk[0][1]
        t_last = chunk[-1][1]
        seek_start = max(0.0, t_0 - 0.5)
        clip_dur = (t_last - seek_start) + 1.0
        rel_targets = [max(0.0, ts_val - seek_start) for _idx, ts_val, _target in chunk]

        select_terms: list[str] = []
        for i, r_i in enumerate(rel_targets):
            if i == 0:
                select_terms.append(
                    f"(isnan(prev_t)*gte(t,{r_i:.6f})+lt(prev_t,{r_i:.6f})*gte(t,{r_i:.6f}))"
                )
            else:
                select_terms.append(f"(lt(prev_t,{r_i:.6f})*gte(t,{r_i:.6f}))")
        select_expr = "+".join(select_terms)
        vf = f"select='{select_expr}'"
        if roi_crop is not None:
            vf += f",crop={roi_crop.width}:{roi_crop.height}:{roi_crop.x}:{roi_crop.y}"

        first_parent = chunk[0][2].parent
        tmp_dir: Path | None = None
        batch_ok = False
        ffmpeg_exe = _ffmpeg_executable()
        try:
            first_parent.mkdir(parents=True, exist_ok=True)
            tmp_dir = Path(tempfile.mkdtemp(prefix=".batch_grab_", dir=str(first_parent)))
            output_pattern = str(tmp_dir / f"%05d.{fmt}")
            command = [
                ffmpeg_exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-ss",
                f"{seek_start:.6f}",
                "-i",
                str(path),
                "-t",
                f"{clip_dur:.6f}",
                "-an",
                "-sn",
                "-dn",
                "-vf",
                vf,
                "-fps_mode",
                "vfr",
                *codec_args,
                output_pattern,
            ]
            if cancel_token is None:
                completed = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    shell=False,
                    timeout=_SUBPROCESS_TIMEOUT_SEC,
                )
            else:
                completed = run_cancellable_subprocess(
                    cancel_token,
                    command,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    shell=False,
                    timeout=_SUBPROCESS_TIMEOUT_SEC,
                )
            if completed.returncode == 0:
                written = sorted(tmp_dir.glob(f"*.{fmt}"))
                if len(written) == len(chunk):
                    verified: list[tuple[Path, tuple[int, int]]] = []
                    for written_path in written:
                        with Image.open(written_path) as im:
                            im.load()
                            size = (int(im.width), int(im.height))
                        if size[0] <= 0 or size[1] <= 0:
                            raise ValueError("Invalid captured image dimensions")
                        verified.append((written_path, size))
                    for (idx, _ts_val, dest_path), (written_path, size) in zip(
                        chunk, verified, strict=True
                    ):
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        _replace_with_retry(written_path, dest_path)
                        results[idx] = size
                    batch_ok = True
        except (
            subprocess.TimeoutExpired,
            OSError,
            UnidentifiedImageError,
            Image.DecompressionBombError,
            ValueError,
            SyntaxError,
            EOFError,
        ):
            batch_ok = False
        finally:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        if not batch_ok:
            raise_if_cancelled(cancel_token)
            _capture_chunk_single_fallback(
                path,
                chunk,
                roi_crop=roi_crop,
                image_format=fmt,
                results=results,
                cancel_token=cancel_token,
            )

    final_sizes: list[tuple[int, int]] = []
    for size in results:
        if size is None:  # pragma: no cover - defensive invariant
            raise FFmpegStreamError("Missing captured frame result in batch capture")
        final_sizes.append(size)
    return final_sizes
