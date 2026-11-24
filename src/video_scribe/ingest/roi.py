"""Automatic viewport ROI detection and cursor/noise-suppressed frame diffing."""

from __future__ import annotations

from collections.abc import Sequence

import cv2
import numpy as np

from video_scribe.schemas.video import ROIBox


def _ensure_gray_2d(frame: np.ndarray) -> np.ndarray:
    """Normalize a single frame to a 2D uint8 grayscale array."""
    if frame.ndim == 2:
        return frame if frame.dtype == np.uint8 else np.clip(frame, 0, 255).astype(np.uint8)
    if frame.ndim == 3 and frame.shape[2] == 1:
        squeezed = frame[:, :, 0]
        if squeezed.dtype == np.uint8:
            return squeezed
        return np.clip(squeezed, 0, 255).astype(np.uint8)
    if frame.ndim == 3 and frame.shape[2] >= 3:
        converted = cv2.cvtColor(frame[:, :, :3], cv2.COLOR_BGR2GRAY)
        return converted
    raise ValueError(f"Expected 2D grayscale frame, got shape {frame.shape}")


def compute_denoised_diff_ratio(
    prev_gray: np.ndarray,
    curr_gray: np.ndarray,
    *,
    pixel_diff_threshold: int = 18,
    cursor_blob_max_area_ratio: float = 0.0015,
) -> float:
    """Return fraction [0.0, 1.0] of changed pixels after morphological opening and
    small isolated cursor/caret blob suppression."""
    if prev_gray.shape != curr_gray.shape:
        raise ValueError(
            f"Frame shape mismatch: prev={prev_gray.shape} vs curr={curr_gray.shape}"
        )
    if prev_gray.size == 0:
        return 0.0

    prev_u8 = _ensure_gray_2d(prev_gray)
    curr_u8 = _ensure_gray_2d(curr_gray)

    diff = cv2.absdiff(prev_u8, curr_u8)
    _, binary = cv2.threshold(diff, pixel_diff_threshold, 255, cv2.THRESH_BINARY)

    kernel = np.ones((3, 3), dtype=np.uint8)
    opened = cv2.morphologyEx(binary, cv2.MORPH_OPEN, kernel)

    total_pixels = opened.shape[0] * opened.shape[1]
    if total_pixels <= 0:
        return 0.0

    min_blob_area = cursor_blob_max_area_ratio * total_pixels
    if min_blob_area <= 0.0:
        changed = int(np.count_nonzero(opened))
        return min(1.0, max(0.0, changed / total_pixels))

    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(opened, connectivity=8)
    kept_pixels = 0
    for label in range(1, num_labels):
        area = int(stats[label, cv2.CC_STAT_AREA])
        if area >= min_blob_area:
            kept_pixels += area

    return min(1.0, max(0.0, kept_pixels / total_pixels))


def _detect_scrollbar_right(
    std_content: np.ndarray,
    active_content: np.ndarray,
    mean_content: np.ndarray,
) -> int:
    """Detect a narrow right-edge vertical scrollbar strip in scan-res pixels."""
    h, w = std_content.shape
    if h < 16 or w < 32:
        return 0

    max_sb_w = max(4, min(20, int(round(0.05 * w))))
    col_active = np.mean(active_content, axis=0)
    col_std = np.mean(std_content, axis=0)

    # Check if the rightmost columns are an isolated narrow active strip separated
    # from the main document column by a low-activity vertical gutter.
    for gutter_x in range(w - 2, max(1, w - max_sb_w - 2), -1):
        sb_width = w - gutter_x
        if sb_width < 2 or sb_width > max_sb_w:
            continue
        right_peak = float(np.max(col_active[gutter_x:]))
        gutter_val = float(col_active[gutter_x])
        left_active = float(np.mean(col_active[max(0, gutter_x - 24) : gutter_x]))
        if gutter_val < 0.04 and float(col_std[gutter_x]) < 2.5 and right_peak > 0.06:
            if left_active > 0.04 or right_peak > 0.12:
                return sb_width

    # Fallback: detect a persistent vertical track border separating a uniform
    # narrow right-edge scrollbar track from document text.
    grad_x = np.abs(cv2.Sobel(mean_content.astype(np.float32), cv2.CV_32F, 1, 0, ksize=3))
    col_grad_x = np.mean(grad_x, axis=0)
    tail_grad = col_grad_x[w - max_sb_w : w - 1]
    if tail_grad.size > 0:
        rel_idx = int(np.argmax(tail_grad))
        border_x = (w - max_sb_w) + rel_idx
        sb_width = w - border_x
        median_grad = float(np.median(col_grad_x))
        if (
            2 <= sb_width <= max_sb_w
            and float(col_grad_x[border_x]) > max(12.0, 2.5 * median_grad)
            and float(np.max(col_active[border_x:])) > 0.05
        ):
            return sb_width

    return 0


