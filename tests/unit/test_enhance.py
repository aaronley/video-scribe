"""Unit tests for Phase 6 Track A screen-photo detection and enhancement."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from video_scribe.ingest.enhance import (
    EnhanceMode,
    EnhanceResult,
    ScreenPhotoAssessment,
    _estimate_skew_angle,
    detect_screen_photo,
    enhance_document_image,
    enhance_pil_image,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SAMPLE_ASSETS_DIR = _REPO_ROOT / "work" / "phase3_sample" / "assets"
_FIG_001 = _SAMPLE_ASSETS_DIR / "fig_001.png"
_FIG_002 = _SAMPLE_ASSETS_DIR / "fig_002.png"


def _make_clean_white_doc(width: int = 800, height: int = 600) -> np.ndarray:
    img = np.full((height, width, 3), 255, dtype=np.uint8)
    # Dark header capsule
    cv2.rectangle(img, (200, 28), (600, 82), (20, 20, 20), -1)
    cv2.putText(img, "CLEAN HEADER", (275, 64), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (255, 255, 255), 2)
    # Light gray card + vivid colored chart bars
    cv2.rectangle(img, (50, 120), (340, 270), (235, 235, 235), -1)
    cv2.rectangle(img, (50, 120), (340, 270), (40, 40, 40), 2)
    cv2.rectangle(img, (380, 130), (460, 270), (225, 75, 35), -1)  # blue bar (BGR)
    cv2.rectangle(img, (485, 150), (565, 270), (45, 185, 65), -1)  # green bar (BGR)
    cv2.rectangle(img, (590, 170), (670, 270), (40, 50, 220), -1)  # red bar (BGR)
    for row in range(8):
        cv2.putText(
            img,
            f"Paragraph line {row}: structured document text 123.45",
            (60, 325 + row * 30),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (25, 25, 25),
            1,
        )
    return img


def _make_clean_dark_ide(width: int = 800, height: int = 600) -> np.ndarray:
    img = np.full((height, width, 3), (36, 30, 28), dtype=np.uint8)
    cv2.rectangle(img, (0, 0), (160, height), (28, 24, 22), -1)
    colors = [(220, 180, 110), (140, 210, 150), (130, 170, 240), (210, 210, 210)]
    for row in range(14):
        cv2.putText(
            img,
            f"def compute_{row}(value: float) -> float: return value * 1.{row}",
            (185, 45 + row * 38),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            colors[row % len(colors)],
            1,
        )
    return img


def _make_synthetic_screen_photo(tilt_deg: float = 1.8) -> np.ndarray:
    clean = np.full((600, 800, 3), 255, dtype=np.uint8)
    # Dark header capsule (solid dark region on left/right of short label for luminance check)
    cv2.rectangle(clean, (180, 28), (620, 84), (14, 14, 14), -1)
    cv2.putText(clean, "TITLE", (355, 65), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (255, 255, 255), 2)
    # Gray card & vivid blue/green bars
    cv2.rectangle(clean, (60, 125), (300, 260), (212, 212, 212), -1)
    cv2.rectangle(clean, (60, 125), (300, 260), (30, 30, 30), 2)
    cv2.rectangle(clean, (350, 125), (440, 260), (235, 70, 25), -1)  # saturated blue
    cv2.rectangle(clean, (470, 125), (560, 260), (40, 195, 60), -1)  # saturated green
    for row in range(8):
        cv2.putText(
            clean,
            f"Captured section {row}: document line alignment check",
            (70, 320 + row * 30),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.62,
            (22, 22, 22),
            2,
        )

    mat = cv2.getRotationMatrix2D((400.0, 300.0), tilt_deg, 1.0)
    tilted = cv2.warpAffine(
        clean,
        mat,
        (800, 600),
        flags=cv2.INTER_LINEAR,
        borderValue=(255, 255, 255),
    )

    yy, xx = np.mgrid[:600, :800].astype(np.float32)
    shade = 0.56 + 0.16 * (yy / 600.0) + 0.08 * np.sin(xx / 240.0)
    photo = tilted.astype(np.float32) * shade[:, :, None]
    # Add RGB chromatic rainbow moire + subtle off-axis luma lattice
    photo[:, :, 0] += 13.0 * np.sin(0.24 * xx + 0.11 * yy)
    photo[:, :, 1] += 13.0 * np.sin(0.24 * xx + 0.11 * yy + 2.1)
    photo[:, :, 2] += 13.0 * np.sin(0.24 * xx + 0.11 * yy + 4.2)
    photo += 7.0 * np.sin(0.45 * xx - 0.18 * yy)[:, :, None]
    return np.clip(photo, 0, 255).astype(np.uint8)


def test_contract_types_and_invalid_mode() -> None:
    assert EnhanceMode.AUTO == "auto"
    assert EnhanceMode.ON == "on"
    assert EnhanceMode.OFF == "off"

    assess = ScreenPhotoAssessment(
        is_screen_photo=False,
        is_dark_theme=False,
        confidence=0.0,
        paper_luminance=255.0,
        illumination_unevenness=0.0,
        background_chroma_noise=0.0,
        moire_spectral_ratio=0.0,
        reasons=("clean",),
    )
    with pytest.raises(FrozenInstanceError):
        assess.is_screen_photo = True  # type: ignore[misc]

    clean = _make_clean_white_doc()
    res = enhance_document_image(clean, mode=EnhanceMode.OFF)
    assert isinstance(res, EnhanceResult)
    with pytest.raises(FrozenInstanceError):
        res.applied = True  # type: ignore[misc]

    with pytest.raises(ValueError, match="Invalid enhance mode"):
        enhance_document_image(clean, mode="turbo")

    pil_img = Image.fromarray(cv2.cvtColor(clean, cv2.COLOR_BGR2RGB), mode="RGB")
    with pytest.raises(ValueError, match="Invalid enhance mode"):
        enhance_pil_image(pil_img, mode="invalid")


def test_clean_digital_screenshots_zero_false_positives_under_auto() -> None:
    clean_white = _make_clean_white_doc()
    res_white = enhance_document_image(clean_white, mode=EnhanceMode.AUTO)
    assert res_white.assessment.is_screen_photo is False
    assert res_white.assessment.is_dark_theme is False
    assert res_white.applied is False
    assert res_white.skew_angle_deg == 0.0
    assert np.array_equal(res_white.image, clean_white)

    clean_dark = _make_clean_dark_ide()
    res_dark = enhance_document_image(clean_dark, mode=EnhanceMode.AUTO)
    assert res_dark.assessment.is_dark_theme is True
    assert res_dark.assessment.is_screen_photo is False
    assert res_dark.applied is False
    assert np.array_equal(res_dark.image, clean_dark)

    # JPEG-compressed digital frame should still pass through untouched
    ok, enc = cv2.imencode(".jpg", clean_white, [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert ok
    clean_jpg = cv2.imdecode(enc, cv2.IMREAD_COLOR)
    assert clean_jpg is not None
    res_jpg = enhance_document_image(clean_jpg, mode="auto")
    assert res_jpg.assessment.is_screen_photo is False
    assert res_jpg.applied is False
    assert np.array_equal(res_jpg.image, clean_jpg)


def test_off_mode_never_modifies_pixels() -> None:
    photo = _make_synthetic_screen_photo(tilt_deg=1.8)
    res = enhance_document_image(photo, mode=EnhanceMode.OFF)
    assert res.mode == EnhanceMode.OFF
    assert res.applied is False
    assert res.skew_angle_deg == 0.0
    assert np.array_equal(res.image, photo)
    # Returned array is an independent copy
    assert res.image is not photo


def test_synthetic_screen_photo_quantitative_contract_metrics() -> None:
    photo = _make_synthetic_screen_photo(tilt_deg=1.8)
    assess = detect_screen_photo(photo)
    assert assess.is_screen_photo is True
    assert assess.is_dark_theme is False
    assert assess.confidence >= 0.35

    res = enhance_document_image(photo, mode=EnhanceMode.AUTO)
    assert res.applied is True
    assert res.after_paper_l >= 238.0
    assert res.after_paper_l > res.before_paper_l + 30.0
    assert res.after_chroma_noise <= 0.5 * res.before_chroma_noise

    # Tilt correction (~ -1.8 deg rotation) and residual skew < 0.5 deg
    assert abs(res.skew_angle_deg + 1.8) < 0.5
    residual = _estimate_skew_angle(
        cv2.cvtColor(res.image, cv2.COLOR_BGR2GRAY),
        max_deskew_deg=4.0,
    )
    assert abs(residual) < 0.5

    # Solid dark header capsule must stay deep black (< 65 L*), never bleached
    lab_out = cv2.cvtColor(res.image, cv2.COLOR_BGR2LAB)
    capsule_interior_l = float(np.mean(lab_out[40:72, 200:315, 0]))
    assert capsule_interior_l < 65.0

    # Intentional saturated blue chart bar must keep vivid chroma
    blue_patch = lab_out[155:235, 370:425]
    blue_chroma = float(
        np.mean(
            np.hypot(
                blue_patch[:, :, 1].astype(np.float32) - 128.0,
                blue_patch[:, :, 2].astype(np.float32) - 128.0,
            )
        )
    )
    assert blue_chroma >= 40.0

    # Deskew can be explicitly disabled
    res_no_deskew = enhance_document_image(photo, mode=EnhanceMode.ON, enable_deskew=False)
    assert res_no_deskew.applied is True
    assert res_no_deskew.skew_angle_deg == 0.0


def test_dark_theme_photo_skips_white_division_and_keeps_dark_bg() -> None:
    dark_base = _make_clean_dark_ide()
    yy, xx = np.mgrid[:600, :800].astype(np.float32)
    noisy_dark = dark_base.astype(np.float32)
    noisy_dark[:, :, 0] += 10.0 * np.sin(0.25 * xx + 0.12 * yy)
    noisy_dark[:, :, 1] += 10.0 * np.sin(0.25 * xx + 0.12 * yy + 2.1)
    noisy_dark[:, :, 2] += 10.0 * np.sin(0.25 * xx + 0.12 * yy + 4.2)
    dark_photo = np.clip(noisy_dark, 0, 255).astype(np.uint8)

    res = enhance_document_image(dark_photo, mode=EnhanceMode.ON)
    assert res.assessment.is_dark_theme is True
    assert res.applied is True
    lab_out = cv2.cvtColor(res.image, cv2.COLOR_BGR2LAB)
    # Must NOT invert or wash out dark background to white
    assert float(np.median(lab_out[:, :, 0])) < 90.0
    assert res.after_chroma_noise < res.before_chroma_noise


def test_edge_inputs_channels_and_non_contiguous_views() -> None:
    # Empty & 0-dim
    empty = np.empty((0, 0), dtype=np.uint8)
    assert detect_screen_photo(empty).is_screen_photo is False
    assert enhance_document_image(empty, mode=EnhanceMode.ON).applied is False

    scalar = np.array(42, dtype=np.uint8)
    assert detect_screen_photo(scalar).is_screen_photo is False
    assert enhance_document_image(scalar, mode=EnhanceMode.AUTO).applied is False

    # Tiny (< 32px)
    tiny_1 = np.zeros((1, 1, 3), dtype=np.uint8)
    assert detect_screen_photo(tiny_1).is_screen_photo is False
    assert enhance_document_image(tiny_1, mode=EnhanceMode.ON).applied is False

    tiny_16 = np.full((16, 16, 3), 180, dtype=np.uint8)
    assert detect_screen_photo(tiny_16).is_screen_photo is False
    res_tiny = enhance_document_image(tiny_16, mode=EnhanceMode.ON)
    assert res_tiny.image.shape == (16, 16, 3)

    # Solid constant black and white
    for val in (0, 255):
        const = np.full((128, 128, 3), val, dtype=np.uint8)
        assert detect_screen_photo(const).is_screen_photo is False
        assert enhance_document_image(const, mode=EnhanceMode.AUTO).applied is False
        res_on = enhance_document_image(const, mode=EnhanceMode.ON)
        assert res_on.image.shape == (128, 128, 3)

    # Grayscale 2D and 3D (H, W, 1) preserve shape & dtype
    photo = _make_synthetic_screen_photo(tilt_deg=0.0)
    gray2d = cv2.cvtColor(photo, cv2.COLOR_BGR2GRAY)
    res_g2 = enhance_document_image(gray2d, mode=EnhanceMode.ON)
    assert res_g2.image.shape == gray2d.shape
    assert res_g2.image.dtype == np.uint8

    gray3d = gray2d[:, :, np.newaxis]
    res_g3 = enhance_document_image(gray3d, mode=EnhanceMode.ON)
    assert res_g3.image.shape == gray3d.shape
    assert res_g3.image.dtype == np.uint8

    # BGRA preserves alpha channel
    alpha = np.full((600, 800, 1), 173, dtype=np.uint8)
    bgra = np.concatenate([photo, alpha], axis=2)
    res_bgra = enhance_document_image(bgra, mode=EnhanceMode.ON, enable_deskew=False)
    assert res_bgra.image.shape == (600, 800, 4)
    assert np.array_equal(res_bgra.image[:, :, 3], alpha[:, :, 0])

    # Non-contiguous view
    non_contig = photo[:, ::-1, :]
    assert not non_contig.flags["C_CONTIGUOUS"]
    res_nc = enhance_document_image(non_contig, mode=EnhanceMode.AUTO)
    assert res_nc.applied is True
    assert res_nc.image.shape == non_contig.shape


def test_enhance_pil_image_supports_rgb_rgba_l_p() -> None:
    clean = _make_clean_white_doc()
    photo = _make_synthetic_screen_photo(tilt_deg=0.0)

    clean_rgb = Image.fromarray(cv2.cvtColor(clean, cv2.COLOR_BGR2RGB), mode="RGB")
    out_clean, res_clean = enhance_pil_image(clean_rgb, mode=EnhanceMode.AUTO)
    assert res_clean.applied is False
    assert out_clean.mode == "RGB"
    assert np.array_equal(np.asarray(out_clean), np.asarray(clean_rgb))

    photo_rgb = Image.fromarray(cv2.cvtColor(photo, cv2.COLOR_BGR2RGB), mode="RGB")
    for pil_mode in ("RGB", "RGBA", "L", "P"):
        src = photo_rgb.convert(pil_mode)
        out_pil, res_pil = enhance_pil_image(src, mode=EnhanceMode.ON, enable_deskew=False)
        assert res_pil.applied is True
        assert out_pil.mode == pil_mode
        assert out_pil.size == src.size


@pytest.mark.skipif(
    not (_FIG_001.is_file() and _FIG_002.is_file()),
    reason="Real screen-photo sample assets not present in workspace",
)
def test_real_screen_photo_samples_fig_001_and_fig_002() -> None:
    for idx, path in enumerate((_FIG_001, _FIG_002), start=1):
        img = cv2.imread(str(path), cv2.IMREAD_COLOR)
        assert img is not None
        res = enhance_document_image(img, mode=EnhanceMode.AUTO)
        assert res.assessment.is_screen_photo is True
        assert res.assessment.is_dark_theme is False
        assert res.applied is True
        assert res.after_paper_l >= 238.0
        assert res.after_paper_l > res.before_paper_l + 30.0
        assert res.after_chroma_noise <= 0.5 * res.before_chroma_noise

        if idx == 1:
            # Verify top dark capsule in fig_001.png stays deep black (not bleached)
            lab_out = cv2.cvtColor(res.image, cv2.COLOR_BGR2LAB)
            top_capsule_dark_pixels = lab_out[14:52, 240:445, 0]
            # 25th percentile inside capsule box samples the solid dark capsule background
            assert float(np.percentile(top_capsule_dark_pixels, 25)) < 65.0
