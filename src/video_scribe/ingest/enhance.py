"""Pure in-memory screen-photo detection and enhancement for document figures.

Implements Phase 6 Track A (``docs/architecture/05-photo-enhancement-contract.md``):
- Distinguishes phone/camera screen photos (gray paper fog, uneven lighting,
  RGB rainbow moire, periodic subpixel lattice) from clean digital screenshots
  (light or dark theme) with zero false-positive distortion under ``AUTO``.
- Applies a 4-step O(1)-frame-memory Lab/FFT pipeline with dark-capsule floor
  protection, dark-theme white-division bypass, saturation-aware color
  preservation, confidence-gated gentle deskew, and L* unsharp masking.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import cv2
import numpy as np
from PIL import Image

__all__ = [
    "EnhanceMode",
    "EnhanceResult",
    "ScreenPhotoAssessment",
    "detect_screen_photo",
    "enhance_document_image",
    "enhance_pil_image",
]

_MIN_DETECT_SIDE = 32
_MIN_DESKEW_SIDE = 120
_DESKEW_MIN_TRIGGER_DEG = 0.35
_DARK_MEDIAN_L_THRESH = 90.0
_DARK_PAPER_L_THRESH = 115.0
_DARK_CAPSULE_FLOOR_RATIO = 0.72
_FFT_AXIS_EXCLUSION_DEG = 5.5
_FFT_MIN_RADIUS_NORM = 0.045
_FFT_MAX_RADIUS_NORM = 0.95


class EnhanceMode(StrEnum):
    """Photo enhancement operating mode."""

    AUTO = "auto"
    ON = "on"
    OFF = "off"


@dataclass(frozen=True, slots=True)
class ScreenPhotoAssessment:
    """Physical metrics and classification for screen-photo vs clean screenshot."""

    is_screen_photo: bool
    is_dark_theme: bool
    confidence: float
    paper_luminance: float
    illumination_unevenness: float
    background_chroma_noise: float
    moire_spectral_ratio: float
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EnhanceResult:
    """Output image and before/after quality telemetry from document enhancement."""

    image: np.ndarray
    applied: bool
    mode: EnhanceMode
    assessment: ScreenPhotoAssessment
    skew_angle_deg: float
    before_paper_l: float
    after_paper_l: float
    before_chroma_noise: float
    after_chroma_noise: float
    deskew_matrix: tuple[float, ...] | None = None


def _parse_mode(mode: EnhanceMode | str) -> EnhanceMode:
    if isinstance(mode, EnhanceMode):
        return mode
    if isinstance(mode, str):
        try:
            return EnhanceMode(mode.strip().lower())
        except ValueError as exc:
            raise ValueError(
                f"Invalid enhance mode {mode!r}; expected one of 'auto', 'on', 'off'"
            ) from exc
    raise ValueError(f"Invalid enhance mode {mode!r}; expected EnhanceMode or str")


def _to_uint8_contiguous(image: np.ndarray) -> np.ndarray:
    arr = np.ascontiguousarray(image)
    if arr.dtype == np.uint8:
        return arr
    if np.issubdtype(arr.dtype, np.floating):
        max_val = float(np.max(arr)) if arr.size else 0.0
        if max_val <= 1.0 + 1e-6 and float(np.min(arr)) >= -1e-6:
            arr = arr * 255.0
    return np.clip(arr, 0, 255).astype(np.uint8)


def _extract_bgr_and_alpha(
    image_u8: np.ndarray,
) -> tuple[np.ndarray, np.ndarray | None, str]:
    """Return (bgr_u8, alpha_u8_or_none, channel_kind)."""
    if image_u8.ndim == 2:
        return cv2.cvtColor(image_u8, cv2.COLOR_GRAY2BGR), None, "gray2d"
    if image_u8.ndim == 3:
        ch = image_u8.shape[2]
        if ch == 1:
            g = np.ascontiguousarray(image_u8[:, :, 0])
            return cv2.cvtColor(g, cv2.COLOR_GRAY2BGR), None, "gray3d"
        if ch == 3:
            return image_u8, None, "bgr"
        if ch == 4:
            bgr = np.ascontiguousarray(image_u8[:, :, :3])
            alpha = np.ascontiguousarray(image_u8[:, :, 3])
            return bgr, alpha, "bgra"
    raise ValueError(f"Unsupported image shape {image_u8.shape}; expected 2D or 3D (1/3/4 ch)")


def _restore_channel_format(
    bgr: np.ndarray,
    alpha: np.ndarray | None,
    channel_kind: str,
) -> np.ndarray:
    if channel_kind == "gray2d":
        return cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    if channel_kind == "gray3d":
        return cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)[:, :, np.newaxis]
    if channel_kind == "bgra":
        assert alpha is not None
        return np.dstack([bgr, alpha])
    return bgr


def _subsample_for_metrics(bgr: np.ndarray, max_side: int = 512) -> np.ndarray:
    """Stride-subsample BGR for O(1) telemetry without blurring discrete pixel modes."""
    h, w = bgr.shape[:2]
    step = max(1, max(h, w) // max_side)
    if step <= 1:
        return bgr
    return np.ascontiguousarray(bgr[::step, ::step])


def _compute_background_chroma_noise(
    L: np.ndarray,
    a_u8: np.ndarray,
    b_u8: np.ndarray,
    *,
    paper_L: float,
    is_dark_theme: bool,
) -> float:
    """Measure spatial chromatic moire noise on non-vivid background regions."""
    # Exact fast-path: if chroma planes are globally constant (e.g. clean grayscale/monochrome
    # digital slides), median residual and background dispersion are identically zero.
    if int(a_u8.min()) == int(a_u8.max()) and int(b_u8.min()) == int(b_u8.max()):
        return 0.0

    a = a_u8.astype(np.float32) - 128.0
    b = b_u8.astype(np.float32) - 128.0
    chroma = np.hypot(a, b)

    # Dilate vivid UI regions (charts, syntax highlights) to avoid edge halos.
    vivid = cv2.dilate((chroma > 28.0).astype(np.uint8), np.ones((7, 7), dtype=np.uint8)) > 0
    if is_dark_theme:
        bg_thresh = float(np.percentile(L, 50)) + 15.0
        bg_mask = (L <= bg_thresh) & (~vivid)
    else:
        bg_mask = (L >= max(100.0, paper_L - 45.0)) & (~vivid)

    # Exclude sharp luminance step borders (text strokes & card outlines).
    l_u8 = np.clip(L, 0, 255).astype(np.uint8)
    l_grad = cv2.morphologyEx(l_u8, cv2.MORPH_GRADIENT, np.ones((3, 3), dtype=np.uint8))
    step_edge = cv2.dilate((l_grad > 22).astype(np.uint8), np.ones((5, 5), dtype=np.uint8)) > 0
    bg_clean = bg_mask & (~step_edge)

    if int(np.count_nonzero(bg_clean)) < 64:
        return 0.0

    # Median residual cancels uniform pastel fills at step edges while exposing rainbow waves.
    am = cv2.medianBlur(a_u8, 21).astype(np.float32) - 128.0
    bm = cv2.medianBlur(b_u8, 21).astype(np.float32) - 128.0
    c_res = np.hypot(a - am, b - bm)[bg_clean]
    chroma_hf = float(np.percentile(c_res, 90))

    # Global background dispersion catches very wide multi-dozen-pixel rainbow gradients.
    chroma_disp = float(np.hypot(float(np.std(a[bg_clean])), float(np.std(b[bg_clean]))))
    return float(0.28 * chroma_disp + 0.80 * chroma_hf)


def _compute_illumination_unevenness(
    L: np.ndarray,
    *,
    is_dark_theme: bool,
) -> float:
    """Measure large-scale spatial illumination drift across document background tiles."""
    h, w = L.shape
    gh, gw = max(1, h // 4), max(1, w // 4)
    tile_vals: list[float] = []
    pct = 35.0 if is_dark_theme else 90.0
    for r in range(4):
        y0 = r * gh
        y1 = (r + 1) * gh if r < 3 else h
        for c in range(4):
            x0 = c * gw
            x1 = (c + 1) * gw if c < 3 else w
            patch = L[y0:y1, x0:x1]
            if patch.size > 0:
                tile_vals.append(float(np.percentile(patch, pct)))

    if len(tile_vals) < 2:
        return 0.0

    if is_dark_theme:
        # Exclude outlier bright chart/card tiles when evaluating dark-mode background drift.
        med_t = float(np.median(tile_vals))
        valid = [t for t in tile_vals if t <= med_t + 35.0]
    else:
        # Exclude intentionally dark header/sidebar tiles (< 65% of brightest paper tile).
        max_t = max(tile_vals)
        valid = [t for t in tile_vals if t >= 0.65 * max_t]

    if len(valid) < 2:
        return 0.0
    return float(max(valid) - min(valid))


def _off_axis_mask(h: int, w: int, *, min_r: float = _FFT_MIN_RADIUS_NORM) -> np.ndarray:
    cy, cx = h // 2, w // 2
    yy, xx = np.ogrid[:h, :w]
    dy = yy - cy
    dx = xx - cx
    r = np.hypot(dy / max(h / 2.0, 1.0), dx / max(w / 2.0, 1.0))
    ang = np.abs(np.arctan2(dy, dx))
    ex = np.deg2rad(_FFT_AXIS_EXCLUSION_DEG)
    on_h = (ang < ex) | (ang > (np.pi - ex))
    on_v = np.abs(ang - (np.pi / 2.0)) < ex
    return (r >= min_r) & (r <= _FFT_MAX_RADIUS_NORM) & (~on_h) & (~on_v)


def _compute_fft_moire_ratio(gray_u8: np.ndarray) -> float:
    """Detect off-axis periodic moire peak SNR on downsampled Hann-windowed 2D FFT."""
    h, w = gray_u8.shape
    scale = min(1.0, 512.0 / max(h, w))
    if scale < 1.0:
        dw = max(32, int(round(w * scale)))
        dh = max(32, int(round(h * scale)))
        g = cv2.resize(gray_u8, (dw, dh), interpolation=cv2.INTER_AREA).astype(np.float32)
    else:
        g = gray_u8.astype(np.float32)

    fh, fw = g.shape
    g = g - float(np.mean(g))
    win = np.outer(np.hanning(fh), np.hanning(fw)).astype(np.float32)
    dft = cv2.dft(g * win, flags=cv2.DFT_COMPLEX_OUTPUT)
    dft_shift = np.fft.fftshift(dft, axes=(0, 1))
    mag = cv2.magnitude(dft_shift[:, :, 0], dft_shift[:, :, 1])

    local_log = cv2.GaussianBlur(np.log1p(mag), (15, 15), 4.0)
    local_floor = np.maximum(np.expm1(local_log), 0.15 * np.sqrt(float(fh * fw)))

    mask = _off_axis_mask(fh, fw, min_r=0.10)
    if not np.any(mask):
        return 0.0

    # Guard against near-constant images with tiny AC energy.
    masked_mag = mag[mask]
    rms_ac = float(np.sqrt(np.mean(masked_mag * masked_mag)))
    floor = np.maximum(local_floor[mask], 0.04 * rms_ac + 1e-6)
    snr = masked_mag / floor
    return float(np.percentile(snr, 99.95))


def _compute_discrete_and_noise_stats(
    L: np.ndarray,
    *,
    paper_L: float,
    is_dark_theme: bool,
) -> tuple[float, float]:
    """Return (top3_cluster_fraction, background_highfreq_std)."""
    l_u8 = np.clip(L, 0, 255).astype(np.uint8)
    hist = np.bincount(l_u8.ravel(), minlength=256).copy()
    cluster_sum = 0
    for _ in range(3):
        idx = int(np.argmax(hist))
        lo, hi = max(0, idx - 1), min(256, idx + 2)
        cluster_sum += int(hist[lo:hi].sum())
        hist[lo:hi] = 0
    discrete_frac = float(cluster_sum / max(L.size, 1))

    l_grad = cv2.morphologyEx(l_u8, cv2.MORPH_GRADIENT, np.ones((3, 3), dtype=np.uint8))
    step_edge = cv2.dilate((l_grad > 22).astype(np.uint8), np.ones((5, 5), dtype=np.uint8)) > 0
    if is_dark_theme:
        bg_thresh = float(np.percentile(L, 50)) + 15.0
        bg_mask = (L <= bg_thresh) & (~step_edge)
    else:
        bg_mask = (L >= max(100.0, paper_L - 45.0)) & (~step_edge)

    if int(np.count_nonzero(bg_mask)) < 64:
        return discrete_frac, 0.0

    l_blur = cv2.GaussianBlur(L, (5, 5), 1.0)
    bg_hf_std = float(np.std((L - l_blur)[bg_mask]))
    return discrete_frac, bg_hf_std


def detect_screen_photo(image: np.ndarray) -> ScreenPhotoAssessment:
    """Assess whether an image is a phone/camera screen photo vs a clean digital screenshot."""
    if not isinstance(image, np.ndarray) or image.ndim < 2 or image.size == 0:
        return ScreenPhotoAssessment(
            is_screen_photo=False,
            is_dark_theme=False,
            confidence=0.0,
            paper_luminance=0.0,
            illumination_unevenness=0.0,
            background_chroma_noise=0.0,
            moire_spectral_ratio=0.0,
            reasons=("empty_or_invalid",),
        )

    image_u8 = _to_uint8_contiguous(image)
    h, w = image_u8.shape[:2]
    bgr, _, channel_kind = _extract_bgr_and_alpha(image_u8)
    is_gray_input = channel_kind in ("gray2d", "gray3d")

    bgr_m = _subsample_for_metrics(bgr)
    lab_m = cv2.cvtColor(bgr_m, cv2.COLOR_BGR2LAB)
    L_m = lab_m[:, :, 0].astype(np.float32)
    paper_L = float(np.percentile(L_m, 90))
    median_L = float(np.median(L_m))
    is_dark = (median_L < _DARK_MEDIAN_L_THRESH) or (paper_L < _DARK_PAPER_L_THRESH)

    if min(h, w) < _MIN_DETECT_SIDE:
        return ScreenPhotoAssessment(
            is_screen_photo=False,
            is_dark_theme=is_dark,
            confidence=0.0,
            paper_luminance=paper_L,
            illumination_unevenness=0.0,
            background_chroma_noise=0.0,
            moire_spectral_ratio=0.0,
            reasons=("too_small",),
        )

    gray_m = cv2.cvtColor(bgr_m, cv2.COLOR_BGR2GRAY)
    if float(np.std(gray_m)) < 1.0:
        return ScreenPhotoAssessment(
            is_screen_photo=False,
            is_dark_theme=is_dark,
            confidence=0.0,
            paper_luminance=paper_L,
            illumination_unevenness=0.0,
            background_chroma_noise=0.0,
            moire_spectral_ratio=0.0,
            reasons=("constant_image",),
        )

    illum_uneven = _compute_illumination_unevenness(L_m, is_dark_theme=is_dark)
    chroma_noise = (
        0.0
        if is_gray_input
        else _compute_background_chroma_noise(
            L_m,
            np.ascontiguousarray(lab_m[:, :, 1]),
            np.ascontiguousarray(lab_m[:, :, 2]),
            paper_L=paper_L,
            is_dark_theme=is_dark,
        )
    )
    discrete_frac, bg_hf_std = _compute_discrete_and_noise_stats(
        L_m,
        paper_L=paper_L,
        is_dark_theme=is_dark,
    )

    reasons: list[str] = []
    if is_dark:
        reasons.append("dark_theme")

    # Clean digital screenshot hard guard:
    # Discrete palette/background modes + clean neutral background + low sensor micro-noise.
    # Evaluated before the expensive full-frame 2D FFT moire scan.
    is_clean_digital = (
        discrete_frac >= 0.72
        and chroma_noise < 1.4
        and bg_hf_std < 0.85
        and illum_uneven < 18.0
    )
    if is_clean_digital:
        reasons.append("digital_discrete_background")
        return ScreenPhotoAssessment(
            is_screen_photo=False,
            is_dark_theme=is_dark,
            confidence=0.0,
            paper_luminance=paper_L,
            illumination_unevenness=illum_uneven,
            background_chroma_noise=chroma_noise,
            moire_spectral_ratio=0.0,
            reasons=tuple(reasons),
        )

    moire_ratio = _compute_fft_moire_ratio(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))

    score = 0.0
    # 1) Dim/gray fogged paper on light-theme document + continuous camera histogram
    if not is_dark and _DARK_PAPER_L_THRESH <= paper_L <= 236.0 and discrete_frac < 0.65:
        fog_s = float(np.clip((238.0 - paper_L) / 60.0, 0.15, 1.0))
        score += 0.34 * fog_s
        reasons.append("dim_gray_paper")

    # 2) Illumination unevenness across document quarters
    if illum_uneven >= 10.0 and discrete_frac < 0.72:
        illum_s = float(np.clip((illum_uneven - 8.0) / 30.0, 0.15, 1.0))
        score += 0.24 * illum_s
        reasons.append("uneven_illumination")

    # 3) Chromatic rainbow moire bands on neutral background
    if chroma_noise >= 1.8:
        chr_s = float(np.clip((chroma_noise - 1.5) / 6.0, 0.2, 1.0))
        score += 0.38 * chr_s
        reasons.append("chromatic_moire")

    # 4) Off-axis periodic lattice peaks in 2D FFT
    if moire_ratio >= 3.2 and (bg_hf_std >= 0.85 or chroma_noise >= 1.5 or discrete_frac < 0.65):
        fft_s = float(np.clip((moire_ratio - 2.8) / 8.0, 0.15, 1.0))
        score += 0.28 * fft_s
        reasons.append("periodic_moire_peaks")

    # 5) Camera sensor micro-texture on flat background
    if bg_hf_std >= 0.95 and discrete_frac < 0.65:
        tex_s = float(np.clip((bg_hf_std - 0.85) / 2.0, 0.1, 1.0))
        score += 0.20 * tex_s
        reasons.append("camera_sensor_texture")

    # 6) Multi-cue screen-photo convergence: real high-res phone screen captures
    # often exhibit dim gray paper + uneven lighting + periodic subpixel moire
    # with moderate chromatic noise (1.2-1.8) where each single cue is modest.
    if (
        not is_dark
        and paper_L <= 228.0
        and discrete_frac < 0.65
        and chroma_noise >= 1.2
        and "dim_gray_paper" in reasons
        and "uneven_illumination" in reasons
        and "periodic_moire_peaks" in reasons
    ):
        score += 0.16
        reasons.append("multi_cue_screen_photo")

    confidence = float(np.clip(score, 0.0, 1.0))
    is_screen_photo = confidence >= 0.32
    if not reasons:
        reasons.append("clean_digital_appearance")

    return ScreenPhotoAssessment(
        is_screen_photo=is_screen_photo,
        is_dark_theme=is_dark,
        confidence=confidence,
        paper_luminance=paper_L,
        illumination_unevenness=illum_uneven,
        background_chroma_noise=chroma_noise,
        moire_spectral_ratio=moire_ratio,
        reasons=tuple(reasons),
    )


def _suppress_chroma_moire(
    a_u8: np.ndarray,
    b_u8: np.ndarray,
    h: int,
    w: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Suppress rainbow moire in (a*, b*) while preserving vivid chart/highlight colors."""
    c_scale = min(1.0, 512.0 / max(h, w))
    if c_scale < 1.0:
        sh = max(16, int(round(h * c_scale)))
        sw = max(16, int(round(w * c_scale)))
        a_work = cv2.resize(a_u8, (sw, sh), interpolation=cv2.INTER_AREA)
        b_work = cv2.resize(b_u8, (sw, sh), interpolation=cv2.INTER_AREA)
    else:
        a_work = a_u8
        b_work = b_u8

    a_sm = cv2.bilateralFilter(a_work, d=7, sigmaColor=22, sigmaSpace=10).astype(np.float32) - 128.0
    b_sm = cv2.bilateralFilter(b_work, d=7, sigmaColor=22, sigmaSpace=10).astype(np.float32) - 128.0
    a_wide = cv2.GaussianBlur(a_sm, (0, 0), 3.0)
    b_wide = cv2.GaussianBlur(b_sm, (0, 0), 3.0)
    chroma = np.hypot(a_sm, b_sm)
    # Ramp protection: strongly neutralize low-chroma rainbow waves (C <= 18),
    # leave vivid chart/syntax colors (C >= 45) completely saturated.
    sat_w = np.clip((chroma - 18.0) / (45.0 - 18.0), 0.0, 1.0)
    gain = 0.08 + 0.92 * sat_w
    a_new = (a_wide * (1.0 - sat_w) + a_sm * sat_w) * gain
    b_new = (b_wide * (1.0 - sat_w) + b_sm * sat_w) * gain

    if c_scale < 1.0:
        a_new = cv2.resize(a_new, (w, h), interpolation=cv2.INTER_LINEAR)
        b_new = cv2.resize(b_new, (w, h), interpolation=cv2.INTER_LINEAR)
    return a_new, b_new