def detect_content_roi(
    frames_gray: Sequence[np.ndarray],
    frame_width: int,
    frame_height: int,
    *,
    auto_roi: bool = True,
) -> ROIBox:
    """Detect active document content ROI and sticky header/footer/scrollbar margins
    from low-res grayscale sample frames, scaled back to full-res (frame_width, frame_height)."""
    if frame_width <= 0 or frame_height <= 0:
        raise ValueError("frame_width and frame_height must be strictly positive")

    full_frame = ROIBox(x=0, y=0, width=frame_width, height=frame_height, confidence=1.0)
    if not auto_roi or len(frames_gray) < 2:
        return full_frame

    first = _ensure_gray_2d(frames_gray[0])
    scan_h, scan_w = first.shape
    if scan_h < 16 or scan_w < 16:
        return full_frame

    sum_x = np.zeros((scan_h, scan_w), dtype=np.float64)
    sum_x2 = np.zeros((scan_h, scan_w), dtype=np.float64)
    count = 0

    for raw in frames_gray:
        gray = _ensure_gray_2d(raw)
        if gray.shape != (scan_h, scan_w):
            continue
        arr = gray.astype(np.float64)
        sum_x += arr
        sum_x2 += arr * arr
        count += 1

    if count < 2:
        return full_frame

    mean_map = sum_x / count
    var_map = np.maximum(0.0, (sum_x2 / count) - (mean_map * mean_map))
    std_map = np.sqrt(var_map)

    if float(std_map.max()) < 2.5:
        return full_frame

    active_raw = (std_map > 2.5).astype(np.uint8) * 255
    # Suppress tiny isolated blinking spots (cursor, clock seconds) before projection.
    opened = cv2.morphologyEx(active_raw, cv2.MORPH_OPEN, np.ones((3, 3), dtype=np.uint8))
    total_scan_px = scan_h * scan_w
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(opened, connectivity=8)
    active_clean = np.zeros((scan_h, scan_w), dtype=bool)
    min_region_px = max(9, int(0.001 * total_scan_px))
    for label in range(1, num_labels):
        if int(stats[label, cv2.CC_STAT_AREA]) >= min_region_px:
            active_clean |= labels == label

    active_ratio = float(np.mean(active_clean))
    if active_ratio < 0.015:
        return full_frame

    row_active = np.mean(active_clean, axis=1)
    col_active = np.mean(active_clean, axis=0)

    row_thresh = max(0.02, 0.10 * float(row_active.max()))
    col_thresh = max(0.02, 0.10 * float(col_active.max()))

    active_rows = np.flatnonzero(row_active >= row_thresh)
    active_cols = np.flatnonzero(col_active >= col_thresh)
    if active_rows.size == 0 or active_cols.size == 0:
        return full_frame

    y_active_top = int(active_rows[0])
    y_active_bot = int(active_rows[-1]) + 1
    x_active_left = int(active_cols[0])
    x_active_right = int(active_cols[-1]) + 1

    # Preserve modest top/bottom static bands as sticky header/footer margins
    # rather than cropping the viewport tightly; crop large outer desktop margins.
    sticky_limit = int(round(0.25 * scan_h))
    if y_active_top <= sticky_limit:
        roi_y = 0
        sticky_top_px = y_active_top
    else:
        roi_y = y_active_top
        sticky_top_px = 0

    bottom_static = scan_h - y_active_bot
    if bottom_static <= sticky_limit:
        roi_bottom = scan_h
        sticky_bottom_px = bottom_static
    else:
        roi_bottom = y_active_bot
        sticky_bottom_px = 0

    roi_h = roi_bottom - roi_y

    # Expand left/right slightly if almost full-width so text/tables at margins aren't clipped.
    if x_active_left <= int(round(0.03 * scan_w)):
        x_active_left = 0
    if scan_w - x_active_right <= int(round(0.03 * scan_w)):
        x_active_right = scan_w
    roi_x = x_active_left
    roi_w = x_active_right - roi_x

    content_h = roi_h - sticky_top_px - sticky_bottom_px
    if roi_w < int(0.20 * scan_w) or content_h < int(0.20 * scan_h):
        return full_frame

    std_sub = std_map[y_active_top:y_active_bot, roi_x:x_active_right]
    active_sub = active_clean[y_active_top:y_active_bot, roi_x:x_active_right]
    mean_sub = mean_map[y_active_top:y_active_bot, roi_x:x_active_right]
    scrollbar_right_px = _detect_scrollbar_right(std_sub, active_sub, mean_sub)
    if scrollbar_right_px >= roi_w - int(0.15 * scan_w):
        scrollbar_right_px = 0

    confidence = min(1.0, max(0.5, active_ratio * 2.5))
    roi_scan = ROIBox(
        x=roi_x,
        y=roi_y,
        width=roi_w,
        height=roi_h,
        sticky_top_px=sticky_top_px,
        sticky_bottom_px=sticky_bottom_px,
        scrollbar_right_px=scrollbar_right_px,
        confidence=round(confidence, 4),
    )

    scale_x = frame_width / float(scan_w)
    scale_y = frame_height / float(scan_h)
    return roi_scan.scale(scale_x, scale_y, frame_width, frame_height)
