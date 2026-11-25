"""Unit tests for Phase 1 Track A: ROI, motion/scroll/flip detection, and 3-stage stitching."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from video_scribe.config import IngestConfig, StitchingConfig
from video_scribe.ingest.motion import (
    StreamKeyframeDetector,
    compute_dhash,
    compute_sharpness,
    compute_ssim,
    dhash_to_hex,
    estimate_vertical_scroll,
    hamming_distance,
)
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
from video_scribe.schemas.pipeline import StitchDecisionKind
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    ROIBox,
)
from video_scribe.stitching.normalizer import validate_mermaid_syntax
from video_scribe.stitching.pipeline import DocumentStitcher


def _make_document_canvas(height: int = 1200, width: int = 400) -> np.ndarray:
    """Create a synthetic grayscale document canvas with crisp text-like bands and boxes."""
    rng = np.random.default_rng(42)
    canvas = np.full((height, width), 248, dtype=np.uint8)
    y = 20
    line_idx = 0
    while y + 18 < height:
        if line_idx % 7 == 0:
            # Heading bar
            cv2.rectangle(canvas, (24, y), (width - 80, y + 12), 25, -1)
            y += 28
        else:
            # Varied word blocks so each line has unique texture for phase correlation
            x = 24
            while x < width - 40:
                word_w = int(rng.integers(14, 46))
                if x + word_w >= width - 24:
                    break
                shade = int(rng.integers(15, 70))
                cv2.rectangle(canvas, (x, y), (x + word_w, y + 7), shade, -1)
                x += word_w + int(rng.integers(5, 11))
            y += 16
        line_idx += 1
    return canvas


def _make_slide_frame(page_num: int, height: int = 270, width: int = 480) -> np.ndarray:
    """Create distinct crisp page-flip frames."""
    frame = np.full((height, width), 245, dtype=np.uint8)
    cv2.putText(
        frame,
        f"PAGE {page_num} TITLE",
        (30, 50 + (page_num % 3) * 15),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.9,
        20,
        2,
    )
    for row in range(4):
        y = 95 + row * 34
        x_end = 200 + ((page_num * 53 + row * 37) % 230)
        cv2.rectangle(frame, (30, y), (x_end, y + 14), 40 + (page_num * 17) % 60, -1)
    if page_num % 2 == 0:
        cv2.circle(frame, (380, 175), 35, 60, 3)
    else:
        cv2.rectangle(frame, (330, 140), (430, 210), 50, 3)
    return frame


def test_compute_denoised_diff_ratio_suppresses_cursor_blob() -> None:
    base = _make_slide_frame(1, height=270, width=480)
    with_cursor = base.copy()
    # Small 8x8 cursor blob (64 px / 129600 px = 0.00049 < 0.0015)
    cv2.rectangle(with_cursor, (200, 120), (207, 127), 0, -1)

    ratio_cursor = compute_denoised_diff_ratio(base, with_cursor)
    assert ratio_cursor == 0.0

    with_content_change = base.copy()
    cv2.rectangle(with_content_change, (40, 80), (300, 200), 10, -1)
    ratio_content = compute_denoised_diff_ratio(base, with_content_change)
    assert ratio_content > 0.15


def test_detect_content_roi_auto_and_fallbacks() -> None:
    static_frame = _make_slide_frame(1, height=270, width=480)
    # Empty / static / auto_roi=False fallbacks
    assert detect_content_roi([], 1920, 1080) == ROIBox(x=0, y=0, width=1920, height=1080)
    assert detect_content_roi([static_frame, static_frame.copy()], 1920, 1080) == ROIBox(
        x=0, y=0, width=1920, height=1080
    )
    no_auto = detect_content_roi(
        [static_frame, _make_slide_frame(2)], 1920, 1080, auto_roi=False
    )
    assert no_auto == ROIBox(x=0, y=0, width=1920, height=1080)

    # Synthetic browser recording:
    # Left sidebar x=0..70, top sticky bar y=0..28, bottom sticky bar y=242..270,
    # gutter at x=468..470, scrollbar track x=470..480, scrolling content in between.
    canvas = _make_document_canvas(height=1000, width=396)
    frames = []
    for i in range(16):
        f = np.full((270, 480), 230, dtype=np.uint8)
        f[:, :70] = 60  # static left sidebar
        f[:28, :] = 45  # static sticky header
        f[242:, :] = 45  # static sticky footer
        scroll_y = i * 25
        f[28:242, 70:466] = canvas[scroll_y : scroll_y + 214, :]
        f[28:242, 466:471] = 240  # static gutter
        f[28:242, 471:480] = 220  # scrollbar track
        thumb_y = 32 + i * 10
        f[thumb_y : thumb_y + 24, 472:479] = 90  # moving scrollbar thumb
        frames.append(f)

    roi_full = detect_content_roi(frames, 1920, 1080, auto_roi=True)
    assert roi_full.x >= 240  # ~70 * 4 = 280
    assert roi_full.sticky_top_px > 0
    assert roi_full.sticky_bottom_px > 0
    assert roi_full.scrollbar_right_px > 0
    assert roi_full.content_width < 1920
    assert roi_full.content_height < 1080


def test_hashes_sharpness_ssim_and_scroll_sign_convention() -> None:
    canvas = _make_document_canvas(height=800, width=400)
    prev = canvas[0:240, :]
    # Scroll down by 24 px: content moves UP on screen => curr[y] = prev[y + 24]
    curr_down = canvas[24:264, :]
    curr_up = canvas[0:240, :]
    # Reverse shift: prev = canvas[24:264], curr = canvas[0:240] => scrolled up
    dx, dy_down, conf_down = estimate_vertical_scroll(prev, curr_down)
    assert conf_down > 0.45
    assert abs(dx) < 1.0
    assert dy_down == pytest.approx(24.0, abs=1.5)

    _, dy_up, conf_up = estimate_vertical_scroll(curr_down, curr_up)
    assert conf_up > 0.45
    assert dy_up == pytest.approx(-24.0, abs=1.5)

    # Blank flat frame guard
    flat = np.full((120, 120), 128, dtype=np.uint8)
    assert estimate_vertical_scroll(flat, flat) == (0.0, 0.0, 0.0)

    # dHash, sharpness, SSIM
    h1 = compute_dhash(prev)
    h2 = compute_dhash(curr_down)
    assert len(dhash_to_hex(h1)) == 16
    assert hamming_distance(h1, h1) == 0
    assert hamming_distance(h1, h2) > 0

    blurred = cv2.GaussianBlur(prev, (9, 9), 2.5)
    assert compute_sharpness(prev) > compute_sharpness(blurred)
    assert compute_ssim(prev, prev) == pytest.approx(1.0, abs=1e-5)
    assert compute_ssim(prev, _make_slide_frame(2, 240, 400)) < 0.7


def test_stream_detector_roi_validation_and_page_flip_settle() -> None:
    bad_roi = ROIBox(x=500, y=0, width=100, height=100)
    det_bad = StreamKeyframeDetector(roi_scan=bad_roi)
    with pytest.raises(ValueError):
        det_bad.process_frame(0, 0.0, _make_slide_frame(1, 270, 480))

    roi = ROIBox(x=0, y=0, width=480, height=270)
    cfg = IngestConfig(scan_fps=2.0, page_flip_settle_sec=0.5)
    det = StreamKeyframeDetector(roi_scan=roi, mode=MotionMode.AUTO, config=cfg)

    p1 = _make_slide_frame(1)
    p2 = _make_slide_frame(2)
    p2_blur = cv2.GaussianBlur(p2, (7, 7), 2.0)

    cands = []
    # t=0.0: initial
    cands.extend(det.process_frame(0, 0.0, p1))
    # t=0.5, 1.0: static with cursor jitter -> no emission
    p1_cursor = p1.copy()
    cv2.rectangle(p1_cursor, (100, 100), (106, 106), 0, -1)
    cands.extend(det.process_frame(1, 0.5, p1_cursor))
    cands.extend(det.process_frame(2, 1.0, p1))
    assert len(cands) == 1
    assert cands[0].trigger_kind == FrameTriggerKind.INITIAL

    # t=1.5: flip begins (blurry transition frame)
    assert det.process_frame(3, 1.5, p2_blur) == []
    # t=2.0: flip lands on crisp p2 (still moving relative to p2_blur)
    assert det.process_frame(4, 2.0, p2) == []
    # t=2.5: settled for 0.5s since last_moving_ts=2.0 -> emits sharpest (frame 4 or 5)
    emitted = det.process_frame(5, 2.5, p2)
    assert len(emitted) == 1
    assert emitted[0].trigger_kind == FrameTriggerKind.PAGE_FLIP
    assert emitted[0].sharpness >= compute_sharpness(p2_blur)
    assert det.detected_mode == MotionMode.PAGE_FLIP
    assert det.flush() == []


def test_stream_detector_scroll_backtrack_checkpoint_and_memory_bound() -> None:
    canvas = _make_document_canvas(height=1600, width=480)
    roi = ROIBox(x=0, y=0, width=480, height=270)
    cfg = IngestConfig(scan_fps=2.0, scroll_stride_ratio=0.70, scroll_sharpness_window_sec=0.5)
    det = StreamKeyframeDetector(roi_scan=roi, mode=MotionMode.AUTO, config=cfg)

    emitted: list = []
    # Scroll down steadily from y=0 to y=600 (step=20px per 0.5s frame => 31 frames)
    idx = 0
    for step in range(31):
        y = step * 20
        frame = canvas[y : y + 270, :]
        emitted.extend(det.process_frame(idx, idx * 0.5, frame))
        idx += 1

    assert len(det._buffer) <= 32
    assert det.detected_mode == MotionMode.SCROLL
    stride_triggers = [c for c in emitted if c.trigger_kind == FrameTriggerKind.SCROLL_STRIDE]
    assert len(stride_triggers) >= 2
    assert all(c.scroll_dy_from_prev > 0 for c in stride_triggers)

    # Backtrack UP by 160px then back DOWN only to y=560 (< max_covered_y=600): must NOT emit!
    count_before_backtrack = len(emitted)
    for y in [560, 520, 480, 440, 480, 520, 560]:
        frame = canvas[y : y + 270, :]
        emitted.extend(det.process_frame(idx, idx * 0.5, frame))
        idx += 1
    assert len(emitted) == count_before_backtrack

    # Segment checkpoint & resume with 5s warmup overlap
    seg_boundary_ts = idx * 0.5
    ckpt = det.export_checkpoint(segment_index=0)
    resumed = StreamKeyframeDetector(
        roi_scan=roi,
        mode=MotionMode.AUTO,
        config=cfg,
        checkpoint=ckpt,
        min_emit_timestamp_sec=seg_boundary_ts,
    )

    # Replay 6 overlap frames (< seg_boundary_ts): must emit nothing
    overlap_start_idx = idx - 6
    for k in range(6):
        o_idx = overlap_start_idx + k
        assert resumed.process_frame(o_idx, o_idx * 0.5, canvas[560 : 560 + 270, :]) == []

    # Continue scrolling down 120px (< full 189px stride) and flush at EOF -> FINAL trigger
    resumed_emitted = []
    for extra in range(1, 7):
        y = 560 + extra * 20
        resumed_emitted.extend(
            resumed.process_frame(idx, idx * 0.5, canvas[y : y + 270, :])
        )
        idx += 1
    resumed_emitted.extend(resumed.flush())
    assert any(
        c.trigger_kind in {FrameTriggerKind.SCROLL_STRIDE, FrameTriggerKind.FINAL}
        for c in resumed_emitted
    )
    # Second flush is idempotent
    assert resumed.flush() == []


def test_stitcher_healing_dedup_arbiter_headings_mermaid_and_figures(tmp_path: Path) -> None:
    # Create a source keyframe PNG on disk for figure cropping
    kf_path = tmp_path / "kf_00001.png"
    img = Image.new("RGB", (400, 300), color=(255, 255, 255))
    img.save(kf_path, format="PNG")
    keyframes = {
        "kf_00001": KeyframeRecord(
            frame_id="kf_00001",
            seq_index=0,
            timestamp_sec=0.0,
            trigger_kind=FrameTriggerKind.INITIAL,
            image_path=str(kf_path),
            width=400,
            height=300,
        )
    }

    # Batch 0 -> Batch 1: Level 1 split paragraph + repeated heading dedup
    b0 = BatchRecognitionResult(
        batch_id="batch_0",
        batch_index=0,
        frame_ids=["kf_00001"],
        blocks=[
            DocumentBlock(block_type=BlockType.HEADING, heading_level=1, text="1. Overview"),
            DocumentBlock(block_type=BlockType.HEADING, heading_level=4, text="1.1 Deep Dive"),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Streaming extraction keeps memory constant across long",
                truncated_bottom=True,
                provenance=ProvenanceRef(
                    frame_ids=["kf_00001"], timestamp_start=0.0, timestamp_end=1.0
                ),
            ),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="batch_1",
        batch_index=1,
        frame_ids=["kf_00002"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="memory constant across long recordings without loading all frames.",
                truncated_top=True,
                continued_from_prev=True,
                provenance=ProvenanceRef(
                    frame_ids=["kf_00002"], timestamp_start=1.5, timestamp_end=2.0
                ),
            ),
            DocumentBlock(
                block_type=BlockType.TABLE,
                table_headers=["Metric", "Target"],
                table_rows=[["Memory", "< 80 MB"]],
                truncated_bottom=True,
            ),
        ],
    )
    # Batch 1 -> Batch 2: Level 1 split table (with duplicated header row + overlapping row)
    b2 = BatchRecognitionResult(
        batch_id="batch_2",
        batch_index=2,
        frame_ids=["kf_00003"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.TABLE,
                table_headers=["Metric", "Target"],
                table_rows=[
                    ["Metric", "Target"],  # repeated header inside rows
                    ["Memory", "< 80 MB"],  # overlapping row
                    ["Recall", ">= 98%"],   # new row
                ],
                truncated_top=True,
                continued_from_prev=True,
            ),
            DocumentBlock(
                block_type=BlockType.CODE,
                code_language="python",
                text="def scan():\n    step = 1",
                truncated_bottom=True,
            ),
        ],
    )
    # Batch 2 -> Batch 3: Level 1 split code block + truncated boundary block for Level 2
    b3 = BatchRecognitionResult(
        batch_id="batch_3",
        batch_index=3,
        frame_ids=["kf_00004"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.CODE,
                code_language="python",
                text="    step = 1\n    return step",
                truncated_top=True,
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Final architecture summary paragraph that is",
                truncated_bottom=True,
            ),
        ],
    )
    # Batch 3 -> Batch 4: Level 2 upgrades truncated boundary paragraph to fuller version
    b4 = BatchRecognitionResult(
        batch_id="batch_4",
        batch_index=4,
        frame_ids=["kf_00005"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Final architecture summary paragraph that is completely visible here.",
                truncated_bottom=False,
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Gray zone candidate alpha one two three four five six seven.",
            ),
        ],
    )
    # Batch 4 -> Batch 5: Gray zone (~0.65 similarity) invokes Level 3 arbiter
    b5 = BatchRecognitionResult(
        batch_id="batch_5",
        batch_index=5,
        frame_ids=["kf_00006"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Gray zone candidate beta eight nine ten eleven twelve.",
            ),
            DocumentBlock(
                block_type=BlockType.FIGURE,
                figure_type=FigureType.FLOWCHART,
                figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.9, y2=0.8),
                figure_frame_id=None,  # tests fallback to provenance.frame_ids[0]
                mermaid_code="flowchart TD\n    A[Start] --> B[End]",
                provenance=ProvenanceRef(
                    frame_ids=["kf_00001"], timestamp_start=0.0, timestamp_end=0.5
                ),
            ),
            DocumentBlock(
                block_type=BlockType.FIGURE,
                figure_type=FigureType.DIAGRAM,
                figure_bbox=NormBBox(x1=0.2, y1=0.2, x2=0.6, y2=0.6),
                figure_frame_id="kf_00001",
                mermaid_code="flowchart TD\n    A[Broken --> B",  # invalid unclosed '['
            ),
        ],
    )

    arbiter_calls = 0

    def mock_arbiter(
        left_tail: list[DocumentBlock], right_head: list[DocumentBlock]
    ) -> tuple[list[DocumentBlock], str]:
        nonlocal arbiter_calls
        arbiter_calls += 1
        # Merge seam keeping left_tail + right_head[1:] (dropping gray-zone duplicate)
        return ([*left_tail, *right_head[1:]], "Dropped gray-zone variant")

    assets_dir = tmp_path / "assets"
    stitcher = DocumentStitcher(
        config=StitchingConfig(dedup_high_threshold=0.85, dedup_low_threshold=0.55),
        arbiter_fn=mock_arbiter,
    )
    doc, decisions = stitcher.stitch(
        [b5, b2, b0, b4, b1, b3],  # deliberately unsorted to verify sorting by batch_index
        job_id="job_test",
        source_video="demo.mp4",
        detected_mode=MotionMode.SCROLL,
        keyframes_by_id=keyframes,
        assets_dir=assets_dir,
        diagram_mode=DiagramMode.CROP,  # cropping must still run regardless of diagram_mode
    )

    assert doc.title == "1. Overview"
    assert doc.healed_boundaries == 3
    assert doc.llm_arbitrated_boundaries == 1
    assert arbiter_calls == 1

    kinds = [d.kind for d in decisions]
    assert StitchDecisionKind.HEALED_SPLIT in kinds
    assert StitchDecisionKind.FUZZY_DEDUP in kinds or StitchDecisionKind.EXACT_DEDUP in kinds
    assert StitchDecisionKind.LLM_ARBITRATED in kinds

    # Verify sequential IDs & heading hierarchy (H1 -> H4 normalized to H1 -> H2)
    expected_ids = [f"blk_{i:05d}" for i in range(1, len(doc.blocks) + 1)]
    assert [b.block_id for b in doc.blocks] == expected_ids
    headings = [b for b in doc.blocks if b.block_type == BlockType.HEADING]
    assert [h.heading_level for h in headings] == [1, 2]

    # Verify healed paragraph, table, code, and upgraded full boundary paragraph
    paras = [b for b in doc.blocks if b.block_type == BlockType.PARAGRAPH]
    assert paras[0].text == (
        "Streaming extraction keeps memory constant across long "
        "recordings without loading all frames."
    )
    assert "completely visible here." in paras[1].text

    tables = [b for b in doc.blocks if b.block_type == BlockType.TABLE]
    assert len(tables) == 1
    assert tables[0].table_rows == [["Memory", "< 80 MB"], ["Recall", ">= 98%"]]

    codes = [b for b in doc.blocks if b.block_type == BlockType.CODE]
    assert len(codes) == 1
    assert codes[0].text == "def scan():\n    step = 1\n    return step"

    # Verify figures cropped & Mermaid validated
    figs = [b for b in doc.blocks if b.block_type == BlockType.FIGURE]
    assert len(figs) == 2
    assert figs[0].figure_asset_path == "assets/fig_001.png"
    assert figs[1].figure_asset_path == "assets/fig_002.png"
    assert (assets_dir / "fig_001.png").exists()
    assert (assets_dir / "fig_002.png").exists()
    assert figs[0].mermaid_code is not None
    assert figs[1].mermaid_code is None
    assert any("mermaid_code" in w for w in doc.warnings)


def test_mermaid_validator_and_arbiter_failure_fallback() -> None:
    assert validate_mermaid_syntax("sequenceDiagram\n    Alice->>Bob: Hello")[0] is True
    assert validate_mermaid_syntax("not_a_diagram\n    a --> b")[0] is False
    assert validate_mermaid_syntax('flowchart TD\n    A["unclosed]')[0] is False
    assert validate_mermaid_syntax("```mermaid\nflowchart TD\n    A --> B\n```")[0] is False

    def failing_arbiter(
        left: list[DocumentBlock], right: list[DocumentBlock]
    ) -> tuple[list[DocumentBlock], str]:
        raise RuntimeError("API timeout")

    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Alpha beta gamma delta epsilon zeta eta theta.",
            )
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Alpha beta gamma delta kappa lambda mu nu.",
            )
        ],
    )
    stitcher = DocumentStitcher(arbiter_fn=failing_arbiter)
    doc, _ = stitcher.stitch([b0, b1], job_id="j1", source_video="v.mp4")
    # Conservative fallback preserves both blocks instead of crashing or dropping content
    assert len(doc.blocks) == 2
    assert any("LLM arbiter failed" in w for w in doc.warnings)


def test_estimate_vertical_scroll_disambiguates_large_wrap_around_shifts() -> None:
    canvas = _make_document_canvas(height=1200, width=480)
    h = 270
    prev = canvas[0:h, :]

    # >50% viewport scroll down (0.55H = 148px, 0.62H = 167px) would wrap to negative in raw FFT
    for shift in (148, 167):
        curr = canvas[shift : shift + h, :]
        dx, dy, _ = estimate_vertical_scroll(prev, curr)
        assert abs(dx) < 2.0
        assert dy > 0.0
        assert dy == pytest.approx(float(shift), abs=2.5)

    # >50% viewport scroll up (-0.58H = -157px) must also preserve negative sign without wrap-around
    curr_shifted = canvas[157 : 157 + h, :]
    _, dy_up, _ = estimate_vertical_scroll(curr_shifted, prev)
    assert dy_up < 0.0
    assert dy_up == pytest.approx(-157.0, abs=2.5)


def test_healer_rejects_mismatched_table_headers_and_column_counts() -> None:
    # Mismatched headers must never merge even when both sides are truncated
    left_hdr = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=["Metric", "Value"],
        table_rows=[["Latency", "12 ms"]],
        truncated_bottom=True,
    )
    right_hdr = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=["Host", "Region"],
        table_rows=[["node-a", "eu-west"]],
        truncated_top=True,
        continued_from_prev=True,
    )
    doc, decisions = DocumentStitcher(StitchingConfig(enable_llm_arbiter=False)).stitch(
        [
            BatchRecognitionResult(batch_id="b0", batch_index=0, blocks=[left_hdr]),
            BatchRecognitionResult(batch_id="b1", batch_index=1, blocks=[right_hdr]),
        ],
        job_id="j_tbl_hdr",
        source_video="v.mp4",
    )
    assert doc.healed_boundaries == 0
    assert len(doc.blocks) == 2
    assert decisions[0].kind == StitchDecisionKind.NO_OVERLAP

    # Absent headers with incompatible column counts must also stay separate
    left_cols = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=[],
        table_rows=[["Latency", "12 ms"]],
        truncated_bottom=True,
    )
    right_cols = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=[],
        table_rows=[["node-a", "eu-west", "healthy"]],
        truncated_top=True,
        continued_from_prev=True,
    )
    doc_cols, decisions_cols = DocumentStitcher(
        StitchingConfig(enable_llm_arbiter=False)
    ).stitch(
        [
            BatchRecognitionResult(batch_id="b0", batch_index=0, blocks=[left_cols]),
            BatchRecognitionResult(batch_id="b1", batch_index=1, blocks=[right_cols]),
        ],
        job_id="j_tbl_cols",
        source_video="v.mp4",
    )
    assert doc_cols.healed_boundaries == 0
    assert len(doc_cols.blocks) == 2
    assert decisions_cols[0].kind == StitchDecisionKind.NO_OVERLAP


def test_aligner_preserves_templated_numbered_blocks_while_deduping_ocr_typos() -> None:
    arbiter_calls: list[int] = []

    def fail_if_called(
        left: list[DocumentBlock], right: list[DocumentBlock]
    ) -> tuple[list[DocumentBlock], str]:
        arbiter_calls.append(1)
        return ([*left, *right], "unexpected")

    stitcher = DocumentStitcher(
        StitchingConfig(enable_llm_arbiter=True),
        arbiter_fn=fail_if_called,
    )

    # Distinct templated steps/records must neither deduplicate nor trigger gray-zone arbiter
    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="Step 1: Deploy node-a"),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="Step 2: Deploy node-b"),
        ],
    )
    doc, decisions = stitcher.stitch([b0, b1], job_id="j_steps", source_video="v.mp4")
    assert len(doc.blocks) == 2
    assert [b.text for b in doc.blocks] == ["Step 1: Deploy node-a", "Step 2: Deploy node-b"]
    assert decisions[0].kind == StitchDecisionKind.NO_OVERLAP
    assert arbiter_calls == []

    # Genuine OCR-typo duplicate whose numeric tokens agree must still deduplicate
    b_ocr0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Latency is 12ms and memory is 340MB across 4 workers.",
            )
        ],
    )
    b_ocr1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="Latency is 12ms and rnemory is 340MB across 4 workers.",
            )
        ],
    )
    doc_ocr, decisions_ocr = stitcher.stitch(
        [b_ocr0, b_ocr1], job_id="j_ocr", source_video="v.mp4"
    )
    assert len(doc_ocr.blocks) == 1
    assert doc_ocr.deduplicated_blocks == 1
    assert decisions_ocr[0].kind == StitchDecisionKind.FUZZY_DEDUP


def test_micro_jitter_suppressed_without_blocking_real_content_change() -> None:
    canvas = _make_document_canvas(height=400, width=520)
    base = canvas[40:310, 20:500].copy()  # 270x480
    # 3px horizontal + 1px vertical camera micro-shake of the exact same page
    shaken = canvas[41:311, 23:503].copy()

    roi = ROIBox(x=0, y=0, width=480, height=270)
    detector = StreamKeyframeDetector(
        roi_scan=roi,
        mode=MotionMode.AUTO,
        config=IngestConfig(scan_fps=2.0, page_flip_settle_sec=0.5),
    )
    emitted: list = []
    emitted.extend(detector.process_frame(0, 0.0, base))
    for i in range(1, 6):
        emitted.extend(detector.process_frame(i, i * 0.5, shaken))
    assert len(emitted) == 1
    assert emitted[0].trigger_kind == FrameTriggerKind.INITIAL

    # A genuine in-place content addition (e.g. a new bullet band) must trigger during process_frame
    edited = base.copy()
    edited[180:230, 40:440] = 30
    for i in range(6, 10):
        emitted.extend(detector.process_frame(i, i * 0.5, edited))
    assert len(emitted) == 2
    assert emitted[1].trigger_kind == FrameTriggerKind.PAGE_FLIP
    assert detector.flush() == []

    # Thin 1px cv2.putText bullet additions (with and without 1px shake) must ALSO
    # trigger during process_frame (before flush), never erased by morphological opening.
    for dx, dy in ((0, 0), (1, 1)):
        slide = np.full((270, 480), 248, dtype=np.uint8)
        cv2.putText(slide, "Slide Heading", (30, 45), cv2.FONT_HERSHEY_SIMPLEX, 0.8, 20, 2)
        cv2.rectangle(slide, (30, 70), (420, 110), 40, -1)

        updated_slide = slide.copy()
        cv2.putText(
            updated_slide,
            "- Thin bullet line one",
            (35, 165),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            25,
            1,
        )
        cv2.putText(
            updated_slide,
            "- Thin bullet line two",
            (35, 195),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            25,
            1,
        )
        if dx or dy:
            updated_slide = cv2.warpAffine(
                updated_slide,
                np.float32([[1, 0, dx], [0, 1, dy]]),
                (480, 270),
                borderValue=248,
            )

        thin_det = StreamKeyframeDetector(
            roi_scan=roi,
            mode=MotionMode.AUTO,
            config=IngestConfig(scan_fps=2.0, page_flip_settle_sec=0.5),
        )
        thin_emitted: list = []
        for idx in range(3):
            thin_emitted.extend(thin_det.process_frame(idx, idx * 0.5, slide))
        for idx in range(3, 8):
            thin_emitted.extend(thin_det.process_frame(idx, idx * 0.5, updated_slide))
        assert len(thin_emitted) == 2, f"thin text capture failed for shake=({dx},{dy})"
        assert thin_emitted[1].trigger_kind == FrameTriggerKind.PAGE_FLIP
        assert thin_det.flush() == []

    # Micro-jitter guard must remain active even in MotionMode.PAGE_FLIP (with flicker).
    pf_det = StreamKeyframeDetector(
        roi_scan=roi,
        mode=MotionMode.PAGE_FLIP,
        config=IngestConfig(scan_fps=2.0, page_flip_settle_sec=0.5),
    )
    pf_emitted = list(pf_det.process_frame(0, 0.0, base))
    for idx, (dx, dy, flk) in enumerate([(4, -3, 7), (-5, 4, -8), (3, 5, 6)], start=1):
        jitter = cv2.warpAffine(
            base, np.float32([[1, 0, dx], [0, 1, dy]]), (480, 270), borderValue=248
        )
        jitter = np.clip(jitter.astype(np.int16) + flk, 0, 255).astype(np.uint8)
        pf_emitted.extend(pf_det.process_frame(idx, idx * 0.5, jitter))
    assert len(pf_emitted) == 1
    assert pf_det.flush() == []


def test_large_moving_cursor_suppressed_while_thin_single_line_captured() -> None:
    roi = ROIBox(x=0, y=0, width=480, height=270)
    slide = np.full((270, 480), 248, dtype=np.uint8)
    cv2.putText(slide, "Architecture Slide", (30, 48), cv2.FONT_HERSHEY_SIMPLEX, 0.8, 20, 2)
    cv2.rectangle(slide, (30, 72), (420, 114), 45, -1)
    cv2.putText(slide, "Existing item one", (35, 145), cv2.FONT_HERSHEY_SIMPLEX, 0.55, 30, 1)

    # 1. Large 20x20 moving cursor (both solid square and arrow polygon) with 0px and 1-2px shake
    # must NEVER produce false keyframe captures.
    cursor_positions = [(80, 160), (260, 190), (140, 210), (350, 150)]
    for jitter_steps in (
        [(0, 0), (0, 0), (0, 0), (0, 0)],
        [(0, 0), (1, 1), (-2, 1), (1, -1)],
    ):
        for arrow_mode in (False, True):
            det = StreamKeyframeDetector(
                roi_scan=roi,
                mode=MotionMode.AUTO,
                config=IngestConfig(scan_fps=2.0, page_flip_settle_sec=0.5),
            )
            emitted: list = []
            for idx, ((cx, cy), (dx, dy)) in enumerate(
                zip(cursor_positions, jitter_steps, strict=True)
            ):
                frame = slide.copy()
                if arrow_mode:
                    pts = np.array(
                        [
                            [cx, cy],
                            [cx, cy + 20],
                            [cx + 6, cy + 15],
                            [cx + 11, cy + 20],
                            [cx + 15, cy + 18],
                            [cx + 10, cy + 12],
                            [cx + 18, cy + 12],
                        ],
                        dtype=np.int32,
                    )
                    cv2.fillPoly(frame, [pts], 15)
                else:
                    cv2.rectangle(frame, (cx, cy), (cx + 19, cy + 19), 15, -1)
                if dx or dy:
                    frame = cv2.warpAffine(
                        frame,
                        np.float32([[1, 0, dx], [0, 1, dy]]),
                        (480, 270),
                        borderValue=248,
                    )
                emitted.extend(det.process_frame(idx, idx * 0.5, frame))
            assert len(emitted) == 1, (
                f"20x20 cursor triggered false keyframe (arrow={arrow_mode}, jitter={jitter_steps})"
            )
            assert emitted[0].trigger_kind == FrameTriggerKind.INITIAL
            assert det.flush() == []

    # 2. Thin 1px single-line text update with 0px and 1px shake MUST still be captured promptly.
    for dx, dy in ((0, 0), (1, 1)):
        updated = slide.copy()
        cv2.putText(
            updated,
            "- Thin single bullet added",
            (35, 195),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            25,
            1,
        )
        if dx or dy:
            updated = cv2.warpAffine(
                updated,
                np.float32([[1, 0, dx], [0, 1, dy]]),
                (480, 270),
                borderValue=248,
            )
        det = StreamKeyframeDetector(
            roi_scan=roi,
            mode=MotionMode.AUTO,
            config=IngestConfig(scan_fps=2.0, page_flip_settle_sec=0.5),
        )
        emitted = []
        for idx in range(3):
            emitted.extend(det.process_frame(idx, idx * 0.5, slide))
        for idx in range(3, 7):
            emitted.extend(det.process_frame(idx, idx * 0.5, updated))
        assert len(emitted) == 2, f"thin single-line update missed for shake=({dx},{dy})"
        assert emitted[1].trigger_kind == FrameTriggerKind.PAGE_FLIP
        assert det.flush() == []


def test_benchmark_runner_rss_validation_and_scenarios(tmp_path: Path) -> None:
    from video_scribe.benchmark import (
        BENCHMARK_SCENARIOS,
        measure_peak_rss_mb,
        run_synthetic_benchmarks,
    )

    peak_mb = measure_peak_rss_mb()
    assert isinstance(peak_mb, float)
    assert peak_mb > 0.0

    with pytest.raises(ValueError) as exc_info:
        run_synthetic_benchmarks(tmp_path / "invalid", scenarios=["does_not_exist"])
    for name in BENCHMARK_SCENARIOS:
        assert name in str(exc_info.value)

    results = run_synthetic_benchmarks(
        tmp_path / "bench",
        scenarios=["page_flip_cursor", "scroll_backtrack", "segmented_resume_long"],
    )
    assert [m.scenario_name for m in results] == [
        "page_flip_cursor",
        "scroll_backtrack",
        "segmented_resume_long",
    ]
    for metric in results:
        assert metric.passed is True, metric
        assert metric.keyframe_count > 0
        assert metric.expected_section_coverage >= 0.95
        assert metric.text_recall >= 0.90
        assert metric.duplication_rate <= 0.05
        assert metric.heading_accuracy >= 0.90
        assert metric.table_fidelity >= 0.95
        assert metric.code_fidelity >= 0.95
        assert metric.latex_fidelity >= 0.95
        assert metric.peak_rss_mb > 0.0