def _fft_notch_luminance(L: np.ndarray) -> np.ndarray:
    """Attenuate strong off-axis periodic moire peaks in L* via soft 2D FFT notch."""
    h, w = L.shape
    if min(h, w) < 32:
        return L

    L_mean = float(np.mean(L))
    src = (L - L_mean).astype(np.float32)
    oh = cv2.getOptimalDFTSize(h)
    ow = cv2.getOptimalDFTSize(w)
    if oh != h or ow != w:
        padded = cv2.copyMakeBorder(src, 0, oh - h, 0, ow - w, cv2.BORDER_REFLECT_101)
    else:
        padded = src

    dft = cv2.dft(padded, flags=cv2.DFT_COMPLEX_OUTPUT)
    mag_shifted = np.fft.fftshift(cv2.magnitude(dft[:, :, 0], dft[:, :, 1]))

    if max(oh, ow) > 640:
        step = max(2, max(oh, ow) // 512)
        # Max-pool via dilation + stride so sharp 1-bin moire peaks are never skipped.
        mag_pooled = cv2.dilate(mag_shifted, np.ones((step, step), dtype=np.float32))
        mag_ds = np.ascontiguousarray(mag_pooled[::step, ::step])
        sh, sw = mag_ds.shape
        local_ds = np.maximum(np.expm1(cv2.GaussianBlur(np.log1p(mag_ds), (15, 15), 4.0)), 1e-3)
        snr_ds = mag_ds / local_ds
        off_ds = _off_axis_mask(sh, sw)
        med_m = float(np.median(mag_ds[off_ds])) + 1e-6 if np.any(off_ds) else 1.0
        peaks_ds = off_ds & (snr_ds > 2.75) & (mag_ds > 3.2 * med_m)
        if not np.any(peaks_ds):
            return L
        nb_ds = cv2.GaussianBlur(peaks_ds.astype(np.float32), (11, 11), 2.5)
        nb_ds = np.clip(nb_ds / max(float(nb_ds.max()), 1e-6), 0.0, 1.0)
        atten_shifted = 1.0 - 0.88 * cv2.resize(nb_ds, (ow, oh), interpolation=cv2.INTER_LINEAR)
        # Protect DC and H/V axis strips without running 2M-pixel trig.
        cy, cx = oh // 2, ow // 2
        atten_shifted[max(0, cy - 3) : min(oh, cy + 4), :] = 1.0
        atten_shifted[:, max(0, cx - 3) : min(ow, cx + 4)] = 1.0
    else:
        local_mag = np.maximum(
            np.expm1(cv2.GaussianBlur(np.log1p(mag_shifted), (21, 21), 5.0)),
            1e-3,
        )
        snr = mag_shifted / local_mag
        off_axis = _off_axis_mask(oh, ow)
        if not np.any(off_axis):
            return L
        med_m = float(np.median(mag_shifted[off_axis])) + 1e-6
        peaks = off_axis & (snr > 2.75) & (mag_shifted > 3.2 * med_m)
        if not np.any(peaks):
            return L
        nb = cv2.GaussianBlur(peaks.astype(np.float32), (15, 15), 3.0)
        nb = np.clip(nb / max(float(nb.max()), 1e-6), 0.0, 1.0)
        atten_shifted = np.where(off_axis, 1.0 - 0.88 * nb, 1.0).astype(np.float32)

    atten = np.fft.ifftshift(atten_shifted)
    dft[:, :, 0] *= atten
    dft[:, :, 1] *= atten
    rec = cv2.idft(dft, flags=cv2.DFT_SCALE | cv2.DFT_REAL_OUTPUT)
    return np.clip(rec[:h, :w] + L_mean, 0.0, 255.0)


def _normalize_paper_illumination(L: np.ndarray, *, paper_L: float) -> np.ndarray:
    """Remove uneven paper shadows while flooring background to protect dark capsules."""
    h, w = L.shape
    ds = min(1.0, 320.0 / max(h, w))
    dh = max(8, int(round(h * ds)))
    dw = max(8, int(round(w * ds)))
    L_ds = cv2.resize(L, (dw, dh), interpolation=cv2.INTER_AREA)

    # Pre-smooth fine moire oscillations so closing tracks mean paper illumination
    # instead of riding on top of bright subpixel lattice tips.
    L_ds_pre = cv2.GaussianBlur(L_ds, (0, 0), 2.2)
    k = max(5, (min(dh, dw) // 10) | 1)
    ker = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    bg_closed = cv2.morphologyEx(L_ds_pre, cv2.MORPH_CLOSE, ker)
    bg_smooth_ds = cv2.GaussianBlur(bg_closed, (0, 0), max(2.5, k * 0.35))
    bg_raw = cv2.resize(bg_smooth_ds, (w, h), interpolation=cv2.INTER_LINEAR)

    # Floored background invariant: prevents bleaching large solid dark header capsules.
    bg = np.maximum(bg_raw, _DARK_CAPSULE_FLOOR_RATIO * max(paper_L, 1.0))
    L_norm = np.clip((L / np.maximum(bg, 1.0)) * 252.0, 0.0, 255.0)

    # Smooth residual low-gradient ripples on bright paper without touching text/borders.
    L_smooth = cv2.GaussianBlur(L_norm, (0, 0), 2.5)
    l_u8 = np.clip(L_norm, 0, 255).astype(np.uint8)
    l_grad = cv2.morphologyEx(l_u8, cv2.MORPH_GRADIENT, np.ones((3, 3), dtype=np.uint8)).astype(
        np.float32
    )
    paper_flat = np.clip((L_norm - 222.0) / 18.0, 0.0, 1.0) * np.clip(
        1.0 - l_grad / 24.0, 0.0, 1.0
    )
    L_norm = L_norm * (1.0 - 0.80 * paper_flat) + L_smooth * (0.80 * paper_flat)

    l_sample = L_norm[::2, ::2] if min(h, w) >= 64 else L_norm
    lo = min(18.0, float(np.percentile(l_sample, 1.0)) * 0.65)
    hi = float(np.clip(np.percentile(l_sample, 74.0), 236.0, 246.0))
    if hi > lo + 20.0:
        return np.clip((L_norm - lo) * (255.0 / (hi - lo)), 0.0, 255.0)
    return L_norm


def _estimate_skew_angle(gray_u8: np.ndarray, *, max_deskew_deg: float) -> float:
    """Estimate small document tilt within [-max_deskew_deg, +max_deskew_deg]."""
    h, w = gray_u8.shape
    if min(h, w) < _MIN_DESKEW_SIDE or max_deskew_deg < _DESKEW_MIN_TRIGGER_DEG:
        return 0.0

    scale = min(1.0, 400.0 / max(h, w))
    if scale < 1.0:
        dw = max(32, int(round(w * scale)))
        dh = max(32, int(round(h * scale)))
        g = cv2.resize(gray_u8, (dw, dh), interpolation=cv2.INTER_AREA)
    else:
        g = gray_u8

    dy = np.abs(cv2.Sobel(g.astype(np.float32), cv2.CV_32F, 0, 1, ksize=3))
    dy = np.where(dy > 15.0, dy, 0.0)
    if int(np.count_nonzero(dy)) < 50:
        return 0.0

    gh, gw = dy.shape
    center = (gw / 2.0, gh / 2.0)
    angles = np.linspace(-max_deskew_deg, max_deskew_deg, 65)
    scores = np.empty(len(angles), dtype=np.float64)
    for idx, ang in enumerate(angles):
        mat = cv2.getRotationMatrix2D(center, float(ang), 1.0)
        rot = cv2.warpAffine(dy, mat, (gw, gh), flags=cv2.INTER_LINEAR, borderValue=0.0)
        scores[idx] = float(np.var(rot.mean(axis=1)))

    best_ang = float(angles[int(np.argmax(scores))])
    med_score = float(np.median(scores)) + 1e-9
    zero_score = float(scores[len(scores) // 2]) + 1e-9

    fine = np.linspace(
        max(-max_deskew_deg, best_ang - 0.25),
        min(max_deskew_deg, best_ang + 0.25),
        21,
    )
    best_fine_score = -1.0
    for ang in fine:
        mat = cv2.getRotationMatrix2D(center, float(ang), 1.0)
        rot = cv2.warpAffine(dy, mat, (gw, gh), flags=cv2.INTER_LINEAR, borderValue=0.0)
        s = float(np.var(rot.mean(axis=1)))
        if s > best_fine_score:
            best_fine_score = s
            best_ang = float(ang)

    if (
        abs(best_ang) < _DESKEW_MIN_TRIGGER_DEG
        or (best_fine_score / med_score) < 1.12
        or (best_fine_score / zero_score) < 1.03
    ):
        return 0.0
    return best_ang


def enhance_document_image(
    image: np.ndarray,
    *,
    mode: EnhanceMode | str = EnhanceMode.AUTO,
    enable_deskew: bool = True,
    max_deskew_deg: float = 4.0,
) -> EnhanceResult:
    """Detect and enhance screen-captured document images in-memory.

    In ``AUTO`` mode, clean digital screenshots (light or dark) are returned
    byte-identical with ``applied=False``. In ``OFF`` mode, returns a clean
    copy immediately with ``applied=False``.
    """
    parsed_mode = _parse_mode(mode)
    if not isinstance(image, np.ndarray) or image.ndim < 2 or image.size == 0:
        empty_assess = detect_screen_photo(image)
        safe_copy = (
            _to_uint8_contiguous(image).copy()
            if isinstance(image, np.ndarray)
            else np.empty((0, 0), dtype=np.uint8)
        )
        return EnhanceResult(
            image=safe_copy,
            applied=False,
            mode=parsed_mode,
            assessment=empty_assess,
            skew_angle_deg=0.0,
            before_paper_l=0.0,
            after_paper_l=0.0,
            before_chroma_noise=0.0,
            after_chroma_noise=0.0,
        )

    image_u8 = _to_uint8_contiguous(image)
    assessment = detect_screen_photo(image_u8)

    if parsed_mode == EnhanceMode.OFF:
        return EnhanceResult(
            image=image_u8.copy(),
            applied=False,
            mode=parsed_mode,
            assessment=assessment,
            skew_angle_deg=0.0,
            before_paper_l=assessment.paper_luminance,
            after_paper_l=assessment.paper_luminance,
            before_chroma_noise=assessment.background_chroma_noise,
            after_chroma_noise=assessment.background_chroma_noise,
        )

    if parsed_mode == EnhanceMode.AUTO and not assessment.is_screen_photo:
        return EnhanceResult(
            image=image_u8.copy(),
            applied=False,
            mode=parsed_mode,
            assessment=assessment,
            skew_angle_deg=0.0,
            before_paper_l=assessment.paper_luminance,
            after_paper_l=assessment.paper_luminance,
            before_chroma_noise=assessment.background_chroma_noise,
            after_chroma_noise=assessment.background_chroma_noise,
        )

    h, w = image_u8.shape[:2]
    bgr, alpha, channel_kind = _extract_bgr_and_alpha(image_u8)
    is_gray_input = channel_kind in ("gray2d", "gray3d")

    if min(h, w) < 4:
        return EnhanceResult(
            image=image_u8.copy(),
            applied=False,
            mode=parsed_mode,
            assessment=assessment,
            skew_angle_deg=0.0,
            before_paper_l=assessment.paper_luminance,
            after_paper_l=assessment.paper_luminance,
            before_chroma_noise=assessment.background_chroma_noise,
            after_chroma_noise=assessment.background_chroma_noise,
        )

    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    L = lab[:, :, 0].astype(np.float32)

    # Step 1: Moire suppression in CIE Lab + optional 2D FFT L* notch
    if is_gray_input:
        a_new = np.zeros_like(L)
        b_new = np.zeros_like(L)
    else:
        a_new, b_new = _suppress_chroma_moire(
            np.ascontiguousarray(lab[:, :, 1]),
            np.ascontiguousarray(lab[:, :, 2]),
            h,
            w,
        )

    if assessment.moire_spectral_ratio >= 2.2 or parsed_mode == EnhanceMode.ON:
        L = _fft_notch_luminance(L)

    # Step 2: White-paper de-shadowing & illumination normalization (non-dark only)
    if not assessment.is_dark_theme and float(np.std(L)) >= 1.0:
        L = _normalize_paper_illumination(L, paper_L=assessment.paper_luminance)

    # Step 4 (L*-only unsharp mask before LAB->BGR conversion to avoid extra round-trip)
    L_blur = cv2.GaussianBlur(L, (0, 0), 1.0)
    L = np.clip(L + 0.35 * (L - L_blur), 0.0, 255.0)

    out_lab = np.stack(
        [
            np.clip(L, 0.0, 255.0).astype(np.uint8),
            np.clip(a_new + 128.0, 0.0, 255.0).astype(np.uint8),
            np.clip(b_new + 128.0, 0.0, 255.0).astype(np.uint8),
        ],
        axis=-1,
    )
    out_bgr = cv2.cvtColor(out_lab, cv2.COLOR_LAB2BGR)

    # Step 3: Confidence-gated gentle deskew
    skew_deg = 0.0
    deskew_matrix: tuple[float, ...] | None = None
    if enable_deskew and max_deskew_deg >= _DESKEW_MIN_TRIGGER_DEG:
        skew_deg = _estimate_skew_angle(
            cv2.cvtColor(out_bgr, cv2.COLOR_BGR2GRAY),
            max_deskew_deg=float(max_deskew_deg),
        )
        if abs(skew_deg) >= _DESKEW_MIN_TRIGGER_DEG:
            if assessment.is_dark_theme:
                fill_mask = L <= float(np.percentile(L[::2, ::2], 35))
            else:
                fill_mask = L >= float(np.percentile(L[::2, ::2], 88))
            if np.any(fill_mask):
                fill_bgr = tuple(int(round(x)) for x in np.median(out_bgr[fill_mask], axis=0))
            else:
                fill_bgr = (0, 0, 0) if assessment.is_dark_theme else (255, 255, 255)
            mat = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), skew_deg, 1.0)
            deskew_matrix = tuple(float(v) for v in mat.reshape(-1))
            out_bgr = cv2.warpAffine(
                out_bgr,
                mat,
                (w, h),
                flags=cv2.INTER_CUBIC,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=fill_bgr,
            )
            if alpha is not None:
                alpha = cv2.warpAffine(
                    alpha,
                    mat,
                    (w, h),
                    flags=cv2.INTER_LINEAR,
                    borderMode=cv2.BORDER_CONSTANT,
                    borderValue=int(np.median(alpha)),
                )

    final_img = _restore_channel_format(out_bgr, alpha, channel_kind)

    # Measure after-enhancement telemetry
    after_bgr_m = _subsample_for_metrics(out_bgr)
    after_lab = cv2.cvtColor(after_bgr_m, cv2.COLOR_BGR2LAB)
    after_L = after_lab[:, :, 0].astype(np.float32)
    after_paper_l = float(np.percentile(after_L, 90))
    after_chroma = (
        0.0
        if is_gray_input
        else _compute_background_chroma_noise(
            after_L,
            np.ascontiguousarray(after_lab[:, :, 1]),
            np.ascontiguousarray(after_lab[:, :, 2]),
            paper_L=after_paper_l,
            is_dark_theme=assessment.is_dark_theme,
        )
    )

    return EnhanceResult(
        image=final_img,
        applied=True,
        mode=parsed_mode,
        assessment=assessment,
        skew_angle_deg=float(skew_deg),
        before_paper_l=assessment.paper_luminance,
        after_paper_l=after_paper_l,
        before_chroma_noise=assessment.background_chroma_noise,
        after_chroma_noise=after_chroma,
        deskew_matrix=deskew_matrix,
    )


def enhance_pil_image(
    img: Image.Image,
    *,
    mode: EnhanceMode | str = EnhanceMode.AUTO,
    enable_deskew: bool = True,
    max_deskew_deg: float = 4.0,
    copy_if_unchanged: bool = True,
) -> tuple[Image.Image, EnhanceResult]:
    """Pillow-friendly wrapper around :func:`enhance_document_image`.

    Supports ``RGB``, ``RGBA``, ``L``, and ``P`` modes, restoring the input
    PIL mode on return.
    """
    parsed_mode = _parse_mode(mode)
    orig_mode = img.mode

    if orig_mode == "L":
        arr = np.asarray(img)
        res = enhance_document_image(
            arr,
            mode=parsed_mode,
            enable_deskew=enable_deskew,
            max_deskew_deg=max_deskew_deg,
        )
        if not res.applied:
            return (img.copy() if copy_if_unchanged else img), res
        return Image.fromarray(res.image, mode="L"), res

    if orig_mode == "RGBA":
        rgba = np.asarray(img)
        bgra = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)
        res = enhance_document_image(
            bgra,
            mode=parsed_mode,
            enable_deskew=enable_deskew,
            max_deskew_deg=max_deskew_deg,
        )
        if not res.applied:
            return (img.copy() if copy_if_unchanged else img), res
        out_rgba = cv2.cvtColor(res.image, cv2.COLOR_BGRA2RGBA)
        return Image.fromarray(out_rgba, mode="RGBA"), res

    if orig_mode == "P":
        has_alpha = "transparency" in img.info
        converted = img.convert("RGBA" if has_alpha else "RGB")
        arr = np.asarray(converted)
        cv_arr = cv2.cvtColor(
            arr,
            cv2.COLOR_RGBA2BGRA if has_alpha else cv2.COLOR_RGB2BGR,
        )
        res = enhance_document_image(
            cv_arr,
            mode=parsed_mode,
            enable_deskew=enable_deskew,
            max_deskew_deg=max_deskew_deg,
        )
        if not res.applied:
            return (img.copy() if copy_if_unchanged else img), res
        out_arr = cv2.cvtColor(
            res.image,
            cv2.COLOR_BGRA2RGBA if has_alpha else cv2.COLOR_BGR2RGB,
        )
        out_pil = Image.fromarray(out_arr, mode="RGBA" if has_alpha else "RGB")
        if has_alpha:
            return out_pil.convert("P", palette=Image.Palette.ADAPTIVE), res
        return out_pil.quantize(colors=256), res

    # RGB and any other color modes (e.g. LA, CMYK, 1) -> normalize cleanly via RGB
    rgb_img = img if orig_mode == "RGB" else img.convert("RGB")
    rgb = np.asarray(rgb_img)
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    res = enhance_document_image(
        bgr,
        mode=parsed_mode,
        enable_deskew=enable_deskew,
        max_deskew_deg=max_deskew_deg,
    )
    if not res.applied:
        return (img.copy() if copy_if_unchanged else img), res
    out_rgb = cv2.cvtColor(res.image, cv2.COLOR_BGR2RGB)
    out_pil = Image.fromarray(out_rgb, mode="RGB")
    if orig_mode == "1":
        return out_pil.convert("1"), res
    if orig_mode == "LA":
        return out_pil.convert("LA"), res
    return out_pil, res
