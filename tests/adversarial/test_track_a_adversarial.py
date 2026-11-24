"""Brutal, independent adversarial tests for Track A: ROI, motion, and stitching.

These tests intentionally exercise degenerate inputs, noise, backtracking, checkpoint warmup,
and hostile boundary content. They never mutate production code; failures here are findings.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from video_scribe.config import IngestConfig, StitchingConfig
from video_scribe.export import export_document
from video_scribe.ingest.motion import StreamKeyframeDetector, estimate_vertical_scroll
from video_scribe.ingest.roi import compute_denoised_diff_ratio, detect_content_roi
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DiagramMode,
    DocumentBlock,
    FigureType,
    NormBBox,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions
from video_scribe.schemas.pipeline import StitchDecisionKind
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    ROIBox,
)
from video_scribe.stitching.healer import heal_boundary
from video_scribe.stitching.normalizer import normalize_heading_hierarchy
from video_scribe.stitching.pipeline import DocumentStitcher

# --------------------------------------------------------------------------- helpers


def _assert_valid_roi(roi: ROIBox, frame_width: int, frame_height: int) -> None:
    assert isinstance(roi, ROIBox)
    assert roi.width > 0 and roi.height > 0
    assert 0 <= roi.x and roi.x + roi.width <= frame_width
    assert 0 <= roi.y and roi.y + roi.height <= frame_height
    assert roi.content_width > 0 and roi.content_height > 0


def _make_scroll_canvas(height: int = 2600, width: int = 480, seed: int = 7) -> np.ndarray:
    """Rich, deterministic text-like canvas so phase correlation has real texture."""
    rng = np.random.default_rng(seed)
    canvas = np.full((height, width), 248, dtype=np.uint8)
    y = 16
    line = 0
    while y + 20 < height:
        if line % 9 == 0:
            cv2.rectangle(canvas, (20, y), (width - 60, y + 14), 30, -1)
            y += 34
        elif line % 13 == 0:
            cv2.rectangle(canvas, (20, y), (width - 20, y + 42), 200, 1)
            cv2.putText(
                canvas,
                f"figure block {line}",
                (30, y + 28),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                60,
                1,
            )
            y += 56
        else:
            x = 20
            while x < width - 30:
                word_w = int(rng.integers(12, 52))
                if x + word_w >= width - 20:
                    break
                shade = int(rng.integers(18, 90))
                cv2.rectangle(canvas, (x, y), (x + word_w, y + 8), shade, -1)
                x += word_w + int(rng.integers(4, 10))
            y += 17
        line += 1
    return canvas


def _viewport(canvas: np.ndarray, offset: int, width: int = 480, height: int = 480) -> np.ndarray:
    return canvas[offset : offset + height, :width]


def _feed(
    detector: StreamKeyframeDetector,
    frames: list[np.ndarray],
    *,
    t0: float = 0.0,
    dt: float = 0.5,
) -> list:
    emitted = []
    for index, frame in enumerate(frames):
        emitted.extend(detector.process_frame(index, t0 + index * dt, frame))
    return emitted


def _batch(index: int, blocks: list[DocumentBlock]) -> BatchRecognitionResult:
    return BatchRecognitionResult(
        batch_id=f"batch_{index:04d}",
        batch_index=index,
        frame_ids=[],
        blocks=blocks,
    )


def _stitch(
    left_blocks: list[DocumentBlock],
    right_blocks: list[DocumentBlock],
    *,
    config: StitchingConfig | None = None,
    arbiter_fn=None,
    keyframes_by_id: dict[str, KeyframeRecord] | None = None,
    assets_dir: Path | None = None,
):
    stitcher = DocumentStitcher(
        config or StitchingConfig(enable_llm_arbiter=False),
        arbiter_fn=arbiter_fn,
    )
    return stitcher.stitch(
        [_batch(0, left_blocks), _batch(1, right_blocks)],
        job_id="job_adversarial",
        source_video="synthetic.mp4",
        detected_mode=MotionMode.SCROLL,
        keyframes_by_id=keyframes_by_id,
        assets_dir=assets_dir,
    )


def _figure(frame_id: str, *, mermaid: str | None = None) -> DocumentBlock:
    return DocumentBlock(
        block_type=BlockType.FIGURE,
        text="Pipeline overview",
        figure_type=FigureType.FLOWCHART,
        figure_bbox=NormBBox(x1=0.1, y1=0.2, x2=0.5, y2=0.7),
        figure_frame_id=frame_id,
        mermaid_code=mermaid,
        provenance=ProvenanceRef(frame_ids=[frame_id]),
    )


def _keyframe(tmp_path: Path, frame_id: str = "kf_00000") -> KeyframeRecord:
    image_path = tmp_path / f"{frame_id}.png"
    image = np.full((540, 960, 3), 250, dtype=np.uint8)
    cv2.rectangle(image, (96, 108), (480, 378), (0, 0, 0), 3)
    cv2.putText(image, "FLOW", (150, 240), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 0), 3)
    cv2.imwrite(str(image_path), image)
    return KeyframeRecord(
        frame_id=frame_id,
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(image_path),
        width=960,
        height=540,
    )


# ------------------------------------------------------------------------- ROI tests


def test_degenerate_tiny_and_static_frames_never_crash_roi() -> None:
    rng = np.random.default_rng(11)
    black = [np.zeros((540, 960), dtype=np.uint8) for _ in range(3)]
    white = [np.full((540, 960), 255, dtype=np.uint8) for _ in range(3)]
    noise32 = [rng.integers(0, 256, (32, 32), dtype=np.uint8) for _ in range(4)]
    noise16 = [rng.integers(0, 256, (16, 16), dtype=np.uint8) for _ in range(2)]
    static_page = [
        np.full((540, 960), 246, dtype=np.uint8) for _ in range(4)
    ]
    for frame in static_page:
        cv2.rectangle(frame, (40, 30), (900, 80), 35, -1)
        cv2.rectangle(frame, (40, 120), (760, 132), 50, -1)
        cv2.rectangle(frame, (40, 144), (830, 152), 120, -1)

    cases = [
        (black, 960, 540),
        (white, 960, 540),
        (black[:1], 960, 540),  # single frame list
        (noise32, 32, 32),  # tiny frame
        (noise16, 16, 16),  # below scan minimum
        (static_page, 960, 540),  # static video
        ([black[0], noise32[0], static_page[0]], 960, 540),  # mixed shapes
    ]
    for frames, width, height in cases:
        roi = detect_content_roi(frames, width, height)
        _assert_valid_roi(roi, width, height)

    # Degenerate content must fall back to the full frame rather than inventing a crop.
    for frames, width, height in cases[:5]:
        roi = detect_content_roi(frames, width, height)
        assert (roi.x, roi.y, roi.width, roi.height) == (0, 0, width, height)

    with pytest.raises(ValueError):
        detect_content_roi(black, 0, 540)
    with pytest.raises(ValueError):
        detect_content_roi(black, 960, 0)


def test_denoised_diff_rejects_shape_mismatch() -> None:
    with pytest.raises(ValueError):
        compute_denoised_diff_ratio(
            np.zeros((100, 100), dtype=np.uint8),
            np.zeros((100, 101), dtype=np.uint8),
        )


def test_cursor_and_clock_noise_are_suppressed_end_to_end() -> None:
    width, height = 960, 540
    base = np.full((height, width), 246, dtype=np.uint8)
    cv2.rectangle(base, (40, 30), (width - 60, 80), 35, -1)
    for row in range(6):
        y = 120 + row * 60
        cv2.rectangle(base, (60, y), (360 + row * 40, y + 12), 50, -1)
        cv2.rectangle(base, (60, y + 24), (width - 120 - row * 30, y + 32), 120, -1)

    frames: list[np.ndarray] = []
    for index in range(20):
        frame = base.copy()
        cursor_x = 40 + (index * 37) % 700
        cursor_y = 70 + (index * 53) % 400
        cv2.circle(frame, (cursor_x, cursor_y), 5, 20, -1)
        # A ticking corner clock: redraw the white plate, then the changing time text.
        cv2.rectangle(frame, (760, 8), (950, 34), 255, -1)
        cv2.putText(
            frame,
            f"12:34:{index:02d}",
            (770, 27),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            25,
            1,
        )
        frames.append(frame)

    for index in range(len(frames) - 1):
        assert compute_denoised_diff_ratio(frames[index], frames[index + 1]) == 0.0

    detector = StreamKeyframeDetector(
        roi_scan=ROIBox(x=0, y=0, width=width, height=height),
        mode=MotionMode.AUTO,
        config=IngestConfig(),
    )
    emitted = _feed(detector, frames)
    assert len(emitted) == 1
    assert emitted[0].trigger_kind == FrameTriggerKind.INITIAL
    assert detector.flush() == []


# --------------------------------------------------------------- scroll & warmup tests


def test_scroll_sign_backtrack_guard_and_resume() -> None:
    canvas = _make_scroll_canvas()
    roi = ROIBox(x=0, y=0, width=480, height=480)

    down_offsets = list(range(0, 620, 20))
    backtrack_offsets = list(range(600, 439, -20))
    resume_offsets = list(range(460, 781, 20))
    offsets = down_offsets + backtrack_offsets + resume_offsets
    frames = [_viewport(canvas, offset) for offset in offsets]

    # Sign convention: downward content movement must be positive dy.
    _, dy, confidence = estimate_vertical_scroll(frames[0], frames[1])
    assert dy > 15.0
    assert confidence > 0.5
    _, back_dy, back_confidence = estimate_vertical_scroll(frames[31], frames[32])
    assert back_dy < -15.0
    assert back_confidence > 0.5

    detector = StreamKeyframeDetector(
        roi_scan=roi,
        mode=MotionMode.AUTO,
        config=IngestConfig(),
    )
    emitted = _feed(detector, frames)
    strides = [c for c in emitted if c.trigger_kind == FrameTriggerKind.SCROLL_STRIDE]
    assert len(strides) >= 2
    assert all(c.scroll_dy_from_prev > 0 for c in strides)
    assert all(b.virtual_y > a.virtual_y for a, b in zip(strides, strides[1:], strict=False))

    # Backtrack spans timestamps 15.5s .. 19.5s; no duplicate keyframe may be emitted.
    emitted_during_backtrack = [
        c for c in emitted if 15.0 < c.timestamp_sec < 20.0
    ]
    assert emitted_during_backtrack == []

    resumed = [c for c in emitted if c.timestamp_sec >= 20.0]
    assert resumed, "resuming the downward scroll must emit again"
    assert resumed[0].virtual_y > 600.0
    pre_backtrack = [c for c in strides if c.timestamp_sec < 15.0]
    assert resumed[0].virtual_y > pre_backtrack[-1].virtual_y + 250.0

    tail = detector.flush()
    assert len(tail) == 1 and tail[0].trigger_kind == FrameTriggerKind.FINAL
    assert tail[0].virtual_y > resumed[0].virtual_y
    timestamps = [c.timestamp_sec for c in emitted + tail]
    assert timestamps == sorted(set(timestamps))


def test_segment_warmup_checkpoint_handoff_has_no_duplicates() -> None:
    canvas = _make_scroll_canvas()
    roi = ROIBox(x=0, y=0, width=480, height=480)
    offsets = list(range(0, 1000, 40))
    frames = [_viewport(canvas, offset) for offset in offsets]

    config = IngestConfig()
    detector_a = StreamKeyframeDetector(roi_scan=roi, mode=MotionMode.AUTO, config=config)
    emitted_a = _feed(detector_a, frames[:13])  # timestamps 0.0 .. 6.0
    checkpoint = detector_a.export_checkpoint()
    assert checkpoint.last_emitted_timestamp_sec >= 0.0
    assert checkpoint.virtual_y > 0.0

    boundary_sec = 6.0
    detector_b = StreamKeyframeDetector(
        roi_scan=roi,
        mode=MotionMode.AUTO,
        config=config,
        checkpoint=checkpoint,
        min_emit_timestamp_sec=boundary_sec,
    )
    # Exactly five seconds of warmup replay (timestamps 1.0 .. 5.5) precede the
    # first frame that is allowed to emit at the segment boundary.
    emitted_b = _feed(detector_b, frames[2:], t0=1.0)
    tail_b = detector_b.flush()

    assert all(c.timestamp_sec >= boundary_sec for c in emitted_b)
    assert all(
        c.timestamp_sec > checkpoint.last_emitted_timestamp_sec for c in emitted_b
    )
    combined = emitted_a + emitted_b + tail_b
    timestamps = [c.timestamp_sec for c in combined]
    assert timestamps == sorted(set(timestamps)), f"duplicate boundary keyframes: {timestamps}"

    strides_b = [c for c in emitted_b if c.trigger_kind == FrameTriggerKind.SCROLL_STRIDE]
    assert strides_b, "segment B must continue emitting scroll strides"
    assert all(c.scroll_dy_from_prev > 100.0 for c in strides_b)
    assert strides_b[0].virtual_y > emitted_a[-1].virtual_y + 250.0
    assert all(
        b.virtual_y > a.virtual_y for a, b in zip(strides_b, strides_b[1:], strict=False)
    )
    assert tail_b and tail_b[0].trigger_kind == FrameTriggerKind.FINAL


# ------------------------------------------------------------------ healing tests


def test_table_healing_repeated_header_and_overlapping_rows() -> None:
    left = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=["Metric", "Value"],
        table_rows=[["Latency", "12 ms"], ["Memory", "340 MB"]],
        truncated_bottom=True,
    )
    right = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=["Metric", "Value"],
        table_rows=[["Metric", "Value"], ["Memory", "340 MB"], ["Cost", "0.02 USD"]],
        truncated_top=True,
        continued_from_prev=True,
    )
    document, decisions = _stitch([left], [right])

    tables = [b for b in document.blocks if b.block_type == BlockType.TABLE]
    assert len(tables) == 1
    healed = tables[0]
    assert healed.table_rows == [
        ["Latency", "12 ms"],
        ["Memory", "340 MB"],
        ["Cost", "0.02 USD"],
    ]
    assert healed.text.count("Metric") == 1
    assert healed.text.count("Memory") == 1
    assert document.healed_boundaries == 1
    assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT


def test_code_healing_repeated_indented_line() -> None:
    left = DocumentBlock(
        block_type=BlockType.CODE,
        text="def handler(request):\n    payload = {",
        code_language="python",
        truncated_bottom=True,
    )
    right = DocumentBlock(
        block_type=BlockType.CODE,
        text='    payload = {\n        "alpha": 1,\n    }\n    return payload',
        code_language="python",
        truncated_top=True,
        continued_from_prev=True,
    )
    document, _ = _stitch([left], [right])
    codes = [b for b in document.blocks if b.block_type == BlockType.CODE]
    assert len(codes) == 1
    text = codes[0].text
    assert text.count("payload = {") == 1
    assert text.count("def handler(request):") == 1
    assert text.count("return payload") == 1


def test_cjk_paragraph_and_hyphenated_word_healing() -> None:
    cjk_left = DocumentBlock(
        block_type=BlockType.PARAGRAPH,
        text="这一段落被拆分，但内容会在下一屏完整续写",
        truncated_bottom=True,
    )
    cjk_right = DocumentBlock(
        block_type=BlockType.PARAGRAPH,
        text="内容会在下一屏完整续写，因此不会丢失。",
        truncated_top=True,
    )
    cjk_result = heal_boundary([cjk_left], [cjk_right])
    assert cjk_result.healed and cjk_result.healed_block is not None
    cjk_text = cjk_result.healed_block.text
    assert cjk_text.count("内容会在下一屏完整续写") == 1
    assert cjk_text.endswith("因此不会丢失。")

    hyphen_left = DocumentBlock(
        block_type=BlockType.PARAGRAPH,
        text="This approach uses a docu-",
        truncated_bottom=True,
    )
    hyphen_right = DocumentBlock(
        block_type=BlockType.PARAGRAPH,
        text="ment extraction pipeline.",
        truncated_top=True,
    )
    hyphen_result = heal_boundary([hyphen_left], [hyphen_right])
    assert hyphen_result.healed and hyphen_result.healed_block is not None
    assert hyphen_result.healed_block.text == "This approach uses a document extraction pipeline."


def test_norm_bbox_clamps_out_of_bounds_and_rejects_degenerate() -> None:
    clamped = NormBBox.from_raw(-0.4, -0.2, 1.5, 1.2)
    assert clamped is not None
    assert (clamped.x1, clamped.y1, clamped.x2, clamped.y2) == (0.0, 0.0, 1.0, 1.0)

    assert NormBBox.from_raw(0.5, 0.5, 0.5005, 0.9) is None
    assert NormBBox.from_raw(0.9, 0.1, 0.2, 0.8) is None
    assert NormBBox.from_raw(0.0, 0.0, 0.0, 0.0) is None


def test_invalid_mermaid_is_cleared_cropped_and_exported_as_image(tmp_path: Path) -> None:
    keyframe = _keyframe(tmp_path)
    figure = _figure("kf_00000", mermaid="this is not a mermaid diagram")
    document, _ = _stitch(
        [figure],
        [],
        keyframes_by_id={"kf_00000": keyframe},
        assets_dir=tmp_path / "assets",
    )

    figures = [b for b in document.blocks if b.block_type == BlockType.FIGURE]
    assert len(figures) == 1
    assert figures[0].mermaid_code is None
    assert figures[0].figure_asset_path == "assets/fig_001.png"
    assert (tmp_path / "assets" / "fig_001.png").is_file()
    assert any("Cleared invalid mermaid_code" in warning for warning in document.warnings)

    result = export_document(
        document,
        tmp_path / "out",
        ExportOptions(formats=[ExportFormat.MARKDOWN], diagram_mode=DiagramMode.MERMAID),
        source_assets_dir=tmp_path / "assets",
    )
    markdown = Path(result.artifacts[0].path).read_text(encoding="utf-8")
    assert "```mermaid" not in markdown
    assert "assets/fig_001.png" in markdown
    warnings = result.artifacts[0].warnings
    assert any("invalid Mermaid" in warning for warning in warnings)


def test_heading_jumps_are_normalized() -> None:
    blocks = [
        DocumentBlock(block_type=BlockType.HEADING, text="Root", heading_level=1),
        DocumentBlock(block_type=BlockType.HEADING, text="Deep", heading_level=5),
        DocumentBlock(block_type=BlockType.HEADING, text="Middle", heading_level=3),
    ]
    normalize_heading_hierarchy(blocks)
    levels = [block.heading_level for block in blocks]
    assert levels == [1, 2, 2]
    for previous, current in zip(levels, levels[1:], strict=False):
        assert current is not None and previous is not None
        assert current <= previous + 1

    document, _ = _stitch(
        blocks,
        [],
    )
    normalized = [b.heading_level for b in document.blocks if b.block_type == BlockType.HEADING]
    assert normalized == [1, 2, 2]


def test_gray_zone_arbiter_exception_falls_back_conservatively() -> None:
    left = DocumentBlock(
        block_type=BlockType.PARAGRAPH,
        text="The quick brown fox jumps over the lazy dog beside the river at dawn",
    )
    right = DocumentBlock(
        block_type=BlockType.PARAGRAPH,
        text="The quick brown fox leaps over a sleepy dog beside the river at dusk",
    )
    calls: list[int] = []

    def broken_arbiter(_left, _right):
        calls.append(1)
        raise RuntimeError("arbiter backend unavailable")

    document, decisions = _stitch(
        [left],
        [right],
        config=StitchingConfig(enable_llm_arbiter=True),
        arbiter_fn=broken_arbiter,
    )
    assert calls == [1]
    assert decisions[0].kind == StitchDecisionKind.NO_OVERLAP
    assert "Ambiguous gray-zone" in decisions[0].detail
    assert document.llm_arbitrated_boundaries == 0
    assert any("LLM arbiter failed" in warning for warning in document.warnings)
    paragraphs = [b.text for b in document.blocks if b.block_type == BlockType.PARAGRAPH]
    assert paragraphs == [left.text, right.text]


def test_table_header_mismatch_is_not_healed() -> None:
    left = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=["Metric", "Value"],
        table_rows=[["Latency", "12 ms"]],
        truncated_bottom=True,
    )
    right = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=["Host", "Region"],
        table_rows=[["node-a", "eu-west"]],
        truncated_top=True,
        continued_from_prev=True,
    )
    document, decisions = _stitch([left], [right])
    tables = [b for b in document.blocks if b.block_type == BlockType.TABLE]
    assert len(tables) == 2
    assert document.healed_boundaries == 0
    assert decisions[0].kind == StitchDecisionKind.NO_OVERLAP


def test_missing_figure_keyframes_are_reported_not_crashing(tmp_path: Path) -> None:
    missing_image = KeyframeRecord(
        frame_id="kf_missing_image",
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(tmp_path / "does-not-exist.png"),
        width=960,
        height=540,
    )
    document, _ = _stitch(
        [_figure("kf_missing_image"), _figure("kf_unknown")],
        [],
        keyframes_by_id={"kf_missing_image": missing_image},
        assets_dir=tmp_path / "assets",
    )
    figures = [b for b in document.blocks if b.block_type == BlockType.FIGURE]
    assert len(figures) == 2
    assert all(figure.figure_asset_path is None for figure in figures)
    assert sum("Keyframe image missing on disk" in warning for warning in document.warnings) == 1
    assert sum("not found for figure crop" in warning for warning in document.warnings) == 1
