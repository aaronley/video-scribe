"""Safe 6-gate 4-point document perspective rectification (Phase 8.3).

Implements ``docs/architecture/09-photo-quality-contract.md`` §3:
- Rectifies tilted/trapezoidal paper sheets or angled monitors sitting on a
  contrasting desk/bezel BEFORE keyframe materialization so VLM recognition,
  ``bbox_norm`` figure crops, inspection report thumbnails, and ``revise`` all
  share the exact same coordinate space.
- Enforces 6 strict anti-false-crop gates so ``dewarp="auto"`` never crops an
  inner table, callout card, or dark code block inside a document page and never
  mutates clean digital screenshots.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

import cv2
import numpy as np
from PIL import Image

from video_scribe.ingest.enhance import detect_screen_photo

DEWARP_MODES: tuple[str, ...] = ("auto", "on", "off")
DewarpMode = Literal["auto", "on", "off"]

_MIN_DEWARP_SIDE = 120
_WORK_MAX_SIDE = 640
_MIN_AREA_RATIO = 0.35
_MAX_AREA_RATIO = 0.96
_MIN_CORNER_ANGLE_DEG = 55.0
_MAX_CORNER_ANGLE_DEG = 125.0
_MIN_WORK_EDGE_PX = 32.0
_MIN_EDGE_RATIO_TRIGGER = 1.04
_MAX_EDGE_RATIO_BOUND = 2.2
_MIN_TILT_TRIGGER_DEG = 2.0
_MIN_ASPECT = 0.35
_MAX_ASPECT = 3.0
_MIN_RING_PIXELS = 64
_LIGHT_INT_P75_MIN = 145.0
_DARK_INT_MED_MAX = 115.0
_DARK_INT_P75_MAX = 145.0
_CONTRAST_MED_MIN = 25.0
_CONTRAST_TAIL_MIN = 12.0
_DARK_EXT_INK_L_THRESH = 105.0
_DARK_EXT_INK_FRAC_MAX = 0.025
_DARK_EXT_STD_MAX = 35.0
_LIGHT_EXT_BLACKHAT_KERNEL = 15
_LIGHT_EXT_BLACKHAT_THRESH = 28
_LIGHT_EXT_TEXT_FRAC_MAX = 0.015
_TEXT_GUARD_INNER_KERNEL = 11
_DEGENERATE_ASSESSMENT_REASONS = frozenset(
    {"digital_discrete_background", "empty_or_invalid", "too_small", "constant_image"}
)

__all__ = [
    "DEWARP_MODES",
    "DewarpMode",
    "DewarpResult",
    "detect_document_quad",
    "dewarp_document_image",
    "dewarp_pil_image",
]


@dataclass(frozen=True, slots=True)
class DewarpResult:
    """Output image and telemetry from 4-point document perspective rectification."""

    image: np.ndarray
    applied: bool
    mode: DewarpMode
    corners: tuple[tuple[float, float], ...] | None
    area_ratio: float
    max_edge_ratio: float
    max_tilt_deg: float
    reason: str
    homography: tuple[float, ...] | None = None


def _parse_mode(mode: DewarpMode | str) -> DewarpMode:
    if isinstance(mode, str):
        normalized = mode.strip().lower()
        if normalized in DEWARP_MODES:
            return normalized  # type: ignore[return-value]
    raise ValueError(
        f"Invalid dewarp mode {mode!r}; expected one of {', '.join(DEWARP_MODES)}"
    )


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
            return (
                np.ascontiguousarray(image_u8[:, :, :3]),
                np.ascontiguousarray(image_u8[:, :, 3]),
                "bgra",
            )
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


def _order_quad_corners(pts: np.ndarray) -> np.ndarray:
    """Order 4 convex quad points into ``[TL, TR, BR, BL]`` without collisions.

    Sorts cyclically clockwise around the centroid in image coordinates
    (``y`` downward -> ascending ``atan2(y - cy, x - cx)``), then rotates the
    cycle so ``argmin(x + y, y, x)`` is index 0 (``TL``).
    """
    coords = np.asarray(pts, dtype=np.float64).reshape(4, 2)
    cx = float(np.mean(coords[:, 0]))
    cy = float(np.mean(coords[:, 1]))
    order = sorted(
        range(4),
        key=lambda i: math.atan2(float(coords[i, 1]) - cy, float(coords[i, 0]) - cx),
    )
    cyclic = [coords[i] for i in order]
    tl_idx = min(
        range(4),
        key=lambda i: (
            float(cyclic[i][0] + cyclic[i][1]),
            float(cyclic[i][1]),
            float(cyclic[i][0]),
        ),
    )
    rotated = [cyclic[(tl_idx + k) % 4] for k in range(4)]
    return np.asarray(rotated, dtype=np.float32)


def _interior_angles_deg(quad: np.ndarray) -> list[float]:
    angles: list[float] = []
    for i in range(4):
        prev_pt = quad[(i - 1) % 4]
        curr_pt = quad[i]
        next_pt = quad[(i + 1) % 4]
        v1 = prev_pt - curr_pt
        v2 = next_pt - curr_pt
        n1 = float(np.linalg.norm(v1))
        n2 = float(np.linalg.norm(v2))
        if n1 < 1e-6 or n2 < 1e-6:
            return []
        cos_val = float(np.clip(np.dot(v1, v2) / (n1 * n2), -1.0, 1.0))
        angles.append(math.degrees(math.acos(cos_val)))
    return angles


def _directed_edge_tilts(quad: np.ndarray) -> float:
    """Compute max angular deviation of horizontal and vertical edges (no mod-90 folding)."""
    tl, tr, br, bl = quad[0], quad[1], quad[2], quad[3]
    tilts: list[float] = []
    for p1, p2 in ((tl, tr), (bl, br)):
        deg = abs(math.degrees(math.atan2(float(p2[1] - p1[1]), float(p2[0] - p1[0]))))
        tilts.append(min(deg, abs(180.0 - deg)))
    for p1, p2 in ((tl, bl), (tr, br)):
        deg = abs(math.degrees(math.atan2(float(p2[1] - p1[1]), float(p2[0] - p1[0]))))
        tilts.append(abs(90.0 - deg))
    return max(tilts)


def _collect_quad_candidates(bgr_work: np.ndarray) -> list[np.ndarray]:
    """Extract 4-vertex polygon candidates via Lab luminance + adaptive Canny paths."""
    wh, ww = bgr_work.shape[:2]
    lab = cv2.cvtColor(bgr_work, cv2.COLOR_BGR2LAB)
    l_chan = lab[:, :, 0]
    gray = cv2.cvtColor(bgr_work, cv2.COLOR_BGR2GRAY)

    candidates: list[np.ndarray] = []
    close_k = max(5, (min(wh, ww) // 40) | 1)
    close_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (close_k, close_k))

    def _harvest_from_binary(binary: np.ndarray) -> None:
        contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contours = sorted(contours, key=cv2.contourArea, reverse=True)[:5]
        for contour in contours:
            peri = cv2.arcLength(contour, True)
            if peri < 4.0 * _MIN_WORK_EDGE_PX:
                continue
            for eps in (0.015, 0.02, 0.03, 0.04, 0.05):
                approx = cv2.approxPolyDP(contour, eps * peri, True)
                if len(approx) == 4:
                    candidates.append(approx.reshape(4, 2).astype(np.float32))
                    break

    # Path A: Luminance sheet segmentation (both light-on-dark and dark-on-light polarities)
    l_blur = cv2.GaussianBlur(l_chan, (5, 5), 0)
    _, otsu_light = cv2.threshold(l_blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    for mask in (otsu_light, cv2.bitwise_not(otsu_light)):
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_kernel)
        _harvest_from_binary(closed)

    # Path B: Edge-based quad segmentation
    g_blur = cv2.GaussianBlur(gray, (5, 5), 0)
    med = float(np.median(g_blur))
    low = max(30, int(round(0.5 * med)))
    high = max(100, int(round(1.5 * med)))
    edges = cv2.Canny(g_blur, low, high)
    edges = cv2.dilate(edges, np.ones((3, 3), dtype=np.uint8), iterations=1)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), dtype=np.uint8))
    _harvest_from_binary(edges)

    return candidates


def _check_gate5_contrast(
    quad: np.ndarray,
    l_work: np.ndarray,
    blackhat_work: np.ndarray,
) -> tuple[bool, str]:
    """Gate 5: verify interior-vs-exterior Lab L* contrast & anti-table/code-card/text guards."""
    wh, ww = l_work.shape
    mask = np.zeros((wh, ww), dtype=np.uint8)
    cv2.fillConvexPoly(mask, np.round(quad).astype(np.int32), 255)

    k5 = np.ones((5, 5), dtype=np.uint8)
    ring_k = max(13, (min(wh, ww) // 12) | 1)
    ring_kernel = np.ones((ring_k, ring_k), dtype=np.uint8)

    interior = cv2.erode(mask, k5) > 0
    outer_dil = cv2.dilate(mask, ring_kernel) > 0
    inner_guard = cv2.dilate(mask, k5) > 0
    exterior = outer_dil & (~inner_guard)

    if int(np.count_nonzero(interior)) < _MIN_RING_PIXELS:
        return False, "interior_too_small"
    if int(np.count_nonzero(exterior)) < _MIN_RING_PIXELS:
        return False, "exterior_ring_too_small"

    int_vals = l_work[interior].astype(np.float32)
    ext_vals = l_work[exterior].astype(np.float32)

    int_med = float(np.median(int_vals))
    int_p25 = float(np.percentile(int_vals, 25))
    int_p75 = float(np.percentile(int_vals, 75))
    ext_med = float(np.median(ext_vals))
    ext_p15 = float(np.percentile(ext_vals, 15))
    ext_p85 = float(np.percentile(ext_vals, 85))
    ext_std = float(np.std(ext_vals))

    # Polarity 1: Light document sheet on darker desk / bezel
    if (
        int_p75 >= _LIGHT_INT_P75_MIN
        and (int_p75 - ext_med) >= _CONTRAST_MED_MIN
        and (int_p75 - ext_p85) >= _CONTRAST_TAIL_MIN
    ):
        # Anti-vignette / anti-exterior-text guard (Contract v1.2):
        # 11x11 (5px) border clearance avoids drop-shadows/bezel valleys while bounded
        # local ring + outer band detect readable text strokes in vignetted page margins.
        k_inner_text = np.ones(
            (_TEXT_GUARD_INNER_KERNEL, _TEXT_GUARD_INNER_KERNEL), dtype=np.uint8
        )
        inner_text_guard = cv2.dilate(mask, k_inner_text) > 0
        text_ring_k = max(21, (min(wh, ww) // 10) | 1)
        text_band_k = max(35, (min(wh, ww) // 4) | 1)
        ext_text_ring = (
            cv2.dilate(mask, np.ones((text_ring_k, text_ring_k), dtype=np.uint8)) > 0
        ) & (~inner_text_guard)
        ext_text_band = (
            cv2.dilate(mask, np.ones((text_band_k, text_band_k), dtype=np.uint8)) > 0
        ) & (~inner_text_guard)
        for region in (ext_text_ring, ext_text_band):
            if int(np.count_nonzero(region)) >= _MIN_RING_PIXELS:
                text_frac = float(np.mean(blackhat_work[region] >= _LIGHT_EXT_BLACKHAT_THRESH))
                if text_frac >= _LIGHT_EXT_TEXT_FRAC_MAX:
                    return False, "exterior_contains_text"
        return True, "light_sheet_on_dark"

    # Polarity 2: Dark-theme screen/sheet on brighter uniform desk/wall
    if (
        int_med <= _DARK_INT_MED_MAX
        and int_p75 <= _DARK_INT_P75_MAX
        and (ext_med - int_p25) >= _CONTRAST_MED_MIN
        and (ext_p15 - int_p25) >= _CONTRAST_TAIL_MIN
    ):
        ext_dark_ink_frac = float(np.mean(ext_vals < _DARK_EXT_INK_L_THRESH))
        if ext_dark_ink_frac < _DARK_EXT_INK_FRAC_MAX and ext_std < _DARK_EXT_STD_MAX:
            return True, "dark_sheet_on_light"
        return False, "exterior_contains_text"

    return False, "insufficient_border_contrast"


def detect_document_quad(
    image: np.ndarray,
    *,
    force: bool = False,
) -> tuple[np.ndarray | None, dict[str, Any]]:
    """Detect a verified outer document quad ``[TL, TR, BR, BL]`` in input coordinates."""
    empty_info: dict[str, Any] = {
        "area_ratio": 0.0,
        "max_edge_ratio": 1.0,
        "max_tilt_deg": 0.0,
        "reason": "empty_or_invalid",
    }
    if not isinstance(image, np.ndarray) or image.ndim < 2 or image.size == 0:
        return None, empty_info

    image_u8 = _to_uint8_contiguous(image)
    orig_h, orig_w = image_u8.shape[:2]
    if min(orig_h, orig_w) < _MIN_DEWARP_SIDE:
        return None, {**empty_info, "reason": "too_small"}

    if not force:
        assessment = detect_screen_photo(image_u8)
        if any(reason in _DEGENERATE_ASSESSMENT_REASONS for reason in assessment.reasons):
            return None, {**empty_info, "reason": "clean_digital"}

    bgr, _alpha, _kind = _extract_bgr_and_alpha(image_u8)
    scale = min(1.0, float(_WORK_MAX_SIDE) / float(max(orig_h, orig_w)))
    if scale < 1.0:
        work_w = max(64, int(round(orig_w * scale)))
        work_h = max(64, int(round(orig_h * scale)))
        bgr_work = cv2.resize(bgr, (work_w, work_h), interpolation=cv2.INTER_AREA)
    else:
        work_w, work_h = orig_w, orig_h
        bgr_work = bgr

    scale_x = float(orig_w) / float(work_w)
    scale_y = float(orig_h) / float(work_h)
    work_area = float(work_w * work_h)
    l_work = cv2.cvtColor(bgr_work, cv2.COLOR_BGR2LAB)[:, :, 0]
    # Light Gaussian smoothing averages out Floyd-Steinberg dither / sensor speckle
    # on dark desks (e.g. mode-'1' scans) while preserving real text stroke valleys.
    l_smoothed = cv2.GaussianBlur(l_work, (5, 5), 1.5)
    bh_kernel = cv2.getStructuringElement(
        cv2.MORPH_RECT,
        (_LIGHT_EXT_BLACKHAT_KERNEL, _LIGHT_EXT_BLACKHAT_KERNEL),
    )
    blackhat_work = cv2.morphologyEx(l_smoothed, cv2.MORPH_BLACKHAT, bh_kernel)

    candidates = _collect_quad_candidates(bgr_work)
    if not candidates:
        return None, {**empty_info, "reason": "no_quad_found"}

    best_quad: np.ndarray | None = None
    best_info: dict[str, Any] = {**empty_info, "reason": "no_valid_quad"}
    best_area_ratio = -1.0
    saw_flat = False
    saw_exterior_text = False

    for raw_pts in candidates:
        # Gate 2a: Convexity
        if not cv2.isContourConvex(raw_pts):
            continue

        # Gate 3: Collision-free centroid clockwise ordering rotated to TL
        quad = _order_quad_corners(raw_pts)

        # Gate 1: Area coverage
        area = float(cv2.contourArea(quad))
        area_ratio = area / work_area
        if not (_MIN_AREA_RATIO <= area_ratio <= _MAX_AREA_RATIO):
            continue

        # Gate 2b: Interior corner angles
        angles = _interior_angles_deg(quad)
        if len(angles) != 4 or any(
            not (_MIN_CORNER_ANGLE_DEG <= ang <= _MAX_CORNER_ANGLE_DEG) for ang in angles
        ):
            continue

        # Gate 3b & Gate 4: Edge lengths, distortion & aspect ratio
        tl, tr, br, bl = quad[0], quad[1], quad[2], quad[3]
        top_len = float(np.linalg.norm(tr - tl))
        bot_len = float(np.linalg.norm(br - bl))
        left_len = float(np.linalg.norm(bl - tl))
        right_len = float(np.linalg.norm(br - tr))
        if min(top_len, bot_len, left_len, right_len) < _MIN_WORK_EDGE_PX:
            continue

        est_w = max(top_len, bot_len)
        est_h = max(left_len, right_len)
        aspect = est_w / max(est_h, 1e-6)
        if not (_MIN_ASPECT <= aspect <= _MAX_ASPECT):
            continue

        max_edge_ratio = max(
            top_len / bot_len,
            bot_len / top_len,
            left_len / right_len,
            right_len / left_len,
        )
        if max_edge_ratio > _MAX_EDGE_RATIO_BOUND:
            continue

        max_tilt_deg = _directed_edge_tilts(quad)
        if max_edge_ratio < _MIN_EDGE_RATIO_TRIGGER and max_tilt_deg < _MIN_TILT_TRIGGER_DEG:
            saw_flat = True
            continue

        # Gate 5: Exterior-vs-interior contrast & anti-table/code-card/text guard
        ok_contrast, contrast_reason = _check_gate5_contrast(quad, l_work, blackhat_work)
        if not ok_contrast:
            if contrast_reason == "exterior_contains_text":
                saw_exterior_text = True
            continue

        if area_ratio > best_area_ratio:
            best_area_ratio = area_ratio
            best_quad = quad
            best_info = {
                "area_ratio": float(area_ratio),
                "max_edge_ratio": float(max_edge_ratio),
                "max_tilt_deg": float(max_tilt_deg),
                "reason": contrast_reason,
            }

    if best_quad is None:
        if saw_flat:
            fail_reason = "already_flat"
        elif saw_exterior_text:
            fail_reason = "exterior_contains_text"
        else:
            fail_reason = "no_valid_quad"
        return None, {
            **empty_info,
            "reason": fail_reason,
        }

    # Gate 6a: Map back to full-res coordinates clamped to image bounds
    full_quad = best_quad.copy().astype(np.float32)
    full_quad[:, 0] = np.clip(full_quad[:, 0] * scale_x, 0.0, float(orig_w - 1))
    full_quad[:, 1] = np.clip(full_quad[:, 1] * scale_y, 0.0, float(orig_h - 1))
    return full_quad, best_info


def dewarp_document_image(
    image: np.ndarray,
    *,
    mode: DewarpMode | str = "auto",
) -> DewarpResult:
    """Detect and perspective-rectify a tilted document sheet in-memory."""
    parsed_mode = _parse_mode(mode)
    if not isinstance(image, np.ndarray) or image.ndim < 2 or image.size == 0:
        safe_copy = (
            _to_uint8_contiguous(image).copy()
            if isinstance(image, np.ndarray)
            else np.empty((0, 0), dtype=np.uint8)
        )
        return DewarpResult(
            image=safe_copy,
            applied=False,
            mode=parsed_mode,
            corners=None,
            area_ratio=0.0,
            max_edge_ratio=1.0,
            max_tilt_deg=0.0,
            reason="empty_or_invalid",
        )

    image_u8 = _to_uint8_contiguous(image)
    if parsed_mode == "off":
        return DewarpResult(
            image=image_u8.copy(),
            applied=False,
            mode=parsed_mode,
            corners=None,
            area_ratio=0.0,
            max_edge_ratio=1.0,
            max_tilt_deg=0.0,
            reason="mode_off",
        )

    quad, info = detect_document_quad(image_u8, force=(parsed_mode == "on"))
    if quad is None:
        return DewarpResult(
            image=image_u8.copy(),
            applied=False,
            mode=parsed_mode,
            corners=None,
            area_ratio=float(info["area_ratio"]),
            max_edge_ratio=float(info["max_edge_ratio"]),
            max_tilt_deg=float(info["max_tilt_deg"]),
            reason=str(info["reason"]),
        )

    orig_h, orig_w = image_u8.shape[:2]
    max_dim = max(orig_w, orig_h)
    tl, tr, br, bl = quad[0], quad[1], quad[2], quad[3]
    top_full = float(np.linalg.norm(tr - tl))
    bot_full = float(np.linalg.norm(br - bl))
    left_full = float(np.linalg.norm(bl - tl))
    right_full = float(np.linalg.norm(br - tr))

    dst_w = max(64, min(max_dim, int(round(max(top_full, bot_full)))))
    dst_h = max(64, min(max_dim, int(round(max(left_full, right_full)))))

    dst_quad = np.array(
        [
            [0.0, 0.0],
            [float(dst_w - 1), 0.0],
            [float(dst_w - 1), float(dst_h - 1)],
            [0.0, float(dst_h - 1)],
        ],
        dtype=np.float32,
    )
    matrix = cv2.getPerspectiveTransform(quad.astype(np.float32), dst_quad)

    bgr, alpha, channel_kind = _extract_bgr_and_alpha(image_u8)
    warped_bgr = cv2.warpPerspective(
        bgr,
        matrix,
        (dst_w, dst_h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )
    warped_alpha: np.ndarray | None = None
    if alpha is not None:
        warped_alpha = cv2.warpPerspective(
            alpha,
            matrix,
            (dst_w, dst_h),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE,
        )

    final_img = _restore_channel_format(warped_bgr, warped_alpha, channel_kind)
    corners_tuple = tuple((round(float(p[0]), 2), round(float(p[1]), 2)) for p in quad)
    homography_tuple = tuple(float(v) for v in matrix.reshape(-1))
    return DewarpResult(
        image=final_img,
        applied=True,
        mode=parsed_mode,
        corners=corners_tuple,
        area_ratio=float(info["area_ratio"]),
        max_edge_ratio=float(info["max_edge_ratio"]),
        max_tilt_deg=float(info["max_tilt_deg"]),
        reason=str(info["reason"]),
        homography=homography_tuple,
    )


def dewarp_pil_image(
    img: Image.Image,
    *,
    mode: DewarpMode | str = "auto",
) -> tuple[Image.Image, DewarpResult]:
    """Pillow-friendly wrapper around :func:`dewarp_document_image` preserving PIL modes."""
    parsed_mode = _parse_mode(mode)
    orig_mode = img.mode

    if orig_mode == "L":
        arr = np.asarray(img)
        res = dewarp_document_image(arr, mode=parsed_mode)
        if not res.applied:
            return img.copy(), res
        return Image.fromarray(res.image), res

    if orig_mode == "RGBA":
        rgba = np.asarray(img)
        bgra = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)
        res = dewarp_document_image(bgra, mode=parsed_mode)
        if not res.applied:
            return img.copy(), res
        out_rgba = cv2.cvtColor(res.image, cv2.COLOR_BGRA2RGBA)
        return Image.fromarray(out_rgba), res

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
        res = dewarp_document_image(cv_arr, mode=parsed_mode)
        if not res.applied:
            return img.copy(), res
        out_arr = cv2.cvtColor(
            res.image,
            cv2.COLOR_BGRA2RGBA if has_alpha else cv2.COLOR_BGR2RGB,
        )
        out_pil = Image.fromarray(out_arr)
        try:
            if has_alpha:
                return out_pil.convert("P", palette=Image.Palette.ADAPTIVE), res
            return out_pil.quantize(colors=256), res
        finally:
            out_pil.close()

    rgb_img = img if orig_mode == "RGB" else img.convert("RGB")
    try:
        bgr = cv2.cvtColor(np.asarray(rgb_img), cv2.COLOR_RGB2BGR)
    finally:
        if rgb_img is not img:
            rgb_img.close()
    res = dewarp_document_image(bgr, mode=parsed_mode)
    if not res.applied:
        return img.copy(), res
    out_rgb = cv2.cvtColor(res.image, cv2.COLOR_BGR2RGB)
    out_pil = Image.fromarray(out_rgb)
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
