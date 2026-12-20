"""Pure-local faint watermark attenuation in OpenCV 8-bit CIE Lab space.

Zero network imports, O(1) per-frame memory, and CancelToken-aware. Operates
strictly on already-cleared frames inside Z1 sanitization after policy gates.
All L*/a*/b* thresholds use OpenCV 8-bit ``cv2.COLOR_BGR2LAB`` scale
(L in [0, 255], a and b in [0, 255] centered at 128).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

from video_scribe.cancellation import CancelToken
from video_scribe.privacy.restoration_gate import (
    RestorationAdmissionDecision,
    RestorationFidelityReport,
    evaluate_restoration_admission,
    verify_restoration_fidelity,
)
from video_scribe.schemas.privacy import (
    C2paVerificationStatus,
    DetectionEvidence,
    IssuerMarkChangeAuthorization,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    SourceClassification,
)

__all__ = [
    "GuardedWatermarkAttenuationResult",
    "WatermarkAttenuationMode",
    "WatermarkAttenuationResult",
    "attenuate_faint_watermarks",
    "attenuate_faint_watermarks_guarded",
    "attenuate_faint_watermarks_pil",
    "clean_residual_moire_watermarks",
    "clean_residual_moire_watermarks_pil",
]

_MIN_SIDE = 24
_DARK_MEDIAN_L_THRESH = 95.0
_DARK_PAPER_L_THRESH = 120.0


class WatermarkAttenuationMode(StrEnum):
    """Faint watermark attenuation operating mode."""

    OFF = "off"
    AUTO = "auto"
    ON = "on"


@dataclass(frozen=True, slots=True)
class WatermarkAttenuationResult:
    """Output array and before/after telemetry from faint watermark attenuation."""

    image: np.ndarray
    applied: bool
    mode: WatermarkAttenuationMode
    detected_faint_watermark: bool
    watermark_pixel_ratio: float
    before_bg_std: float
    after_bg_std: float
    ink_retention_ratio: float


def _check_cancel(cancel_token: CancelToken | None) -> None:
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()


def _parse_mode(mode: WatermarkAttenuationMode | str) -> WatermarkAttenuationMode:
    if isinstance(mode, WatermarkAttenuationMode):
        return mode
    if isinstance(mode, str):
        try:
            return WatermarkAttenuationMode(mode.strip().lower())
        except ValueError as exc:
            raise ValueError(
                f"Invalid watermark_attenuation mode {mode!r}; expected 'off', 'auto', or 'on'"
            ) from exc
    raise ValueError(
        f"Invalid watermark_attenuation mode {mode!r}; expected WatermarkAttenuationMode or str"
    )


def _to_uint8_contiguous(image: np.ndarray) -> npt.NDArray[np.uint8]:
    arr = np.ascontiguousarray(image)
    if arr.dtype == np.uint8:
        return arr
    if np.issubdtype(arr.dtype, np.floating):
        max_val = float(np.max(arr)) if arr.size else 0.0
        if max_val <= 1.0 + 1e-6 and float(np.min(arr)) >= -1e-6:
            arr = arr * 255.0
    return np.clip(arr, 0, 255).astype(np.uint8)


def _extract_bgr_and_alpha(
    image_u8: npt.NDArray[np.uint8],
) -> tuple[npt.NDArray[np.uint8], npt.NDArray[np.uint8] | None, str]:
    if image_u8.ndim == 2:
        return np.ascontiguousarray(cv2.cvtColor(image_u8, cv2.COLOR_GRAY2BGR)), None, "gray2d"
    if image_u8.ndim == 3:
        ch = image_u8.shape[2]
        if ch == 1:
            g = np.ascontiguousarray(image_u8[:, :, 0])
            return np.ascontiguousarray(cv2.cvtColor(g, cv2.COLOR_GRAY2BGR)), None, "gray3d"
        if ch == 3:
            return image_u8, None, "bgr"
        if ch == 4:
            bgr = np.ascontiguousarray(image_u8[:, :, :3])
            alpha = np.ascontiguousarray(image_u8[:, :, 3])
            return bgr, alpha, "bgra"
    raise ValueError(f"Unsupported image shape {image_u8.shape}; expected 2D or 3D (1/3/4 ch)")


def _restore_channel_format(
    bgr: npt.NDArray[np.uint8],
    alpha: npt.NDArray[np.uint8] | None,
    channel_kind: str,
) -> npt.NDArray[np.uint8]:
    if channel_kind == "gray2d":
        return np.ascontiguousarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    if channel_kind == "gray3d":
        return np.ascontiguousarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)[:, :, np.newaxis])
    if channel_kind == "bgra":
        assert alpha is not None
        return np.ascontiguousarray(np.dstack([bgr, alpha]))
    return bgr


def _detect_faint_watermark_gate(bgr: npt.NDArray[np.uint8]) -> tuple[bool, float]:
    """Check whether distributed faint low-chroma strokes exist outside text halos."""
    h, w = bgr.shape[:2]
    scale = min(1.0, 640.0 / float(max(h, w)))
    if scale < 1.0:
        sw = max(32, int(round(w * scale)))
        sh = max(32, int(round(h * scale)))
        small = np.ascontiguousarray(cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA))
    else:
        sw, sh = w, h
        small = bgr

    lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)
    l_u8 = lab[:, :, 0]
    a_u8 = lab[:, :, 1]
    b_u8 = lab[:, :, 2]
    l_f = l_u8.astype(np.float32)

    l_med = cv2.medianBlur(l_u8, 15).astype(np.float32)
    l_close = cv2.morphologyEx(
        l_u8,
        cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11)),
    ).astype(np.float32)

    a_med = cv2.medianBlur(a_u8, 15).astype(np.float32)
    b_med = cv2.medianBlur(b_u8, 15).astype(np.float32)
    chroma = np.hypot(a_u8.astype(np.float32) - a_med, b_u8.astype(np.float32) - b_med)

    l_grad = cv2.morphologyEx(l_u8, cv2.MORPH_GRADIENT, np.ones((3, 3), dtype=np.uint8))
    ink = ((l_close - l_f) >= 45.0) | ((l_grad >= 36) & ((l_close - l_f) >= 24.0))
    ink_halo = cv2.dilate(ink.astype(np.uint8), np.ones((7, 7), dtype=np.uint8)) > 0

    stroke_wm = (
        (~ink_halo)
        & (chroma < 18.0)
        & ((l_close - l_f) >= 6.0)
        & ((l_med - l_f) >= 4.0)
        & ((l_close - l_f) < 55.0)
    )
    stroke_ratio = float(np.mean(stroke_wm))
    if stroke_ratio < 0.0012:
        return False, stroke_ratio

    gh, gw = max(1, sh // 4), max(1, sw // 4)
    active_cells = 0
    for r in range(4):
        y0 = r * gh
        y1 = (r + 1) * gh if r < 3 else sh
        for c in range(4):
            x0 = c * gw
            x1 = (c + 1) * gw if c < 3 else sw
            if float(np.mean(stroke_wm[y0:y1, x0:x1])) >= 0.0015:
                active_cells += 1
    return active_cells >= 3, stroke_ratio


def clean_residual_moire_watermarks(
    image: np.ndarray,
    *,
    cancel_token: CancelToken | None = None,
) -> npt.NDArray[np.uint8]:
    """Wash isolated vertical LCD moire-watermark streaks on bright white paper.

    Strictly preserves real document content on screen-recorded/photographed pages:
    - core and thin text strokes (``gray < 196``, dilated 5x5 for smooth halos),
    - vivid/colored diagrams and highlights (``chroma > 10.0``),
    - uniform light-gray shaded boxes such as table headers/code blocks (``med15 < 238``),
    - underlines and short horizontal strokes (``>= 9px`` wide, ``gray < 230``),
    - continuous vertical table borders (``>= 45px`` tall, ``gray < 218``),
    - thin diagonal lines, curves, arrows, and light characters (8-connected
      components of ``gray < 214`` with horizontal width ``>= 6px``).

    Only high-frequency dips (``med15 - gray >= 4``) outside all protected regions
    are lifted toward white, leaving smooth low-frequency digital shading intact.
    """
    _check_cancel(cancel_token)
    image_u8 = _to_uint8_contiguous(image)
    if (
        image_u8.ndim < 2
        or image_u8.size == 0
        or min(image_u8.shape[0], image_u8.shape[1]) < _MIN_SIDE
    ):
        return image_u8

    bgr, alpha, channel_kind = _extract_bgr_and_alpha(image_u8)
    _check_cancel(cancel_token)

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    # Dark-theme / dim-page guard: only operate on bright light-theme pages
    step_y = max(1, gray.shape[0] // 256)
    step_x = max(1, gray.shape[1] // 256)
    if float(np.percentile(gray[::step_y, ::step_x], 90)) < 230.0:
        return image_u8

    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    a_f = lab[:, :, 1].astype(np.float32) - 128.0
    b_f = lab[:, :, 2].astype(np.float32) - 128.0
    chroma = np.hypot(a_f, b_f)

    k5 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    k3 = np.ones((3, 3), dtype=np.uint8)

    core_ink = (gray < 196).astype(np.uint8)
    ink_protect = cv2.dilate(core_ink, k5, iterations=1) > 0
    vivid_protect = cv2.dilate((chroma > 10.0).astype(np.uint8), k5, iterations=1) > 0

    med15 = cv2.medianBlur(gray, 15)
    shaded_box = cv2.dilate((med15 < 238).astype(np.uint8), k5, iterations=1) > 0

    h_cand = (gray < 230).astype(np.uint8)
    h_lines = cv2.morphologyEx(h_cand, cv2.MORPH_OPEN, np.ones((1, 9), dtype=np.uint8)) > 0

    v_cand = (gray < 218).astype(np.uint8)
    v_lines = cv2.morphologyEx(v_cand, cv2.MORPH_OPEN, np.ones((45, 1), dtype=np.uint8)) > 0
    line_protect = cv2.dilate((h_lines | v_lines).astype(np.uint8), k3, iterations=1) > 0

    _check_cancel(cancel_token)
    thin_cand = (gray < 214).astype(np.uint8)
    n_lbl, lbl_map, stats, _ = cv2.connectedComponentsWithStats(thin_cand, connectivity=8)
    wide_mask = np.zeros_like(thin_cand)
    if n_lbl > 1:
        keep_ids = np.where(stats[1:, cv2.CC_STAT_WIDTH] >= 6)[0] + 1
        if keep_ids.size > 0:
            lut = np.zeros(n_lbl, dtype=np.uint8)
            lut[keep_ids] = 1
            wide_mask = lut[lbl_map]
    thin_protect = cv2.dilate(wide_mask, k3, iterations=1) > 0

    protected = ink_protect | vivid_protect | shaded_box | line_protect | thin_protect
    hf_dip = (med15.astype(np.float32) - gray.astype(np.float32)) >= 4.0
    wash_pixels = (~protected) & hf_dip
    if not bool(np.any(wash_pixels)):
        return image_u8

    wash_w = cv2.GaussianBlur((~protected).astype(np.float32), (3, 3), 0.7)
    wash_w = np.where(
        (~hf_dip) | core_ink.astype(bool) | (chroma > 10.0) | h_lines | (wide_mask > 0),
        0.0,
        wash_w,
    )
    out_f = bgr.astype(np.float32)
    out_f = out_f + wash_w[:, :, None] * (255.0 - out_f)
    out_bgr: npt.NDArray[np.uint8] = np.ascontiguousarray(
        np.clip(out_f, 0, 255).astype(np.uint8),
        dtype=np.uint8,
    )
    return _restore_channel_format(out_bgr, alpha, channel_kind)


def clean_residual_moire_watermarks_pil(
    img: Image.Image,
    *,
    copy_if_unchanged: bool = True,
    cancel_token: CancelToken | None = None,
) -> Image.Image:
    """Pillow wrapper around :func:`clean_residual_moire_watermarks`."""
    _check_cancel(cancel_token)
    orig_mode = img.mode
    if orig_mode == "L":
        arr = np.asarray(img)
        cleaned = clean_residual_moire_watermarks(arr, cancel_token=cancel_token)
        if np.array_equal(cleaned, arr):
            return img.copy() if copy_if_unchanged else img
        return Image.fromarray(cleaned, mode="L")
    if orig_mode == "RGBA":
        rgba = np.asarray(img)
        bgra = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)
        cleaned = clean_residual_moire_watermarks(bgra, cancel_token=cancel_token)
        if np.array_equal(cleaned, bgra):
            return img.copy() if copy_if_unchanged else img
        return Image.fromarray(cv2.cvtColor(cleaned, cv2.COLOR_BGRA2RGBA), mode="RGBA")
    rgb_img = img if orig_mode == "RGB" else img.convert("RGB")
    try:
        bgr = cv2.cvtColor(np.asarray(rgb_img), cv2.COLOR_RGB2BGR)
    finally:
        if rgb_img is not img:
            rgb_img.close()
    cleaned = clean_residual_moire_watermarks(bgr, cancel_token=cancel_token)
    if np.array_equal(cleaned, bgr):
        return img.copy() if copy_if_unchanged else img
    out_pil = Image.fromarray(cv2.cvtColor(cleaned, cv2.COLOR_BGR2RGB), mode="RGB")
    if orig_mode in {"1", "LA", "P"}:
        try:
            return out_pil.convert(orig_mode)
        finally:
            out_pil.close()
    return out_pil


def attenuate_faint_watermarks(
    image: np.ndarray,
    *,
    mode: WatermarkAttenuationMode | str = WatermarkAttenuationMode.AUTO,
    strength: float = 0.92,
    clean_moire_residuals: bool = False,
    cancel_token: CancelToken | None = None,
) -> WatermarkAttenuationResult:
    """Attenuate faint low-chroma tiled/diagonal watermarks in OpenCV 8-bit Lab space."""
    _check_cancel(cancel_token)
    parsed_mode = _parse_mode(mode)
    clamped_strength = float(np.clip(float(strength), 0.0, 1.0))

    image_u8 = _to_uint8_contiguous(image)
    if (
        parsed_mode == WatermarkAttenuationMode.OFF
        or image_u8.ndim < 2
        or image_u8.size == 0
        or min(image_u8.shape[0], image_u8.shape[1]) < _MIN_SIDE
        or clamped_strength <= 0.0
    ):
        return WatermarkAttenuationResult(
            image=image_u8,
            applied=False,
            mode=parsed_mode,
            detected_faint_watermark=False,
            watermark_pixel_ratio=0.0,
            before_bg_std=0.0,
            after_bg_std=0.0,
            ink_retention_ratio=1.0,
        )
    h, w = image_u8.shape[:2]

    bgr, alpha, channel_kind = _extract_bgr_and_alpha(image_u8)
    _check_cancel(cancel_token)

    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l_u8 = lab[:, :, 0]
    a_u8 = lab[:, :, 1]
    b_u8 = lab[:, :, 2]

    step = max(1, max(h, w) // 512)
    l_sub = l_u8[::step, ::step]
    median_l = float(np.median(l_sub))
    paper_l = float(np.percentile(l_sub, 90))
    bright_sub = l_sub[l_sub >= max(100.0, paper_l - 45.0)]
    coarse_bg_std = float(np.std(bright_sub)) if bright_sub.size > 0 else 0.0

    # Dark-theme guard (OpenCV 8-bit Lab)
    if median_l < _DARK_MEDIAN_L_THRESH or paper_l < _DARK_PAPER_L_THRESH:
        return WatermarkAttenuationResult(
            image=image_u8,
            applied=False,
            mode=parsed_mode,
            detected_faint_watermark=False,
            watermark_pixel_ratio=0.0,
            before_bg_std=coarse_bg_std,
            after_bg_std=coarse_bg_std,
            ink_retention_ratio=1.0,
        )

    _check_cancel(cancel_token)
    detected_wm, _gate_ratio = _detect_faint_watermark_gate(bgr)
    if parsed_mode == WatermarkAttenuationMode.AUTO and not detected_wm:
        return WatermarkAttenuationResult(
            image=image_u8,
            applied=False,
            mode=parsed_mode,
            detected_faint_watermark=False,
            watermark_pixel_ratio=0.0,
            before_bg_std=coarse_bg_std,
            after_bg_std=coarse_bg_std,
            ink_retention_ratio=1.0,
        )

    _check_cancel(cancel_token)
    # Local bright-paper envelope on max-side 320px downsample
    ds_scale = min(1.0, 320.0 / float(max(h, w)))
    ds_w = max(16, int(round(w * ds_scale)))
    ds_h = max(16, int(round(h * ds_scale)))
    l_small = cv2.resize(l_u8, (ds_w, ds_h), interpolation=cv2.INTER_AREA)
    a_small = cv2.resize(a_u8, (ds_w, ds_h), interpolation=cv2.INTER_AREA)
    b_small = cv2.resize(b_u8, (ds_w, ds_h), interpolation=cv2.INTER_AREA)

    close_k = max(5, int(round(min(ds_h, ds_w) * 0.03)) | 1)
    close_kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_k, close_k))
    l_env = cv2.medianBlur(cv2.morphologyEx(l_small, cv2.MORPH_CLOSE, close_kern), 5)
    chroma_k = max(5, (close_k + 2) | 1)
    a_env = cv2.medianBlur(a_small, chroma_k)
    b_env = cv2.medianBlur(b_small, chroma_k)

    local_paper_l = cv2.resize(l_env, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
    bg_a = cv2.resize(a_env, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
    bg_b = cv2.resize(b_env, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)

    l_f = l_u8.astype(np.float32)
    a_f = a_u8.astype(np.float32)
    b_f = b_u8.astype(np.float32)

    local_drop = local_paper_l - l_f
    chroma = np.hypot(a_f - bg_a, b_f - bg_b)

    strong_ink = (local_drop >= 24.0) & (chroma < 22.0)
    if int(np.count_nonzero(strong_ink)) >= 64:
        ink_peak = float(np.percentile(local_drop[strong_ink], 95))
        ink_thresh = float(np.clip(0.30 * ink_peak, 36.0, 68.0))
    else:
        ink_thresh = float(np.clip(0.24 * paper_l, 36.0, 68.0))

    _check_cancel(cancel_token)
    l_grad = cv2.morphologyEx(l_u8, cv2.MORPH_GRADIENT, np.ones((3, 3), dtype=np.uint8)).astype(
        np.float32
    )
    vivid_mask = cv2.dilate((chroma > 22.0).astype(np.uint8), np.ones((5, 5), dtype=np.uint8)) > 0
    core_ink = (local_drop >= ink_thresh) & (chroma < 24.0)
    fine_stroke = (l_grad >= 36.0) & (local_drop >= 24.0)

    line_cand = ((local_drop >= 14.0) & (chroma < 22.0)).astype(np.uint8)
    horiz_lines = (
        cv2.morphologyEx(line_cand, cv2.MORPH_OPEN, np.ones((1, max(15, w // 40)), dtype=np.uint8))
        > 0
    )
    vert_lines = (
        cv2.morphologyEx(line_cand, cv2.MORPH_OPEN, np.ones((max(15, h // 40), 1), dtype=np.uint8))
        > 0
    )
    ink_or_line = (core_ink | fine_stroke | horiz_lines | vert_lines).astype(np.uint8)
    ink_protect = cv2.dilate(ink_or_line, np.ones((3, 3), dtype=np.uint8), iterations=1) > 0
    protected_mask = vivid_mask | ink_protect

    w_low = np.clip((local_drop - 4.0) / 6.0, 0.0, 1.0)
    w_high = np.clip((ink_thresh - local_drop) / max(8.0, 0.25 * ink_thresh), 0.0, 1.0)
    w_chroma = np.clip((18.0 - chroma) / 6.0, 0.0, 1.0)
    w_wm = np.where((~protected_mask) & (local_drop < ink_thresh), w_low * w_high * w_chroma, 0.0)

    wm_pixels = (w_wm >= 0.20) & (local_drop >= 4.0)
    wm_ratio = float(np.mean(wm_pixels))

    bg_eval = (~protected_mask) & (l_f >= max(90.0, paper_l - 65.0))
    before_bg_std = float(np.std(l_f[bg_eval])) if np.any(bg_eval) else coarse_bg_std

    if wm_ratio <= 1e-6:
        return WatermarkAttenuationResult(
            image=image_u8,
            applied=False,
            mode=parsed_mode,
            detected_faint_watermark=False,
            watermark_pixel_ratio=0.0,
            before_bg_std=before_bg_std,
            after_bg_std=before_bg_std,
            ink_retention_ratio=1.0,
        )

    _check_cancel(cancel_token)
    eff_w = clamped_strength * w_wm
    l_out = np.clip(l_f + eff_w * (local_paper_l - l_f), 0.0, 255.0)
    a_out = np.clip(a_f + eff_w * (bg_a - a_f), 0.0, 255.0)
    b_out = np.clip(b_f + eff_w * (bg_b - b_f), 0.0, 255.0)

    after_bg_std = float(np.std(l_out[bg_eval])) if np.any(bg_eval) else before_bg_std
    if np.any(core_ink):
        ink_retention = float(np.mean(np.abs(l_out[core_ink] - l_f[core_ink]) <= 5.0))
    else:
        ink_retention = 1.0

    out_lab = np.stack(
        [
            l_out.astype(np.uint8),
            a_out.astype(np.uint8),
            b_out.astype(np.uint8),
        ],
        axis=-1,
    )
    out_bgr: npt.NDArray[np.uint8] = np.ascontiguousarray(
        cv2.cvtColor(out_lab, cv2.COLOR_LAB2BGR),
        dtype=np.uint8,
    )
    if clean_moire_residuals:
        out_bgr = clean_residual_moire_watermarks(out_bgr, cancel_token=cancel_token)
    final_img = _restore_channel_format(out_bgr, alpha, channel_kind)

    return WatermarkAttenuationResult(
        image=final_img,
        applied=True,
        mode=parsed_mode,
        detected_faint_watermark=detected_wm,
        watermark_pixel_ratio=wm_ratio,
        before_bg_std=before_bg_std,
        after_bg_std=after_bg_std,
        ink_retention_ratio=ink_retention,
    )


def attenuate_faint_watermarks_pil(
    img: Image.Image,
    *,
    mode: WatermarkAttenuationMode | str = WatermarkAttenuationMode.AUTO,
    strength: float = 0.92,
    clean_moire_residuals: bool = False,
    copy_if_unchanged: bool = True,
    cancel_token: CancelToken | None = None,
) -> tuple[Image.Image, WatermarkAttenuationResult]:
    """Pillow-friendly wrapper around :func:`attenuate_faint_watermarks`."""
    _check_cancel(cancel_token)
    parsed_mode = _parse_mode(mode)
    orig_mode = img.mode

    if orig_mode == "L":
        arr = np.asarray(img)
        res = attenuate_faint_watermarks(
            arr,
            mode=parsed_mode,
            strength=strength,
            clean_moire_residuals=clean_moire_residuals,
            cancel_token=cancel_token,
        )
        if not res.applied:
            return (img.copy() if copy_if_unchanged else img), res
        return Image.fromarray(res.image, mode="L"), res

    if orig_mode == "RGBA":
        rgba = np.asarray(img)
        bgra = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)
        res = attenuate_faint_watermarks(
            bgra,
            mode=parsed_mode,
            strength=strength,
            clean_moire_residuals=clean_moire_residuals,
            cancel_token=cancel_token,
        )
        if not res.applied:
            return (img.copy() if copy_if_unchanged else img), res
        out_rgba = cv2.cvtColor(res.image, cv2.COLOR_BGRA2RGBA)
        return Image.fromarray(out_rgba, mode="RGBA"), res

    if orig_mode == "P":
        has_alpha = "transparency" in img.info
        converted = img.convert("RGBA" if has_alpha else "RGB")
        try:
            arr = np.asarray(converted)
            cv_arr = cv2.cvtColor(
                arr,
                cv2.COLOR_RGBA2BGRA if has_alpha else cv2.COLOR_RGB2BGR,
            )
        finally:
            converted.close()
        res = attenuate_faint_watermarks(
            cv_arr,
            mode=parsed_mode,
            strength=strength,
            clean_moire_residuals=clean_moire_residuals,
            cancel_token=cancel_token,
        )
        if not res.applied:
            return (img.copy() if copy_if_unchanged else img), res
        out_arr = cv2.cvtColor(
            res.image,
            cv2.COLOR_BGRA2RGBA if has_alpha else cv2.COLOR_BGR2RGB,
        )
        out_pil = Image.fromarray(out_arr, mode="RGBA" if has_alpha else "RGB")
        try:
            if has_alpha:
                return out_pil.convert("P", palette=Image.Palette.ADAPTIVE), res
            return out_pil.quantize(colors=256), res
        finally:
            out_pil.close()

    rgb_img = img if orig_mode == "RGB" else img.convert("RGB")
    try:
        rgb = np.asarray(rgb_img)
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    finally:
        if rgb_img is not img:
            rgb_img.close()
    res = attenuate_faint_watermarks(
        bgr,
        mode=parsed_mode,
        strength=strength,
        clean_moire_residuals=clean_moire_residuals,
        cancel_token=cancel_token,
    )
    if not res.applied:
        return (img.copy() if copy_if_unchanged else img), res
    out_rgb = cv2.cvtColor(res.image, cv2.COLOR_BGR2RGB)
    out_pil = Image.fromarray(out_rgb, mode="RGB")
    if orig_mode == "1":
        try:
            return out_pil.convert("1"), res
        finally:
            out_pil.close()
    if orig_mode == "LA":
        try:
            return out_pil.convert("LA"), res
        finally:
            out_pil.close()
    return out_pil, res


@dataclass(frozen=True, slots=True)
class GuardedWatermarkAttenuationResult:
    """Result of 2-stage gated attenuation with post-restoration fidelity rollback."""

    image: np.ndarray
    applied: bool
    mode: WatermarkAttenuationMode
    admission: RestorationAdmissionDecision
    attenuation: WatermarkAttenuationResult | None
    fidelity: RestorationFidelityReport | None
    rolled_back: bool
    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]


def _to_rgb_view(
    image_u8: npt.NDArray[np.uint8],
    *,
    input_color_order: Literal["bgr", "rgb"],
) -> npt.NDArray[np.uint8]:
    bgr, _alpha, _kind = _extract_bgr_and_alpha(image_u8)
    if input_color_order == "rgb" and image_u8.ndim == 3 and image_u8.shape[2] >= 3:
        return np.ascontiguousarray(image_u8[:, :, :3])
    return np.ascontiguousarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))


def _swap_rb_if_rgb(
    arr: npt.NDArray[np.uint8],
    *,
    input_color_order: Literal["bgr", "rgb"],
    to_bgr: bool,
) -> npt.NDArray[np.uint8]:
    if input_color_order != "rgb" or arr.ndim != 3 or arr.shape[2] < 3:
        return arr
    if arr.shape[2] == 4:
        code = cv2.COLOR_RGBA2BGRA if to_bgr else cv2.COLOR_BGRA2RGBA
    else:
        code = cv2.COLOR_RGB2BGR if to_bgr else cv2.COLOR_BGR2RGB
    return np.ascontiguousarray(cv2.cvtColor(arr, code))


def _guarded_noop(
    image_u8: npt.NDArray[np.uint8],
    parsed_mode: WatermarkAttenuationMode,
    admission: RestorationAdmissionDecision,
    *,
    attenuation: WatermarkAttenuationResult | None = None,
    fidelity: RestorationFidelityReport | None = None,
    rolled_back: bool = False,
    decision: PrivacyDecision,
    reason_codes: tuple[ReasonCode, ...],
) -> GuardedWatermarkAttenuationResult:
    return GuardedWatermarkAttenuationResult(
        image=image_u8.copy(), applied=False, mode=parsed_mode, admission=admission,
        attenuation=attenuation, fidelity=fidelity, rolled_back=rolled_back,
        decision=decision, reason_codes=reason_codes,
    )


def attenuate_faint_watermarks_guarded(
    image: np.ndarray,
    *,
    mode: WatermarkAttenuationMode | str = WatermarkAttenuationMode.AUTO,
    strength: float = 0.92,
    is_screen_photo: bool | None = None,
    c2pa_status: C2paVerificationStatus = C2paVerificationStatus.ABSENT,
    implicit_signals: Sequence[DetectionEvidence] = (),
    source_classification: SourceClassification = SourceClassification.UNKNOWN,
    issuer_auth: IssuerMarkChangeAuthorization | None = None,
    job_id: str | None = None,
    mark_family_id: str | None = None,
    allowed_issuer_authority_refs: Sequence[str] | AbstractSet[str] = (),
    privacy_mode: PrivacyMode = PrivacyMode.STRICT,
    now_utc: datetime | None = None,
    min_ink_retention: float = 0.98,
    min_ssim: float = 0.985,
    min_psnr_db: float = 35.0,
    ocr_canaries_before: Sequence[str] = (),
    ocr_canary_extractor: Callable[[np.ndarray], Sequence[str]] | None = None,
    input_color_order: Literal["bgr", "rgb"] = "bgr",
    cancel_token: CancelToken | None = None,
) -> GuardedWatermarkAttenuationResult:
    """Execute Stage-A admission gate, Lab attenuation, and Stage-B fidelity rollback."""
    _check_cancel(cancel_token)
    parsed_mode = _parse_mode(mode)
    image_u8 = _to_uint8_contiguous(image)
    before_rgb = _to_rgb_view(image_u8, input_color_order=input_color_order)
    uncertain = (
        PrivacyDecision.LOCAL_ONLY
        if privacy_mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}
        else PrivacyDecision.REVIEW
    )
    admission = evaluate_restoration_admission(
        before_rgb,
        is_screen_photo=is_screen_photo,
        c2pa_status=c2pa_status,
        implicit_signals=implicit_signals,
        source_classification=source_classification,
        issuer_auth=issuer_auth,
        requested_mode=parsed_mode.value,
        job_id=job_id,
        mark_family_id=mark_family_id,
        allowed_issuer_authority_refs=allowed_issuer_authority_refs,
        privacy_mode=privacy_mode,
        now_utc=now_utc,
    )
    if not admission.allowed or admission.allowed_method != "authorized_lab_attenuation":
        reasons = (
            (*admission.reason_codes, ReasonCode.AUTHORIZED_SOURCE_MISSING)
            if admission.allowed
            else admission.reason_codes
        )
        return _guarded_noop(
            image_u8,
            parsed_mode,
            admission,
            decision=uncertain if admission.allowed else admission.decision,
            reason_codes=reasons,
        )

    att_input = _swap_rb_if_rgb(image_u8, input_color_order=input_color_order, to_bgr=True)
    wm_res = attenuate_faint_watermarks(
        att_input, mode=parsed_mode, strength=strength, cancel_token=cancel_token
    )
    if not wm_res.applied:
        return _guarded_noop(
            image_u8,
            parsed_mode,
            admission,
            attenuation=wm_res,
            decision=admission.decision,
            reason_codes=admission.reason_codes,
        )

    out_img = _swap_rb_if_rgb(wm_res.image, input_color_order=input_color_order, to_bgr=False)
    after_rgb = _to_rgb_view(out_img, input_color_order=input_color_order)
    after_canaries = (
        tuple(ocr_canary_extractor(after_rgb))
        if ocr_canary_extractor is not None
        else tuple(ocr_canaries_before)
    )
    fidelity = verify_restoration_fidelity(
        before_rgb,
        after_rgb,
        ocr_canaries_before=ocr_canaries_before,
        ocr_canaries_after=after_canaries,
        min_ink_retention=min_ink_retention,
        min_ssim=min_ssim,
        min_psnr_db=min_psnr_db,
    )
    if not fidelity.passed or fidelity.rolled_back:
        return _guarded_noop(
            image_u8,
            parsed_mode,
            admission,
            attenuation=wm_res,
            fidelity=fidelity,
            rolled_back=True,
            decision=uncertain,
            reason_codes=fidelity.reason_codes,
        )
    return GuardedWatermarkAttenuationResult(
        image=out_img,
        applied=True,
        mode=parsed_mode,
        admission=admission,
        attenuation=wm_res,
        fidelity=fidelity,
        rolled_back=False,
        decision=admission.decision,
        reason_codes=(),
    )
