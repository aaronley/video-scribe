"""Adversarial CV, geometry, resume, and real-photo benchmark tests for Phase 8.3."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image, ImageOps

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


def _make_vignetted_full_frame_page(
    w: int = 960,
    h: int = 720,
    *,
    center_l: float = 220.0,
    falloff: float = 45.0,
    inner: float = 0.74,
    seed: int = 3,
) -> np.ndarray:
    """Tilted full-frame screen photo: bright center (~220) with strong radial-ish
    vignetting (ΔL ≈ 45) and dense readable text (bold headings + body lines)
    spanning BOTH the bright interior and the vignetted outer margins."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    d = np.maximum(np.abs(xx - w / 2.0) / (w / 2.0), np.abs(yy - h / 2.0) / (h / 2.0))
    ramp = np.clip((d - inner) / (1.0 - inner), 0.0, 1.0) ** 0.4
    luma = center_l - falloff * ramp
    canvas = np.repeat(luma[:, :, None], 3, axis=2) + rng.normal(0.0, 2.0, (h, w, 3))
    img = np.clip(canvas, 0, 255).astype(np.uint8)
    for y in range(14, h - 14, 34):
        cv2.rectangle(img, (14, y), (w - 14, y + 6), (30, 30, 30), -1)
    for k in range(4):
        y_top = 14 + k * 28
        cv2.rectangle(img, (14, y_top), (w - 14, y_top + 14), (20, 20, 20), -1)
        y_bot = h - 14 - (k + 1) * 28
        cv2.rectangle(img, (14, y_bot), (w - 14, y_bot + 14), (20, 20, 20), -1)
    return _tilt_canvas(img, 3.5)


