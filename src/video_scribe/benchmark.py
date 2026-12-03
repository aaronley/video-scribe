"""Self-contained synthetic screen-recording benchmark runner and peak RSS helper."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import math
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.ingest.motion import StreamKeyframeDetector
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.pipeline import BenchmarkMetrics, JobStatus
from video_scribe.schemas.video import KeyframeRecord
from video_scribe.state.store import JobStore

BENCHMARK_SCENARIOS: tuple[str, ...] = (
    "page_flip_cursor",
    "scroll_sticky_chrome",
    "scroll_backtrack",
    "segmented_resume_long",
    "photo_sequence_moire",
    "complex_doc_multipage",
    "privacy_pii_video",
    "privacy_protected_photo",
)

_BG = (250, 250, 248)
_INK = (28, 30, 34)
_MUTED = (110, 116, 124)
_HEADER_BG = (231, 234, 239)
_CODE_BG = (238, 240, 243)
_STDERR_CAP = 64 * 1024


def measure_peak_rss_mb() -> float:
    """Return current process peak RSS in MiB (Windows ctypes / POSIX resource)."""
    if sys.platform == "win32":
        try:

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.wintypes.DWORD),
                    ("PageFaultCount", ctypes.wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            get_current_process = kernel32.GetCurrentProcess
            get_current_process.restype = ctypes.wintypes.HANDLE

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            handle = get_current_process()

            for dll_name, fn_name in (
                ("psapi", "GetProcessMemoryInfo"),
                ("kernel32", "K32GetProcessMemoryInfo"),
            ):
                try:
                    dll = ctypes.WinDLL(dll_name, use_last_error=True)
                    fn = getattr(dll, fn_name)
                    fn.argtypes = [
                        ctypes.wintypes.HANDLE,
                        ctypes.POINTER(_ProcessMemoryCounters),
                        ctypes.wintypes.DWORD,
                    ]
                    fn.restype = ctypes.wintypes.BOOL
                    if fn(handle, ctypes.byref(counters), counters.cb):
                        return float(counters.PeakWorkingSetSize) / (1024.0 * 1024.0)
                except (AttributeError, OSError):
                    continue
        except Exception:
            return 0.0
        return 0.0

    try:
        import resource

        rss = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if sys.platform == "darwin":
            return rss / (1024.0 * 1024.0)
        return rss / 1024.0
    except Exception:
        return 0.0


# --------------------------------------------------------------------------- #
# Lightweight deterministic Pillow + FFmpeg video synthesis
# --------------------------------------------------------------------------- #


def _font(size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - Pillow < 10.1
        return ImageFont.load_default()


def _drain_stderr(proc: subprocess.Popen[bytes], collected: list[bytes]) -> None:
    stream = proc.stderr
    if stream is None:
        return
    total = 0
    while True:
        chunk = stream.read(4096)
        if not chunk:
            break
        if total < _STDERR_CAP:
            collected.append(chunk)
            total += len(chunk)


def _encode_with(
    frames: Sequence[Image.Image],
    output_path: Path,
    fps: int,
    codec_args: list[str],
) -> None:
    width, height = frames[0].size
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-an",
        *codec_args,
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        shell=False,
    )
    collected: list[bytes] = []
    thread = threading.Thread(
        target=_drain_stderr,
        args=(proc, collected),
        name="benchmark-ffmpeg-stderr",
        daemon=True,
    )
    thread.start()
    try:
        assert proc.stdin is not None
        for frame in frames:
            proc.stdin.write(frame.convert("RGB").tobytes())
        proc.stdin.close()
        return_code = proc.wait(timeout=180)
    finally:
        if proc.poll() is None:
            proc.kill()
        thread.join(timeout=5.0)
    if return_code != 0:
        detail = b"".join(collected).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Benchmark video encoding failed: {detail[-2000:]}")


def _encode_frames(frames: Sequence[Image.Image], output_path: Path, fps: int) -> Path:
    if not frames:
        raise ValueError("Cannot encode an empty frame list")
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg executable not found on PATH")
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        _encode_with(
            frames,
            target,
            fps,
            ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "28"],
        )
    except RuntimeError:
        _encode_with(frames, target, fps, ["-c:v", "mpeg4", "-q:v", "4"])
    return target


def _draw_large_cursor(image: Image.Image, frame_index: int) -> None:
    width, height = image.size
    x = 48 + (frame_index * 67) % max(1, width - 160)
    y = 78 + (frame_index * 49) % max(1, height - 140)
    draw = ImageDraw.Draw(image)
    points = [
        (x, y),
        (x, y + 22),
        (x + 6, y + 16),
        (x + 11, y + 24),
        (x + 15, y + 22),
        (x + 10, y + 14),
        (x + 19, y + 14),
    ]
    draw.polygon(points, fill=(18, 20, 24), outline=(255, 255, 255))


def _draw_clock(image: Image.Image, frame_index: int, fps: int) -> None:
    total_sec = 12 * 3600 + 30 * 60 + frame_index // max(1, fps)
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    text = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    draw = ImageDraw.Draw(image)
    width, _ = image.size
    draw.rectangle((width - 88, 6, width - 8, 28), fill=(255, 255, 255))
    draw.text((width - 82, 9), text, font=_font(13), fill=_MUTED)


def _draw_wrapped(
    draw: ImageDraw.ImageDraw,
    text: str,
    x: int,
    y: int,
    max_width: int,
    font: ImageFont.FreeTypeFont,
    *,
    fill: tuple[int, int, int] = _INK,
    line_height: int = 18,
) -> int:
    words = text.split()
    line = ""
    for word in words:
        cand = f"{line} {word}".strip()
        if draw.textlength(cand, font=font) <= max_width or not line:
            line = cand
            continue
        draw.text((x, y), line, font=font, fill=fill)
        y += line_height
        line = word
    if line:
        draw.text((x, y), line, font=font, fill=fill)
        y += line_height
    return y


# --------------------------------------------------------------------------- #
# Ground-truth document specifications & scenario generators
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _ScrollBlockLayout:
    y0: int
    y1: int
    block: DocumentBlock


def _page_flip_ground_truth(num_pages: int) -> list[list[DocumentBlock]]:
    pages: list[list[DocumentBlock]] = []
    for idx in range(num_pages):
        marker = f"PAGE_SEC_{idx + 1}_BODY"
        page_blocks: list[DocumentBlock] = []
        if idx == 0:
            page_blocks.append(
                DocumentBlock(
                    block_type=BlockType.HEADING,
                    heading_level=1,
                    text="Synthetic Page Benchmark",
                )
            )
        page_blocks.append(
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text=f"Section {idx + 1}: Overview",
            )
        )
        page_blocks.append(
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    f"{marker} verifies page-flip detection, cursor suppression, "
                    f"and deterministic stitching on slide {idx + 1}."
                ),
            )
        )
        if idx % 3 == 1:
            page_blocks.append(
                DocumentBlock(
                    block_type=BlockType.TABLE,
                    table_headers=["Metric", "Value"],
                    table_rows=[
                        [f"Slide_{idx + 1}", "Verified"],
                        ["CursorNoise", "Suppressed"],
                    ],
                )
            )
        elif idx % 3 == 2:
            page_blocks.append(
                DocumentBlock(
                    block_type=BlockType.CODE,
                    code_language="python",
                    text=(f"def verify_slide_{idx + 1}(frame):\n    return frame.index == {idx}"),
                )
            )
        else:
            page_blocks.append(
                DocumentBlock(
                    block_type=BlockType.EQUATION,
                    text=(
                        rf"\mathcal{{S}}_{{{idx + 1}}} = "
                        rf"\sum_{{i=1}}^{{n}} x_i + \lambda_{idx + 1}"
                    ),
                )
            )
        pages.append(page_blocks)
    return pages


def _render_page_slide(width: int, height: int, page_idx: int, total_pages: int) -> Image.Image:
    dark_band = page_idx % 2 == 0
    band_fill = (27, 62, 132) if dark_band else (244, 198, 92)
    band_fg = (255, 255, 255) if dark_band else (28, 30, 34)
    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)
    margin = 36
    draw.rectangle((0, 0, width, 54), fill=band_fill)
    draw.text(
        (margin, 14),
        f"Section {page_idx + 1}: PAGE_SEC_{page_idx + 1} ({page_idx + 1}/{total_pages})",
        font=_font(20),
        fill=band_fg,
    )
    body = (
        f"PAGE_SEC_{page_idx + 1} paragraph verifies page-flip detection, cursor suppression, "
        f"and deterministic stitching on slide {page_idx + 1}."
    )
    y = _draw_wrapped(draw, body, margin, 72, width - 2 * margin, _font(15), line_height=22)
    if page_idx % 2 == 0:
        draw.rectangle(
            (margin, y + 16, width - margin, height - 42), fill=_CODE_BG, outline=(190, 195, 202)
        )
        draw.text(
            (margin + 14, y + 32),
            f"def verify_slide_{page_idx + 1}(frame):",
            font=_font(14),
            fill=(35, 70, 130),
        )
        draw.text(
            (margin + 14, y + 54),
            f"    return frame.index == {page_idx}",
            font=_font(14),
            fill=(35, 70, 130),
        )
    else:
        for r in range(3):
            top = y + 16 + r * 32
            draw.rectangle(
                (margin, top, width - margin, top + 30),
                outline=(150, 156, 164),
                fill=(240, 242, 246) if r == 0 else (255, 255, 255),
            )
            draw.text(
                (margin + 10, top + 7),
                f"Slide_{page_idx + 1} | Row {r} | Verified",
                font=_font(14),
                fill=_INK,
            )
    return img


def _build_scroll_layout() -> tuple[int, list[_ScrollBlockLayout]]:
    blocks = [
        _ScrollBlockLayout(
            48,
            82,
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=1,
                text="Scroll Benchmark Document",
            ),
        ),
        _ScrollBlockLayout(
            88,
            118,
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text="1. Streaming Ingest",
            ),
        ),
        _ScrollBlockLayout(
            124,
            204,
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "SCROLL_SEC_1_BODY streaming ingestion scans decoded grayscale frames in "
                    "constant memory without buffering full video streams in RAM."
                ),
            ),
        ),
        _ScrollBlockLayout(
            212,
            242,
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text="2. Pipeline Targets",
            ),
        ),
        _ScrollBlockLayout(
            248,
            364,
            DocumentBlock(
                block_type=BlockType.TABLE,
                table_headers=["Stage", "Target", "Marker"],
                table_rows=[
                    ["Ingest", "O(1) RAM", "SCROLL_SEC_2_R1"],
                    ["Stitch", "Zero Dup", "SCROLL_SEC_2_R2"],
                    ["Export", "Clean GFM", "SCROLL_SEC_2_R3"],
                ],
            ),
        ),
        _ScrollBlockLayout(
            372,
            402,
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text="3. Checkpoint Code",
            ),
        ),
        _ScrollBlockLayout(
            408,
            524,
            DocumentBlock(
                block_type=BlockType.CODE,
                code_language="python",
                text=(
                    "def process_segment(frames, checkpoint):\n"
                    "    # SCROLL_SEC_3_CODE\n"
                    "    state = restore(checkpoint)\n"
                    "    return scan(frames, state)"
                ),
            ),
        ),
        _ScrollBlockLayout(
            532,
            562,
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text="4. Formal Objective",
            ),
        ),
        _ScrollBlockLayout(
            568,
            618,
            DocumentBlock(
                block_type=BlockType.EQUATION,
                text=r"R_{recall} = \frac{|M_{found}|}{|M_{expected}|} \ge 0.90",
            ),
        ),
        _ScrollBlockLayout(
            626,
            716,
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "SCROLL_SEC_4_BODY phase correlation tracks vertical scroll displacement "
                    "while rejecting sticky headers scrollbars and upward backtracks."
                ),
            ),
        ),
        _ScrollBlockLayout(
            724,
            754,
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text="5. Summary",
            ),
        ),
        _ScrollBlockLayout(
            760,
            856,
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "SCROLL_SEC_5_BODY deterministic overlap alignment heals boundary splits "
                    "and removes duplicate sections across all scroll windows."
                ),
            ),
        ),
    ]
    return 960, blocks


def _render_scroll_tall_image(
    width: int, total_height: int, layout: Sequence[_ScrollBlockLayout]
) -> Image.Image:
    img = Image.new("RGB", (width, total_height), _BG)
    draw = ImageDraw.Draw(img)
    margin = 36
    content_w = width - 2 * margin - 20
    for item in layout:
        blk = item.block
        if blk.block_type == BlockType.HEADING:
            draw.rectangle(
                (margin, item.y0, margin + content_w, item.y1),
                fill=(224, 232, 244),
                outline=(140, 152, 172),
            )
            draw.text(
                (margin + 8, item.y0 + 5),
                blk.text,
                font=_font(17 if blk.heading_level == 1 else 15),
                fill=_INK,
            )
        elif blk.block_type == BlockType.PARAGRAPH:
            _draw_wrapped(draw, blk.text, margin, item.y0 + 2, content_w, _font(14), line_height=19)
        elif blk.block_type == BlockType.TABLE:
            all_rows = [blk.table_headers, *blk.table_rows]
            row_h = max(22, (item.y1 - item.y0) // max(1, len(all_rows)))
            col_w = content_w // max(1, len(blk.table_headers))
            for r_idx, row in enumerate(all_rows):
                top = item.y0 + r_idx * row_h
                for c_idx, cell in enumerate(row):
                    left = margin + c_idx * col_w
                    draw.rectangle(
                        (left, top, left + col_w, top + row_h - 2),
                        fill=(235, 239, 246) if r_idx == 0 else (255, 255, 255),
                        outline=(135, 142, 152),
                    )
                    draw.text((left + 6, top + 4), cell, font=_font(13), fill=_INK)
        elif blk.block_type == BlockType.CODE:
            draw.rectangle(
                (margin, item.y0, margin + content_w, item.y1),
                fill=_CODE_BG,
                outline=(165, 172, 182),
            )
            for l_idx, line in enumerate(blk.text.splitlines()):
                draw.text(
                    (margin + 10, item.y0 + 8 + l_idx * 24),
                    f"{l_idx + 1:02d} | {line}",
                    font=_font(13),
                    fill=(35, 70, 130),
                )
        elif blk.block_type == BlockType.EQUATION:
            draw.rectangle(
                (margin, item.y0, margin + content_w, item.y1),
                fill=(242, 245, 252),
                outline=(150, 162, 182),
            )
            draw.text(
                (margin + 12, item.y0 + 8), f"Eq(1): {blk.text}", font=_font(14), fill=(30, 40, 80)
            )
            draw.text(
                (margin + 12, item.y0 + 28),
                "where M_found <= M_expected for all stitched blocks",
                font=_font(12),
                fill=_MUTED,
            )

    for y_rule in range(868, total_height - 16, 22):
        draw.rectangle((margin, y_rule, margin + content_w, y_rule + 6), fill=(175, 182, 190))
    return img


def _compose_scroll_frame(
    tall: Image.Image,
    offset: int,
    viewport_w: int,
    viewport_h: int,
) -> Image.Image:
    max_offset = max(0, tall.height - viewport_h)
    clamped = max(0, min(max_offset, int(offset)))
    canvas = Image.new("RGB", (viewport_w, viewport_h), _BG)
    canvas.paste(tall.crop((0, clamped, viewport_w, clamped + viewport_h)), (0, 0))
    draw = ImageDraw.Draw(canvas)

    # Sticky top header
    draw.rectangle((0, 0, viewport_w, 38), fill=_HEADER_BG)
    draw.text((14, 10), "Sticky Header - Video-Scribe Viewer", font=_font(14), fill=_INK)
    draw.line((0, 38, viewport_w, 38), fill=(185, 190, 198))

    # Sticky bottom bar
    draw.rectangle((0, viewport_h - 24, viewport_w, viewport_h), fill=_HEADER_BG)
    draw.line((0, viewport_h - 24, viewport_w, viewport_h - 24), fill=(185, 190, 198))

    # Right scrollbar with moving thumb
    track_left = viewport_w - 18
    draw.rectangle((track_left, 38, viewport_w, viewport_h - 24), fill=(235, 237, 240))
    track_h = viewport_h - 62
    thumb_h = max(32, int(track_h * viewport_h / max(tall.height, viewport_h)))
    travel = max(1, track_h - thumb_h)
    thumb_top = 38 + (int(travel * clamped / max_offset) if max_offset else 0)
    draw.rounded_rectangle(
        (track_left + 3, thumb_top, viewport_w - 3, thumb_top + thumb_h),
        radius=4,
        fill=(145, 152, 160),
    )
    return canvas


def _scroll_offset_at(
    t_sec: float,
    *,
    duration_sec: float,
    max_offset: int,
    backtrack: bool,
) -> int:
    frac = max(0.0, min(1.0, t_sec / max(1e-6, duration_sec)))
    if not backtrack:
        return int(round(max_offset * frac))
    if frac <= 0.50:
        pos = 0.72 * (frac / 0.50)
    elif frac <= 0.72:
        pos = 0.72 - 0.24 * ((frac - 0.50) / 0.22)
    else:
        pos = 0.48 + 0.52 * ((frac - 0.72) / 0.28)
    return int(round(max_offset * max(0.0, min(1.0, pos))))


# --------------------------------------------------------------------------- #
# Ground-truth Mock Recognizer backends
# --------------------------------------------------------------------------- #


class _PageGroundTruthRecognizer:
    """Deterministic page recognizer returning ground-truth blocks with batch overlap."""

    def __init__(self, pages: list[list[DocumentBlock]], hold_sec: float) -> None:
        self._pages = pages
        self._hold_sec = hold_sec
        self.calls: list[str] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        del anchor
        self.calls.append(batch_id)
        blocks: list[DocumentBlock] = []
        seen_pages: set[int] = set()
        for kf in keyframes:
            page_idx = min(len(self._pages) - 1, max(0, int(kf.timestamp_sec // self._hold_sec)))
            if page_idx in seen_pages:
                continue
            seen_pages.add(page_idx)
            # Simulate realistic sliding-window overlap from previous page's trailing block
            if batch_index > 0 and len(blocks) == 0 and page_idx > 0:
                prev_tail = self._pages[page_idx - 1][-1].model_copy(deep=True)
                prev_tail.provenance = ProvenanceRef(
                    frame_ids=[kf.frame_id],
                    timestamp_start=kf.timestamp_sec,
                    timestamp_end=kf.timestamp_sec,
                    batch_id=batch_id,
                )
                blocks.append(prev_tail)
            for tpl in self._pages[page_idx]:
                blk = tpl.model_copy(deep=True)
                blk.provenance = ProvenanceRef(
                    frame_ids=[kf.frame_id],
                    timestamp_start=kf.timestamp_sec,
                    timestamp_end=kf.timestamp_sec,
                    batch_id=batch_id,
                )
                blocks.append(blk)

        timestamps = [kf.timestamp_sec for kf in keyframes]
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=[kf.frame_id for kf in keyframes],
            timestamp_start=min(timestamps) if timestamps else 0.0,
            timestamp_end=max(timestamps) if timestamps else 0.0,
            blocks=blocks,
            model_name="benchmark-page-gt",
        )


class _ScrollGroundTruthRecognizer:
    """Deterministic scroll recognizer mapping each keyframe timestamp to visible blocks."""

    def __init__(
        self,
        layout: Sequence[_ScrollBlockLayout],
        *,
        duration_sec: float,
        max_offset: int,
        backtrack: bool,
    ) -> None:
        self._layout = list(layout)
        self._duration_sec = duration_sec
        self._max_offset = max_offset
        self._backtrack = backtrack
        self._split_bottom_indices: set[int] = set()
        self.calls: list[str] = []

    def _slice_block(
        self,
        idx: int,
        item: _ScrollBlockLayout,
        *,
        view_top: int,
        view_bot: int,
        prov: ProvenanceRef,
    ) -> DocumentBlock | None:
        h = max(1, item.y1 - item.y0)
        vis_top = max(item.y0, view_top)
        vis_bot = min(item.y1, view_bot)
        if vis_bot <= vis_top:
            return None
        vis_frac = (vis_bot - vis_top) / float(h)

        # Full visibility
        if item.y0 >= view_top and item.y1 <= view_bot:
            blk = item.block.model_copy(deep=True)
            blk.provenance = prov
            return blk

        # Short blocks (headings/equations) only emitted when mostly visible (>= 55%)
        if item.block.block_type in {BlockType.HEADING, BlockType.EQUATION}:
            if vis_frac < 0.55:
                return None
            blk = item.block.model_copy(deep=True)
            blk.provenance = prov
            return blk

        # Truncated at bottom
        if item.y0 >= view_top and item.y1 > view_bot:
            if vis_frac < 0.30:
                return None
            blk = item.block.model_copy(deep=True)
            blk.provenance = prov
            if blk.block_type == BlockType.PARAGRAPH:
                words = blk.text.split()
                cut = max(3, int(math.ceil(len(words) * 0.68)))
                blk.text = " ".join(words[:cut])
            elif blk.block_type == BlockType.TABLE and len(blk.table_rows) >= 2:
                blk.table_rows = list(blk.table_rows[:2])
            elif blk.block_type == BlockType.CODE:
                lines = blk.text.splitlines()
                if len(lines) >= 2:
                    blk.text = "\n".join(lines[:2])
            blk.truncated_bottom = True
            self._split_bottom_indices.add(idx)
            return blk

        # Truncated at top
        if item.y0 < view_top and item.y1 <= view_bot:
            if vis_frac < 0.30:
                return None
            # Only emit partial bottom-half if previous keyframe emitted its truncated top-half;
            # otherwise skip partial top fragment if the block was already emitted in full earlier.
            if idx not in self._split_bottom_indices:
                return None
            blk = item.block.model_copy(deep=True)
            blk.provenance = prov
            if blk.block_type == BlockType.PARAGRAPH:
                words = blk.text.split()
                start = max(1, int(math.floor(len(words) * 0.32)))
                blk.text = " ".join(words[start:])
            elif blk.block_type == BlockType.TABLE and len(blk.table_rows) >= 2:
                blk.table_rows = list(blk.table_rows[1:])
            elif blk.block_type == BlockType.CODE:
                lines = blk.text.splitlines()
                if len(lines) >= 2:
                    blk.text = "\n".join(lines[1:])
            blk.truncated_top = True
            blk.continued_from_prev = True
            return blk

        return None

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        del anchor
        self.calls.append(batch_id)
        blocks: list[DocumentBlock] = []
        for kf in keyframes:
            offset = _scroll_offset_at(
                kf.timestamp_sec,
                duration_sec=self._duration_sec,
                max_offset=self._max_offset,
                backtrack=self._backtrack,
            )
            view_top = offset + 38
            view_bot = offset + 336
            prov = ProvenanceRef(
                frame_ids=[kf.frame_id],
                timestamp_start=kf.timestamp_sec,
                timestamp_end=kf.timestamp_sec,
                batch_id=batch_id,
            )
            for idx, item in enumerate(self._layout):
                sliced = self._slice_block(
                    idx, item, view_top=view_top, view_bot=view_bot, prov=prov
                )
                if sliced is not None:
                    blocks.append(sliced)

        timestamps = [kf.timestamp_sec for kf in keyframes]
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=[kf.frame_id for kf in keyframes],
            timestamp_start=min(timestamps) if timestamps else 0.0,
            timestamp_end=max(timestamps) if timestamps else 0.0,
            blocks=blocks,
            model_name="benchmark-scroll-gt",
        )


# --------------------------------------------------------------------------- #
# Quantitative evaluation against ground-truth document
# --------------------------------------------------------------------------- #


def _canonical_block_key(block: DocumentBlock) -> tuple[object, ...]:
    if block.block_type == BlockType.TABLE:
        return (
            block.block_type,
            tuple(" ".join(h.split()) for h in block.table_headers),
            tuple(tuple(" ".join(c.split()) for c in r) for r in block.table_rows),
        )
    return (block.block_type, " ".join(block.text.split()))


def _evaluate_benchmark(
    *,
    scenario_name: str,
    expected_blocks: Sequence[DocumentBlock],
    expected_markers: Sequence[str],
    keyframes: Sequence[KeyframeRecord],
    document: MergedDocument,
    markdown_text: str,
    elapsed_sec: float,
) -> BenchmarkMetrics:
    actual_blocks = document.blocks
    doc_corpus = " ".join(
        [
            *(b.text for b in actual_blocks),
            *(h for b in actual_blocks for h in b.table_headers),
            *(c for b in actual_blocks for r in b.table_rows for c in r),
        ]
    )

    # 1. Section coverage
    covered = sum(
        1 for marker in expected_markers if marker in doc_corpus and marker in markdown_text
    )
    section_coverage = covered / float(max(1, len(expected_markers)))

    # 2. Token recall across expected blocks
    expected_tokens: list[str] = []
    for blk in expected_blocks:
        if blk.block_type == BlockType.TABLE:
            expected_tokens.extend(blk.table_headers)
            for row in blk.table_rows:
                expected_tokens.extend(row)
        elif blk.block_type == BlockType.EQUATION:
            expected_tokens.append(blk.text.strip())
        else:
            expected_tokens.extend(tok for tok in blk.text.split() if len(tok) >= 3)
    unique_tokens = list(dict.fromkeys(expected_tokens))
    recalled = sum(1 for tok in unique_tokens if tok in doc_corpus and tok in markdown_text)
    text_recall = recalled / float(max(1, len(unique_tokens)))

    # 3. Duplication rate (canonical blocks + repeated markers + duplicate keyframe timestamps)
    canonical = [_canonical_block_key(b) for b in actual_blocks]
    block_dup_rate = (len(canonical) - len(set(canonical))) / float(max(1, len(canonical)))
    extra_marker_hits = sum(max(0, markdown_text.count(m) - 1) for m in expected_markers)
    marker_dup_rate = extra_marker_hits / float(max(1, len(expected_markers)))
    kf_timestamps = [round(kf.timestamp_sec, 3) for kf in keyframes]
    kf_dup_rate = (len(kf_timestamps) - len(set(kf_timestamps))) / float(max(1, len(kf_timestamps)))
    duplication_rate = min(1.0, max(block_dup_rate, marker_dup_rate, kf_dup_rate))

    # 4. Heading accuracy
    exp_headings = [
        (b.heading_level or 2, " ".join(b.text.split()))
        for b in expected_blocks
        if b.block_type == BlockType.HEADING
    ]
    act_headings = [
        (b.heading_level or 2, " ".join(b.text.split()))
        for b in actual_blocks
        if b.block_type == BlockType.HEADING
    ]
    matched_headings = sum(1 for h in exp_headings if h in act_headings)
    heading_accuracy = matched_headings / float(max(1, len(exp_headings), len(act_headings)))

    # 5. Table fidelity (headers + cells in IR and GFM Markdown)
    exp_tables = [b for b in expected_blocks if b.block_type == BlockType.TABLE]
    act_tables = [b for b in actual_blocks if b.block_type == BlockType.TABLE]
    table_checks: list[bool] = []
    for t_idx, exp_t in enumerate(exp_tables):
        act_t = act_tables[t_idx] if t_idx < len(act_tables) else None
        for hdr in exp_t.table_headers:
            table_checks.append(
                act_t is not None and hdr in act_t.table_headers and hdr in markdown_text
            )
        for row in exp_t.table_rows:
            row_md = "| " + " | ".join(row) + " |"
            table_checks.append(
                act_t is not None and row in act_t.table_rows and row_md in markdown_text
            )
    table_fidelity = (
        sum(1 for ok in table_checks if ok) / float(len(table_checks)) if table_checks else 1.0
    )

    # 6. Code fidelity
    exp_codes = [b for b in expected_blocks if b.block_type == BlockType.CODE]
    act_codes = [b for b in actual_blocks if b.block_type == BlockType.CODE]
    code_checks: list[bool] = []
    for c_idx, exp_c in enumerate(exp_codes):
        act_c = act_codes[c_idx] if c_idx < len(act_codes) else None
        lang = exp_c.code_language or ""
        code_checks.append(
            act_c is not None
            and (act_c.code_language or "") == lang
            and f"```{lang}" in markdown_text
        )
        for line in exp_c.text.splitlines():
            code_checks.append(
                act_c is not None and line in act_c.text.splitlines() and line in markdown_text
            )
    code_fidelity = (
        sum(1 for ok in code_checks if ok) / float(len(code_checks)) if code_checks else 1.0
    )

    # 7. LaTeX fidelity
    exp_eqs = [b for b in expected_blocks if b.block_type == BlockType.EQUATION]
    act_eqs = [b for b in actual_blocks if b.block_type == BlockType.EQUATION]
    eq_checks: list[bool] = []
    for e_idx, exp_e in enumerate(exp_eqs):
        act_e = act_eqs[e_idx] if e_idx < len(act_eqs) else None
        expr = exp_e.text.strip()
        eq_checks.append(
            act_e is not None
            and act_e.text.strip() == expr
            and expr in markdown_text
            and "$$" in markdown_text
        )
    latex_fidelity = sum(1 for ok in eq_checks if ok) / float(len(eq_checks)) if eq_checks else 1.0

    peak_rss_mb = measure_peak_rss_mb()
    keyframe_count = len(keyframes)
    passed = (
        keyframe_count > 0
        and section_coverage >= 0.95
        and text_recall >= 0.90
        and duplication_rate <= 0.05
        and heading_accuracy >= 0.90
        and table_fidelity >= 0.95
        and code_fidelity >= 0.95
        and latex_fidelity >= 0.95
    )

    return BenchmarkMetrics(
        scenario_name=scenario_name,
        keyframe_count=keyframe_count,
        expected_section_coverage=round(section_coverage, 4),
        text_recall=round(text_recall, 4),
        duplication_rate=round(duplication_rate, 4),
        heading_accuracy=round(heading_accuracy, 4),
        table_fidelity=round(table_fidelity, 4),
        code_fidelity=round(code_fidelity, 4),
        latex_fidelity=round(latex_fidelity, 4),
        peak_rss_mb=round(peak_rss_mb, 2),
        elapsed_sec=round(elapsed_sec, 4),
        passed=passed,
    )


# --------------------------------------------------------------------------- #
# Scenario runners
# --------------------------------------------------------------------------- #


def _read_markdown_artifact(result: object) -> str:
    for artifact in result.export_result.artifacts:  # type: ignore[attr-defined]
        if artifact.format == ExportFormat.MARKDOWN:
            return Path(artifact.path).read_text(encoding="utf-8")
    raise RuntimeError("Benchmark pipeline produced no Markdown artifact")


def _run_page_flip_cursor(scenario_dir: Path) -> BenchmarkMetrics:
    t0 = time.perf_counter()
    width, height, fps, num_pages, hold_sec = 640, 360, 2, 4, 1.5
    hold_frames = int(round(fps * hold_sec))
    slides = [_render_page_slide(width, height, idx, num_pages) for idx in range(num_pages)]
    frames: list[Image.Image] = []
    for slide in slides:
        for _ in range(hold_frames):
            frame = slide.copy()
            f_idx = len(frames)
            _draw_large_cursor(frame, f_idx)
            _draw_clock(frame, f_idx, fps)
            frames.append(frame)

    video_path = _encode_frames(frames, scenario_dir / "input.mp4", fps)
    pages_gt = _page_flip_ground_truth(num_pages)
    recognizer = _PageGroundTruthRecognizer(pages_gt, hold_sec=hold_sec)
    config = AppConfig(
        ingest=IngestConfig(
            scan_fps=2.0,
            scan_width=480,
            roi_sample_frames=5,
            segment_duration_sec=60.0,
            segment_overlap_sec=2.0,
        ),
        recognition=RecognitionConfig(
            batch_size_page=2,
            batch_size_scroll=2,
            concurrency=1,
            use_sequential_anchor=True,
        ),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(formats=[ExportFormat.MARKDOWN, ExportFormat.JSON_IR]),
    )
    pipeline = VideoScribePipeline(
        config,
        work_root=scenario_dir / "work",
        recognizer=recognizer,
    )
    result = pipeline.extract(
        video_path,
        job_id="bench_page_flip_cursor",
        output_dir=scenario_dir / "output",
    )
    elapsed = time.perf_counter() - t0
    expected_blocks = [blk for page in pages_gt for blk in page]
    expected_markers = [f"PAGE_SEC_{i + 1}_BODY" for i in range(num_pages)]
    return _evaluate_benchmark(
        scenario_name="page_flip_cursor",
        expected_blocks=expected_blocks,
        expected_markers=expected_markers,
        keyframes=result.keyframes,
        document=result.document,
        markdown_text=_read_markdown_artifact(result),
        elapsed_sec=elapsed,
    )


def _run_scroll_scenario(
    scenario_dir: Path,
    *,
    scenario_name: str,
    backtrack: bool,
) -> BenchmarkMetrics:
    t0 = time.perf_counter()
    width, height, fps = 640, 360, 4
    duration_sec = 4.5 if backtrack else 3.5
    total_height, layout = _build_scroll_layout()
    tall = _render_scroll_tall_image(width, total_height, layout)
    max_offset = total_height - height
    frame_count = int(round(fps * duration_sec))
    frames = [
        _compose_scroll_frame(
            tall,
            _scroll_offset_at(
                idx / float(fps),
                duration_sec=duration_sec,
                max_offset=max_offset,
                backtrack=backtrack,
            ),
            width,
            height,
        )
        for idx in range(frame_count)
    ]
    video_path = _encode_frames(frames, scenario_dir / "input.mp4", fps)
    recognizer = _ScrollGroundTruthRecognizer(
        layout,
        duration_sec=duration_sec,
        max_offset=max_offset,
        backtrack=backtrack,
    )
    config = AppConfig(
        ingest=IngestConfig(
            scan_fps=4.0,
            scan_width=480,
            roi_sample_frames=5,
            segment_duration_sec=60.0,
            segment_overlap_sec=2.0,
        ),
        recognition=RecognitionConfig(
            batch_size_scroll=1,
            batch_size_page=2,
            concurrency=1,
            use_sequential_anchor=True,
        ),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(formats=[ExportFormat.MARKDOWN, ExportFormat.JSON_IR]),
    )
    pipeline = VideoScribePipeline(
        config,
        work_root=scenario_dir / "work",
        recognizer=recognizer,
    )
    result = pipeline.extract(
        video_path,
        job_id=f"bench_{scenario_name}",
        output_dir=scenario_dir / "output",
    )
    elapsed = time.perf_counter() - t0
    expected_blocks = [item.block for item in layout]
    expected_markers = [
        "SCROLL_SEC_1_BODY",
        "SCROLL_SEC_2_R1",
        "SCROLL_SEC_2_R3",
        "SCROLL_SEC_3_CODE",
        "SCROLL_SEC_4_BODY",
        "SCROLL_SEC_5_BODY",
    ]
    return _evaluate_benchmark(
        scenario_name=scenario_name,
        expected_blocks=expected_blocks,
        expected_markers=expected_markers,
        keyframes=result.keyframes,
        document=result.document,
        markdown_text=_read_markdown_artifact(result),
        elapsed_sec=elapsed,
    )


def _run_segmented_resume_long(scenario_dir: Path) -> BenchmarkMetrics:
    t0 = time.perf_counter()
    width, height, fps, num_pages, hold_sec = 640, 360, 2, 6, 3.0
    hold_frames = int(round(fps * hold_sec))
    slides = [_render_page_slide(width, height, idx, num_pages) for idx in range(num_pages)]
    frames: list[Image.Image] = []
    for slide in slides:
        for _ in range(hold_frames):
            frame = slide.copy()
            f_idx = len(frames)
            _draw_large_cursor(frame, f_idx)
            _draw_clock(frame, f_idx, fps)
            frames.append(frame)

    video_path = _encode_frames(frames, scenario_dir / "input.mp4", fps)
    pages_gt = _page_flip_ground_truth(num_pages)
    config = AppConfig(
        ingest=IngestConfig(
            scan_fps=2.0,
            scan_width=480,
            roi_sample_frames=5,
            segment_duration_sec=10.0,
            segment_overlap_sec=2.0,
        ),
        recognition=RecognitionConfig(
            batch_size_page=2,
            batch_size_scroll=2,
            concurrency=1,
            use_sequential_anchor=True,
        ),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(formats=[ExportFormat.MARKDOWN, ExportFormat.JSON_IR]),
    )

    # Phase 1: interrupt after segment 0 to exercise checkpoint persistence
    interrupt_state = {"triggered": False}

    def interrupting_detector(**kwargs: Any) -> StreamKeyframeDetector:
        min_emit = float(kwargs.get("min_emit_timestamp_sec", 0.0))
        if min_emit > 0.0 and not interrupt_state["triggered"]:
            interrupt_state["triggered"] = True
            raise RuntimeError("Simulated interruption after segment 0")
        return StreamKeyframeDetector(**kwargs)

    job_id = "bench_segmented_resume_long"
    work_root = scenario_dir / "work"
    output_dir = scenario_dir / "output"
    interrupted_pipeline = VideoScribePipeline(
        config,
        work_root=work_root,
        recognizer=_PageGroundTruthRecognizer(pages_gt, hold_sec=hold_sec),
        detector_factory=interrupting_detector,
    )
    try:
        interrupted_pipeline.extract(
            video_path,
            job_id=job_id,
            output_dir=output_dir,
        )
    except RuntimeError as exc:
        if "Simulated interruption" not in str(exc):
            raise

    store = JobStore(work_root / job_id)
    partial_manifest = store.load_manifest()
    if (
        partial_manifest is None
        or partial_manifest.status != JobStatus.FAILED
        or partial_manifest.last_completed_segment != 0
    ):
        raise RuntimeError("Segmented interrupt checkpoint state was not persisted after segment 0")

    # Phase 2: resume from segment 0 checkpoint cleanly
    resumed_recognizer = _PageGroundTruthRecognizer(pages_gt, hold_sec=hold_sec)
    resumed_pipeline = VideoScribePipeline(
        config,
        work_root=work_root,
        recognizer=resumed_recognizer,
    )
    result = resumed_pipeline.resume(job_id=job_id, output_dir=output_dir)
    elapsed = time.perf_counter() - t0
    expected_blocks = [blk for page in pages_gt for blk in page]
    expected_markers = [f"PAGE_SEC_{i + 1}_BODY" for i in range(num_pages)]
    return _evaluate_benchmark(
        scenario_name="segmented_resume_long",
        expected_blocks=expected_blocks,
        expected_markers=expected_markers,
        keyframes=result.keyframes,
        document=result.document,
        markdown_text=_read_markdown_artifact(result),
        elapsed_sec=elapsed,
    )


class _ImageSequenceGroundTruthRecognizer:
    """Deterministic recognizer for synthetic image-sequence benchmark scenarios.

    Mirrors ``OpenAIVLMRecognizer`` provenance behavior by stamping every block in a
    batch with the full batch ``frame_ids`` span so multi-frame within-batch merging
    and cross-batch seam stitching are both exercised realistically.
    """

    def __init__(self, pages: Sequence[Sequence[DocumentBlock]]) -> None:
        self._pages = pages
        self.calls: list[str] = []

    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        del anchor
        self.calls.append(batch_id)
        batch_fids = [kf.frame_id for kf in keyframes]
        timestamps = [kf.timestamp_sec for kf in keyframes]
        ts_start = min(timestamps) if timestamps else 0.0
        ts_end = max(timestamps) if timestamps else 0.0
        blocks: list[DocumentBlock] = []
        for kf in keyframes:
            page_idx = min(max(0, kf.seq_index), len(self._pages) - 1)
            for template in self._pages[page_idx]:
                blk = template.model_copy(deep=True)
                blk.provenance = ProvenanceRef(
                    frame_ids=list(batch_fids),
                    timestamp_start=ts_start,
                    timestamp_end=ts_end,
                    batch_id=batch_id,
                )
                blocks.append(blk)
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=batch_fids,
            timestamp_start=ts_start,
            timestamp_end=ts_end,
            blocks=blocks,
            model_name="benchmark-image-seq-gt",
        )


def _render_synthetic_doc_photo(
    page_idx: int,
    *,
    width: int = 640,
    height: int = 480,
    tilted_moire: bool = True,
) -> Image.Image:
    """Render a distinct synthetic document page, optionally tilted on dark desk with moire."""
    page_w, page_h = 460, 340
    sheet = Image.new("RGB", (page_w, page_h), (248, 248, 245))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    # Distinct visual layout per page so burst dedup never conflates distinct pages.
    accent_colors = [
        (36, 72, 148),
        (28, 118, 86),
        (146, 62, 34),
        (98, 46, 134),
        (42, 96, 118),
    ]
    accent = accent_colors[page_idx % len(accent_colors)]
    draw.rectangle([18, 16, page_w - 18, 52], fill=accent)
    draw.text((28, 28), f"BENCHMARK DOC PAGE {page_idx + 1}", fill=(252, 252, 250), font=font)

    # Distinct geometric blocks in different quadrants per page
    qx = 26 + (page_idx % 3) * 120
    qy = 72 + (page_idx % 2) * 95
    draw.rectangle([qx, qy, qx + 140, qy + 72], fill=(215, 222, 232), outline=accent, width=3)
    draw.text((qx + 10, qy + 26), f"SECTION {page_idx + 1}.0", fill=(25, 28, 34), font=font)

    # Distinct horizontal text bars
    for row in range(6):
        y = 178 + row * 22
        bar_left = 26 + ((page_idx * 37 + row * 19) % 70)
        bar_right = page_w - 28 - ((page_idx * 29 + row * 23) % 90)
        if bar_right > bar_left + 40:
            draw.rectangle([bar_left, y, bar_right, y + 8], fill=(42, 46, 52))

    if not tilted_moire:
        canvas = Image.new("RGB", (width, height), (248, 248, 245))
        canvas.paste(sheet, ((width - page_w) // 2, (height - page_h) // 2))
        return canvas

    # Place tilted document sheet on dark desk background + mild RGB chroma moire
    desk = Image.new("RGB", (width, height), (28, 32, 40))
    angle = 5.5 if page_idx % 2 == 0 else -5.0
    rotated = sheet.rotate(
        angle,
        resample=Image.Resampling.BICUBIC,
        expand=True,
        fillcolor=(28, 32, 40),
    )
    ox = (width - rotated.width) // 2
    oy = (height - rotated.height) // 2
    desk.paste(rotated, (ox, oy))

    arr = np.asarray(desk, dtype=np.float32)
    ys = np.arange(height, dtype=np.float32)[:, None]
    xs = np.arange(width, dtype=np.float32)[None, :]
    wave = 9.0 * np.sin(0.28 * xs + 0.16 * ys + page_idx * 0.7)
    arr[:, :, 0] = np.clip(arr[:, :, 0] + wave, 0.0, 255.0)
    arr[:, :, 2] = np.clip(arr[:, :, 2] - wave, 0.0, 255.0)
    return Image.fromarray(arr.astype(np.uint8), mode="RGB")


def _run_photo_sequence_moire(scenario_dir: Path) -> BenchmarkMetrics:
    t0 = time.perf_counter()
    photos_dir = scenario_dir / "photos"
    photos_dir.mkdir(parents=True, exist_ok=True)

    # 5 distinct tilted moire photos + 1 blurry burst retake of page 2 -> 6 raw photos.
    rendered = [_render_synthetic_doc_photo(i, tilted_moire=True) for i in range(5)]
    blurry_retake = rendered[1].filter(ImageFilter.GaussianBlur(radius=2.8))
    raw_sequence = [
        rendered[0],
        rendered[1],
        blurry_retake,
        rendered[2],
        rendered[3],
        rendered[4],
    ]
    for idx, img in enumerate(raw_sequence, start=1):
        img.save(photos_dir / f"photo_{idx:02d}.png", format="PNG")

    pages_gt: list[list[DocumentBlock]] = [
        [
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=1,
                text="Photo Sequence Technical Spec",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="PHOTO_SEC_1_BODY introduces the camera capture specification.",
            ),
        ],
        [
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="1.1",
                text="1.1 Signal Table",
            ),
            DocumentBlock(
                block_type=BlockType.TABLE,
                text="| Signal | Mode |\n| --- | --- |\n| SIG_A | ACTIVE |\n| SIG_B | IDLE |",
                table_headers=["Signal", "Mode"],
                table_rows=[["SIG_A", "ACTIVE"], ["SIG_B", "IDLE"]],
            ),
        ],
        [
            DocumentBlock(
                block_type=BlockType.TABLE,
                text="| Signal | Mode |\n| --- | --- |\n| SIG_C | FAULT |\n| SIG_D | READY |",
                table_headers=["Signal", "Mode"],
                table_rows=[["SIG_C", "FAULT"], ["SIG_D", "READY"]],
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="PHOTO_SEC_3_BODY summarizes post-table state transitions.",
            ),
        ],
        [
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="1.2",
                text="1.2 Energy Equation",
            ),
            DocumentBlock(
                block_type=BlockType.EQUATION,
                text=r"E = \frac{1}{2} m v^{2}",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="PHOTO_SEC_4_BODY validates kinetic calibration parameters.",
            ),
        ],
        [
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="1.3",
                text="1.3 Conclusion",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="PHOTO_SEC_5_BODY concludes the photo sequence verification.",
            ),
        ],
    ]

    config = AppConfig(
        ingest=IngestConfig(
            photo_dedup_burst=True,
            photo_dewarp="auto",
            photo_enhance="auto",
        ),
        recognition=RecognitionConfig(
            batch_size_page=2,
            batch_size_scroll=2,
            concurrency=1,
            use_sequential_anchor=True,
        ),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(formats=[ExportFormat.MARKDOWN, ExportFormat.JSON_IR]),
    )
    recognizer = _ImageSequenceGroundTruthRecognizer(pages_gt)
    pipeline = VideoScribePipeline(
        config,
        work_root=scenario_dir / "work",
        recognizer=recognizer,
    )
    result = pipeline.extract_images(
        [photos_dir],
        job_id="bench_photo_sequence_moire",
        output_dir=scenario_dir / "output",
        dedup_burst=True,
        dewarp="auto",
        photo_enhance="auto",
    )
    elapsed = time.perf_counter() - t0

    expected_blocks = [
        pages_gt[0][0],
        pages_gt[0][1],
        pages_gt[1][0],
        DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Signal", "Mode"],
            table_rows=[
                ["SIG_A", "ACTIVE"],
                ["SIG_B", "IDLE"],
                ["SIG_C", "FAULT"],
                ["SIG_D", "READY"],
            ],
        ),
        pages_gt[2][1],
        pages_gt[3][0],
        pages_gt[3][1],
        pages_gt[3][2],
        pages_gt[4][0],
        pages_gt[4][1],
    ]
    expected_markers = [
        "PHOTO_SEC_1_BODY",
        "SIG_A",
        "SIG_D",
        "PHOTO_SEC_3_BODY",
        "PHOTO_SEC_4_BODY",
        "PHOTO_SEC_5_BODY",
    ]
    metrics = _evaluate_benchmark(
        scenario_name="photo_sequence_moire",
        expected_blocks=expected_blocks,
        expected_markers=expected_markers,
        keyframes=result.keyframes,
        document=result.document,
        markdown_text=_read_markdown_artifact(result),
        elapsed_sec=elapsed,
    )
    table_count = sum(1 for b in result.document.blocks if b.block_type == BlockType.TABLE)
    strict_passed = (
        metrics.passed
        and len(result.keyframes) == 5
        and table_count == 1
        and metrics.expected_section_coverage == 1.0
        and metrics.duplication_rate == 0.0
    )
    return metrics.model_copy(update={"passed": strict_passed})


def _run_complex_doc_multipage(scenario_dir: Path) -> BenchmarkMetrics:
    t0 = time.perf_counter()
    pages_dir = scenario_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(4):
        img = _render_synthetic_doc_photo(idx, tilted_moire=False)
        img.save(pages_dir / f"page_{idx + 1:02d}.png", format="PNG")

    pages_gt: list[list[DocumentBlock]] = [
        [
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=1,
                text="Complex Multi-Page Spec",
            ),
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="1.1",
                text="1.1 Parameter Reference",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="COMPLEX_SEC_1_BODY defines the multi-page parameter reference.",
            ),
            DocumentBlock(
                block_type=BlockType.TABLE,
                text="",
                table_headers=["Parameter", "Description (Notes)", ""],
                table_rows=[
                    ["alpha", "Step size", ""],
                    ["beta", "Momentum factor", ""],
                ],
            ),
        ],
        [
            # Within-batch continuation with NFKC full-width parentheses + overlapping row
            DocumentBlock(
                block_type=BlockType.TABLE,
                text="",
                table_headers=["Parameter", "Description（Notes）"],
                table_rows=[
                    ["beta", "Momentum factor"],
                    ["gamma", "Decay coefficient"],
                ],
            ),
        ],
        [
            # Cross-batch continuation (unflagged!) with overlapping + new row
            DocumentBlock(
                block_type=BlockType.TABLE,
                text="",
                table_headers=["Parameter", "Description (Notes)"],
                table_rows=[
                    ["gamma", "Decay coefficient"],
                    ["delta", "Tolerance bound"],
                ],
            ),
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="2.2",
                text="2.2 Secondary Results",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="COMPLEX_SEC_2_BODY presents secondary experiment measurements.",
            ),
            DocumentBlock(
                block_type=BlockType.EQUATION,
                text=r"\left\lvert x \right\rvert = \frac{a}{b}",
            ),
        ],
        [
            # Deliberate two-column heading numbering inversion (2.2 -> 2.1)
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="2.1",
                text="2.1 Primary Results",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="COMPLEX_SEC_3_BODY presents primary experiment measurements.",
            ),
            # Intentionally malformed LaTeX (unclosed environment) preserved with warning
            DocumentBlock(
                block_type=BlockType.EQUATION,
                text=r"\begin{cases} x & x > 0",
            ),
        ],
    ]

    config = AppConfig(
        ingest=IngestConfig(
            photo_dedup_burst=False,
            photo_dewarp="off",
            photo_enhance="off",
        ),
        recognition=RecognitionConfig(
            batch_size_page=2,
            batch_size_scroll=2,
            concurrency=1,
            use_sequential_anchor=True,
        ),
        stitching=StitchingConfig(
            enable_llm_arbiter=False,
            merge_multipage_tables=True,
            validate_latex=True,
            check_reading_order=True,
        ),
        export=ExportConfig(formats=[ExportFormat.MARKDOWN, ExportFormat.JSON_IR]),
    )
    recognizer = _ImageSequenceGroundTruthRecognizer(pages_gt)
    pipeline = VideoScribePipeline(
        config,
        work_root=scenario_dir / "work",
        recognizer=recognizer,
    )
    result = pipeline.extract_images(
        [pages_dir],
        job_id="bench_complex_doc_multipage",
        output_dir=scenario_dir / "output",
        dedup_burst=False,
        dewarp="off",
        photo_enhance="off",
    )
    elapsed = time.perf_counter() - t0

    expected_blocks = [
        pages_gt[0][0],
        pages_gt[0][1],
        pages_gt[0][2],
        DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Parameter", "Description (Notes)"],
            table_rows=[
                ["alpha", "Step size"],
                ["beta", "Momentum factor"],
                ["gamma", "Decay coefficient"],
                ["delta", "Tolerance bound"],
            ],
        ),
        pages_gt[2][1],
        pages_gt[2][2],
        pages_gt[2][3],
        pages_gt[3][0],
        pages_gt[3][1],
        pages_gt[3][2],
    ]
    expected_markers = [
        "COMPLEX_SEC_1_BODY",
        "alpha",
        "delta",
        "COMPLEX_SEC_2_BODY",
        "COMPLEX_SEC_3_BODY",
    ]
    metrics = _evaluate_benchmark(
        scenario_name="complex_doc_multipage",
        expected_blocks=expected_blocks,
        expected_markers=expected_markers,
        keyframes=result.keyframes,
        document=result.document,
        markdown_text=_read_markdown_artifact(result),
        elapsed_sec=elapsed,
    )
    table_count = sum(1 for b in result.document.blocks if b.block_type == BlockType.TABLE)
    has_latex_warning = any("Invalid LaTeX syntax" in w for w in result.document.warnings)
    has_ro_warning = any("reading-order anomaly" in w for w in result.document.warnings)
    strict_passed = (
        metrics.passed
        and table_count == 1
        and has_latex_warning
        and has_ro_warning
        and metrics.expected_section_coverage == 1.0
        and metrics.duplication_rate == 0.0
    )
    return metrics.model_copy(update={"passed": strict_passed})


def run_synthetic_benchmarks(
    work_root: Path,
    *,
    scenarios: Sequence[str] | None = None,
) -> list[BenchmarkMetrics]:
    """Generate deterministic synthetic screen-recording videos under work_root,
    run VideoScribePipeline with a deterministic ground-truth Mock Recognizer,
    and return validated BenchmarkMetrics for each requested scenario."""
    selected = list(BENCHMARK_SCENARIOS) if scenarios is None else list(scenarios)
    valid = set(BENCHMARK_SCENARIOS)
    unknown = [name for name in selected if name not in valid]
    if unknown:
        valid_list = ", ".join(BENCHMARK_SCENARIOS)
        raise ValueError(
            f"Unknown benchmark scenario(s): {', '.join(unknown)}. Valid scenarios: {valid_list}"
        )

    root = Path(work_root)
    root.mkdir(parents=True, exist_ok=True)
    results: list[BenchmarkMetrics] = []
    for name in selected:
        scenario_dir = root / name
        if scenario_dir.exists():
            shutil.rmtree(scenario_dir)
        scenario_dir.mkdir(parents=True, exist_ok=True)
        if name == "page_flip_cursor":
            results.append(_run_page_flip_cursor(scenario_dir))
        elif name == "scroll_sticky_chrome":
            results.append(_run_scroll_scenario(scenario_dir, scenario_name=name, backtrack=False))
        elif name == "scroll_backtrack":
            results.append(_run_scroll_scenario(scenario_dir, scenario_name=name, backtrack=True))
        elif name == "segmented_resume_long":
            results.append(_run_segmented_resume_long(scenario_dir))
        elif name == "photo_sequence_moire":
            results.append(_run_photo_sequence_moire(scenario_dir))
        elif name == "complex_doc_multipage":
            results.append(_run_complex_doc_multipage(scenario_dir))
        elif name in {"privacy_pii_video", "privacy_protected_photo"}:
            from video_scribe.privacy.benchmark_privacy import run_privacy_benchmark

            results.append(run_privacy_benchmark(name, scenario_dir))
    return results
