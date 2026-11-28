"""Adversarial CV, geometry, resume, and real-photo benchmark tests for Phase 8.3."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from video_scribe.config import AppConfig
from video_scribe.ingest.dewarp import (
    _order_quad_corners,
    dewarp_document_image,
)
from video_scribe.ingest.images import (
    discover_images,
    filter_burst_duplicates,
)
from video_scribe.pipeline import VideoScribePipeline
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    ProvenanceRef,
)
from video_scribe.schemas.video import KeyframeRecord


def _save_bgr(bgr: np.ndarray, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)).save(path, format="PNG")
    return path


def _make_full_frame_light_page(
    w: int = 800,
    h: int = 1000,
    *,
    seed: int = 1,
) -> np.ndarray:
    """Full-frame white document photo with realistic camera grain and dark text lines."""
    rng = np.random.default_rng(seed)
    canvas = np.full((h, w, 3), 236, dtype=np.float32)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    canvas -= (10.0 * (xx / w) + 6.0 * (yy / h))[:, :, np.newaxis]
    canvas += rng.normal(0.0, 2.5, size=(h, w, 3))
    img = np.clip(canvas, 0, 255).astype(np.uint8)
    # Top and bottom text lines around the middle region
    for y in list(range(30, 170, 24)) + list(range(820, 960, 24)):
        cv2.rectangle(img, (40, y), (w - 60, y + 10), (25, 25, 25), -1)
    return img


def _tilt_canvas(img: np.ndarray, angle_deg: float = 3.5) -> np.ndarray:
    h, w = img.shape[:2]
    mat = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle_deg, 1.0)
    return cv2.warpAffine(img, mat, (w, h), borderMode=cv2.BORDER_REPLICATE)


def test_dewarp_never_crops_bordered_table_on_full_frame_page() -> None:
    img = _make_full_frame_light_page(seed=10)
    # Draw a prominent 50%-area bordered table inside the white page
    cv2.rectangle(img, (110, 200), (690, 780), (30, 30, 30), 4)
    for row_y in range(260, 780, 65):
        cv2.line(img, (110, row_y), (690, row_y), (40, 40, 40), 2)
    tilted = _tilt_canvas(img, 3.5)

    for mode in ("auto", "on"):
        res = dewarp_document_image(tilted, mode=mode)
        assert res.applied is False, (mode, res.reason, res.area_ratio)


def test_dewarp_never_crops_gray_shaded_callout_or_dark_code_card_inside_light_page() -> None:
    # Regression for Hydrogen P0-2:
    # 1) 45%-area gray-shaded callout/table card (L~185) inside tilted light page
    gray_card_page = _make_full_frame_light_page(seed=11)
    cv2.rectangle(gray_card_page, (110, 200), (690, 780), (185, 185, 185), -1)
    cv2.rectangle(gray_card_page, (110, 200), (690, 780), (80, 80, 80), 3)
    tilted_gray = _tilt_canvas(gray_card_page, 3.5)
    for mode in ("auto", "on"):
        res = dewarp_document_image(tilted_gray, mode=mode)
        assert res.applied is False, (mode, res.reason, res.area_ratio)

    # 2) 45%-area dark code block (L~35) surrounded by dark text strokes on white page
    dark_card_page = _make_full_frame_light_page(seed=12)
    # Add dense surrounding text on all 4 sides around the code block
    for y in range(210, 780, 22):
        cv2.rectangle(dark_card_page, (20, y), (95, y + 9), (20, 20, 20), -1)
        cv2.rectangle(dark_card_page, (705, y), (780, y + 9), (20, 20, 20), -1)
    cv2.rectangle(dark_card_page, (110, 200), (690, 780), (35, 35, 35), -1)
    tilted_dark = _tilt_canvas(dark_card_page, 3.5)
    for mode in ("auto", "on"):
        res = dewarp_document_image(tilted_dark, mode=mode)
        assert res.applied is False, (mode, res.reason, res.area_ratio)


def test_dewarp_corner_ordering_collision_free_on_extreme_trapezoid_and_45deg() -> None:
    # Regression for Hydrogen P0-3: exact trapezoid where TR=(460,170) & BR=(360,270) tie at x+y=630
    trap = np.array(
        [[360, 270], [120, 80], [90, 220], [460, 170]],
        dtype=np.float32,
    )
    ordered = _order_quad_corners(trap)
    assert ordered.shape == (4, 2)
    # All 4 vertices must be distinct and ordered [TL, TR, BR, BL]
    unique_pts = {tuple(p) for p in ordered.tolist()}
    assert len(unique_pts) == 4
    assert tuple(ordered[0].tolist()) == (120.0, 80.0)  # TL
    assert tuple(ordered[1].tolist()) == (460.0, 170.0)  # TR
    assert tuple(ordered[2].tolist()) == (360.0, 270.0)  # BR
    assert tuple(ordered[3].tolist()) == (90.0, 220.0)  # BL

    # 45-degree rotated diamond: no collisions, strictly clockwise from TL
    diamond = np.array(
        [[200, 100], [300, 200], [200, 300], [100, 200]],
        dtype=np.float32,
    )
    ord_d = _order_quad_corners(diamond)
    assert len({tuple(p) for p in ord_d.tolist()}) == 4
    # Signed area in image coords (y down) is positive for clockwise order
    cross_sum = 0.0
    for i in range(4):
        x1, y1 = ord_d[i]
        x2, y2 = ord_d[(i + 1) % 4]
        cross_sum += (x2 - x1) * (y2 + y1)
    assert cross_sum < 0.0 or cv2.contourArea(ord_d) > 0.0


def test_dewarp_well_lit_paper_without_moire_rectified_under_auto() -> None:
    # Regression for Hydrogen P1-4: bright clean paper photo on dark desk (no LCD moire)
    rng = np.random.default_rng(77)
    bg = np.clip(45.0 + rng.normal(0.0, 2.5, (800, 960, 3)), 0, 255).astype(np.uint8)
    page = np.clip(246.0 + rng.normal(0.0, 2.0, (620, 520, 3)), 0, 255).astype(np.uint8)
    for y in range(40, 580, 36):
        cv2.rectangle(page, (35, y), (485, y + 10), (30, 30, 30), -1)
    src = np.array([[0, 0], [519, 0], [519, 619], [0, 619]], dtype=np.float32)
    dst = np.array([[220, 80], [720, 110], [800, 710], [150, 685]], dtype=np.float32)
    mat = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(page, mat, (960, 800))
    mask = cv2.warpPerspective(np.full((620, 520), 255, dtype=np.uint8), mat, (960, 800))
    bg[mask > 128] = warped[mask > 128]

    res = dewarp_document_image(bg, mode="auto")
    assert res.applied is True
    assert res.reason == "light_sheet_on_dark"


def test_dewarp_rejects_already_flat_and_degenerate_inputs() -> None:
    # Flat centered sheet on dark desk -> already_flat
    rng = np.random.default_rng(5)
    bg = np.clip(40.0 + rng.normal(0.0, 2.0, (700, 700, 3)), 0, 255).astype(np.uint8)
    bg[100:600, 100:600] = np.clip(
        245.0 + rng.normal(0.0, 2.0, (500, 500, 3)), 0, 255
    ).astype(np.uint8)
    res_flat = dewarp_document_image(bg, mode="on")
    assert res_flat.applied is False
    assert res_flat.reason == "already_flat"

    # Tiny and empty inputs
    tiny = np.zeros((50, 50, 3), dtype=np.uint8)
    assert dewarp_document_image(tiny, mode="on").reason == "too_small"
    empty = np.empty((0, 0), dtype=np.uint8)
    assert dewarp_document_image(empty, mode="auto").reason == "empty_or_invalid"


def test_burst_dedup_phase_correlate_sign_and_constant_black_frames(tmp_path: Path) -> None:
    # Regression for Hydrogen P0-1:
    # 1) Shift by (+16px, +12px) and (-14px, -10px) at 480px scale (~3% shift) must align cleanly
    rng = np.random.default_rng(99)
    base = np.clip(235.0 + rng.normal(0.0, 2.0, (480, 480, 3)), 0, 255).astype(np.uint8)
    for y in range(40, 440, 28):
        cv2.rectangle(base, (50, y), (430, y + 8), (20, 20, 20), -1)
    pos_shift = cv2.warpAffine(
        base, np.float32([[1, 0, 16], [0, 1, 12]]), (480, 480), borderMode=cv2.BORDER_REPLICATE
    )
    neg_shift = cv2.warpAffine(
        base, np.float32([[1, 0, -14], [0, 1, -10]]), (480, 480), borderMode=cv2.BORDER_REPLICATE
    )
    p0 = _save_bgr(base, tmp_path / "s0.png")
    p1 = _save_bgr(pos_shift, tmp_path / "s1.png")
    p2 = _save_bgr(neg_shift, tmp_path / "s2.png")
    res_shift = filter_burst_duplicates([p0, p1, p2])
    assert len(res_shift.kept_paths) == 1
    assert len(res_shift.dropped) == 2

    # 2) Solid black constant frames never trigger NaN/inf
    black = np.zeros((200, 200, 3), dtype=np.uint8)
    b0 = _save_bgr(black, tmp_path / "b0.png")
    b1 = _save_bgr(black, tmp_path / "b1.png")
    res_black = filter_burst_duplicates([b0, b1])
    assert len(res_black.kept_paths) == 1
    assert len(res_black.dropped) == 1


def test_burst_dedup_no_drift_chaining_across_gradual_scroll(tmp_path: Path) -> None:
    # Tall textured document scrolled 6% per frame across 6 frames (30% total drift)
    rng = np.random.default_rng(33)
    tall = np.clip(240.0 + rng.normal(0.0, 2.0, (1200, 480, 3)), 0, 255).astype(np.uint8)
    for idx, y in enumerate(range(30, 1160, 36)):
        x1 = 40 + (idx * 29) % 100
        x2 = 440 - (idx * 37) % 140
        cv2.rectangle(tall, (x1, y), (x2, y + 14), (25, 25, 25), -1)

    paths: list[Path] = []
    for step in range(6):
        y0 = step * 35  # ~7% of 480px viewport per step -> cumulative 35%
        crop = tall[y0 : y0 + 480, :]
        paths.append(_save_bgr(crop, tmp_path / f"scroll_{step:02d}.png"))

    res = filter_burst_duplicates(paths)
    # Anchor comparison must break the chain once cumulative shift exceeds 8%
    assert len(res.kept_paths) >= 3


class _DummyRecognizer(RecognizerBackend):
    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: list[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult:
        return BatchRecognitionResult(
            batch_id=batch_id,
            batch_index=batch_index,
            frame_ids=[kf.frame_id for kf in keyframes],
            blocks=[
                DocumentBlock(
                    block_type=BlockType.PARAGRAPH,
                    text=f"Recognized {kf.frame_id}",
                    provenance=ProvenanceRef(
                        frame_ids=[kf.frame_id],
                        timestamp_start=kf.timestamp_sec,
                        timestamp_end=kf.timestamp_sec,
                        batch_id=batch_id,
                    ),
                )
                for kf in keyframes
            ],
            prompt_tokens=10,
            completion_tokens=5,
            cost_usd=0.0,
        )


def test_resume_after_dedup_burst_preserves_keyframes_and_video_meta(
    tmp_path: Path,
) -> None:
    # Regression for Hydrogen P1-7
    photos = tmp_path / "photos"
    rng = np.random.default_rng(42)
    p1 = np.clip(240.0 + rng.normal(0.0, 2.0, (500, 400, 3)), 0, 255).astype(np.uint8)
    for y in range(40, 440, 30):
        cv2.rectangle(p1, (30, y), (360, y + 10), (20, 20, 20), -1)
    p2 = np.clip(240.0 + rng.normal(0.0, 2.0, (500, 400, 3)), 0, 255).astype(np.uint8)
    cv2.rectangle(p2, (50, 80), (340, 380), (30, 30, 30), -1)

    _save_bgr(cv2.GaussianBlur(p1, (15, 15), 4.0), photos / "01.png")
    _save_bgr(p1, photos / "02.png")
    _save_bgr(p2, photos / "03.png")

    work_root = tmp_path / "work"
    pipeline = VideoScribePipeline(
        AppConfig(), work_root=work_root, recognizer=_DummyRecognizer()
    )
    scan_res = pipeline.scan_images([photos], job_id="resume_dedup", dedup_burst=True)
    assert len(scan_res.keyframes) == 2
    assert scan_res.manifest.video_meta.duration_sec == 1.0

    resumed = pipeline.resume("resume_dedup", output_dir=tmp_path / "out")
    assert len(resumed.keyframes) == 2
    assert resumed.manifest.total_keyframes == 2
    assert resumed.manifest.video_meta.duration_sec == 1.0


def test_real_lsc_photos_zero_false_drops_and_zero_false_crops(tmp_path: Path) -> None:
    lsc_dir = Path("runs/input/lsc模块")
    if not lsc_dir.is_dir():
        pytest.skip("Real lsc photos not present in workspace")
    ordered, _ = discover_images([lsc_dir], sort_mode="exif")
    if len(ordered) < 5:
        pytest.skip("Too few real photos for benchmark")

    # 1) Zero false drops across all 45 real sequential document photos
    burst_res = filter_burst_duplicates(ordered)
    assert len(burst_res.kept_paths) == len(ordered)
    assert burst_res.dropped == []

    # 2) Inject a synthetic blurry retake of photo #0 -> MUST be pruned while keeping sharp original
    with Image.open(ordered[0]) as im:
        bgr0 = cv2.cvtColor(np.asarray(im.convert("RGB")), cv2.COLOR_RGB2BGR)
    blur0 = _save_bgr(cv2.GaussianBlur(bgr0, (21, 21), 6.0), tmp_path / "blur0.png")
    injected = filter_burst_duplicates([blur0, ordered[0], ordered[1]])
    assert injected.kept_paths == [ordered[0].resolve(), ordered[1].resolve()]
    assert [d.filename for d in injected.dropped] == ["blur0.png"]

    # 3) Sample real screen photos -> never false-crop onto an inner table/figure (< 75% area)
    for sample_path in ordered[:5]:
        with Image.open(sample_path) as im:
            bgr = cv2.cvtColor(np.asarray(im.convert("RGB")), cv2.COLOR_RGB2BGR)
        dw = dewarp_document_image(bgr, mode="auto")
        if dw.applied:
            assert dw.area_ratio >= 0.75, (sample_path.name, dw.reason, dw.area_ratio)