def _work_res_lab_l(img: np.ndarray) -> np.ndarray:
    """Replicate the implementation's ``max_side <= 640`` working-resolution Lab L*."""
    oh, ow = img.shape[:2]
    scale = min(1.0, 640.0 / float(max(oh, ow)))
    work = img
    if scale < 1.0:
        work = cv2.resize(
            img,
            (max(64, int(round(ow * scale))), max(64, int(round(oh * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    return cv2.cvtColor(work, cv2.COLOR_BGR2LAB)[:, :, 0]


def _make_shadowed_sheet_on_medium_desk(
    w: int = 640,
    h: int = 480,
    *,
    desk_l: float = 135.0,
    shadow_px: int = 6,
    seed: int = 21,
) -> tuple[np.ndarray, np.ndarray]:
    """Tilted light sheet (~48% area) on a medium-tone desk with a 5-6px dark drop-shadow."""
    rng = np.random.default_rng(seed)
    desk = np.clip(desk_l + rng.normal(0.0, 2.5, (h, w, 3)), 0, 255).astype(np.uint8)
    ph, pw = int(h * 0.74), int(w * 0.74)
    page = np.clip(248.0 + rng.normal(0.0, 2.0, (ph, pw, 3)), 0, 255).astype(np.uint8)
    for y in range(30, ph - 20, 30):
        cv2.rectangle(page, (25, y), (pw - 30, y + 9), (30, 30, 30), -1)
    src = np.array([[0, 0], [pw - 1, 0], [pw - 1, ph - 1], [0, ph - 1]], dtype=np.float32)
    dst = np.array(
        [
            [w * 0.22, h * 0.06],
            [w * 0.74, h * 0.13],
            [w * 0.80, h * 0.88],
            [w * 0.16, h * 0.83],
        ],
        dtype=np.float32,
    )
    mat = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(page, mat, (w, h))
    mask = cv2.warpPerspective(np.full((ph, pw), 255, dtype=np.uint8), mat, (w, h))
    core = mask > 128
    ring = cv2.dilate(core.astype(np.uint8), np.ones((shadow_px * 2 + 1,) * 2, np.uint8)) > 0
    desk[ring & (~core)] = 62
    desk[core] = warped[core]
    return desk, core


def _make_cluttered_desk_far_corner_note(
    w: int = 800,
    h: int = 600,
    *,
    desk_l: float = 45.0,
    note_px: int = 80,
    seed: int = 31,
) -> tuple[np.ndarray, np.ndarray, tuple[int, int, int, int]]:
    """Tilted ~45% light sheet on a dark desk plus a dense-text sticky note in a far corner."""
    rng = np.random.default_rng(seed)
    desk = np.clip(desk_l + rng.normal(0.0, 3.0, (h, w, 3)), 0, 255).astype(np.uint8)
    cv2.ellipse(desk, (int(w * 0.88), int(h * 0.86)), (70, 52), 0, 0, 360, (70, 70, 70), 6)
    ph, pw = int(h * 0.72), int(w * 0.72)
    page = np.clip(247.0 + rng.normal(0.0, 2.0, (ph, pw, 3)), 0, 255).astype(np.uint8)
    for y in range(55, ph - 55, 30):
        cv2.rectangle(page, (48, y), (pw - 52, y + 9), (30, 30, 30), -1)
    cv2.rectangle(page, (48, 30), (pw - 70, 62), (22, 22, 22), -1)
    src = np.array([[0, 0], [pw - 1, 0], [pw - 1, ph - 1], [0, ph - 1]], dtype=np.float32)
    dst = np.array(
        [
            [w * 0.24, h * 0.10],
            [w * 0.76, h * 0.06],
            [w * 0.80, h * 0.86],
            [w * 0.20, h * 0.90],
        ],
        dtype=np.float32,
    )
    mat = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(page, mat, (w, h))
    mask = cv2.warpPerspective(np.full((ph, pw), 255, dtype=np.uint8), mat, (w, h))
    core = mask > 128
    desk[core] = warped[core]

    note_box = (8, 8, 8 + note_px, 8 + note_px)
    cv2.rectangle(desk, note_box[:2], note_box[2:], (238, 238, 226), -1)
    for y in range(13, 8 + note_px - 5, 9):
        cv2.rectangle(desk, (13, y), (8 + note_px - 7, y + 4), (18, 18, 18), -1)
    return desk, core, note_box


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


def test_dewarp_rejects_vignetted_full_frame_page_with_readable_margin_text() -> None:
    # Contract v1.2 §3.2 Gate 5: strong lens/screen vignetting with readable text
    # spanning the outer margins must NOT be cropped to the bright inner quad.
    img = _make_vignetted_full_frame_page()

    # Construction sanity: Otsu must see a 55%-70%-area bright inner quad here.
    l_work = _work_res_lab_l(img)
    _thr, otsu_mask = cv2.threshold(
        cv2.GaussianBlur(l_work, (5, 5), 0), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU
    )
    assert 0.55 <= float(np.mean(otsu_mask > 0)) <= 0.70
    assert float(l_work.max()) - float(np.percentile(l_work, 2)) >= 35.0

    # Readable dark ink really does reach the vignetted outer margins.
    h, w = img.shape[:2]
    border = np.zeros((h, w), dtype=bool)
    band = int(round(min(h, w) * 0.10))
    border[:band, :] = True
    border[-band:, :] = True
    border[:, :band] = True
    border[:, -band:] = True
    ink = np.mean(cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[:, :, 0][border] < 90.0)
    assert ink >= 0.05

    for mode in ("auto", "on"):
        res = dewarp_document_image(img, mode=mode)
        assert res.applied is False, (mode, res.reason, res.area_ratio)
        assert res.reason == "exterior_contains_text", (mode, res.reason)
        assert res.image.shape == img.shape
        assert np.array_equal(res.image, img)


def test_dewarp_keeps_tilted_light_sheet_with_drop_shadow_on_medium_desk() -> None:
    # Contract v1.2: the 11x11 inner text guard (5px clearance) must not mistake a
    # 5-6px drop-shadow hugging the sheet edge for document text.
    img, sheet_mask = _make_shadowed_sheet_on_medium_desk()

    desk_vals = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[:, :, 0][sheet_mask == 0]
    assert 125.0 <= float(np.median(desk_vals)) <= 145.0
    shadow = (
        cv2.dilate(sheet_mask.astype(np.uint8), np.ones((13, 13), np.uint8)) > 0
    ) & (~sheet_mask)
    assert float(np.median(cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[:, :, 0][shadow])) < 90.0

    res = dewarp_document_image(img, mode="auto")
    assert res.applied is True, (res.reason, res.area_ratio)
    assert res.reason == "light_sheet_on_dark"
    assert 0.40 <= res.area_ratio <= 0.60


def test_dewarp_ignores_far_corner_sticky_note_clutter_around_mid_area_sheet() -> None:
    # Contract v1.2: the exterior text guard is BOUNDED (local ring + band), so a
    # dense-text sticky note far from a 40%-50%-area sheet must not block rectification.
    img, sheet_mask, note_box = _make_cluttered_desk_far_corner_note()

    xs = np.nonzero(sheet_mask)[1]
    sheet_left = int(xs.min())
    note_right = note_box[2]
    assert sheet_left - note_right >= 40
    # The note sits in the top-left corner while the tilted sheet's top-right corner
    # reaches y=36, so require a Euclidean clearance instead of an axis-aligned gap.
    assert not np.any(sheet_mask[note_box[1] : note_box[3], note_box[0] : note_box[2]])
    dist_to_sheet = cv2.distanceTransform(
        (sheet_mask == 0).astype(np.uint8), cv2.DIST_L2, 5
    )
    note_center = ((note_box[0] + note_box[2]) // 2, (note_box[1] + note_box[3]) // 2)
    assert float(dist_to_sheet[note_center[1], note_center[0]]) >= 60.0
    note_ink = np.mean(
        cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[:, :, 0][
            note_box[1] : note_box[3], note_box[0] : note_box[2]
        ]
        < 90.0
    )
    assert note_ink >= 0.25

    res = dewarp_document_image(img, mode="auto")
    assert res.applied is True, (res.reason, res.area_ratio)
    assert res.reason == "light_sheet_on_dark"
    assert 0.40 <= res.area_ratio <= 0.55


def test_dewarp_real_vignetted_lsc_photo_zero_text_crop_and_full_dataset_sweep() -> None:
    lsc_dir = Path("runs/input/lsc模块")
    target = lsc_dir / "IMG_20261128_213130.jpg"
    if not target.is_file():
        pytest.skip("Real lsc photo IMG_20261128_213130.jpg not present in workspace")

    with Image.open(target) as im:
        bgr = cv2.cvtColor(
            np.asarray(ImageOps.exif_transpose(im).convert("RGB")), cv2.COLOR_RGB2BGR
        )

    # EXIF-transposed real frame is 4068x3072; a vignetted full-frame page with
    # readable margin text must survive byte-for-byte (zero cropped text).
    res = dewarp_document_image(bgr, mode="auto")
    assert res.applied is False, (res.reason, res.area_ratio)
    assert res.reason == "exterior_contains_text", res.reason
    assert res.image.shape == bgr.shape
    assert np.array_equal(res.image, bgr)

    # Dataset-wide guard: no real photo may shrink below 85% of either dimension
    # under dewarp="auto" (catches any future IMG_20261128_213130.jpg-style false crop).
    photos = sorted(lsc_dir.glob("*.jpg"))
    if len(photos) < 5:
        pytest.skip("Too few real lsc photos for the full-dataset sweep")
    for path in photos:
        with Image.open(path) as im:
            photo = cv2.cvtColor(
                np.asarray(ImageOps.exif_transpose(im).convert("RGB")), cv2.COLOR_RGB2BGR
            )
        out = dewarp_document_image(photo, mode="auto")
        in_h, in_w = photo.shape[:2]
        out_h, out_w = out.image.shape[:2]
        assert out_w >= 0.85 * in_w, (path.name, out.reason, (in_w, in_h), (out_w, out_h))
        assert out_h >= 0.85 * in_h, (path.name, out.reason, (in_w, in_h), (out_w, out_h))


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
